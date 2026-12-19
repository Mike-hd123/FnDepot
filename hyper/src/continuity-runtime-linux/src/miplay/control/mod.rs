//! MiPlay 8899 控制通道：帧编解码 + 命令分发。
//!
//! 协议知识全部来自黑盒抓包（`tests/fixtures/miplay-capture-20261217.json`）
//! 与 TCP 8899 pcap（`/tmp/pb.pcap`、`/tmp/phone_browse.pcap`），
//! 不含第三方二进制代码。未知区域一律留接口 + 返回明确错误，不 panic。

pub mod command;
pub mod auth;
pub mod frame;
pub mod handshake_server;
pub mod device_info;
pub mod outer;
pub mod plain;
pub mod safety;
pub mod reply;
pub mod server;

use frame::{BLOCK, Cbc, MAGIC, OUTER_LEN, OUTER_TAG, WIRE_HEADER_LEN, build_wire_header, parse_wire_header, pkcs7_pad_len, strip_pkcs7};

/// 一条控制帧。
///
/// `outer_type`/`command_id` 来自 TCP 外层包裹（pcap 推断）；
/// 若输入是**裸 wire_body**（fixture 的 `wire_body_hex` 形式），包裹不存在，
/// 这两个字段记为 0 —— 抓包无法从裸 wire_body 恢复它们。
#[derive(Debug, Clone)]
pub struct ControlFrame {
    pub outer_type: u8,
    pub command_id: u16,
    /// 解密后的载荷（JSON 或二进制）。pad 异常时这里是原始密文（见交付说明）。
    pub body: Vec<u8>,
}

impl ControlFrame {
    /// body 能当 JSON 解析时返回其值。
    pub fn json(&self) -> Option<serde_json::Value> {
        command::parse_json(&self.body)
    }
}

/// 帧编解码器：持有注入的 AES 会话密钥与一个递增 mid 计数器。
pub struct FrameCodec {
    cbc: Cbc,
    counter: u32,
    /// 诊断计数：pad 异常（无法按 `pad + 明文长 == 密文长` 还原）的帧数。
    anomaly_count: u64,
}

impl FrameCodec {
    /// `key` 长度必须是 16/24/32。会话密钥来源由集成方决定，本层只接受注入。
    pub fn new(key: &[u8]) -> anyhow::Result<Self> {
        Ok(Self { cbc: Cbc::new(key)?, counter: 0, anomaly_count: 0 })
    }

    pub fn anomaly_count(&self) -> u64 {
        self.anomaly_count
    }

    /// 从字节流尽可能多地切出完整帧，返回 `(帧列表, 消耗字节数)`。
    ///
    /// 容错规则（任务书 §4.1/§4.2）：
    /// * 截断输入：不报错，返回已切出的帧与已消耗长度；
    /// * 未知 magic：跳过 1 字节重新同步；
    /// * pad 异常：不 panic，body 原样保留密文并计入 `anomaly_count`。
    pub fn decode(&mut self, buf: &[u8]) -> anyhow::Result<(Vec<ControlFrame>, usize)> {
        let mut frames = Vec::new();
        let mut i = 0usize;
        while i < buf.len() {
            let rest = &buf[i..];
            if rest.len() >= 2 && rest[..2] == OUTER_TAG && rest.len() < OUTER_LEN {
                break; // 包裹前缀已到但尚未完整：等待更多字节，不要当垃圾吞掉
            }
            if rest.len() >= OUTER_LEN && rest[..2] == OUTER_TAG {
                // 带外层包裹：命令字 + wire_body 长度都在包裹里。
                let word = u16::from_le_bytes([rest[2], rest[3]]);
                let body_len = rest[8] as usize;
                if body_len < WIRE_HEADER_LEN || (body_len - WIRE_HEADER_LEN) % BLOCK != 0 {
                    // 包裹长度非法：跳过 1 字节重新同步。
                    i += 1;
                    continue;
                }
                if rest.len() < OUTER_LEN + body_len {
                    break; // 截断：等待更多字节
                }
                let wb = &rest[OUTER_LEN..OUTER_LEN + body_len];
                if wb[..4] != MAGIC {
                    i += 1;
                    continue;
                }
                let cid = word & 0x00ff;
                let outer = (word >> 8).saturating_sub(1) as u8;
                let frame = self.decode_wire_body(wb, outer, cid);
                frames.push(frame);
                i += OUTER_LEN + body_len;
            } else if rest.len() >= WIRE_HEADER_LEN && rest[..4] == MAGIC {
                // 裸 wire_body：没有长度字段，取剩余字节里最大整数个块。
                let avail = rest.len() - WIRE_HEADER_LEN;
                if avail < BLOCK {
                    break;
                }
                let ct_len = (avail / BLOCK) * BLOCK;
                let wb = &rest[..WIRE_HEADER_LEN + ct_len];
                frames.push(self.decode_wire_body(wb, 0, 0));
                i += WIRE_HEADER_LEN + ct_len;
            } else {
                i += 1; // 未知 magic：1 字节重同步
            }
        }
        Ok((frames, i))
    }

