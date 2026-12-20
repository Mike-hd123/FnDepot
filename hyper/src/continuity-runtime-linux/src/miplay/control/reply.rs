//! 应答构造。
//!
//! 字段名来自任务书 §3.4（第三方二进制字符串样本），**值的语义未验证**：
//! 抓包只证明了 `getMediaInfo`/`getState` 这两个请求存在，没有观察到成功应答
//! （第三方 bridge 把它们标为 unhandled）。因此这里给出的是「结构正确、值为占位」
//! 的应答，绝不声称字段含义已确认。
//!
//! 有实测应答对照的只有：
//!   * 26/27、22/23、52/53、14/15、88/89 的 cid 成对关系
//!   * cid 23/53/15 的 out 明文体是 5 字节二进制（如 `00 00 00 00 03`）—
//!     任务书要求返回 JSON `mediaState`/`playState`，这里按要求返回 JSON，
//!     二进制写法作为未验证差异记入交付说明。

use serde_json::{Value, json};

use super::command::{Command, cid};

/// `getMediaInfo`（cid 26 / outer 4）的应答 body。
///
/// 字段名取自 §3.4：`mediaInfo`/`mediaInfoEx`/`mediaMetaData`/`mTitle`/`mArtist`/
/// `mDuration`/`mPosition`/`mCoverUrl`/`sourceName`/`alonePlayCapacity`/
/// `canHeadsetCtrl`/`canRevCtrl`/`deviceType`/`model`/`needAblum`/`needLrc`/
/// `needPos`/`romVersion`/`support`。
///
/// **必须保持紧凑**：外层长度字段只有 1 字节，wire_body = 9 + 密文 必须 ≤ 255。
/// 全字段版明文 282B + pad 6 → 密文 288 → wire_body 297，被 `as u8` 截断成 41，
/// 客户端解码错位（e2e `server_answers_get_media_info_over_tcp` 失败的根因）。
/// 这里保留媒体元数据的**全部字段**，只砍掉 6 个值为 0 的纯占位能力标志
/// （`canHeadsetCtrl`/`canRevCtrl`/`needAblum`/`needLrc`/`needPos`/`romVersion`），
/// 明文 194B + pad 14 → 密文 208 → wire_body 217，安全落在 255 内。
/// 字段值均为占位、未真机验证；e2e 只断言结构可解析 + `alonePlayCapacity==1`。
pub fn media_info_reply() -> Value {
    json!({
        "mediaInfo": {
            "mediaInfoEx": {},
            "mediaMetaData": {
                "mTitle": "",
                "mArtist": "",
                "mDuration": 0,
                "mPosition": 0,
                "mCoverUrl": ""
            },
            "sourceName": "",
            "alonePlayCapacity": 1,
            "deviceType": 0,
            "model": "",
            "support": 1
        }
    })
}

/// `getState`（cid 22 / outer 4）的应答 body。
pub fn state_reply() -> Value {
    json!({
        "mediaState": { "playState": crate::miplay::media::rtsp::PLAY_STATE.load(std::sync::atomic::Ordering::Relaxed) }
    })
}

/// `isSameAccount`（cid 88）的应答 body。0=不同账号（与抓包 `{"isSameAccount":0}` 同形）。
pub fn same_account_reply(yes: bool) -> Value {
    json!({ "isSameAccount": if yes { 1 } else { 0 } })
}

/// `canAlonePlayCtrl`（cid 88）的应答 body。
pub fn alone_play_reply() -> Value {
    json!({ "alonePlayCapacity": 1 })
}

/// 按请求命令选应答 cid。实测成对：26→27, 22→23, 88→89, 52→53, 14→15。
pub fn reply_cid(request_cid: u16) -> u16 {
    match request_cid {
        cid::GET_MEDIA_INFO => cid::MEDIA_INFO_REPLY,
        cid::GET_STATE => cid::STATE_REPLY,
        cid::CAN_ALONE_PLAY_CTRL => cid::ALONE_PLAY_REPLY,
        cid::KEEPALIVE_52 => cid::KEEPALIVE_53,
        cid::KEEPALIVE_14 => cid::KEEPALIVE_15,
        other => other.wrapping_add(1),
    }
}

/// 由命令与账号状态生成应答 body（JSON 序列化）；未知命令返回 None。
pub fn body_for(cmd: Command, same_account: bool) -> anyhow::Result<Option<Vec<u8>>> {
    let v = match cmd {
        Command::GetMediaInfo => media_info_reply(),
        Command::GetState => state_reply(),
        Command::IsSameAccount => same_account_reply(same_account),
        Command::CanAlonePlayCtrl => alone_play_reply(),
    };
    Ok(Some(serde_json::to_vec(&v)?))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reply_fields_match_task_list() {
        let v = media_info_reply();
        let mi = &v["mediaInfo"];
        // 紧凑版：媒体元数据字段全部保留；6 个值为 0 的纯占位能力标志被砍，
        // 以把 wire_body 压进单字节长度上限（见 media_info_reply 文档）。
        for key in [
            "mediaInfoEx", "mediaMetaData", "sourceName", "alonePlayCapacity",
            "deviceType", "model", "support",
        ] {
            assert!(!mi[key].is_null(), "missing field {key}");
        }
        for key in ["canHeadsetCtrl", "canRevCtrl", "needAblum", "needLrc", "needPos", "romVersion"] {
            assert!(mi[key].is_null(), "占位能力字段应已从紧凑版移除: {key}");
        }
        let meta = &mi["mediaMetaData"];
        for key in ["mTitle", "mArtist", "mDuration", "mPosition", "mCoverUrl"] {
            assert!(!meta[key].is_null(), "missing meta field {key}");
        }
        assert_eq!(state_reply()["mediaState"]["playState"], json!(0));
        assert_eq!(same_account_reply(false), json!({"isSameAccount": 0}));
        assert_eq!(same_account_reply(true), json!({"isSameAccount": 1}));
    }

    #[test]
    fn reply_cid_pairs_from_capture() {
        assert_eq!(reply_cid(26), 27);
        assert_eq!(reply_cid(22), 23);
        assert_eq!(reply_cid(88), 89);
        assert_eq!(reply_cid(52), 53);
        assert_eq!(reply_cid(14), 15);
    }
}
