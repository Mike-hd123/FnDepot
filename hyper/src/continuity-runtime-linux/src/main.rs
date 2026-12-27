//! Linux continuity-runtime JSON-RPC host for HyperConnect AI (小米互传).
use mi_continuity_linux::{
    account,
    handshake::{self, SessionConfig, SyncEvent},
    mdns::{DiscoveredEndpoint, MdnsBrowser},
    private,
    share_queue::{self, ProgressSink, TransferUpdate},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    io::{Read, Write},
    net::{IpAddr, SocketAddr},
    os::unix::net::{UnixListener, UnixStream},
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex, RwLock,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

#[derive(Clone)]
struct DeviceEntry {
    id: String,
    name: String,
    device_type: String,
    addr: SocketAddr,
    online: bool,
    same_account: bool,
    /// 多账号：对端属于本机哪个账号（命中本机某个账号时是它的 uid）
    account_uid: Option<String>,
    can_share: bool,
    model_name: String,
}

#[derive(Clone)]
struct ActiveTransfer {
    operation_id: String,
    device_id: String,
    status: String,
    progress: u8,
    running: bool,
}

#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
struct CachedEndpoint {
    addr: SocketAddr,
    device_id_hex: String,
    device_type: u8,
    model: Option<String>,
}

fn mitalk_id_path(data_dir: &Path) -> PathBuf {
    data_dir.join("mitalk-id.txt")
}

fn load_mitalk_id(data_dir: &Path) -> Option<String> {
    std::fs::read_to_string(mitalk_id_path(data_dir))
        .ok()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty())
}

fn save_mitalk_id(data_dir: &Path, id: &str) {
    let _ = private::save(&mitalk_id_path(data_dir), id.as_bytes());
}

fn local_continuity_id(data_dir: &Path) -> Option<String> {
    use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
    let raw = std::fs::read_to_string(data_dir.join("device.json")).ok()?;
    let identity: account::DeviceIdentity = serde_json::from_str(&raw).ok()?;
    let bytes = URL_SAFE_NO_PAD.decode(&identity.did).ok()?;
    Some(bytes.iter().map(|b| format!("{b:02X}")).collect())
}

fn endpoint_cache_path(data_dir: &Path) -> PathBuf {
    data_dir.join("last-endpoints.json")
}

fn wireless_profile_path(data_dir: &Path) -> PathBuf {
    data_dir.join("wireless-mirror-profile.txt")
}

fn load_wireless_profile(data_dir: &Path) -> mi_continuity_linux::scrcpy::WirelessMirrorProfile {
    std::fs::read_to_string(wireless_profile_path(data_dir))
        .ok()
        .and_then(|s| mi_continuity_linux::scrcpy::WirelessMirrorProfile::parse(&s))
        .unwrap_or_default()
}

fn save_wireless_profile(
    data_dir: &Path,
    profile: mi_continuity_linux::scrcpy::WirelessMirrorProfile,
) {
    let _ = private::save(&wireless_profile_path(data_dir), profile.as_str().as_bytes());
}

fn load_cached_endpoints(data_dir: &Path) -> Vec<CachedEndpoint> {
    let Ok(raw) = std::fs::read_to_string(endpoint_cache_path(data_dir)) else {
        return Vec::new();
    };
    serde_json::from_str(&raw).unwrap_or_default()
}

fn save_cached_endpoints(data_dir: &Path, items: &[CachedEndpoint]) {
    if let Ok(json) = serde_json::to_string_pretty(items) {
        let _ = private::save(&endpoint_cache_path(data_dir), json.as_bytes());
    }
}

fn fallback_endpoints_from_cache(
    cached: &[CachedEndpoint],
    peer_ips: &[IpAddr],
) -> Vec<DiscoveredEndpoint> {
    let mut out = Vec::new();
    let mut seen_addrs = Vec::new();
    let now = Instant::now();

    // Prioritize known live peer IPs (e.g. ADB / manual probe) paired with cached KCP ports.
    let mut ports = Vec::new();
    for c in cached {
        if !ports.contains(&c.addr.port()) {
            ports.push(c.addr.port());
        }
    }
    for &ip in peer_ips {
        for &port in &ports {
            let addr = SocketAddr::new(ip, port);
            if !seen_addrs.contains(&addr) {
                seen_addrs.push(addr);
                let tmpl = cached.iter().find(|c| c.addr.port() == port);
                out.push(DiscoveredEndpoint {
                    addr,
                    device_id_hex: tmpl
                        .map(|c| c.device_id_hex.clone())
                        .unwrap_or_else(|| format!("peer-{ip}")),
                    device_type: tmpl.map(|c| c.device_type).unwrap_or(1),
                    model: tmpl.and_then(|c| c.model.clone()),
                    last_seen: now,
                });
            }
        }
    }
    for c in cached {
        if !seen_addrs.contains(&c.addr) {
            seen_addrs.push(c.addr);
            out.push(DiscoveredEndpoint {
                addr: c.addr,
                device_id_hex: c.device_id_hex.clone(),
                device_type: c.device_type,
                model: c.model.clone(),
                last_seen: now,
            });
        }
    }
    out
}

/// 一个已登录的小米账号（2026-12-27 多账号）。
/// 主账号仍走 RuntimeState 顶层的 logged_in/user_id/session/certs_ready；
/// 副账号放这里，证书在 accounts/<uid>/。
#[derive(Clone, Default)]
struct AccountEntry {
    c_user_id: Option<String>,
    pass_token: Option<String>,
    nick_name: Option<String>,
    session: Option<account::Session>,
    certs_ready: bool,
    certs_error: Option<String>,
}

struct RuntimeState {
    data_dir: PathBuf,
    download_dir: PathBuf,
    /// 每个小米账号自己的接收目录（uid -> 路径），持久化在 data_dir/receive-dirs.json。
    /// 2026-12-27 多用户：Web 侧算好「fnOS 用户 → 小米账号 → 目录」后整表下发。
    receive_dirs: Arc<RwLock<HashMap<String, PathBuf>>>,
    privacy_agreed: bool,
    logged_in: bool,
    user_id: Option<String>,
    c_user_id: Option<String>,
    pass_token: Option<String>,
    nick_name: Option<String>,
    session: Option<account::Session>,
    certs_ready: bool,
    certs_error: Option<String>,
    /// 副账号（uid -> 状态）；主账号不在这里
    accounts: std::collections::BTreeMap<String, AccountEntry>,
    mitalk_id: Option<String>,
    republish_sessions: bool,
    discovered: HashMap<SocketAddr, DiscoveredEndpoint>,
    cached_endpoints: Vec<CachedEndpoint>,
    manual_probe_ips: Vec<IpAddr>,
    adb_endpoints: mi_continuity_linux::mdns::AdbServiceEndpoints,
    adb_any_ready: bool,
    adb_ready_ips: Vec<IpAddr>,
    devices: HashMap<SocketAddr, DeviceEntry>,
    selected_device_id: Option<String>,
    active_transfer: Option<ActiveTransfer>,
    mirror_children: Vec<(String, std::process::Child)>,
    wireless_mirror_profile: mi_continuity_linux::scrcpy::WirelessMirrorProfile,
    force_mdns_refresh: bool,
    seq: u64,
}

impl RuntimeState {
    fn refresh_mirrors(&mut self) -> Option<String> {
        self.mirror_children
            .retain_mut(|(_, child)| matches!(child.try_wait(), Ok(None)));
        self.mirror_children.first().map(|(did, _)| did.clone())
    }

    fn device_list_json(&self) -> Vec<Value> {
        let mut list: Vec<&DeviceEntry> = self.devices.values().collect();
        list.sort_by(|a, b| a.name.cmp(&b.name).then_with(|| a.id.cmp(&b.id)));
        let mut seen_ids = std::collections::HashSet::new();
        list.retain(|d| seen_ids.insert(d.id.clone()));
        let has_selected = self
            .selected_device_id
            .as_ref()
            .is_some_and(|sid| list.iter().any(|d| &d.id == sid));
        let scrcpy_ready = mi_continuity_linux::scrcpy::resolve_tools().is_some();
        list.into_iter()
            .enumerate()
            .map(|(idx, d)| {
                let selected = if has_selected {
                    self.selected_device_id.as_deref() == Some(d.id.as_str())
                } else {
                    idx == 0
                };
                let mirror_cap = d.online && d.same_account && scrcpy_ready && d.device_type == "phone";
                let adb_ready = d.online
                    && (self.adb_any_ready || self.adb_ready_ips.contains(&d.addr.ip()));
                json!({
                    "id": d.id,
                    "name": d.name,
                    "type": d.device_type,
                    "online": d.online,
                    "adbReady": adb_ready,
                    "selected": selected,
                    "sameAccount": d.same_account,
                    "accountUid": d.account_uid,
                    // 对端地址（ip:port）：设备控制按账号过滤要用它把「HyperClix 自己发现的
                    // 局域网设备」映射回小米账号归属（2026-12-27）
                    "addr": d.addr.to_string(),
                    "history": true,
                    // 账号范围放开到「附近所有设备」时，不同账号的对端依然可以互传文件，
                    // 只是剪贴板/镜像/键鼠等仅同账号能力由下面的 capabilities 收敛掉。
                    "interconnectEligible": d.online && d.can_share,
                    "connectionState": if d.online { "connected" } else { "offline" },
                    "modelCode": d.device_type,
                    "modelName": d.model_name,
                    "marketName": d.model_name,
                    "capabilities": {
                        "fileTransfer": d.can_share,
                        "sharedDesktop": mirror_cap,
                        "screenMirroring": mirror_cap,
                        "networkCollaboration": false,
                        "keyboardMouseShare": mirror_cap,
                        "hotspot": false,
                        "clipboard": d.online && d.same_account,
                        "recentApps": mirror_cap,
                        "distributedCamera": false,
                        "padExtension": false
                    }
                })
            })
            .collect()
    }
}

/// 每个小米账号的接收目录表（uid -> 路径）。文件不存在/解析失败返回空表，
/// 行为回落到全局 download_dir（老布局不变）。
fn load_receive_dirs(data_dir: &Path) -> HashMap<String, PathBuf> {
    let path = data_dir.join("receive-dirs.json");
    let Ok(text) = std::fs::read_to_string(&path) else {
        return HashMap::new();
    };
    let Ok(map) = serde_json::from_str::<HashMap<String, String>>(&text) else {
        return HashMap::new();
    };
    map.into_iter()
        .filter(|(uid, p)| !uid.is_empty() && Path::new(p).is_absolute())
        .map(|(uid, p)| (uid, PathBuf::from(p)))
        .collect()
}

