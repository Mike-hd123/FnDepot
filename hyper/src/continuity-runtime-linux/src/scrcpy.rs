//! scrcpy + ADB + Wireless Debugging mDNS bridge for Linux "妙享桌面" and app windows.
use crate::mdns::AdbServiceEndpoints;
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{
    net::{IpAddr, SocketAddr},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    time::{Duration, Instant},
};

pub struct ScrcpyTools {
    pub scrcpy: PathBuf,
    pub scrcpy_server: Option<PathBuf>,
    pub adb: PathBuf,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub enum WirelessMirrorProfile {
    #[default]
    Quality,
    Smooth,
}

impl WirelessMirrorProfile {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Quality => "quality",
            Self::Smooth => "smooth",
        }
    }

    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "quality" | "hd" | "high" => Some(Self::Quality),
            "smooth" | "low_latency" | "low-latency" | "fluent" => Some(Self::Smooth),
            _ => None,
        }
    }
}

pub struct AppShortcut {
    pub id: &'static str,
    pub name: &'static str,
    pub package: &'static str,
}

pub const DEFAULT_APPS: &[AppShortcut] = &[
    AppShortcut {
        id: "app-gallery",
        name: "相册",
        package: "com.miui.gallery",
    },
    AppShortcut {
        id: "app-notes",
        name: "笔记",
        package: "com.miui.notes",
    },
    AppShortcut {
        id: "app-files",
        name: "文件管理",
        package: "com.android.fileexplorer",
    },
    AppShortcut {
        id: "app-settings",
        name: "设置",
        package: "com.android.settings",
    },
    AppShortcut {
        id: "app-camera",
        name: "相机",
        package: "com.android.camera",
    },
    AppShortcut {
        id: "app-wechat",
        name: "微信",
        package: "com.tencent.mm",
    },
    AppShortcut {
        id: "app-alipay",
        name: "支付宝",
        package: "com.eg.android.AlipayGphone",
    },
    AppShortcut {
        id: "app-douyin",
        name: "抖音",
        package: "com.ss.android.ugc.aweme",
    },
    AppShortcut {
        id: "app-bili",
        name: "哔哩哔哩",
        package: "tv.danmaku.bili",
    },
];

