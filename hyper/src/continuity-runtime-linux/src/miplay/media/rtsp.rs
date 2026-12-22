//! WFD/Miracast 的 RTSP 握手与媒体通道（接收端侧）。
//!
//! 字节全部取自真机抓包 `/vol2/1000/workspace/miplay-sample/capture.pcap`：
//! 妙播把 `wfd://<手机IP>:<端口>?mirrorMode=1` 通过控制通道 cmd 0 交给接收端，
//! 接收端**主动连过去**，在这条 TCP 上做一遍 WFD RTSP 协商，然后：
//!
//! ```text
//! 手机 → OPTIONS *            （CSeq 1，带 wfd_timer_server_port）
//! 本端 → 200 OK               （Public: org.wfa.wfd1.0, GET_PARAMETER, SET_PARAMETER）
//! 本端 → OPTIONS *            （CSeq 1）
//! 手机 → 200 OK
//! 手机 → GET_PARAMETER        （要一长串能力项）
//! 本端 → 200 OK + 能力表      （wfd_audio_codecs_v2: 15 3 3 等 12 项）
//! 手机 → SET_PARAMETER        （wfd_presentation_URL / wfd_audio_codecs_v2 等）
//! 本端 → 200 OK
//! 手机 → SET_PARAMETER        （wfd_trigger_method: SETUP）
//! 本端 → 200 OK
//! 本端 → SETUP streamid=0     （Transport: interleaved=0-1，MultiPort: multi_port=<我们的端口>）
//! 手机 → 200 OK               （Session: <id>;timeout=20）
//! 本端 → PLAY                 （Session: <id>）
//! 手机 → 200 OK               （Range: npt=now-）
//! ```
//!
//! 协商成功后媒体走**另一条 TCP**：本端从 `MultiPort` 里声明的本地端口连回手机同一端口，
//! 手机在这条连接上直接推裸 MPEG-TS（实测 3.7 MB / 90 秒，音频 PID 0x1100）。
//! 同一条 RTSP 连接上的 `$` 交织帧是 RTP 视频，接收端不需要。

use std::io::{Read, Write};
use std::net::{Ipv4Addr, SocketAddr, SocketAddrV4, TcpStream, UdpSocket};
use std::sync::atomic::{AtomicU32, AtomicBool, AtomicI64, AtomicU64, Ordering};
use std::sync::{mpsc, Arc};
use std::time::{Duration, Instant};

use anyhow::{Context, Result};

use super::{ts::TsDemuxer, MediaDecoder};

/// 真机两侧都用的 User-Agent。
pub const RTSP_UA: &str = "stagefright/1.1 (Linux;Android 4.1)";
/// 真机接收端的库版本字符串。
pub const LIB_VERSION: &str = "audio-display-release2.1 2.1.5071614";

/// 一条 RTSP 报文。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RtspMessage {
    /// 首行：`OPTIONS * RTSP/1.0` / `RTSP/1.0 200 OK`。
    pub start: String,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl RtspMessage {
    pub fn method(&self) -> Option<&str> {
        if self.start.starts_with("RTSP/") {
            None
        } else {
            self.start.split_whitespace().next()
        }
    }
    pub fn is_response(&self) -> bool {
        self.start.starts_with("RTSP/")
    }
    pub fn is_ok(&self) -> bool {
        self.start.starts_with("RTSP/1.0 200")
    }
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.as_str())
    }
    pub fn cseq(&self) -> u32 {
        self.header("CSeq")
            .and_then(|v| v.trim().parse().ok())
            .unwrap_or(0)
    }
    pub fn body_text(&self) -> String {
        String::from_utf8_lossy(&self.body).into_owned()
    }
    /// `Session: 846930886;timeout=20` → `846930886`
    pub fn session_id(&self) -> Option<String> {
        self.header("Session")
            .map(|v| v.split(';').next().unwrap_or("").trim().to_string())
            .filter(|s| !s.is_empty())
    }
}

/// 解析出的一个单元：RTSP 报文或 `$` 交织帧。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RtspItem {
    Message(RtspMessage),
    Interleaved { channel: u8, payload: Vec<u8> },
}

/// 增量解析器：TCP 是字节流，报文和交织帧会粘包。
#[derive(Default)]
pub struct RtspParser {
    buf: Vec<u8>,
}

impl RtspParser {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn push(&mut self, data: &[u8]) {
        self.buf.extend_from_slice(data);
    }

    /// 取出下一个完整单元；数据不足返回 `None`。
    pub fn next_item(&mut self) -> Option<RtspItem> {
        if self.buf.is_empty() {
            return None;
        }
        if self.buf[0] == b'$' {
            if self.buf.len() < 4 {
                return None;
            }
            let channel = self.buf[1];
            let len = u16::from_be_bytes([self.buf[2], self.buf[3]]) as usize;
            if self.buf.len() < 4 + len {
                return None;
            }
            let payload = self.buf[4..4 + len].to_vec();
            self.buf.drain(..4 + len);
            return Some(RtspItem::Interleaved { channel, payload });
        }
        // RTSP 报文：首行 + 头 + 空行 [+ Content-Length 字节 body]
        let head_end = find(&self.buf, b"\r\n\r\n")?;
        let head = String::from_utf8_lossy(&self.buf[..head_end]).into_owned();
        let mut lines = head.split("\r\n");
        let start = lines.next().unwrap_or("").to_string();
        let mut headers = Vec::new();
        for line in lines {
            if let Some((k, v)) = line.split_once(':') {
                headers.push((k.trim().to_string(), v.trim().to_string()));
            }
        }
        let content_len = headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case("Content-Length"))
            .and_then(|(_, v)| v.trim().parse::<usize>().ok())
            .unwrap_or(0);
        let total = head_end + 4 + content_len;
        if self.buf.len() < total {
            return None;
        }
        let body = self.buf[head_end + 4..total].to_vec();
        self.buf.drain(..total);
        Some(RtspItem::Message(RtspMessage { start, headers, body }))
    }
}

fn find(hay: &[u8], needle: &[u8]) -> Option<usize> {
    hay.windows(needle.len()).position(|w| w == needle)
}

/// 真机 `GET_PARAMETER` 的应答体（Content-Length 由调用方按字节数填）。
pub fn capability_body() -> String {
    [
        "wfd_audio_codecs_v2: 15 3 3",
        "wfd_video_formats: none",
        "wfd_video_enctype: none",
        "wfd_video_gamuttype: none",
        "wfd_video_bitrate: none",
        "wfd_current_video_info: none",
        "wfd_client_rtp_ports: RTP/AVP/TCP;interleaved mode=play",
        "miplay_support_image: none",
        "wfd_standby_resume_capability: supported",
        "wfd_content_SP_protection: 4 1 256 3 1 1 0 0",
        "wfd_support_secure_win:enable",
        "device_info: -1 -1 -1 -1 -1 -1 -1",
    ]
    .join("\r\n")
        + "\r\n"
}

