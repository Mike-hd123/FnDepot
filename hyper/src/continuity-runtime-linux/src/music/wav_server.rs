//! 把实时 PCM 变成“无限长”的 WAV 流，供音箱按 URL 拉取。
//!
//! 音箱只会按 URL 拉流，所以本地要起一个 HTTP 端点：
//! - 头里的 `data` 长度写成 0x7FFFFF00（假长度），音箱就会一直读
//! - 采样率固定 44100 / 16bit / 立体声，内部从 48k 线性重采样
//!
//! 多台音箱会同时连上来，所以缓冲是**广播式**的：每个客户端自己记读到的位置，
//! 谁都拿得到同一份数据，不会互相抢字节。落后太多的客户端直接从当前位置接上。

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

struct Ring {
    data: VecDeque<u8>,
    /// `data[0]` 对应的绝对位置
    start: u64,
    capacity: usize,
}

impl Ring {
    fn written(&self) -> u64 {
        self.start + self.data.len() as u64
    }

    fn push(&mut self, pcm: &[u8]) {
        self.data.extend(pcm.iter().copied());
        while self.data.len() > self.capacity {
            let drop = self.data.len() - self.capacity;
            self.data.drain(..drop);
            self.start += drop as u64;
        }
    }

    fn read(&self, position: u64, want: usize) -> (Vec<u8>, u64) {
        // 落后太多就跳过（不重放，保持实时）
        let position = position.max(self.start).min(self.written());
        let available = (self.written() - position) as usize;
        let take = want.min(available);
        let skip = (position - self.start) as usize;
        let bytes = self.data.iter().skip(skip).take(take).copied().collect();
        (bytes, position + take as u64)
    }
}

pub struct LiveStream {
    input_rate: u32,
    ring: Mutex<Ring>,
    ready: Condvar,
}

impl LiveStream {
    pub fn new(input_rate: u32) -> Arc<Self> {
        // 留 4 秒，够所有客户端起步
        let capacity = (input_rate as usize) * OUT_CHANNELS as usize * 2 * 4;
        Arc::new(Self {
            input_rate,
            ring: Mutex::new(Ring {
                data: VecDeque::new(),
                start: 0,
                capacity,
            }),
            ready: Condvar::new(),
        })
    }

    /// 灌入 48k（或其它）立体声 16bit PCM。
    pub fn push(&self, pcm: &[u8]) {
        let mut ring = self.ring.lock().unwrap();
        ring.push(pcm);
        self.ready.notify_all();
    }

    fn wait_read(&self, position: u64, want: usize) -> (Vec<u8>, u64) {
        let mut ring = self.ring.lock().unwrap();
        if ring.written() <= position {
            let (next, _) = self
                .ready
                .wait_timeout(ring, Duration::from_millis(200))
                .unwrap();
            ring = next;
        }
        ring.read(position, want)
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

    /// 起一个 HTTP 服务，所有路径都返回同一条流；每台音箱各占一个线程。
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
        let mut head = [0u8; 1024];
        let read = conn.read(&mut head)?;
        let request = String::from_utf8_lossy(&head[..read]).to_owned();
        let delay_ms = parse_delay_ms(&request);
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

        // 新客户端默认从“当前最新”开始；带 ?d=毫秒 时往回退这么多，
        // 用来给不同音箱做时间轴补偿（音箱侧 seek 无效，只能靠喂不同起点）。
        let mut position = {
            let ring = self.ring.lock().unwrap();
            let bytes_per_ms = (self.input_rate as u64 * OUT_CHANNELS as u64 * 2) / 1000;
            let back = (delay_ms as u64) * bytes_per_ms;
            ring.written().saturating_sub(back).max(ring.start)
        };
        let chunk = (self.input_rate as usize / 10) * OUT_CHANNELS as usize * 2; // 约 100ms
        let ratio = OUT_RATE as f64 / self.input_rate as f64;
        loop {
            let (raw, next) = self.wait_read(position, chunk);
            position = next;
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

/// 作为客户端连到上游 PCM 源（接收端的广播口），把收到的字节灌进流里。
/// 连不上就重试；每次拿到数据都回调一次（用于开播自动下发）。
pub fn pcm_client(
    stream: Arc<LiveStream>,
    addr: SocketAddr,
    on_activity: Arc<dyn Fn() + Send + Sync>,
) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let mut buffer = vec![0u8; 65_536];
        loop {
            match TcpStream::connect(addr) {
                Ok(mut conn) => {
                    conn.set_nodelay(true).ok();
                    loop {
                        match conn.read(&mut buffer) {
                            Ok(0) => break,
                            Ok(count) => {
                                stream.push(&buffer[..count]);
                                on_activity();
                            }
                            Err(_) => break,
                        }
                    }
                }
                Err(_) => thread::sleep(Duration::from_secs(2)),
            }
            thread::sleep(Duration::from_millis(500));
        }
    })
}

/// 从 HTTP 请求行里取 `?d=<毫秒>`，上限 3.5 秒（环形缓冲 4 秒）。
fn parse_delay_ms(request: &str) -> u32 {
    let Some(query) = request.split_whitespace().nth(1).and_then(|path| path.split_once('?').map(|(_, q)| q)) else {
        return 0;
    };
    query
        .split('&')
        .find_map(|pair| pair.strip_prefix("d="))
        .and_then(|value| value.parse::<u32>().ok())
        .map(|ms| ms.min(3_500))
        .unwrap_or(0)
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
        assert!(stream.ring.lock().unwrap().data.len() <= 48_000 * 4 * 4);
    }

    #[test]
    fn two_readers_get_the_same_bytes() {
        let stream = LiveStream::new(48_000);
        let pcm: Vec<u8> = (0..40_000u32).map(|i| (i % 251) as u8).collect();
        stream.push(&pcm);
        let (a, pos_a) = stream.wait_read(0, 40_000);
        let (b, pos_b) = stream.wait_read(0, 40_000);
        assert_eq!(a, pcm, "第一个客户端拿到全部数据");
        assert_eq!(b, pcm, "第二个客户端也拿到同一份，不被抢走");
        assert_eq!(pos_a, 40_000);
        assert_eq!(pos_b, 40_000);
    }

    #[test]
    fn delay_query_is_parsed_and_clamped() {
        assert_eq!(parse_delay_ms("GET /live.wav HTTP/1.1"), 0);
        assert_eq!(parse_delay_ms("GET /live.wav?d=500 HTTP/1.1"), 500);
        assert_eq!(parse_delay_ms("GET /live.wav?x=1&d=9000 HTTP/1.1"), 3_500);
    }

    #[test]
    fn slow_reader_skips_forward() {
        let stream = LiveStream::new(48_000);
        // 灌超过缓冲容量，旧数据被挤掉
        for _ in 0..10 {
            stream.push(&vec![1u8; 48_000 * 4]);
        }
        let (bytes, position) = stream.wait_read(0, 16);
        assert_eq!(bytes.len(), 16, "落后太多时直接从最新位置接上");
        assert!(position > 0);
    }
}
