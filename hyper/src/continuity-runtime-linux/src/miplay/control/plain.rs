//! 8899 控制通道的**明文帧**：握手第一阶段（能力协商）用的 `cmd` / `ack` 包裹。
//!
//! 真机取样（`/vol2/1000/workspace/miplay-sample/bridge.log` 的 protocol_trace，
//! 见 `docs/miplay-native-protocol.md` 第 7.3 节）里，连接建立后第一对报文是
//! **明文**，格式与后续加密帧完全不同：
//!
//! ```text
//! offset 0       u8      = 服务名长度（实测 3）
//! offset 1..4    bytes   = 服务名，"cmd" 或 "ack"
//! offset 4..8    u32 LE  = 固定 30（两个样本都是 30，语义未定，疑似协议版本/类型）
//! offset 8       u8      = 载荷长度 N（实测 120 / 131，单字节，不是 varint）
//! offset 9..     bytes   = 载荷 N 字节（本层不解析，通常是 JSON）
//! ```
//!
//! 实例（手机 → NAS，command_id=0）：
//!
//! ```text
//! 03 636d64 1e000000 78 7b 0a 09 22 61 65 73 49 76 54 79 70 65 73 22 ...
//! └┘ └────┘ └──────┘ └┘ └───────────────── JSON ─────────────────
//! 3  "cmd"  30(固定) 120
//! ```
//!
//! 本模块只做「字节 ↔ (service, body)」，语义交给上层握手状态机。

/// 服务名：手机发来的能力声明。
pub const SERVICE_CMD: &str = "cmd";
/// 服务名：本端应答。
pub const SERVICE_ACK: &str = "ack";
/// offset 4..8 的固定值（两个真机样本都是 30）。
pub const CODE_DEFAULT: u32 = 30;
/// 载荷长度上限（单字节字段）。
pub const MAX_BODY: usize = 255;

/// 一帧明文载荷。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PlainFrame {
    pub service: String,
    pub body: Vec<u8>,
}

impl PlainFrame {
    pub fn new(service: impl Into<String>, body: impl Into<Vec<u8>>) -> Self {
        Self {
            service: service.into(),
            body: body.into(),
        }
    }

    pub fn cmd(body: impl Into<Vec<u8>>) -> Self {
        Self::new(SERVICE_CMD, body)
    }

    pub fn ack(body: impl Into<Vec<u8>>) -> Self {
        Self::new(SERVICE_ACK, body)
    }

    /// body 能当 JSON 解析时返回其值。
    pub fn json(&self) -> Option<serde_json::Value> {
        serde_json::from_slice(&self.body).ok()
    }
}

/// 编出一帧明文字节。服务名限 1..=255 字节。
pub fn encode(frame: &PlainFrame) -> anyhow::Result<Vec<u8>> {
    let svc = frame.service.as_bytes();
    anyhow::ensure!(!svc.is_empty() && svc.len() <= 255, "service 名长度非法: {}", svc.len());
    anyhow::ensure!(frame.body.len() <= MAX_BODY, "body 超过 {} 字节", MAX_BODY);
    let mut out = Vec::with_capacity(9 + frame.body.len());
    out.push(svc.len() as u8);
    out.extend_from_slice(svc);
    out.extend_from_slice(&CODE_DEFAULT.to_le_bytes());
    out.push(frame.body.len() as u8);
    out.extend_from_slice(&frame.body);
    Ok(out)
}

/// 从缓冲区解出尽可能多的明文帧，返回 `(帧列表, 已消费字节数)`。
///
/// 数据不完整时返回空列表 + 0，调用方保留缓冲等下一批。
pub fn decode(buf: &[u8]) -> (Vec<PlainFrame>, usize) {
    let mut frames = Vec::new();
    let mut off = 0usize;
    loop {
        if buf.len() < off + 9 {
            break;
        }
        let svc_len = buf[off] as usize;
        if svc_len == 0 || svc_len > 255 {
            break;
        }
        if buf.len() < off + 1 + svc_len + 4 + 1 {
            break;
        }
        let svc_end = off + 1 + svc_len;
        let Ok(service) = std::str::from_utf8(&buf[off + 1..svc_end]) else {
            break;
        };
        let body_len = buf[svc_end + 4] as usize;
        let body_start = svc_end + 5;
        if buf.len() < body_start + body_len {
            break;
        }
        frames.push(PlainFrame::new(
            service,
            buf[body_start..body_start + body_len].to_vec(),
        ));
        off = body_start + body_len;
    }
    (frames, off)
}

/// 缓冲里是否可能是一帧明文（用于与加密帧分流）。
pub fn looks_like_plain(buf: &[u8]) -> bool {
    if buf.len() < 4 {
        return buf.first().is_some_and(|&b| b == 3);
    }
    let svc_len = buf[0] as usize;
    svc_len == 3 && (buf[1..4] == *b"cmd" || buf[1..4] == *b"ack")
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 真机抓到的 command_id=0（手机 → NAS）完整 wire_body。
    const REAL_CMD_HEX: &str = "03636d641e000000787b0a092261657349765479706573223a202233222c0a09226165734b65795479706573223a202233222c0a092261757468416c676f726974686d5479706573223a202237222c0a0922617574684b65795479706573223a202231222c0a0922696e746567726974795479706573223a20223122200a7d200a";

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
            .collect()
    }

    #[test]
    fn decodes_real_cmd_frame() {
        let raw = unhex(REAL_CMD_HEX);
        let (frames, used) = decode(&raw);
        assert_eq!(frames.len(), 1);
        assert_eq!(used, raw.len());
        assert_eq!(frames[0].service, "cmd");
        let json = frames[0].json().expect("body 应是 JSON");
        assert_eq!(json["aesIvTypes"], "3");
        assert_eq!(json["aesKeyTypes"], "3");
        assert_eq!(json["authAlgorithmTypes"], "7");
        assert_eq!(json["authKeyTypes"], "1");
        assert_eq!(json["integrityTypes"], "1");
    }

    #[test]
    fn roundtrip_ack_frame() {
        let body = br#"{"aesIvType":"2","aesKeyType":"1","result":"0"}"#;
        let frame = PlainFrame::ack(body.to_vec());
        let wire = encode(&frame).unwrap();
        let (frames, used) = decode(&wire);
        assert_eq!(used, wire.len());
        assert_eq!(frames, vec![frame]);
    }

    #[test]
    fn partial_data_waits() {
        let wire = encode(&PlainFrame::cmd(br#"{"x":"1"}"#.to_vec())).unwrap();
        for cut in 1..wire.len() {
            let (frames, used) = decode(&wire[..cut]);
            assert!(frames.is_empty(), "截断 {cut} 字节时不应解出帧");
            assert_eq!(used, 0);
        }
    }

    #[test]
    fn rejects_bad_service_len() {
        let mut wire = encode(&PlainFrame::cmd(b"{}".to_vec())).unwrap();
        wire[0] = 0;
        let (frames, used) = decode(&wire);
        assert!(frames.is_empty());
        assert_eq!(used, 0);
    }
}
