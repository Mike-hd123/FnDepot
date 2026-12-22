//! Pure-Linux UDP multicast DNS discovery for `_lyra-mdns._udp.local`.
use crate::advertisement::Advertisement;
use base64::{Engine, engine::general_purpose::STANDARD};
use std::{
    collections::HashMap,
    net::{IpAddr, Ipv4Addr, SocketAddr, SocketAddrV4, UdpSocket},
    os::fd::AsRawFd,
    time::{Duration, Instant},
};

const MDNS_ADDR: Ipv4Addr = Ipv4Addr::new(224, 0, 0, 251);
const MDNS_PORT: u16 = 5353;

#[derive(Clone, Debug)]
pub struct DiscoveredEndpoint {
    pub addr: SocketAddr,
    pub device_id_hex: String,
    pub device_type: u8,
    pub model: Option<String>,
    pub last_seen: Instant,
}

#[derive(Clone, Debug, Default)]
pub struct AdbServiceEndpoints {
    pub connect: Vec<SocketAddr>,
    pub pairing: Vec<SocketAddr>,
}

pub fn is_usable_lan_ipv4(ip: Ipv4Addr) -> bool {
    let o = ip.octets();
    // Exclude loopback, link-local (169.254.0.0/16), and benchmark/proxy TUN ranges (198.18.0.0/15)
    !ip.is_loopback()
        && !ip.is_unspecified()
        && !(o[0] == 169 && o[1] == 254)
        && !(o[0] == 198 && (o[1] & 0xfe) == 18)
}

pub fn local_ipv4_interfaces() -> Vec<Ipv4Addr> {
    let mut out = Vec::new();
    unsafe {
        let mut ifaddrs: *mut libc::ifaddrs = std::ptr::null_mut();
        if libc::getifaddrs(&mut ifaddrs) != 0 {
            return out;
        }
        let mut cur = ifaddrs;
        while !cur.is_null() {
            let ifa = &*cur;
            let flags = ifa.ifa_flags as i32;
            let up = (flags & libc::IFF_UP) != 0;
            let loopback = (flags & libc::IFF_LOOPBACK) != 0;
            let point_to_point = (flags & libc::IFF_POINTOPOINT) != 0;
            let multicast = (flags & libc::IFF_MULTICAST) != 0;
            if up && !loopback && !point_to_point && multicast && !ifa.ifa_addr.is_null() {
                if (*ifa.ifa_addr).sa_family as i32 == libc::AF_INET {
                    let sin = &*(ifa.ifa_addr as *const libc::sockaddr_in);
                    let ip = Ipv4Addr::from(u32::from_be(sin.sin_addr.s_addr));
                    if is_usable_lan_ipv4(ip) && !out.contains(&ip) {
                        out.push(ip);
                    }
                }
            }
            cur = ifa.ifa_next;
        }
        libc::freeifaddrs(ifaddrs);
    }
    out
}

pub fn is_local_address(addr: SocketAddr) -> bool {
    let ip = addr.ip();
    if ip.is_loopback() || ip.is_unspecified() {
        return true;
    }
    if let std::net::IpAddr::V4(v4) = ip {
        return local_ipv4_interfaces().contains(&v4);
    }
    false
}

fn encode_dns_name(name: &str) -> Vec<u8> {
    let mut out = Vec::new();
    for part in name.split('.') {
        if !part.is_empty() {
            out.push(part.len() as u8);
            out.extend_from_slice(part.as_bytes());
        }
    }
    out.push(0);
    out
}

fn read_dns_name(buf: &[u8], mut off: usize) -> Option<(String, usize)> {
    let mut labels = Vec::new();
    let mut jumped = false;
    let mut return_off = off;
    let mut hops = 0;
    while off < buf.len() {
        hops += 1;
        if hops > 64 {
            return None;
        }
        let len = buf[off];
        if len == 0 {
            off += 1;
            break;
        }
        if (len & 0xc0) == 0xc0 {
            if off + 1 >= buf.len() {
                return None;
            }
            let ptr = (((len & 0x3f) as usize) << 8) | (buf[off + 1] as usize);
            if !jumped {
                return_off = off + 2;
            }
            off = ptr;
            jumped = true;
        } else {
            off += 1;
            if off + (len as usize) > buf.len() {
                return None;
            }
            labels.push(String::from_utf8_lossy(&buf[off..off + (len as usize)]).into_owned());
            off += len as usize;
        }
    }
    Some((labels.join("."), if jumped { return_off } else { off }))
}

