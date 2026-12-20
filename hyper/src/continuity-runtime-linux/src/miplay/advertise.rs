//! mDNS/DNS-SD *responder* for the clean-room MiPlay receiver.
//!
//! Protocol facts are taken exclusively from the real capture preserved in
//! `tests/fixtures/mdns-announce-20261217.pcap` (LINUX_SLL2, linktype 276).
//! This module deliberately does not touch `src/mdns.rs` (browser), which only
//! sends queries; a phone cannot discover us until somebody answers.
//!
//! Two services are announced per round:
//!   * `_lyra-mdns._udp.local`  -> PTR/SRV/TXT/A, A = our real LAN IPv4
//!   * `_mi-connect._udp.local` -> PTR/SRV/TXT/A, A = 0.0.0.0 (as captured)
//!
//! DNS name compression is intentionally not used: names are repeated in
//! full.  This is legal DNS and keeps both packets well below 1500 bytes.

use anyhow::{Context, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::json;
use std::{
    io,
    net::{Ipv4Addr, SocketAddr, SocketAddrV4, UdpSocket},
    os::fd::FromRawFd,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

const MDNS_ADDR: Ipv4Addr = Ipv4Addr::new(224, 0, 0, 251);
pub const MDNS_PORT: u16 = 5353;
const TTL: u32 = 120;
const CLASS_IN: u16 = 1;
const TYPE_A: u16 = 1;
const TYPE_PTR: u16 = 12;
const TYPE_TXT: u16 = 16;
const TYPE_SRV: u16 = 33;
const LYRA_SERVICE: &str = "_lyra-mdns._udp.local";
const MI_CONNECT_SERVICE: &str = "_mi-connect._udp.local";
const REANNOUNCE: Duration = Duration::from_secs(60);

/// `AppData` tag 10 (connection) from the reference capture: `01 c1 70`
/// => KCP port 0xc170 = 49520.  Semantics were not verified beyond the parse
/// rules in `src/advertisement.rs`; see the task report.
const CAPTURED_KCP_PORT: u16 = 0xc170;

fn encode_name(name: &str) -> anyhow::Result<Vec<u8>> {
    let mut out = Vec::new();
    for label in name.split('.') {
        ensure!(!label.is_empty(), "empty DNS label in {name:?}");
        ensure!(label.len() <= 63, "DNS label too long in {name:?}");
        out.push(label.len() as u8);
        out.extend_from_slice(label.as_bytes());
    }
    out.push(0);
    Ok(out)
}

/// Minimal name reader for incoming *queries*.  Supports compression pointers
/// (the browser's packets do not use them, but phones/other responders might).
fn read_name(buf: &[u8], mut off: usize) -> Option<(String, usize)> {
    let mut labels = Vec::new();
    let mut jumped = false;
    let mut end = off;
    for _ in 0..64 {
        let len = *buf.get(off)? as usize;
        if len == 0 {
            off += 1;
            if !jumped {
                end = off;
            }
            break;
        }
        if len & 0xc0 == 0xc0 {
            let ptr = (((len & 0x3f) as usize) << 8) | (*buf.get(off + 1)? as usize);
            if !jumped {
                end = off + 2;
            }
            off = ptr;
            jumped = true;
        } else {
            off += 1;
            let bytes = buf.get(off..off + len)?;
            labels.push(String::from_utf8_lossy(bytes).into_owned());
            off += len;
        }
    }
    Some((labels.join("."), end))
}

fn push_record(pkt: &mut Vec<u8>, owner: &str, rtype: u16, rdata: &[u8]) -> anyhow::Result<()> {
    pkt.extend(encode_name(owner)?);
    pkt.extend(rtype.to_be_bytes());
    pkt.extend(CLASS_IN.to_be_bytes());
    pkt.extend(TTL.to_be_bytes());
    let len = u16::try_from(rdata.len()).context("DNS RDATA too long")?;
    pkt.extend(len.to_be_bytes());
    pkt.extend_from_slice(rdata);
    Ok(())
}

fn push_txt(pkt: &mut Vec<u8>, owner: &str, entries: &[String]) -> anyhow::Result<()> {
    let mut rdata = Vec::new();
    for entry in entries {
        let bytes = entry.as_bytes();
        ensure!(bytes.len() <= 255, "TXT string too long: {entry:?}");
        rdata.push(bytes.len() as u8);
        rdata.extend_from_slice(bytes);
    }
    push_record(pkt, owner, TYPE_TXT, &rdata)
}

/// Build the 30-byte Xiaomi `AppData` blob from an 8-hex-digit Lyra instance
/// id, following exactly the layout documented in the task brief.
pub fn build_app_data(lyra_instance: &str, name: &str) -> anyhow::Result<Vec<u8>> {
    let hex = lyra_instance.trim();
    ensure!(
        hex.len() == 8 && hex.bytes().all(|b| b.is_ascii_hexdigit()),
        "--lyra-instance-id must be exactly 8 hex digits, got {lyra_instance:?}"
    );
    let device_id = (0..8)
        .step_by(2)
        .map(|i| u8::from_str_radix(&hex[i..i + 2], 16))
        .collect::<Result<Vec<_>, _>>()?;
    let mut data = vec![
        0x00, 0x11, // flags
        0x14, // device_type
    ];
    data.extend_from_slice(&device_id); // bytes 3..7
    data.extend_from_slice(&[0x35, 0x78]); // flags&1: two skipped bytes
    data.extend_from_slice(&[0x00, 0x05, 0x19, 0x04, 0x13, 0x00, 0x03]); // tag 0
    data.extend_from_slice(&[
        0x0a, 0x03, 0x01, // tag 10 (connection), f=1
        (CAPTURED_KCP_PORT >> 8) as u8,
        CAPTURED_KCP_PORT as u8,
    ]);
    data.extend_from_slice(&[0x01, 0x01, 0x20]); // tag 1
    data.extend_from_slice(&[0x23, 0x00]); // tag 0x23, empty
    data.extend_from_slice(&[0x23, 0x02, 0x26, 0x00]); // tag 0x23, len 2
    // tag 2 = model（手机列表里显示的名字就是它；之前没写所以是空白）
    let mut shown = name.trim().as_bytes().to_vec();
    while shown.len() > 63 {
        shown.pop();
        while std::str::from_utf8(&shown).is_err() {
            shown.pop();
        }
    }
    if !shown.is_empty() {
        // 注意：这里的 TLV 是「kind 字节 + len 字节」，kind 不带 protobuf wire-type 位。
        // 写成 0x12（tag2|wire2）手机就解析不到，名字依旧是空白。
        data.push(0x02); // tag 2 (model)
        data.push(shown.len() as u8);
        data.extend_from_slice(&shown);
    }
    Ok(data)
}

/// `_lyra-mdns._udp.local` response: 4 answers, full (uncompressed) names.
pub fn build_lyra_announce(ipv4: Ipv4Addr, lyra_instance: &str, name: &str) -> anyhow::Result<Vec<u8>> {
    let inst = lyra_instance.trim().to_ascii_uppercase();
    let _ = build_app_data(&inst, name)?; // validate the hex up front
    let instance_fqdn = format!("{inst}.{LYRA_SERVICE}");
    let host = format!("{inst}.local");

    let mut pkt = vec![0, 0, 0x84, 0x00, 0, 0, 0, 4, 0, 0, 0, 0];
    push_record(&mut pkt, LYRA_SERVICE, TYPE_PTR, &encode_name(&instance_fqdn)?)?;

    let mut srv = vec![0u8, 0, 0, 0]; // priority, weight
    srv.extend_from_slice(&MDNS_PORT.to_be_bytes());
    srv.extend(encode_name(&host)?);
    push_record(&mut pkt, &instance_fqdn, TYPE_SRV, &srv)?;

    let app_data = build_app_data(&inst, name)?;
    let txt = vec![
        format!("AppData={}", STANDARD.encode(&app_data)),
        "MediumType=256".to_owned(),
    ];
    push_txt(&mut pkt, &instance_fqdn, &txt)?;

    push_record(&mut pkt, &host, TYPE_A, &ipv4.octets())?;
    ensure!(pkt.len() <= 1500, "mDNS packet too large: {}", pkt.len());
    Ok(pkt)
}

/// `_mi-connect._udp.local` response: 1 answer + 3 additional records, same
/// section layout as the reference capture.  All names are spelled out in
/// full instead of using the capture's compression pointers.
pub fn build_mi_connect_announce(
    name: &str,
    id_hash: &str,
    dev: &str,
    ipv4: Ipv4Addr,
) -> anyhow::Result<Vec<u8>> {
    let name = name.trim();
    let id_hash = id_hash.trim();
    ensure!(!name.is_empty() && name.len() <= 32, "invalid service name");
    ensure!(
        !id_hash.is_empty()
            && id_hash.len() <= 16
            && id_hash
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'/' | b'=')),
        "invalid id hash {id_hash:?}"
    );
    let instance = format!("{name}({id_hash})");
    let instance_fqdn = format!("{instance}.{MI_CONNECT_SERVICE}");
    let host = format!("{instance}.local");

    let mut pkt = vec![0, 0, 0x84, 0x00, 0, 0, 0, 1, 0, 0, 0, 3];
    push_record(
        &mut pkt,
        MI_CONNECT_SERVICE,
        TYPE_PTR,
        &encode_name(&instance_fqdn)?,
    )?;

    let mut srv = vec![0u8, 0, 0, 0];
    srv.extend_from_slice(&56666u16.to_be_bytes()); // captured port
    srv.extend(encode_name(&host)?);
    push_record(&mut pkt, &instance_fqdn, TYPE_SRV, &srv)?;

    let txt = vec![
        "version=196608".to_owned(),
        "apps=[5]".to_owned(),
        "flags=CgE=".to_owned(),
        format!("name={name}"),
        format!("idHash={id_hash}"),
        format!("dev={dev}"),
        "sec=2".to_owned(),
        "appsData=gQAEBIMiww==".to_owned(),
    ];
    push_txt(&mut pkt, &instance_fqdn, &txt)?;

    push_record(&mut pkt, &host, TYPE_A, &ipv4.octets())?;
    ensure!(pkt.len() <= 1500, "mDNS packet too large: {}", pkt.len());
    Ok(pkt)
}

