//! 8899 控制通道的 **OPack 明文帧**（握手第一阶段的 `cmd` / `ack`）。
//!
//! 结构由真机字节确认（`docs/miplay-native-protocol.md` 第 11.5 节）：
//!
//! ```text
//! offset 0        u8      = tagLen（实测 3）
//! offset 1..      bytes   = tag，"cmd" 或 "ack"
//! offset 1+tagLen u8      = valueType（实测 0x1e = 30）
//! offset 2+tagLen u32 BE  = 载荷长度
//! offset 6+tagLen bytes   = 载荷（JSON）
//! ```
//!
//! tagLen=3 时头正好 9 字节。
//!
//! **注意**：早期版本把 `1e 00 00 00 78` 读成「u32 LE 固定 30 + 单字节长度」
//! 是错的。`1e` 是单字节 valueType，`00 00 00 78` 是 **u32 大端长度 = 120**。
//! 真机 `cmd=0` 的 wire_body 去掉 9 字节头后正好剩 120 字节 JSON，可验证。

/// 服务名：手机发来的能力声明。
pub const SERVICE_CMD: &str = "cmd";
/// 服务名：本端应答。
pub const SERVICE_ACK: &str = "ack";
/// valueType 的实测值（真机两处样本都是 0x1e = 30）。
pub const VALUE_TYPE: u8 = 0x1e;
/// tagLen 的实测值。
pub const TAG_LEN: usize = 3;
/// 头部长度（tagLen=3 时）。
pub const HEAD_LEN: usize = 6 + TAG_LEN;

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

/// 编出一帧明文字节。
pub fn encode(frame: &PlainFrame) -> anyhow::Result<Vec<u8>> {
    let svc = frame.service.as_bytes();
    anyhow::ensure!(!svc.is_empty() && svc.len() <= 255, "service 名长度非法: {}", svc.len());
    anyhow::ensure!(frame.body.len() <= u32::MAX as usize, "body 过大");
    let mut out = Vec::with_capacity(HEAD_LEN + frame.body.len());
    out.push(svc.len() as u8);
    out.extend_from_slice(svc);
    out.push(VALUE_TYPE);
    out.extend_from_slice(&(frame.body.len() as u32).to_be_bytes());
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
        if buf.len() < off + 1 {
            break;
        }
        let tag_len = buf[off] as usize;
        if tag_len == 0 || tag_len > 255 {
            break;
        }
        // 需要 tag + valueType(1) + len(4)
        if buf.len() < off + 1 + tag_len + 5 {
            break;
        }
        let tag_end = off + 1 + tag_len;
        let Ok(service) = std::str::from_utf8(&buf[off + 1..tag_end]) else {
            break;
        };
        // valueType 目前不校验具体值，但读出来便于上层排查
        let _value_type = buf[tag_end];
        let len = u32::from_be_bytes([
            buf[tag_end + 1],
            buf[tag_end + 2],
            buf[tag_end + 3],
            buf[tag_end + 4],
        ]) as usize;
        let body_start = tag_end + 5;
        if buf.len() < body_start + len {
            break;
        }
        frames.push(PlainFrame {
            service: service.to_owned(),
            body: buf[body_start..body_start + len].to_vec(),
        });
        off = body_start + len;
    }
    (frames, off)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
            .collect()
    }

    /// 真机 cmd=0 的 wire_body：9 字节头 + 120 字节 JSON。
    const REAL_CMD0: &str = "\
        03636d641e00000078\
        7b0a092261657349765479706573223a202233222c0a09226165734b657954797065\
        73223a202233222c0a092261757468416c676f726974686d5479706573223a202237\
        222c0a0922617574684b65795479706573223a202231222c0a0922696e7465677269\
        74795479706573223a20223122200a7d200a";

    #[test]
    fn decodes_real_cmd0() {
        let wire = unhex(REAL_CMD0);
        assert_eq!(wire.len(), 129, "真机 cmd=0 wire_body 应为 129 字节");
        assert_eq!(&wire[..9], &[0x03, b'c', b'm', b'd', 0x1e, 0x00, 0x00, 0x00, 0x78]);
        let (frames, used) = decode(&wire);
        assert_eq!(used, wire.len());
        assert_eq!(frames.len(), 1);
        assert_eq!(frames[0].service, "cmd");
        assert_eq!(frames[0].body.len(), 120);
        let j = frames[0].json().unwrap();
        assert_eq!(j["aesIvTypes"], "3");
        assert_eq!(j["aesKeyTypes"], "3");
        assert_eq!(j["authAlgorithmTypes"], "7");
        assert_eq!(j["authKeyTypes"], "1");
        assert_eq!(j["integrityTypes"], "1");
    }

    /// 编码回真机字节，逐字节一致。
    #[test]
    fn encodes_back_to_real_bytes() {
        let wire = unhex(REAL_CMD0);
        let (frames, _) = decode(&wire);
        let again = encode(&frames[0]).unwrap();
        assert_eq!(again, wire);
    }

    #[test]
    fn roundtrip_ack() {
        let body = b"{\"result\":\"0\"}".to_vec();
        let wire = encode(&PlainFrame::ack(body.clone())).unwrap();
        assert_eq!(&wire[..4], &[0x03, b'a', b'c', b'k']);
        assert_eq!(wire[4], VALUE_TYPE);
        assert_eq!(&wire[5..9], &(body.len() as u32).to_be_bytes());
        let (frames, used) = decode(&wire);
        assert_eq!(used, wire.len());
        assert_eq!(frames[0], PlainFrame::ack(body));
    }

    #[test]
    fn partial_buffer_waits() {
        let wire = encode(&PlainFrame::cmd(b"{\"a\":1}".to_vec())).unwrap();
        for cut in 1..wire.len() {
            let (frames, used) = decode(&wire[..cut]);
            assert!(frames.is_empty() && used == 0, "截断 {cut} 字节不应解出");
        }
    }

    #[test]
    fn concatenated_frames_decode_in_order() {
        let a = encode(&PlainFrame::cmd(b"{\"a\":1}".to_vec())).unwrap();
        let b = encode(&PlainFrame::ack(b"{\"b\":2}".to_vec())).unwrap();
        let mut both = a.clone();
        both.extend_from_slice(&b);
        let (frames, used) = decode(&both);
        assert_eq!(used, both.len());
        assert_eq!(frames.len(), 2);
        assert_eq!(frames[0].service, "cmd");
        assert_eq!(frames[1].service, "ack");
    }
}
