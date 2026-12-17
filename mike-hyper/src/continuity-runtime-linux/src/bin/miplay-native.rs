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
    mdns::{DiscoveredEndpoint, MdnsBrowser},
};
use serde_json::{Value, json};
use std::{
    io::{self, BufRead, Write},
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
    control_port: u16, // 0 disables the conflict guard
    unknown: Vec<String>,
}

impl Default for Args {
    fn default() -> Self {
        Self {
            name: String::new(),
            expected_ip: "0.0.0.0".into(),
            pcm_host: "127.0.0.1".into(),
            pcm_port: 0,
            idm_instance_id: String::new(),
            lyra_instance_id: String::new(),
            media_device_id: String::new(),
            interface_name: String::new(),
            self_test: false,
            self_test_seconds: 2.0,
            help: false,
            data_dir: None,
            session: None,
            mitalk_id: None,
            discovery_seconds: 8,
            session_seconds: 300,
            control_port: 8899,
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

fn parse_args() -> Args {
    let mut args = Args::default();
    let mut it = std::env::args().skip(1);
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "-h" | "--help" => args.help = true,
            "--self-test" => args.self_test = true,
            "--name" => args.name = take_value!(it, "--name"),
            "--expected-ip" => args.expected_ip = take_value!(it, "--expected-ip"),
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
    println!("  --control-port N         conflict-guard bind port, default 8899, 0 disables");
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
    let data_dir = args.data_dir.clone().ok_or_else(|| {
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
    Ok(Arc::new(SessionConfig {
        data_dir,
        receive_dir,
        session,
        mitalk_id: args.mitalk_id.clone(),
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
    // 1. Strict control-port conflict guard, matching the proprietary bridge:
    //    occupied port -> error event + non-zero exit, never a silent fallback.
    let _control_listener = if args.control_port == 0 {
        eprintln!("[miplay-native] control-port guard disabled (--control-port 0)");
        None
    } else {
        let listener = TcpListener::bind(("0.0.0.0", args.control_port)).map_err(|e| {
            anyhow::anyhow!(
                "control port {} already in use: {e} (stop the old mixplay.cli serve / miplay-bridge first)",
                args.control_port
            )
        })?;
        eprintln!(
            "[miplay-native] control-port guard bound on 0.0.0.0:{}",
            args.control_port
        );
        Some(listener)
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
        anyhow::bail!(
            "no Lyra/MiPlay device discovered in {}s on _lyra-mdns._udp.local (expected-ip={})",
            args.discovery_seconds,
            args.expected_ip
        );
    }

    // 3. Session skeleton. Credentials are read but never logged.
    let cfg = load_session_config(args)?;

    // 4. Bridge handshake::sync_target into JSON events on a worker thread.
    let (tx, rx) = mpsc::channel::<(String, Value)>();
    let target: SocketAddr = endpoints[0].addr;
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
    let result = if args.self_test {
        self_test_pcm(&args, &shutdown)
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
