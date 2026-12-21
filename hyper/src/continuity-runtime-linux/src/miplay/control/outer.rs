//! 8899 控制通道的 **9 字节外层包裹**：每帧 wire_body 前面的头。
//!
//! 结构由真机抓包字节直接确认（`/vol2/1000/workspace/miplay-sample/capture.pcap`
//! 里第三方桥接发出的原始 TCP 流，见 `docs/miplay-native-protocol.md` 第 9 节）：
//!
//! ```text
//! offset 0      u8      = 0x24（固定）
//! offset 1      u8      = outer_type：普通帧 0，能力协商（cmd 0/1）0x14=20
//! offset 2..4   u16 LE  = 命令字本身（cmd 40 → 28 00，cmd 54 → 36 00）
//! offset 4..8   u32 LE  = 计数（语义未定；实测 out 方向出现 0/4/5/6/7）
//! offset 8      u8      = 后随 wire_body 字节数（≤255，实测最大 233）
//! offset 9..            wire_body
//! ```
//!
//! 实测样本（NAS → 手机，out 方向）：
//!
//! ```text
//! 24 00 28 00 04 00 00 00 0e 30 39 34 33 39 33 34 33 30 37 39 36 37 30   cmd 40（did）
//! 24 00 22 00 05 00 00 00 07 04 6d 6f 64 65 03 02                        cmd 34（mode=2）
//! 24 14 01 00 01 00 00 00 8c 03 61 63 6b 1e 00 00 00 78 ...              cmd 1（ack）
//! ```
//!
//! **注意**：早期版本把 offset 2..4 当成 `cid | ((outer+1)<<8)` 的打包字，
//! 于是回 cmd 40 时发出 `24 00 28 01` —— offset 3 应为 `00` 却写成 `01`，
//! 手机收到后不认这个帧，握手在 cmd 41 之后直接断开。

use anyhow::anyhow;

/// 外层包裹首字节。
pub const OUTER_TAG: u8 = 0x24;
/// 外层包裹长度。
pub const OUTER_LEN: usize = 9;
/// 单帧 wire_body 上限（长度字段是单字节）。
pub const MAX_BODY: usize = 255;
/// 普通帧的 outer_type。
pub const OUTER_TYPE_NORMAL: u8 = 0x00;
/// 能力协商与 SafetyAuth 帧（cmd 0..3）的 outer_type。
pub const OUTER_TYPE_CAPS: u8 = 0x14;
/// cmd 22 / 23 的 outer_type。
pub const OUTER_TYPE_SYNC: u8 = 4;

/// 解出的外层头。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OuterHeader {
    pub outer_type: u8,
    pub cid: u16,
    pub count: u32,
    pub body_len: usize,
}

/// 命令字 → outer_type，按真机全量统计（`docs/miplay-native-protocol.md` 第 11.7 节）。
///
/// ```text
/// cmd 0 / 1     = 0x14（能力协商，明文）
/// cmd 2 / 3     = 0x14（SafetyAuth，加密）  ← 曾经错按 0 发，手机收到直接断开
/// cmd 22 / 23   = 4
/// 其余          = 0
/// ```
pub fn outer_type_for(cid: u16) -> u8 {
    match cid {
        0 | 1 | 2 | 3 => OUTER_TYPE_CAPS,
        22 | 23 => OUTER_TYPE_SYNC,
        _ => OUTER_TYPE_NORMAL,
    }
}

