//! Native MiPlay receiver adapter — Phase 1 skeleton.
//!
//! Drop-in replacement for the *process contract* of the proprietary
//! `miplay-bridge`: identical argv, newline-delimited JSON events on stdout,
//! human-readable logs on stderr, and an active TCP uplink that carries raw
//! PCM (44.1 kHz / s16le / stereo) to `--pcm-host:--pcm-port`.
//!
//! What this binary really implements today:
//!   * full argv parsing (unknown flags are logged and ignored)
//!   * `--self-test`: synthetic 440 Hz sine PCM over the TCP uplink
//!   * `_lyra-mdns._udp.local` discovery via `mdns::MdnsBrowser`
//!   * a minimal `handshake::sync_target` session skeleton with event bridge
//!
//! What is explicitly NOT implemented yet (Phase 2, see
//! `docs/miplay-native-protocol.md`): RTSP `wfd://` / `Open` / `SetMirrorKey`,
//! `com.milink.service:smartplay`, media AES-CBC decrypt, AAC-LC decode and
//! `audio_synchronization` / `output_latency_ms` clock handling.

use mi_continuity_linux::{
    account,
    handshake::{self, SessionConfig, SyncEvent},
    mdns::{DiscoveredEndpoint, MdnsBrowser, local_ipv4_interfaces},
    miplay::{advertise, control},
};
use serde_json::{Value, json};
use std::{
    io::{self, BufRead, Read, Write},
    net::{IpAddr, Ipv4Addr, SocketAddr, TcpListener, TcpStream},
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    thread,
    time::{Duration, Instant},
};

const SAMPLE_RATE: f64 = 44_100.0;
const FRAMES_PER_CHUNK: usize = 1024;
const BYTES_PER_FRAME: usize = 4; // s16le x 2 channels

#[derive(Debug)]
struct Args {
    // ---- process contract (passed by miplay_core/receiver.py) ----
    name: String,
    dev: String,
    expected_ip: String,
    pcm_host: String,
    pcm_port: u16,
    idm_instance_id: String,
    lyra_instance_id: String,
    media_device_id: String,
    interface_name: String,
    // ---- internal switches (Phase 1 only) ----
    self_test: bool,
    self_test_seconds: f64,
    help: bool,
    data_dir: Option<PathBuf>,
    session: Option<PathBuf>,
    mitalk_id: Option<String>,
    discovery_seconds: u64,
    session_seconds: u64,
    control_port: u16, // 0 disables the control listener entirely
    /// 16/24/32 字节会话密钥的十六进制串；缺省 = 无密钥只观测模式。
    control_key_hex: String,
    /// 是否与手机属于同一小米账号（影响 isSameAccount 应答）。
    same_account: bool,
    /// 净室接收端模式：advertise 自己 + 守 8899，跑明文握手到能力协商完成。
    serve: bool,
    /// 只做控制通道：跳过 mDNS 发现与 Lyra 握手，直接守着 8899 等手机连进来。
    /// 这是真实拓扑（手机是客户端），也是验证净室帧解析的唯一可行入口。
    control_only: bool,
    /// 本机声卡设备名（如 `plughw:2,0`）；非空时解码出的 PCM 直接灌给 aplay。
    alsa_device: String,
    /// 自检：把 WAV 文件按声卡路径播一遍，用来验证 aplay 链路。
    alsa_selftest: String,
    /// 发送端模式：把音频推给这台音箱（`ip:port`，通常 8899）。
    push_target: String,
    /// 发送端 WFD RTSP 监听端口（`wfd://` 里给音箱的那个）。
    push_port: u16,
    /// Skip the mDNS responder (default: respond in --control-only mode).
    no_advertise: bool,
    /// Explicit LAN IPv4 to advertise; otherwise auto-detected.
    advertise_ip: Option<Ipv4Addr>,
    unknown: Vec<String>,
}

impl Default for Args {
    fn default() -> Self {
        Self {
            name: String::new(),
            dev: "4".to_owned(),
            expected_ip: "0.0.0.0".into(),
            pcm_host: "127.0.0.1".into(),
            pcm_port: 0,
            idm_instance_id: String::new(),
            lyra_instance_id: String::new(),
            media_device_id: String::new(),
            interface_name: String::new(),
            self_test: false,
            self_test_seconds: 2.0,
            alsa_device: String::new(),
            alsa_selftest: String::new(),
            push_target: String::new(),
            push_port: 37777,
            help: false,
            data_dir: None,
            session: None,
            mitalk_id: None,
            discovery_seconds: 8,
            session_seconds: 300,
            control_port: 8899,
            control_key_hex: String::new(),
            same_account: false,
            serve: false,
            control_only: false,
            no_advertise: false,
            advertise_ip: None,
            unknown: Vec::new(),
        }
    }
}

macro_rules! take_value {
    ($it:ident, $flag:expr) => {
        match $it.next() {
            Some(v) => v,
            None => {
                eprintln!("[miplay-native] missing value after {}", $flag);
                String::new()
            }
        }
    };
}

/// 解析 `--control-key` 的十六进制串。只接受 16/24/32 字节（AES-128/192/256）。
/// 失败时给出明确原因，绝不回显密钥内容。
/// 控制端口绑定地址：默认 127.0.0.1（审核要求不默认暴露 0.0.0.0），
/// 需要跨机调试时用 MIKE_MIPLAY_CONTROL_BIND 显式指定。
fn control_bind_addr() -> String {
    std::env::var("MIKE_MIPLAY_CONTROL_BIND")
        .ok()
        .map(|v| v.trim().to_owned())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| "127.0.0.1".to_owned())
}

fn parse_hex_key(raw: &str) -> anyhow::Result<Vec<u8>> {
    let cleaned: String = raw.chars().filter(|c| !c.is_whitespace() && *c != ':').collect();
    anyhow::ensure!(!cleaned.is_empty(), "--control-key is empty");
    anyhow::ensure!(
        cleaned.len() % 2 == 0,
        "--control-key must have an even number of hex digits, got {}",
        cleaned.len()
    );
    let mut out = Vec::with_capacity(cleaned.len() / 2);
    let bytes = cleaned.as_bytes();
    for i in (0..bytes.len()).step_by(2) {
        let hi = (bytes[i] as char)
            .to_digit(16)
            .ok_or_else(|| anyhow::anyhow!("--control-key has a non-hex character at position {i}"))?;
        let lo = (bytes[i + 1] as char)
            .to_digit(16)
            .ok_or_else(|| anyhow::anyhow!("--control-key has a non-hex character at position {}", i + 1))?;
        out.push(((hi << 4) | lo) as u8);
    }
    anyhow::ensure!(
        matches!(out.len(), 16 | 24 | 32),
        "--control-key must be 16/24/32 bytes (AES-128/192/256), got {}",
        out.len()
    );
    Ok(out)
}