fn find_executable_in_path(name: &str) -> Option<PathBuf> {
    let path_var = std::env::var_os("PATH")?;
    for entry in std::env::split_paths(&path_var) {
        let candidate = entry.join(name);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

fn find_adb_binary(bundled_dirs: &[PathBuf]) -> Option<PathBuf> {
    if let Ok(env_adb) = std::env::var("ADB") {
        let p = PathBuf::from(env_adb);
        if p.is_file() {
            return Some(p);
        }
    }
    for dir in bundled_dirs {
        let candidate = dir.join("adb");
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    for sys in ["/usr/bin/adb", "/usr/local/bin/adb"] {
        let p = PathBuf::from(sys);
        if p.is_file() {
            return Some(p);
        }
    }
    find_executable_in_path("adb")
}

pub fn resolve_tools() -> Option<ScrcpyTools> {
    let mut dirs = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            dirs.push(parent.join("scrcpy"));
        }
    }
    dirs.push(PathBuf::from(
        "/opt/hyperconnect-ai/resources/native-interconnect/linux/scrcpy",
    ));
    let adb_fallback = find_adb_binary(&dirs);
    for dir in &dirs {
        let scrcpy = dir.join("scrcpy");
        let server = dir.join("scrcpy-server");
        if scrcpy.is_file() && server.is_file() {
            let adb_path = adb_fallback.clone().unwrap_or_else(|| PathBuf::from("adb"));
            return Some(ScrcpyTools {
                scrcpy,
                scrcpy_server: Some(server),
                adb: adb_path,
            });
        }
    }

    // Fallback for architectures/distros (such as Linux ARM64) that use system-packaged
    // `scrcpy` and `adb` instead of bundled x86_64 binaries.
    let sys_scrcpy = std::env::var_os("SCRCPY_BIN")
        .map(PathBuf::from)
        .filter(|p| p.is_file())
        .or_else(|| {
            ["/usr/bin/scrcpy", "/usr/local/bin/scrcpy"]
                .into_iter()
                .map(PathBuf::from)
                .find(|p| p.is_file())
        })
        .or_else(|| find_executable_in_path("scrcpy"))?;

    let sys_server = std::env::var_os("SCRCPY_SERVER_PATH")
        .map(PathBuf::from)
        .filter(|p| p.is_file())
        .or_else(|| {
            [
                "/usr/share/scrcpy/scrcpy-server",
                "/usr/local/share/scrcpy/scrcpy-server",
            ]
            .into_iter()
            .map(PathBuf::from)
            .find(|p| p.is_file())
        });

    Some(ScrcpyTools {
        scrcpy: sys_scrcpy,
        scrcpy_server: sys_server,
        adb: adb_fallback.unwrap_or_else(|| PathBuf::from("adb")),
    })
}

pub fn warm_adb_server() {
    if let Some(tools) = resolve_tools() {
        std::thread::spawn(move || {
            let _ = Command::new(&tools.adb)
                .arg("start-server")
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status();
        });
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum AdbDeviceStatus {
    Ready(String),
    Unauthorized,
    NoneFound,
}

pub fn is_wireless_serial(serial: &str) -> bool {
    serial.contains("._adb-tls-connect._tcp") || serial.parse::<SocketAddr>().is_ok()
}

pub fn parse_adb_devices(output: &str) -> AdbDeviceStatus {
    let mut saw_unauthorized = false;
    let mut tcp_ip: Option<String> = None;
    let mut mdns_alias: Option<String> = None;
    for line in output.lines().skip(1) {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('*') {
            continue;
        }
        let mut parts = trimmed.split_whitespace();
        let Some(serial) = parts.next() else {
            continue;
        };
        let Some(state) = parts.next() else {
            continue;
        };
        if state == "device" {
            if serial.contains("._adb-tls-connect._tcp") {
                if mdns_alias.is_none() {
                    mdns_alias = Some(serial.to_owned());
                }
            } else if serial.parse::<SocketAddr>().is_ok() {
                if tcp_ip.is_none() {
                    tcp_ip = Some(serial.to_owned());
                }
            } else {
                // Always prefer wired USB ADB over wireless TCP/IP when both are attached.
                return AdbDeviceStatus::Ready(serial.to_owned());
            }
        }
        if state == "unauthorized" {
            saw_unauthorized = true;
        }
    }
    if let Some(serial) = tcp_ip.or(mdns_alias) {
        AdbDeviceStatus::Ready(serial)
    } else if saw_unauthorized {
        AdbDeviceStatus::Unauthorized
    } else {
        AdbDeviceStatus::NoneFound
    }
}

pub fn parse_adb_mdns_services(output: &str) -> AdbServiceEndpoints {
    let mut out = AdbServiceEndpoints::default();
    for line in output.lines() {
        let cols: Vec<&str> = line.split_whitespace().collect();
        if cols.len() < 3 {
            continue;
        }
        let svc = cols[1];
        let Ok(addr) = cols[cols.len() - 1].parse::<SocketAddr>() else {
            continue;
        };
        if svc.contains("_adb-tls-connect._tcp") && !out.connect.contains(&addr) {
            out.connect.push(addr);
        } else if svc.contains("_adb-tls-pairing._tcp") && !out.pairing.contains(&addr) {
            out.pairing.push(addr);
        }
    }
    out
}

fn prioritize_peer(addrs: Vec<SocketAddr>, peer_ip: Option<IpAddr>) -> Vec<SocketAddr> {
    let mut out = Vec::new();
    if let Some(pip) = peer_ip {
        for a in &addrs {
            if a.ip() == pip && !out.contains(a) {
                out.push(*a);
            }
        }
    }
    for a in addrs {
        if !out.contains(&a) {
            out.push(a);
        }
    }
    out
}

pub fn parse_adb_peer_ips(devices_output: &str, mdns_output: &str) -> Vec<IpAddr> {
    let mut ips = Vec::new();
    for line in devices_output.lines().skip(1) {
        let mut cols = line.split_whitespace();
        let Some(serial) = cols.next() else {
            continue;
        };
        let state = cols.next().unwrap_or("");
        if state == "device" || state == "unauthorized" {
            if let Ok(sock) = serial.parse::<SocketAddr>() {
                let ip = sock.ip();
                if !ip.is_loopback() && !ips.contains(&ip) {
                    ips.push(ip);
                }
            }
        }
    }
    let eps = parse_adb_mdns_services(mdns_output);
    for addr in eps.connect.into_iter().chain(eps.pairing) {
        let ip = addr.ip();
        if !ip.is_loopback() && !ips.contains(&ip) {
            ips.push(ip);
        }
    }
    ips
}

pub fn parse_adb_ready_info(devices_output: &str) -> (bool, Vec<IpAddr>) {
    let mut any_ready = false;
    let mut ready_ips = Vec::new();
    for line in devices_output.lines().skip(1) {
        let mut cols = line.split_whitespace();
        let Some(serial) = cols.next() else {
            continue;
        };
        if cols.next() != Some("device") {
            continue;
        }
        if let Ok(sock) = serial.parse::<SocketAddr>() {
            let ip = sock.ip();
            if !ip.is_loopback() && !ready_ips.contains(&ip) {
                ready_ips.push(ip);
            }
        } else {
            // USB serial or adb-tls mDNS alias counts as ready across the active phone.
            any_ready = true;
        }
    }
    (any_ready, ready_ips)
}

pub fn known_adb_snapshot() -> (Vec<IpAddr>, bool, Vec<IpAddr>) {
    let adb = match resolve_tools() {
        Some(t) => t.adb,
        None => {
            if Path::new("/usr/bin/adb").is_file() {
                PathBuf::from("/usr/bin/adb")
            } else {
                PathBuf::from("adb")
            }
        }
    };
    let devs = Command::new(&adb)
        .arg("devices")
        .output()
        .ok()
        .map(|o| String::from_utf8_lossy(&o.stdout).into_owned())
        .unwrap_or_default();
    let mdns = Command::new(&adb)
        .args(["mdns", "services"])
        .output()
        .ok()
        .map(|o| String::from_utf8_lossy(&o.stdout).into_owned())
        .unwrap_or_default();
    let peer_ips = parse_adb_peer_ips(&devs, &mdns);
    let (any_ready, ready_ips) = parse_adb_ready_info(&devs);
    (peer_ips, any_ready, ready_ips)
}

pub fn known_adb_peer_ips() -> Vec<IpAddr> {
    known_adb_snapshot().0
}

fn query_adb_devices_only(adb: &Path) -> AdbDeviceStatus {
    let out = Command::new(adb)
        .arg("devices")
        .output()
        .ok()
        .map(|o| String::from_utf8_lossy(&o.stdout).into_owned())
        .unwrap_or_default();
    parse_adb_devices(&out)
}

fn collect_mdns_endpoints(
    adb: &Path,
    extra: &AdbServiceEndpoints,
    peer_ip: Option<IpAddr>,
) -> AdbServiceEndpoints {
    let adb_mdns = Command::new(adb)
        .args(["mdns", "services"])
        .output()
        .ok()
        .map(|o| parse_adb_mdns_services(&String::from_utf8_lossy(&o.stdout)))
        .unwrap_or_default();

    let mut connect = extra.connect.clone();
    for a in adb_mdns.connect {
        if !connect.contains(&a) {
            connect.push(a);
        }
    }
    let mut pairing = extra.pairing.clone();
    for a in adb_mdns.pairing {
        if !pairing.contains(&a) {
            pairing.push(a);
        }
    }

    AdbServiceEndpoints {
        connect: prioritize_peer(connect, peer_ip),
        pairing: prioritize_peer(pairing, peer_ip),
    }
}

fn try_adb_connect(adb: &Path, addr: SocketAddr) -> AdbDeviceStatus {
    let target = addr.to_string();
    let _ = Command::new(adb)
        .args(["connect", &target])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
    query_adb_devices_only(adb)
}

pub fn detect_or_connect_adb(
    adb: &Path,
    peer_ip: Option<IpAddr>,
    mdns_eps: &AdbServiceEndpoints,
) -> (AdbDeviceStatus, Vec<SocketAddr>) {
    match query_adb_devices_only(adb) {
        AdbDeviceStatus::Ready(s) => return (AdbDeviceStatus::Ready(s), Vec::new()),
        AdbDeviceStatus::Unauthorized => return (AdbDeviceStatus::Unauthorized, Vec::new()),
        AdbDeviceStatus::NoneFound => {}
    }

    let eps = collect_mdns_endpoints(adb, mdns_eps, peer_ip);
    for addr in &eps.connect {
        match try_adb_connect(adb, *addr) {
            AdbDeviceStatus::Ready(s) => {
                eprintln!("[scrcpy] Auto-connected wireless ADB at {addr}");
                return (AdbDeviceStatus::Ready(s), eps.pairing);
            }
            AdbDeviceStatus::Unauthorized => return (AdbDeviceStatus::Unauthorized, eps.pairing),
            AdbDeviceStatus::NoneFound => {}
        }
    }

    if let Some(ip) = peer_ip {
        let legacy = SocketAddr::new(ip, 5555);
        match try_adb_connect(adb, legacy) {
            AdbDeviceStatus::Ready(s) => {
                eprintln!("[scrcpy] Connected wireless ADB via legacy port {legacy}");
                return (AdbDeviceStatus::Ready(s), eps.pairing);
            }
            AdbDeviceStatus::Unauthorized => return (AdbDeviceStatus::Unauthorized, eps.pairing),
            AdbDeviceStatus::NoneFound => {}
        }
    }

    (AdbDeviceStatus::NoneFound, eps.pairing)
}

pub fn query_recent_apps(
    tools: Option<&ScrcpyTools>,
    peer_ip: Option<IpAddr>,
) -> Vec<(&'static str, &'static str, &'static str)> {
    let Some(tools) = tools else {
        return Vec::new();
    };
    let installed_out = match query_adb_devices_only(&tools.adb) {
        AdbDeviceStatus::Ready(serial) => Command::new(&tools.adb)
            .args(["-s", &serial, "shell", "pm", "list", "packages"])
            .output()
            .ok()
            .map(|o| String::from_utf8_lossy(&o.stdout).into_owned()),
        _ => None,
    };

    if let Some(pkgs) = installed_out {
        let mut matched = Vec::new();
        for app in DEFAULT_APPS {
            let needle = format!("package:{}", app.package);
            if pkgs.lines().any(|l| l.trim() == needle) {
                matched.push((app.id, app.name, app.package));
            }
            if matched.len() >= 4 {
                break;
            }
        }
        if !matched.is_empty() {
            return matched;
        }
    }

    let _ = peer_ip;
    DEFAULT_APPS
        .iter()
        .take(4)
        .map(|a| (a.id, a.name, a.package))
        .collect()
}

pub fn app_icon_data_url(id_or_pkg: &str) -> Option<String> {
    let bytes: &[u8] = match id_or_pkg {
        "app-gallery" | "com.miui.gallery" => include_bytes!("../assets/icons/app-gallery.png"),
        "app-notes" | "com.miui.notes" => include_bytes!("../assets/icons/app-notes.png"),
        "app-files" | "com.android.fileexplorer" => include_bytes!("../assets/icons/app-files.png"),
        "app-settings" | "com.android.settings" => include_bytes!("../assets/icons/app-settings.png"),
        _ => return None,
    };
    Some(format!("data:image/png;base64,{}", STANDARD.encode(bytes)))
}

pub fn recent_apps_json(tools: Option<&ScrcpyTools>, peer_ip: Option<IpAddr>) -> Vec<Value> {
    query_recent_apps(tools, peer_ip)
        .into_iter()
        .map(|(id, name, pkg)| {
            let mut obj = json!({
                "id": id,
                "name": name,
                "packageName": pkg,
            });
            if let Some(icon_url) = app_icon_data_url(id) {
                obj["iconUrl"] = json!(icon_url);
            }
            obj
        })
        .collect()
}

pub fn find_app_package(app_id: &str) -> Option<&'static str> {
    DEFAULT_APPS
        .iter()
        .find(|a| a.id == app_id || a.package == app_id)
        .map(|a| a.package)
}

fn parse_device_caps(stdout: &str) -> (bool, u32, u32) {
    let mut lines = stdout.lines();
    let adb_input = lines.next().map(|s| s.trim() == "1").unwrap_or(false);
    let sdk = lines
        .next()
        .and_then(|s| s.trim().parse::<u32>().ok())
        .unwrap_or(0);
    let base_dpi = lines
        .filter_map(|line| {
            line.trim()
                .strip_prefix("Physical density:")
                .or_else(|| line.trim().strip_prefix("Override density:"))
                .and_then(|v| v.trim().parse::<u32>().ok())
                .or_else(|| line.trim().parse::<u32>().ok())
        })
        .next()
        .unwrap_or(0);
    (adb_input, sdk, base_dpi)
}

fn query_device_mirror_caps(adb: &Path, serial: &str) -> (bool, u32, u32) {
    Command::new(adb)
        .args([
            "-s",
            serial,
            "shell",
            "getprop persist.security.adbinput; getprop ro.build.version.sdk; wm density",
        ])
        .output()
        .ok()
        .map(|o| parse_device_caps(&String::from_utf8_lossy(&o.stdout)))
        .unwrap_or((false, 0, 0))
}

pub fn build_scrcpy_args(
    serial: &str,
    device_name: &str,
    start_package: Option<&str>,
    adb_input: bool,
    sdk_version: u32,
    base_dpi: u32,
    wireless_profile: WirelessMirrorProfile,
) -> Vec<String> {
    let mut args = vec![
        "-s".to_owned(),
        serial.to_owned(),
        "--stay-awake".to_owned(),
        // UHID physical keyboard lets Shift / Ctrl+Space switch Android's Chinese IME cleanly
        // even when scrcpy's static Linux SDL lacks fcitx/ibus preedit composition.
        "-K".to_owned(),
        "--max-fps=60".to_owned(),
    ];

    let wireless = is_wireless_serial(serial);
    if wireless {
        // Android 10+ devices support hardware HEVC encoding without adding video-buffer typing lag.
        if sdk_version >= 29 {
            args.push("--video-codec=h265".to_owned());
        }
        match wireless_profile {
            WirelessMirrorProfile::Quality => args.extend([
                "--max-size=2400".to_owned(),
                "--video-bit-rate=6M".to_owned(),
                "--audio-buffer=60".to_owned(),
            ]),
            WirelessMirrorProfile::Smooth => args.extend([
                "--max-size=1600".to_owned(),
                "--video-bit-rate=3M".to_owned(),
                "--audio-buffer=80".to_owned(),
            ]),
        }
    } else {
        args.extend([
            "--max-size=0".to_owned(),
            "--video-bit-rate=12M".to_owned(),
            "--audio-buffer=30".to_owned(),
        ]);
    }

    if adb_input {
        // Prevent SDK mouse movement from flooding Android InputDispatcher & InputMethod
        // with ACTION_HOVER_MOVE events, which triggers InputMethod ANRs and typing stalls.
        args.push("--no-mouse-hover".to_owned());
    } else {
        // HyperOS blocks SDK mouse injection unless "USB调试(安全设置)" is enabled;
        // fall back to UHID physical mouse when permission is absent.
        args.push("-M".to_owned());
    }

    if let Some(pkg) = start_package {
        let app_title = DEFAULT_APPS
            .iter()
            .find(|a| a.package == pkg)
            .map(|a| a.name)
            .unwrap_or(pkg);
        args.push(format!("--window-title={app_title} - {device_name}"));
        args.push("--display-ime-policy=local".to_owned());
        if base_dpi > 0 {
            let tuned_dpi = (base_dpi + 20).min(640);
            args.push(format!("--new-display=/{tuned_dpi}"));
        } else {
            args.push("--new-display".to_owned());
        }
        args.push(format!("--start-app={pkg}"));
    } else {
        args.push(format!("--window-title={device_name} - 妙享桌面 (scrcpy)"));
    }

    args
}

pub fn send_navigation_command(
    tools: &ScrcpyTools,
    peer_ip: Option<IpAddr>,
    mdns_eps: &AdbServiceEndpoints,
    command: &str,
    down: Option<bool>,
) -> Result<(), String> {
    if down == Some(false) {
        return Ok(());
    }
    let keycode = match command.trim().to_ascii_lowercase().as_str() {
        "back" => "4",
        "home" => "3",
        "recent" | "recents" | "app_switch" => "187",
        other => return Err(format!("不支持的导航命令: {other}")),
    };
    let (status, _) = detect_or_connect_adb(&tools.adb, peer_ip, mdns_eps);
    let AdbDeviceStatus::Ready(serial) = status else {
        return Err("当前未连接手机 ADB 调试通道".to_owned());
    };
    let out = Command::new(&tools.adb)
        .args(["-s", &serial, "shell", "input", "keyevent", keycode])
        .output()
        .map_err(|e| format!("发送导航按键失败: {e}"))?;
    if out.status.success() {
        Ok(())
    } else {
        Err(String::from_utf8_lossy(&out.stderr).trim().to_owned())
    }
}

fn spawn_scrcpy_for_serial(
    tools: &ScrcpyTools,
    serial: &str,
    device_name: &str,
    start_package: Option<&str>,
    wireless_profile: WirelessMirrorProfile,
) -> Result<Child, String> {
    let (adb_input, sdk_version, base_dpi) = query_device_mirror_caps(&tools.adb, serial);
    let args = build_scrcpy_args(
        serial,
        device_name,
        start_package,
        adb_input,
        sdk_version,
        base_dpi,
        wireless_profile,
    );

    let mut cmd = Command::new(&tools.scrcpy);
    if let Some(ref server) = tools.scrcpy_server {
        cmd.env("SCRCPY_SERVER_PATH", server);
    }
    cmd.env("ADB", &tools.adb).args(&args);

    cmd.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("启动 scrcpy 失败: {e}"))
}

pub enum LaunchOutcome {
    Launched(Child),
    Unauthorized(String),
    NeedsPairing(Vec<SocketAddr>),
}

pub fn try_launch_mirror(
    tools: &ScrcpyTools,
    device_name: &str,
    peer_ip: Option<IpAddr>,
    mdns_eps: &AdbServiceEndpoints,
    start_package: Option<&str>,
    wireless_profile: WirelessMirrorProfile,
) -> Result<LaunchOutcome, String> {
    let (status, pairing) = detect_or_connect_adb(&tools.adb, peer_ip, mdns_eps);
    match status {
        AdbDeviceStatus::Ready(serial) => {
            let child = spawn_scrcpy_for_serial(
                tools,
                &serial,
                device_name,
                start_package,
                wireless_profile,
            )?;
            Ok(LaunchOutcome::Launched(child))
        }
        AdbDeviceStatus::Unauthorized => Ok(LaunchOutcome::Unauthorized(
            "手机尚未授权 ADB 调试：请在手机屏幕弹窗中点击「允许 USB 调试」后重试".into(),
        )),
        AdbDeviceStatus::NoneFound => Ok(LaunchOutcome::NeedsPairing(pairing)),
    }
}

fn parse_target_ip_and_addr(raw: &str) -> (Option<IpAddr>, Option<SocketAddr>) {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return (None, None);
    }
    if let Ok(sock) = trimmed.parse::<SocketAddr>() {
        return (Some(sock.ip()), Some(sock));
    }
    if let Ok(ip) = trimmed.parse::<IpAddr>() {
        return (Some(ip), None);
    }
    (None, None)
}