pub struct MdnsBrowser {
    socket: UdpSocket,
    ifaces: Vec<Ipv4Addr>,
    unicast_peers: Vec<IpAddr>,
    endpoints: HashMap<String, DiscoveredEndpoint>,
    adb_connect: HashMap<String, (SocketAddr, Instant)>,
    adb_pairing: HashMap<String, (SocketAddr, Instant)>,
    last_query: Instant,
}

fn bind_mdns_socket() -> anyhow::Result<UdpSocket> {
    use std::os::fd::FromRawFd;
    unsafe {
        let fd = libc::socket(libc::AF_INET, libc::SOCK_DGRAM | libc::SOCK_NONBLOCK | libc::SOCK_CLOEXEC, 0);
        if fd < 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        let one: libc::c_int = 1;
        libc::setsockopt(
            fd,
            libc::SOL_SOCKET,
            libc::SO_REUSEADDR,
            (&one as *const libc::c_int).cast(),
            std::mem::size_of::<libc::c_int>() as libc::socklen_t,
        );
        // 不要设 SO_REUSEPORT：本机 5353 上已经有 avahi / Home Assistant /
        // 澎湃备份广播器 / 飞牛影视音乐等多个进程。内核会把 SO_REUSEPORT
        // 组内的多播包按哈希只投给其中一个 socket，本进程常常一个都收不到，
        // 于是 _lyra-mdns 自发现 8 秒超时、bridge 直接退出（手机搜不到妙播）。
        // 只用 SO_REUSEADDR 时 Linux 会把多播包投递给所有绑定者，自己发的
        // 查询和应答都能收回来。单播 QU 应答有被别的 socket 抢走的风险，
        // 但妙播发现走的是多播 QM，够用。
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
            // Fallback to ephemeral port if 5353 bind is disallowed
            let addr_ephem = libc::sockaddr_in {
                sin_family: libc::AF_INET as libc::sa_family_t,
                sin_port: 0,
                sin_addr: libc::in_addr { s_addr: 0 },
                sin_zero: [0; 8],
            };
            if libc::bind(
                fd,
                (&addr_ephem as *const libc::sockaddr_in).cast(),
                std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
            ) != 0
            {
                let err = std::io::Error::last_os_error();
                libc::close(fd);
                return Err(err.into());
            }
        }
        Ok(UdpSocket::from_raw_fd(fd))
    }
}

fn build_ptr_query(service: &str, unicast_response: bool) -> Vec<u8> {
    let mut pkt = vec![0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0];
    pkt.extend(encode_dns_name(service));
    let qclass: u16 = if unicast_response { 0x8001 } else { 0x0001 };
    pkt.extend([0x00, 0x0c]); // PTR
    pkt.extend(qclass.to_be_bytes());
    pkt
}

impl MdnsBrowser {
    pub fn new() -> anyhow::Result<Self> {
        let socket = bind_mdns_socket()?;
        let ifaces = local_ipv4_interfaces();
        eprintln!("[mDNS] Bound socket {:?}, interfaces: {:?}", socket.local_addr(), ifaces);
        for ip in &ifaces {
            if let Err(e) = socket.join_multicast_v4(&MDNS_ADDR, ip) {
                eprintln!("[mDNS] join_multicast_v4({ip}) failed: {e}");
            }
        }
        let mut browser = Self {
            socket,
            ifaces,
            unicast_peers: Vec::new(),
            endpoints: HashMap::new(),
            adb_connect: HashMap::new(),
            adb_pairing: HashMap::new(),
            last_query: Instant::now() - Duration::from_secs(60),
        };
        browser.send_query();
        Ok(browser)
    }