fn parse_args() -> Args {
    let mut args = Args::default();
    let mut it = std::env::args().skip(1);
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "-h" | "--help" => args.help = true,
            "--self-test" => args.self_test = true,
            "--name" => args.name = take_value!(it, "--name"),
            "--dev" => args.dev = take_value!(it, "--dev"),
            "--expected-ip" => args.expected_ip = take_value!(it, "--expected-ip"),
            "--alsa-device" => args.alsa_device = take_value!(it, "--alsa-device"),
            "--alsa-selftest" => args.alsa_selftest = take_value!(it, "--alsa-selftest"),
            "--push" => args.push_target = take_value!(it, "--push"),
            "--push-port" => {
                let raw = take_value!(it, "--push-port");
                match raw.parse() {
                    Ok(p) => args.push_port = p,
                    Err(_) => eprintln!("[miplay-native] invalid --push-port: {raw:?}"),
                }
            }
            "--pcm-host" => args.pcm_host = take_value!(it, "--pcm-host"),
            "--pcm-port" => {
                let raw = take_value!(it, "--pcm-port");
                match raw.parse::<u16>() {
                    Ok(p) => args.pcm_port = p,
                    Err(_) => eprintln!("[miplay-native] invalid --pcm-port: {raw:?}"),
                }
            }
            "--idm-instance-id" => {
                args.idm_instance_id = take_value!(it, "--idm-instance-id")
            }
            "--lyra-instance-id" => {
                args.lyra_instance_id = take_value!(it, "--lyra-instance-id")
            }
            "--media-device-id" => {
                args.media_device_id = take_value!(it, "--media-device-id")
            }
            "--interface-name" => args.interface_name = take_value!(it, "--interface-name"),
            "--self-test-seconds" => {
                let raw = take_value!(it, "--self-test-seconds");
                match raw.parse::<f64>() {
                    Ok(s) if s > 0.0 && s <= 3600.0 => args.self_test_seconds = s,
                    _ => eprintln!("[miplay-native] invalid --self-test-seconds: {raw:?}"),
                }
            }
            "--data-dir" => args.data_dir = Some(PathBuf::from(take_value!(it, "--data-dir"))),
            "--session" => args.session = Some(PathBuf::from(take_value!(it, "--session"))),
            "--mitalk-id" => args.mitalk_id = Some(take_value!(it, "--mitalk-id")),
            "--discovery-seconds" => {
                let raw = take_value!(it, "--discovery-seconds");
                match raw.parse::<u64>() {
                    Ok(s) if (1..=3600).contains(&s) => args.discovery_seconds = s,
                    _ => eprintln!("[miplay-native] invalid --discovery-seconds: {raw:?}"),
                }
            }
            "--session-seconds" => {
                let raw = take_value!(it, "--session-seconds");
                match raw.parse::<u64>() {
                    Ok(s) if (1..=86400).contains(&s) => args.session_seconds = s,
                    _ => eprintln!("[miplay-native] invalid --session-seconds: {raw:?}"),
                }
            }
            "--control-port" => {
                let raw = take_value!(it, "--control-port");
                match raw.parse::<u16>() {
                    Ok(p) => args.control_port = p,
                    Err(_) => eprintln!("[miplay-native] invalid --control-port: {raw:?}"),
                }
            }
            "--control-key" => args.control_key_hex = take_value!(it, "--control-key"),
            "--same-account" => args.same_account = true,
            "--serve" => args.serve = true,
            "--control-only" => args.control_only = true,
            "--no-advertise" => args.no_advertise = true,
            "--advertise-ip" => {
                let raw = take_value!(it, "--advertise-ip");
                match raw.parse::<IpAddr>() {
                    Ok(IpAddr::V4(v4)) => args.advertise_ip = Some(v4),
                    other => eprintln!("[miplay-native] invalid --advertise-ip: {other:?}"),
                }
            }
            other => {
                eprintln!("[miplay-native] ignoring unknown argument: {other}");
                args.unknown.push(other.to_string());
            }
        }
    }
    // Convenience for automation: MIKE_MIPLAY_SELF_TEST=1 behaves like --self-test.
    if matches!(
        std::env::var("MIKE_MIPLAY_SELF_TEST").as_deref(),
        Ok("1") | Ok("true") | Ok("TRUE")
    ) {
        args.self_test = true;
    }
    args
}

fn print_help() {
    println!("miplay-native — native MiPlay receiver adapter (Phase 1 skeleton)");
    println!();
    println!("USAGE (contract compatible with miplay_core/receiver.py):");
    println!("  miplay-native --name <device_name> --expected-ip <host> --pcm-port <port> \\");
    println!("      --pcm-host <host> --idm-instance-id <id> --lyra-instance-id <ID> \\");
    println!("      --media-device-id <uuid> [--interface-name <iface>] [options]");
    println!();
    println!("OPTIONS:");
    println!("  --self-test              synthesize 440Hz s16le stereo PCM into the TCP uplink");
    println!("                           (no phone / no Xiaomi account needed)");
    println!("  --self-test-seconds N    self-test duration, default 2");
    println!("  --data-dir PATH          dir with device.json + device-cert.pem (receive mode)");
    println!("  --session PATH           JSON account::Session with serviceToken (receive mode)");
    println!("  --mitalk-id ID           optional mitalk id advertised in the Lyra session");
    println!("  --discovery-seconds N    mDNS discovery window, default 8");
    println!("  --session-seconds N      max Lyra session duration, default 300");
    println!("  --control-port N         control listener port, default 8899, 0 disables");
    println!("  --control-key HEX        AES session key (16/24/32 bytes hex); omitted = observe-only");
    println!("  --same-account           answer isSameAccount with 1 (requires --control-key)");
    println!("  --serve                  clean-room receiver: advertise + plaintext handshake on 8899");
    println!("  --control-only           serve the control channel only; skip mDNS + Lyra handshake");
    println!("  --no-advertise           do not run the mDNS responder in --control-only mode");
    println!("  --advertise-ip IP        LAN IPv4 to advertise (auto-detected by default)");
    println!("  -h, --help               print this text");
    println!();
    println!("Unknown arguments are logged to stderr and ignored.");
}

/// One atomic JSON line on stdout. `event` (or `type`) is what receiver.py reads.
fn emit(event: &str, fields: Value) {
    let mut obj = serde_json::Map::new();
    obj.insert("event".to_string(), Value::String(event.to_string()));
    if let Value::Object(map) = fields {
        for (k, v) in map {
            obj.insert(k, v);
        }
    }
    println!("{}", Value::Object(obj));
    let _ = io::stdout().flush();
}

fn self_test_pcm(
    args: &Args,
    shutdown: &AtomicBool,
) -> anyhow::Result<&'static str> {
    let addr = format!("{}:{}", args.pcm_host, args.pcm_port);
    let deadline = Instant::now() + Duration::from_secs(10);
    let mut stream = loop {
        match TcpStream::connect(&addr) {
            Ok(s) => break s,
            Err(e) => {
                if Instant::now() >= deadline {
                    anyhow::bail!("self-test: cannot connect PCM uplink {addr}: {e}");
                }
                eprintln!("[miplay-native] PCM uplink {addr} not ready ({e}); retrying");
                thread::sleep(Duration::from_millis(200));
            }
        }
    };
    stream.set_nodelay(true).ok();
    eprintln!(
        "[miplay-native] PCM uplink connected: {addr}; generating {:.1}s of {}Hz s16le stereo",
        args.self_test_seconds, 440.0
    );
    emit(
        "stream_started",
        json!({
            "pcm_addr": addr,
            "format": "44100Hz/s16le/2ch",
            "source": "self-test"
        }),
    );
    emit("playback_state", json!({ "playing": true }));

    let step = 2.0 * std::f64::consts::PI * 440.0 / SAMPLE_RATE;
    let mut index = 0usize;
    let mut chunks = 0usize;
    let started = Instant::now();
    while started.elapsed().as_secs_f64() < args.self_test_seconds {
        let mut buf = Vec::with_capacity(FRAMES_PER_CHUNK * BYTES_PER_FRAME);
        for i in 0..FRAMES_PER_CHUNK {
            let v = (6000.0 * (step * (index + i) as f64).sin()) as i16;
            buf.extend_from_slice(&v.to_le_bytes());
            buf.extend_from_slice(&v.to_le_bytes()); // stereo: same tone both channels
        }
        stream
            .write_all(&buf)
            .map_err(|e| anyhow::anyhow!("self-test PCM write to {addr} failed: {e}"))?;
        index += FRAMES_PER_CHUNK;
        chunks += 1;
        if chunks % 8 == 1 {
            emit(
                "audio_frame",
                json!({
                    "source": "self-test",
                    "chunk_bytes": buf.len(),
                    "total_bytes": chunks * FRAMES_PER_CHUNK * BYTES_PER_FRAME
                }),
            );
        }
        // Pace roughly at real time so receiver.py sees a realistic chunk cadence.
        thread::sleep(Duration::from_millis(
            (FRAMES_PER_CHUNK as f64 / SAMPLE_RATE * 1000.0) as u64,
        ));
    }
    emit(
        "stream_stopped",
        json!({
            "reason": "self-test-complete",
            "chunks": chunks,
            "total_bytes": chunks * FRAMES_PER_CHUNK * BYTES_PER_FRAME
        }),
    );
    // Do NOT emit a trailing playback_state{playing:false} here: receiver.py
    // maps `stream_stopped` -> "stopped", but a later playback_state event
    // would overwrite that with "paused".  `stream_stopped` alone is correct.
    emit("exit", json!({ "code": 0, "reason": "self-test-complete" }));
    // The proprietary bridge stays resident until receiver.py sends
    // {"command":"shutdown"} on stdin.  Mirror that when stdin is a pipe so
    // MiPlayReceiver.stop() sees an orderly exit instead of "exited unexpectedly".
    // On an interactive terminal (--self-test from a shell) exit immediately.
    let stdin_is_pipe = unsafe { libc::isatty(0) == 0 };
    if stdin_is_pipe {
        let grace = Instant::now() + Duration::from_secs(5);
        while !shutdown.load(Ordering::Relaxed) && Instant::now() < grace {
            thread::sleep(Duration::from_millis(50));
        }
    }
    Ok("self-test-complete")
}

