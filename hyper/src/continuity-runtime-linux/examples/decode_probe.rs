//! 用抓包解出的 ADTS 验证解码吞吐（开发期工具）。
//!
//! 用法：cargo run --release --example decode_probe -- /tmp/probe.aac [chunk_bytes]
//!
//! 目的：确认「按小窗口喂 ADTS」时解码线程能产出完整 PCM，不会越喂越少。

use std::env;
use std::fs;
use std::time::Instant;

use mi_continuity_linux::miplay::media::aac::FfmpegAac;

fn main() -> anyhow::Result<()> {
    let args: Vec<String> = env::args().collect();
    let path = args.get(1).ok_or_else(|| anyhow::anyhow!("usage: decode_probe <in.aac> [chunk]"))?;
    let chunk: usize = args.get(2).and_then(|v| v.parse().ok()).unwrap_or(1024);

    let adts = fs::read(path)?;
    println!("ADTS {} 字节，分块 {chunk} 字节", adts.len());

    let mut dec = FfmpegAac::with_timeouts(
        std::time::Duration::from_millis(10),
        std::time::Duration::from_millis(2),
    )?;
    let started = Instant::now();
    let mut pcm_total = 0usize;
    let mut chunks = 0usize;
    for part in adts.chunks(chunk) {
        let pcm = dec.feed_and_read(part)?;
        pcm_total += pcm.len();
        chunks += 1;
    }
    // 收尾：再排空一次
    pcm_total += dec.feed_and_read(&[])?.len();
    let secs = pcm_total as f64 / 4.0 / 48_000.0;
    println!("喂入 {chunks} 块，PCM {pcm_total} 字节 = {secs:.2} 秒，耗时 {:.2}s", started.elapsed().as_secs_f64());
    Ok(())
}