/// Owns the UDP socket and the identity we advertise.
pub struct Advertiser {
    socket: UdpSocket,
    ipv4: Ipv4Addr,
    lyra_instance: String,
    name: String,
    id_hash: String,
    dev: String,
    round: u64,
    last_bytes: usize,
    pending_query: Option<(SocketAddr, String)>,
    /// IPv6 组播 socket。手机的 mDNS 查询大量走 IPv6（ff02::fb），只应答
    /// IPv4 查询时那些 QU 查询全部石沉大海，表现就是"设备列表里时有时无"。
    v6: Option<UdpSocket>,
    /// v6 绑定失败时的原因，随 `advertise_listening` 一起报出来
    v6_note: Option<String>,
}

impl Advertiser {
    /// Bind `0.0.0.0:5353` with `SO_REUSEPORT` so the original bridge (if still
    /// running) can coexist, join `224.0.0.251` on `ipv4`, and pin multicast
    /// egress to that interface.
    pub fn bind(
        ipv4: Ipv4Addr,
        lyra_instance: &str,
        name: &str,
        id_hash: &str,
        dev: &str,
        iface: &str,
    ) -> anyhow::Result<Self> {
        ensure!(
            !ipv4.is_unspecified() && !ipv4.is_broadcast() && !ipv4.is_multicast(),
            "invalid advertise IP {ipv4}"
        );
        let _ = build_app_data(lyra_instance, name)?;
        let socket = bind_mdns_socket(ipv4)?;
        socket.set_nonblocking(true).ok();
        let (v6, v6_note) = match bind_mdns_socket_v6(iface) {
            Ok(sock) => {
                sock.set_nonblocking(true).ok();
                (Some(sock), None)
            }
            Err(e) => (None, Some(e.to_string())),
        };
        Ok(Self {
            v6,
            v6_note,
            socket,
            ipv4,
            lyra_instance: lyra_instance.trim().to_ascii_uppercase(),
            name: name.trim().to_owned(),
            id_hash: id_hash.trim().to_owned(),
            dev: dev.trim().to_owned(),
            round: 0,
            last_bytes: 0,
            pending_query: None,
        })
    }