pub struct AddDeviceHints {
    pub candidate_ips: Vec<String>,
    pub pairing_addrs: Vec<String>,
    pub adb_ready: bool,
}

pub fn probe_wireless_adb_hints(
    peer_ip: Option<IpAddr>,
    extra_mdns: &AdbServiceEndpoints,
) -> AddDeviceHints {
    let mut candidate_ips = Vec::new();
    for ip in known_adb_peer_ips() {
        let s = ip.to_string();
        if !candidate_ips.contains(&s) {
            candidate_ips.push(s);
        }
    }
    if let Some(pip) = peer_ip {
        let s = pip.to_string();
        if !candidate_ips.contains(&s) {
            candidate_ips.push(s);
        }
    }

    let mut pairing_addrs = Vec::new();
    let mut adb_ready = false;
    if let Some(tools) = resolve_tools() {
        adb_ready = matches!(query_adb_devices_only(&tools.adb), AdbDeviceStatus::Ready(_));
        let eps = collect_mdns_endpoints(&tools.adb, extra_mdns, peer_ip);
        for addr in eps.pairing {
            let s = addr.to_string();
            if !pairing_addrs.contains(&s) {
                pairing_addrs.push(s);
            }
            let ip_s = addr.ip().to_string();
            if !candidate_ips.contains(&ip_s) {
                candidate_ips.push(ip_s);
            }
        }
        for addr in eps.connect {
            let ip_s = addr.ip().to_string();
            if !candidate_ips.contains(&ip_s) {
                candidate_ips.push(ip_s);
            }
        }
    }

    AddDeviceHints {
        candidate_ips,
        pairing_addrs,
        adb_ready,
    }
}