fn interface_ipv4(name: &str) -> Option<Ipv4Addr> {
    unsafe {
        let mut head: *mut libc::ifaddrs = std::ptr::null_mut();
        if libc::getifaddrs(&mut head) != 0 {
            return None;
        }
        let mut cur = head;
        let mut found = None;
        while !cur.is_null() {
            let ifa = &*cur;
            if !ifa.ifa_name.is_null()
                && !ifa.ifa_addr.is_null()
                && (*ifa.ifa_addr).sa_family as i32 == libc::AF_INET
            {
                let iface = std::ffi::CStr::from_ptr(ifa.ifa_name).to_string_lossy();
                if iface == name {
                    let sin = &*(ifa.ifa_addr as *const libc::sockaddr_in);
                    found = Some(Ipv4Addr::from(u32::from_be(sin.sin_addr.s_addr)));
                    break;
                }
            }
            cur = ifa.ifa_next;
        }
        libc::freeifaddrs(head);
        found
    }
}

fn same_lan24(addr: IpAddr, iface: Ipv4Addr) -> bool {
    match addr {
        IpAddr::V4(v) => v.octets()[0..3] == iface.octets()[0..3],
        IpAddr::V6(_) => false,
    }
}

fn load_session_config(args: &Args) -> anyhow::Result<Arc<SessionConfig>> {
    // The launcher (miplay_core.cli) does not pass --data-dir; fall back to the
    // continuity data directory that already holds device.json + device-cert.pem.
    let data_dir = args
        .data_dir
        .clone()
        .or_else(|| std::env::var("MIKE_DEVICE_DATA_DIR").ok().map(PathBuf::from))
        .ok_or_else(|| {
            anyhow::anyhow!(
                "--data-dir <path> is required in receive mode (must contain device.json and device-cert.pem)"
            )
        })?;
    for required in ["device.json", "device-cert.pem"] {
        let path = data_dir.join(required);
        anyhow::ensure!(
            path.is_file(),
            "missing {} — handshake::sync_target cannot authenticate",
            path.display()
        );
    }
    let session_path = args.session.clone().ok_or_else(|| {
        anyhow::anyhow!("--session <json> is required in receive mode (account::Session with serviceToken)")
    })?;
    let session: account::Session = serde_json::from_slice(&std::fs::read(&session_path)?)?;
    anyhow::ensure!(
        !session.service_token.is_empty(),
        "session file has an empty serviceToken"
    );
    let receive_dir = data_dir.join("received");
    std::fs::create_dir_all(&receive_dir)?;
    // Never print token contents.
    eprintln!(
        "[miplay-native] session loaded from {} (credentials never logged)",
        session_path.display()
    );
    // 妙播本身只按主账号跑；副账号列表照样带进去，握手时按对端账号挑证书。
    let accounts = account::list_accounts(&data_dir);
    Ok(Arc::new(SessionConfig {
        data_dir,
        receive_dir,
        // 妙播不接收文件，接收目录表留空（回落到 receive_dir）
        receive_dirs: std::sync::Arc::new(std::sync::RwLock::new(std::collections::HashMap::new())),
        session,
        mitalk_id: args.mitalk_id.clone(),
        accounts,
    }))
}

fn map_sync_event(event: &SyncEvent) -> (String, Value) {
    match event {
        SyncEvent::Connecting(addr) => {
            ("connecting".into(), json!({ "addr": addr.to_string() }))
        }
        SyncEvent::Authenticating => ("authenticating".into(), json!({})),
        SyncEvent::Connected => (
            "lyra_secure_channel_established".into(),
            json!({ "transport": "kcp+aes256gcm" }),
        ),
        SyncEvent::PeerCapabilities(peer) => (
            "lyra_logical_connection_established".into(),
            json!({
                "peer_name": peer.name,
                "peer_id_prefix": peer.id.chars().take(8).collect::<String>(),
                "device_type": peer.device_type,
                "service_count": peer.services.len(),
            }),
        ),
        SyncEvent::IncomingStarted { operation_id, file_name, file_count, total_size } => (
            "lyra_incoming_started".into(),
            json!({ "operation_id": operation_id, "file_name": file_name,
                    "file_count": file_count, "total_size": total_size }),
        ),
        SyncEvent::IncomingProgress { operation_id, received, total } => (
            "lyra_incoming_progress".into(),
            json!({ "operation_id": operation_id, "received": received, "total": total }),
        ),
        SyncEvent::IncomingCompleted { operation_id, files } => (
            "lyra_incoming_completed".into(),
            json!({ "operation_id": operation_id, "files": files }),
        ),
        SyncEvent::IncomingFailed { operation_id, error } => (
            "error".into(),
            json!({ "message": format!("incoming transfer {operation_id}: {error}") }),
        ),
        SyncEvent::ClipboardSent(n) => {
            ("lyra_clipboard_sent".into(), json!({ "bytes": n }))
        }
        SyncEvent::ClipboardReceived(n) => {
            ("lyra_clipboard_received".into(), json!({ "bytes": n }))
        }
        SyncEvent::ClipboardImageOffered => {
            ("lyra_clipboard_image_offered".into(), json!({}))
        }
    }
}

/// 当前 WFD 会话的 stop 标志。run_session 只在退出后自己 store(true)，
/// 控制线程在开新会话前用它叫停旧的，防止会话泄漏（每轮泄漏一对线程 + 一个
/// ffmpeg 子进程，日常收流只有 ~30MB，但泄漏多了会推高整机内存）。
static WFD_SESSION_STOP: std::sync::Mutex<Option<Arc<AtomicBool>>> =
    std::sync::Mutex::new(None);

fn watch_stdin(shutdown: Arc<AtomicBool>, stop: Arc<AtomicBool>) {
    let stdin = io::stdin();
    for line in stdin.lock().lines() {
        match line {
            Ok(text) if !text.trim().is_empty() => {
                match serde_json::from_str::<Value>(text.trim()) {
                    Ok(value) => {
                        let command = value.get("command").and_then(Value::as_str).unwrap_or("");
                        if command == "shutdown" {
                            eprintln!("[miplay-native] stdin: shutdown requested");
                            shutdown.store(true, Ordering::Relaxed);
                            stop.store(true, Ordering::Relaxed);
                            break;
                        }
                        eprintln!(
                            "[miplay-native] stdin command '{command}' not implemented in Phase 1"
                        );
                        emit("command_ignored", json!({ "command": command }));
                    }
                    Err(_) => eprintln!("[miplay-native] stdin: ignoring non-JSON line"),
                }
            }
            Ok(_) => {}
            Err(e) => {
                eprintln!("[miplay-native] stdin read error: {e}");
                break;
            }
        }
    }
    shutdown.store(true, Ordering::Relaxed);
    stop.store(true, Ordering::Relaxed);
}

