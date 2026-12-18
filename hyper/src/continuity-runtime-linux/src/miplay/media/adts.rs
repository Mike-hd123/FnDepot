//! ADTS（Audio Data Transport Stream）帧解析，AAC-LC 裸流载体。
//!
//! 完全按公开 AAC/ADTS 规范实现，无第三方代码。解析 7 字节定长头，支持
//! MPEG-2 / MPEG-4 两种版本，采样率表覆盖 index 0..=12。

use anyhow::{Result, anyhow};

/// 采样频率索引 → Hz。index 0..=12 为规范定义值；13/14 保留，15 = 60000。
pub const SAMPLE_RATES: [u32; 16] = [
    96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350,
    0, // 13: reserved
    0, // 14: reserved
    60000,
];

/// 解析出来的 ADTS 固定头（不含 CRC）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AdtsHeader {
    /// MPEG 版本：0 = MPEG-4, 1 = MPEG-2
    pub mpeg_version_id: u8,
    /// 0 = AAC Main, 1 = AAC LC, 2 = AAC SSR, 3 = AAC LTP
    pub profile: u8,
    pub sampling_frequency_index: u8,
    pub channel_configuration: u8,
    /// 整帧长度（含 7 字节头，若有 CRC 则含 2 字节 CRC）
    pub frame_length: usize,
    /// 帧内 RAW 数据块数（实际块数 = 此值 + 1）
    pub number_of_raw_data_blocks: u8,
    /// 0 = CRC 存在（头后跟 2 字节 CRC），1 = 无 CRC
    pub protection_absent: u8,
}

impl AdtsHeader {
    pub fn sample_rate(&self) -> Result<u32> {
        let i = self.sampling_frequency_index as usize;
        if i >= SAMPLE_RATES.len() || SAMPLE_RATES[i] == 0 {
            return Err(anyhow!(
                "unsupported/reserved sampling_frequency_index {}",
                self.sampling_frequency_index
            ));
        }
        Ok(SAMPLE_RATES[i])
    }
}

/// 从一个切片解析 7 字节 ADTS 头。同步字必须是 `0xFFF` 且 layer == 0。
pub fn parse_header(buf: &[u8]) -> Result<AdtsHeader> {
    if buf.len() < 7 {
        return Err(anyhow!("ADTS header needs 7 bytes, got {}", buf.len()));
    }
    let b = &buf[..7];
    if b[0] != 0xFF || (b[1] & 0xF0) != 0xF0 {
        return Err(anyhow!("ADTS syncword mismatch: {:02x} {:02x}", b[0], b[1]));
    }
    let layer = (b[1] >> 1) & 0x03;
    if layer != 0 {
        return Err(anyhow!("ADTS layer field must be 00, got {layer}"));
    }
    let frame_length = (((b[3] & 0x03) as usize) << 11)
        | ((b[4] as usize) << 3)
        | (((b[5] & 0xE0) as usize) >> 5);
    if frame_length < 7 {
        return Err(anyhow!("ADTS frame_length {frame_length} < 7"));
    }
    Ok(AdtsHeader {
        mpeg_version_id: (b[1] >> 3) & 0x01,
        profile: (b[2] >> 6) & 0x03,
        sampling_frequency_index: (b[2] >> 2) & 0x0F,
        channel_configuration: (((b[2] & 0x01) << 2) | ((b[3] >> 6) & 0x03)) as u8,
        frame_length,
        number_of_raw_data_blocks: b[6] & 0x03,
        protection_absent: b[1] & 0x01,
    })
}

/// 是否看起来像 ADTS 帧头（用于解密后/明文路径的二选一判定）。
pub fn looks_like_adts(buf: &[u8]) -> bool {
    buf.len() >= 7 && buf[0] == 0xFF && (buf[1] & 0xF0) == 0xF0 && ((buf[1] >> 1) & 0x03) == 0
}

