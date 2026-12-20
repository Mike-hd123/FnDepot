//! MiPlay 媒体层：加密媒体帧 → CBC 解密 → ADTS 分帧 → AAC-LC 解码 → s16le PCM。
//!
//! * [`cbc`]  — 手写 AES-CBC 解密 + 宽松 PKCS#7 去填充（不新增依赖）
//! * [`adts`] — ADTS 头解析与流分帧（保留不完整尾巴）
//! * [`aac`]  — 长驻 ffmpeg 子进程解码 AAC-LC
//!
//! `key` 的来源不在本层职责内：抓包中从未出现 `SetMirrorKey`，真实来源未知，
//! 本层只提供可注入 key 的 API，不假设 key 怎么来。

pub mod aac;
pub mod adts;
pub mod cbc;
pub mod rtsp;
pub mod ts;

use anyhow::{Result, anyhow};
use cbc::decrypt_cbc;

/// 一条媒体帧解密 + 解码后的结果。
#[derive(Debug, Clone, Default)]
pub struct DecodedAudio {
    /// s16le，双声道交错
    pub pcm: Vec<u8>,
    /// 通常 48000
    pub sample_rate: u32,
    /// 通常 2
    pub channels: u16,
}

/// 有状态解码器：连续喂入媒体帧，产出 PCM。
pub struct MediaDecoder {
    key: Vec<u8>,
    iv: Vec<u8>,
    decoder: aac::FfmpegAac,
    /// 不足一帧的 ADTS 尾巴，等下一批拼上再解
    adts_buf: Vec<u8>,
}

impl MediaDecoder {
    /// 明文媒体流（真机实测：妙播的媒体载荷就是裸 MPEG-TS，不加密）。
    /// 这种模式下只能调 [`Self::push_adts`]，调 `push_encrypted` 会报错。
    pub fn new_plaintext() -> Result<Self> {
        let decoder = aac::FfmpegAac::new()?;
        Ok(Self {
            key: Vec::new(),
            iv: Vec::new(),
            decoder,
            adts_buf: Vec::new(),
        })
    }

    /// 明文实时流：不解密，且把 PCM 读取窗口调短。
    ///
    /// 默认窗口是「首批 800ms + 每批 200ms 安静期」，那是给一次性喂大块数据的
    /// 离线路径用的；实时推流用它会让解码线程永远追不上，PCM 越积越少。
    pub fn new_plaintext_rt() -> Result<Self> {
        let decoder = aac::FfmpegAac::with_timeouts(
            std::time::Duration::from_millis(10),
            std::time::Duration::from_millis(2),
        )?;
        Ok(Self {
            key: Vec::new(),
            iv: Vec::new(),
            decoder,
            adts_buf: Vec::new(),
        })
    }

    /// 是否为明文媒体模式（无 AES-CBC）。
    pub fn is_plaintext(&self) -> bool {
        self.key.is_empty()
    }

    /// `key` 长度必须是 16/24/32；`iv` 长度 16。返回 Err 表示参数非法。
    pub fn new(key: &[u8], iv: &[u8]) -> Result<Self> {
        if !matches!(key.len(), 16 | 24 | 32) {
            return Err(anyhow!("invalid AES key length {}, expected 16/24/32", key.len()));
        }
        if iv.len() != 16 {
            return Err(anyhow!("invalid AES-CBC IV length {}, expected 16", iv.len()));
        }
        let decoder = aac::FfmpegAac::new()?;
        Ok(Self {
            key: key.to_vec(),
            iv: iv.to_vec(),
            decoder,
            adts_buf: Vec::new(),
        })
    }

    /// 用自定义 PCM 读取超时构造（实时流可缩短等待窗口）。
    pub fn with_timeouts(
        key: &[u8],
        iv: &[u8],
        first_wait: std::time::Duration,
        quiet: std::time::Duration,
    ) -> Result<Self> {
        if !matches!(key.len(), 16 | 24 | 32) {
            return Err(anyhow!("invalid AES key length {}, expected 16/24/32", key.len()));
        }
        if iv.len() != 16 {
            return Err(anyhow!("invalid AES-CBC IV length {}, expected 16", iv.len()));
        }
        let decoder = aac::FfmpegAac::with_timeouts(first_wait, quiet)?;
        Ok(Self {
            key: key.to_vec(),
            iv: iv.to_vec(),
            decoder,
            adts_buf: Vec::new(),
        })
    }

    /// 喂入一段「加密的」媒体载荷：若看起来已是 ADTS（明文路径）直接走分帧；
    /// 否则按 AES-CBC 解密后再分帧。
    pub fn push_encrypted(&mut self, payload: &[u8]) -> Result<DecodedAudio> {
        let plain = if adts::looks_like_adts(payload) {
            payload.to_vec()
        } else if self.is_plaintext() {
            // 明文模式没有 key：数据不是 ADTS 说明调用方喂错了东西，
            // 直接报错比拿空 key 去解密更清楚。
            return Err(anyhow!(
                "plaintext media mode: payload is not ADTS ({} bytes); use push_adts",
                payload.len()
            ));
        } else {
            decrypt_cbc(&self.key, &self.iv, payload)?
        };
        self.feed(&plain)
    }