    /// Send one full round: both services to `224.0.0.251:5353`.
    pub fn announce(&mut self) -> anyhow::Result<()> {
        // 账号范围设为「关闭」时不广播 lyra（互传）服务，但保留 mi-connect（MiPlay 接收）。
        let lyra_on = crate::handshake::account_scope() != crate::handshake::SCOPE_OFF;
        let lyra = build_lyra_announce(self.ipv4, &self.lyra_instance, &self.name)?;
        let mi = build_mi_connect_announce(&self.name, &self.id_hash, &self.dev, self.ipv4)?;
        let dest = SocketAddrV4::new(MDNS_ADDR, MDNS_PORT);
        if lyra_on {
            self.socket.send_to(&lyra, dest).context("send lyra announce")?;
        }
        self.socket.send_to(&mi, dest).context("send mi-connect announce")?;
        self.round += 1;
        self.last_bytes = if lyra_on { lyra.len() + mi.len() } else { mi.len() };
        Ok(())
    }

    /// Bytes sent by the most recent [`Self::announce`] call (both packets).
    pub fn last_announce_bytes(&self) -> usize {
        self.last_bytes
    }

    /// Answer a query directly to its sender.  Unicast responses are legal
    /// mDNS when the query came from a unicast socket; a phone may also just
    /// listen to our periodic multicast announcements.
    pub fn handle_query(&mut self, from: SocketAddr, dns: &[u8]) {
        self.handle_query_via(from, dns, false)
    }