/// 一帧完整的 ADTS 帧（含头，也可能含 CRC），以及解析出的头。
#[derive(Debug, Clone)]
pub struct AdtsFrame {
    pub header: AdtsHeader,
    pub bytes: Vec<u8>,
}

/// 从字节流切出所有**完整** ADTS 帧。
///
/// 返回 `(frames, consumed)`：`frames` 是按顺序的完整帧，`consumed` 是本轮消费掉的
/// 字节数（含被跳过的非 ADTS 垃圾字节）。调用方应把 `buf[consumed..]` 留在缓冲里，
/// 等下一批数据到来再调用本函数——不完整的尾巴不会被丢弃。
///
/// 注意：同步字之后的头若非法（layer != 0 / frame_length < 7），视为垃圾跳 1 字节，
/// 继续寻找下一个同步字；这样对密文误判成明文的情况也有韧性。
pub fn split_frames(buf: &[u8]) -> (Vec<AdtsFrame>, usize) {
    let mut frames = Vec::new();
    let mut i = 0usize;
    while i + 2 <= buf.len() {
        if buf[i] != 0xFF || (buf[i + 1] & 0xF0) != 0xF0 {
            i += 1;
            continue;
        }
        if i + 7 > buf.len() {
            break; // 头都不完整，留尾巴
        }
        let header = match parse_header(&buf[i..i + 7]) {
            Ok(h) => h,
            Err(_) => {
                i += 1;
                continue;
            }
        };
        if i + header.frame_length > buf.len() {
            break; // 帧不完整，留尾巴
        }
        frames.push(AdtsFrame {
            header: header.clone(),
            bytes: buf[i..i + header.frame_length].to_vec(),
        });
        i += header.frame_length;
    }
    (frames, i)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn fixture() -> Vec<u8> {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/tests/fixtures/sine440-2s.aac"
        );
        fs::read(path).expect("fixture sine440-2s.aac must exist")
    }

    #[test]
    fn sample_rate_table_is_complete_0_to_12() {
        let expected = [
            96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000,
            7350,
        ];
        for (i, e) in expected.iter().enumerate() {
            assert_eq!(SAMPLE_RATES[i], *e, "index {i}");
        }
    }

    #[test]
    fn splits_fixture_into_complete_frames() {
        let data = fixture();
        let (frames, consumed) = split_frames(&data);
        assert!(frames.len() > 50, "expected >50 frames, got {}", frames.len());
        assert_eq!(consumed, data.len(), "应消费整个文件（无残留尾巴）");
        let total: usize = frames.iter().map(|f| f.bytes.len()).sum();
        assert_eq!(total, data.len(), "切片总长必须等于文件长度");
        for f in &frames {
            assert_eq!(f.bytes.len(), f.header.frame_length);
            assert_eq!(f.header.sampling_frequency_index, 4); // 44100
            assert_eq!(f.header.sample_rate().unwrap(), 44100);
            assert_eq!(f.header.channel_configuration, 2);
        }
    }

    #[test]
    fn partial_tail_is_kept_for_next_call() {
        let data = fixture();
        let (frames_all, _) = split_frames(&data);
        assert!(!frames_all.is_empty());
        let first_len = frames_all[0].bytes.len();
        let cut = first_len + 4; // 一整帧 + 下一帧的前 4 字节
        let (frames, consumed) = split_frames(&data[..cut]);
        assert_eq!(frames.len(), 1);
        assert_eq!(consumed, first_len);
        // 残留尾巴加上后半段，应能恢复剩余全部帧
        let rest = &data[consumed..];
        let rest_frames = split_frames(rest).0;
        assert_eq!(rest_frames.len(), frames_all.len() - 1);
        assert_eq!(&rest_frames[0].bytes, &frames_all[1].bytes);
    }

    #[test]
    fn parse_header_rejects_bad_syncword() {
        assert!(parse_header(&[0x00; 7]).is_err());
        assert!(!looks_like_adts(&[0x00; 7]));
    }
}