fn run_receive(
    args: &Args,
    shutdown: Arc<AtomicBool>,
    stop: Arc<AtomicBool>,
) -> anyhow::Result<&'static str> {
    // 0. mDNS 广告先起来：手机会靠它发现 MePro，不能等到握手/媒体就绪才广播，
    //    否则一旦没发现对端就整个模式退出，手机永远看不到这台设备。
    if !args.no_advertise {
        spawn_advertiser(args, shutdown.clone());
    }

    // 1. Control channel on 8899: a real listener, not a placeholder.
    //    Occupied port -> error event + non-zero exit, never a silent fallback
    //    (same contract the proprietary bridge had).
    //    Without --control-key we still bind and observe (no decrypt, no reply),
    //    so a release build leaves diagnosable evidence instead of failing mute.
    let control_key: Option<Vec<u8>> = if args.control_key_hex.is_empty() {
        eprintln!(
            "[miplay-native] no --control-key: control channel runs in observe-only mode (frames counted, no reply)"
        );
        None
    } else {
        Some(parse_hex_key(&args.control_key_hex)?)
    };
    let _control_thread = if args.control_port == 0 {
        eprintln!("[miplay-native] control listener disabled (--control-port 0)");
        None
    } else {
        let addr = format!("{}:{}", control_bind_addr(), args.control_port);
        let mut server = control::server::ControlServer::bind(
            &addr,
            control_key.as_deref(),
            shutdown.clone(),
        )
        .map_err(|e| {
            anyhow::anyhow!(
                "control port {} unusable: {e:#} (stop the old mixplay.cli serve / miplay-bridge first)",
                args.control_port
            )
        })?;
        server.set_same_account(args.same_account);
        eprintln!(
            "[miplay-native] control listener on {}:{} (has_key={})",
            control_bind_addr(),
            args.control_port,
            server.has_key()
        );
        let handle = thread::spawn(move || {
            if let Err(error) = server.serve(|name, fields| emit(name, fields)) {
                emit("error", json!({ "message": format!("control server: {error:#}") }));
            }
        });
        Some(handle)
    };

    // 2. Discovery through the shared Lyra mDNS browser.
    let mut browser = MdnsBrowser::new()?;
    if let Ok(ip) = args.expected_ip.parse::<IpAddr>() {
        if !ip.is_unspecified() && !ip.is_loopback() {
            browser.set_unicast_peers(vec![ip]);
            eprintln!("[miplay-native] unicast mDNS probe to {ip}");
        }
    }
    let iface_ip = if args.interface_name.is_empty() {
        None
    } else {
        let found = interface_ipv4(&args.interface_name);
        eprintln!(
            "[miplay-native] --interface-name {} resolved to {:?}",
            args.interface_name, found
        );
        found
    };
    let mut endpoints: Vec<DiscoveredEndpoint> = Vec::new();
    let discover_deadline = Instant::now() + Duration::from_secs(args.discovery_seconds);
    while Instant::now() < discover_deadline {
        for ep in browser.poll() {
            if let Some(ip) = iface_ip {
                if !same_lan24(ep.addr.ip(), ip) {
                    continue;
                }
            }
            if endpoints.iter().any(|known| known.addr == ep.addr) {
                continue;
            }
            emit(
                "device_discovered",
                json!({
                    "addr": ep.addr.to_string(),
                    "device_id": ep.device_id_hex,
                    "device_type": ep.device_type,
                    "model": ep.model,
                }),
            );
            endpoints.push(ep);
        }
        thread::sleep(Duration::from_millis(200));
    }
    if endpoints.is_empty() {
        // 没发现对端不能退出：mDNS 广告和媒体服务要一直活着，否则手机会看不到我们。
        emit(
            "discovery_empty",
            json!({"seconds": args.discovery_seconds, "expected_ip": args.expected_ip}),
        );
    }

    // 3. Session skeleton. Credentials are read but never logged.
    let cfg = load_session_config(args)?;

    // 4. Bridge handshake::sync_target into JSON events on a worker thread.
    let (tx, rx) = mpsc::channel::<(String, Value)>();
    let target: SocketAddr = endpoints
        .first()
        .map(|ep| ep.addr)
        .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 9)));
    let cfg_worker = cfg.clone();
    let stop_worker = stop.clone();
    let worker = thread::spawn(move || {
        let result = handshake::sync_target(&cfg_worker, target, &stop_worker, &|event| {
            let (name, fields) = map_sync_event(&event);
            let _ = tx.send((name, fields));
        });
        let fields = match &result {
            Ok(()) => json!({ "ok": true }),
            Err(error) => json!({ "ok": false, "error": format!("{error:#}") }),
        };
        let _ = tx.send(("__handshake_result__".into(), fields));
    });

    let mut failure: Option<String> = None;
    let session_deadline = Instant::now() + Duration::from_secs(args.session_seconds);
    let reason;
    loop {
        if shutdown.load(Ordering::Relaxed) {
            reason = "shutdown";
            break;
        }
        match rx.recv_timeout(Duration::from_millis(200)) {
            Ok((name, fields)) if name == "__handshake_result__" => {
                let ok = fields.get("ok").and_then(Value::as_bool).unwrap_or(false);
                if !ok {
                    failure = Some(
                        fields
                            .get("error")
                            .and_then(Value::as_str)
                            .unwrap_or("handshake failed")
                            .to_string(),
                    );
                    reason = "handshake-error";
                } else {
                    reason = "session-ended";
                }
                break;
            }
            Ok((name, fields)) => emit(&name, fields),
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                reason = "worker-disconnected";
                break;
            }
        }
        if Instant::now() >= session_deadline {
            reason = "timeout";
            break;
        }
    }
    stop.store(true, Ordering::Relaxed);
    let _ = worker.join();
    if let Some(message) = failure {
        anyhow::bail!("Lyra session failed: {message}");
    }
    Ok(reason)
}

/// 只做控制通道：守着 8899 等手机连进来。
///
/// 真实拓扑是「手机 → NAS:8899」（抓包实证 192.168.5.192:45998 → 192.168.5.2:8899），
/// 而 `run_receive` 走的是 Lyra 的「拨出去」流程，两者方向相反。
/// 这个入口专门用来在真机上验证控制帧解析：手机连上来，我们把收到的每一帧
/// 原样上报，有密钥就解密并应答，没密钥就只报长度与计数。
/// 起 mDNS 广播线程（`--control-only` 与 `--serve` 共用）。
///
/// 不广播的话手机在妙播里看不到净室接收端；`--no-advertise` 可关掉，
/// 便于与第三方桥接并存时只保留一套广播。
/// 由 IDM instance id 推导 mDNS `idHash`。
///
/// `idHash = base64url(sha256(idm_instance_id))[..3]`。真机验证：
/// `1c86d7c2-5b64-2598-326d-cf75268b9525` → `R6j`，与 bridge 广播的完全一致。
///
/// 这个 3 字符值必须同时用于三处，否则 HyperOS 无法把 mDNS 发现的 route 和
/// 控制通道里的身份关联起来：`_mi-connect` 的 idHash、`_lyra-mdns` 的
/// instance 后缀前缀、以及 cmd 31 GetDeviceInfo 的 deviceId。
fn idm_short_id(seed: &str) -> String {
    use base64::Engine as _;
    use sha2::{Digest, Sha256};
    let d = Sha256::digest(seed.as_bytes());
    let b = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(d);
    b.chars().take(3).collect()
}

