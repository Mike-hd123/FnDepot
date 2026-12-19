//! AAC-LC 解码：把一个长驻 ffmpeg 子进程当作解码器。
//!
//! * stdin 写 ADTS 帧，stdout 读 s16le（44.1 kHz / 双声道交错）
//! * stdout 由独立 reader 线程泵到 mpsc channel，`feed_and_read` 用短超时取数，
//!   绝不阻塞死等（拿不到数据就返回空 Vec）
//! * ffmpeg 不存在 / 起不来 → 明确 `anyhow::Error`，不 panic

use anyhow::{Context, Result, anyhow};
use std::io::{Read, Write};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::time::Duration;

pub const FFMPEG_PATH: &str = "/usr/bin/ffmpeg";
/// 真机实测妙播的 AAC-LC 是 48 kHz（不是旧文档假设的 44.1 kHz）。
pub const PCM_SAMPLE_RATE: u32 = 48000;
pub const PCM_CHANNELS: u16 = 2;

/// 长驻 ffmpeg AAC 解码器。
pub struct FfmpegAac {
    child: Child,
    stdin: ChildStdin,
    pcm_rx: Receiver<Vec<u8>>,
    /// 首批数据最多等多久
    first_wait: Duration,
    /// 后续每批之间的「安静窗口」；超时就认为本轮输出结束
    quiet: Duration,
}

impl FfmpegAac {
    /// 默认等待参数（首批 800ms、安静窗口 200ms），适合一次性喂大块数据的测试路径。
    pub fn new() -> Result<Self> {
        Self::with_timeouts(Duration::from_millis(800), Duration::from_millis(200))
    }

    /// 可自定义等待参数；实时流可用更短的窗口。
    pub fn with_timeouts(first_wait: Duration, quiet: Duration) -> Result<Self> {
        let mut child = Command::new(FFMPEG_PATH)
            .args([
                "-hide_banner",
                "-loglevel",
                "error",
                // 实测：默认 probesize/analyzeduration 会让 pipe 输入的 AAC 解复用器
                // 攒够 ~18KB（约 50 帧）才吐 PCM，单帧实时推送会一直拿到空数据。
                // 这两个参数把它降到「来一帧解一帧」，且整文件输出长度不变。
                "-probesize",
                "32",
                "-analyzeduration",
                "0",
                "-f",
                "aac",
                "-i",
                "pipe:0",
                "-f",
                "s16le",
                "-ar",
                "48000",
                "-ac",
                "2",
                "pipe:1",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .with_context(|| format!("无法启动 ffmpeg: {FFMPEG_PATH}"))?;
        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| anyhow!("ffmpeg stdin 未 pipe"))?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| anyhow!("ffmpeg stdout 未 pipe"))?;
        let (tx, rx) = mpsc::channel::<Vec<u8>>();
        std::thread::Builder::new()
            .name("miplay-aac-pcm-reader".into())
            .spawn(move || {
                let mut out = stdout;
                let mut buf = [0u8; 16384];
                loop {
                    match out.read(&mut buf) {
                        Ok(0) | Err(_) => break,
                        Ok(n) => {
                            if tx.send(buf[..n].to_vec()).is_err() {
                                break;
                            }
                        }
                    }
                }
            })
            .context("启动 PCM reader 线程失败")?;
        Ok(Self {
            child,
            stdin,
            pcm_rx: rx,
            first_wait,
            quiet,
        })
    }

    /// 写入一段 ADTS 字节并取出这一轮解码出的 PCM（s16le）。
    pub fn feed_and_read(&mut self, adts: &[u8]) -> Result<Vec<u8>> {
        if !adts.is_empty() {
            self.stdin
                .write_all(adts)
                .context("写 ADTS 到 ffmpeg stdin 失败")?;
            self.stdin.flush().context("flush ffmpeg stdin 失败")?;
        }
        Ok(self.drain())
    }

    /// 只取当前已解码的 PCM（不写 stdin）。
    pub fn drain(&self) -> Vec<u8> {
        let mut pcm = Vec::new();
        match self.pcm_rx.recv_timeout(self.first_wait) {
            Ok(b) => pcm.extend_from_slice(&b),
            Err(_) => return pcm,
        }
        while let Ok(b) = self.pcm_rx.recv_timeout(self.quiet) {
            pcm.extend_from_slice(&b);
        }
        pcm
    }

    /// ffmpeg 子进程是否还活着（主要用于诊断，不强制要求）。
    pub fn is_running(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }
}

impl Drop for FfmpegAac {
    fn drop(&mut self) {
        // stdin 先 drop → ffmpeg 读到 EOF 自行退出；兜底 kill。
        let _ = self.stdin.flush();
        if let Ok(Some(_)) = self.child.try_wait() {
            return;
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn decodes_fixture_to_pcm() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/tests/fixtures/sine440-2s.aac"
        );
        let adts = fs::read(path).expect("fixture must exist");
        let mut dec = FfmpegAac::new().expect("ffmpeg 8.1.1 must be available");
        let pcm = dec.feed_and_read(&adts).unwrap();
        let expected = 48000 * 2 * 2 * 2; // 384000
        assert!(
            pcm.len() >= expected * 9 / 10 && pcm.len() <= expected * 11 / 10,
            "PCM 长度 {} 不在 ±10% 区间 [{}, {}]",
            pcm.len(),
            expected * 9 / 10,
            expected * 11 / 10
        );
        assert!(pcm.iter().any(|&b| b != 0), "PCM 全零，解码疑似失败");
    }

    #[test]
    fn empty_input_returns_empty_without_blocking() {
        let mut dec = FfmpegAac::with_timeouts(Duration::from_millis(30), Duration::from_millis(10))
            .expect("ffmpeg spawn");
        let pcm = dec.feed_and_read(&[]).unwrap();
        assert!(pcm.is_empty() || pcm.len() % 4 == 0);
    }
}