    pub fn set_unicast_peers(&mut self, peers: Vec<IpAddr>) {
        self.unicast_peers = peers;
    }

    pub fn send_query(&mut self) {
        let peers = self.unicast_peers.clone();
        self.send_query_with_unicast(&peers);
    }

    pub fn send_query_with_unicast(&mut self, unicast_ips: &[IpAddr]) {
        self.ifaces = local_ipv4_interfaces();
        for ip in &self.ifaces {
            let _ = self.socket.join_multicast_v4(&MDNS_ADDR, ip);
        }
        // Send separate QDCOUNT=1 packets because Xiaomi's lyra-mdns-core ignores multi-question mDNS queries.
        // Set QU bit (0x8001) on unicast probes so Android mDNS responders answer directly.
        let services = [
            "_lyra-mdns._udp.local",
            "_adb-tls-connect._tcp.local",
            "_adb-tls-pairing._tcp.local",
        ];
        let mcast_packets: Vec<Vec<u8>> = services
            .iter()
            .map(|s| build_ptr_query(s, false))
            .collect();
        let ucast_packets: Vec<Vec<u8>> = services
            .iter()
            .map(|s| build_ptr_query(s, true))
            .collect();
        let dest = SocketAddrV4::new(MDNS_ADDR, MDNS_PORT);
        for ip in &self.ifaces {
            unsafe {
                let addr = libc::in_addr {
                    s_addr: u32::from(*ip).to_be(),
                };
                libc::setsockopt(
                    self.socket.as_raw_fd(),
                    libc::IPPROTO_IP,
                    libc::IP_MULTICAST_IF,
                    (&addr as *const libc::in_addr).cast(),
                    std::mem::size_of::<libc::in_addr>() as libc::socklen_t,
                );
            }
            for pkt in &mcast_packets {
                let _ = self.socket.send_to(pkt, dest);
            }
        }
        let mut probed = Vec::new();
        for &ip in unicast_ips {
            if let IpAddr::V4(v4) = ip {
                let addr = SocketAddr::new(IpAddr::V4(v4), MDNS_PORT);
                if !is_local_address(addr) && !probed.contains(&v4) {
                    probed.push(v4);
                    for pkt in &ucast_packets {
                        let _ = self.socket.send_to(pkt, addr);
                    }
                }
            }
        }
        self.last_query = Instant::now();
    }

    pub fn adb_endpoints(&mut self) -> AdbServiceEndpoints {
        let now = Instant::now();
        self.adb_connect
            .retain(|_, (_, ts)| now.duration_since(*ts) < Duration::from_secs(30));
        self.adb_pairing
            .retain(|_, (_, ts)| now.duration_since(*ts) < Duration::from_secs(30));
        AdbServiceEndpoints {
            connect: self.adb_connect.values().map(|(a, _)| *a).collect(),
            pairing: self.adb_pairing.values().map(|(a, _)| *a).collect(),
        }
    }

