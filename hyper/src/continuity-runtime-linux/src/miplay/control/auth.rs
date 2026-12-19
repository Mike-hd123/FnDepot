//! SafetyAuth：8899 控制通道的 `cmd 2` / `cmd 3` 认证（challenge-response）。
//!
//! 协议（真机两次投流验证，见 `docs/miplay-native-protocol.md` 第 11.6 节）：
//!
//! ```text
//! 0x1401 (cmd 0/1)  能力协商，明文，带 authAlgorithmTypes / authKeyTypes
//! 0x1402 (cmd 2)    双方各自发 {"authMsg": "<32 hex 随机>"}（加密）
//! 0x1403 (cmd 3)    回 {"authMsgAck": hex(HMAC(authKey, 对方authMsg)), "result": "0"}
//! ```
//!
//! - `authMsg` 是 32 个 hex 字符的随机串
//! - `authMsgAck` = `hex(HMAC(authKey 的 32 个 ASCII 字节, 对方 authMsg 的 ASCII 字节))`
//! - 哈希算法由 cmd 0/1 协商出的 `authAlgorithmType` 决定：`1=MD5`、`2=SHA1`、`4=SHA256`
//! - 本端发 cmd 3 时 `result` 必须为 `"0"`
//!
//! 验证数据（run2）：
//!
//! ```text
//! authKey      = 24973c51dad2269c0a2322a9d288bf98
//! own authMsg  = 3e94fe0be218d1057eafcef534de7eff
//! HMAC-SHA256  = 45dd43f370cce21956b11d19cc9e5ce6a26983138b91c14b964f46ad386bfd3e
//! ```
//!
//! 与真机 `expected_auth_ack` 逐字节一致。

use anyhow::{anyhow, Result};
use hmac::{Hmac, Mac};
use md5::Md5;
use rand::RngCore;
use sha1::Sha1;
use sha2::Sha256;

/// 哈希算法编号：MD5。
pub const ALG_MD5: u8 = 1;
/// 哈希算法编号：SHA1。
pub const ALG_SHA1: u8 = 2;
/// 哈希算法编号：SHA256（真机协商结果就是这个）。
pub const ALG_SHA256: u8 = 4;

/// 生成一个 32 个 hex 字符的随机 authMsg。
pub fn random_auth_message() -> String {
    let mut buf = [0u8; 16];
    rand::thread_rng().fill_bytes(&mut buf);
    to_hex(&buf)
}

fn to_hex(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

/// 计算 `authMsgAck`。
///
/// `auth_key` 是 32 个 hex 字符的字符串，**它的 ASCII 字节直接当 HMAC key**；
/// `peer_auth_message` 同样取其 ASCII 字节作为消息。
pub fn compute_ack(auth_key: &str, peer_auth_message: &str, algorithm: u8) -> Result<String> {
    anyhow::ensure!(!auth_key.is_empty(), "authKey 为空");
    anyhow::ensure!(!peer_auth_message.is_empty(), "对方 authMsg 为空");
    let key = auth_key.as_bytes();
    let msg = peer_auth_message.as_bytes();
    let hex = match algorithm {
        ALG_MD5 => {
            let mut mac = <Hmac<Md5> as Mac>::new_from_slice(key)
                .map_err(|e| anyhow!("HMAC-MD5 初始化失败：{e}"))?;
            mac.update(msg);
            to_hex(&mac.finalize().into_bytes())
        }
        ALG_SHA1 => {
            let mut mac = <Hmac<Sha1> as Mac>::new_from_slice(key)
                .map_err(|e| anyhow!("HMAC-SHA1 初始化失败：{e}"))?;
            mac.update(msg);
            to_hex(&mac.finalize().into_bytes())
        }
        ALG_SHA256 => {
            let mut mac = <Hmac<Sha256> as Mac>::new_from_slice(key)
                .map_err(|e| anyhow!("HMAC-SHA256 初始化失败：{e}"))?;
            mac.update(msg);
            to_hex(&mac.finalize().into_bytes())
        }
        other => return Err(anyhow!("不支持的 authAlgorithmType：{other}")),
    };
    Ok(hex)
}

/// 认证会话状态。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AuthStage {
    /// 还没发 challenge。
    Idle,
    /// 已发出自己的 authMsg，等对方的 authMsg + authMsgAck。
    Challenged,
    /// 双方认证完成。
    Established,
}