fn spawn_advertiser(args: &Args, shutdown: Arc<AtomicBool>) {
    if args.no_advertise {
        return;
    }
    let ipv4 = args.advertise_ip.unwrap_or_else(|| {
        local_ipv4_interfaces()
            .into_iter()
            .next()
            .unwrap_or_else(|| Ipv4Addr::new(127, 0, 0, 1))
    });
    let lyra_instance = args.lyra_instance_id.trim().to_ascii_uppercase();
    if lyra_instance.len() != 8 || !lyra_instance.bytes().all(|b| b.is_ascii_hexdigit()) {
        emit(
            "advertise_error",
            json!({"error": "--lyra-instance-id must be 8 hex digits (e.g. DEADBEEF)"}),
        );
        return;
    }
    // MIKE_DEVICE_NAME / MIKE_DEV 允许不改启动参数就换广播身份。
    let name = std::env::var("MIKE_DEVICE_NAME")
        .ok()
        .map(|v| v.trim().to_owned())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| {
            if args.name.is_empty() {
                "MePro".to_owned()
            } else {
                args.name.clone()
            }
        });
    let dev = std::env::var("MIKE_DEV")
        .ok()
        .map(|v| v.trim().to_owned())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| args.dev.trim().to_owned());
    // idHash 必须来自 IDM instance id（不是 8 字符的 Lyra instance id），
    // 否则 HyperOS 关联不上两条发现路径。缺省时回退到 lyra_instance。
    let id_seed = if args.idm_instance_id.trim().is_empty() {
        lyra_instance.clone()
    } else {
        args.idm_instance_id.clone()
    };
    // idHash 是「三字符短 ID 的 Base64」，不是短 ID 本身。参考实现里的例子：
    // 账号身份 `bsl` 广播成 `YnNs`。我们之前直接把 `R6j` 当成 idHash 发出去，
    // 手机拿它对不上账号身份，记录就只是列表里一条没有名字的项。
    let id_hash: String = {
        use base64::Engine as _;
        base64::engine::general_purpose::STANDARD.encode(idm_short_id(&id_seed).as_bytes())
    };
    let iface_name = args.interface_name.trim().to_owned();
    thread::spawn(move || {
        match advertise::Advertiser::bind(ipv4, &lyra_instance, &name, &id_hash, &dev, &iface_name) {
            Ok(mut adv) => {
                if let Err(e) = adv.serve(shutdown, |n, f| emit(n, f)) {
                    emit("advertise_error", json!({"error": e.to_string()}));
                }
            }
            Err(e) => emit("advertise_error", json!({"error": e.to_string()})),
        }
    });
}

/// 净室接收端模式：advertise 自己 + 守 8899，跑**明文握手**到能力协商完成。
///
/// 握手顺序见 `miplay::control::handshake_server`（cmd 54→55/40→41→34→0→34/34/1）。
/// 到 `AuthPending` 后 cmd 2/3 的 `authMsg` 需要会话密钥，来源未解，
/// 本模式**只记录不响应**，用来观察手机在缺少认证应答时的真实行为。
/// 媒体通道需要的运行期参数（PCM 落点 + 本端网卡地址）。
#[derive(Clone)]
struct MediaCtx {
    pcm: Option<std::net::SocketAddr>,
    local_ip: Ipv4Addr,
    alsa: Option<String>,
}

fn run_serve(args: &Args, shutdown: Arc<AtomicBool>) -> anyhow::Result<&'static str> {
    anyhow::ensure!(
        args.control_port != 0,
        "--serve requires a non-zero --control-port"
    );
    let addr = format!("{}:{}", control_bind_addr(), args.control_port);
    let listener = TcpListener::bind(&addr)?;
    listener.set_nonblocking(true)?;
    // 本端上报的 did：默认用真机取样里第三方桥接报的那个 14 位数字，
    // 可用 MIKE_SERVE_DID 覆盖。
    let did = std::env::var("MIKE_SERVE_DID")
        .ok()
        .map(|v| v.trim().to_owned())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| "09439343079670".to_owned());
    emit(
        "serve_listening",
        json!({
            "addr": addr,
            "did": did,
            "advertise": !args.no_advertise,
            "alsa": if args.alsa_device.trim().is_empty() { "off".to_owned() } else { args.alsa_device.clone() },
        }),
    );
    spawn_advertiser(args, shutdown.clone());

    // 与 mDNS 广播里那个 idHash 保持同一个值，cmd 31 的 deviceId 必须与它一致。
    let id_seed = if args.idm_instance_id.trim().is_empty() {
        args.lyra_instance_id.clone()
    } else {
        args.idm_instance_id.clone()
    };
    // idHash 是「三字符短 ID 的 Base64」，不是短 ID 本身。参考实现里的例子：
    // 账号身份 `bsl` 广播成 `YnNs`。我们之前直接把 `R6j` 当成 idHash 发出去，
    // 手机拿它对不上账号身份，记录就只是列表里一条没有名字的项。
    let id_hash: String = {
        use base64::Engine as _;
        base64::engine::general_purpose::STANDARD.encode(idm_short_id(&id_seed).as_bytes())
    };

    // 媒体通道参数：PCM 落点（--pcm-port 为 0 时只统计不落地）+ 本端网卡地址
    // （真机 MultiPort 里声明的是本端源端口，必须绑定在这块网卡上）。
    let media_ctx = MediaCtx {
        pcm: if args.pcm_port == 0 {
            None
        } else {
            format!("{}:{}", args.pcm_host, args.pcm_port).parse().ok()
        },
        local_ip: interface_ipv4(&args.interface_name).unwrap_or(Ipv4Addr::UNSPECIFIED),
        alsa: if args.alsa_device.trim().is_empty() {
            None
        } else {
            Some(args.alsa_device.trim().to_owned())
        },
    };

    while !shutdown.load(Ordering::Relaxed) {
        match listener.accept() {
            Ok((stream, peer)) => {
                // 每条连接一套独立的状态机与帧计数：手机重试时会重新从
                // cmd 54 开始，复用上一轮的 AwaitCaps 状态会导致本端不该答。
                let mut hs = mi_continuity_linux::miplay::control::handshake_server::
                    ServerHandshake::new(did.clone());
                let mut count: u32 = 0;
                emit(
                    "serve_peer",
                    json!({"peer": peer.to_string(), "stage": format!("{:?}", hs.stage())}),
                );
                let idh = id_hash.clone();
                let stop = shutdown.clone();
                let ctx = media_ctx.clone();
                // 每条连接一个线程。真机的手机/平板会长期挂心跳（每 5 秒一次），
                // 单线程 accept 会被一条空闲连接堵死：其它设备连进来只发得出一帧
                // cmd 54 就再也收不到应答，表现就是「设备从妙播列表里消失」。
                thread::spawn(move || {
                    let mut hs = hs;
                    let mut count = count;
                    if let Err(e) =
                        serve_one_connection(stream, &mut hs, &mut count, &stop, &idh, &ctx)
                    {
                        emit("serve_conn_error", json!({"error": format!("{e:#}")}));
                    }
                });
            }
            Err(ref e) if e.kind() == io::ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(200));
            }
            Err(e) => {
                emit("serve_accept_error", json!({"error": e.to_string()}));
                thread::sleep(Duration::from_millis(500));
            }
        }
    }
    Ok("serve-stopped")
}