fn save_receive_dirs(data_dir: &Path, dirs: &HashMap<String, PathBuf>) {
    let path = data_dir.join("receive-dirs.json");
    let out: HashMap<String, String> = dirs
        .iter()
        .map(|(k, v)| (k.clone(), v.to_string_lossy().into_owned()))
        .collect();
    if let Ok(text) = serde_json::to_string_pretty(&out) {
        let tmp = path.with_extension("json.tmp");
        if std::fs::write(&tmp, text).is_ok() {
            let _ = std::fs::rename(&tmp, &path);
        }
    }
}

fn default_download_dir() -> PathBuf {
    let base = if let Some(xdg) = std::env::var_os("XDG_DOWNLOAD_DIR") {
        let p = PathBuf::from(xdg);
        if p.is_absolute() {
            Some(p)
        } else {
            None
        }
    } else {
        None
    };
    let base = base.unwrap_or_else(|| {
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/tmp"));
        let user_dirs = home.join(".config/user-dirs.dirs");
        if let Ok(content) = std::fs::read_to_string(&user_dirs) {
            for line in content.lines() {
                if let Some(val) = line.trim().strip_prefix("XDG_DOWNLOAD_DIR=") {
                    let cleaned = val.trim_matches('"').replace("$HOME", &home.to_string_lossy());
                    let p = PathBuf::from(cleaned);
                    if p.is_absolute() {
                        return p;
                    }
                }
            }
        }
        home.join("Downloads")
    });
    // 不再追加 "HyperConnect" 子目录：用户指定的接收目录就是落地目录，
    // 避免出现 <用户目录>/HyperConnect/ 这种多一层的路径。
    base
}

fn data_dir() -> PathBuf {
    let base = std::env::var_os("XDG_DATA_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            std::env::var_os("HOME")
                .map(PathBuf::from)
                .unwrap_or_else(|| PathBuf::from("/tmp"))
                .join(".local/share")
        });
    base.join("hyperconnect-continuity")
}

fn send_frame(tx: &mpsc::Sender<Vec<u8>>, val: &Value) {
    if let Ok(bytes) = serde_json::to_vec(val) {
        let len = (bytes.len() as u32).to_be_bytes();
        let mut frame = Vec::with_capacity(4 + bytes.len());
        frame.extend_from_slice(&len);
        frame.extend_from_slice(&bytes);
        let _ = tx.send(frame);
    }
}

fn emit_event(tx: &mpsc::Sender<Vec<u8>>, method: &str, params: Value) {
    send_frame(
        tx,
        &json!({
            "jsonrpc": "2.0",
            "method": method,
            "params": params
        }),
    );
}

fn emit_devices(state: &Arc<Mutex<RuntimeState>>, tx: &mpsc::Sender<Vec<u8>>) {
    let devices = {
        let guard = state.lock().unwrap();
        guard.device_list_json()
    };
    emit_event(
        tx,
        "interconnect.deviceListChanged",
        json!({ "devices": devices }),
    );
    emit_event(
        tx,
        "interconnect.fileTransferDeviceListChanged",
        json!({ "devices": devices }),
    );
}


/// 启动时把 accounts/<uid>/ 里已登记好的副账号读进状态（证书齐全才算）。
/// 副账号后台登记：换 serviceToken → 领 lv2 证书 → 领设备证书（device.json 共享）。
fn enroll_secondary_background(state: Arc<Mutex<RuntimeState>>, uid: String) {
    // 两条来路：passToken（扫码登录）或归档会话（serviceToken 还在有效期内）。
    // 以前这里只认 passToken，归档会话那条路会被直接 return 掉。
    let prepared = {
        let g = state.lock().unwrap();
        g.accounts.get(&uid).map(|entry| {
            (
                entry.c_user_id.clone(),
                entry.pass_token.clone(),
                entry.session.clone(),
                g.data_dir.clone(),
            )
        })
    };
    let Some((c_user_id, pass_token, cached_session, data_dir)) = prepared else {
        return;
    };
    if cached_session.is_none() && pass_token.is_none() {
        return;
    }
    std::thread::spawn(move || {
        let dir = account::account_dir(&data_dir, &uid);
        let record_error = |state: &Arc<Mutex<RuntimeState>>, text: String| {
            eprintln!("[Continuity] secondary account enrollment failed: {text}");
            if let Ok(mut g) = state.lock() {
                if let Some(entry) = g.accounts.get_mut(&uid) {
                    entry.certs_error = Some(text);
                }
            }
        };
        // 有归档会话（serviceToken 还在有效期内）就直接用，省一次扫码。
        let session = match cached_session {
            Some(session) => session,
            None => match account::login_with_passtoken(
                &uid,
                c_user_id.as_deref(),
                pass_token.as_deref().unwrap_or_default(),
                "miconnect",
            ) {
                Ok(session) => session,
                Err(err) => {
                    record_error(&state, format!("{err:#}"));
                    return;
                }
            },
        };
        if let Err(err) = account::account_certificate(&session, &dir.join("lv2-cert.pem")) {
            record_error(&state, format!("{err:#}"));
            return;
        }
        if let Err(err) = account::device_certificate_for(&session, &data_dir, &dir) {
            record_error(&state, format!("{err:#}"));
            return;
        }
        if let Ok(bytes) = serde_json::to_vec(&session) {
            let _ = private::save(&dir.join("session.json"), &bytes);
        }
        if let Ok(mut g) = state.lock() {
            if let Some(entry) = g.accounts.get_mut(&uid) {
                entry.session = Some(session);
                entry.certs_ready = true;
                entry.certs_error = None;
            }
            g.force_mdns_refresh = true;
            g.republish_sessions = true;
        }
    });
}

fn load_account_entries(data_dir: &std::path::Path) -> std::collections::BTreeMap<String, AccountEntry> {
    let mut out = std::collections::BTreeMap::new();
    for item in account::list_accounts(data_dir) {
        if let Ok(session) = account::read_session(&item.session_file()) {
            out.insert(
                item.uid.clone(),
                AccountEntry {
                    session: Some(session),
                    certs_ready: true,
                    ..Default::default()
                },
            );
        }
    }
    out
}

fn enroll_account_background(state: Arc<Mutex<RuntimeState>>) {
    let (user_id, c_user_id, pass_token, dir) = {
        let guard = state.lock().unwrap();
        let Some(uid) = guard.user_id.clone() else {
            return;
        };
        let Some(pt) = guard.pass_token.clone() else {
            return;
        };
        (uid, guard.c_user_id.clone(), pt, guard.data_dir.clone())
    };
    std::thread::spawn(move || {
        let session_path = dir.join("session.json");
        let cached_ok = account::read_session(&session_path)
            .ok()
            .filter(|s| s.user_id == user_id);
        let session = if let Some(s) = cached_ok.filter(|_| {
            dir.join("lv2-cert.pem").exists() && dir.join("device-cert.pem").exists()
        }) {
            s
        } else {
            match account::login_with_passtoken(&user_id, c_user_id.as_deref(), &pass_token, "miconnect") {
                Ok(s) => {
                    if let Err(err) = account::account_certificate(&s, &dir.join("lv2-cert.pem")) {
                        eprintln!("[Continuity] lv2Cert enrollment failed: {err:#}");
                        if let Ok(mut g) = state.lock() {
                            g.certs_error = Some(format!("{err:#}"));
                        }
                        return;
                    }
                    if let Err(err) = account::device_certificate(&s, &dir) {
                        eprintln!("[Continuity] lyra/getCert enrollment failed: {err:#}");
                        if let Ok(mut g) = state.lock() {
                            g.certs_error = Some(format!("{err:#}"));
                        }
                        return;
                    }
                    if let Ok(bytes) = serde_json::to_vec(&s) {
                        let _ = private::save(&session_path, &bytes);
                    }
                    s
                }
                Err(err) => {
                    eprintln!("[Continuity] passToken -> miconnect login failed: {err:#}");
                    if let Ok(mut g) = state.lock() {
                        g.certs_error = Some(format!("{err:#}"));
                    }
                    return;
                }
            }
        };

        eprintln!(
            "[Continuity] Xiaomi miconnect certificates ready for user {}",
            session.user_id
        );
        if let Ok(mut g) = state.lock() {
            g.session = Some(session);
            g.certs_ready = true;
            g.certs_error = None;
        }
    });
}

fn device_type_str(t: u64) -> &'static str {
    match t {
        1 => "phone",
        2 | 3 => "pad",
        5 | 14 => "pc",
        _ => "phone",
    }
}

fn emit_transfer_update(
    state: &Arc<Mutex<RuntimeState>>,
    tx: &mpsc::Sender<Vec<u8>>,
    u: TransferUpdate,
) {
    if let Ok(mut g) = state.lock() {
        let terminal = matches!(
            u.status.as_str(),
            "completed" | "failed" | "cancelled" | "rejected"
        );
        if terminal {
            g.active_transfer = None;
        } else {
            g.active_transfer = Some(ActiveTransfer {
                operation_id: u.operation_id.clone(),
                device_id: u.device_id.clone(),
                status: u.status.clone(),
                progress: u.progress,
                running: true,
            });
        }
    }
    let mut payload = json!({
        "operationId": u.operation_id,
        "deviceId": u.device_id,
        "direction": u.direction,
        "status": u.status,
        "progress": u.progress,
        "currentSize": u.current_size,
        "totalSize": u.total_size,
        "fileCount": u.file_count,
    });
    if let Some(name) = u.file_name {
        payload["fileName"] = json!(name);
    }
    if let Some(sp) = u.save_path {
        payload["savePath"] = json!(sp);
    }
    if let Some(err) = u.error {
        payload["error"] = json!(err);
    }
    emit_event(tx, "interconnect.transferProgress", payload);
}

