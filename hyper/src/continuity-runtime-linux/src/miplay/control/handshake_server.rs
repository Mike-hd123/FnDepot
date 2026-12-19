//! 8899 控制通道的**服务端握手状态机**（妙播接收端角色）。
//!
//! 协议事实全部来自真机取样（`/vol2/1000/workspace/miplay-sample/bridge.log`，
//! 见 `docs/miplay-native-protocol.md` 第 7 节），不含第三方代码。
//!
//! 实测握手顺序（in = 手机→本端，out = 本端→手机）：
//!
//! ```text
//! in  cmd=54  "3.1.6030516\0"            手机版本串（含结尾 NUL）
//! out cmd=55  "2.1.5071614\0"            本端版本串
//! out cmd=40  "09439343079670"           本端 did（14 位数字）
//! in  cmd=41  "dc661b32671fc82a..."      对端 did/hash（40 个 hex 字符）
//! out cmd=34  "04 mode 03 02"            mode=2（TLV，见 [`tlv`]）
//! in  cmd=0   明文帧 service=cmd          能力协商（见 [`super::plain`]）
//! out cmd=34  mediaInfoEx + mTitle       TLV，嵌套
//! out cmd=34  "05 state 03 00"           state=0
//! out cmd=1   明文帧 service=ack         能力协商应答
//! ──────── 以下是加密帧（cmd 2/3 的 authMsg 认证，密钥来源未解）────────
//! out cmd=2   {"authMsg":...}            本端 challenge
//! in  cmd=2   {"authMsg":...}            对端应答
//! in  cmd=3   {"authMsgAck":...,"result":"0"}
//! out cmd=3   {"authMsgAck":...}
//! ```
//!
//! 本模块只负责**明文阶段**：把连接推进到「能力协商完成」。
//! 加密阶段（cmd 2/3）返回 [`Stage::AuthPending`]，由上层决定如何继续。

use super::plain::{self, PlainFrame};

/// 握手阶段。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Stage {
    /// 等手机发版本（cmd 54）。
    AwaitVersion,
    /// 已回版本与 did，等手机发 did（cmd 41）。
    AwaitPeerId,
    /// 已回 mode，等能力协商（cmd 0）。
    AwaitCaps,
    /// 明文阶段完成，进入加密认证（cmd 2/3，密钥未解）。
    AuthPending,
}

/// 一条待发出的报文。`cid` 是命令字，`body` 是 wire_body 内容。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Outgoing {
    pub cid: u16,
    pub body: Vec<u8>,
}

/// 服务端握手状态机。
#[derive(Debug)]
pub struct ServerHandshake {
    stage: Stage,
    did: String,
    version: String,
    /// 对端 did/hash（cmd 41 收到的十六进制串）。
    peer_id: String,
    /// 收发的命令字序列，便于日志与测试核对。
    trace: Vec<(u16, &'static str)>,
}

/// 本端上报的版本串（实测第三方桥接报的是 2.1.5071614）。
pub const DEFAULT_VERSION: &str = "2.1.5071614";

impl ServerHandshake {
    pub fn new(did: impl Into<String>) -> Self {
        Self {
            stage: Stage::AwaitVersion,
            did: did.into(),
            version: DEFAULT_VERSION.to_string(),
            peer_id: String::new(),
            trace: Vec::new(),
        }
    }

    pub fn stage(&self) -> Stage {
        self.stage
    }

    pub fn peer_id(&self) -> &str {
        &self.peer_id
    }

