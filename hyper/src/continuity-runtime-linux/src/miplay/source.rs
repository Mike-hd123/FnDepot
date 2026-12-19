//! 妙播「发送端」（push）：把本机当成投流源，把音频推给真实音箱。
//!
//! 抓包里手机是源、NAS 是接收端；这里做的是**反过来**的角色：
//!
//! ```text
//! 本端 → 音箱:8899  TCP
//!   54 版本 → 音箱回 40(did) / 55(版本)
//!   41 认证串
//!   0  能力协商 → 音箱回 1 ack          （此后控制帧走 SafetyData 加密）
//!   2  挑战  ↔ 音箱 2 / 3；本端 3 ack
//!   30 → 31 取音箱设备信息
//!   88×3 上报本端身份（sourceName / model / isSameAccount）
//!   52 → 53 / 14 → 15 / 20 → 34 / 28 → 29 / 22 → 23 / 64 → 65
//!   0  Open：载荷 `wfd://<本端IP>:<端口>?mirrorMode=1`
//!   26 心跳每 5 秒
//! ```
//!
//! 之后音箱会连上 `wfd://` 里的端口做 WFD RTSP（本端此时是 RTSP **服务端**），
//! 协商完成后本端推 `$` 交织帧，帧内 RTP 载荷是 MPEG-TS。

use std::io::{Read, Write};
use std::net::{Ipv4Addr, SocketAddr, SocketAddrV4, TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use anyhow::{Context, Result};

use super::control::{
    auth::{AuthState, ALG_SHA256},
    handshake_server::version_body,
    outer,
    plain::{self, PlainFrame},
    safety::{self, DirectionalCipher},
};

/// 本端上报的版本串（真机源端是 `3.1.6030516`）。
pub const VERSION_SOURCE: &str = "3.1.6030516";
/// 真机源端在 cmd 41 里发的认证串（40 个 hex 字符）。
const PEER_MAC_CONST: &str = "dc661b32671fc82a745658e0070c4d80f40a882b";
/// 真机源端 cmd 0 的能力声明。
const CAPS_JSON: &str = "{\"aesIvTypes\": \"3\", \"aesKeyTypes\": \"3\", \"authAlgorithmTypes\": \"7\", \"authKeyTypes\": \"1\", \"integrityTypes\": \"1\"}";

pub struct PushOptions {
    pub speaker: SocketAddrV4,
    pub local_ip: Ipv4Addr,
    /// WFD RTSP 监听端口（`wfd://` 里给音箱的那个）。
    pub wfd_port: u16,
    pub source_name: String,
    pub model: String,
    pub bt_mac: String,
}

/// 一条控制连接：收发帧 + 单向 CBC 链。
struct Chan {
    stream: TcpStream,
    buf: Vec<u8>,
    out: Option<DirectionalCipher>,
    inc: Option<DirectionalCipher>,
}

impl Chan {
    fn connect(peer: SocketAddrV4) -> Result<Self> {
        let stream = TcpStream::connect_timeout(&SocketAddr::V4(peer), Duration::from_secs(5))
            .with_context(|| format!("连接 {peer} 失败"))?;
        stream.set_nodelay(true).ok();
        stream.set_read_timeout(Some(Duration::from_millis(300))).ok();
        Ok(Self { stream, buf: Vec::new(), out: None, inc: None })
    }

    fn enable_safety(&mut self, auth_key: &str) -> Result<()> {
        self.out = Some(DirectionalCipher::from_auth_key(auth_key)?);
        self.inc = Some(DirectionalCipher::from_auth_key(auth_key)?);
        Ok(())
    }

    fn send(&mut self, cid: u16, body: &[u8]) -> Result<()> {
        let ot = outer::outer_type_for(cid);
        let wire = match self.out.as_mut() {
            Some(c) => outer::encode(cid, ot, 0, &c.seal(body)?)?,
            None => outer::encode(cid, ot, 0, body)?,
        };
        self.stream.write_all(&wire)?;
        Ok(())
    }

    /// 读一帧；`timeout` 内没有完整帧返回 `None`。
    fn recv(&mut self, timeout: Duration) -> Result<Option<(u16, Vec<u8>)>> {
        let deadline = Instant::now() + timeout;
        let mut tmp = vec![0u8; 8192];
        loop {
            if let Some((head, body, used)) = outer::take(&self.buf) {
                self.buf.drain(..used);
                let sealed = body.starts_with(&safety::ENVELOPE_MAGIC);
                let plain_body = if sealed {
                    match self.inc.as_mut() {
                        Some(c) => c.open(&body)?,
                        None => return Err(anyhow::anyhow!("收到加密帧但还没有密钥")),
                    }
                } else {
                    body
                };
                return Ok(Some((head.cid, plain_body)));
            }
            if Instant::now() >= deadline {
                return Ok(None);
            }
            match self.stream.read(&mut tmp) {
                Ok(0) => return Ok(None),
                Ok(n) => self.buf.extend_from_slice(&tmp[..n]),
                Err(e)
                    if matches!(
                        e.kind(),
                        std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                    ) => {}
                Err(e) => return Err(e.into()),
            }
        }
    }

    /// 等到指定 cid 的帧；途中收到的其它帧交给 `on_other` 记录。
    fn expect(
        &mut self,
        want: u16,
        timeout: Duration,
        mut on_other: impl FnMut(u16, &[u8]),
    ) -> Result<Option<Vec<u8>>> {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            match self.recv(Duration::from_millis(300))? {
                // 真机音箱的 cid 高字节会带设备相关位（实测 0x68 / 0xac），
                // 命令字本身仍在低字节，所以按低字节匹配。
                Some((cid, body)) if (cid & 0xff) == (want & 0xff) => return Ok(Some(body)),
                Some((cid, body)) => on_other(cid, &body),
                None => {
                    if !self.alive() {
                        return Ok(None);
                    }
                }
            }
        }
        Ok(None)
    }

    fn alive(&self) -> bool {
        !self.buf.is_empty() || self.stream.peer_addr().is_ok()
    }
}