fn start_supervisor(state: Arc<Mutex<RuntimeState>>, tx: mpsc::Sender<Vec<u8>>, stop: Arc<AtomicBool>) {
    std::thread::spawn(move || {
        let mut browser = match MdnsBrowser::new() {
            Ok(b) => Some(b),
            Err(err) => {
                eprintln!("[Continuity] Failed to bind mDNS socket: {err:#}");
                None
            }
        };
        struct SessionHandle {
            handle: std::thread::JoinHandle<()>,
            stop: Arc<AtomicBool>,
        }
        let mut sessions: HashMap<SocketAddr, SessionHandle> = HashMap::new();
        let mut last_adb_scan = Instant::now() - Duration::from_secs(30);
        let mut adb_peer_ips: Vec<IpAddr> = Vec::new();

        while !stop.load(Ordering::Relaxed) {
            let (
                ready,
                refresh,
                republish,
                session_opt,
                data_dir,
                receive_dir,
                receive_dirs,
                mitalk_id,
                cached_snapshot,
                manual_ips,
            ) = {
                let mut g = state.lock().unwrap();
                let r = g.privacy_agreed && g.logged_in && g.certs_ready && g.session.is_some();
                let ref_now = g.force_mdns_refresh;
                let rep_now = g.republish_sessions;
                g.force_mdns_refresh = false;
                g.republish_sessions = false;
                (
                    r,
                    ref_now,
                    rep_now,
                    g.session.clone(),
                    g.data_dir.clone(),
                    g.download_dir.clone(),
                    g.receive_dirs.clone(),
                    g.mitalk_id.clone(),
                    g.cached_endpoints.clone(),
                    g.manual_probe_ips.clone(),
                )
            };

            if republish {
                for (_, s) in sessions.drain() {
                    s.stop.store(true, Ordering::Relaxed);
                }
            }

            let mut adb_snapshot_update: Option<(bool, Vec<IpAddr>)> = None;
            if refresh || last_adb_scan.elapsed() >= Duration::from_secs(4) {
                let (peer_ips, any_ready, ready_ips) = mi_continuity_linux::scrcpy::known_adb_snapshot();
                adb_peer_ips = peer_ips;
                adb_snapshot_update = Some((any_ready, ready_ips));
                last_adb_scan = Instant::now();
            }

            if let Some(b) = browser.as_mut() {
                let mut unicast_peers = manual_ips.clone();
                for ip in &adb_peer_ips {
                    if !unicast_peers.contains(ip) {
                        unicast_peers.push(*ip);
                    }
                }
                for ep in &cached_snapshot {
                    let ip = ep.addr.ip();
                    if !unicast_peers.contains(&ip) {
                        unicast_peers.push(ip);
                    }
                }
                let adb_eps = b.adb_endpoints();
                for sock in adb_eps.connect.iter().chain(adb_eps.pairing.iter()) {
                    if !unicast_peers.contains(&sock.ip()) {
                        unicast_peers.push(sock.ip());
                    }
                }
                b.set_unicast_peers(unicast_peers.clone());
                if refresh {
                    b.send_query();
                }
                let live_eps = b.poll();
                let adb_eps = b.adb_endpoints();
                let mut cache_to_save: Option<Vec<CachedEndpoint>> = None;
                let effective_eps = if !live_eps.is_empty() {
                    let new_cache: Vec<CachedEndpoint> = live_eps
                        .iter()
                        .map(|ep| CachedEndpoint {
                            addr: ep.addr,
                            device_id_hex: ep.device_id_hex.clone(),
                            device_type: ep.device_type,
                            model: ep.model.clone(),
                        })
                        .collect();
                    if new_cache != cached_snapshot {
                        cache_to_save = Some(new_cache);
                    }
                    live_eps
                } else {
                    fallback_endpoints_from_cache(&cached_snapshot, &unicast_peers)
                };

                let mut changed = false;
                {
                    let mut g = state.lock().unwrap();
                    if let Some((any_ready, ready_ips)) = adb_snapshot_update.take() {
                        if g.adb_any_ready != any_ready || g.adb_ready_ips != ready_ips {
                            g.adb_any_ready = any_ready;
                            g.adb_ready_ips = ready_ips;
                            if !g.devices.is_empty() {
                                changed = true;
                            }
                        }
                    }
                    if let Some(ref updated_cache) = cache_to_save {
                        g.cached_endpoints = updated_cache.clone();
                        save_cached_endpoints(&g.data_dir, updated_cache);
                    }
                    g.adb_endpoints = adb_eps;
                    let mut current_addrs = std::collections::HashSet::new();
                    for ep in &effective_eps {
                        current_addrs.insert(ep.addr);
                        g.discovered.insert(ep.addr, ep.clone());
                    }
                    g.discovered.retain(|addr, _| current_addrs.contains(addr));
                    let before = g.devices.len();
                    g.devices
                        .retain(|addr, _| current_addrs.contains(addr) || share_queue::is_connected(*addr));
                    if g.devices.len() != before {
                        changed = true;
                    }
                }
                if changed {
                    emit_devices(&state, &tx);
                }
            }

            if !ready {
                for (_, s) in sessions.drain() {
                    s.stop.store(true, Ordering::Relaxed);
                }
                std::thread::sleep(Duration::from_millis(250));
                continue;
            }

            let session = session_opt.unwrap();
            let targets: Vec<DiscoveredEndpoint> = {
                let g = state.lock().unwrap();
                g.discovered.values().cloned().collect()
            };

            let target_addrs: std::collections::HashSet<SocketAddr> =
                targets.iter().map(|e| e.addr).collect();
            sessions.retain(|addr, s| {
                if !target_addrs.contains(addr) && !share_queue::is_connected(*addr) {
                    s.stop.store(true, Ordering::Relaxed);
                }
                if s.handle.is_finished() {
                    let mut removed = false;
                    if let Ok(mut g) = state.lock() {
                        removed = g.devices.remove(addr).is_some();
                    }
                    if removed {
                        emit_devices(&state, &tx);
                    }
                    false
                } else {
                    true
                }
            });

            for ep in targets {
                sessions.entry(ep.addr).or_insert_with(|| {
                    let s_stop = Arc::new(AtomicBool::new(false));
                    let s_stop_c = s_stop.clone();
                    let st = state.clone();
                    let tx_c = tx.clone();
                    let cfg = SessionConfig {
                        data_dir: data_dir.clone(),
                        receive_dir: receive_dir.clone(),
                        // 会话按对端地址复用，表是共享的 → 改了设置老会话也立刻用新目录
                        receive_dirs: receive_dirs.clone(),
                        session: session.clone(),
                        mitalk_id: mitalk_id.clone(),
                        // 副账号（accounts/<uid>/）：证书齐、session 对得上才算
                        accounts: account::list_accounts(&data_dir),
                    };
                    let fallback_model = ep.model.clone().unwrap_or_else(|| "Xiaomi Device".into());
                    let fallback_type = device_type_str(u64::from(ep.device_type)).to_owned();
                    let addr = ep.addr;

                    let handle = std::thread::spawn(move || {
                        let mut backoff = 2u64;
                        while !s_stop_c.load(Ordering::Relaxed) {
                            let st_ev = st.clone();
                            let tx_ev = tx_c.clone();
                            let fm = fallback_model.clone();
                            let ft = fallback_type.clone();
                            let recv_dir_str = cfg.receive_dir.to_string_lossy().into_owned();
                            let incoming_meta: Mutex<HashMap<String, (String, usize, u64)>> =
                                Mutex::new(HashMap::new());
                            let res = handshake::sync_target(&cfg, addr, &s_stop_c, &|ev| {
                                match ev {
                                    SyncEvent::Connected => {
                                        share_queue::set_connected(addr, true);
                                    }
                                    SyncEvent::PeerCapabilities(peer) => {
                                        let dev_type = device_type_str(peer.device_type);
                                        let peer_id = peer.id.clone();
                                        let peer_cid: String = peer_id.chars().take(8).collect();
                                        let peer_name = if peer.name.is_empty() {
                                            fm.clone()
                                        } else {
                                            peer.name.clone()
                                        };
                                        let peer_services = peer.services.clone();
                                        let entry = DeviceEntry {
                                            id: peer.id.clone(),
                                            name: peer_name.clone(),
                                            device_type: dev_type.into(),
                                            addr,
                                            online: true,
                                            same_account: peer.same_account,
                                            account_uid: peer.account_uid.clone(),
                                            can_share: peer.can_share_files(),
                                            model_name: fm.clone(),
                                        };
                                        if let Ok(mut g) = st_ev.lock() {
                                            g.devices.retain(|existing_addr, d| {
                                                *existing_addr == addr || d.id != peer.id
                                            });
                                            g.devices.insert(addr, entry);
                                        }
                                        emit_devices(&st_ev, &tx_ev);
                                        emit_event(
                                            &tx_ev,
                                            "continuity.event.transport_restored",
                                            json!({}),
                                        );
                                        let dev_obj = json!({
                                            "continuityId": peer_cid,
                                            "deviceName": peer_name,
                                            "deviceType": dev_type,
                                            "hasWlan": true
                                        });
                                        emit_event(
                                            &tx_ev,
                                            "continuity.event.device_presence",
                                            json!({
                                                "state": "online",
                                                "device": dev_obj
                                            }),
                                        );
                                        for svc in peer_services {
                                            if svc.name == "assistantA2a" || svc.name == "assistantFile" {
                                                use base64::{Engine, engine::general_purpose::STANDARD};
                                                let mut ev = json!({
                                                    "serviceName": svc.name,
                                                    "source": "service",
                                                    "state": "online",
                                                    "device": dev_obj
                                                });
                                                if !svc.data.is_empty() {
                                                    ev["serviceDataBase64"] =
                                                        json!(STANDARD.encode(&svc.data));
                                                }
                                                emit_event(
                                                    &tx_ev,
                                                    "continuity.event.service_presence",
                                                    ev,
                                                );
                                            }
                                        }
                                        if dev_type == "phone" {
                                            let tx_apps = tx_ev.clone();
                                            let peer_ip = addr.ip();
                                            std::thread::spawn(move || {
                                                let tools = mi_continuity_linux::scrcpy::resolve_tools();
                                                let apps = mi_continuity_linux::scrcpy::recent_apps_json(
                                                    tools.as_ref(),
                                                    Some(peer_ip),
                                                );
                                                if !apps.is_empty() {
                                                    emit_event(
                                                        &tx_apps,
                                                        "interconnect.recentAppsChanged",
                                                        json!({
                                                            "deviceId": peer_id,
                                                            "apps": apps
                                                        }),
                                                    );
                                                }
                                            });
                                        }
                                    }
                                    SyncEvent::IncomingStarted {
                                        operation_id,
                                        file_name,
                                        file_count,
                                        total_size,
                                    } => {
                                        if let Ok(mut m) = incoming_meta.lock() {
                                            m.insert(
                                                operation_id.clone(),
                                                (file_name.clone(), file_count, total_size),
                                            );
                                        }
                                        let dev_id = st_ev
                                            .lock()
                                            .ok()
                                            .and_then(|g| g.devices.get(&addr).map(|d| d.id.clone()))
                                            .unwrap_or_else(|| addr.to_string());
                                        emit_transfer_update(
                                            &st_ev,
                                            &tx_ev,
                                            TransferUpdate {
                                                operation_id,
                                                device_id: dev_id,
                                                direction: "receive".into(),
                                                status: "running".into(),
                                                progress: 0,
                                                current_size: 0,
                                                total_size,
                                                file_name: Some(file_name),
                                                file_count,
                                                save_path: Some(recv_dir_str.clone()),
                                                error: None,
                                            },
                                        );
                                    }
                                    SyncEvent::IncomingProgress {
                                        operation_id,
                                        received,
                                        total,
                                    } => {
                                        let meta = incoming_meta
                                            .lock()
                                            .ok()
                                            .and_then(|m| m.get(&operation_id).cloned());
                                        let (file_name, file_count) = match meta {
                                            Some((n, c, _)) => (Some(n), c),
                                            None => (None, 1),
                                        };
                                        let dev_id = st_ev
                                            .lock()
                                            .ok()
                                            .and_then(|g| g.devices.get(&addr).map(|d| d.id.clone()))
                                            .unwrap_or_else(|| addr.to_string());
                                        let pct = if total == 0 {
                                            100
                                        } else {
                                            ((u128::from(received) * 100) / u128::from(total))
                                                .min(100) as u8
                                        };
                                        emit_transfer_update(
                                            &st_ev,
                                            &tx_ev,
                                            TransferUpdate {
                                                operation_id,
                                                device_id: dev_id,
                                                direction: "receive".into(),
                                                status: "running".into(),
                                                progress: pct,
                                                current_size: received,
                                                total_size: total,
                                                file_name,
                                                file_count,
                                                save_path: Some(recv_dir_str.clone()),
                                                error: None,
                                            },
                                        );
                                    }
                                    SyncEvent::IncomingCompleted {
                                        operation_id,
                                        files,
                                    } => {
                                        let meta = incoming_meta
                                            .lock()
                                            .ok()
                                            .and_then(|mut m| m.remove(&operation_id));
                                        let (file_name, meta_count, total_size) = match meta {
                                            Some((n, c, sz)) => (Some(n), c, sz.max(1)),
                                            None => (None, files as usize, 1),
                                        };
                                        let dev_id = st_ev
                                            .lock()
                                            .ok()
                                            .and_then(|g| g.devices.get(&addr).map(|d| d.id.clone()))
                                            .unwrap_or_else(|| addr.to_string());
                                        emit_transfer_update(
                                            &st_ev,
                                            &tx_ev,
                                            TransferUpdate {
                                                operation_id,
                                                device_id: dev_id,
                                                direction: "receive".into(),
                                                status: "completed".into(),
                                                progress: 100,
                                                current_size: total_size,
                                                total_size,
                                                file_name,
                                                file_count: (files as usize).max(meta_count),
                                                save_path: Some(recv_dir_str.clone()),
                                                error: None,
                                            },
                                        );
                                    }
                                    SyncEvent::IncomingFailed {
                                        operation_id,
                                        error,
                                    } => {
                                        let meta = incoming_meta
                                            .lock()
                                            .ok()
                                            .and_then(|mut m| m.remove(&operation_id));
                                        let (file_name, file_count, total_size) = match meta {
                                            Some((n, c, sz)) => (Some(n), c, sz),
                                            None => (None, 1, 0),
                                        };
                                        let dev_id = st_ev
                                            .lock()
                                            .ok()
                                            .and_then(|g| g.devices.get(&addr).map(|d| d.id.clone()))
                                            .unwrap_or_else(|| addr.to_string());
                                        emit_transfer_update(
                                            &st_ev,
                                            &tx_ev,
                                            TransferUpdate {
                                                operation_id,
                                                device_id: dev_id,
                                                direction: "receive".into(),
                                                status: "failed".into(),
                                                progress: 0,
                                                current_size: 0,
                                                total_size,
                                                file_name,
                                                file_count,
                                                save_path: None,
                                                error: Some(error),
                                            },
                                        );
                                    }
                                    SyncEvent::ClipboardSent(n) => {
                                        eprintln!("[Continuity] Clipboard -> phone synced ({n})");
                                    }
                                    SyncEvent::ClipboardReceived(n) => {
                                        eprintln!("[Continuity] Phone -> Linux clipboard updated ({n} bytes)");
                                    }
                                    SyncEvent::ClipboardImageOffered => {
                                        eprintln!("[Continuity] Clipboard image offered to phone");
                                    }
                                    _ => {}
                                }
                            });
                            share_queue::set_connected(addr, false);
                            let removed_dev =
                                st.lock().ok().and_then(|mut g| g.devices.remove(&addr));
                            if let Some(dev) = removed_dev {
                                emit_devices(&st, &tx_c);
                                let cid: String = dev.id.chars().take(8).collect();
                                emit_event(
                                    &tx_c,
                                    "continuity.event.device_presence",
                                    json!({
                                        "state": "offline",
                                        "device": {
                                            "continuityId": cid,
                                            "deviceName": dev.name,
                                            "deviceType": dev.device_type,
                                            "hasWlan": false
                                        }
                                    }),
                                );
                            }
                            if s_stop_c.load(Ordering::Relaxed) {
                                break;
                            }
                            if let Err(err) = res {
                                eprintln!(
                                    "[Continuity] Session to {} ({}) ended: {err:#}; retry in {}s",
                                    addr, ft, backoff
                                );
                                share_queue::fail_pending(addr, &format!("{err:#}"));
                            }
                            for _ in 0..backoff * 4 {
                                if s_stop_c.load(Ordering::Relaxed) {
                                    return;
                                }
                                std::thread::sleep(Duration::from_millis(250));
                            }
                            backoff = (backoff * 2).min(20);
                        }
                    });
                    SessionHandle {
                        handle,
                        stop: s_stop,
                    }
                });
            }

            std::thread::sleep(Duration::from_millis(250));
        }
    });
}