pub fn execute_add_device_probe(
    target_raw: &str,
    pair_code_raw: &str,
    extra_mdns: &AdbServiceEndpoints,
) -> Result<(Option<IpAddr>, bool, String), String> {
    let target_trimmed = target_raw.trim();
    let pair_code = pair_code_raw.trim();
    let (ip_opt, sock_opt) = parse_target_ip_and_addr(target_trimmed);

    if !target_trimmed.is_empty() && ip_opt.is_none() {
        return Err(format!("无法识别输入的 IP 或端口：「{target_trimmed}」"));
    }

    if !pair_code.is_empty() {
        let tools = resolve_tools().ok_or_else(|| "未找到内置 adb 组件".to_owned())?;
        let eps = collect_mdns_endpoints(&tools.adb, extra_mdns, ip_opt);
        let pair_sock = sock_opt
            .or_else(|| eps.pairing.first().copied())
            .ok_or_else(|| {
                "填写 6 位配对码时，请填写手机无线调试页面的「IP:配对端口」（如 192.168.1.8:37891）"
                    .to_owned()
            })?;

        let pair_out = Command::new(&tools.adb)
            .args(["pair", &pair_sock.to_string(), pair_code])
            .output()
            .map_err(|e| format!("调用 adb pair 失败：{e}"))?;
        if !pair_out.status.success() {
            let err = format!(
                "{}{}",
                String::from_utf8_lossy(&pair_out.stdout),
                String::from_utf8_lossy(&pair_out.stderr)
            );
            return Err(format!("无线调试配对失败：{}", err.trim()));
        }

        let target_ip = Some(pair_sock.ip());
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            let (status, _) = detect_or_connect_adb(&tools.adb, target_ip, extra_mdns);
            if let AdbDeviceStatus::Ready(_) = status {
                return Ok((target_ip, true, "无线调试配对成功并已连接".into()));
            }
            std::thread::sleep(Duration::from_millis(250));
        }
        return Ok((
            target_ip,
            false,
            "配对成功，正在连接无线调试端口与扫描设备…".into(),
        ));
    }

    if let (Some(tools), Some(sock)) = (resolve_tools(), sock_opt) {
        if let AdbDeviceStatus::Ready(_) = try_adb_connect(&tools.adb, sock) {
            return Ok((ip_opt, true, "已连接指定设备并触发发现".into()));
        }
    }

    let adb_ready = resolve_tools()
        .is_some_and(|t| matches!(detect_or_connect_adb(&t.adb, ip_opt, extra_mdns).0, AdbDeviceStatus::Ready(_)));

    let msg = if ip_opt.is_some() {
        "已触发局域网单播定向探测".into()
    } else {
        "已触发局域网重新扫描".into()
    };
    Ok((ip_opt, adb_ready, msg))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_adb_devices_states() {
        let ready = "List of devices attached\nadb-3a73._adb-tls-connect._tcp\tdevice\n192.168.1.8:35201\tdevice\n";
        assert_eq!(
            parse_adb_devices(ready),
            AdbDeviceStatus::Ready("192.168.1.8:35201".into())
        );

        let ready_with_usb =
            "List of devices attached\n192.168.1.8:35201\tdevice\n3a733d19\tdevice\n";
        assert_eq!(
            parse_adb_devices(ready_with_usb),
            AdbDeviceStatus::Ready("3a733d19".into())
        );

        let unauth = "List of devices attached\nabcd1234\tunauthorized\n";
        assert_eq!(parse_adb_devices(unauth), AdbDeviceStatus::Unauthorized);

        let empty = "List of devices attached\n\n";
        assert_eq!(parse_adb_devices(empty), AdbDeviceStatus::NoneFound);
        assert_eq!(parse_adb_ready_info(empty), (false, vec![]));
        assert_eq!(
            parse_adb_ready_info("List of devices attached\n192.168.1.8:35201\tdevice\nabcd\tunauthorized\n"),
            (false, vec!["192.168.1.8".parse::<IpAddr>().unwrap()])
        );
        assert_eq!(
            parse_adb_ready_info("List of devices attached\n3a733d19\tdevice\n"),
            (true, vec![])
        );
    }

    #[test]
    fn parses_adb_mdns_services_output() {
        let out = "List of discovered mdns services\n\
adb-501b74b8-abc\t_adb-tls-connect._tcp\t192.168.1.2:41234\n\
adb-501b74b8-pair\t_adb-tls-pairing._tcp\t192.168.1.2:37891\n";
        let eps = parse_adb_mdns_services(out);
        assert_eq!(eps.connect, vec!["192.168.1.2:41234".parse().unwrap()]);
        assert_eq!(eps.pairing, vec!["192.168.1.2:37891".parse().unwrap()]);
    }

    #[test]
    fn resolves_known_app_package() {
        assert_eq!(find_app_package("app-gallery"), Some("com.miui.gallery"));
        assert_eq!(find_app_package("com.miui.notes"), Some("com.miui.notes"));
        assert_eq!(find_app_package("unknown"), None);
    }

    #[test]
    fn parses_adb_peer_ips_from_devices_and_mdns() {
        let devs = "List of devices attached\n192.168.1.8:35201\tdevice\n127.0.0.1:5555\tdevice\n";
        let mdns = "adb-1\t_adb-tls-connect._tcp\t192.168.1.9:41234\nadb-2\t_adb-tls-pairing._tcp\t192.168.1.8:37891\n";
        let ips = parse_adb_peer_ips(devs, mdns);
        assert_eq!(
            ips,
            vec![
                "192.168.1.8".parse::<IpAddr>().unwrap(),
                "192.168.1.9".parse::<IpAddr>().unwrap(),
            ]
        );
        assert_eq!(
            parse_target_ip_and_addr("192.168.1.8"),
            (Some("192.168.1.8".parse().unwrap()), None)
        );
        assert_eq!(
            parse_target_ip_and_addr("192.168.1.8:37891"),
            (
                Some("192.168.1.8".parse().unwrap()),
                Some("192.168.1.8:37891".parse().unwrap())
            )
        );
    }

    #[test]
    fn embeds_valid_png_data_urls_for_default_apps() {
        for (id, pkg) in [
            ("app-gallery", "com.miui.gallery"),
            ("app-notes", "com.miui.notes"),
            ("app-files", "com.android.fileexplorer"),
            ("app-settings", "com.android.settings"),
        ] {
            let u1 = app_icon_data_url(id).expect("icon by id");
            let u2 = app_icon_data_url(pkg).expect("icon by pkg");
            assert_eq!(u1, u2);
            let b64 = u1.strip_prefix("data:image/png;base64,").unwrap();
            let decoded = STANDARD.decode(b64).unwrap();
            assert!(decoded.starts_with(b"\x89PNG\r\n\x1a\n"));
        }
        assert!(app_icon_data_url("unknown").is_none());
    }

    #[test]
    fn parses_device_caps_and_builds_profiles() {
        assert_eq!(
            parse_device_caps("1\n35\nPhysical density: 520\n"),
            (true, 35, 520)
        );
        assert_eq!(parse_device_caps("0\n"), (false, 0, 0));
        assert_eq!(parse_device_caps(""), (false, 0, 0));

        let wifi = build_scrcpy_args(
            "192.168.1.8:38091",
            "Phone",
            Some("com.miui.notes"),
            true,
            36,
            520,
            WirelessMirrorProfile::Quality,
        );
        assert!(wifi.contains(&"--video-codec=h265".to_owned()));
        assert!(!wifi.iter().any(|a| a.starts_with("--video-buffer=")));
        assert!(wifi.contains(&"--audio-buffer=60".to_owned()));
        assert!(wifi.contains(&"--video-bit-rate=6M".to_owned()));
        assert!(wifi.contains(&"--max-size=2400".to_owned()));
        assert!(!wifi.contains(&"--no-vd-system-decorations".to_owned()));
        assert!(wifi.contains(&"--new-display=/540".to_owned()));
        assert!(wifi.contains(&"--no-mouse-hover".to_owned()));
        assert!(!wifi.contains(&"-M".to_owned()));

        let wifi_smooth = build_scrcpy_args(
            "192.168.1.8:38091",
            "Phone",
            Some("com.miui.notes"),
            true,
            36,
            520,
            WirelessMirrorProfile::Smooth,
        );
        assert!(wifi_smooth.contains(&"--video-codec=h265".to_owned()));
        assert!(wifi_smooth.contains(&"--max-size=1600".to_owned()));
        assert!(wifi_smooth.contains(&"--video-bit-rate=3M".to_owned()));
        assert!(wifi_smooth.contains(&"--audio-buffer=80".to_owned()));
        assert!(wifi_smooth.contains(&"--new-display=/540".to_owned()));

        let wifi_old_sdk = build_scrcpy_args(
            "192.168.1.8:38091",
            "Phone",
            None,
            false,
            28,
            0,
            WirelessMirrorProfile::Quality,
        );
        assert!(!wifi_old_sdk.contains(&"--video-codec=h265".to_owned()));
        assert!(!wifi_old_sdk.contains(&"--no-mouse-hover".to_owned()));
        assert!(wifi_old_sdk.contains(&"-M".to_owned()));

        let usb = build_scrcpy_args(
            "3a733d19",
            "Phone",
            Some("com.miui.notes"),
            true,
            36,
            0,
            WirelessMirrorProfile::Smooth,
        );
        assert!(!usb.contains(&"--video-codec=h265".to_owned()));
        assert!(!usb.iter().any(|a| a.starts_with("--video-buffer=")));
        assert!(usb.contains(&"--video-bit-rate=12M".to_owned()));
        assert!(usb.contains(&"--max-size=0".to_owned()));
        assert!(usb.contains(&"--audio-buffer=30".to_owned()));
        assert!(usb.contains(&"--no-mouse-hover".to_owned()));
        assert!(usb.contains(&"--display-ime-policy=local".to_owned()));
        assert!(usb.contains(&"--new-display".to_owned()));
        assert!(usb.contains(&"--start-app=com.miui.notes".to_owned()));
    }
}
