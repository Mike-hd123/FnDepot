//! mDNS responder tests.  `MdnsBrowser::ingest_packet` is private, so the
//! deterministic assertions use a verbatim mirror of its A/SRV/TXT reduction;
//! a separate optional test injects the bytes into the real browser socket
//! when the host has a bindable non-LAN address (treated as "remote" by
//! `mdns::is_local_address`).

use base64::{Engine, engine::general_purpose::STANDARD};
use mi_continuity_linux::{
    advertisement::Advertisement,
    mdns::{MdnsBrowser, is_local_address},
    miplay::advertise::{
        Advertiser, build_app_data, build_lyra_announce, build_mi_connect_announce,
    },
};
use std::net::{IpAddr, Ipv4Addr, SocketAddr};

const INSTANCE: &str = "B5B0B9C0";
const LAN_IP: Ipv4Addr = Ipv4Addr::new(203, 0, 113, 7); // non-local: browser filters our own IP

/// Tiny DNS RR reader used only for explicit record-name assertions.
fn dns_records(pkt: &[u8]) -> Vec<(String, u16, Vec<u8>)> {
    fn name(buf: &[u8], mut p: usize) -> (String, usize) {
        let mut labels = Vec::new();
        while p < buf.len() {
            let len = buf[p] as usize;
            if len & 0xc0 == 0xc0 {
                let ptr = ((len & 0x3f) << 8) | buf[p + 1] as usize;
                let (sub, _) = name(buf, ptr);
                labels.push(sub);
                return (labels.join("."), p + 2);
            }
            p += 1;
            if len == 0 || p + len > buf.len() {
                break;
            }
            labels.push(String::from_utf8_lossy(&buf[p..p + len]).into_owned());
            p += len;
        }
        (labels.join("."), p)
    }
    let an = u16::from_be_bytes([pkt[6], pkt[7]]) as usize;
    let ns = u16::from_be_bytes([pkt[8], pkt[9]]) as usize;
    let ar = u16::from_be_bytes([pkt[10], pkt[11]]) as usize;
    let mut p = 12;
    // Skip questions (announcements have none, but keep this honest).
    let qd = u16::from_be_bytes([pkt[4], pkt[5]]) as usize;
    for _ in 0..qd {
        let (_, next) = name(pkt, p);
        p = next + 4;
    }
    let mut out = Vec::new();
    for _ in 0..an + ns + ar {
        let (owner, next) = name(pkt, p);
        if next + 10 > pkt.len() {
            break;
        }
        let rtype = u16::from_be_bytes([pkt[next], pkt[next + 1]]);
        let rdlen = u16::from_be_bytes([pkt[next + 8], pkt[next + 9]]) as usize;
        let rdata = pkt[next + 10..next + 10 + rdlen].to_vec();
        out.push((owner, rtype, rdata));
        p = next + 10 + rdlen;
    }
    out
}

/// Same reduction as `src/mdns.rs::ingest_packet`: SRV target -> A record,
/// TXT `AppData=` -> `Advertisement::parse`, port from tag 10.
fn mirror_mdns_ingest(pkt: &[u8]) -> Option<(String, std::net::SocketAddr, [u8; 4])> {
    let records = dns_records(pkt);
    let mut a = std::collections::HashMap::new();
    let mut srv = std::collections::HashMap::new();
    let mut txt = None;
    for (name, rtype, rdata) in &records {
        match rtype {
            1 if rdata.len() == 4 => {
                a.insert(name.clone(), Ipv4Addr::new(rdata[0], rdata[1], rdata[2], rdata[3]));
            }
            33 if rdata.len() > 6 => {
                let port = u16::from_be_bytes([rdata[4], rdata[5]]);
                // Our packets spell names out; no compression pointer used.
                let mut p = 6;
                let mut target = String::new();
                while p < rdata.len() {
                    let len = rdata[p] as usize;
                    p += 1;
                    if len == 0 {
                        break;
                    }
                    if !target.is_empty() {
                        target.push('.');
                    }
                    target.push_str(&String::from_utf8_lossy(&rdata[p..p + len]));
                    p += len;
                }
                srv.insert(name.clone(), (target, port));
            }
            16 => txt = Some(rdata),
            _ => {}
        }
    }
    let (instance, (target, _mdns_port)) = srv.into_iter().next()?;
    let ip = *a.get(&target)?;
    let rdata = txt?;
    let mut p = 0;
    let mut app_data = None;
    while p < rdata.len() {
        let len = rdata[p] as usize;
        p += 1;
        let s = String::from_utf8_lossy(&rdata[p..p + len]).into_owned();
        if let Some(b64) = s.strip_prefix("AppData=") {
            app_data = Some(STANDARD.decode(b64).ok()?);
        }
        p += len;
    }
    let bytes = app_data?;
    let ad = Advertisement::parse(&bytes).ok()?;
    let port = ad.kcp_port?;
    Some((
        instance,
        std::net::SocketAddr::new(IpAddr::V4(ip), port),
        ad.device_id,
    ))
}