pub fn build_options(cseq: u32) -> String {
    format!(
        "OPTIONS * RTSP/1.0\r\nUser-Agent: {RTSP_UA}\r\nCSeq: {cseq}\r\nRequire: org.wfa.wfd1.0\r\nlib_version: {LIB_VERSION}\r\n\r\n"
    )
}

pub fn build_setup(phone_ip: Ipv4Addr, cseq: u32, image_port: u16, multi_port: u16) -> String {
    format!(
        "SETUP rtsp://{phone_ip}/wfd1.0/streamid=0 RTSP/1.0\r\n\
         User-Agent: {RTSP_UA}\r\n\
         CSeq: {cseq}\r\n\
         Transport: RTP/AVP/TCP;interleaved=0-1\r\n\
         MultiPort: image_port={image_port};multi_port={multi_port}\r\n\r\n"
    )
}

pub fn build_play(phone_ip: Ipv4Addr, cseq: u32, session: &str) -> String {
    format!(
        "PLAY rtsp://{phone_ip}/wfd1.0/streamid=0 RTSP/1.0\r\nUser-Agent: {RTSP_UA}\r\nCSeq: {cseq}\r\nSession: {session}\r\n\r\n"
    )
}

/// RTSP 会话保活。
///
/// 手机在 SETUP 应答里给出 `Session: <id>;timeout=20`：20 秒内收不到任何
/// 带 `Session` 头的 RTSP 报文，它就认为接收端掉了，主动发
/// `SET_PARAMETER wfd_trigger_method: TEARDOWN` 收摊（实测 34~39 秒）。
/// 按 RFC 2326，保活报文必须带 `Session` 头才算续命，所以这里单独发一条
/// `GET_PARAMETER` 并带上 `Session` 头，而不是给 VIDEO_LATENCY 加头（那条报文手机可能不认）。
/// 手机用 `wfd_trigger_method: TEARDOWN` 通知接收端主动收摊，
/// 接收端要真的发一条 TEARDOWN 请求（RFC 2326），只回 200 是不完整的。
pub fn build_teardown(cseq: u32, session: &str) -> String {
    format!(
        "TEARDOWN rtsp://localhost/wfd1.0 RTSP/1.0\r\nUser-Agent: {RTSP_UA}\r\nCSeq: {cseq}\r\nSession: {session}\r\n\r\n"
    )
}

pub fn build_keepalive(cseq: u32, session: &str) -> String {
    // 手机 SETUP 应答给 `Session: <id>;timeout=20`，要求 20 秒内收到
    // **带 Session 头**的 RTSP 报文才续命（RFC 2326）。之前照抄手机自己的
    // 保活格式（GET_PARAMETER 不带 Session）→ 手机判定接收端掉线，
    // 34~39 秒后主动 TEARDOWN。这里必须带上 Session 头。
    format!("GET_PARAMETER rtsp://localhost/wfd1.0 RTSP/1.0\r\nUser-Agent: {RTSP_UA}\r\nCSeq: {cseq}\r\nSession: {session}\r\n\r\n")
}

pub fn build_ok(cseq: u32, extra: &[(&str, &str)], content_type: Option<&str>, body: &str) -> String {
    let mut s = format!("RTSP/1.0 200 OK\r\nUser-Agent: {RTSP_UA}\r\nCSeq: {cseq}\r\n");
    for (k, v) in extra {
        s.push_str(&format!("{k}: {v}\r\n"));
    }
    if let Some(ct) = content_type {
        s.push_str(&format!("Content-Type: {ct}\r\n"));
    }
    s.push_str(&format!("Content-Length: {}\r\n\r\n", body.len()));
    s.push_str(body);
    s
}

/// 手机的 UDP 时钟服务（`wfd_timer_server_port:<u32 ip>:<port>`）。
///
/// 40 字节小端报文：
/// ```text
/// [0..8)   客户端发送时刻 µs
/// [16..24) 服务端收到时刻 µs
/// [24..32) 服务端发出时刻 µs
/// [32..36) 序号 u32（客户端填写，服务端原样回显）
/// ```
/// 参考实现（能正常工作的接收端）在播放期间持续采样；我们此前完全没做，
/// 手机侧的呈现时钟因此一直锁不上。
const TIMER_PACKET_BYTES: usize = 40;
const TIMER_SAMPLES_PER_ROUND: usize = 10;
const TIMER_SAMPLE_INTERVAL: Duration = Duration::from_millis(10);

fn parse_timer_endpoint(value: &str) -> Option<SocketAddr> {
    // 形如 `3232236992:46092`：前段是点分 IP 的 u32，后段是端口
    let rest = value.trim();
    let (ip_part, port_part) = rest.rsplit_once(':')?;
    let raw: u32 = ip_part.trim().parse().ok()?;
    let port: u16 = port_part.trim().split_whitespace().next()?.parse().ok()?;
    let ip = std::net::Ipv4Addr::from(raw);
    Some(SocketAddr::V4(SocketAddrV4::new(ip, port)))
}

fn now_micros() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_micros() as i64)
        .unwrap_or(0)
}

/// 起一条采样线程：每轮 10 个样本，取 RTT 最小的那个作为时钟偏移。
fn spawn_timer_sync(
    server: SocketAddr,
    local_ip: Ipv4Addr,
    stop: Arc<AtomicBool>,
) -> Option<std::thread::JoinHandle<()>> {
    std::thread::Builder::new()
        .name("miplay-timer-sync".into())
        .spawn(move || {
            let socket = match UdpSocket::bind(SocketAddrV4::new(local_ip, 0)) {
                Ok(s) => s,
                Err(e) => {
                    emit_line("timer_bind_error", serde_json::json!({"error": e.to_string()}));
                    return;
                }
            };
            let _ = socket.set_read_timeout(Some(Duration::from_millis(200)));
            let mut sequence: u32 = 0;
            let mut last_report = Instant::now();
            while !stop.load(Ordering::Relaxed) {
                let mut best: Option<(i64, i64)> = None; // (offset_us, rtt_us)
                for _ in 0..TIMER_SAMPLES_PER_ROUND {
                    if stop.load(Ordering::Relaxed) {
                        return;
                    }
                    sequence = sequence.wrapping_add(1);
                    let mut packet = [0u8; TIMER_PACKET_BYTES];
                    let send_ts = now_micros();
                    packet[0..8].copy_from_slice(&send_ts.to_le_bytes());
                    packet[32..36].copy_from_slice(&sequence.to_le_bytes());
                    if socket.send_to(&packet, server).is_err() {
                        continue;
                    }
                    let mut resp = [0u8; TIMER_PACKET_BYTES];
                    let n = match socket.recv(&mut resp) {
                        Ok(n) => n,
                        Err(_) => continue,
                    };
                    let recv_ts = now_micros();
                    if n != TIMER_PACKET_BYTES
                        || u32::from_le_bytes([resp[32], resp[33], resp[34], resp[35]]) != sequence
                    {
                        continue;
                    }
                    let srv_recv = i64::from_le_bytes(resp[16..24].try_into().unwrap());
                    let srv_send = i64::from_le_bytes(resp[24..32].try_into().unwrap());
                    let rtt = (recv_ts - send_ts) - (srv_send - srv_recv);
                    if !(0..5_000_000).contains(&rtt) {
                        continue;
                    }
                    let offset = ((srv_recv - send_ts) + (srv_send - recv_ts)) / 2;
                    // 手机时钟 - 本机时钟；符号按参考实现保持一致
                    let offset = -offset;
                    if best.map(|(_, b)| rtt < b).unwrap_or(true) {
                        best = Some((offset, rtt));
                    }
                    std::thread::sleep(TIMER_SAMPLE_INTERVAL);
                }
                if let Some((offset, rtt)) = best {
                    TIMER_OFFSET_US.store(offset, Ordering::Relaxed);
                    TIMER_RTT_US.store(rtt, Ordering::Relaxed);
                    if last_report.elapsed() >= Duration::from_secs(5) {
                        last_report = Instant::now();
                        emit_line(
                            "timer_sync",
                            serde_json::json!({"offset_us": offset, "rtt_us": rtt, "server": server.to_string()}),
                        );
                    }
                } else {
                    std::thread::sleep(Duration::from_millis(200));
                }
            }
        })
        .ok()
}

