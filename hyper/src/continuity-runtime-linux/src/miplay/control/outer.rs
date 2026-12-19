//! 8899 控制通道的 **9 字节外层包裹**：TCP 载荷上每帧前面的头。
//!
//! 事实来源：真机取样 `bridge.log` 的 `protocol_trace`（见
//! `docs/miplay-native-protocol.md` 第 7 节）。包裹布局：
//!
//! ```text
//! offset 0..2   u16 LE = 0x0024（实测固定值，语义未定）
//! offset 2..4   u16 LE = 命令字，word = cid | ((outer + 1) << 8)
//! offset 4..8   u32 LE = 递增计数（每帧 +1，语义未定）
//! offset 8      u8     = 后随 wire_body 的字节数
//! offset 9..            wire_body
//! ```
//!
//! 命令字的拆法由两个样本交叉验证：
//!
//! | 样本 | cid | outer | word | word&0xff | (word>>8)-1 |
//! |---|---|---|---|---|---|
//! | cmd=54 | 54 | 0  | 0x0136 | 0x36 = 54 | 0x01-1 = 0 ✓ |
//! | cmd=0  | 0  | 20 | 0x1500 | 0x00 = 0  | 0x15-1 = 20 ✓ |
//!
//! 注意：`body_len` 是**单字节**，所以单帧 wire_body 上限 255 字节。实测最大值 233
//! （cmd=31），符合该上限。

use anyhow::anyhow;

/// 外层包裹固定标签。
pub const OUTER_TAG: [u8; 2] = [0x24, 0x00];
/// 外层包裹长度。
pub const OUTER_LEN: usize = 9;
/// 单帧 wire_body 上限（长度字段是单字节）。
pub const MAX_BODY: usize = 255;

/// 解出的外层头。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OuterHeader {
    pub cid: u16,
    pub outer: u8,
    pub count: u32,
    pub body_len: usize,
}

/// 解析外层头。数据不足或标签不匹配时返回 `None`。
pub fn decode(buf: &[u8]) -> Option<OuterHeader> {
    if buf.len() < OUTER_LEN {
        return None;
    }
    if buf[0..2] != OUTER_TAG {
        return None;
    }
    let word = u16::from_le_bytes([buf[2], buf[3]]);
    let count = u32::from_le_bytes([buf[4], buf[5], buf[6], buf[7]]);
    Some(OuterHeader {
        cid: (word & 0xff) as u16,
        outer: ((word >> 8) as u8).wrapping_sub(1),
        count,
        body_len: buf[8] as usize,
    })
}

/// 从缓冲区取出 `(头, wire_body, 已消费字节数)`。数据不完整返回 `None`。
pub fn take(buf: &[u8]) -> Option<(OuterHeader, Vec<u8>, usize)> {
    let head = decode(buf)?;
    let total = OUTER_LEN + head.body_len;
    if buf.len() < total {
        return None;
    }
    Some((head, buf[OUTER_LEN..total].to_vec(), total))
}

/// 编码一帧。
pub fn encode(cid: u16, outer: u8, count: u32, body: &[u8]) -> anyhow::Result<Vec<u8>> {
    if body.len() > MAX_BODY {
        return Err(anyhow!(
            "wire_body 超过 {} 字节上限（实际 {}）",
            MAX_BODY,
            body.len()
        ));
    }
    let word: u16 = (cid & 0xff) | ((outer.wrapping_add(1) as u16) << 8);
    let mut out = Vec::with_capacity(OUTER_LEN + body.len());
    out.extend_from_slice(&OUTER_TAG);
    out.extend_from_slice(&word.to_le_bytes());
    out.extend_from_slice(&count.to_le_bytes());
    out.push(body.len() as u8);
    out.extend_from_slice(body);
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splits_word_like_capture() {
        // cmd=54 outer=0 → word 0x0136
        let h = decode(&[0x24, 0x00, 0x36, 0x01, 0x00, 0x00, 0x00, 0x00, 12]).unwrap();
        assert_eq!((h.cid, h.outer, h.body_len), (54, 0, 12));

        // cmd=0 outer=20 → word 0x1500
        let h = decode(&[0x24, 0x00, 0x00, 0x15, 0x01, 0x00, 0x00, 0x00, 129]).unwrap();
        assert_eq!((h.cid, h.outer, h.body_len), (0, 20, 129));

        // cmd=2 outer=20
        let h = decode(&[0x24, 0x00, 0x02, 0x15, 0x09, 0x00, 0x00, 0x00, 73]).unwrap();
        assert_eq!((h.cid, h.outer, h.body_len), (2, 20, 73));
    }

    #[test]
    fn rejects_short_or_wrong_tag() {
        assert!(decode(&[0x24, 0x00, 0x36]).is_none());
        assert!(decode(&[0x00, 0x00, 0x36, 0x01, 0, 0, 0, 0, 1]).is_none());
    }

    #[test]
    fn roundtrip_encode_decode() {
        let body = vec![0xABu8; 129];
        let wire = encode(0, 20, 7, &body).unwrap();
        assert_eq!(wire.len(), OUTER_LEN + 129);
        let (h, got, used) = take(&wire).unwrap();
        assert_eq!((h.cid, h.outer, h.count, h.body_len), (0, 20, 7, 129));
        assert_eq!(got, body);
        assert_eq!(used, wire.len());
    }

    #[test]
    fn rejects_oversize_body() {
        assert!(encode(1, 0, 0, &vec![0u8; MAX_BODY + 1]).is_err());
    }

    #[test]
    fn partial_buffer_waits() {
        let wire = encode(34, 0, 0, &[1, 2, 3]).unwrap();
        for cut in 1..wire.len() {
            assert!(take(&wire[..cut]).is_none(), "截断 {cut} 字节不应解出");
        }
    }
}