    /// 与 [`Self::handle_query`] 相同，但可以指定从 IPv6 socket 回包
    /// （查询来自 ff02::fb 时必须原路回，否则对端收不到）。
    pub fn handle_query_via(&mut self, from: SocketAddr, dns: &[u8], via_v6: bool) {
        if dns.len() < 12 {
            return;
        }
        let qd = u16::from_be_bytes([dns[4], dns[5]]) as usize;
        if qd == 0 || qd > 64 {
            return; // announcements and malformed packets are not queries
        }
        let mut off = 12;
        let mut matched: Vec<String> = Vec::new();
        for _ in 0..qd {
            let Some((name, next)) = read_name(dns, off) else {
                return;
            };
            if next + 4 > dns.len() {
                return;
            }
            off = next + 4;
            let lower = name.to_ascii_lowercase();
            let service = if lower.ends_with(LYRA_SERVICE) {
                Some("lyra")
            } else if lower.ends_with(MI_CONNECT_SERVICE) {
                Some("mi-connect")
            } else {
                None
            };
            if let Some(label) = service {
                if label == "lyra"
                    && crate::handshake::account_scope() == crate::handshake::SCOPE_OFF
                {
                    continue;
                }
                let packet = if label == "lyra" {
                    build_lyra_announce(self.ipv4, &self.lyra_instance, &self.name)
                } else {
                    build_mi_connect_announce(&self.name, &self.id_hash, &self.dev, self.ipv4)
                };
                if let Ok(packet) = packet {
                    let sent = if via_v6 {
                        self.v6
                            .as_ref()
                            .map(|sock| sock.send_to(&packet, from).is_ok())
                            .unwrap_or(false)
                    } else {
                        self.socket.send_to(&packet, from).is_ok()
                    };
                    if sent && !matched.contains(&label.to_owned()) {
                        matched.push(label.to_owned());
                    }
                }
            }
        }
        if !matched.is_empty() {
            self.pending_query = Some((from, matched.join(",")));
        }
    }