/// 反馈给手机的标称延迟（毫秒）。手机用它调整发送节奏，报 0 会让它以为
/// 接收端没有缓冲。
const MIPLAY_REPORT_LATENCY_MS: u64 = 150;

pub fn build_video_latency(
    cseq: u32,
    latency_ms: u64,
    bitrate: u64,
    rtp_packets: u64,
) -> String {
    format!(
        "VIDEO_LATENCY rtsp://localhost/wfd1.0 RTSP/1.0\r\n\
         User-Agent: {RTSP_UA}\r\n\
         CSeq: {cseq}\r\n\
         Content-Type: text/parameters\r\n\
         latency:{latency_ms}\r\n\
         bitrate:{bitrate}\r\n\
         rtpPacketNum:{rtp_packets}\r\n\
         Content-Length:0\r\n\r\n"
    )
}

/// 媒体线程实时发布的计数（RTP 包数 / TS 字节数）。
/// 控制通道的 VIDEO_LATENCY 反馈要用它们算码率、报包序号；之前这里恒为 0，
/// 等于一直告诉手机「我没收到数据、码率 0」。
/// 手机时钟相对本机时钟的偏移（µs），由 UDP 采样得出。
pub static TIMER_OFFSET_US: AtomicI64 = AtomicI64::new(0);
pub static TIMER_RTT_US: AtomicI64 = AtomicI64::new(0);

/// 当前播放状态，取值跟真机 mediaState.playState 一致：
/// 0=空闲/停止，2=播放中。手机 250ms 一次 getState，之前这里恒为 0，
/// 等于一直告诉手机「没在播」。
pub static PLAY_STATE: AtomicU32 = AtomicU32::new(0);

pub static MEDIA_RTP_TOTAL: AtomicU64 = AtomicU64::new(0);
pub static MEDIA_TS_TOTAL: AtomicU64 = AtomicU64::new(0);

/// 预留一个本地端口（用于 `MultiPort` 里的 image_port / multi_port）。
///
/// 真机行为：这两个端口是**本端发起连接的源端口**，手机据此把对应的流送回来。
/// 所以要先 bind 到固定端口、再从同一个 fd 上 connect，不能随便用临时端口。
/// （`std::net::TcpSocket` 还没稳定，这里直接用 libc。）
struct ReservedPort {
    fd: std::os::fd::RawFd,
    port: u16,
}

impl Drop for ReservedPort {
    fn drop(&mut self) {
        if self.fd >= 0 {
            unsafe { libc::close(self.fd) };
            self.fd = -1;
        }
    }
}

/// 绑定固定端口（媒体通道）。手机手里缓存的是上一次通告的端口，
/// 每次随机会导致它连到旧端口上直接失败，所以这里用固定端口。
fn reserve_fixed_port(local_ip: Ipv4Addr, port: u16) -> Result<ReservedPort> {
    unsafe {
        let fd = libc::socket(libc::AF_INET, libc::SOCK_STREAM, 0);
        if fd < 0 {
            return Err(anyhow::anyhow!("socket() 失败: {}", std::io::Error::last_os_error()));
        }
        let one: libc::c_int = 1;
        libc::setsockopt(
            fd,
            libc::SOL_SOCKET,
            libc::SO_REUSEADDR,
            &one as *const _ as *const libc::c_void,
            std::mem::size_of::<libc::c_int>() as libc::socklen_t,
        );
        let mut addr: libc::sockaddr_in = std::mem::zeroed();
        addr.sin_family = libc::AF_INET as libc::sa_family_t;
        addr.sin_port = port.to_be();
        addr.sin_addr.s_addr = u32::from_ne_bytes(local_ip.octets());
        if libc::bind(
            fd,
            &addr as *const _ as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
        ) != 0
        {
            let err = std::io::Error::last_os_error();
            libc::close(fd);
            return Err(anyhow::anyhow!("绑定固定端口 {port} 失败: {err}"));
        }
        Ok(ReservedPort { fd, port })
    }
}

/// 媒体通道端口（默认 7237，可用 MIPLAY_MEDIA_PORT 覆盖）。
fn media_port_of(_local_ip: Ipv4Addr) -> u16 {
    std::env::var("MIPLAY_MEDIA_PORT")
        .ok()
        .and_then(|v| v.trim().parse().ok())
        .filter(|p: &u16| *p > 0)
        .unwrap_or(7237)
}

fn reserve_port(local_ip: Ipv4Addr) -> Result<ReservedPort> {
    unsafe {
        let fd = libc::socket(libc::AF_INET, libc::SOCK_STREAM, 0);
        if fd < 0 {
            return Err(anyhow::anyhow!("socket() 失败: {}", std::io::Error::last_os_error()));
        }
        let one: libc::c_int = 1;
        libc::setsockopt(
            fd,
            libc::SOL_SOCKET,
            libc::SO_REUSEADDR,
            &one as *const _ as *const libc::c_void,
            std::mem::size_of::<libc::c_int>() as libc::socklen_t,
        );
        let mut addr: libc::sockaddr_in = std::mem::zeroed();
        addr.sin_family = libc::AF_INET as libc::sa_family_t;
        addr.sin_port = 0;
        addr.sin_addr.s_addr = u32::from_ne_bytes(local_ip.octets());
        if libc::bind(
            fd,
            &addr as *const _ as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
        ) != 0
        {
            let e = std::io::Error::last_os_error();
            libc::close(fd);
            return Err(anyhow::anyhow!("bind {local_ip}:0 失败: {e}"));
        }
        let mut got: libc::sockaddr_in = std::mem::zeroed();
        let mut len = std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t;
        if libc::getsockname(fd, &mut got as *mut _ as *mut libc::sockaddr, &mut len) != 0 {
            let e = std::io::Error::last_os_error();
            libc::close(fd);
            return Err(anyhow::anyhow!("getsockname 失败: {e}"));
        }
        Ok(ReservedPort { fd, port: u16::from_be(got.sin_port) })
    }
}

