//! TCP 8899 控制服务端：接受手机连接，解帧、分发、应答。
//!
//! 帧格式与命令表见 [`super::frame`] / [`super::command`] / [`super::reply`]。
//!
//! **会话密钥未知**（抓包里 `SetMirrorKey` 从未出现）。因此本模块有两种工作模式：
//!
//! * **有密钥**（`ControlServer::new(Some(key))`）：正常解密 + 应答。
//! * **无密钥**（`ControlServer::new(None)`）：只解析外层包裹与 wire 头，
//!   把密文长度、命令字、计数如实上报，**不应答**。
//!
//! 无密钥模式存在的意义：让发布版在拿不到密钥时仍有可诊断的链路证据，
//! 而不是静默失败。

use std::{
    io::{Read, Write},
    net::{SocketAddr, TcpListener, TcpStream},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::Duration,
};

use serde_json::{Value, json};

use super::{
    ControlFrame, FrameCodec, Responder,
    frame::{OUTER_LEN, OUTER_TAG},
};

/// 控制服务端配置。
pub struct ControlServer {
    listener: TcpListener,
    /// `None` = 无密钥只观测模式。
    codec: Option<FrameCodec>,
    responder: Responder,
    shutdown: Arc<AtomicBool>,
}

impl ControlServer {
    /// 绑定 `addr`。`key` 为 `None` 时进入只观测模式。
    pub fn bind(addr: &str, key: Option<&[u8]>, shutdown: Arc<AtomicBool>) -> anyhow::Result<Self> {
        let listener = TcpListener::bind(addr)
            .map_err(|e| anyhow::anyhow!("控制端口 {addr} 绑定失败：{e}"))?;
        listener
            .set_nonblocking(true)
            .map_err(|e| anyhow::anyhow!("控制端口 {addr} 设为非阻塞失败：{e}"))?;
        let codec = match key {
            Some(k) => Some(FrameCodec::new(k)?),
            None => None,
        };
        Ok(Self {
            listener,
            codec,
            responder: Responder::new(),
            shutdown,
        })
    }

    /// 实际绑定到的地址（`--control-port 0` 时由内核分配）。
    pub fn local_addr(&self) -> anyhow::Result<SocketAddr> {
        Ok(self.listener.local_addr()?)
    }

    /// 是否持有会话密钥。
    pub fn has_key(&self) -> bool {
        self.codec.is_some()
    }

    /// 是否与手机同账号（影响 `isSameAccount` 应答）。
    pub fn set_same_account(&mut self, yes: bool) {
        self.responder.set_same_account(yes);
    }

    /// 未知命令计数。
    pub fn unknown_count(&self) -> u64 {
        self.responder.unknown_count()
    }

