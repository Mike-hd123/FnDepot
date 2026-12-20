//! 用真机抓包的媒体载荷离线复现「收流 → 解复用 → ADTS」这条链（开发期工具）。
//!
//! 用法：
//! ```text
//! cargo run --release --example rtp_probe -- /tmp/media_stream.bin [/tmp/out.aac]
//! ```
//!
//! 输入是从抓包里按序拼出来的 TCP 载荷（手机 → 接收端媒体端口方向），
//! 里面是 RTSP `$` 交织帧 + RTP/MPEG-TS。这个例子不做任何联网动作，
//! 只用来回答一个问题：**同样的字节喂进我们的解复用器，能吐出多少 ADTS。**

use std::env;
use std::fs;

use mi_continuity_linux::miplay::media::ts::TsDemuxer;

fn main() -> anyhow::Result<()> {
    let args: Vec<String> = env::args().collect();
    let input = args
        .get(1)
        .ok_or_else(|| anyhow::anyhow!("usage: rtp_probe <media_stream.bin> [out.aac]"))?;
    let out_path = args
        .get(2)
        .cloned()
        .unwrap_or_else(|| "/tmp/rtp_probe_out.aac".to_string());

    let raw = fs::read(input)?;
    println!("输入 {} 字节", raw.len());

    let mut demux = TsDemuxer::new();
    let mut adts = Vec::new();
    let mut frames = 0usize;
    let mut bad_marker = 0usize;
    let mut bad_pt = 0usize;
    let mut non_ts = 0usize;
    let mut first_hex = String::new();
    let mut pos = 0usize;

    while pos + 4 <= raw.len() {
        if raw[pos] != b'$' {
            bad_marker += 1;
            pos += 1;
            continue;
        }
        let channel = raw[pos + 1];
        let len = u16::from_be_bytes([raw[pos + 2], raw[pos + 3]]) as usize;
        if pos + 4 + len > raw.len() {
            break;
        }
        let rtp = &raw[pos + 4..pos + 4 + len];
        pos += 4 + len;
        frames += 1;

        if first_hex.is_empty() && rtp.len() >= 16 {
            first_hex = rtp[..16].iter().map(|b| format!("{b:02x}")).collect();
        }
        if rtp.len() < 12 {
            non_ts += 1;
            continue;
        }
        if channel != 0 {
            bad_pt += 1;
        }
        let cc = (rtp[0] & 0x0f) as usize;
        let off = 12 + 4 * cc;
        if rtp.len() <= off {
            non_ts += 1;
            continue;
        }
        let body = &rtp[off..];
        if body.first() != Some(&0x47) {
            non_ts += 1;
            continue;
        }
        adts.extend_from_slice(&demux.push(body));
    }

    let stats = demux.stats();
    println!("`$` 帧            {frames}");
    println!("非 `$` 字节       {bad_marker}");
    println!("channel != 0      {bad_pt}");
    println!("载荷非 0x47       {non_ts}");
    println!("第一个 RTP 头     {first_hex}");
    println!("TS 包             {}", stats.packets);
    println!("PAT 命中          {}", stats.pat_seen);
    println!("PMT 命中          {}", stats.pmt_seen);
    println!("音频包            {}", stats.audio_packets);
    println!("audio_pid         {:?}", demux.audio_pid());
    println!("pmt_pid           {:?}", demux.pmt_pid());
    println!("丢弃字节          {}", stats.dropped_bytes);
    println!("ADTS 输出字节     {}", adts.len());
    if adts.len() >= 7 {
        println!(
            "首个 ADTS 头      {}",
            adts[..7].iter().map(|b| format!("{b:02x}")).collect::<String>()
        );
        // 采样率索引：ADTS 头第 3 字节 bit5..2
        let idx = (adts[2] >> 2) & 0x0f;
        let rate = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]
            .get(idx as usize)
            .copied()
            .unwrap_or(0);
        println!("ADTS 采样率索引   {idx} => {rate} Hz");
    }
    fs::write(&out_path, &adts)?;
    println!("已写 {out_path}");
    Ok(())
}