/// 手机是主动方：它连到我们预留的端口，所以要 listen + accept。
///
/// 之前这里用 connect（我们主动连手机），方向反了——手机连过来的 SYN 被已连接
/// 的 socket 拒绝，表现就是时而收到 1 秒音频、时而被 RST。
#[allow(dead_code)]
fn accept_reserved(
    rp: &ReservedPort,
    stop: &Arc<AtomicBool>,
) -> Result<Option<(TcpStream, u16)>> {
    unsafe {
        if libc::listen(rp.fd, 8) != 0 {
            let err = std::io::Error::last_os_error();
            if err.raw_os_error() != Some(libc::EINVAL) {
                return Err(anyhow::anyhow!("listen({}) 失败: {err}", rp.port));
            }
        }
        let mut pfd = libc::pollfd {
            fd: rp.fd,
            events: libc::POLLIN,
            revents: 0,
        };
        loop {
            if stop.load(Ordering::Relaxed) {
                return Ok(None);
            }
            let ready = libc::poll(&mut pfd, 1, 300);
            if ready < 0 {
                let err = std::io::Error::last_os_error();
                if err.kind() == std::io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(anyhow::anyhow!("poll({}) 失败: {err}", rp.port));
            }
            if ready == 0 {
                continue;
            }
            let mut addr: libc::sockaddr_in = std::mem::zeroed();
            let mut len = std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t;
            let fd = libc::accept(rp.fd, &mut addr as *mut _ as *mut libc::sockaddr, &mut len);
            if fd >= 0 {
                let stream: TcpStream = std::os::fd::FromRawFd::from_raw_fd(fd);
                return Ok(Some((stream, rp.port)));
            }
            let err = std::io::Error::last_os_error();
            if err.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return Err(anyhow::anyhow!("accept({}) 失败: {err}", rp.port));
        }
    }
}

/// 用预留好的源端口连回手机。
fn connect_reserved(mut rp: ReservedPort, peer: SocketAddrV4) -> Result<(TcpStream, u16)> {
    unsafe {
        let mut addr: libc::sockaddr_in = std::mem::zeroed();
        addr.sin_family = libc::AF_INET as libc::sa_family_t;
        addr.sin_port = peer.port().to_be();
        addr.sin_addr.s_addr = u32::from_ne_bytes(peer.ip().octets());
        if libc::connect(
            rp.fd,
            &addr as *const _ as *const libc::sockaddr,
            std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
        ) != 0
        {
            return Err(anyhow::anyhow!(
                "从端口 {} 连 {} 失败: {}",
                rp.port,
                peer,
                std::io::Error::last_os_error()
            ));
        }
        let fd = std::mem::replace(&mut rp.fd, -1);
        let stream = std::os::fd::FromRawFd::from_raw_fd(fd);
        Ok((stream, rp.port))
    }
}

/// 本机声卡输出：把 PCM 灌给 `aplay`。
///
/// 真机投流解出来的就是 s16le 交错 PCM（48kHz 立体声），直接给 aplay 即可，
/// 不需要额外重采样。非 root 时走 `sudo -n`（fnOS 上音频设备只有 audio 组可读）。
pub struct AlsaOut {
    child: std::process::Child,
    device: String,
    rate: u32,
    channels: u16,
    pub bytes: u64,
}

impl AlsaOut {
    pub fn spawn(device: &str, rate: u32, channels: u16) -> Result<Self> {
        let args = [
            "-q".to_string(),
            "-D".to_string(),
            device.to_string(),
            "-f".to_string(),
            "S16_LE".to_string(),
            "-r".to_string(),
            rate.to_string(),
            "-c".to_string(),
            channels.to_string(),
            "-t".to_string(),
            "raw".to_string(),
        ];
        let is_root = unsafe { libc::geteuid() } == 0;
        let mut cmd = if is_root {
            std::process::Command::new("aplay")
        } else {
            let mut c = std::process::Command::new("sudo");
            c.arg("-n").arg("aplay");
            c
        };
        cmd.args(&args)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        let child = cmd
            .spawn()
            .with_context(|| format!("启动 aplay -D {device} 失败"))?;
        Ok(Self { child, device: device.to_string(), rate, channels, bytes: 0 })
    }

    pub fn write(&mut self, pcm: &[u8]) -> Result<()> {
        if let Some(stdin) = self.child.stdin.as_mut() {
            stdin.write_all(pcm)?;
            self.bytes += pcm.len() as u64;
        }
        Ok(())
    }

    pub fn describe(&self) -> serde_json::Value {
        serde_json::json!({
            "device": self.device, "rate": self.rate, "channels": self.channels, "bytes": self.bytes,
        })
    }
}

/// 媒体通道回调：拿到裸 MPEG-TS 就喂进来。
///
/// 解码（ffmpeg）与 PCM 输出都在独立线程里做，读 socket 的线程只负责
/// 解复用 + 投递。原因：`FfmpegAac::feed_and_read` 会按「安静窗口」等 PCM，
/// 一旦在读线程里同步等待，socket 就停止被读，手机侧发送缓冲很快写满，
/// 表现正是「每段只有 0.3~1 秒、然后连接被对端关掉」。
pub struct MediaSink {
    demux: TsDemuxer,
    adts_tx: mpsc::SyncSender<Vec<u8>>,
    pcm_bytes: Arc<AtomicU64>,
    pub ts_bytes: u64,
    pub adts_bytes: u64,
    /// 解码队列满而被丢掉的批次数。不为 0 就说明供给跟不上，听感是断续。
    pub drops: u64,
}

impl MediaSink {
    pub fn new(pcm_addr: Option<SocketAddr>, alsa_device: Option<String>) -> Result<Self> {
        let (adts_tx, adts_rx) = mpsc::sync_channel::<Vec<u8>>(256);
        let pcm_bytes = Arc::new(AtomicU64::new(0));
        spawn_audio_worker(adts_rx, pcm_addr, alsa_device, Arc::clone(&pcm_bytes));
        Ok(Self {
            demux: TsDemuxer::new(),
            adts_tx,
            pcm_bytes,
            ts_bytes: 0,
            adts_bytes: 0,
            drops: 0,
        })
    }

    pub fn pcm_bytes(&self) -> u64 {
        self.pcm_bytes.load(Ordering::Relaxed)
    }

    pub fn feed_ts(&mut self, data: &[u8]) -> Result<()> {
        self.ts_bytes += data.len() as u64;
        MEDIA_TS_TOTAL.store(self.ts_bytes, Ordering::Relaxed);
        let adts = self.demux.push(data);
        if adts.is_empty() {
            return Ok(());
        }
        self.adts_bytes += adts.len() as u64;
        // 队列满就丢这一批：绝不能因为解码慢而停住 socket 读取。
        if self.adts_tx.try_send(adts).is_err() {
            self.drops += 1;
        }
        Ok(())
    }
}