/// 处理一条控制连接：按 9 字节外层包裹取帧，喂握手状态机，把应答写回。
/// 处理一条控制连接：明文握手 → SafetyData 加密 → cmd 2/3 认证。
fn serve_one_connection(
    mut stream: TcpStream,
    hs: &mut mi_continuity_linux::miplay::control::handshake_server::ServerHandshake,
    count: &mut u32,
    shutdown: &Arc<AtomicBool>,
    id_hash: &str,
    media: &MediaCtx,
) -> anyhow::Result<()> {
    use mi_continuity_linux::miplay::control::{
        auth::{AuthState, ALG_SHA256},
        handshake_server::Stage,
        outer,
        plain::{self, PlainFrame},
        safety::{self, DirectionalCipher},
    };
    use std::net::SocketAddr;

    stream.set_read_timeout(Some(Duration::from_millis(300)))?;
    let _ = stream.set_nodelay(true);

    // authKey 由 TCP 四元组推导：receiver = 本端音箱地址（:8899），sender = 手机。
    let auth_key = match (stream.peer_addr()?, stream.local_addr()?) {
        (SocketAddr::V4(peer), SocketAddr::V4(local)) => {
            Some(safety::derive_auth_key(local, peer))
        }
        _ => None,
    };
    let make_cipher = |k: &str| DirectionalCipher::from_auth_key(k).ok();
    let mut cipher_in = auth_key.as_deref().and_then(make_cipher);
    let mut cipher_out = auth_key.as_deref().and_then(make_cipher);
    let mut auth = AuthState::new(ALG_SHA256);
    let mut auth_done = false;

    emit(
        "serve_key",
        json!({
            "auth_key_present": auth_key.is_some(),
            "peer": stream.peer_addr().map(|a| a.to_string()).unwrap_or_default(),
            "local": stream.local_addr().map(|a| a.to_string()).unwrap_or_default(),
        }),
    );

    let mut buf: Vec<u8> = Vec::new();
    let mut chunk = [0u8; 8192];
    // 媒体真正开始后要补发的两条 NOTIFY（first-audiopcm=1 / state=2）。
    // 手机收到这两条才会把 UI 从「连接中」切成「播放中」；不发就一直卡在
    // 连接中，约 30 秒后主动发 wfd_trigger_method: TEARDOWN 收摊。
    let mut notify_seq: u32 = 100;
    let mut notify_sent = false;
    // 每个投屏会话要单独判「首帧媒体到了没有」，否则上一轮的计数会提前触发。
    let mut media_baseline: u64 = 0;
    loop {
        if shutdown.load(Ordering::Relaxed) {
            return Ok(());
        }
        match stream.read(&mut chunk) {
            Ok(0) => {
                emit(
                    "serve_peer_closed",
                    json!({"stage": format!("{:?}", hs.stage()), "auth": auth_done}),
                );
                return Ok(());
            }
            Ok(n) => buf.extend_from_slice(&chunk[..n]),
            Err(ref e)
                if e.kind() == io::ErrorKind::WouldBlock || e.kind() == io::ErrorKind::TimedOut =>
            {
                continue;
            }
            Err(e) => return Err(e.into()),
        }
        if !notify_sent
            && mi_continuity_linux::miplay::media::rtsp::MEDIA_RTP_TOTAL.load(Ordering::Relaxed)
                > media_baseline
        {
            notify_sent = true;
            for (label, value) in [("first-audiopcm", 1u8), ("state", 2u8)] {
                let mut payload = vec![label.len() as u8];
                payload.extend_from_slice(label.as_bytes());
                payload.push(0x03); // 标量类型标记
                payload.push(value);
                if let Some(c) = cipher_out.as_mut() {
                    if let Ok(env) = c.seal(&payload) {
                        let wire = outer::encode(34, outer::outer_type_for(34), notify_seq, &env)?;
                        notify_seq = notify_seq.wrapping_add(1);
                        stream.write_all(&wire)?;
                        emit(
                            "serve_notify",
                            json!({"cid": 34, "label": label, "value": value}),
                        );
                    }
                }
            }
        }
        loop {
            let Some((head, body, used)) = outer::take(&buf) else {
                break;
            };
            buf.drain(..used);

            // 入站：以 000701e0 开头的帧是 SafetyData 信封，需要解密。
            // 解出的明文本身又是「OPack 头 + JSON」，交给下面的 plain 层。
            let sealed = body.starts_with(&safety::ENVELOPE_MAGIC);
            let inner: Vec<u8> = if sealed {
                match cipher_in.as_mut().map(|c| c.open(&body)) {
                    Some(Ok(v)) => v,
                    Some(Err(e)) => {
                        emit("serve_decrypt_error", json!({"cid": head.cid, "error": e.to_string()}));
                        continue;
                    }
                    None => {
                        emit("serve_decrypt_skipped", json!({"cid": head.cid, "len": body.len()}));
                        continue;
                    }
                }
            } else {
                body.clone()
            };

            // 明文可读时带上内容，便于实现后续命令的应答（cmd 30/88/26 等）。
            let inner_text = String::from_utf8_lossy(&inner);
            let printable = inner_text.chars().all(|c| c.is_ascii_graphic() || c == '\n' || c == '\t' || c == ' ')
                && !inner.is_empty();
            emit(
                "serve_frame",
                json!({
                    "cid": head.cid,
                    "outer": head.outer_type,
                    "count": head.count,
                    "len": body.len(),
                    "sealed": sealed,
                    "inner_len": inner.len(),
                    "inner_text": if printable { inner_text.chars().take(400).collect::<String>() } else { String::new() },
                    // 二进制内层（媒体帧等）也要能看到前 64 字节，否则只能干瞪眼。
                    "inner_hex": if printable || inner.is_empty() {
                        String::new()
                    } else {
                        inner.iter().take(64).map(|b| format!("{b:02x}")).collect::<String>()
                    },
                    "stage": format!("{:?}", hs.stage()),
                }),
            );

            // cmd 2/3 的认证处理（inner 是 OPack + JSON）
            if matches!(head.cid, 2 | 3) {
                if let (frames, _) = plain::decode(&inner) {
                    if let Some(f) = frames.first() {
                        if let Some(k) = auth_key.as_deref() {
                            let r = if head.cid == 2 {
                                auth.on_peer_auth_message(&f.body)
                            } else {
                                auth.verify_peer_ack(k, &f.body)
                            };
                            match r {
                                Ok(handled) => emit(
                                    "serve_auth",
                                    json!({"cid": head.cid, "handled": handled, "stage": format!("{:?}", auth.stage())}),
                                ),
                                Err(e) => emit("serve_auth_error", json!({"cid": head.cid, "error": e.to_string()})),
                            }
                        }
                    }
                }
                // 真机顺序是「本端 cmd2 → 对端 cmd2 → 对端 cmd3 → 本端 cmd3」：
                // 收到对端 cmd2 时只记下它的 authMsg，等它的 cmd3 到了再回本端 cmd3。
                if head.cid == 3 && !auth_done {
                    if let (Some(k), Some(c)) = (auth_key.as_deref(), cipher_out.as_mut()) {
                        if let Ok(payload) = auth.build_ack_payload(k) {
                            if let Ok(opack) = plain::encode(&PlainFrame::ack(payload)) {
                                if let Ok(env) = c.seal(&opack) {
                                    let wire = outer::encode(3, outer::outer_type_for(3), *count, &env)?;
                                    *count = count.wrapping_add(1);
                                    stream.write_all(&wire)?;
                                    emit("serve_reply", json!({"cid": 3, "sealed": true, "len": env.len()}));
                                }
                            }
                        }
                    }
                }
                if head.cid == 3 && format!("{:?}", auth.stage()) == "Established" {
                    auth_done = true;
                    emit("serve_secure_channel", json!({"note": "SafetyAuth 完成，后续控制帧均为加密"}));
                }
                continue;
            }

            // 固定应答表：明文字节逐条取自真机 `capture.pcap`（第三方桥接 → 手机）。
            //
            // 关键点：这些应答的**密文载荷是裸字节，不带 OPack 头**。
            // 真机里 cmd 89/27/87 等解出来的明文是 0 字节（blen=25 → 密文 16），
            // cmd 53/15/29/23 是 5 字节（`00 00 00 00 xx`）。早期版本给它们套了
            // 9 字节 OPack 头，线上长度碰巧一样，但内容错位，手机解析后不再推进。
            const FIXED_REPLY_OF: &[(u16, u16, &[u8])] = &[
                (88, 89, b""),
                (26, 27, b""),
                (86, 87, b""),
                (4, 5, b""),
                (6, 7, b""),
                (18, 19, b""),
                (64, 65, b""),
                (52, 53, &[0x00, 0x00, 0x00, 0x00, 0x01]), // mirrorMode = 1
                (14, 15, &[0x00, 0x00, 0x00, 0x00, 0x32]), // 音量 = 50
                (28, 29, &[0x00, 0x00, 0x00, 0x00, 0x00]),
                (22, 23, &[0x00, 0x00, 0x00, 0x00, 0x00]),
            ];
            if let Some((_, reply_cid, body)) = FIXED_REPLY_OF.iter().find(|(q, _, _)| *q == head.cid) {
                if let Some(c) = cipher_out.as_mut() {
                    if let Ok(env) = c.seal(body) {
                        // count 用请求帧的 count（真机就是这么回的）。
                        let wire = outer::encode(*reply_cid, outer::outer_type_for(*reply_cid), head.count, &env)?;
                        stream.write_all(&wire)?;
                        emit("serve_reply", json!({"cid": reply_cid, "sealed": true, "count": head.count, "empty": body.is_empty(), "len": env.len()}));
                    }
                }
                continue;
            }

            // cmd 30 → cmd 31 GetDeviceInfo（键值 TLV）。真机里紧随其后还会发 cmd 89。
            //
            // 明文载荷是**裸 TLV**（`00 | totalLen:u16 BE | 表`），不带 OPack 头：
            // 抓包里 cmd 31 解出来的 211 字节以 `00 00 d0` 开头，不是 `03 'cmd'`。
            if head.cid == 30 {
                if let Some(c) = cipher_out.as_mut() {
                    use mi_continuity_linux::miplay::control::device_info::{
                        build_device_info, DEFAULT_MODEL,
                    };
                    let payload = build_device_info(&id_hash, "4", DEFAULT_MODEL);
                    if let Ok(env) = c.seal(&payload) {
                        let wire = outer::encode(31, outer::outer_type_for(31), head.count, &env)?;
                        stream.write_all(&wire)?;
                        emit("serve_reply", json!({"cid": 31, "sealed": true, "count": head.count, "len": env.len(), "kv_len": payload.len()}));
                    }
                }
                continue;
            }

            // cmd 12（SetVolume）：载荷前 4 字节是大端百分比（0..100）。
            // 真机回一个空 body 的 ACK（cmd 13），音量值只体现在事件里。
            // 这里把音量转成事件交给控制台，由它去调云端把音箱设成同一个值。
            if head.cid == 12 {
                let percent = if inner.len() >= 4 {
                    i32::from_be_bytes([inner[0], inner[1], inner[2], inner[3]]).clamp(0, 100)
                } else {
                    100
                };
                emit(
                    "volume",
                    json!({"percent": percent, "source": "xiaomi", "raw_len": inner.len()}),
                );
                if let Some(c) = cipher_out.as_mut() {
                    if let Ok(env) = c.seal(&[]) {
                        let wire = outer::encode(13, outer::outer_type_for(13), head.count, &env)?;
                        stream.write_all(&wire)?;
                        emit("serve_reply", json!({"cid": 13, "sealed": true, "count": head.count, "len": env.len(), "note": "setVolumeAck"}));
                    }
                }
                // ACK 之后必须再把「已应用」的音量推回去（cmd 34 通知，
                // body = 06 "volume" 07 <percent BE u32>）。少了这一条，
                // HyperOS 会在滑动手势结束后把它缓存的旧音量恢复回去，
                // 表现就是「调了又自己弹回来」。
                static VOL_SEQ: std::sync::atomic::AtomicU32 =
                    std::sync::atomic::AtomicU32::new(10);
                if let Some(c) = cipher_out.as_mut() {
                    let mut body = Vec::with_capacity(12);
                    body.push(6);
                    body.extend_from_slice(b"volume");
                    body.push(7);
                    body.extend_from_slice(&(percent as u32).min(100).to_be_bytes());
                    if let Ok(env) = c.seal(&body) {
                        let seq = VOL_SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                        let wire = outer::encode(34, outer::outer_type_for(34), seq, &env)?;
                        stream.write_all(&wire)?;
                        emit("serve_reply", json!({"cid": 34, "sealed": true, "count": seq, "len": env.len(), "note": "volumeNotify"}));
                    }
                }
                continue;
            }

            // cmd 20（GetMediaInfo）→ 真机回的是 cmd 34 推送 mediaInfoEx。
            // 明文 29 字节，与开机时那条 cmd 34 完全一致（无 OPack 头）。
            const MEDIA_INFO_EX: &[u8] = &[
                0x0b, b'm', b'e', b'd', b'i', b'a', b'I', b'n', b'f', b'o', b'E', b'x', 0x16, 0x00, 0x00,
                0x00, 0x0c, 0x06, b'm', b'T', b'i', b't', b'l', b'e', 0x14, 0x00, 0x00, 0x00, 0x00,
            ];
            if head.cid == 20 {
                if let Some(c) = cipher_out.as_mut() {
                    if let Ok(env) = c.seal(MEDIA_INFO_EX) {
                        let wire = outer::encode(34, outer::outer_type_for(34), head.count, &env)?;
                        stream.write_all(&wire)?;
                        emit("serve_reply", json!({"cid": 34, "sealed": true, "count": head.count, "len": env.len(), "note": "mediaInfoEx"}));
                    }
                }
                continue;
            }

            // 加密态 cmd 0 = Open：载荷是 `wfd://<手机IP>:<端口>?mirrorMode=1`。
            // 妙播投流的最后一步：本端主动连过去做 WFD RTSP 协商，再把媒体拉回来。
            // 明文阶段的能力协商也是 cmd 0，靠 outer_type 区分（0x14 vs 0）。
            if head.cid == 0 && head.outer_type == 0 && !inner.is_empty() {
                let text = String::from_utf8_lossy(&inner)
                    .trim_end_matches('\0')
                    .to_string();
                if let Some(rest) = text.strip_prefix("wfd://") {
                    let hostport = rest.split('?').next().unwrap_or("");
                    match hostport.parse::<std::net::SocketAddrV4>() {
                        Ok(addr) => {
                            emit("wfd_open", json!({"url": text, "addr": addr.to_string()}));
                            notify_sent = false;
                            media_baseline = mi_continuity_linux::miplay::media::rtsp::MEDIA_RTP_TOTAL
                                .load(Ordering::Relaxed);
                            // HyperOS 只有消费过一条加密的空 mediaInfoEx 才会安装
                            // reverse-control / 元数据回调；不发就一直停在「连接中」，
                            // 约 30 秒后自己发 wfd_trigger_method: TEARDOWN 收摊。
                            // 参考 miair-play control.rs open()：Open 的应答就是这条 NOTIFY。
                            if let Some(c) = cipher_out.as_mut() {
                                if let Ok(env) = c.seal(MEDIA_INFO_EX) {
                                    let wire = outer::encode(
                                        34,
                                        outer::outer_type_for(34),
                                        notify_seq,
                                        &env,
                                    )?;
                                    notify_seq = notify_seq.wrapping_add(1);
                                    stream.write_all(&wire)?;
                                    emit(
                                        "serve_notify",
                                        json!({"cid": 34, "label": "mediaInfoEx", "note": "on-open"}),
                                    );
                                }
                            }
                            let local_ip = media.local_ip;
                            let pcm = media.pcm;
                            let alsa = media.alsa.clone();
                            let stop = Arc::new(AtomicBool::new(false));
                            // 记下本次会话的 stop 标志：同一控制连接上收到新一轮
                            // wfd:// 时（TEARDOWN 后重投），旧会话必须被叫停，
                            // 否则每轮留下一对「读线程 + 解码线程 + ffmpeg」。
                            {
                                let mut guard =
                                    WFD_SESSION_STOP.lock().unwrap_or_else(|e| e.into_inner());
                                if let Some(old) = guard.take() {
                                    old.store(true, Ordering::Relaxed);
                                }
                                *guard = Some(stop.clone());
                            }
                            std::thread::spawn(move || {
                                if let Err(e) =
                                    mi_continuity_linux::miplay::media::rtsp::run_session(
                                        addr,
                                        local_ip,
                                        pcm,
                                        alsa,
                                        stop,
                                        |ev, v| emit(ev, v),
                                    )
                                {
                                    emit("wfd_error", json!({"error": format!("{e:#}")}));
                                }
                            });
                        }
                        Err(e) => emit(
                            "wfd_open_bad_addr",
                            json!({"url": text, "error": e.to_string()}),
                        ),
                    }
                }
                continue;
            }

            let replies = hs.on_frame(head.cid, &inner);
            if replies.is_empty() && hs.stage() == Stage::AuthPending {
                emit(
                    "serve_auth_pending",
                    json!({"cid": head.cid, "len": inner.len(), "note": "认证阶段，忽略"}),
                );
            }
            for r in replies {
                let wire = outer::encode(r.cid, outer::outer_type_for(r.cid), *count, &r.body)?;
                *count = count.wrapping_add(1);
                stream.write_all(&wire)?;
                emit(
                    "serve_reply",
                    json!({"cid": r.cid, "outer": outer::outer_type_for(r.cid), "len": r.body.len()}),
                );
                // 能力协商应答（cmd 1）发完后，本端主动发起 SafetyAuth：cmd 2。
                if r.cid == 1 {
                    if let (Some(k), Some(c)) = (auth_key.as_deref(), cipher_out.as_mut()) {
                        let payload = auth.start_challenge();
                        let payload_len = payload.len();
                        if let Ok(opack) = plain::encode(&PlainFrame::cmd(payload)) {
                            if let Ok(env) = c.seal(&opack) {
                                let wire = outer::encode(2, outer::outer_type_for(2), *count, &env)?;
                                *count = count.wrapping_add(1);
                                stream.write_all(&wire)?;
                                emit(
                                    "serve_challenge",
                                    json!({"cid": 2, "auth_msg_len": payload_len, "sealed_len": env.len()}),
                                );
                            }
                        }
                        let _ = k;
                    }
                }
            }
        }
    }
}

