//! 账号级 passToken 的获取与保存。
//!
//! 小米的 passToken 是**账号级**凭据：拿一次，就能为不同服务（sid）分别换令牌。
//! 所以整个应用只需要一次扫码，之后 miconnect / micoapi 都从它派生。
//!
//! 扫码走小米的 longPolling 接口：先拿 loginUrl（二维码内容）+ lp，再轮询 lp 等确认。

use crate::{account, http};
use serde_json::Value;
use std::path::Path;

const ACCOUNT: &str = "https://account.xiaomi.com";
const UA: &str = "MiHome/6.0 (Linux; Android 10)";
/// 扫码用的 sid 用 mijia 即可：它只负责签出一张账号级 passToken
pub const QR_SID: &str = "mijia";

pub struct QrSession {
    /// 二维码内容，交给前端渲染
    pub login_url: String,
    /// 轮询用的长轮询 id
    pub lp: String,
}

fn parse_body(body: &[u8]) -> anyhow::Result<Value> {
    let text = String::from_utf8_lossy(body);
    let text = text.trim();
    let text = text.strip_prefix("&&&START&&&").unwrap_or(text);
    Ok(serde_json::from_str(text)?)
}

fn get(url: &str) -> anyhow::Result<Value> {
    let response = http::request(url, None, &[("User-Agent", UA)], 35)?;
    anyhow::ensure!(response.status == 200, "HTTP {} 来自 {url}", response.status);
    parse_body(&response.body)
}

/// 申请一张二维码。
pub fn start_qr() -> anyhow::Result<QrSession> {
    let value = get(&format!("{ACCOUNT}/longPolling/loginUrl?sid={QR_SID}&_json=true"))?;
    let login_url = value
        .get("loginUrl")
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow::anyhow!("响应里没有 loginUrl: {value}"))?
        .to_owned();
    let lp = value
        .get("lp")
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow::anyhow!("响应里没有 lp: {value}"))?
        .to_owned();
    Ok(QrSession { login_url, lp })
}

/// 轮询扫码结果：`Ok(Some((userId, passToken)))` 表示已确认。
pub fn poll_qr(lp: &str) -> anyhow::Result<Option<(String, String)>> {
    let value = get(&format!("{ACCOUNT}/longPolling/loginUrl?lp={lp}&_json=true"))?;
    let code = value.get("code").and_then(Value::as_i64).unwrap_or(-1);
    let user_id = value
        .get("userId")
        .or_else(|| value.get("pUserId"))
        .and_then(|v| v.as_str().map(str::to_owned).or_else(|| v.as_i64().map(|n| n.to_string())));
    let pass_token = value.get("passToken").and_then(Value::as_str).map(str::to_owned);
    match (code, user_id, pass_token) {
        (0, Some(user), Some(token)) => Ok(Some((user, token))),
        // 70016 / 70000 = 还没扫；0 但缺字段也当作还没好
        (70016 | 70000 | 0, _, _) => Ok(None),
        (87001 | 70014, _, _) => anyhow::bail!("二维码已过期，重新生成一张"),
        _ => anyhow::bail!("扫码失败：{value}"),
    }
}

/// 保存账号级 passToken（0600）。
pub fn save_pass_token(path: &Path, user_id: &str, pass_token: &str) -> anyhow::Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let payload = serde_json::json!({ "userId": user_id, "passToken": pass_token });
    std::fs::write(path, serde_json::to_vec_pretty(&payload)?)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))?;
    }
    Ok(())
}

pub fn load_pass_token(path: &Path) -> anyhow::Result<(String, String)> {
    let value: Value = serde_json::from_slice(&std::fs::read(path)?)?;
    let user_id = value
        .get("userId")
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow::anyhow!("{} 里没有 userId", path.display()))?
        .to_owned();
    let pass_token = value
        .get("passToken")
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow::anyhow!("{} 里没有 passToken", path.display()))?
        .to_owned();
    Ok((user_id, pass_token))
}

/// 用 passToken 换某个 sid 的会话并落盘。
pub fn mint_session(
    directory: &Path,
    user_id: &str,
    pass_token: &str,
    sid: &str,
) -> anyhow::Result<account::Session> {
    let session = account::login_with_passtoken(user_id, None, pass_token, sid)?;
    let path = account::session_path(directory, sid);
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    std::fs::write(&path, serde_json::to_vec_pretty(&session)?)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))?;
    }
    Ok(session)
}