/// 服务端认证状态机。
#[derive(Debug, Clone)]
pub struct AuthState {
    stage: AuthStage,
    /// 本端发出的 authMsg。
    own_auth_message: String,
    /// 对方发来的 authMsg。
    peer_auth_message: Option<String>,
    /// 从 cmd 0/1 协商得到的算法编号。
    algorithm: u8,
    /// 已完成的校验次数（便于观测）。
    verified: u32,
}

impl AuthState {
    pub fn new(algorithm: u8) -> Self {
        Self {
            stage: AuthStage::Idle,
            own_auth_message: String::new(),
            peer_auth_message: None,
            algorithm,
            verified: 0,
        }
    }

    pub fn stage(&self) -> &AuthStage {
        &self.stage
    }

    pub fn algorithm(&self) -> u8 {
        self.algorithm
    }

    pub fn own_auth_message(&self) -> &str {
        &self.own_auth_message
    }

    pub fn peer_auth_message(&self) -> Option<&str> {
        self.peer_auth_message.as_deref()
    }

    /// 生成并记下自己的 authMsg，返回要发出去的 JSON 载荷（`{"authMsg": "..."}`）。
    pub fn start_challenge(&mut self) -> Vec<u8> {
        self.own_auth_message = random_auth_message();
        self.stage = AuthStage::Challenged;
        auth_msg_payload(&self.own_auth_message)
    }

    /// 处理对方发来的 cmd 2 载荷（`{"authMsg": "..."}`）。
    ///
    /// 返回 `Ok(true)` 表示解析成功；`Ok(false)` 表示载荷不是 authMsg 帧。
    pub fn on_peer_auth_message(&mut self, payload: &[u8]) -> Result<bool> {
        let Ok(v) = serde_json::from_slice::<serde_json::Value>(payload) else {
            return Ok(false);
        };
        let Some(msg) = v.get("authMsg").and_then(|x| x.as_str()) else {
            return Ok(false);
        };
        self.peer_auth_message = Some(msg.to_owned());
        if self.stage == AuthStage::Idle {
            // 对方先发 challenge：本端也需要生成自己的
            self.own_auth_message = random_auth_message();
            self.stage = AuthStage::Challenged;
        }
        Ok(true)
    }

    /// 本端应答对方的 authMsg：算出 `authMsgAck` 并编成 cmd 3 的载荷。
    pub fn build_ack_payload(&mut self, auth_key: &str) -> Result<Vec<u8>> {
        let peer = self
            .peer_auth_message
            .clone()
            .ok_or_else(|| anyhow!("还没收到对方的 authMsg，无法应答"))?;
        let ack = compute_ack(auth_key, &peer, self.algorithm)?;
        Ok(ack_payload(&ack))
    }

    /// 校验对方回给本端 authMsg 的 ack（`{"authMsgAck": "...", "result": "0"}`）。
    ///
    /// 通过后进入 `Established`。
    pub fn verify_peer_ack(&mut self, auth_key: &str, payload: &[u8]) -> Result<bool> {
        let Ok(v) = serde_json::from_slice::<serde_json::Value>(payload) else {
            return Ok(false);
        };
        let Some(ack) = v.get("authMsgAck").and_then(|x| x.as_str()) else {
            return Ok(false);
        };
        anyhow::ensure!(
            !self.own_auth_message.is_empty(),
            "还没发出自己的 authMsg，无法校验对方 ack"
        );
        let expected = compute_ack(auth_key, &self.own_auth_message, self.algorithm)?;
        if ack.eq_ignore_ascii_case(&expected) {
            self.verified += 1;
            self.stage = AuthStage::Established;
            Ok(true)
        } else {
            Ok(false)
        }
    }
}

fn auth_msg_payload(msg: &str) -> Vec<u8> {
    format!("{{\n\t\"authMsg\": \"{msg}\" \n}} \n").into_bytes()
}

