//! 命令识别：从 `ControlFrame.body` 的 JSON 里识别请求类型。
//!
//! 只覆盖抓包里**确实出现过**的四个请求键；字段名来自 fixture 的
//! `payload_utf8` 与第三方二进制字符串样本（§3.4），不假设未知命令的语义。
//! 解析失败一律返回 `None`/明确错误，不 panic。

use serde_json::Value;

/// 抓包中出现的命令 ID（u16）。请求/应答成对，应答 cid = 请求 cid + 1。
pub mod cid {
    pub const GET_MEDIA_INFO: u16 = 26;
    pub const MEDIA_INFO_REPLY: u16 = 27;
    pub const GET_STATE: u16 = 22;
    pub const STATE_REPLY: u16 = 23;
    pub const CAN_ALONE_PLAY_CTRL: u16 = 88;
    pub const ALONE_PLAY_REPLY: u16 = 89;
    pub const IS_SAME_ACCOUNT: u16 = 88; // 与 canAlonePlayCtrl 共用 cid 88，靠 JSON 键区分
    pub const KEEPALIVE_52: u16 = 52;
    pub const KEEPALIVE_53: u16 = 53;
    pub const KEEPALIVE_14: u16 = 14;
    pub const KEEPALIVE_15: u16 = 15;
}

/// outer_type 实测值。
pub mod outer {
    pub const NORMAL: u8 = 0;
    pub const EXTENDED: u8 = 4; // getMediaInfo / getState 出现在此 outer
}

/// 已识别的请求种类。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Command {
    GetMediaInfo,
    GetState,
    IsSameAccount,
    CanAlonePlayCtrl,
}

impl Command {
    /// 期望的请求 command_id（未验证的组合返回 None）。
    pub fn expected_cid(self) -> Option<u16> {
        match self {
            Self::GetMediaInfo => Some(cid::GET_MEDIA_INFO),
            Self::GetState => Some(cid::GET_STATE),
            Self::IsSameAccount | Self::CanAlonePlayCtrl => Some(cid::CAN_ALONE_PLAY_CTRL),
        }
    }
}

/// 从已解密的 body 里识别请求。body 不是 JSON 或没有已知键时返回 None。
pub fn classify(body_json: Option<&Value>) -> Option<Command> {
    let obj = body_json?.as_object()?;
    if obj.contains_key("getMediaInfo") {
        Some(Command::GetMediaInfo)
    } else if obj.contains_key("getState") {
        Some(Command::GetState)
    } else if obj.contains_key("isSameAccount") {
        Some(Command::IsSameAccount)
    } else if obj.contains_key("canAlonePlayCtrl") {
        Some(Command::CanAlonePlayCtrl)
    } else {
        None
    }
}

/// 把 body 解析为 JSON；非 UTF-8 或非法 JSON 返回 None（不 panic）。
pub fn parse_json(body: &[u8]) -> Option<Value> {
    serde_json::from_slice(body).ok()
}

/// 从 JSON 值里取「请求开关」的展示值（"1" / 0 等），仅用于日志/诊断。
pub fn request_flag(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        Value::Bool(b) => b.to_string(),
        _ => String::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classify_fixture_keys() {
        let g = parse_json(br#"{"getMediaInfo":"1"}"#).unwrap();
        assert_eq!(classify(Some(&g)), Some(Command::GetMediaInfo));
        let s = parse_json(br#"{"getState":"1"}"#).unwrap();
        assert_eq!(classify(Some(&s)), Some(Command::GetState));
        let a = parse_json(br#"{"isSameAccount":0}"#).unwrap();
        assert_eq!(classify(Some(&a)), Some(Command::IsSameAccount));
        let c = parse_json(br#"{"canAlonePlayCtrl":"1"}"#).unwrap();
        assert_eq!(classify(Some(&c)), Some(Command::CanAlonePlayCtrl));
    }

    #[test]
    fn binary_body_is_not_json() {
        assert_eq!(parse_json(&[0, 0, 0, 0, 3]), None);
        assert_eq!(classify(None), None);
    }
}
