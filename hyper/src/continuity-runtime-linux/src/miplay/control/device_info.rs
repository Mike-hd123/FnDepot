//! `GetDeviceInfo`（cmd 31 / 0x001f）应答的键值 TLV。
//!
//! 结构（`docs/miplay-native-protocol.md` 第 13 节，帧序来自真机与公开实现交叉核对）：
//!
//! ```text
//! 00 | totalLen:u16 BE | { keyLen:u8 | key | type:u8 | value }*
//! ```
//!
//! value 编码按 type 分：
//! - `0x0c`：`len:u16 BE | UTF-8`
//! - `0x03`：1 字节整数
//!
//! 实例：`07 'channel' 0c 00 06 'center'`。

use anyhow::{Result, anyhow};

/// type 0x0c：`len:u16be | UTF-8`
pub const TYPE_STR: u8 = 0x0c;
/// type 0x03：单字节整数
pub const TYPE_U8: u8 = 0x03;

/// 一个键值项。
#[derive(Debug, Clone)]
pub struct Entry {
    pub key: String,
    pub kind: u8,
    /// TYPE_STR 时是 UTF-8 文本；TYPE_U8 时取第一个字节。
    pub value: Vec<u8>,
}

impl Entry {
    pub fn text(key: impl Into<String>, v: impl AsRef<str>) -> Self {
        Self { key: key.into(), kind: TYPE_STR, value: v.as_ref().as_bytes().to_vec() }
    }
    pub fn number(key: impl Into<String>, v: u8) -> Self {
        Self { key: key.into(), kind: TYPE_U8, value: vec![v] }
    }
}

/// 真机 cmd 31 载荷的前导 3 字节：`00 | totalLen:u16 BE`。
///
/// 真机实测（`capture.pcap` 里第三方桥接发出的 cmd 31，手机侧接受）是
/// `00 00 d0` —— 0x00d0 = 208 = 后面键值表的字节数。早期版本按
/// `00 01 55` 写死（0x0155 = 341），长度与真实表不符；Android 原生命令层
/// 先吃掉这 3 字节再按声明长度交给 DeviceManager.analysisDeviceInfo，
/// 声明长度对不上就会读越界 → 回调 deviceUpdate 而不是 deviceFound，
/// 妙播列表里不出现设备。这里改为按实际表长动态生成。
pub const ENVELOPE_LEN: usize = 3;

/// 真机 bridge 广播的 model 字段原值。改成别的字符串会改变 cmd 31 的字节
/// 长度，未验证过手机是否接受。
pub const DEFAULT_MODEL: &str = "Smart Speaker";

/// 组装 GetDeviceInfo(0x1f) 应答载荷。
///
/// 与真机/公开实现一致的字段顺序；值一律用 type 0x0c（UTF-8）。
pub fn build_device_info(device_id: &str, device_type: &str, model: &str) -> Vec<u8> {
    let entries: [(&str, &str); 13] = [
        ("alonePlayCapacity", "0"),
        ("canAlonePlayCtrl", "0"),
        ("canHeadsetCtrl", "0"),
        ("canRevCtrl", "1"),
        ("channel", ""),
        ("deviceId", device_id),
        ("deviceType", device_type),
        ("model", model),
        ("needAblum", "1"),
        ("needLrc", "1"),
        ("needPos", "1"),
        ("romVersion", ""),
        ("support", "audio"),
    ];
    let items: Vec<Entry> = entries
        .iter()
        .map(|(k, v)| Entry::text(*k, *v))
        .collect();
    encode(&items).expect("静态键值表不会编码失败")
}

/// 组装完整应答载荷。
pub fn encode(entries: &[Entry]) -> Result<Vec<u8>> {
    let mut body = Vec::new();
    for e in entries {
        let kb = e.key.as_bytes();
        if kb.is_empty() || kb.len() > 255 {
            return Err(anyhow!("key 长度非法：{}", e.key));
        }
        body.push(kb.len() as u8);
        body.extend_from_slice(kb);
        body.push(e.kind);
        match e.kind {
            TYPE_STR => {
                if e.value.len() > u16::MAX as usize {
                    return Err(anyhow!("值过长：{}", e.value.len()));
                }
                body.extend_from_slice(&(e.value.len() as u16).to_be_bytes());
                body.extend_from_slice(&e.value);
            }
            TYPE_U8 => body.extend(e.value.first().copied()),
            other => return Err(anyhow!("不支持的 type 0x{other:02x}")),
        }
    }
    let mut out = Vec::with_capacity(ENVELOPE_LEN + body.len());
    out.push(0x00);
    out.extend_from_slice(&(body.len() as u16).to_be_bytes());
    out.extend_from_slice(&body);
    Ok(out)
}