/// 自检：把 WAV 里的 PCM 直接灌进声卡，验证 aplay 链路是否通。
fn alsa_selftest(args: &Args) -> anyhow::Result<&'static str> {
    use mi_continuity_linux::miplay::media::rtsp::AlsaOut;
    let dev = if args.alsa_device.trim().is_empty() {
        return Err(anyhow::anyhow!("--alsa-selftest 需要配合 --alsa-device"));
    } else {
        args.alsa_device.trim().to_owned()
    };
    let data = std::fs::read(&args.alsa_selftest)
        .map_err(|e| anyhow::anyhow!("读 {} 失败：{e}", args.alsa_selftest))?;
    // 极简 WAV 解析：只认 RIFF/WAVE 头，参数取 fmt 块，数据从 data 块开始。
    anyhow::ensure!(data.len() > 44 && &data[0..4] == b"RIFF" && &data[8..12] == b"WAVE", "不是 WAV");
    let mut pos = 12;
    let (mut rate, mut channels, mut bits) = (48_000u32, 2u16, 16u16);
    let mut pcm_start = 44;
    while pos + 8 <= data.len() {
        let id = &data[pos..pos + 4];
        let size = u32::from_le_bytes([data[pos + 4], data[pos + 5], data[pos + 6], data[pos + 7]]) as usize;
        if id == b"fmt " {
            channels = u16::from_le_bytes([data[pos + 10], data[pos + 11]]);
            rate = u32::from_le_bytes([data[pos + 12], data[pos + 13], data[pos + 14], data[pos + 15]]);
            bits = u16::from_le_bytes([data[pos + 22], data[pos + 23]]);
        } else if id == b"data" {
            pcm_start = pos + 8;
            break;
        }
        pos += 8 + size + (size & 1);
    }
    emit(
        "alsa_selftest",
        json!({"device": dev, "rate": rate, "channels": channels, "bits": bits,
               "pcm_bytes": data.len() - pcm_start}),
    );
    anyhow::ensure!(bits == 16, "只支持 s16le");
    let mut out = AlsaOut::spawn(&dev, rate, channels)?;
    let pcm = &data[pcm_start..];
    for chunk in pcm.chunks(3840) {
        out.write(chunk)?;
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
    emit("alsa_selftest_done", out.describe());
    Ok("alsa-selftest-done")
}