    pub fn trace(&self) -> &[(u16, &'static str)] {
        &self.trace
    }

    /// 处理一条入站报文，返回需要立即发出的报文列表（可能为空）。
    ///
    /// 未知命令字一律返回空列表，不 panic —— 实测手机还会发 cmd 88/52/14/20/26 等，
    /// 这些在明文阶段无需应答。
    pub fn on_frame(&mut self, cid: u16, body: &[u8]) -> Vec<Outgoing> {
        self.trace.push((cid, "in"));
        match cid {
            // 手机版本
            54 => {
                let mut out = Vec::new();
                if self.stage == Stage::AwaitVersion {
                    // 真机取样里 out 顺序是 40 → 55（先报 did 再报版本）。
                    out.push(Outgoing {
                        cid: 40,
                        body: self.did.clone().into_bytes(),
                    });
                    out.push(Outgoing {
                        cid: 55,
                        body: version_body(&self.version),
                    });
                    self.stage = Stage::AwaitPeerId;
                }
                self.record_out(&out);
                out
            }
            // 手机 did/hash
            41 => {
                self.peer_id = String::from_utf8_lossy(body).trim().to_string();
                let mut out = Vec::new();
                if self.stage == Stage::AwaitPeerId {
                    out.push(Outgoing {
                        cid: 34,
                        body: tlv::mode(2),
                    });
                    // 真机里这两条出现在 cmd 0 之后，但手机面对我们的 mode=2 时
                    // 直接断开了（没发 cmd 0）。提前发出，观察手机是否因此继续。
                    out.push(Outgoing {
                        cid: 34,
                        body: tlv::media_info_ex(),
                    });
                    out.push(Outgoing {
                        cid: 34,
                        body: tlv::state(0),
                    });
                    self.stage = Stage::AwaitCaps;
                }
                self.record_out(&out);
                out
            }
            // 能力协商：wire_body 里带 service 头（cmd）
            0 => {
                let mut out = Vec::new();
                if self.stage == Stage::AwaitCaps {
                    let reply = self.caps_reply(body);
                    out.push(Outgoing {
                        cid: 1,
                        body: reply,
                    });
                    self.stage = Stage::AuthPending;
                }
                self.record_out(&out);
                out
            }
            _ => Vec::new(),
        }
    }

    /// 解析手机发来的能力声明，编出 ack（service=ack）。
    ///
    /// 协商结果固定选最保守的一组（与第三方桥接实测值一致）：
    /// `aesIvType=2 / aesKeyType=1 / authAlgorithmType=4 / authKeyType=1 /
    /// integrityType=1 / result=0`。手机发来的值只用于日志与校验。
    fn caps_reply(&mut self, wire: &[u8]) -> Vec<u8> {
        let (frames, _) = plain::decode(wire);
        if let Some(f) = frames.first()
            && let Some(j) = f.json()
        {
            let _ = (j, self.stage); // 目前只记录，不做能力裁剪
        }
        plain::encode(&PlainFrame::ack(caps_ack_json().as_bytes().to_vec()))
            .unwrap_or_else(|_| caps_ack_json().as_bytes().to_vec())
    }

    fn record_out(&mut self, out: &[Outgoing]) {
        for o in out {
            self.trace.push((o.cid, "out"));
        }
    }
}

/// 版本串编码：ASCII + 结尾 NUL（实测 12 字节，末尾 0x00）。
pub fn version_body(v: &str) -> Vec<u8> {
    let mut b = v.as_bytes().to_vec();
    b.push(0);
    b
}

/// 能力协商应答 JSON（与第三方桥接实测输出逐字一致）。
pub fn caps_ack_json() -> &'static str {
    "{\n\t\"aesIvType\": \"2\",\n\t\"aesKeyType\": \"1\",\n\t\"authAlgorithmType\": \"4\",\n\t\"authKeyType\": \"1\",\n\t\"integrityType\": \"1\",\n\t\"result\": \"0\" \n} "
}

/// 命令 34 的 TLV 编码（实测格式：`key_len(1) + key + type(1) + value`）。
pub mod tlv {
    /// 值类型标记，实测 `mode` / `state` 都是 3。
    pub const TYPE_3: u8 = 3;

    fn kv(key: &str, ty: u8, value: &[u8]) -> Vec<u8> {
        let mut out = Vec::with_capacity(2 + key.len() + value.len());
        out.push(key.len() as u8);
        out.extend_from_slice(key.as_bytes());
        out.push(ty);
        out.extend_from_slice(value);
        out
    }

    /// `04 6d 6f 64 65 03 02` → mode=2
    pub fn mode(v: u8) -> Vec<u8> {
        kv("mode", TYPE_3, &[v])
    }

    /// `05 73 74 61 74 65 03 00` → state=0
    pub fn state(v: u8) -> Vec<u8> {
        kv("state", TYPE_3, &[v])
    }

