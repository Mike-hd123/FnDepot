//! 控制服务端端到端：真起一个 listener，真连一个客户端，真收真发。
//!
//! 这层测试补的是「单元测试证明不了」的部分：TCP 收字节流、切帧、
//! 应答、写回。密钥是测试密钥（真实会话密钥来源仍未知，见 docs）。

use std::io::{Read, Write};
use std::net::TcpStream;
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
};
use std::thread;
use std::time::{Duration, Instant};

use mi_continuity_linux::miplay::control::{ControlFrame, FrameCodec, server::ControlServer};
use serde_json::json;

const TEST_KEY: &[u8] = &[
    0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x0e, 0x0f,
    0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x1b, 0x1c, 0x1d, 0x1e, 0x1f,
];

/// 起一个只服务一次的控制端，返回它的地址。
fn spawn_server(
    key: Option<&'static [u8]>,
    shutdown: Arc<AtomicBool>,
) -> (String, thread::JoinHandle<Vec<String>>) {
    let mut server = ControlServer::bind("127.0.0.1:0", key, shutdown).expect("bind");
    let addr = server.local_addr().expect("addr").to_string();
    let handle = thread::spawn(move || {
        let mut events = Vec::new();
        let _ = server.serve(|name, fields| {
            events.push(format!("{name} {fields}"));
        });
        events
    });
    (addr, handle)
}

/// 等到服务端真的在听（accept 循环启动需要一瞬）。
fn connect_with_retry(addr: &str) -> TcpStream {
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        match TcpStream::connect(addr) {
            Ok(s) => {
                s.set_read_timeout(Some(Duration::from_millis(700))).ok();
                return s;
            }
            Err(e) if Instant::now() < deadline => {
                let _ = e;
                thread::sleep(Duration::from_millis(20));
            }
            Err(e) => panic!("connect {addr}: {e}"),
        }
    }
}

#[test]
fn server_answers_get_media_info_over_tcp() {
    let shutdown = Arc::new(AtomicBool::new(false));
    let (addr, handle) = spawn_server(Some(TEST_KEY), shutdown.clone());
    let mut client = connect_with_retry(&addr);

    // 客户端用同一个编解码器造请求：这就是手机在 8899 上做的事。
    let mut codec = FrameCodec::new(TEST_KEY).expect("codec");
    let request = ControlFrame {
        outer_type: 4,
        command_id: 26,
        body: br#"{"getMediaInfo":"1"}"#.to_vec(),
    };
    client
        .write_all(&codec.encode(&request).expect("encode"))
        .expect("write request");

    let mut reply = Vec::new();
    let mut chunk = [0u8; 1024];
    let deadline = Instant::now() + Duration::from_secs(2);
    while Instant::now() < deadline {
        match client.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                reply.extend_from_slice(&chunk[..n]);
                if reply.len() >= 9 {
                    let body_len = reply[8] as usize;
                    if reply.len() >= 9 + body_len {
                        break;
                    }
                }
            }
            Err(_) => break,
        }
    }
    assert!(!reply.is_empty(), "服务端没有回任何字节");

    let (frames, consumed) = codec.decode(&reply).expect("decode reply");
    assert_eq!(consumed, reply.len(), "回复字节没有被完整消费");
    assert_eq!(frames.len(), 1, "应只有一条应答帧");
    let answer = &frames[0];
    assert_eq!(answer.command_id, 27, "26 的应答应是 27");
    let body = answer.json().expect("应答 body 应是 JSON");
    assert_eq!(body["mediaInfo"]["alonePlayCapacity"], json!(1));
}

#[test]
fn server_reports_peer_and_frame_events() {
    let shutdown = Arc::new(AtomicBool::new(false));
    let (addr, handle) = spawn_server(Some(TEST_KEY), shutdown.clone());
    let mut client = connect_with_retry(&addr);

    let mut codec = FrameCodec::new(TEST_KEY).expect("codec");
    let request = ControlFrame {
        outer_type: 4,
        command_id: 22,
        body: br#"{"getState":"1"}"#.to_vec(),
    };
    client.write_all(&codec.encode(&request).expect("encode")).ok();
    thread::sleep(Duration::from_millis(250));
    shutdown.store(true, Ordering::Relaxed);
    drop(client);

    let events = handle.join().expect("server thread");
    let joined = events.join("\n");
    assert!(joined.contains("control_listening"), "缺少 control_listening 事件:\n{joined}");
    assert!(joined.contains("control_peer"), "缺少 control_peer 事件:\n{joined}");
    assert!(joined.contains("control_frame"), "缺少 control_frame 事件:\n{joined}");
    assert!(joined.contains("control_reply"), "缺少 control_reply 事件:\n{joined}");
}

#[test]
fn observe_only_mode_never_replies() {
    let shutdown = Arc::new(AtomicBool::new(false));
    let (addr, handle) = spawn_server(None, shutdown.clone());
    let mut client = connect_with_retry(&addr);

    let mut codec = FrameCodec::new(TEST_KEY).expect("codec");
    let request = ControlFrame {
        outer_type: 4,
        command_id: 26,
        body: br#"{"getMediaInfo":"1"}"#.to_vec(),
    };
    client.write_all(&codec.encode(&request).expect("encode")).ok();

    // 无密钥模式：只观测，不应答。读到超时即证明「没回」。
    let mut buf = [0u8; 256];
    let got = client.read(&mut buf).unwrap_or(0);
    assert_eq!(got, 0, "observe-only 模式不应写回任何字节，实际收到 {got} 字节");

    shutdown.store(true, Ordering::Relaxed);
    drop(client);
    let events = handle.join().expect("server thread");
    let joined = events.join("\n");
    assert!(joined.contains("control_raw_bytes"), "缺少 control_raw_bytes:\n{joined}");
    assert!(!joined.contains("control_reply"), "observe-only 不应有 control_reply:\n{joined}");
}

#[test]
fn truncated_frame_waits_for_more_bytes() {
    let shutdown = Arc::new(AtomicBool::new(false));
    let (addr, handle) = spawn_server(Some(TEST_KEY), shutdown.clone());
    let mut client = connect_with_retry(&addr);

    let mut codec = FrameCodec::new(TEST_KEY).expect("codec");
    let request = ControlFrame {
        outer_type: 4,
        command_id: 26,
        body: br#"{"getMediaInfo":"1"}"#.to_vec(),
    };
    let bytes = codec.encode(&request).expect("encode");

    // 先只发前 5 字节：服务端必须等，不能崩、不能乱答。
    client.write_all(&bytes[..5]).expect("partial write");
    let mut buf = [0u8; 64];
    let early = client.read(&mut buf).unwrap_or(0);
    assert_eq!(early, 0, "半帧不应触发应答");

    // 补齐剩余字节，应答必须出现。
    client.write_all(&bytes[5..]).expect("rest write");
    let mut reply = Vec::new();
    let mut chunk = [0u8; 1024];
    let deadline = Instant::now() + Duration::from_secs(2);
    while Instant::now() < deadline {
        match client.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                reply.extend_from_slice(&chunk[..n]);
                if reply.len() >= 9 && reply.len() >= 9 + reply[8] as usize {
                    break;
                }
            }
            Err(_) => break,
        }
    }
    assert!(!reply.is_empty(), "补齐字节后仍未收到应答");

    shutdown.store(true, Ordering::Relaxed);
    drop(client);
    let _ = handle.join();
}