fn register_and_watch_mirror(
    state: &Arc<Mutex<RuntimeState>>,
    tx: &mpsc::Sender<Vec<u8>>,
    dev_id: &str,
    app_id: Option<&str>,
    child: std::process::Child,
) -> String {
    let pid = child.id();
    let op_id = {
        let mut g = state.lock().unwrap();
        g.refresh_mirrors();
        g.seq += 1;
        g.mirror_children.push((dev_id.to_owned(), child));
        format!("scrcpy-{}", g.seq)
    };
    emit_event(
        tx,
        "interconnect.sharedDesktopStatus",
        json!({ "deviceId": dev_id, "status": "opening", "windowId": op_id }),
    );
    if let Some(aid) = app_id.filter(|s| !s.is_empty()) {
        emit_event(
            tx,
            "interconnect.subScreenLoadingChanged",
            json!({ "deviceId": dev_id, "appId": aid, "loading": true }),
        );
    }

    let st_w = state.clone();
    let tx_w = tx.clone();
    let dev_w = dev_id.to_owned();
    let aid_w = app_id.filter(|s| !s.is_empty()).map(str::to_owned);
    let op_w = op_id.clone();
    std::thread::spawn(move || {
        // Give scrcpy ~750ms to push scrcpy-server and open its SDL window while the UI
        // shows its loading transition, then report either "open" or immediate "failed".
        for _ in 0..5 {
            std::thread::sleep(Duration::from_millis(150));
            let alive = st_w
                .lock()
                .map(|mut g| {
                    g.refresh_mirrors();
                    g.mirror_children.iter().any(|(_, c)| c.id() == pid)
                })
                .unwrap_or(false);
            if !alive {
                if let Some(aid) = aid_w.as_deref() {
                    emit_event(
                        &tx_w,
                        "interconnect.subScreenLoadingChanged",
                        json!({ "deviceId": dev_w, "appId": aid, "loading": false }),
                    );
                }
                emit_event(
                    &tx_w,
                    "interconnect.sharedDesktopStatus",
                    json!({
                        "deviceId": dev_w,
                        "status": "failed",
                        "windowId": op_w,
                        "error": "投屏窗口未能正常打开，请检查手机调试开关或网络状态"
                    }),
                );
                return;
            }
        }

        if let Some(aid) = aid_w.as_deref() {
            emit_event(
                &tx_w,
                "interconnect.subScreenLoadingChanged",
                json!({ "deviceId": dev_w, "appId": aid, "loading": false }),
            );
        }
        emit_event(
            &tx_w,
            "interconnect.sharedDesktopStatus",
            json!({ "deviceId": dev_w, "status": "open", "windowId": op_w }),
        );

        loop {
            std::thread::sleep(Duration::from_millis(450));
            let (this_alive, any_for_dev) = st_w
                .lock()
                .map(|mut g| {
                    g.refresh_mirrors();
                    (
                        g.mirror_children.iter().any(|(_, c)| c.id() == pid),
                        g.mirror_children.iter().any(|(d, _)| d == &dev_w),
                    )
                })
                .unwrap_or((false, false));
            if !this_alive {
                if !any_for_dev {
                    emit_event(
                        &tx_w,
                        "interconnect.sharedDesktopStatus",
                        json!({
                            "deviceId": dev_w,
                            "status": "closed",
                            "windowId": op_w,
                            "reason": "user"
                        }),
                    );
                }
                break;
            }
        }
    });

    op_id
}