/// 解码 + 输出线程：串行消费 ADTS，产出 PCM 写到分发口和本机声卡。
fn spawn_audio_worker(
    rx: mpsc::Receiver<Vec<u8>>,
    pcm_addr: Option<SocketAddr>,
    alsa_device: Option<String>,
    pcm_bytes: Arc<AtomicU64>,
) {
    std::thread::Builder::new()
        .name("miplay-audio-out".into())
        .spawn(move || {
            let mut decoder = match MediaDecoder::new_plaintext_rt() {
                Ok(d) => d,
                Err(e) => {
                    emit_line(
                        "media_decoder_error",
                        serde_json::json!({"error": format!("{e:#}")}),
                    );
                    return;
                }
            };
            let mut pcm = pcm_addr.and_then(|a| TcpStream::connect(a).ok()).map(|sock| {
                sock.set_write_timeout(Some(Duration::from_millis(200))).ok();
                sock
            });
            let mut alsa: Option<AlsaOut> = None;
            // 按实时速率往外送 PCM。ffmpeg 解码比实时快得多，全速灌进去会让
            // 音箱侧的缓冲一直涨、涨到上限就被丢掉，听感是周期性「跳一下」。
            let bytes_per_sec = 48_000f64 * 4.0;
            let started = Instant::now();
            let mut produced: u64 = 0;
            while let Ok(adts) = rx.recv() {
                let out = match decoder.push_adts(&adts) {
                    Ok(o) => o,
                    Err(e) => {
                        emit_line(
                            "media_decode_error",
                            serde_json::json!({"error": format!("{e:#}")}),
                        );
                        continue;
                    }
                };
                if out.pcm.is_empty() {
                    continue;
                }
                pcm_bytes.fetch_add(out.pcm.len() as u64, Ordering::Relaxed);
                if let Some(sock) = pcm.as_mut() {
                    match sock.write_all(&out.pcm) {
                        Ok(()) => {}
                        Err(e)
                            if matches!(
                                e.kind(),
                                std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                            ) => {}
                        Err(_) => pcm = None,
                    }
                }
                // 交付完再限速：先让下游拿到数据，再按 48000×4 字节/秒的
                // 节奏睡到该停的位置。睡在写之前等于自己制造延迟。
                produced += out.pcm.len() as u64;
                let ahead = produced as f64 / bytes_per_sec - started.elapsed().as_secs_f64();
                if ahead > 0.0 {
                    std::thread::sleep(Duration::from_secs_f64(ahead.min(0.2)));
                }
                if let Some(dev) = alsa_device.clone() {
                    let need = match alsa.as_ref() {
                        Some(a) => a.rate != out.sample_rate || a.channels != out.channels,
                        None => true,
                    };
                    if need {
                        match AlsaOut::spawn(&dev, out.sample_rate, out.channels) {
                            Ok(a) => {
                                emit_line("alsa_start", a.describe());
                                alsa = Some(a);
                            }
                            Err(e) => {
                                emit_line(
                                    "alsa_error",
                                    serde_json::json!({"error": format!("{e:#}")}),
                                );
                                alsa = None;
                            }
                        }
                    }
                    if let Some(a) = alsa.as_mut() {
                        if let Err(e) = a.write(&out.pcm) {
                            emit_line(
                                "alsa_error",
                                serde_json::json!({"error": e.to_string(), "bytes": a.bytes}),
                            );
                            alsa = None;
                        }
                    }
                }
            }
        })
        .ok();
}