/// 跑完整套发送端流程：控制通道握手 → Open → 等音箱连回来。
pub fn run_push(
    opts: &PushOptions,
    stop: Arc<AtomicBool>,
    mut emit: impl FnMut(&str, serde_json::Value),
) -> Result<()> {
    let auth_key = safety::derive_auth_key(
        opts.speaker,
        SocketAddrV4::new(opts.local_ip, 0).into(),
    );
    // authKey 用的是「对端地址 + 本端地址」，本端端口由 TCP 连接决定，
    // 这里先用临时端口算，连上后再用真实端口重算（见下面 real_key）。
    let mut chan = Chan::connect(opts.speaker)?;
    let local = chan.stream.local_addr()?;
    let real_key = safety::derive_auth_key(
        opts.speaker,
        match local {
            SocketAddr::V4(v) => v,
            _ => return Err(anyhow::anyhow!("本地地址不是 IPv4")),
        },
    );
    let _ = auth_key;
    emit(
        "push_connected",
        serde_json::json!({"speaker": opts.speaker.to_string(), "local": local.to_string(), "auth_key_present": !real_key.is_empty()}),
    );

    let mut trace: Vec<(u16, &'static str)> = Vec::new();

    // 1) 版本
    chan.send(54, &version_body(VERSION_SOURCE))?;
    trace.push((54, "out"));
    let did = chan.expect(40, Duration::from_secs(3), |c, b| {
        trace.push((c, "in"));
        emit("push_frame", serde_json::json!({"cid": c, "len": b.len()}));
    })?;
    let did = did
        .map(|b| String::from_utf8_lossy(&b).trim().to_string())
        .unwrap_or_default();
    emit("push_peer_did", serde_json::json!({"did": did}));
    chan.expect(55, Duration::from_secs(2), |c, _| trace.push((c, "in")))?;

    // 2) cmd 41 认证串
    chan.send(41, PEER_MAC_CONST.as_bytes())?;
    trace.push((41, "out"));

    // 3) 能力协商（明文）→ 音箱回 1
    let caps = plain::encode(&PlainFrame::cmd(CAPS_JSON.as_bytes().to_vec()))?;
    chan.send(0, &caps)?;
    trace.push((0, "out"));
    let ack = chan.expect(1, Duration::from_secs(3), |c, b| {
        trace.push((c, "in"));
        emit("push_frame", serde_json::json!({"cid": c, "len": b.len()}));
    })?;
    if ack.is_none() {
        emit("push_failed", serde_json::json!({"stage": "caps", "trace": trace_to_json(&trace)}));
        return Ok(());
    }
    emit("push_caps_ok", serde_json::json!({}));

    // 4) 之后全部加密
    chan.enable_safety(&real_key)?;

    // 5) 认证：本端发 2，等对端 2 与 3，再回 3
    let mut auth = AuthState::new(ALG_SHA256);
    let challenge = auth.start_challenge();
    let frame = plain::encode(&PlainFrame::cmd(challenge))?;
    chan.send(2, &frame)?;
    trace.push((2, "out"));
    let mut got2 = false;
    let mut got3 = false;
    let deadline = Instant::now() + Duration::from_secs(5);
    while Instant::now() < deadline && !(got2 && got3) {
        let Some((cid, body)) = chan.recv(Duration::from_millis(300))? else { continue };
        trace.push((cid, "in"));
        if let (frames, _) = plain::decode(&body) {
            if let Some(f) = frames.first() {
                match cid {
                    2 => {
                        auth.on_peer_auth_message(&f.body)?;
                        got2 = true;
                    }
                    3 => {
                        auth.verify_peer_ack(&real_key, &f.body)?;
                        got3 = true;
                    }
                    other => emit("push_frame", serde_json::json!({"cid": other, "len": body.len()})),
                }
            }
        }
    }
    if !(got2 && got3) {
        emit("push_failed", serde_json::json!({"stage": "auth", "trace": trace_to_json(&trace)}));
        return Ok(());
    }
    let ack_payload = auth.build_ack_payload(&real_key)?;
    let frame = plain::encode(&PlainFrame::ack(ack_payload))?;
    chan.send(3, &frame)?;
    trace.push((3, "out"));
    emit("push_auth_ok", serde_json::json!({}));

    // 6) 设备信息：本端要，音箱给
    chan.send(30, &[])?;
    trace.push((30, "out"));
    let info = chan.expect(31, Duration::from_secs(3), |c, _| trace.push((c, "in")))?;
    emit(
        "push_device_info",
        serde_json::json!({"len": info.as_ref().map(|b| b.len()).unwrap_or(0)}),
    );

    // 7) 上报本端身份
    let source_info = format!(
        "{{\"sourceName\":\"{}\",\"mSourceBtMac\":\"{}\",\"canAlonePlayCtrl\":\"0\",\"canHeadsetCtrl\":\"1\"}}",
        opts.source_name, opts.bt_mac
    );
    chan.send(88, source_info.as_bytes())?;
    trace.push((88, "out"));
    chan.expect(89, Duration::from_secs(3), |c, _| trace.push((c, "in")))?;
    let model_info = format!(
        "{{\"model\":\"{}\",\"romVersion\":\"1.0\",\"appVersion\":170021000}}",
        opts.model
    );
    chan.send(88, model_info.as_bytes())?;
    trace.push((88, "out"));
    chan.expect(89, Duration::from_secs(3), |c, _| trace.push((c, "in")))?;
    chan.send(88, b"{\"isSameAccount\":0}")?;
    trace.push((88, "out"));
    chan.expect(89, Duration::from_secs(3), |c, _| trace.push((c, "in")))?;
    emit("push_identity_ok", serde_json::json!({}));

    // 8) 镜像模式 / 媒体信息 / 状态
    for (cid, want) in [(52u16, 53u16), (14, 15), (20, 34), (28, 29)] {
        chan.send(cid, &[])?;
        trace.push((cid, "out"));
        let got = chan.expect(want, Duration::from_secs(3), |c, _| trace.push((c, "in")))?;
        emit(
            "push_step",
            serde_json::json!({"cid": cid, "ack": want, "len": got.as_ref().map(|b| b.len()).unwrap_or(0)}),
        );
    }
    chan.send(22, b"{\"getState\":\"1\"}")?;
    trace.push((22, "out"));
    chan.expect(23, Duration::from_secs(3), |c, _| trace.push((c, "in")))?;
    chan.send(
        64,
        b"{\"ref_channel\":\"controlcenter\",\"ref_function\":\"multi_room\",\"ref_content\":\"music_qq\"}",
    )?;
    trace.push((64, "out"));
    chan.expect(65, Duration::from_secs(3), |c, _| trace.push((c, "in")))?;

    // 9) 先把 WFD 监听端口开好，再发 Open
    let listener = TcpListener::bind(SocketAddr::V4(SocketAddrV4::new(
        opts.local_ip,
        opts.wfd_port,
    )))
    .with_context(|| format!("WFD 端口 {} 绑定失败", opts.wfd_port))?;
    listener.set_nonblocking(true)?;
    let open = format!(
        "wfd://{}:{}?mirrorMode=1",
        opts.local_ip, opts.wfd_port
    );
    chan.send(0, open.as_bytes())?;
    trace.push((0, "out"));
    emit(
        "push_open_sent",
        serde_json::json!({"url": open, "trace": trace_to_json(&trace)}),
    );

    // 10) 等音箱连上来 + 心跳
    let mut last_beat = Instant::now();
    let mut beats = 0u64;
    while !stop.load(Ordering::Relaxed) {
        match listener.accept() {
            Ok((peer_stream, peer)) => {
                emit(
                    "wfd_peer_connected",
                    serde_json::json!({"peer": peer.to_string()}),
                );
                // 第一版只观察：把音箱发来的字节原样记下来。
                let mut s = peer_stream;
                s.set_read_timeout(Some(Duration::from_millis(500))).ok();
                let mut tmp = vec![0u8; 8192];
                let started = Instant::now();
                while started.elapsed() < Duration::from_secs(20) {
                    match s.read(&mut tmp) {
                        Ok(0) => break,
                        Ok(n) => {
                            let text = String::from_utf8_lossy(&tmp[..n]).replace("\r\n", "\\n");
                            emit(
                                "wfd_rx",
                                serde_json::json!({"len": n, "text": text.chars().take(400).collect::<String>()}),
                            );
                        }
                        Err(e)
                            if matches!(
                                e.kind(),
                                std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                            ) => {}
                        Err(e) => {
                            emit("wfd_err", serde_json::json!({"error": e.to_string()}));
                            break;
                        }
                    }
                }
            }
            Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {}
            Err(e) => emit("wfd_accept_err", serde_json::json!({"error": e.to_string()})),
        }
        if last_beat.elapsed() >= Duration::from_secs(5) {
            last_beat = Instant::now();
            beats += 1;
            if chan.send(26, &[]).is_ok() {
                let _ = chan.expect(27, Duration::from_millis(800), |_, _| {});
            }
            emit("push_heartbeat", serde_json::json!({"count": beats}));
        }
        // 控制通道掉线就收工
        if let Ok(Some((cid, _))) = chan.recv(Duration::from_millis(1)) {
            trace.push((cid, "in"));
            emit("push_ctrl_frame", serde_json::json!({"cid": cid}));
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    Ok(())
}

fn trace_to_json(trace: &[(u16, &'static str)]) -> String {
    trace
        .iter()
        .map(|(c, d)| format!("{d}:{c}"))
        .collect::<Vec<_>>()
        .join(",")
}