fn handle_rpc(
    method: &str,
    params: &Value,
    state: &Arc<Mutex<RuntimeState>>,
    tx: &mpsc::Sender<Vec<u8>>,
) -> Result<Value, (i64, String)> {
    match method {
        "interconnect.ping" => Ok(json!({ "ok": true })),
        "interconnect.getPlatformStatus" => Ok(json!({
            "platform": "linux",
            "nativeHostAvailable": true,
            "availability": "ready",
            "protocolVersion": "1.0.0",
            "hostVersion": "1.2.0-linux",
            "supportedMethods": [
                "interconnect.ping",
                "interconnect.getPlatformStatus",
                "interconnect.getAccountStatus",
                "interconnect.syncAccount",
                "interconnect.listAccounts",
                "interconnect.acceptPrivacyConsent",
                "interconnect.withdrawPrivacyConsent",
                "interconnect.listDevices",
                "interconnect.switchDevice",
                "interconnect.removeDevice",
                "interconnect.getRecentApps",
                "interconnect.checkAppIsValid",
                "interconnect.openRecentApp",
                "interconnect.disconnectRecentApp",
                "interconnect.openSharedDesktop",
                "interconnect.activateSharedDesktop",
                "interconnect.disconnectSharedDesktop",
                "interconnect.getSharedDesktopStatus",
                "interconnect.getSharedDesktopFocus",
                "interconnect.sendNavigationCommand",
                "interconnect.openNativePanel",
                "interconnect.refreshFileTransferDiscovery",
                "interconnect.openFileTransfer",
                "interconnect.sendFileTransfer",
                "interconnect.cancelFileTransfer",
                "interconnect.getFileTransferStatus",
                "interconnect.getFeatureSettings",
                "interconnect.setFeatureSetting",
                "interconnect.getNetworkStatus",
                "interconnect.getPrivateNetworkStatus",
                "interconnect.getLocationAuthorizationStatus",
                "interconnect.requestLocationPermission",
                "interconnect.checkEnv"
            ]
        })),
        "interconnect.getAccountStatus" => {
            let g = state.lock().unwrap();
            Ok(json!({
                "loggedIn": g.logged_in,
                "userId": g.user_id,
                "displayName": g.nick_name.clone().or_else(|| g.user_id.clone()),
                "tokenAvailable": g.certs_ready,
                // 多账号（2026-12-27）：主账号 + 已登记的副账号个数
                "extraAccounts": g.accounts.values().filter(|a| a.certs_ready).count(),
                "source": "native-host"
            }))
        }
        "interconnect.syncAccount" => {
            let logged_in = params.get("loggedIn").and_then(Value::as_bool).unwrap_or(false);
            let uid = params
                .get("userId")
                .and_then(Value::as_str)
                .map(str::to_owned);
            let c_uid = params
                .get("cUserId")
                .and_then(Value::as_str)
                .map(str::to_owned);
            let pt = params
                .get("passToken")
                .and_then(Value::as_str)
                .map(str::to_owned);
            let nick = params
                .get("nickName")
                .and_then(Value::as_str)
                .map(str::to_owned);

            if !logged_in {
                // 多账号（2026-12-27）：带 userId 且不是主账号 → 只登出这个副账号；
                // 不带 userId（或就是主账号）→ 整机登出，保持老行为。
                let secondary = {
                    let g = state.lock().unwrap();
                    match (uid.as_deref(), g.user_id.as_deref()) {
                        (Some(want), Some(primary)) if want == primary => None,
                        (Some(want), _) if !want.is_empty() => Some(want.to_owned()),
                        _ => None,
                    }
                };
                if let Some(want) = secondary {
                    let dir = {
                        let mut g = state.lock().unwrap();
                        g.accounts.remove(&want);
                        account::account_dir(&g.data_dir, &want)
                    };
                    let _ = std::fs::remove_dir_all(&dir);
                    emit_devices(state, tx);
                    return Ok(json!({ "accepted": true, "loggedOut": want }));
                }
                let mut g = state.lock().unwrap();
                g.logged_in = false;
                g.user_id = None;
                g.c_user_id = None;
                g.pass_token = None;
                g.session = None;
                g.certs_ready = false;
                g.accounts.clear();
                g.devices.clear();
                drop(g);
                emit_devices(state, tx);
                return Ok(json!({ "accepted": true }));
            }

            // 登录：userId 与主账号不同 → 作为副账号登记到 accounts/<uid>/
            let primary = {
                let g = state.lock().unwrap();
                g.user_id.clone().filter(|v| !v.is_empty())
            };
            let is_secondary = match (uid.as_deref(), primary.as_deref()) {
                (Some(want), Some(cur)) => want != cur,
                (Some(_), None) => false,
                _ => false,
            };
            if is_secondary {
                let want = uid.clone().unwrap_or_default();
                if !account::is_valid_uid(&want) {
                    return Ok(json!({ "accepted": false, "reason": "Invalid account id" }));
                }
                // 已归档的会话可以直接用：带 serviceToken + ssecurity 时跳过 passToken 换票，
                // 免掉一次扫码（2026-12-27，hd123 那个账号就是这么接进来的）。
                let archived = match (
                    params.get("serviceToken").and_then(Value::as_str),
                    params.get("ssecurity").and_then(Value::as_str),
                ) {
                    (Some(token), Some(security)) if !token.is_empty() && !security.is_empty() => {
                        Some(account::Session {
                            sid: "miconnect".to_string(),
                            user_id: want.clone(),
                            c_user_id: c_uid.clone().unwrap_or_default(),
                            ssecurity: security.to_string(),
                            service_token: token.to_string(),
                        })
                    }
                    _ => None,
                };
                {
                    let mut g = state.lock().unwrap();
                    let entry = g.accounts.entry(want.clone()).or_default();
                    entry.c_user_id = c_uid;
                    entry.pass_token = pt;
                    entry.nick_name = nick;
                    if archived.is_some() {
                        entry.session = archived;
                    }
                }
                enroll_secondary_background(state.clone(), want.clone());
                return Ok(json!({ "accepted": true, "account": want, "primary": false }));
            }

            let changed = {
                let mut g = state.lock().unwrap();
                let c = g.user_id != uid || g.pass_token != pt || !g.certs_ready;
                g.logged_in = true;
                g.user_id = uid;
                g.c_user_id = c_uid;
                g.pass_token = pt;
                g.nick_name = nick;
                c
            };
            if changed {
                enroll_account_background(state.clone());
            }
            Ok(json!({ "accepted": true }))
        }
        "interconnect.listAccounts" => {
            let g = state.lock().unwrap();
            let mut list = Vec::new();
            if g.logged_in {
                list.push(json!({
                    "userId": g.user_id,
                    "displayName": g.nick_name.clone().or_else(|| g.user_id.clone()),
                    "tokenAvailable": g.certs_ready,
                    "primary": true
                }));
            }
            for (uid, item) in &g.accounts {
                list.push(json!({
                    "userId": uid,
                    "displayName": item.nick_name.clone().unwrap_or_else(|| uid.clone()),
                    "tokenAvailable": item.certs_ready,
                    "primary": false,
                    "error": item.certs_error
                }));
            }
            Ok(json!({ "accounts": list }))
        }
        "interconnect.acceptPrivacyConsent" => {
            {
                let mut g = state.lock().unwrap();
                g.privacy_agreed = true;
                g.force_mdns_refresh = true;
            }
            Ok(json!({ "accepted": true, "operationId": "linux-accept-privacy" }))
        }
        "interconnect.withdrawPrivacyConsent" => {
            {
                let mut g = state.lock().unwrap();
                g.privacy_agreed = false;
                g.devices.clear();
            }
            emit_devices(state, tx);
            Ok(json!({ "accepted": true, "operationId": "linux-withdraw-privacy" }))
        }
        "interconnect.listDevices" => {
            let devices = {
                let mut g = state.lock().unwrap();
                let _ = std::fs::create_dir_all(&g.download_dir);
                g.force_mdns_refresh = true;
                g.device_list_json()
            };
            Ok(json!({ "devices": devices }))
        }
        "interconnect.switchDevice" => {
            let device_id = params
                .get("deviceId")
                .and_then(Value::as_str)
                .ok_or((-32602, "Missing deviceId".to_owned()))?;
            let exists = {
                let mut g = state.lock().unwrap();
                let found = g.devices.values().any(|d| d.id == device_id);
                if found {
                    g.selected_device_id = Some(device_id.to_owned());
                }
                found
            };
            if exists {
                emit_devices(state, tx);
                Ok(json!({ "accepted": true }))
            } else {
                Ok(json!({ "accepted": false, "reason": "Device not found" }))
            }
        }
        "interconnect.removeDevice" => {
            let device_id = params.get("deviceId").and_then(Value::as_str);
            let mut removed_addrs = Vec::new();
            let mut cache_update: Option<(PathBuf, Vec<CachedEndpoint>)> = None;
            {
                let mut g = state.lock().unwrap();
                if let Some(did) = device_id {
                    if g.selected_device_id.as_deref() == Some(did) {
                        g.selected_device_id = None;
                    }
                    g.devices.retain(|addr, d| {
                        if d.id == did {
                            removed_addrs.push(*addr);
                            false
                        } else {
                            true
                        }
                    });
                    for addr in &removed_addrs {
                        g.discovered.remove(addr);
                        share_queue::set_connected(*addr, false);
                    }
                    let before_cache = g.cached_endpoints.len();
                    g.cached_endpoints
                        .retain(|c| !removed_addrs.contains(&c.addr));
                    if g.cached_endpoints.len() != before_cache {
                        cache_update = Some((g.data_dir.clone(), g.cached_endpoints.clone()));
                    }
                }
            }
            if let Some((dir, items)) = cache_update {
                save_cached_endpoints(&dir, &items);
            }
            emit_devices(state, tx);
            Ok(json!({ "accepted": true }))
        }
        "interconnect.getRecentApps" => {
            let device_id = params.get("deviceId").and_then(Value::as_str);
            let peer_ip = {
                let g = state.lock().unwrap();
                device_id
                    .and_then(|did| g.devices.values().find(|d| d.id == did))
                    .or_else(|| g.devices.values().next())
                    .map(|d| d.addr.ip())
            };
            let tools = mi_continuity_linux::scrcpy::resolve_tools();
            let apps =
                mi_continuity_linux::scrcpy::recent_apps_json(tools.as_ref(), peer_ip);
            Ok(json!({ "apps": apps }))
        }
        "interconnect.checkAppIsValid" => {
            let app_id = params.get("appId").and_then(Value::as_str).unwrap_or("");
            let valid = mi_continuity_linux::scrcpy::find_app_package(app_id).is_some();
            Ok(json!({ "valid": valid }))
        }
        "interconnect.openSharedDesktop" | "interconnect.openRecentApp" => {
            let device_id = params
                .get("deviceId")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let app_id = params.get("appId").and_then(Value::as_str);
            let start_pkg = if method == "interconnect.openRecentApp" {
                let pkg = app_id.and_then(mi_continuity_linux::scrcpy::find_app_package);
                if pkg.is_none() {
                    return Err((-32602, "未知的应用标识".to_owned()));
                }
                pkg
            } else {
                None
            };
            let tools = mi_continuity_linux::scrcpy::resolve_tools().ok_or_else(|| {
                (
                    -32000,
                    "未找到 scrcpy 组件，请重新安装软件包或安装系统 scrcpy 与 adb".to_owned(),
                )
            })?;
            let (dev_id, dev_name, peer_ip, mdns_eps, wireless_profile) = {
                let g = state.lock().unwrap();
                let found = g
                    .devices
                    .values()
                    .find(|d| d.id == device_id)
                    .or_else(|| g.devices.values().next());
                match found {
                    Some(d) => (
                        d.id.clone(),
                        d.name.clone(),
                        Some(d.addr.ip()),
                        g.adb_endpoints.clone(),
                        g.wireless_mirror_profile,
                    ),
                    None => (
                        device_id.clone(),
                        "小米手机".to_owned(),
                        None,
                        g.adb_endpoints.clone(),
                        g.wireless_mirror_profile,
                    ),
                }
            };
            match mi_continuity_linux::scrcpy::try_launch_mirror(
                &tools,
                &dev_name,
                peer_ip,
                &mdns_eps,
                start_pkg,
                wireless_profile,
            ) {
                Ok(mi_continuity_linux::scrcpy::LaunchOutcome::Launched(child)) => {
                    let op_id = register_and_watch_mirror(state, tx, &dev_id, app_id, child);
                    Ok(json!({ "accepted": true, "operationId": op_id }))
                }
                Ok(mi_continuity_linux::scrcpy::LaunchOutcome::Unauthorized(msg)) => {
                    Err((-32000, msg))
                }
                Ok(mi_continuity_linux::scrcpy::LaunchOutcome::NeedsPairing(pairing_addrs)) => {
                    if let Some(aid) = app_id.filter(|s| !s.is_empty()) {
                        emit_event(
                            tx,
                            "interconnect.subScreenLoadingChanged",
                            json!({ "deviceId": dev_id, "appId": aid, "loading": false }),
                        );
                    }
                    emit_event(
                        tx,
                        "interconnect.sharedDesktopStatus",
                        json!({ "deviceId": dev_id, "status": "closed" }),
                    );
                    let hints =
                        mi_continuity_linux::scrcpy::probe_wireless_adb_hints(peer_ip, &mdns_eps);
                    let mut p_addrs: Vec<String> =
                        pairing_addrs.iter().map(|a| a.to_string()).collect();
                    for a in hints.pairing_addrs {
                        if !p_addrs.contains(&a) {
                            p_addrs.push(a);
                        }
                    }
                    emit_event(
                        tx,
                        "interconnect.linuxAddDeviceModal",
                        json!({
                            "reason": "pairingRequired",
                            "deviceId": dev_id,
                            "deviceName": dev_name,
                            "peerIp": peer_ip.map(|ip| ip.to_string()),
                            "pairingAddrs": p_addrs,
                            "candidateIps": hints.candidate_ips,
                            "startPackage": start_pkg,
                            "appId": app_id
                        }),
                    );
                    Ok(json!({ "accepted": false, "needsPairing": true }))
                }
                Err(reason) => Err((-32000, reason)),
            }
        }
        "interconnect.activateSharedDesktop" => {
            let active = state.lock().unwrap().refresh_mirrors();
            Ok(json!({ "accepted": active.is_some() }))
        }
        "interconnect.disconnectSharedDesktop" | "interconnect.disconnectRecentApp" => {
            let prev = {
                let mut g = state.lock().unwrap();
                let first = g.refresh_mirrors();
                for (_, mut child) in g.mirror_children.drain(..) {
                    let _ = child.kill();
                    let _ = child.wait();
                }
                first
            };
            if let Some(did) = prev {
                emit_event(
                    tx,
                    "interconnect.sharedDesktopStatus",
                    json!({ "deviceId": did, "status": "closed", "reason": "user" }),
                );
            }
            Ok(json!({ "accepted": true }))
        }
        "interconnect.getSharedDesktopStatus" => {
            let active = state.lock().unwrap().refresh_mirrors();
            Ok(json!({
                "status": if active.is_some() { "active" } else { "closed" },
                "deviceId": active
            }))
        }
        "interconnect.getSharedDesktopFocus" => {
            let active = state.lock().unwrap().refresh_mirrors();
            Ok(json!({ "focused": active.is_some(), "deviceId": active }))
        }
        "interconnect.sendNavigationCommand" => {
            let command = params.get("command").and_then(Value::as_str).unwrap_or("");
            let down = params.get("down").and_then(Value::as_bool);
            let tools = mi_continuity_linux::scrcpy::resolve_tools().ok_or_else(|| {
                (-32000, "未找到 adb / scrcpy 组件，请先安装 scrcpy 与 adb".to_owned())
            })?;
            let (peer_ip, mdns_eps) = {
                let g = state.lock().unwrap();
                (
                    g.devices.values().next().map(|d| d.addr.ip()),
                    g.adb_endpoints.clone(),
                )
            };
            mi_continuity_linux::scrcpy::send_navigation_command(
                &tools, peer_ip, &mdns_eps, command, down,
            )
            .map(|()| json!({ "accepted": true }))
            .map_err(|e| (-32000, e))
        }
        "interconnect.openNativePanel" => {
            let panel = params.get("panel").and_then(Value::as_str).unwrap_or("");
            match panel {
                "" | "addDevice" => {
                    let (peer_ip, mdns_eps) = {
                        let mut g = state.lock().unwrap();
                        g.force_mdns_refresh = true;
                        (
                            g.devices.values().next().map(|d| d.addr.ip()),
                            g.adb_endpoints.clone(),
                        )
                    };
                    let hints =
                        mi_continuity_linux::scrcpy::probe_wireless_adb_hints(peer_ip, &mdns_eps);
                    emit_event(
                        tx,
                        "interconnect.linuxAddDeviceModal",
                        json!({
                            "reason": "addDevice",
                            "candidateIps": hints.candidate_ips,
                            "pairingAddrs": hints.pairing_addrs,
                            "adbReady": hints.adb_ready
                        }),
                    );
                    Ok(json!({ "accepted": true }))
                }
                "getAddDeviceHints" => {
                    let (peer_ip, mdns_eps) = {
                        let mut g = state.lock().unwrap();
                        g.force_mdns_refresh = true;
                        (
                            g.devices.values().next().map(|d| d.addr.ip()),
                            g.adb_endpoints.clone(),
                        )
                    };
                    let hints =
                        mi_continuity_linux::scrcpy::probe_wireless_adb_hints(peer_ip, &mdns_eps);
                    Ok(json!({
                        "accepted": true,
                        "candidateIps": hints.candidate_ips,
                        "pairingAddrs": hints.pairing_addrs,
                        "adbReady": hints.adb_ready
                    }))
                }
                "addDeviceSubmit" => {
                    let target = params.get("target").and_then(Value::as_str).unwrap_or("");
                    let pair_code = params.get("pairCode").and_then(Value::as_str).unwrap_or("");
                    let launch_after = params
                        .get("launchAfter")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                    let device_id = params
                        .get("deviceId")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned();
                    let device_name = params
                        .get("deviceName")
                        .and_then(Value::as_str)
                        .unwrap_or("小米手机")
                        .to_owned();
                    let start_pkg_str = params
                        .get("startPackage")
                        .and_then(Value::as_str)
                        .map(str::to_owned);
                    let app_id_str = params
                        .get("appId")
                        .and_then(Value::as_str)
                        .map(str::to_owned);
                    let (mdns_eps, wireless_profile) = {
                        let g = state.lock().unwrap();
                        (g.adb_endpoints.clone(), g.wireless_mirror_profile)
                    };
                    match mi_continuity_linux::scrcpy::execute_add_device_probe(
                        target, pair_code, &mdns_eps,
                    ) {
                        Ok((ip_opt, adb_ready, msg)) => {
                            let (_, any_ready, ready_ips) =
                                mi_continuity_linux::scrcpy::known_adb_snapshot();
                            {
                                let mut g = state.lock().unwrap();
                                if let Some(ip) = ip_opt {
                                    if !g.manual_probe_ips.contains(&ip) {
                                        g.manual_probe_ips.push(ip);
                                    }
                                }
                                g.adb_any_ready = any_ready;
                                g.adb_ready_ips = ready_ips;
                                g.force_mdns_refresh = true;
                            }
                            emit_devices(state, tx);
                            let deadline = Instant::now() + Duration::from_millis(1200);
                            let mut dev_count =
                                state.lock().map(|g| g.devices.len()).unwrap_or(0);
                            while dev_count == 0 && Instant::now() < deadline {
                                std::thread::sleep(Duration::from_millis(150));
                                dev_count = state.lock().map(|g| g.devices.len()).unwrap_or(0);
                            }

                            let mut launched = false;
                            let mut final_msg = msg;
                            if launch_after {
                                if let Some(tools) = mi_continuity_linux::scrcpy::resolve_tools() {
                                    let pkg_ref = start_pkg_str
                                        .as_deref()
                                        .and_then(mi_continuity_linux::scrcpy::find_app_package);
                                    match mi_continuity_linux::scrcpy::try_launch_mirror(
                                        &tools,
                                        &device_name,
                                        ip_opt,
                                        &mdns_eps,
                                        pkg_ref,
                                        wireless_profile,
                                    ) {
                                        Ok(mi_continuity_linux::scrcpy::LaunchOutcome::Launched(
                                            child,
                                        )) => {
                                            let _ = register_and_watch_mirror(
                                                state,
                                                tx,
                                                &device_id,
                                                app_id_str.as_deref(),
                                                child,
                                            );
                                            launched = true;
                                            final_msg = "配对成功，正在打开投屏…".into();
                                        }
                                        Ok(
                                            mi_continuity_linux::scrcpy::LaunchOutcome::Unauthorized(
                                                u_msg,
                                            ),
                                        ) => {
                                            return Ok(json!({
                                                "accepted": false,
                                                "ok": false,
                                                "message": u_msg
                                            }));
                                        }
                                        Ok(
                                            mi_continuity_linux::scrcpy::LaunchOutcome::NeedsPairing(_),
                                        ) => {
                                            return Ok(json!({
                                                "accepted": false,
                                                "ok": false,
                                                "message": "仍未连接到无线调试端口，请确认手机「无线调试」开关已开启后重试"
                                            }));
                                        }
                                        Err(e) => {
                                            return Ok(json!({
                                                "accepted": false,
                                                "ok": false,
                                                "message": e
                                            }));
                                        }
                                    }
                                }
                            }
                            Ok(json!({
                                "accepted": true,
                                "ok": true,
                                "adbReady": adb_ready || launched,
                                "launched": launched,
                                "devicesCount": dev_count,
                                "message": final_msg
                            }))
                        }
                        Err(err_msg) => Ok(json!({
                            "accepted": false,
                            "ok": false,
                            "message": err_msg
                        })),
                    }
                }
                _ => Ok(json!({
                    "accepted": false,
                    "reason": format!("Linux 版不支持打开原生面板：{panel}")
                })),
            }
        }
        "interconnect.refreshFileTransferDiscovery" => {
            {
                let mut g = state.lock().unwrap();
                g.force_mdns_refresh = true;
            }
            Ok(json!({ "accepted": true }))
        }
        "interconnect.getFeatureSettings" => {
            let (dir, profile) = {
                let g = state.lock().unwrap();
                (
                    g.download_dir.to_string_lossy().into_owned(),
                    g.wireless_mirror_profile.as_str(),
                )
            };
            Ok(json!({
                "settings": {
                    "fileTransferEnabled": true,
                    "fileTransferSaveDirectory": dir,
                    "downloadPath": dir,
                    "sharedDesktopEnabled": true,
                    "screenMirroringAudioEnabled": true,
                    "wirelessMirrorProfile": profile,
                    "crossDeviceClipboardEnabled": true,
                    "accountScope": mi_continuity_linux::handshake::account_scope_name(
                        mi_continuity_linux::handshake::account_scope()),
                    "networkCollaborationEnabled": false,
                    "keyboardMouseShareEnabled": false
                }
            }))
        }
        "interconnect.setFeatureSetting" => {
            let key = params.get("key").and_then(Value::as_str).unwrap_or("");
            if key == "fileTransferSaveDirectory" || key == "downloadPath" {
                if let Some(val) = params.get("value").and_then(Value::as_str) {
                    let p = PathBuf::from(val.trim());
                    if p.is_absolute() {
                        let _ = std::fs::create_dir_all(&p);
                        state.lock().unwrap().download_dir = p;
                        return Ok(json!({ "accepted": true }));
                    }
                    return Ok(json!({ "accepted": false, "reason": "Invalid directory path" }));
                }
            }
            if key == "wirelessMirrorProfile" {
                if let Some(val) = params.get("value").and_then(Value::as_str) {
                    if let Some(profile) =
                        mi_continuity_linux::scrcpy::WirelessMirrorProfile::parse(val)
                    {
                        let data_dir = {
                            let mut g = state.lock().unwrap();
                            g.wireless_mirror_profile = profile;
                            g.data_dir.clone()
                        };
                        save_wireless_profile(&data_dir, profile);
                        return Ok(json!({
                            "accepted": true,
                            "wirelessMirrorProfile": profile.as_str()
                        }));
                    }
                    return Ok(json!({
                        "accepted": false,
                        "reason": "Invalid wirelessMirrorProfile"
                    }));
                }
                return Ok(json!({
                    "accepted": false,
                    "reason": "Missing wirelessMirrorProfile value"
                }));
            }
            // 账号范围：same（默认）/ all / off。落盘由控制台写 $VAR/env，这里只热更新。
            if key == "accountScope" {
                if let Some(val) = params.get("value") {
                    let raw = match val {
                        Value::String(s) => s.clone(),
                        Value::Bool(b) => (if *b { "all" } else { "same" }).to_owned(),
                        other => other.to_string(),
                    };
                    let scope = mi_continuity_linux::handshake::parse_account_scope(&raw);
                    mi_continuity_linux::handshake::set_account_scope(scope);
                    return Ok(json!({
                        "accepted": true,
                        "accountScope": mi_continuity_linux::handshake::account_scope_name(scope)
                    }));
                }
                return Ok(json!({
                    "accepted": false,
                    "reason": "Missing accountScope value"
                }));
            }
            Ok(json!({ "accepted": true }))
        }
        // 多用户（2026-12-27）：接收目录按小米账号分。Web 侧把「fnOS 用户 → 小米账号 → 目录」
        // 算好后整表下发；这里只校验、落盘、热更新。会话按对端地址复用，
        // 表是 Arc<RwLock<..>> 共享的，所以老会话也能立刻用上新目录。
        "interconnect.setReceiveDirs" => {
            let Some(dirs) = params.get("dirs").and_then(Value::as_object) else {
                return Ok(json!({ "accepted": false, "reason": "Missing dirs object" }));
            };
            let mut next: HashMap<String, PathBuf> = HashMap::new();
            for (uid, val) in dirs {
                let Some(text) = val.as_str() else { continue };
                let p = PathBuf::from(text.trim());
                if uid.is_empty() || !p.is_absolute() {
                    continue;
                }
                let _ = std::fs::create_dir_all(&p);
                next.insert(uid.clone(), p);
            }
            {
                let g = state.lock().unwrap();
                let data_dir = g.data_dir.clone();
                save_receive_dirs(&data_dir, &next);
                if let Ok(mut map) = g.receive_dirs.write() {
                    *map = next.clone();
                }
            }
            return Ok(json!({ "accepted": true, "count": next.len() }));
        }
        "interconnect.getNetworkStatus" => {
            let lan = !mi_continuity_linux::mdns::local_ipv4_interfaces().is_empty();
            Ok(json!({
                "connected": lan,
                "networkType": if lan { "wifi" } else { "none" },
                "hotspotActive": false,
                "lanAvailable": lan,
                "ssid": "LAN"
            }))
        }
        "interconnect.getPrivateNetworkStatus" => Ok(json!({
            "type": "a",
            "isPrivateNetworkAorB": true
        })),
        "interconnect.getLocationAuthorizationStatus" => Ok(json!({
            "authorization": "granted",
            "canRequest": false
        })),
        "interconnect.requestLocationPermission" => Ok(json!({
            "accepted": true,
            "authorization": "granted",
            "canRequest": false,
            "requestSubmitted": false
        })),
        "interconnect.checkEnv" => {
            let g = state.lock().unwrap();
            let lan = !mi_continuity_linux::mdns::local_ipv4_interfaces().is_empty();
            Ok(json!({
                "wifiEnabled": lan,
                "bluetoothEnabled": false,
                "accountLoggedIn": g.logged_in && g.certs_ready,
                "interconnectEnabled": g.privacy_agreed,
                "allReady": lan && g.logged_in && g.certs_ready && g.privacy_agreed,
                "fixedItems": []
            }))
        }
        "interconnect.getFileTransferStatus" => {
            let g = state.lock().unwrap();
            if let Some(t) = g.active_transfer.as_ref() {
                Ok(json!({
                    "running": t.running,
                    "status": t.status,
                    "progress": t.progress,
                    "operationId": t.operation_id
                }))
            } else {
                Ok(json!({
                    "running": false,
                    "status": "idle",
                    "progress": 0
                }))
            }
        }
        "interconnect.sendFileTransfer" => {
            let device_id = params
                .get("deviceId")
                .and_then(Value::as_str)
                .ok_or((-32602, "Missing deviceId".to_owned()))?;
            let paths: Vec<PathBuf> = params
                .get("filePaths")
                .and_then(Value::as_array)
                .ok_or((-32602, "Missing filePaths".to_owned()))?
                .iter()
                .filter_map(Value::as_str)
                .map(PathBuf::from)
                .collect();
            if paths.is_empty() {
                return Err((-32602, "filePaths must not be empty".to_owned()));
            }
            let (target_addr, op_id) = {
                let mut g = state.lock().unwrap();
                let addr = g
                    .devices
                    .values()
                    .find(|d| d.id == device_id && d.online && d.can_share)
                    .map(|d| d.addr)
                    .ok_or((-32000, "Target device is not online or connected".to_owned()))?;
                g.seq += 1;
                let ts = SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .unwrap_or_default()
                    .as_millis();
                (addr, format!("ft-linux-{ts}-{}", g.seq))
            };
            let st_c = state.clone();
            let tx_c = tx.clone();
            let sink: ProgressSink = Arc::new(move |upd| {
                emit_transfer_update(&st_c, &tx_c, upd);
            });
            share_queue::enqueue(
                op_id.clone(),
                device_id.to_owned(),
                target_addr,
                paths,
                sink,
            );
            Ok(json!({
                "accepted": true,
                "operationId": op_id
            }))
        }
        "interconnect.openFileTransfer" => {
            if let (Some(did), Some(arr)) = (
                params.get("deviceId").and_then(Value::as_str),
                params.get("filePaths").and_then(Value::as_array),
            ) {
                if !arr.is_empty() {
                    return handle_rpc(
                        "interconnect.sendFileTransfer",
                        &json!({ "deviceId": did, "filePaths": arr }),
                        state,
                        tx,
                    );
                }
            }
            Ok(json!({
                "accepted": true,
                "operationId": "open-file-transfer"
            }))
        }
        "interconnect.cancelFileTransfer" | "interconnect.cancelReceiveTransfer" => {
            let op_id = params
                .get("operationId")
                .and_then(Value::as_str)
                .map(str::to_owned)
                .or_else(|| {
                    state
                        .lock()
                        .unwrap()
                        .active_transfer
                        .as_ref()
                        .map(|t| t.operation_id.clone())
                });
            if let Some(id) = op_id {
                share_queue::cancel(&id);
                return Ok(json!({ "accepted": true, "operationId": id }));
            }
            Ok(json!({ "accepted": false, "reason": "No active transfer" }))
        }
        "continuity.setMitalkId" => {
            let id = params
                .get("mitalkId")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty() && s.len() <= 128)
                .ok_or((-32602, "continuity.setMitalkId requires string field 'mitalkId'".to_owned()))?;
            {
                let mut g = state.lock().unwrap();
                let changed = g.mitalk_id.as_deref() != Some(id);
                g.mitalk_id = Some(id.to_owned());
                save_mitalk_id(&g.data_dir, id);
                if changed {
                    g.republish_sessions = true;
                }
            }
            emit_event(tx, "continuity.event.transport_restored", json!({}));
            Ok(json!({ "ok": true }))
        }
        "continuity.getLocalContinuityId" => {
            let ddir = state.lock().unwrap().data_dir.clone();
            Ok(json!({ "continuityId": local_continuity_id(&ddir).unwrap_or_default() }))
        }
        "continuity.getTrustedDeviceList" => {
            let g = state.lock().unwrap();
            let devices: Vec<Value> = g
                .devices
                .values()
                .map(|d| {
                    let cid: String = d.id.chars().take(8).collect();
                    json!({
                        "continuityId": cid,
                        "deviceName": d.name,
                        "deviceType": d.device_type,
                        "hasWlan": d.online
                    })
                })
                .collect();
            Ok(json!({ "devices": devices }))
        }
        "continuity.getFileServiceOnline" => {
            let g = state.lock().unwrap();
            let lyra_ids: Vec<String> = g
                .devices
                .values()
                .filter(|d| d.online && d.can_share)
                .map(|d| d.id.chars().take(8).collect())
                .collect();
            Ok(json!({ "lyraIds": lyra_ids }))
        }
        "continuity.send_message" => Ok(json!({ "arriveCode": 0 })),
        "continuity.shutdown" => Ok(json!({ "ok": true })),
        "interconnect.respondToTransfer"
        | "interconnect.sendFileListConfirmed"
        | "interconnect.respondToHotspotConfirm"
        | "interconnect.respondToHotspotDisconnectConfirm" => Ok(json!({ "accepted": true })),
        _ => Ok(json!({
            "accepted": false,
            "reason": format!("Method {method} is not supported on Linux")
        })),
    }
}