    /// 直接喂 ADTS 字节（用于测试与明文路径）。
    pub fn push_adts(&mut self, adts: &[u8]) -> Result<DecodedAudio> {
        self.feed(adts)
    }

    fn feed(&mut self, bytes: &[u8]) -> Result<DecodedAudio> {
        self.adts_buf.extend_from_slice(bytes);
        let (frames, consumed) = adts::split_frames(&self.adts_buf);
        let mut to_decode = Vec::new();
        for f in &frames {
            to_decode.extend_from_slice(&f.bytes);
        }
        if consumed > 0 {
            self.adts_buf.drain(..consumed);
        }
        let pcm = self.decoder.feed_and_read(&to_decode)?;
        Ok(DecodedAudio {
            pcm,
            sample_rate: aac::PCM_SAMPLE_RATE,
            channels: aac::PCM_CHANNELS,
        })
    }

    /// 当前缓冲里未成帧的 ADTS 尾巴长度（诊断用）。
    pub fn buffered_adts_bytes(&self) -> usize {
        self.adts_buf.len()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use aes::cipher::{BlockEncrypt, KeyInit};
    use aes::{Aes128, Block};
    use std::fs;

    fn fixture() -> Vec<u8> {
        fs::read(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/tests/fixtures/sine440-2s.aac"
        ))
        .unwrap()
    }

    #[test]
    fn new_rejects_bad_params() {
        assert!(MediaDecoder::new(&[0u8; 15], &[0u8; 16]).is_err());
        assert!(MediaDecoder::new(&[0u8; 16], &[0u8; 15]).is_err());
        assert!(MediaDecoder::new(&[0u8; 16], &[0u8; 16]).is_ok());
    }

    #[test]
    fn push_adts_decodes_fixture() {
        let data = fixture();
        let mut dec = MediaDecoder::new(&[0u8; 16], &[0u8; 16]).unwrap();
        let out = dec.push_adts(&data).unwrap();
        assert_eq!(out.sample_rate, 48000);
        assert_eq!(out.channels, 2);
        assert!(out.pcm.len() > 300_000, "PCM too short: {}", out.pcm.len());
        assert!(out.pcm.iter().any(|&b| b != 0));
    }

    #[test]
    fn push_encrypted_handles_cbc_and_plaintext() {
        let data = fixture();
        let (frames, _) = adts::split_frames(&data);
        let first = &frames[0].bytes;

        // 用同样一把 key/iv 把一整帧按 CBC + PKCS#7 加密
        let key = [0x2bu8, 0x7e, 0x15, 0x16, 0x28, 0xae, 0xd2, 0xa6, 0xab, 0xf7, 0x15, 0x88, 0x09, 0xcf, 0x4f, 0x3c];
        let iv = [0u8; 16];
        let pad = 16 - (first.len() % 16);
        let mut plain = first.clone();
        plain.extend(std::iter::repeat_n(pad as u8, pad));
        let enc = Aes128::new_from_slice(&key).unwrap();
        let mut prev = Block::clone_from_slice(&iv);
        let mut ct = Vec::with_capacity(plain.len());
        for chunk in plain.chunks_exact(16) {
            let mut b = Block::clone_from_slice(chunk);
            for j in 0..16 {
                b[j] ^= prev[j];
            }
            enc.encrypt_block(&mut b);
            ct.extend_from_slice(&b);
            prev.copy_from_slice(&b);
        }

        let mut dec = MediaDecoder::new(&key, &iv).unwrap();
        let out = dec.push_encrypted(&ct).unwrap();
        assert!(!out.pcm.is_empty(), "CBC 路径应解码出 PCM");
        assert!(out.pcm.iter().any(|&b| b != 0));

        // 明文 ADTS 也走同一入口
        let mut dec2 = MediaDecoder::new(&key, &iv).unwrap();
        let out2 = dec2.push_encrypted(first).unwrap();
        assert!(!out2.pcm.is_empty(), "明文 ADTS 路径应解码出 PCM");
    }

    #[test]
    fn partial_frame_is_buffered() {
        let data = fixture();
        let (frames, _) = adts::split_frames(&data);
        let first = &frames[0].bytes;
        let mut dec = MediaDecoder::new(&[0u8; 16], &[0u8; 16]).unwrap();
        let head = dec.push_adts(&first[..7]).unwrap();
        assert!(head.pcm.is_empty());
        assert!(dec.buffered_adts_bytes() > 0);
        let rest = dec.push_adts(&first[7..]).unwrap();
        assert!(!rest.pcm.is_empty());
        assert_eq!(dec.buffered_adts_bytes(), 0);
    }
}