/// 媒体通道：从预留端口连回手机，读裸 TS。
pub fn run_media_channel(
    sock: ReservedPort,
    phone: SocketAddrV4,
    pcm_addr: Option<SocketAddr>,
    alsa: Option<String>,
    stop: Arc<AtomicBool>,
    local_ip: Ipv4Addr,
    mut emit: impl FnMut(&str, serde_json::Value),
) -> Result<()> {
    // 手机每推一段就会关掉媒体连接再重连（实测每次约 1 秒音频）。
    // 之前只连一次，读完就退出，表现就是「断断续续」。
    let mut listener: Option<ReservedPort> = Some(sock);
    let mut sink: Option<MediaSink> = None;
    let _ = phone;
    // 手机推完一段就换连接，所以 EOF 要重连；但投屏结束后手机不会再连，
    // 之前的写法会永远 200ms 一次重试、并且一直握着 sink（ffmpeg 子进程 +
    // ALSA 输出），表现就是「断开后偶尔还出声音」+ 一堆僵尸 ffmpeg。
    // 这里给重连设上限：连续 25 次连不上（约 5 秒）就收摊。
    let mut connect_failures: u32 = 0;
    let mut empty_reconnects: u32 = 0;
    loop {
    if listener.is_none() {
        listener = Some(reserve_port(local_ip)?);
    }
    // 媒体通道是我们主动连手机（真机时序）：手机在同一条连接上回 RTP，
    // 用 accept 模式等于不发起连接，手机就无路可推。
    let sock = match listener.take() {
        Some(s) => s,
        None => match reserve_fixed_port(local_ip, media_port_of(local_ip)) {
            Ok(s) => s,
            Err(_) => reserve_port(local_ip)?,
        },
    };
    let (mut stream, local_port) = match connect_reserved(sock, phone) {
        Ok(v) => v,
        Err(e) => {
            emit("media_connect_failed", serde_json::json!({"error": e.to_string()}));
            connect_failures += 1;
            if stop.load(Ordering::Relaxed) || connect_failures >= 25 {
                if connect_failures >= 25 {
                    emit(
                        "media_abandoned",
                        serde_json::json!({"reason": "reconnect timeout", "tries": connect_failures}),
                    );
                }
                break;
            }
            std::thread::sleep(Duration::from_millis(200));
            continue;
        }
    };
    connect_failures = 0;
    let local = format!("source_port={local_port}");
    stream.set_nodelay(true).ok();
    stream.set_read_timeout(Some(Duration::from_millis(300))).ok();
    // 写也要有超时：手机不一定读我们的 RTSP 应答，一旦发送缓冲写满，
    // 阻塞在 write_all 上就会连带停止读，接收队列堆到 50KB 都读不进来。
    stream.set_write_timeout(Some(Duration::from_millis(300))).ok();
    emit(
        "media_connected",
        serde_json::json!({"local": local, "peer": phone.to_string()}),
    );
    if sink.is_none() {
        let created = MediaSink::new(pcm_addr, alsa.clone())?;
        emit(
            "media_sink",
            serde_json::json!({
                "pcm_addr": pcm_addr.map(|a| a.to_string()),
                "pcm_addr_set": pcm_addr.is_some(),
            }),
        );
        sink = Some(created);
    }
    let sink = sink.as_mut().expect("sink");
    let mut parser = RtspParser::new();
    let mut buf = vec![0u8; 64 * 1024];
    let started = Instant::now();
    let mut last_report = Instant::now();
    let mut rtp_packets: u64 = 0;
    let mut read_bytes: u64 = 0;
    let mut eof = false;
    let mut raw_logged = false;
    while !stop.load(Ordering::Relaxed) {
        match stream.read(&mut buf) {
            Ok(0) => {
                emit(
                    "media_eof",
                    serde_json::json!({
                        "local": local_port,
                        "read_bytes": read_bytes,
                        "rtp": rtp_packets,
                        "ts_bytes": sink.ts_bytes,
                    }),
                );
                eof = true;
                break;
            }
            Ok(n) => {
                read_bytes += n as u64;
                // 抓包里这条连接是 RTSP `$` 交织帧（协议本身没有裸 RTP）。
                // 第一条数据打一次前 16 字节，格式不对时能一眼看出来。
                if !raw_logged {
                    raw_logged = true;
                    let head: String = buf[..n.min(16)]
                        .iter()
                        .map(|b| format!("{b:02x}"))
                        .collect();
                    emit("media_first_bytes", serde_json::json!({"hex": head, "len": n}));
                }
                parser.push(&buf[..n]);
                while let Some(item) = parser.next_item() {
                    match item {
                        // 真机在这条连接上发的是 RTSP `$` 交织帧，帧内是 RTP，
                        // RTP 载荷才是 MPEG-TS（不是裸 TS 流）。
                        RtspItem::Interleaved { payload, .. } => {
                            rtp_packets += 1;
                            MEDIA_RTP_TOTAL.store(rtp_packets, Ordering::Relaxed);
                            let cc = payload.first().map(|b| (b & 0x0f) as usize).unwrap_or(0);
                            let off = 12 + 4 * cc;
                            if payload.len() > off {
                                let body = &payload[off..];
                                // 只喂真正的 MPEG-TS（0x47 同步字节）。另一条通道
                                // 是加密的镜像流，硬喂会把 PCM 搅成噪音。
                                if body.first() == Some(&0x47) {
                                    sink.feed_ts(body)?;
                                }
                            }
                        }
                        RtspItem::Message(m) => {
                            emit(
                                "media_rtsp",
                                serde_json::json!({"start": m.start, "cseq": m.cseq()}),
                            );
                        }
                    }
                }
                if last_report.elapsed() >= Duration::from_secs(5) {
                    last_report = Instant::now();
                    emit(
                        "media_stats",
                        serde_json::json!({
                            "local": local_port,
                            "read_bytes": read_bytes,
                            "elapsed_s": started.elapsed().as_secs_f64().round(),
                            "ts_bytes": sink.ts_bytes,
                            "adts_bytes": sink.adts_bytes,
                            "drops": sink.drops,
                            "pcm_bytes": sink.pcm_bytes(),
                            "rtp_packets": rtp_packets,

                        }),
                    );
                }
            }
            Err(e)
                if matches!(
                    e.kind(),
                    std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                ) => {}
            Err(e) => {
                emit("media_error", serde_json::json!({"error": e.to_string()}));
                break;
            }
        }
    }
    emit(
        "media_done",
        serde_json::json!({
            "local": local_port,
            "read_bytes": read_bytes,
            "elapsed_s": started.elapsed().as_secs_f64().round(),
            "ts_bytes": sink.ts_bytes,
            "pcm_bytes": sink.pcm_bytes(),
            "rtp_packets": rtp_packets,
        }),
    );
    // 正常 EOF 就重连下一条媒体通道（手机每段大约 1 秒就换连接），
    // 只有被要求停止或异常才退出。连着两段一个字节都没收到，说明投屏已经
    // 结束了，没必要继续空转。
    if read_bytes == 0 {
        empty_reconnects += 1;
    } else {
        empty_reconnects = 0;
    }
    if stop.load(Ordering::Relaxed) || !eof || empty_reconnects >= 2 {
        break;
    }
    std::thread::sleep(Duration::from_millis(80));
    }
    // 显式收摊：drop 会 kill 并 wait ffmpeg 子进程，顺带停掉 ALSA 输出，
    // 否则投屏断开后还留着解码器和声卡在跑（听感上就是"偶尔还出声音"）。
    drop(sink);
    Ok(())
}

/// 起一个线程跑媒体通道（连回手机读裸 TS）。
fn start_media_thread(
    sock: ReservedPort,
    phone: SocketAddrV4,
    pcm: Option<SocketAddr>,
    alsa: Option<String>,
    stop: Arc<AtomicBool>,
    local_ip: Ipv4Addr,
) {
    std::thread::spawn(move || {
        let mut log = |ev: &str, v: serde_json::Value| emit_line(ev, v);
        if let Err(e) = run_media_channel(sock, phone, pcm, alsa, stop, local_ip, &mut log) {
            emit_line("media_error", serde_json::json!({"error": e.to_string()}));
        }
    });
}