#[test]
fn lyra_packet_is_recognized_by_repo_mdns_parser() {
    let pkt = build_lyra_announce(LAN_IP, INSTANCE).unwrap();
    let records = dns_records(&pkt);
    assert_eq!(records.len(), 4);
    assert_eq!(records[0].0, "_lyra-mdns._udp.local");
    assert_eq!(records[0].1, 12); // PTR
    assert_eq!(records[1].0, format!("{INSTANCE}._lyra-mdns._udp.local"));
    assert_eq!(records[1].1, 33); // SRV
    assert_eq!(u16::from_be_bytes([records[1].2[4], records[1].2[5]]), 5353);
    assert_eq!(records[2].0, format!("{INSTANCE}._lyra-mdns._udp.local"));
    assert_eq!(records[2].1, 16); // TXT
    assert_eq!(records[3].0, format!("{INSTANCE}.local"));
    assert_eq!(records[3].1, 1); // A
    assert_eq!(records[3].2, LAN_IP.octets());

    // Apply the same A/SRV/TXT reduction src/mdns.rs uses for discovery.
    let (instance, addr, device_id) = mirror_mdns_ingest(&pkt).expect("browser-style discovery");
    assert_eq!(instance, format!("{INSTANCE}._lyra-mdns._udp.local"));
    assert_eq!(addr, "203.0.113.7:49520".parse().unwrap());
    assert_eq!(device_id, [0xb5, 0xb0, 0xb9, 0xc0]);
}

#[test]
fn real_browser_accepts_answer_from_remote_source() {
    let pkt = build_lyra_announce(LAN_IP, INSTANCE).unwrap();
    let mut browser = MdnsBrowser::new().expect("mdns socket");
    // `MdnsBrowser` ignores packets from addresses it considers local.  If
    // this host has a bindable address that `local_ipv4_interfaces()` does not
    // report (down / point-to-point interface), it is treated exactly like a
    // phone on the wire.  Otherwise this optional end-to-end check is skipped;
    // the deterministic assertion above still covers the parse path.
    let candidates = [
        Ipv4Addr::new(172, 17, 0, 1),
        Ipv4Addr::new(172, 18, 0, 1),
        Ipv4Addr::new(172, 30, 0, 1),
    ];
    let sender = candidates.iter().find_map(|ip| {
        if is_local_address(SocketAddr::new(IpAddr::V4(*ip), 0)) {
            return None;
        }
        std::net::UdpSocket::bind((*ip, 0)).ok()
    });
    let Some(sender) = sender else {
        eprintln!("skip mdns parser interop: no bindable non-LAN IPv4 source");
        return;
    };
    sender.send_to(&pkt, "127.0.0.1:5353").expect("inject mDNS answer");
    let mut eps = Vec::new();
    for _ in 0..20 {
        eps = browser.poll();
        if !eps.is_empty() {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
    assert_eq!(eps.len(), 1, "browser must see one Lyra endpoint");
    assert_eq!(eps[0].device_id_hex, "b5b0b9c0");
    assert_eq!(eps[0].addr, "203.0.113.7:49520".parse().unwrap());
}

#[test]
fn appdata_round_trips_through_advertisement_parser() {
    let pkt = build_lyra_announce(LAN_IP, INSTANCE).unwrap();
    let records = dns_records(&pkt);
    let rdata = &records[2].2;
    let mut strings = Vec::new();
    let mut p = 0;
    while p < rdata.len() {
        let len = rdata[p] as usize;
        p += 1;
        strings.push(String::from_utf8_lossy(&rdata[p..p + len]).into_owned());
        p += len;
    }
    let b64 = strings
        .iter()
        .find_map(|s| s.strip_prefix("AppData="))
        .expect("AppData TXT item");
    let bytes = STANDARD.decode(b64).unwrap();
    assert_eq!(bytes.len(), 30);
    assert_eq!(bytes, build_app_data(INSTANCE).unwrap());
    let parsed = Advertisement::parse(&bytes).unwrap();
    assert_eq!(parsed.device_id, [0xb5, 0xb0, 0xb9, 0xc0]);
    assert_eq!(parsed.device_type, 0x14);
    assert_eq!(parsed.kcp_port, Some(0xc170));
    assert!(strings.contains(&"MediumType=256".to_owned()));
}

#[test]
fn mi_connect_packet_has_all_txt_keys_and_four_records() {
    let pkt = build_mi_connect_announce("MePro", "R6jK").unwrap();
    let records = dns_records(&pkt);
    assert_eq!(records.len(), 4);
    assert_eq!(records[0].0, "_mi-connect._udp.local");
    assert_eq!(records[0].1, 12);
    assert_eq!(records[1].1, 33);
    assert_eq!(u16::from_be_bytes([records[1].2[4], records[1].2[5]]), 56666);
    assert_eq!(records[3].2, [0, 0, 0, 0]);
    let mut p = 0;
    let mut strings = Vec::new();
    while p < records[2].2.len() {
        let len = records[2].2[p] as usize;
        p += 1;
        strings.push(String::from_utf8_lossy(&records[2].2[p..p + len]).into_owned());
        p += len;
    }
    for key in [
        "version=196608",
        "apps=[5]",
        "flags=CgE=",
        "name=MePro",
        "idHash=R6jK",
        "dev=4",
        "sec=2",
        "appsData=gQAEBIMiww==",
    ] {
        assert!(strings.iter().any(|s| s == key), "missing TXT item {key}");
    }
    assert_eq!(strings.len(), 8);
}

#[test]
fn both_packets_fit_in_one_ethernet_frame() {
    let lyra = build_lyra_announce(LAN_IP, INSTANCE).unwrap();
    let mi = build_mi_connect_announce("MePro", "R6jK").unwrap();
    assert!(lyra.len() <= 1500, "lyra packet {} bytes", lyra.len());
    assert!(mi.len() <= 1500, "mi-connect packet {} bytes", mi.len());
}

#[test]
fn repeated_announce_is_stable() {
    let mut adv = Advertiser::bind(
        Ipv4Addr::LOCALHOST,
        "DEADBEEF",
        "MePro",
        "DEAD",
    )
    .expect("bind advertiser on loopback");
    for i in 0..100 {
        adv.announce().unwrap_or_else(|e| panic!("announce #{i}: {e}"));
    }
    assert_eq!(adv.last_announce_bytes() > 0, true);
}