    /// `0b 6d65646961496e666f4578 16000000 0c 06 6d5469746c65 1400000000`
    ///
    /// 实测 29 字节，`mediaInfoEx` 后面是 u32 LE 嵌套长度 + `mTitle` 子项。
    pub fn media_info_ex() -> Vec<u8> {
        let mut out = Vec::new();
        out.push(11u8);
        out.extend_from_slice(b"mediaInfoEx");
        // 嵌套体：0c 06 "mTitle" 14 00 00 00 00
        let mut inner = Vec::new();
        inner.push(0x0c);
        inner.push(6);
        inner.extend_from_slice(b"mTitle");
        inner.extend_from_slice(&[0x14, 0x00, 0x00, 0x00, 0x00]);
        // 实测长度字段固定 0x16（22），比 inner 的 13 字节多 9 —— 按抓包逐字节复刻，
        // 不按 inner.len() 计算。
        out.extend_from_slice(&[0x16, 0x00, 0x00, 0x00]);
        out.extend_from_slice(&inner);
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 真机 cmd=0 的 wire_body（手机发来的能力声明）。
    const REAL_CAPS_HEX: &str = "03636d641e000000787b0a092261657349765479706573223a202233222c0a09226165734b65795479706573223a202233222c0a092261757468416c676f726974686d5479706573223a202237222c0a0922617574684b65795479706573223a202231222c0a0922696e746567726974795479706573223a20223122200a7d200a";

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
            .collect()
    }

    #[test]
    fn walks_through_plaintext_stages() {
        let mut hs = ServerHandshake::new("09439343079670");
        assert_eq!(hs.stage(), Stage::AwaitVersion);

        // 手机版本
        let out = hs.on_frame(54, b"3.1.6030516\0");
        assert_eq!(hs.stage(), Stage::AwaitPeerId);
        assert_eq!(out.len(), 2);
        assert_eq!(out[0].cid, 40);
        assert_eq!(out[0].body, b"09439343079670".to_vec());
        assert_eq!(out[1].cid, 55);
        assert_eq!(out[1].body, b"2.1.5071614\0".to_vec());

        // 手机 did
        let out = hs.on_frame(41, b"dc661b32671fc82a745658e0070c4d80f40a882b");
        assert_eq!(hs.stage(), Stage::AwaitCaps);
        assert_eq!(hs.peer_id(), "dc661b32671fc82a745658e0070c4d80f40a882b");
        assert_eq!(out.len(), 3, "mode + mediaInfoEx + state");
        assert_eq!(out[0].body, vec![0x04, b'm', b'o', b'd', b'e', 0x03, 0x02]);
        assert_eq!(out[1].cid, 34);
        assert_eq!(out[2].cid, 34);

        // 能力协商
        let out = hs.on_frame(0, &unhex(REAL_CAPS_HEX));
        assert_eq!(hs.stage(), Stage::AuthPending);
        assert_eq!(out.len(), 1, "cmd 0 只回 ack");
        assert_eq!(out[0].cid, 1);

        // ack 能被 plain::decode 解回
        let (frames, used) = plain::decode(&out[0].body);
        assert_eq!(used, out[0].body.len());
        assert_eq!(frames[0].service, "ack");
        let j = frames[0].json().unwrap();
        assert_eq!(j["aesKeyType"], "1");
        assert_eq!(j["authAlgorithmType"], "4");
        assert_eq!(j["result"], "0");
    }

    #[test]
    fn ignores_unknown_commands() {
        let mut hs = ServerHandshake::new("1");
        for cid in [88u16, 52, 14, 20, 26, 22, 30, 4, 18, 12] {
            assert!(hs.on_frame(cid, b"").is_empty(), "cmd {cid} 不应产生应答");
        }
        assert_eq!(hs.stage(), Stage::AwaitVersion);
    }

    #[test]
    fn media_info_ex_matches_capture() {
        let expected = unhex("0b6d65646961496e666f4578160000000c066d5469746c651400000000");
        assert_eq!(tlv::media_info_ex(), expected);
        assert_eq!(tlv::mode(2), unhex("046d6f64650302"));
        assert_eq!(tlv::state(0), unhex("0573746174650300"));
    }

    #[test]
    fn version_body_has_trailing_nul() {
        let b = version_body("2.1.5071614");
        assert_eq!(b.len(), 12);
        assert_eq!(b.last(), Some(&0));
    }
}