    /// Announce once, then answer queries and re-announce every 60 seconds
    /// until `shutdown` is set.  All notable transitions are reported through
    /// `on_event` as `(event_name, json_fields)`.
    pub fn serve(
        &mut self,
        shutdown: Arc<AtomicBool>,
        mut on_event: impl FnMut(&str, serde_json::Value),
    ) -> anyhow::Result<()> {
        on_event(
            "advertise_listening",
            json!({
                "ipv4": self.ipv4.to_string(),
                "lyra_instance": self.lyra_instance,
                "v6": self.v6.is_some(),
                "v6_note": self.v6_note,
            }),
        );
        self.announce()?;
        on_event(
            "advertise_announce",
            json!({"round": self.round, "bytes": self.last_bytes}),
        );
        let mut next_announce = Instant::now() + REANNOUNCE;
        let mut buf = [0u8; 4096];
        while !shutdown.load(Ordering::Relaxed) {
            // IPv6 查询（ff02::fb）同样要应答，否则手机的 mDNS 走 IPv6 时
            // 就看不到我们。两个 socket 都设成非阻塞，轮询后短睡。
            let mut saw_v6 = false;
            if let Some(sock) = self.v6.as_ref() {
                match sock.recv_from(&mut buf) {
                    Ok((n, from)) => {
                        saw_v6 = true;
                        self.handle_query_via(from, &buf[..n], true);
                    }
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => {}
                    Err(_) => {}
                }
            }
            match self.socket.recv_from(&mut buf) {
                Ok((n, from)) => {
                    self.handle_query(from, &buf[..n]);
                    saw_v6 = true;
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock || e.kind() == io::ErrorKind::TimedOut => {}
                Err(e) => {
                    on_event("advertise_error", json!({"error": e.to_string()}));
                    break;
                }
            }
            if let Some((peer, service)) = self.pending_query.take() {
                on_event(
                    "advertise_query",
                    json!({"from": peer.to_string(), "service": service, "v6": !peer.is_ipv4()}),
                );
            } else if !saw_v6 {
                std::thread::sleep(Duration::from_millis(10));
            }
            if Instant::now() >= next_announce {
                if let Err(e) = self.announce() {
                    on_event("advertise_error", json!({"error": e.to_string()}));
                    break;
                }
                on_event(
                    "advertise_announce",
                    json!({"round": self.round, "bytes": self.last_bytes}),
                );
                next_announce = Instant::now() + REANNOUNCE;
            }
        }
        Ok(())
    }
}

fn bind_mdns_socket(ipv4: Ipv4Addr) -> anyhow::Result<UdpSocket> {
    unsafe {
        let fd = libc::socket(libc::AF_INET, libc::SOCK_DGRAM | libc::SOCK_CLOEXEC, 0);
        if fd < 0 {
            return Err(io::Error::last_os_error().into());
        }
        let one: libc::c_int = 1;
        // 只开 SO_REUSEADDR：本机还有 avahi/core 等多个进程占 5353，
        // 一旦用 SO_REUSEPORT，内核按四元组哈希把组播查询只投给其中一个 socket，
        // 我们收不到手机的查询就永远应答不了（现象：列表里看不到设备）。
        for opt in [libc::SO_REUSEADDR] {
            if libc::setsockopt(
                fd,
                libc::SOL_SOCKET,
                opt,
                (&one as *const libc::c_int).cast(),
                std::mem::size_of::<libc::c_int>() as libc::socklen_t,
            ) != 0
            {
                let err = io::Error::last_os_error();
                libc::close(fd);
                return Err(err.into());
            }
        }
        let addr = libc::sockaddr_in {
            sin_family: libc::AF_INET as libc::sa_family_t,
            sin_port: MDNS_PORT.to_be(),
            sin_addr: libc::in_addr { s_addr: 0 },
            sin_zero: [0; 8],
        };
        if libc::bind(
            fd,
            (&addr as *const libc::sockaddr_in).cast(),
            std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
        ) != 0
        {
            let err = io::Error::last_os_error();
            libc::close(fd);
            return Err(err.into());
        }
        let multi = libc::in_addr {
            s_addr: u32::from(MDNS_ADDR).to_be(),
        };
        let iface = libc::in_addr {
            s_addr: u32::from(ipv4).to_be(),
        };
        let mreq = libc::ip_mreq {
            imr_multiaddr: multi,
            imr_interface: iface,
        };
        let set = |level: libc::c_int, opt: libc::c_int, ptr: *const libc::c_void, len: libc::socklen_t| -> io::Result<()> {
            if libc::setsockopt(fd, level, opt, ptr, len) != 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        };
        let result = (|| -> io::Result<()> {
            set(
                libc::IPPROTO_IP,
                libc::IP_ADD_MEMBERSHIP,
                (&mreq as *const libc::ip_mreq).cast(),
                std::mem::size_of::<libc::ip_mreq>() as libc::socklen_t,
            )?;
            let ttl: libc::c_int = 255;
            set(
                libc::IPPROTO_IP,
                libc::IP_MULTICAST_TTL,
                (&ttl as *const libc::c_int).cast(),
                std::mem::size_of::<libc::c_int>() as libc::socklen_t,
            )?;
            set(
                libc::IPPROTO_IP,
                libc::IP_MULTICAST_IF,
                (&iface as *const libc::in_addr).cast(),
                std::mem::size_of::<libc::in_addr>() as libc::socklen_t,
            )?;
            Ok(())
        })();
        if let Err(err) = result {
            libc::close(fd);
            return Err(err.into());
        }
        let socket = UdpSocket::from_raw_fd(fd);
        socket
            .set_read_timeout(Some(Duration::from_millis(300)))
            .context("set read timeout")?;
        Ok(socket)
    }
}

/// 绑定 `[::]:5353` 并加入 ff02::fb 组播组。
///
/// 与 IPv4 socket 一样只开 SO_REUSEADDR（不能用 SO_REUSEPORT，否则内核会
/// 按四元组把组播查询哈希给别的进程）。失败时上层会退化成只应答 IPv4。
fn bind_mdns_socket_v6(iface: &str) -> anyhow::Result<UdpSocket> {
    use std::ffi::CString;
    let name = CString::new(iface.trim())?;
    let index = unsafe { libc::if_nametoindex(name.as_ptr()) };
    ensure!(index != 0, "unknown interface {iface}");
    unsafe {
        let fd = libc::socket(libc::AF_INET6, libc::SOCK_DGRAM | libc::SOCK_CLOEXEC, 0);
        if fd < 0 {
            return Err(io::Error::last_os_error().into());
        }
        let one: libc::c_int = 1;
        let set = |level: libc::c_int, opt: libc::c_int, ptr: *const libc::c_void, len: libc::socklen_t| -> io::Result<()> {
            if libc::setsockopt(fd, level, opt, ptr, len) != 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        };
        let result = (|| -> io::Result<()> {
            set(
                libc::SOL_SOCKET,
                libc::SO_REUSEADDR,
                (&one as *const libc::c_int).cast(),
                std::mem::size_of::<libc::c_int>() as libc::socklen_t,
            )?;
            // 只处理 IPv6，避免与 IPv4 socket 抢同一个端口上的 IPv4 流量
            set(
                libc::IPPROTO_IPV6,
                libc::IPV6_V6ONLY,
                (&one as *const libc::c_int).cast(),
                std::mem::size_of::<libc::c_int>() as libc::socklen_t,
            )?;
            let addr = libc::sockaddr_in6 {
                sin6_family: libc::AF_INET6 as libc::sa_family_t,
                sin6_port: MDNS_PORT.to_be(),
                sin6_flowinfo: 0,
                sin6_addr: libc::in6_addr { s6_addr: [0; 16] },
                sin6_scope_id: 0,
            };
            if libc::bind(
                fd,
                (&addr as *const libc::sockaddr_in6).cast(),
                std::mem::size_of::<libc::sockaddr_in6>() as libc::socklen_t,
            ) != 0
            {
                return Err(io::Error::last_os_error());
            }
            // ff02::1 = 链路本地所有节点；ff02::fb = mDNS
            let mut group = [0u8; 16];
            group[0] = 0xff;
            group[1] = 0x02;
            group[15] = 0xfb;
            let mreq = libc::ipv6_mreq {
                ipv6mr_multiaddr: libc::in6_addr { s6_addr: group },
                ipv6mr_interface: index,
            };
            set(
                libc::IPPROTO_IPV6,
                libc::IPV6_ADD_MEMBERSHIP,
                (&mreq as *const libc::ipv6_mreq).cast(),
                std::mem::size_of::<libc::ipv6_mreq>() as libc::socklen_t,
            )?;
            let hops: libc::c_int = 255;
            set(
                libc::IPPROTO_IPV6,
                libc::IPV6_MULTICAST_HOPS,
                (&hops as *const libc::c_int).cast(),
                std::mem::size_of::<libc::c_int>() as libc::socklen_t,
            )?;
            set(
                libc::IPPROTO_IPV6,
                libc::IPV6_MULTICAST_IF,
                (&index as *const libc::c_uint).cast(),
                std::mem::size_of::<libc::c_uint>() as libc::socklen_t,
            )?;
            Ok(())
        })();
        if let Err(err) = result {
            libc::close(fd);
            return Err(err.into());
        }
        Ok(UdpSocket::from_raw_fd(fd))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn app_data_uses_instance_hex_as_device_id() {
        let data = build_app_data("deadbeef", "MePro").unwrap();
        assert_eq!(data.len(), 30);
        assert_eq!(&data[3..7], &[0xde, 0xad, 0xbe, 0xef]);
        assert!(build_app_data("xyz", "MePro").is_err());
    }
}