/// 完整跑一遍：连手机 → RTSP 协商 → PLAY 后拉起媒体通道。
pub fn run_session(
    phone: SocketAddrV4,
    local_ip: Ipv4Addr,
    pcm_addr: Option<SocketAddr>,
    alsa: Option<String>,
    stop: Arc<AtomicBool>,
    mut emit: impl FnMut(&str, serde_json::Value),
) -> Result<()> {
    emit("wfd_start", serde_json::json!({"phone": phone.to_string()}));
    let mut stream = TcpStream::connect_timeout(&SocketAddr::V4(phone), Duration::from_secs(5))
        .with_context(|| format!("连接 {phone} 失败"))?;
    stream.set_nodelay(true).ok();
    stream.set_read_timeout(Some(Duration::from_millis(300))).ok();

    let mut image_sock = Some(reserve_port(local_ip)?);
    // 媒体端口固定（默认 7237，来自专有引擎配置 miplay.media_port）：
    // 手机缓存的是这个端口，随机端口会让它连到旧端口上。
    let media_port_pref: u16 = media_port_of(local_ip);
    let mut media_sock = Some(match reserve_fixed_port(local_ip, media_port_pref) {
        Ok(sock) => sock,
        Err(e) => {
            emit("media_port_busy", serde_json::json!({"port": media_port_pref, "error": e.to_string()}));
            reserve_port(local_ip)?
        }
    });
    let image_port = image_sock.as_ref().map(|s| s.port).unwrap_or(0);
    let multi_port = media_sock.as_ref().map(|s| s.port).unwrap_or(0);
    // 一建立会话就开始 listen，不等具体某条 SET_PARAMETER 消息——
    // 手机可能在任何一条命令之后就发起媒体连接。
    emit(
        "media_listening",
        serde_json::json!({"image_port": image_port, "multi_port": multi_port}),
    );
    if let Some(sock) = image_sock.take() {
        start_media_thread(sock, phone, pcm_addr, alsa.clone(), stop.clone(), local_ip);
    }
    if let Some(sock) = media_sock.take() {
        start_media_thread(sock, phone, pcm_addr, alsa.clone(), stop.clone(), local_ip);
    }

    let mut parser = RtspParser::new();
    let mut sent_options = false;
    let mut sent_setup = false;
    let mut sent_play = false;
    let mut session = String::new();
    let mut playing = false;
    let mut rtp_packets: u64 = 0;
    let mut last_latency = Instant::now();
    let mut latency_cseq = 1000u32;
    let mut last_ts_bytes = 0u64;
    let mut timer_started = false;
    let mut last_keepalive = Instant::now();
    let mut keepalive_cseq = 500u32;
    let keepalive_on = std::env::var("MIPLAY_RTSP_KEEPALIVE")
        .map(|v| v != "0" && !v.is_empty())
        .unwrap_or(true);
    let mut buf = vec![0u8; 32 * 1024];

    while !stop.load(Ordering::Relaxed) {
        match stream.read(&mut buf) {
            Ok(0) => {
                emit("wfd_eof", serde_json::json!({"playing": playing}));
                break;
            }
            Ok(n) => parser.push(&buf[..n]),
            Err(e)
                if matches!(
                    e.kind(),
                    std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                ) => {}
            Err(e) => {
                emit("wfd_error", serde_json::json!({"error": e.to_string()}));
                break;
            }
        }
        while let Some(item) = parser.next_item() {
            match item {
                RtspItem::Interleaved { payload, .. } => {
                    rtp_packets += 1;
                    let _ = payload;
                }
                RtspItem::Message(msg) => {
                    let cseq = msg.cseq();
                    if msg.is_response() {
                        emit(
                            "wfd_response",
                            serde_json::json!({
                                "start": msg.start,
                                "cseq": cseq,
                                "session": msg.session_id(),
                                "transport": msg.header("Transport"),
                            }),
                        );
                        // 手机每轮协商的 CSeq 固定：SETUP 用 2、PLAY 用 3。
                        // 所以按 CSeq 判定，手机反复 trigger SETUP 时能自动重放
                        // 一轮 SETUP+PLAY（参考实现 FusionPlay 就是这么做的）。
                        // SETUP ACK 之后即就绪，**接收端不主动发 PLAY**。
                        // 参考实现（miair-play rtsp.rs setup_ack）与 FusionPlay 一致：
                        // HyperOS 收到接收端发的 PLAY 会整会话 TEARDOWN。
                        // PLAY 只在手机自己发来时回 200（走通用请求分支）。
                        if msg.is_ok() && cseq == 2 {
                            if let Some(id) = msg.session_id() {
                                session = id.to_owned();
                            }
                            sent_play = true;
                            if !playing {
                                playing = true;
                                PLAY_STATE.store(2, Ordering::Relaxed);
                            }
                            if let Some(sock) = media_sock.take() {
                                start_media_thread(sock, phone, pcm_addr, alsa.clone(), stop.clone(), local_ip);
                            }
                            emit(
                                "wfd_ready",
                                serde_json::json!({"session": session}),
                            );
                        } else if msg.is_ok() && cseq == 3 {
                            emit("wfd_play_ack", serde_json::json!({"session": session}));
                        }
                        continue;
                    }
                    // 手机发来的请求：一律 200，个别要带内容。
                    let method = msg.method().unwrap_or("").to_string();
                    let reply = match method.as_str() {
                        "OPTIONS" => build_ok(
                            cseq,
                            &[(
                                "Public",
                                "org.wfa.wfd1.0, GET_PARAMETER, SET_PARAMETER",
                            )],
                            None,
                            "",
                        ),
                        "TIME_OFFSET" => {
                            if let Some(v) = msg
                                .header("timeoffset")
                                .and_then(|v| v.trim().parse::<i64>().ok())
                            {
                                TIMER_OFFSET_US.store(v, Ordering::Relaxed);
                                emit("wfd_time_offset", serde_json::json!({"offset_us": v}));
                            }
                            build_ok(cseq, &[], None, "")
                        }
                        "GET_PARAMETER" => {
                            let body = capability_body();
                            build_ok(cseq, &[], Some("text/parameters"), &body)
                        }
                        _ => build_ok(cseq, &[], Some("text/parameters"), ""),
                    };
                    stream.write_all(reply.as_bytes())?;
                    let body_text = msg.body_text();
                    let body_show: String = body_text
                        .chars()
                        .filter(|c| c.is_ascii_graphic() || *c == '\n' || *c == ' ' || *c == ':')
                        .take(200)
                        .collect();
                    emit(
                        "wfd_reply",
                        serde_json::json!({"method": method, "cseq": cseq, "body": body_show}),
                    );

                    // 手机在 SET_PARAMETER 里给出它的 UDP 时钟服务端口，
                    // 收到就去采样；没有这一步，手机侧的呈现时钟锁不上。
                    if !timer_started {
                        // 真机把它放在手机发来的 OPTIONS **请求头**里
                        // （`wfd_timer_server_port:3232236992:46092`），
                        // 不是 body。两种位置都试一次。
                        let raw = msg
                            .header("wfd_timer_server_port")
                            .map(str::to_owned)
                            .or_else(|| {
                                body_text.lines().find_map(|line| {
                                    line.split_once(':')
                                        .filter(|(k, _)| {
                                            k.trim().eq_ignore_ascii_case("wfd_timer_server_port")
                                        })
                                        .map(|(_, v)| v.trim().to_owned())
                                })
                            });
                        if let Some(raw) = raw {
                            timer_started = true;
                            match parse_timer_endpoint(&raw) {
                                Some(ep) => {
                                    emit("timer_endpoint", serde_json::json!({"server": ep.to_string()}));
                                    spawn_timer_sync(ep, local_ip, stop.clone());
                                }
                                None => {
                                    emit("timer_endpoint_bad", serde_json::json!({"raw": raw}));
                                }
                            }
                        }
                    }

                    if method == "SET_PARAMETER"
                        && msg.body_text().contains("wfd_trigger_method: TEARDOWN")
                    {
                        PLAY_STATE.store(0, Ordering::Relaxed);
                        keepalive_cseq = keepalive_cseq.wrapping_add(1);
                        if !session.is_empty() {
                            let body = build_teardown(keepalive_cseq, &session);
                            let _ = stream.write_all(body.as_bytes());
                        }
                        emit(
                            "wfd_teardown",
                            serde_json::json!({"session": session, "by": "trigger"}),
                        );
                        break;
                    }
                    if method == "TEARDOWN" {
                        PLAY_STATE.store(0, Ordering::Relaxed);
                        emit("wfd_teardown", serde_json::json!({"session": session, "by": "request"}));
                        break;
                    }
                    if method == "OPTIONS" && !sent_options {
                        sent_options = true;
                        let body = build_options(1);
                        stream.write_all(body.as_bytes())?;
                    }
                    // 真机在收到带 wfd_presentation_URL 的 SET_PARAMETER 之后、
                    // 还没做 SETUP 时就已经把媒体通道连上了（抓包 0.073s vs 0.088s）。
                    // 连晚了手机就一直不推流，所以这里提前连。
                    if method == "SET_PARAMETER"
                        && msg.body_text().contains("wfd_presentation_URL")
                    {
                        // 两个保留端口都要有人接：真机上音频走其中一个，另一个
                        // 是镜像/加密流。之前只接了 media_sock，结果音频那条连接
                        // 没人 accept，直接 RST。
                        if let Some(sock) = image_sock.take() {
                            start_media_thread(sock, phone, pcm_addr, alsa.clone(), stop.clone(), local_ip);
                        }
                        if let Some(sock) = media_sock.take() {
                            start_media_thread(sock, phone, pcm_addr, alsa.clone(), stop.clone(), local_ip);
                        }
                    }
                    if method == "SET_PARAMETER"
                        && msg.body_text().contains("wfd_trigger_method: SETUP")
                    {
                        sent_setup = true;
                        let body = build_setup(phone.ip().to_owned(), 2, image_port, multi_port);
                        stream.write_all(body.as_bytes())?;
                        emit(
                            "wfd_setup",
                            serde_json::json!({"image_port": image_port, "multi_port": multi_port}),
                        );
                    }
                }
            }
        }
        // 会话保活（默认开，unwrap_or(true)）：手机 SETUP 应答给 timeout=20，
        // 要求我们 20 秒内发**带 Session 头**的 RTSP 请求续命。手机自己发的
        // GET_PARAMETER 是服务器主动保活，不能替我们（客户端）续命；所以
        // 必须每 10 秒发一条带 Session 的 GET_PARAMETER，否则 34~39 秒 TEARDOWN。
        // 注：不带 Session 的保活手机不认，改了 build_keepalive 才有用。
        if keepalive_on && last_keepalive.elapsed() >= Duration::from_secs(10) {
            last_keepalive = Instant::now();
            keepalive_cseq = keepalive_cseq.wrapping_add(1);
            let body = build_keepalive(keepalive_cseq, &session);
            let _ = stream.write_all(body.as_bytes());
            emit(
                "wfd_keepalive",
                serde_json::json!({"cseq": keepalive_cseq, "session": session}),
            );
        }
        let latency_feedback = std::env::var("MIPLAY_VIDEO_LATENCY")
            .map(|v| v != "0" && !v.is_empty())
            .unwrap_or(false);
        if latency_feedback && playing && last_latency.elapsed() >= Duration::from_millis(250) {
            let interval_ms = last_latency.elapsed().as_millis().max(1) as u64;
            last_latency = Instant::now();
            latency_cseq = latency_cseq.wrapping_add(1);
            let rtp = MEDIA_RTP_TOTAL.load(Ordering::Relaxed);
            let ts = MEDIA_TS_TOTAL.load(Ordering::Relaxed);
            let bitrate = ts.saturating_sub(last_ts_bytes) * 8 * 1000 / interval_ms;
            last_ts_bytes = ts;
            // latency 报实测端到端延迟；这里用「已解码但尚未播完」的保守值。
            let body = build_video_latency(latency_cseq, MIPLAY_REPORT_LATENCY_MS, bitrate, rtp);
            let _ = stream.write_all(body.as_bytes());
            emit(
                "wfd_video_latency",
                serde_json::json!({
                    "cseq": latency_cseq,
                    "latency_ms": MIPLAY_REPORT_LATENCY_MS,
                    "bitrate": bitrate,
                    "rtp": rtp,
                }),
            );
        }
    }
    emit(
        "wfd_done",
        serde_json::json!({"playing": playing, "rtp_packets": rtp_packets}),
    );
    Ok(())
}

