//! 用真机抓到的媒体载荷验证 MPEG-TS 解复用（开发期工具，不参与打包）。
//!
//! 用法：
//! ```text
//! cargo run --release --example ts_probe -- /path/to/media_raw.bin [/tmp/out.aac]
//! ```
//!
//! `media_raw.bin` 来自 `tcpdump -r capture.pcap -w media.pcap "tcp port 54652"`
//! 后按 TCP seq 排序拼接的载荷（手机 → NAS 方向）。

use std::env;
use std::fs;
use std::io::Write;
use std::process::Command;

use mi_continuity_linux::miplay::media::ts::TsDemuxer;

fn main() -> anyhow::Result<()> {
    let args: Vec<String> = env::args().collect();
    let input = args
        .get(1)
        .ok_or_else(|| anyhow::anyhow!("usage: ts_probe <media_raw.bin> [out.aac]"))?;
    let out_path = args
        .get(2)
        .cloned()
        .unwrap_or_else(|| "/tmp/ts_probe_out.aac".to_string());

    let raw = fs::read(input)?;
    println!("输入 {} 字节", raw.len());

    let mut demux = TsDemuxer::new();
    let mut adts = Vec::new();
    // 按 16 KB 切片喂入，模拟真实 TCP 到达节奏
    for chunk in raw.chunks(16 * 1024) {
        adts.extend_from_slice(&demux.push(chunk));
    }
    adts.extend_from_slice(&demux.flush());

    let st = demux.stats();
    println!("TS 包      : {}", st.packets);
    println!("PAT 命中   : {}", st.pat_seen);
    println!("PMT 命中   : {}", st.pmt_seen);
    println!("音频包     : {}", st.audio_packets);
    println!("丢弃字节   : {}", st.dropped_bytes);
    println!("PMT PID    : {:?}", demux.pmt_pid().map(|p| format!("0x{p:04x}")));
    println!("音频 PID   : {:?}", demux.audio_pid().map(|p| format!("0x{p:04x}")));
    println!("ADTS 字节  : {} ({} KB)", adts.len(), adts.len() / 1024);

    if adts.is_empty() {
        anyhow::bail!("没有解出任何 ADTS");
    }
    let mut f = fs::File::create(&out_path)?;
    f.write_all(&adts)?;
    f.sync_all()?;
    println!("ADTS 已写出: {out_path}");

    // 用 ffmpeg 解码，核对采样率/声道/时长
    let out = Command::new("/usr/bin/ffmpeg")
        .args([
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "aac",
            "-i",
            &out_path,
            "-ar",
            "48000",
            "-ac",
            "2",
            "-f",
            "s16le",
            "-",
        ])
        .output()?;
    if !out.status.success() {
        eprintln!("ffmpeg stderr: {}", String::from_utf8_lossy(&out.stderr));
        anyhow::bail!("ffmpeg 解码失败");
    }
    let pcm = out.stdout;
    let bytes_per_sec = 48000 * 2 * 2; // 48k * 2ch * 2byte
    println!(
        "PCM        : {} 字节 = {:.2} 秒",
        pcm.len(),
        pcm.len() as f64 / bytes_per_sec as f64
    );
    if pcm.len() < bytes_per_sec {
        anyhow::bail!("解出的 PCM 不足 1 秒，链路没跑通");
    }
    println!("✅ 手机投流 → MPEG-TS → ADTS → PCM 链路打通");
    Ok(())
}
