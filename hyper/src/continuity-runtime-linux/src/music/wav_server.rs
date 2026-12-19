//! 把实时 PCM 变成“无限长”的 WAV 流，供音箱按 URL 拉取。
//!
//! 音箱只会按 URL 拉流，所以本地要起一个 HTTP 端点：
//! - 头里的 `data` 长度写成 0x7FFFFF00（假长度），音箱就会一直读
//! - 采样率固定 44100 / 16bit / 立体声，内部从 48k 线性重采样
//!
//! 任何时刻可以有多个客户端连上来，读的是同一份环形缓冲。

use std::{
    collections::VecDeque,
    io::{Read, Write},
    net::{SocketAddr, TcpListener, TcpStream},
    sync::{Arc, Condvar, Mutex},
    thread,
    time::Duration,
};

const OUT_RATE: u32 = 44_100;
const OUT_CHANNELS: u16 = 2;
const FAKE_DATA_SIZE: u32 = 0x7FFF_FF00;

pub struct LiveStream {
    input_rate: u32,
    buffer: Mutex<VecDeque<u8>>,
    ready: Condvar,
}

impl LiveStream {
    pub fn new(input_rate: u32) -> Arc<Self> {
        Arc::new(Self {
            input_rate,
            buffer: Mutex::new(VecDeque::new()),
            ready: Condvar::new(),
        })
    }

    /// 灌入 48k（或其它）立体声 16bit PCM。
    pub fn push(&self, pcm: &[u8]) {
        let mut buffer = self.buffer.lock().unwrap();
        // 只留最近 4 秒，防止没有客户端时无限涨
        let cap = (self.input_rate as usize) * OUT_CHANNELS as usize * 2 * 4;
        buffer.extend(pcm.iter().copied());
        while buffer.len() > cap {
            buffer.pop_front();
        }
        self.ready.notify_all();
    }

    fn take(&self, want: usize) -> Vec<u8> {
        let mut buffer = self.buffer.lock().unwrap();
        if buffer.len() < want {
            let (next, _) = self
                .ready
                .wait_timeout(buffer, Duration::from_millis(200))
                .unwrap();
            buffer = next;
        }
        let take = want.min(buffer.len());
        buffer.drain(..take).collect()
    }

    fn header(&self) -> Vec<u8> {
        let block_align = OUT_CHANNELS * 2;
        let byte_rate = OUT_RATE * block_align as u32;
        let mut head = Vec::with_capacity(44);
        head.extend_from_slice(b"RIFF");
        head.extend_from_slice(&(36 + FAKE_DATA_SIZE).to_le_bytes());
        head.extend_from_slice(b"WAVEfmt ");
        head.extend_from_slice(&16u32.to_le_bytes());
        head.extend_from_slice(&1u16.to_le_bytes()); // PCM
        head.extend_from_slice(&OUT_CHANNELS.to_le_bytes());
        head.extend_from_slice(&OUT_RATE.to_le_bytes());
        head.extend_from_slice(&byte_rate.to_le_bytes());
        head.extend_from_slice(&block_align.to_le_bytes());
        head.extend_from_slice(&16u16.to_le_bytes());
        head.extend_from_slice(b"data");
        head.extend_from_slice(&FAKE_DATA_SIZE.to_le_bytes());
        head
    }

    /// 起一个 HTTP 服务，所有路径都返回同一条流。
    pub fn serve(self: &Arc<Self>, addr: SocketAddr) -> anyhow::Result<thread::JoinHandle<()>> {
        let listener = TcpListener::bind(addr)?;
        let stream = Arc::clone(self);
        Ok(thread::spawn(move || {
            for incoming in listener.incoming() {
                let Ok(conn) = incoming else { continue };
                let stream = Arc::clone(&stream);
                thread::spawn(move || {
                    let _ = stream.handle(conn);
                });
            }
        }))
    }

    fn handle(&self, mut conn: TcpStream) -> anyhow::Result<()> {
        // 把请求头读掉（只要拿到 GET 行就够了）
        let mut head = [0u8; 1024];
        let _ = conn.read(&mut head)?;
        conn.set_nodelay(true).ok();
        conn.write_all(
            format!(
                "HTTP/1.1 200 OK\r\nContent-Type: audio/wav\r\nContent-Length: {}\r\n\
                 Accept-Ranges: none\r\nConnection: close\r\nCache-Control: no-store\r\n\r\n",
                36 + FAKE_DATA_SIZE as u64
            )
            .as_bytes(),
        )?;
        conn.write_all(&self.header())?;

        let chunk = (self.input_rate as usize / 10) * OUT_CHANNELS as usize * 2; // 约 100ms
        let ratio = OUT_RATE as f64 / self.input_rate as f64;
        loop {
            let raw = self.take(chunk);
            if raw.is_empty() {
                continue;
            }
            let out = if self.input_rate == OUT_RATE {
                raw
            } else {
                resample(&raw, ratio)
            };
            if conn.write_all(&out).is_err() {
                break; // 音箱断开
            }
        }
        Ok(())
    }
}

/// 16bit 立体声线性重采样。
fn resample(raw: &[u8], ratio: f64) -> Vec<u8> {
    let frames = raw.len() / 4;
    if frames < 2 {
        return raw.to_vec();
    }
    let out_frames = ((frames as f64) * ratio) as usize;
    let mut out = Vec::with_capacity(out_frames * 4);
    let sample = |frame: usize, ch: usize| -> f32 {
        let offset = frame * 4 + ch * 2;
        i16::from_le_bytes([raw[offset], raw[offset + 1]]) as f32
    };
    for index in 0..out_frames {
        let position = index as f64 / ratio;
        let base = position.floor() as usize;
        let frac = (position - base as f64) as f32;
        let next = (base + 1).min(frames - 1);
        for ch in 0..OUT_CHANNELS as usize {
            let value = sample(base.min(frames - 1), ch) * (1.0 - frac) + sample(next, ch) * frac;
            out.extend_from_slice(&(value as i16).to_le_bytes());
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn header_is_a_valid_wav() {
        let stream = LiveStream::new(48_000);
        let head = stream.header();
        assert_eq!(&head[0..4], b"RIFF");
        assert_eq!(&head[8..12], b"WAVE");
        assert_eq!(&head[36..40], b"data");
        assert_eq!(u32::from_le_bytes(head[40..44].try_into().unwrap()), FAKE_DATA_SIZE);
        assert_eq!(u32::from_le_bytes(head[24..28].try_into().unwrap()), OUT_RATE);
    }

    #[test]
    fn resample_48k_to_44k1_keeps_duration() {
        let frames = 4800; // 100ms @48k
        let mut raw = Vec::new();
        for index in 0..frames {
            let value = ((index as f32 * 0.01).sin() * 8000.0) as i16;
            raw.extend_from_slice(&value.to_le_bytes());
            raw.extend_from_slice(&value.to_le_bytes());
        }
        let out = resample(&raw, OUT_RATE as f64 / 48_000.0);
        let out_frames = out.len() / 4;
        assert!((out_frames as i64 - 4410).abs() <= 2, "得到 {out_frames} 帧");
    }

    #[test]
    fn buffer_is_bounded() {
        let stream = LiveStream::new(48_000);
        for _ in 0..20 {
            stream.push(&vec![0u8; 48_000 * 4]);
        }
        assert!(stream.buffer.lock().unwrap().len() <= 48_000 * 4 * 4);
    }
}