/// 解析外层头。首字节不是 0x24 或长度不足返回 `None`。
pub fn decode(buf: &[u8]) -> Option<OuterHeader> {
    if buf.len() < OUTER_LEN || buf[0] != OUTER_TAG {
        return None;
    }
    // 手机发来的帧 offset[3] 常带一个 0x01 标志位（in 方向），不是 cid 高位。
    // 之前按 u16 LE 读，把 cmd 6 读成 262、cmd 26 读成 282、cmd 86 读成 342，
    // FIXED_REPLY_OF 表（6→7 / 26→27 / 86→87）全部匹配不上，手机心跳和查询
    // 一律无应答，40 秒后发 wfd_trigger_method: TEARDOWN。原版 mixplay 正确
    // 按单字节 cid 解析。cid 取低字节，屏蔽该标志位。
    Some(OuterHeader {
        outer_type: buf[1],
        cid: buf[2] as u16,
        count: u32::from_le_bytes([buf[4], buf[5], buf[6], buf[7]]),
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

/// 编码一帧。outer_type 由调用方决定，或用 [`outer_type_for`]。
pub fn encode(cid: u16, outer_type: u8, count: u32, body: &[u8]) -> anyhow::Result<Vec<u8>> {
    if body.len() > MAX_BODY {
        return Err(anyhow!(
            "wire_body 超过 {} 字节上限（实际 {}）",
            MAX_BODY,
            body.len()
        ));
    }
    let mut out = Vec::with_capacity(OUTER_LEN + body.len());
    out.push(OUTER_TAG);
    out.push(outer_type);
    out.extend_from_slice(&cid.to_le_bytes());
    out.extend_from_slice(&count.to_le_bytes());
    out.push(body.len() as u8);
    out.extend_from_slice(body);
    Ok(out)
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

    /// 真机抓包：NAS→手机 的 cmd 40 帧头 + did body 前缀。
    #[test]
    fn matches_real_capture_cmd40() {
        let raw = unhex("24002800040000000e3039343339333433303739363730");
        let (h, body, used) = take(&raw).unwrap();
        assert_eq!(h.outer_type, 0);
        assert_eq!(h.cid, 40);
        assert_eq!(h.count, 4);
        assert_eq!(h.body_len, 14);
        assert_eq!(body, b"09439343079670".to_vec());
        assert_eq!(used, raw.len());

        // 原样编回来必须逐字节一致
        let again = encode(40, OUTER_TYPE_NORMAL, 4, b"09439343079670").unwrap();
        assert_eq!(again, raw);
    }

    /// 真机抓包：NAS→手机 的 cmd 34（mode=2）帧。
    #[test]
    fn matches_real_capture_cmd34_mode() {
        let raw = unhex("240022000500000007046d6f64650302");
        let (h, body, used) = take(&raw).unwrap();
        assert_eq!((h.outer_type, h.cid, h.count, h.body_len), (0, 34, 5, 7));
        assert_eq!(body, vec![0x04, b'm', b'o', b'd', b'e', 0x03, 0x02]);
        assert_eq!(used, raw.len());
        assert_eq!(encode(34, OUTER_TYPE_NORMAL, 5, &body).unwrap(), raw);
    }

    /// 真机抓包：能力协商 ack 帧用 0x14 outer_type。
    #[test]
    fn caps_frames_use_outer_type_20() {
        assert_eq!(outer_type_for(0), OUTER_TYPE_CAPS);
        assert_eq!(outer_type_for(1), OUTER_TYPE_CAPS);
        assert_eq!(outer_type_for(2), OUTER_TYPE_CAPS);
        assert_eq!(outer_type_for(3), OUTER_TYPE_CAPS);
        assert_eq!(outer_type_for(22), OUTER_TYPE_SYNC);
        assert_eq!(outer_type_for(23), OUTER_TYPE_SYNC);
        assert_eq!(outer_type_for(34), OUTER_TYPE_NORMAL);
        assert_eq!(outer_type_for(54), OUTER_TYPE_NORMAL);

        let head = unhex("24140100010000008c");
        let h = decode(&head).unwrap();
        assert_eq!((h.outer_type, h.cid, h.count, h.body_len), (0x14, 1, 1, 140));
    }

    #[test]
    fn phone_inbound_frames_parse() {
        // 手机→NAS 的 cmd 54
        let raw = unhex("24003600000000000c332e312e3630333035313600");
        let (h, body, used) = take(&raw).unwrap();
        assert_eq!((h.outer_type, h.cid, h.count, h.body_len), (0, 54, 0, 12));
        assert_eq!(body, b"3.1.6030516\0".to_vec());
        assert_eq!(used, raw.len());
    }

    #[test]
    fn rejects_bad_tag_and_short() {
        assert!(decode(&[0x00, 0x00, 0x36, 0x00, 0, 0, 0, 0, 1]).is_none());
        assert!(decode(&[0x24, 0x00, 0x36]).is_none());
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
