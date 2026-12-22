//! 小爱音箱云端控制（MiNA / micoapi）。
//!
//! 音箱自己拉流播放靠的是云端下发：这里给云端一个 URL，云端再让音箱去取。
//! 需要 `sid=micoapi` 的 serviceToken —— 由账号级 passToken 派生（见 account.rs）。
//!
//! 两条下发路径：
//! - `player_play_url`：老硬件，直接给 URL
//! - `player_play_music`：新硬件（如家庭屏Mini x4b），要包一层曲目结构

use crate::{account::Session, http};
use serde_json::{json, Value};

const BASE: &str = "https://api2.mina.mi.com";
const UA: &str = "MiHome/6.0 (Linux; Android 10)";
/// 触屏音箱显示封面/歌词用的兜底曲目 id（石进《夜的钢琴曲五》）
pub const DEFAULT_AUDIO_ID: &str = "1674538785546746632";
const DEFAULT_CP_ID: &str = "355454500";

/// 给每台音箱一个**独立**的 audio_id（对齐 MixPlay `audio_id_for`）。
///
/// 小米妙播按 audio_id 归组：多台共用同一个 audio_id 时，云端会把它们
/// 合成一个播放组，只有先开播的那台真正出声，其余设备 `player_get_status`
/// 显示"播放中"、position 也在走，但不出声。这里按 deviceID 派生一个
/// 稳定的 19 位数字，保证同一台设备每次一致、不同设备互不相同。
pub fn audio_id_for(device_id: &str) -> String {
    let digits: String = device_id.chars().filter(|c| c.is_ascii_digit()).collect();
    let did = if digits.is_empty() { "0".to_owned() } else { digits };
    let padded = format!("{:0>17}", did);
    let mut aid = format!("15{padded}");
    aid.truncate(19);
    aid
}

/// 云端是否接受（ubus 回包 code=0）
fn code_ok(value: &Value) -> bool {
    value.get("code").and_then(Value::as_i64).unwrap_or(-1) == 0
}

pub struct Mina {
    pub user_id: String,
    pub service_token: String,
}

impl Mina {
    pub fn from_session(session: &Session) -> anyhow::Result<Self> {
        anyhow::ensure!(
            session.sid == "micoapi",
            "会话 sid 必须是 micoapi（当前 {}），先跑 mint 换令牌",
            session.sid
        );
        Ok(Self {
            user_id: session.user_id.clone(),
            service_token: session.service_token.clone(),
        })
    }

    fn cookies(&self) -> String {
        format!("userId={}; serviceToken={}", self.user_id, self.service_token)
    }

    fn request_id() -> String {
        use rand::{distributions::Alphanumeric, Rng};
        let tail: String = rand::thread_rng()
            .sample_iter(&Alphanumeric)
            .take(30)
            .map(char::from)
            .collect();
        format!("app_ios_{tail}")
    }

    fn get(&self, path: &str) -> anyhow::Result<Value> {
        let url = format!("{BASE}{path}{}requestId={}", if path.contains('?') { "&" } else { "?" }, Self::request_id());
        let cookie = self.cookies();
        let response = http::request(&url, None, &[("Cookie", &cookie), ("User-Agent", UA)], 20)?;
        anyhow::ensure!(response.status == 200, "MiNA GET {path} HTTP {}", response.status);
        Ok(serde_json::from_slice(&response.body)?)
    }

    /// MiNA 的 ubus 只吃 form 编码（aiohttp 传 dict 就是 form），不是 JSON body。
    fn post_form(&self, path: &str, fields: &[(&str, String)]) -> anyhow::Result<Value> {
        let url = format!("{BASE}{path}");
        let cookie = self.cookies();
        let body = url::form_urlencoded::Serializer::new(String::new())
            .extend_pairs(fields.iter().map(|(k, v)| (*k, v.as_str())))
            .finish();
        let response = http::request(
            &url,
            Some(body.as_bytes()),
            &[
                ("Cookie", &cookie),
                ("User-Agent", UA),
                ("Content-Type", "application/x-www-form-urlencoded"),
            ],
            25,
        )?;
        anyhow::ensure!(
            response.status == 200,
            "MiNA POST {path} HTTP {}：{}",
            response.status,
            String::from_utf8_lossy(&response.body)
        );
        Ok(serde_json::from_slice(&response.body)?)
    }

    /// 调音箱上的一个 ubus 方法，返回云端给的完整结果。
    pub fn ubus(&self, device_id: &str, method: &str, path: &str, message: &Value) -> anyhow::Result<Value> {
        self.post_form(
            "/remote/ubus",
            &[
                ("deviceId", device_id.to_owned()),
                ("message", message.to_string()),
                ("method", method.to_owned()),
                ("path", path.to_owned()),
                ("requestId", Self::request_id()),
            ],
        )
    }