    /// 把一帧编码成可写入 socket 的字节（外层包裹 + wire_body）。
    ///
    /// mid4 每帧递增（语义未知，见交付说明）；pad 为 PKCS#7；IV 固定为零（未验证假设）。
    pub fn encode(&mut self, frame: &ControlFrame) -> anyhow::Result<Vec<u8>> {
        let pad = pkcs7_pad_len(frame.body.len());
        let mut padded = frame.body.clone();
        padded.extend(std::iter::repeat_n(pad, pad as usize));
        let ct = self.cbc.encrypt(&padded)?;

        let mid = self.next_mid();
        let header = build_wire_header(pad, mid);
        let mut wb = Vec::with_capacity(WIRE_HEADER_LEN + ct.len());
        wb.extend_from_slice(&header);
        wb.extend_from_slice(&ct);

        let word = (((frame.outer_type as u16) + 1) << 8) | (frame.command_id & 0x00ff);
        let mut out = Vec::with_capacity(OUTER_LEN + wb.len());
        out.extend_from_slice(&OUTER_TAG);
        out.extend_from_slice(&word.to_le_bytes());
        out.extend_from_slice(&self.counter.to_le_bytes());
        out.push(wb.len() as u8);
        out.extend_from_slice(&wb);
        self.counter = self.counter.wrapping_add(1);
        Ok(out)
    }

    /// 解析一个 wire_body（9 字节头 + 密文）为 ControlFrame。
    fn decode_wire_body(&mut self, wb: &[u8], outer_type: u8, command_id: u16) -> ControlFrame {
        let (h, ct) = match parse_wire_header(wb) {
            Ok(v) => v,
            Err(_) => {
                self.anomaly_count += 1;
                return ControlFrame { outer_type, command_id, body: wb.to_vec() };
            }
        };
        let plain_len = match h.plaintext_len() {
            Some(n) => n,
            None => {
                self.anomaly_count += 1;
                return ControlFrame { outer_type, command_id, body: ct.to_vec() };
            }
        };
        if ct.len() % BLOCK != 0 {
            self.anomaly_count += 1;
            return ControlFrame { outer_type, command_id, body: ct.to_vec() };
        }
        let body = match self.cbc.decrypt(ct).ok().and_then(|p| strip_pkcs7(&p, h.pad).map(|s| s.to_vec())) {
            Some(p) if p.len() == plain_len => p,
            _ => {
                self.anomaly_count += 1;
                ct.to_vec() // pad 异常：原样返回密文
            }
        };
        ControlFrame { outer_type, command_id, body }
    }

    /// mid4 递增。语义未知，仅保证每帧不同（模拟抓包观察）。
    fn next_mid(&mut self) -> [u8; 4] {
        let n = self.counter;
        self.counter = self.counter.wrapping_add(1);
        n.to_le_bytes()
    }
}

/// 命令应答器。
pub struct Responder {
    same_account: bool,
    unknown_count: u64,
}

impl Responder {
    pub fn new() -> Self {
        Self { same_account: false, unknown_count: 0 }
    }

    /// 我们是否与手机属于同一小米账号（抓包观察到手机发来 `{"isSameAccount":0}`）。
    pub fn set_same_account(&mut self, yes: bool) {
        self.same_account = yes;
    }

    /// 未知命令累计计数，便于诊断。
    pub fn unknown_count(&self) -> u64 {
        self.unknown_count
    }

    /// 给定请求帧，产出应答帧；未知命令返回 None 并计数。
    pub fn respond(&mut self, request: &ControlFrame) -> anyhow::Result<Option<ControlFrame>> {
        let cmd = match command::classify(request.json().as_ref()) {
            Some(c) => c,
            None => {
                self.unknown_count += 1;
                return Ok(None);
            }
        };
        let body = match reply::body_for(cmd, self.same_account)? {
            Some(b) => b,
            None => {
                self.unknown_count += 1;
                return Ok(None);
            }
        };
        Ok(Some(ControlFrame {
            outer_type: request.outer_type,
            command_id: reply::reply_cid(request.command_id),
            body,
        }))
    }
}

impl Default for Responder {
    fn default() -> Self {
        Self::new()
    }
}