/// 发送端模式：本机当投流源，把音频推给真实音箱。
fn run_push_mode(args: &Args, stop: Arc<AtomicBool>) -> anyhow::Result<&'static str> {
    use mi_continuity_linux::miplay::source::{run_push, PushOptions};
    let speaker: std::net::SocketAddrV4 = args
        .push_target
        .parse()
        .map_err(|e| anyhow::anyhow!("--push 需要 ip:port：{e}"))?;
    let local_ip = interface_ipv4(&args.interface_name)
        .or(args.advertise_ip)
        .unwrap_or(Ipv4Addr::UNSPECIFIED);
    let id_seed = if args.idm_instance_id.trim().is_empty() {
        args.lyra_instance_id.clone()
    } else {
        args.idm_instance_id.clone()
    };
    let opts = PushOptions {
        speaker,
        local_ip,
        wfd_port: args.push_port,
        source_name: if args.name.is_empty() {
            "NAS".to_owned()
        } else {
            args.name.clone()
        },
        model: "MiPlay Source".to_owned(),
        bt_mac: "00000000000000000000000000000000".to_owned(),
    };
    let _ = idm_short_id(&id_seed);
    run_push(&opts, stop, |ev, f| emit(ev, f))?;
    Ok("push-stopped")
}

fn run_control_only(args: &Args, shutdown: Arc<AtomicBool>) -> anyhow::Result<&'static str> {
    anyhow::ensure!(
        args.control_port != 0,
        "--control-only requires a non-zero --control-port"
    );
    let key: Option<Vec<u8>> = if args.control_key_hex.is_empty() {
        eprintln!(
            "[miplay-native] --control-only without --control-key: frames are counted, never decrypted or answered"
        );
        None
    } else {
        Some(parse_hex_key(&args.control_key_hex)?)
    };
    let addr = format!("{}:{}", control_bind_addr(), args.control_port);
    let mut server =
        control::server::ControlServer::bind(&addr, key.as_deref(), shutdown.clone())?;
    server.set_same_account(args.same_account);
    eprintln!(
        "[miplay-native] control-only listening on {addr} (has_key={})",
        server.has_key()
    );

    spawn_advertiser(args, shutdown.clone());

    server.serve(|name, fields| emit(name, fields))?;
    Ok("control-only-stopped")
}

fn main() {
    let args = parse_args();
    if args.help {
        print_help();
        return;
    }
    eprintln!(
        "[miplay-native] argv parsed: name={:?} expected_ip={} pcm={}:{} ids=({},{},{}) iface={:?} unknown={}",
        args.name,
        args.expected_ip,
        args.pcm_host,
        args.pcm_port,
        args.idm_instance_id,
        args.lyra_instance_id,
        args.media_device_id,
        args.interface_name,
        args.unknown.len()
    );
    let mode = if args.self_test { "self-test" } else { "receive" };
    emit(
        "bridge_ready",
        json!({
            "name": args.name,
            "mode": mode,
            "pid": std::process::id(),
            "pcm_host": args.pcm_host,
            "pcm_port": args.pcm_port,
        }),
    );

    // One stdin watcher for both modes: receiver.py drives shutdown/control
    // through stdin, never through a control socket.
    let shutdown = Arc::new(AtomicBool::new(false));
    let stop = Arc::new(AtomicBool::new(false));
    {
        let (shutdown_c, stop_c) = (shutdown.clone(), stop.clone());
        thread::spawn(move || watch_stdin(shutdown_c, stop_c));
    }
    let result = if !args.alsa_selftest.is_empty() {
        alsa_selftest(&args)
    } else if args.self_test {
        self_test_pcm(&args, &shutdown)
    } else if !args.push_target.is_empty() {
        run_push_mode(&args, stop)
    } else if args.serve {
        run_serve(&args, shutdown)
    } else if args.control_only {
        run_control_only(&args, shutdown)
    } else {
        run_receive(&args, shutdown, stop)
    };
    let code = match result {
        Ok(reason) => {
            // self-test_pcm already emitted its terminal event before the
            // stdin shutdown grace period; avoid a duplicate on stdout.
            if !args.self_test {
                emit("exit", json!({ "code": 0, "reason": reason }));
            }
            0
        }
        Err(error) => {
            emit("error", json!({ "message": format!("{error:#}") }));
            emit("exit", json!({ "code": 1, "reason": "error" }));
            eprintln!("[miplay-native] fatal: {error:#}");
            1
        }
    };
    std::process::exit(code);
}