    /// 主循环：直到 `shutdown` 置位。每个连接一个线程。
    ///
    /// `on_event` 收到 `(事件名, 字段)`，由调用方负责输出（本层不碰 stdout）。
    pub fn serve<F>(&mut self, mut on_event: F) -> anyhow::Result<()>
    where
        F: FnMut(&str, Value),
    {
        on_event(
            "control_listening",
            json!({
                "addr": self.local_addr().map(|a| a.to_string()).unwrap_or_default(),
                "has_key": self.has_key(),
                "format": "outer24|cid|ctr|len|wire_body",
            }),
        );
        loop {
            if self.shutdown.load(Ordering::Relaxed) {
                on_event("control_stopped", json!({ "reason": "shutdown" }));
                return Ok(());
            }
            match self.listener.accept() {
                Ok((stream, peer)) => {
                    on_event(
                        "control_peer",
                        json!({ "peer": peer.to_string(), "has_key": self.has_key() }),
                    );
                    // 单连接串行处理：控制通道是请求-应答，不需要并发。
                    if let Err(error) = self.handle(stream, &mut on_event) {
                        on_event(
                            "control_error",
                            json!({ "peer": peer.to_string(), "error": format!("{error:#}") }),
                        );
                    }
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(50));
                }
                Err(e) => return Err(anyhow::anyhow!("控制端口 accept 失败：{e}")),
            }
        }
    }

    fn handle<F>(&mut self, mut stream: TcpStream, on_event: &mut F) -> anyhow::Result<()>
    where
        F: FnMut(&str, Value),
    {
        stream.set_nodelay(true).ok();
        stream.set_read_timeout(Some(Duration::from_millis(500)))?;
        let mut buf: Vec<u8> = Vec::with_capacity(4096);
        let mut chunk = [0u8; 4096];
        loop {
            if self.shutdown.load(Ordering::Relaxed) {
                return Ok(());
            }
            match stream.read(&mut chunk) {
                Ok(0) => {
                    on_event("control_peer_closed", json!({ "buffered": buf.len() }));
                    return Ok(());
                }
                Ok(n) => buf.extend_from_slice(&chunk[..n]),
                Err(e)
                    if e.kind() == std::io::ErrorKind::WouldBlock
                        || e.kind() == std::io::ErrorKind::TimedOut =>
                {
                    continue
                }
                Err(e) => return Err(anyhow::anyhow!("控制通道读取失败：{e}")),
            }

            let Some(codec) = self.codec.as_mut() else {
                // 只观测模式：没有会话密钥，解不开也答不了。
                // 但**必须把原始字节留下来**——这是唯一能证明手机到底发了什么的证据，
                // 早期版本在这里 buf.clear() 把证据丢了。
                on_event(
                    "control_raw_bytes",
                    json!({
                        "pending": buf.len(),
                        "hex": hex(&buf),
                        "head": buf.iter().take(2).map(|b| format!("{b:02x}")).collect::<String>(),
                        "looks_like_outer": looks_like_outer_frame(&buf),
                        "note": "no session key; observation only",
                    }),
                );
                buf.clear();
                continue;
            };

            let (frames, consumed) = codec.decode(&buf)?;
            if consumed > 0 {
                buf.drain(..consumed);
            }
            for frame in frames {
                on_event("control_frame", frame_event(&frame));
                match self.responder.respond(&frame)? {
                    Some(reply) => {
                        let bytes = codec.encode(&reply)?;
                        stream
                            .write_all(&bytes)
                            .map_err(|e| anyhow::anyhow!("控制通道写入失败：{e}"))?;
                        on_event(
                            "control_reply",
                            json!({
                                "command_id": reply.command_id,
                                "outer_type": reply.outer_type,
                                "body_len": reply.body.len(),
                                "bytes": bytes.len(),
                            }),
                        );
                    }
                    None => on_event(
                        "control_unhandled",
                        json!({ "command_id": frame.command_id }),
                    ),
                }
            }
        }
    }
}

/// 把一帧压成一条可上报的事件。密文（无法解密）用 `body_len` 而非内容表示。
pub fn frame_event(frame: &ControlFrame) -> Value {
    let json_body = frame.json();
    json!({
        "command_id": frame.command_id,
        "outer_type": frame.outer_type,
        "body_len": frame.body.len(),
        "decrypted": json_body.is_some(),
        "body": json_body.unwrap_or_else(|| Value::String(hex(&frame.body))),
    })
}

fn hex(bytes: &[u8]) -> String {
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        s.push_str(&format!("{b:02x}"));
    }
    s
}

/// 判断一个缓冲区是否以真实外层包裹开头（供只观测模式诊断用）。
pub fn looks_like_outer_frame(buf: &[u8]) -> bool {
    buf.len() >= OUTER_LEN && buf[..2] == OUTER_TAG
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn frame_event_reports_json_body() {
        let f = ControlFrame {
            outer_type: 4,
            command_id: 26,
            body: br#"{"getMediaInfo":"1"}"#.to_vec(),
        };
        let v = frame_event(&f);
        assert_eq!(v["command_id"], json!(26));
        assert_eq!(v["outer_type"], json!(4));
        assert_eq!(v["decrypted"], json!(true));
        assert_eq!(v["body"]["getMediaInfo"], json!("1"));
    }

    #[test]
    fn frame_event_hexes_opaque_body() {
        let f = ControlFrame { outer_type: 0, command_id: 27, body: vec![0xde, 0xad] };
        let v = frame_event(&f);
        assert_eq!(v["decrypted"], json!(false));
        assert_eq!(v["body"], json!("dead"));
    }

    #[test]
    fn outer_detection() {
        assert!(!looks_like_outer_frame(&[0x24, 0x00]));
        assert!(looks_like_outer_frame(&[
            0x24, 0x00, 0x1a, 0x01, 0x36, 0x00, 0x00, 0x00, 0x19,
        ]));
    }
}
