//! MiPlay 控制层回归测试：全部基于真实抓包 fixture。
//!
//! fixture 里的 `wire_body_hex` 密文用的是**未知会话密钥**，测试无法解密它；
//! 因此：
//!   * 头部/长度断言直接用真实 `wire_body_hex`（pad/mid/密文长/明文长）；
//!   * 命令识别断言用同一条 unhandled 记录里的真实明文 `body_hex`
//!     （`{"getMediaInfo":"1"}` 等）+ 该记录的 cid/outer 元数据；
//!   * 编解码往返用注入的固定测试密钥（只验证我们自己的实现自洽）。

use std::collections::HashMap;

use mi_continuity_linux::miplay::control::{
    ControlFrame, FrameCodec, Responder, command, frame,
};

const FIXTURE: &str = include_str!("fixtures/miplay-capture-20261217.json");

fn fixture() -> Vec<serde_json::Value> {
    serde_json::from_str(FIXTURE).expect("fixture 必须是 JSON 数组")
}

fn hex_decode(s: &str) -> Vec<u8> {
    (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect()
}

fn by_seq_cid_dir(seq: u64, cid: u64, dir: &str, rows: &[serde_json::Value]) -> serde_json::Value {
    rows.iter()
        .find(|r| {
            r["sequence"].as_u64() == Some(seq)
                && r["command_id"].as_u64() == Some(cid)
                && r["direction"].as_str() == Some(dir)
        })
        .cloned()
        .unwrap_or_else(|| panic!("fixture 缺 seq={seq} cid={cid} dir={dir}"))
}

/// 65 条抓包全部成立：`magic` 正确、密文长是 16 的倍数、
/// `pad + 明文长 == 密文长`（即 pad 在 1..=16 且不超过密文长）。
#[test]
fn fixture_header_invariants_all_rows() {
    let rows = fixture();
    assert_eq!(rows.len(), 65, "fixture 应有 65 条 protocol_trace");
    let mut checked = 0;
    for r in &rows {
        let Some(hex) = r["wire_body_hex"].as_str() else { continue };
        if hex.is_empty() {
            continue;
        }
        let wb = hex_decode(hex);
        assert_eq!(&wb[..4], &frame::MAGIC, "magic 错: {hex}");
        assert_eq!(wb.len() % 1, 0);
        let (h, ct) = frame::parse_wire_header(&wb).unwrap();
        assert_eq!(h.ct_len, wb.len() - frame::WIRE_HEADER_LEN);
        assert_eq!(ct.len(), h.ct_len);
        assert_eq!(h.ct_len % frame::BLOCK, 0, "密文长必须是 16 倍数: {hex}");
        let pt_len = h.plaintext_len().expect("pad 必须能还原明文长");
        assert_eq!(h.pad as usize + pt_len, h.ct_len);
        if let Some(len) = r["wire_body_length"].as_u64() {
            assert_eq!(len, wb.len() as u64, "wire_body_length 不一致: {hex}");
        }
        checked += 1;
    }
    assert!(checked >= 60, "应有至少 60 条带 wire_body_hex 的记录, 实际 {checked}");
}

/// 任务书 §3.1 实测表的逐行证明。
#[test]
fn fixture_exact_rows_match_task_table() {
    let rows = fixture();
    // (seq, cid, outer, dir, pad, mid_hex, ct_len, pt_len)
    let table = [
        (198, 26, 0, "in", 16, "945626fd", 16, 0),
        (198, 27, 0, "out", 16, "783fb5f3", 16, 0),
        (212, 88, 0, "in", 8, "7de857f0", 32, 24),
        (212, 89, 0, "out", 16, "fca8b5ee", 16, 0),
        (218, 89, 0, "out", 16, "d51bd8b2", 16, 0),
        (219, 53, 0, "out", 11, "739a38ca", 16, 5),
        (223, 26, 4, "in", 12, "13b56a22", 32, 20),
        (225, 22, 4, "in", 16, "d234b3c8", 32, 16),
        (225, 23, 4, "out", 11, "276b9619", 16, 5),
        (224, 14, 0, "in", 16, "88fb23ee", 16, 0),
    ];
    for (seq, cid, outer, dir, pad, mid_hex, ct_len, pt_len) in table {
        let r = by_seq_cid_dir(seq, cid, dir, &rows);
        assert_eq!(r["outer_type"].as_u64(), Some(outer), "seq {seq} outer");
        let wb = hex_decode(r["wire_body_hex"].as_str().unwrap());
        let (h, ct) = frame::parse_wire_header(&wb).unwrap();
        assert_eq!(h.pad, pad, "seq {seq} pad");
        assert_eq!(hex_encode(&h.mid), mid_hex, "seq {seq} mid");
        assert_eq!(ct.len(), ct_len, "seq {seq} ct_len");
        assert_eq!(h.plaintext_len(), Some(pt_len), "seq {seq} pt_len");
    }
}

/// 抓包真实 wire_body 可以直接喂给 decode，不 panic、消耗整帧。
#[test]
fn decode_real_fixture_wire_bodies() {
    let key = [0x2Au8; 16]; // 测试注入密钥；真实会话密钥未知
    let mut codec = FrameCodec::new(&key).unwrap();
    let rows = fixture();
    for r in &rows {
        let Some(hex) = r["wire_body_hex"].as_str() else { continue };
        if hex.is_empty() {
            continue;
        }
        let wb = hex_decode(hex);
        let (frames, used) = codec.decode(&wb).unwrap();
        assert_eq!(used, wb.len(), "应消耗整帧: {hex}");
        assert_eq!(frames.len(), 1, "一帧 wire_body 应解出一个 ControlFrame");
    }
    assert_eq!(codec.anomaly_count(), 0, "抓包 pad 全部合法");
}

/// `{"getMediaInfo":"1"}`（fixture seq223 真实明文）识别为 cid 26 / outer 4，
/// 并产生带 mediaInfo 结构的应答。
#[test]
fn get_media_info_is_recognized_and_answered() {
    let rows = fixture();
    let unhandled = by_seq_cid_dir(223, 26, "unhandled", &rows);
    let body_hex = unhandled["body_hex"].as_str().unwrap();
    assert_eq!(body_hex, "7b226765744d65646961496e666f223a2231227d");
    let body = hex_decode(body_hex);
    assert_eq!(String::from_utf8(body.clone()).unwrap(), r#"{"getMediaInfo":"1"}"#);

    let req = ControlFrame { outer_type: 4, command_id: 26, body };
    assert_eq!(req.json().unwrap()["getMediaInfo"], "1");
    assert_eq!(command::classify(req.json().as_ref()), Some(command::Command::GetMediaInfo));

    let mut responder = Responder::new();
    let resp = responder.respond(&req).unwrap().expect("getMediaInfo 应有应答");
    assert_eq!(resp.command_id, 27);
    assert_eq!(resp.outer_type, 4);
    let v = resp.json().unwrap();
    let mi = &v["mediaInfo"];
    // 紧凑版：媒体元数据字段全部保留；6 个值为 0 的占位能力标志被砍以压进 wire_body 255 上限。
    for key in ["mediaInfoEx", "mediaMetaData", "sourceName", "alonePlayCapacity",
                "deviceType", "model", "support"] {
        assert!(!mi[key].is_null(), "应答缺字段 {key}");
    }
    for key in ["canHeadsetCtrl", "canRevCtrl", "needAblum", "needLrc", "needPos", "romVersion"] {
        assert!(mi[key].is_null(), "占位字段应已从紧凑版移除 {key}");
    }
    for key in ["mTitle", "mArtist", "mDuration", "mPosition", "mCoverUrl"] {
        assert!(!mi["mediaMetaData"][key].is_null(), "应答缺 meta 字段 {key}");
    }
}

/// 抓包里其余真实 JSON 请求都能分类并得到对应 cid 的应答。
#[test]
fn fixture_json_commands_are_dispatched() {
    let rows = fixture();
    let cases: Vec<(u64, u64, command::Command, u16)> = vec![
        (225, 22, command::Command::GetState, 23),
        (218, 88, command::Command::IsSameAccount, 89),
        (220, 88, command::Command::CanAlonePlayCtrl, 89),
    ];
    let mut responder = Responder::new();
    responder.set_same_account(false);
    for (seq, cid, expected_cmd, expected_reply_cid) in cases {
        let r = by_seq_cid_dir(seq, cid, "in", &rows);
        let payload = r["payload_utf8"].as_str().unwrap().as_bytes().to_vec();
        let req = ControlFrame { outer_type: r["outer_type"].as_u64().unwrap() as u8, command_id: cid as u16, body: payload };
        assert_eq!(command::classify(req.json().as_ref()), Some(expected_cmd));
        let resp = responder.respond(&req).unwrap().unwrap();
        assert_eq!(resp.command_id, expected_reply_cid);
    }
    let same = responder.respond(&ControlFrame {
        outer_type: 0,
        command_id: 88,
        body: br#"{"isSameAccount":0}"#.to_vec(),
    }).unwrap().unwrap();
    assert_eq!(same.json().unwrap()["isSameAccount"], 0);
    responder.set_same_account(true);
    let same2 = responder.respond(&ControlFrame {
        outer_type: 0,
        command_id: 88,
        body: br#"{"isSameAccount":1}"#.to_vec(),
    }).unwrap().unwrap();
    assert_eq!(same2.json().unwrap()["isSameAccount"], 1);
}

/// 二进制 body / 未知命令返回 None 并计数（不 panic）。
#[test]
fn unknown_commands_are_counted() {
    let mut r = Responder::new();
    let before = r.unknown_count();
    let bin = ControlFrame { outer_type: 0, command_id: 53, body: hex_decode("0000000001") };
    assert!(r.respond(&bin).unwrap().is_none());
    assert_eq!(r.unknown_count(), before + 1);
    let j = ControlFrame { outer_type: 0, command_id: 77, body: br#"{"futureCommand":1}"#.to_vec() };
    assert!(r.respond(&j).unwrap().is_none());
    assert_eq!(r.unknown_count(), before + 2);
}

/// 编解码往返：包裹里的 cid/outer 与明文 body 都保真。
#[test]
fn encode_decode_roundtrip() {
    let mut codec = FrameCodec::new(&[0x5Bu8; 32]).unwrap();
    let req = ControlFrame {
        outer_type: 4,
        command_id: 26,
        body: br#"{"getMediaInfo":"1"}"#.to_vec(),
    };
    let wire = codec.encode(&req).unwrap();
    assert_eq!(&wire[..2], &frame::OUTER_TAG);
    let (frames, used) = codec.decode(&wire).unwrap();
    assert_eq!(used, wire.len());
    assert_eq!(frames.len(), 1);
    assert_eq!(frames[0].outer_type, 4);
    assert_eq!(frames[0].command_id, 26);
    assert_eq!(frames[0].json().unwrap(), req.json().unwrap());
    assert_eq!(codec.anomaly_count(), 0);
}

/// 截断输入不报错；未知 magic 跳过 1 字节重同步。
#[test]
fn decode_tolerance() {
    let mut codec = FrameCodec::new(&[7u8; 16]).unwrap();
    let (f, used) = codec.decode(&[0x24, 0x00, 0x1a]).unwrap();
    assert!(f.is_empty());
    assert_eq!(used, 0); // 截断的包裹：不消耗

    let mut stream = vec![0xAAu8]; // 1 字节垃圾
    let req = ControlFrame { outer_type: 0, command_id: 26, body: Vec::new() };
    stream.extend(codec.encode(&req).unwrap());
    let (frames, used) = codec.decode(&stream).unwrap();
    assert_eq!(used, stream.len());
    assert_eq!(frames.len(), 1);
    assert_eq!(frames[0].command_id, 26);
}

/// 会话密钥长度校验。
#[test]
fn codec_rejects_bad_key_length() {
    assert!(FrameCodec::new(&[0u8; 15]).is_err());
    assert!(FrameCodec::new(&[0u8; 16]).is_ok());
    assert!(FrameCodec::new(&[0u8; 24]).is_ok());
    assert!(FrameCodec::new(&[0u8; 32]).is_ok());
}

/// 抓包里 mid4 每帧不同（初步观察，用真实 header 证明）。
#[test]
fn fixture_mids_are_distinct() {
    let rows = fixture();
    let mut mids = HashMap::new();
    for r in &rows {
        let Some(hex) = r["wire_body_hex"].as_str() else { continue };
        if hex.is_empty() { continue; }
        let (h, _) = frame::parse_wire_header(&hex_decode(hex)).unwrap();
        *mids.entry(hex_encode(&h.mid)).or_insert(0) += 1;
    }
    assert!(mids.len() > 40, "mid 应几乎每帧不同, 实际不同值 {} 个", mids.len());
}

fn hex_encode(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}