/// 解析（用于校验与调试）。遇到未知 type 即停止。
pub fn decode(p: &[u8]) -> Vec<(String, String)> {
    let mut out = Vec::new();
    let mut i = if p.len() >= ENVELOPE_LEN { ENVELOPE_LEN } else { return out };
    while i < p.len() {
        let klen = p[i] as usize;
        if klen == 0 || i + 1 + klen >= p.len() {
            break;
        }
        let Ok(key) = std::str::from_utf8(&p[i + 1..i + 1 + klen]) else { break };
        let ty = p[i + 1 + klen];
        match ty {
            TYPE_STR => {
                if i + 3 + klen + 1 > p.len() {
                    break;
                }
                let vlen = u16::from_be_bytes([p[i + 2 + klen], p[i + 3 + klen]]) as usize;
                let vs = i + 4 + klen;
                if vs + vlen > p.len() {
                    break;
                }
                out.push((
                    key.to_string(),
                    String::from_utf8_lossy(&p[vs..vs + vlen]).into_owned(),
                ));
                i = vs + vlen;
            }
            TYPE_U8 => {
                if i + 2 + klen >= p.len() {
                    break;
                }
                out.push((key.to_string(), p[i + 2 + klen].to_string()));
                i += 3 + klen;
            }
            _ => break,
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 公开实现里给出的实测样例必须能双向对上。
    #[test]
    fn matches_known_sample() {
        let entries = vec![
            Entry::text("channel", "center"),
            Entry::text("deviceType", "4"),
        ];
        let p = encode(&entries).unwrap();
        // 00 | totalLen | 07 channel 0c 0006 center | 0a deviceType 0c 0001 4
        assert_eq!(p[0], 0x00);
        assert_eq!(u16::from_be_bytes([p[1], p[2]]) as usize, p.len() - 3);
        assert_eq!(p[3], 0x07);
        assert_eq!(&p[4..11], b"channel");
        assert_eq!(p[11], TYPE_STR);
        assert_eq!(&p[12..14], &[0x00, 0x06]);
        assert_eq!(&p[14..20], b"center");
        let kv = decode(&p);
        assert_eq!(kv[0], ("channel".into(), "center".into()));
        assert_eq!(kv[1], ("deviceType".into(), "4".into()));
    }

    #[test]
    fn number_entry_roundtrips() {
        let p = encode(&[Entry::number("groupId", 7)]).unwrap();
        assert_eq!(decode(&p), vec![("groupId".to_string(), "7".to_string())]);
    }

    /// 前导 3 字节是 `00 | totalLen:u16 BE`，且 decode 会跳过它再读表。
    #[test]
    fn device_info_has_length_envelope_and_required_keys() {
        let p = build_device_info("CAC", "4", DEFAULT_MODEL);
        assert_eq!(p[0], 0x00);
        assert_eq!(u16::from_be_bytes([p[1], p[2]]) as usize, p.len() - ENVELOPE_LEN);
        let kv = decode(&p);
        let m: std::collections::HashMap<_, _> = kv.into_iter().collect();
        assert_eq!(m["deviceId"], "CAC");
        assert_eq!(m["deviceType"], "4");
        assert_eq!(m["model"], DEFAULT_MODEL);
        assert_eq!(m["canRevCtrl"], "1");
        assert_eq!(m["support"], "audio");
        assert_eq!(m.len(), 13);
    }

    /// 真机抓包逐字节复现：`capture.pcap` 里 NAS→手机 的 cmd 31 明文载荷，
    /// 手机侧接受并继续投流。共 211 字节，前 3 字节 `00 00 d0`。
    #[test]
    fn reproduces_real_capture_body_byte_for_byte() {
        let expect = concat!(
            "0000d011616c6f6e65506c617943617061636974790c0001301063616e416c6f",
            "6e65506c61794374726c0c0001300e63616e486561647365744374726c0c0001",
            "300a63616e5265764374726c0c000131076368616e6e656c0c00000864657669",
            "636549640c000352366a0a646576696365547970650c000134056d6f64656c0c",
            "000d536d61727420537065616b6572096e65656441626c756d0c000131076e65",
            "65644c72630c000131076e656564506f730c0001310a726f6d56657273696f6e",
            "0c000007737570706f72740c0005617564696f",
        );
        let got = build_device_info("R6j", "4", DEFAULT_MODEL);
        let got_hex: String = got.iter().map(|b| format!("{b:02x}")).collect();
        assert_eq!(got_hex, expect);
        assert_eq!(got.len(), 211);
        assert_eq!(&got[..3], &[0x00, 0x00, 0xd0]);
    }

    #[test]
    fn rejects_unknown_type() {
        assert!(encode(&[Entry { key: "x".into(), kind: 0x99, value: vec![1] }]).is_err());
    }
}