/// 供线程里用的独立日志（bin 的 emit 是进程级函数，这里复刻一份最小版）。
fn emit_line(event: &str, fields: serde_json::Value) {
    let mut map = match fields {
        serde_json::Value::Object(m) => m,
        other => {
            let mut m = serde_json::Map::new();
            m.insert("value".into(), other);
            m
        }
    };
    map.insert("event".into(), serde_json::Value::String(event.to_string()));
    let line = serde_json::Value::Object(map).to_string();
    let mut out = std::io::stdout().lock();
    let _ = writeln!(out, "{line}");
    let _ = out.flush();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_request_with_body() {
        let raw = "GET_PARAMETER rtsp://localhost/wfd1.0 RTSP/1.0\r\nCSeq: 2\r\nContent-Type: text/parameters\r\nContent-Length: 5\r\n\r\nhello";
        let mut p = RtspParser::new();
        p.push(raw.as_bytes());
        match p.next_item().unwrap() {
            RtspItem::Message(m) => {
                assert_eq!(m.method(), Some("GET_PARAMETER"));
                assert_eq!(m.cseq(), 2);
                assert_eq!(m.body_text(), "hello");
            }
            other => panic!("{other:?}"),
        }
        assert!(p.next_item().is_none());
    }

    #[test]
    fn parses_interleaved_frame() {
        let mut p = RtspParser::new();
        p.push(&[b'$', 0x00, 0x00, 0x04, 1, 2, 3, 4, 0x41]);
        match p.next_item().unwrap() {
            RtspItem::Interleaved { channel, payload } => {
                assert_eq!(channel, 0);
                assert_eq!(payload, vec![1, 2, 3, 4]);
            }
            other => panic!("{other:?}"),
        }
        // 剩下一个字节不构成完整单元
        assert!(p.next_item().is_none());
    }

    #[test]
    fn splits_sticky_messages() {
        let raw = "RTSP/1.0 200 OK\r\nCSeq: 2\r\nSession: 846930886;timeout=20\r\nTransport: RTP/AVP/TCP;interleaved=0-1;\r\n\r\nOPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n";
        let mut p = RtspParser::new();
        p.push(raw.as_bytes());
        let a = p.next_item().unwrap();
        match a {
            RtspItem::Message(m) => {
                assert!(m.is_ok());
                assert_eq!(m.session_id().as_deref(), Some("846930886"));
            }
            other => panic!("{other:?}"),
        }
        match p.next_item().unwrap() {
            RtspItem::Message(m) => assert_eq!(m.method(), Some("OPTIONS")),
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn capability_body_matches_real_capture() {
        // 真机 Content-Length 是 400
        let body = capability_body();
        assert_eq!(body.len(), 400, "capability 表长度必须与真机一致");
        assert!(body.starts_with("wfd_audio_codecs_v2: 15 3 3\r\n"));
        assert!(body.contains("wfd_client_rtp_ports: RTP/AVP/TCP;interleaved mode=play\r\n"));
        assert!(body.ends_with("device_info: -1 -1 -1 -1 -1 -1 -1\r\n"));
    }

    #[test]
    fn setup_line_matches_real_capture() {
        let s = build_setup(Ipv4Addr::new(192, 168, 5, 192), 2, 54642, 54652);
        assert!(s.starts_with("SETUP rtsp://192.168.5.192/wfd1.0/streamid=0 RTSP/1.0\r\n"));
        assert!(s.contains("Transport: RTP/AVP/TCP;interleaved=0-1\r\n"));
        assert!(s.contains("MultiPort: image_port=54642;multi_port=54652\r\n"));
        assert!(s.ends_with("\r\n\r\n"));
    }
}