    pub fn poll(&mut self) -> Vec<DiscoveredEndpoint> {
        if self.last_query.elapsed() >= Duration::from_secs(4) {
            self.send_query();
        }
        let mut buf = [0u8; 4096];
        for _ in 0..32 {
            match self.socket.recv_from(&mut buf) {
                Ok((n, src)) => {
                    if !is_local_address(src) {
                        self.ingest_packet(&buf[..n], src.ip());
                    }
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                Err(_) => break,
            }
        }
        // Expire entries unseen for > 20s (5 missed 4s poll cycles)
        let now = Instant::now();
        self.endpoints
            .retain(|_, ep| now.duration_since(ep.last_seen) < Duration::from_secs(20));
        self.endpoints.values().cloned().collect()
    }

    fn ingest_packet(&mut self, data: &[u8], src_ip: std::net::IpAddr) {
        if data.len() < 12 {
            return;
        }
        let qd = u16::from_be_bytes([data[4], data[5]]) as usize;
        let an = u16::from_be_bytes([data[6], data[7]]) as usize;
        let ns = u16::from_be_bytes([data[8], data[9]]) as usize;
        let ar = u16::from_be_bytes([data[10], data[11]]) as usize;
        let mut off = 12;
        for _ in 0..qd {
            let Some((_, next)) = read_dns_name(data, off) else {
                return;
            };
            off = next + 4;
            if off > data.len() {
                return;
            }
        }
        let mut a_records: HashMap<String, Ipv4Addr> = HashMap::new();
        let mut txt_records: Vec<(String, Vec<String>)> = Vec::new();
        let mut srv_records: HashMap<String, (String, u16)> = HashMap::new();

        for _ in 0..(an + ns + ar) {
            let Some((name, mut next)) = read_dns_name(data, off) else {
                break;
            };
            if next + 10 > data.len() {
                break;
            }
            let rtype = u16::from_be_bytes([data[next], data[next + 1]]);
            let rdlen = u16::from_be_bytes([data[next + 8], data[next + 9]]) as usize;
            next += 10;
            if next + rdlen > data.len() {
                break;
            }
            let rdata = &data[next..next + rdlen];
            off = next + rdlen;

            match rtype {
                1 if rdlen == 4 => {
                    let ip = Ipv4Addr::new(rdata[0], rdata[1], rdata[2], rdata[3]);
                    a_records.insert(name.to_lowercase(), ip);
                }
                33 if rdlen > 6 => {
                    let port = u16::from_be_bytes([rdata[4], rdata[5]]);
                    if let Some((target, _)) = read_dns_name(data, next + 6) {
                        srv_records.insert(name.to_lowercase(), (target.to_lowercase(), port));
                    }
                }
                16 => {
                    let mut p = 0;
                    let mut list = Vec::new();
                    while p < rdata.len() {
                        let tl = rdata[p] as usize;
                        p += 1;
                        if p + tl > rdata.len() {
                            break;
                        }
                        list.push(String::from_utf8_lossy(&rdata[p..p + tl]).into_owned());
                        p += tl;
                    }
                    txt_records.push((name.to_lowercase(), list));
                }
                _ => {}
            }
        }

        for (instance, (target, port)) in &srv_records {
            if *port == 0 {
                continue;
            }
            let ip = a_records
                .get(target)
                .copied()
                .map(IpAddr::V4)
                .unwrap_or(src_ip);
            let addr = SocketAddr::new(ip, *port);
            if is_local_address(addr) {
                continue;
            }
            if instance.contains("._adb-tls-connect._tcp") {
                if !self.adb_connect.contains_key(instance) {
                    eprintln!("[mDNS] Discovered wireless ADB connect service: {addr} ({instance})");
                }
                self.adb_connect
                    .insert(instance.clone(), (addr, Instant::now()));
            } else if instance.contains("._adb-tls-pairing._tcp") {
                if !self.adb_pairing.contains_key(instance) {
                    eprintln!("[mDNS] Discovered wireless ADB pairing service: {addr} ({instance})");
                }
                self.adb_pairing
                    .insert(instance.clone(), (addr, Instant::now()));
            }
        }

        for (name, txts) in txt_records {
            if !name.contains("_lyra-mdns._udp") {
                continue;
            }
            let Some(app_data) = txts.iter().find_map(|s| s.strip_prefix("AppData=")) else {
                continue;
            };
            let Ok(bytes) = STANDARD.decode(app_data.as_bytes()) else {
                continue;
            };
            let Ok(ad) = Advertisement::parse(&bytes) else {
                continue;
            };
            let Some(kcp_port) = ad.kcp_port.filter(|&p| p != 0) else {
                continue;
            };
            let ip = srv_records
                .get(&name)
                .and_then(|(t, _)| a_records.get(t))
                .copied()
                .map(IpAddr::V4)
                .unwrap_or(src_ip);
            let addr = SocketAddr::new(ip, kcp_port);
            if is_local_address(addr) {
                continue;
            }
            let device_id_hex: String = ad.device_id.iter().map(|b| format!("{b:02x}")).collect();
            let model = ad
                .model
                .filter(|s| !s.chars().any(char::is_control))
                .map(str::to_owned);
            let is_new = !self.endpoints.contains_key(&device_id_hex);
            if is_new {
                eprintln!(
                    "[mDNS] Discovered device: addr={} id={} type={} model={:?}",
                    addr, device_id_hex, ad.device_type, model
                );
            }
            self.endpoints.insert(
                device_id_hex.clone(),
                DiscoveredEndpoint {
                    addr,
                    device_id_hex,
                    device_type: ad.device_type,
                    model,
                    last_seen: Instant::now(),
                },
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn build_srv_and_a_packet(instance: &str, host: &str, ip: [u8; 4], port: u16) -> Vec<u8> {
        let mut pkt = vec![0, 0, 0x84, 0, 0, 0, 0, 2, 0, 0, 0, 0];
        // Answer 1: SRV (type 33)
        pkt.extend(encode_dns_name(instance));
        pkt.extend([0x00, 0x21, 0x00, 0x01]);
        pkt.extend([0, 0, 0, 120]);
        let target_enc = encode_dns_name(host);
        let rdlen = (6 + target_enc.len()) as u16;
        pkt.extend(rdlen.to_be_bytes());
        pkt.extend([0, 0, 0, 0]);
        pkt.extend(port.to_be_bytes());
        pkt.extend(target_enc);
        // Answer 2: A (type 1)
        pkt.extend(encode_dns_name(host));
        pkt.extend([0x00, 0x01, 0x00, 0x01]);
        pkt.extend([0, 0, 0, 120]);
        pkt.extend([0, 4]);
        pkt.extend(ip);
        pkt
    }

    #[test]
    fn ingests_wireless_adb_connect_and_pairing_srv_records() {
        let sock = UdpSocket::bind("127.0.0.1:0").unwrap();
        let mut browser = MdnsBrowser {
            socket: sock,
            ifaces: vec![],
            unicast_peers: vec![],
            endpoints: HashMap::new(),
            adb_connect: HashMap::new(),
            adb_pairing: HashMap::new(),
            last_query: Instant::now(),
        };
        let p_conn = build_srv_and_a_packet(
            "adb-501b74b8._adb-tls-connect._tcp.local",
            "redmi.local",
            [192, 168, 1, 2],
            41234,
        );
        let p_pair = build_srv_and_a_packet(
            "adb-501b74b8._adb-tls-pairing._tcp.local",
            "redmi.local",
            [192, 168, 1, 2],
            37891,
        );
        browser.ingest_packet(&p_conn, IpAddr::V4(Ipv4Addr::new(192, 168, 1, 2)));
        browser.ingest_packet(&p_pair, IpAddr::V4(Ipv4Addr::new(192, 168, 1, 2)));
        let eps = browser.adb_endpoints();
        assert_eq!(eps.connect, vec!["192.168.1.2:41234".parse().unwrap()]);
        assert_eq!(eps.pairing, vec!["192.168.1.2:37891".parse().unwrap()]);
    }

    #[test]
    fn filters_tun_and_builds_single_question_ptr_queries() {
        assert!(!is_usable_lan_ipv4(Ipv4Addr::new(198, 18, 0, 1)));
        assert!(!is_usable_lan_ipv4(Ipv4Addr::new(198, 19, 255, 254)));
        assert!(!is_usable_lan_ipv4(Ipv4Addr::new(169, 254, 1, 5)));
        assert!(is_usable_lan_ipv4(Ipv4Addr::new(192, 168, 1, 12)));
        assert!(is_usable_lan_ipv4(Ipv4Addr::new(10, 0, 0, 2)));

        let pkt = build_ptr_query("_lyra-mdns._udp.local", false);
        assert_eq!(u16::from_be_bytes([pkt[4], pkt[5]]), 1);
        assert_eq!(&pkt[pkt.len() - 2..], &[0x00, 0x01]);
        let qu_pkt = build_ptr_query("_lyra-mdns._udp.local", true);
        assert_eq!(&qu_pkt[qu_pkt.len() - 2..], &[0x80, 0x01]);
    }
}