    /// 账号下的音箱列表。
    pub fn device_list(&self) -> anyhow::Result<Vec<Value>> {
        let value = self.get("/admin/v2/device_list?master=0")?;
        anyhow::ensure!(value.get("code").and_then(Value::as_i64).unwrap_or(1) == 0, "device_list: {value}");
        Ok(value
            .get("data")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default())
    }

    /// 让音箱去拉 `url` 播放。
    ///
    /// 实测：`player_play_music` 触屏（x4b）和非触屏（oh2）都吃，`player_play_url`
    /// 只有部分型号响应。所以先走 music，云端明确拒绝再退回 url。
    pub fn play(&self, device_id: &str, url: &str, audio_id: &str) -> anyhow::Result<Value> {
        let music = self.play_by_music_url(device_id, url, audio_id)?;
        if code_ok(&music) {
            return Ok(music);
        }
        let fallback = self.play_by_url(device_id, url)?;
        if code_ok(&fallback) {
            return Ok(fallback);
        }
        anyhow::bail!("两条下发路径都被拒：music={music} url={fallback}")
    }

    pub fn play_by_url(&self, device_id: &str, url: &str) -> anyhow::Result<Value> {
        self.ubus(
            device_id,
            "player_play_url",
            "mediaplayer",
            &json!({ "url": url, "type": 1, "media": "app_ios" }),
        )
    }

    pub fn play_by_music_url(&self, device_id: &str, url: &str, audio_id: &str) -> anyhow::Result<Value> {
        let music = json!({
            "payload": {
                "audio_type": "",
                "audio_items": [{
                    "item_id": {
                        "audio_id": audio_id,
                        "cp": { "album_id": "-1", "episode_index": 0, "id": DEFAULT_CP_ID, "name": "xiaowei" }
                    },
                    "stream": { "url": url }
                }],
                "list_params": { "listId": "-1", "loadmore_offset": 0, "origin": "xiaowei", "type": "MUSIC" }
            },
            "play_behavior": "REPLACE_ALL"
        });
        self.ubus(
            device_id,
            "player_play_music",
            "mediaplayer",
            &json!({ "startaudioid": audio_id, "music": music.to_string() }),
        )
    }

    pub fn play_operation(&self, device_id: &str, action: &str) -> anyhow::Result<Value> {
        self.ubus(
            device_id,
            "player_play_operation",
            "mediaplayer",
            &json!({ "action": action, "media": "app_ios" }),
        )
    }

    /// 读播放状态（位置/音量），校时用。
    pub fn play_status(&self, device_id: &str) -> anyhow::Result<Value> {
        self.ubus(device_id, "player_get_play_status", "mediaplayer", &json!({ "media": "app_ios" }))
    }

    pub fn set_volume(&self, device_id: &str, volume: u32) -> anyhow::Result<Value> {
        self.ubus(
            device_id,
            "player_set_volume",
            "mediaplayer",
            &json!({ "volume": volume.min(100), "media": "app_ios" }),
        )
    }

    pub fn say(&self, device_id: &str, text: &str) -> anyhow::Result<Value> {
        self.ubus(device_id, "text_to_speech", "mibrain", &json!({ "text": text }))
    }
}

/// 一台设备是否匹配这个关键字：名字模糊、deviceID 精确、米家 did（miotDID）精确。
pub fn device_matches(device: &Value, needle: &str) -> bool {
    let field = |key: &str| device.get(key).and_then(Value::as_str).unwrap_or_default();
    if field("deviceID") == needle || field("miotDID") == needle {
        return true;
    }
    let needle = needle.to_ascii_lowercase();
    field("name").to_ascii_lowercase().contains(&needle)
}

/// 按关键字筛出所有匹配的设备（多台同时推流用）。
pub fn devices_matching<'a>(devices: &'a [Value], needle: &str) -> Vec<&'a Value> {
    devices
        .iter()
        .filter(|device| device_matches(device, needle))
        .collect()
}

/// 从 device_list 的结果里挑一台：按名字模糊匹配，找不到就用硬件型号。
pub fn pick_device<'a>(devices: &'a [Value], wanted: Option<&str>) -> anyhow::Result<&'a Value> {
    let matches = |device: &Value, needle: &str| device_matches(device, needle);
    if let Some(needle) = wanted {
        if let Some(found) = devices.iter().find(|d| matches(d, needle)) {
            return Ok(found);
        }
        // 也可能是直接传了 deviceID
        if let Some(found) = devices
            .iter()
            .find(|d| d.get("deviceID").and_then(Value::as_str) == Some(needle))
        {
            return Ok(found);
        }
        anyhow::bail!("没找到匹配 “{needle}” 的音箱");
    }
    devices.first().ok_or_else(|| anyhow::anyhow!("账号下没有音箱"))
}