fn parse_socket_arg() -> String {
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        if arg == "--socket" {
            if let Some(val) = args.next() {
                return val;
            }
        } else if let Some(val) = arg.strip_prefix("--socket=") {
            return val.to_owned();
        }
    }
    if let Ok(val) = std::env::var("MICLAW_INTERCONNECT_SOCK") {
        if !val.is_empty() {
            return val;
        }
    }
    let uid = unsafe { libc::getuid() };
    if let Ok(xdg) = std::env::var("XDG_RUNTIME_DIR") {
        if !xdg.is_empty() {
            return format!("{xdg}/miclaw-interconnect-generic.sock");
        }
    }
    format!("/tmp/miclaw-interconnect-generic-{uid}.sock")
}

fn main() {
    let sock_path = parse_socket_arg();
    let ddir = data_dir();
    let _ = std::fs::create_dir_all(&ddir);
    let dl_dir = default_download_dir();
    let _ = std::fs::create_dir_all(&dl_dir);

    // 互传账号范围：same（默认）/ all / off，与手机端「可发现范围」三档一致。
    let scope_raw = std::env::var("ACCOUNT_SCOPE").ok().or_else(|| {
        // 兼容早期只写了布尔开关的配置。
        match std::env::var("ALLOW_DIFFERENT_ACCOUNT").as_deref() {
            Ok("1") | Ok("true") | Ok("yes") | Ok("on") => Some("all".to_owned()),
            _ => None,
        }
    });
    let scope = scope_raw
        .as_deref()
        .map(mi_continuity_linux::handshake::parse_account_scope)
        .unwrap_or(mi_continuity_linux::handshake::SCOPE_SAME_ACCOUNT);
    mi_continuity_linux::handshake::set_account_scope(scope);
    eprintln!(
        "[Continuity] account scope: {}",
        mi_continuity_linux::handshake::account_scope_name(scope)
    );

    mi_continuity_linux::scrcpy::warm_adb_server();

    eprintln!("[Continuity] Starting mi-continuity-linux, socket={sock_path}");

    let stream = if std::env::var_os("HC_HEADLESS").is_some() {
        // 无 Electron 场景：在 --socket 上监听，外部控制端连进来发长度前缀 JSON 帧。
        let _ = std::fs::remove_file(&sock_path);
        let listener = UnixListener::bind(&sock_path).expect("headless control socket");
        eprintln!("[Continuity] headless IPC: listening on {}", sock_path);
        let (local, _) = listener.accept().expect("headless control client");
        local
    } else {
        let mut stream = None;
        for _ in 0..40 {
            match UnixStream::connect(&sock_path) {
                Ok(s) => {
                    stream = Some(s);
                    break;
                }
                Err(_) => std::thread::sleep(Duration::from_millis(250)),
            }
        }
        match stream {
            Some(s) => s,
            None => {
                eprintln!("[Continuity] Failed to connect to Electron socket {sock_path}");
                std::process::exit(1);
            }
        }
    };

    let mut writer = stream.try_clone().expect("clone unix stream");
    let mut reader = stream;

    let (tx, rx) = mpsc::channel::<Vec<u8>>();
    let stop = Arc::new(AtomicBool::new(false));
    let stop_w = stop.clone();

    std::thread::spawn(move || {
        while let Ok(frame) = rx.recv() {
            if writer.write_all(&frame).is_err() || writer.flush().is_err() {
                stop_w.store(true, Ordering::Relaxed);
                break;
            }
        }
    });

    // Send mandatory system.handshake + interconnect.hello notification
    send_frame(
        &tx,
        &json!({
            "jsonrpc": "2.0",
            "id": "handshake-1",
            "method": "system.handshake",
            "params": {
                "clientName": "continuity-runtime",
                "clientVersion": "1.2.0",
                "protocolVersion": "1.0.0"
            }
        }),
    );
    send_frame(
        &tx,
        &json!({
            "jsonrpc": "2.0",
            "method": "interconnect.hello",
            "params": {
                "client": "continuity-runtime",
                "protocolVersion": "1.0.0"
            }
        }),
    );

    let cached_endpoints = load_cached_endpoints(&ddir);
    let mitalk_id = load_mitalk_id(&ddir);
    let wireless_mirror_profile = load_wireless_profile(&ddir);
    let state = Arc::new(Mutex::new(RuntimeState {
        accounts: load_account_entries(&ddir),
        receive_dirs: Arc::new(RwLock::new(load_receive_dirs(&ddir))),
        data_dir: ddir,
        download_dir: dl_dir,
        privacy_agreed: true,
        logged_in: false,
        user_id: None,
        c_user_id: None,
        pass_token: None,
        nick_name: None,
        session: None,
        certs_ready: false,
        certs_error: None,
        mitalk_id,
        republish_sessions: false,
        discovered: HashMap::new(),
        cached_endpoints,
        manual_probe_ips: Vec::new(),
        adb_endpoints: Default::default(),
        adb_any_ready: false,
        adb_ready_ips: Vec::new(),
        devices: HashMap::new(),
        selected_device_id: None,
        active_transfer: None,
        mirror_children: Vec::new(),
        wireless_mirror_profile,
        force_mdns_refresh: false,
        seq: 0,
    }));

    // headless 自举：已有缓存登录态与证书时直接启用 Lyra，不依赖 Electron IPC 注入。
    {
        let dir = state.lock().unwrap().data_dir.clone();
        let ready = dir.join("lv2-cert.pem").exists()
            && dir.join("device-cert.pem").exists()
            && dir.join("device.json").exists();
        if ready {
            match account::read_session(&dir.join("session.json")) {
                Ok(sess) => {
                    let mut g = state.lock().unwrap();
                    g.logged_in = true;
                    g.user_id = Some(sess.user_id.clone());
                    g.session = Some(sess);
                    g.certs_ready = true;
                    eprintln!("[Continuity] headless bootstrap: cached session loaded");
                }
                Err(err) => eprintln!("[Continuity] headless bootstrap failed: {err:#}"),
            }
        }
    }


    start_supervisor(state.clone(), tx.clone(), stop.clone());

    let mut len_buf = [0u8; 4];
    while !stop.load(Ordering::Relaxed) {
        if reader.read_exact(&mut len_buf).is_err() {
            break;
        }
        let len = u32::from_be_bytes(len_buf) as usize;
        if len == 0 || len > 16 * 1024 * 1024 {
            eprintln!("[Continuity] Invalid JSON-RPC frame size {len}");
            break;
        }
        let mut body = vec![0u8; len];
        if reader.read_exact(&mut body).is_err() {
            break;
        }
        let Ok(msg) = serde_json::from_slice::<Value>(&body) else {
            continue;
        };
        if let (Some(id), Some(method)) = (msg.get("id").cloned(), msg.get("method").and_then(Value::as_str)) {
            let params = msg.get("params").cloned().unwrap_or_else(|| json!({}));
            match handle_rpc(method, &params, &state, &tx) {
                Ok(result) => send_frame(
                    &tx,
                    &json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "result": result
                    }),
                ),
                Err((code, message)) => send_frame(
                    &tx,
                    &json!({
                        "jsonrpc": "2.0",
                        "id": id,
                        "error": { "code": code, "message": message }
                    }),
                ),
            }
        }
    }

    if std::env::var_os("HC_HEADLESS").is_some() {
        // 无界面模式：控制端断开不影响接收守护进程，继续常驻。
        eprintln!("[Continuity] Control client disconnected, staying alive (headless).");
        loop { std::thread::sleep(Duration::from_secs(3600)); }
    }
    stop.store(true, Ordering::Relaxed);
    eprintln!("[Continuity] Disconnected from Electron socket, exiting.");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_download_dir_does_not_append_hyperconnect() {
        let p = default_download_dir();
        assert_ne!(
            p.file_name().and_then(|n| n.to_str()),
            Some("HyperConnect"),
            "接收目录不应再追加 HyperConnect 子目录"
        );
    }

    #[test]
    fn device_list_marks_interconnect_eligible_and_respects_selected() {
        let addr1: SocketAddr = "192.168.1.2:45537".parse().unwrap();
        let addr2: SocketAddr = "192.168.1.3:45537".parse().unwrap();
        let mut devices = HashMap::new();
        devices.insert(
            addr1,
            DeviceEntry {
                id: "dev-a".into(),
                name: "Alpha".into(),
                device_type: "phone".into(),
                addr: addr1,
                online: true,
                same_account: true,
            account_uid: None,
                can_share: true,
                model_name: "Alpha".into(),
            },
        );
        devices.insert(
            addr2,
            DeviceEntry {
                id: "dev-b".into(),
                name: "Beta".into(),
                device_type: "phone".into(),
                addr: addr2,
                online: true,
                same_account: true,
            account_uid: None,
                can_share: true,
                model_name: "Beta".into(),
            },
        );
        let state = RuntimeState {
            accounts: std::collections::BTreeMap::new(),
            data_dir: PathBuf::from("/tmp/hc-test-data"),
            download_dir: PathBuf::from("/tmp/hc-test-dl"),
            receive_dirs: Arc::new(RwLock::new(HashMap::new())),
            privacy_agreed: true,
            logged_in: true,
            user_id: Some("123".into()),
            c_user_id: None,
            pass_token: None,
            nick_name: None,
            session: None,
            certs_ready: true,
            certs_error: None,
            mitalk_id: None,
            republish_sessions: false,
            discovered: HashMap::new(),
            cached_endpoints: Vec::new(),
            manual_probe_ips: Vec::new(),
            adb_endpoints: Default::default(),
            adb_any_ready: false,
            adb_ready_ips: vec!["192.168.1.3".parse().unwrap()],
            devices,
            selected_device_id: Some("dev-b".into()),
            active_transfer: None,
            mirror_children: Vec::new(),
            wireless_mirror_profile: Default::default(),
            force_mdns_refresh: false,
            seq: 0,
        };
        let list = state.device_list_json();
        assert_eq!(list.len(), 2);
        assert_eq!(list[0]["id"], "dev-a");
        assert_eq!(list[0]["selected"], false);
        assert_eq!(list[0]["adbReady"], false);
        assert_eq!(list[0]["interconnectEligible"], true);
        assert_eq!(list[0]["capabilities"]["clipboard"], true);
        assert_eq!(list[1]["id"], "dev-b");
        assert_eq!(list[1]["selected"], true);
        assert_eq!(list[1]["adbReady"], true);
    }

    #[test]
    fn fallback_endpoints_prioritizes_adb_ip_with_cached_port() {
        let cached = vec![CachedEndpoint {
            addr: "192.168.1.2:45537".parse().unwrap(),
            device_id_hex: "501b74b8".into(),
            device_type: 1,
            model: Some("Noah的REDMI K90 Ultra".into()),
        }];
        let peer_ips = vec!["192.168.1.8".parse::<IpAddr>().unwrap()];
        let eps = fallback_endpoints_from_cache(&cached, &peer_ips);
        assert_eq!(eps.len(), 2);
        assert_eq!(eps[0].addr, "192.168.1.8:45537".parse::<SocketAddr>().unwrap());
        assert_eq!(eps[1].addr, "192.168.1.2:45537".parse::<SocketAddr>().unwrap());
        assert_eq!(eps[0].model.as_deref(), Some("Noah的REDMI K90 Ultra"));
    }

    #[test]
    fn saves_and_loads_wireless_mirror_profile() {
        let dir = std::env::temp_dir().join(format!("hc-wp-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        assert_eq!(
            load_wireless_profile(&dir),
            mi_continuity_linux::scrcpy::WirelessMirrorProfile::Quality
        );
        save_wireless_profile(
            &dir,
            mi_continuity_linux::scrcpy::WirelessMirrorProfile::Smooth,
        );
        assert_eq!(
            load_wireless_profile(&dir),
            mi_continuity_linux::scrcpy::WirelessMirrorProfile::Smooth
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
}