fn ack_payload(ack: &str) -> Vec<u8> {
    format!("{{\n\t\"authMsgAck\": \"{ack}\",\n\t\"result\": \"0\" \n}} \n").into_bytes()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 两次真机投流的 authMsgAck 都逐字节复现。
    #[test]
    fn reproduces_real_auth_acks() {
        // run1
        let ak = "40b5111a1ad5d58202b210ecfd47b95f";
        let own = "7ffbfebc38cc6438cb990736cd5e1aec";
        assert_eq!(
            compute_ack(ak, own, ALG_SHA256).unwrap(),
            "69147aafdbc9e849b60b738f2e4011059cad9ce0bf2753c9c6e5186ce65efb03"
        );

        // run2
        let ak = "24973c51dad2269c0a2322a9d288bf98";
        let own = "3e94fe0be218d1057eafcef534de7eff";
        assert_eq!(
            compute_ack(ak, own, ALG_SHA256).unwrap(),
            "45dd43f370cce21956b11d19cc9e5ce6a26983138b91c14b964f46ad386bfd3e"
        );
    }

    #[test]
    fn algorithm_selects_hash() {
        let ak = "24973c51dad2269c0a2322a9d288bf98";
        let msg = "3e94fe0be218d1057eafcef534de7eff";
        assert_eq!(compute_ack(ak, msg, ALG_MD5).unwrap().len(), 32);
        assert_eq!(compute_ack(ak, msg, ALG_SHA1).unwrap().len(), 40);
        assert_eq!(compute_ack(ak, msg, ALG_SHA256).unwrap().len(), 64);
        assert!(compute_ack(ak, msg, 9).is_err());
    }

    #[test]
    fn full_challenge_response_flow() {
        let ak = "24973c51dad2269c0a2322a9d288bf98";
        // 本端（服务端）
        let mut srv = AuthState::new(ALG_SHA256);
        let own_payload = srv.start_challenge();
        assert_eq!(srv.stage(), &AuthStage::Challenged);
        let own = srv.own_auth_message().to_owned();
        assert_eq!(own.len(), 32);

        // 模拟手机：发自己的 authMsg，并对本端 authMsg 回 ack
        let peer_msg = "10fa63500f9f763a6448e8167a2d32ca";
        assert!(
            srv.on_peer_auth_message(format!("{{\"authMsg\":\"{peer_msg}\"}}").as_bytes())
                .unwrap()
        );
        assert_eq!(srv.peer_auth_message(), Some(peer_msg));

        let ack_payload = srv.build_ack_payload(ak).unwrap();
        let v: serde_json::Value = serde_json::from_slice(&ack_payload).unwrap();
        assert_eq!(v["result"], "0");
        assert_eq!(v["authMsgAck"].as_str().unwrap().len(), 64);

        // 手机对本端 authMsg 的应答
        let phone_ack = compute_ack(ak, &own, ALG_SHA256).unwrap();
        let payload = format!("{{\"authMsgAck\":\"{phone_ack}\",\"result\":\"0\"}}");
        assert!(srv.verify_peer_ack(ak, payload.as_bytes()).unwrap());
        assert_eq!(srv.stage(), &AuthStage::Established);

        // 校验载荷里的 JSON 结构
        let s = String::from_utf8(own_payload).unwrap();
        assert!(s.contains("\"authMsg\""));
    }

    #[test]
    fn rejects_wrong_ack() {
        let ak = "24973c51dad2269c0a2322a9d288bf98";
        let mut srv = AuthState::new(ALG_SHA256);
        srv.start_challenge();
        let bad = "0".repeat(64);
        let payload = format!("{{\"authMsgAck\":\"{bad}\",\"result\":\"0\"}}");
        assert!(!srv.verify_peer_ack(ak, payload.as_bytes()).unwrap());
        assert_eq!(srv.stage(), &AuthStage::Challenged);
    }

    #[test]
    fn non_auth_payload_is_ignored() {
        let mut srv = AuthState::new(ALG_SHA256);
        assert!(!srv.on_peer_auth_message(b"{\"foo\":1}").unwrap());
        assert!(!srv.on_peer_auth_message(b"not json").unwrap());
    }

    #[test]
    fn random_messages_differ() {
        let a = random_auth_message();
        let b = random_auth_message();
        assert_eq!(a.len(), 32);
        assert_ne!(a, b);
        assert!(a.chars().all(|c| c.is_ascii_hexdigit()));
    }
}
