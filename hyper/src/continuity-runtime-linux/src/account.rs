//! Xiaomi account token exchange (passToken -> miconnect serviceToken) & Lyra certificate enrollment.
use crate::{http, private};
use aes_gcm::{Aes256Gcm, KeyInit, Nonce, aead::Aead};
use base64::{
    Engine as _,
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
};
use p256::{
    ecdsa::{Signature, SigningKey, signature::Signer},
    pkcs8::EncodePublicKey,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha1::Sha1;
use sha2::{Digest, Sha256};
use std::{
    path::Path,
    time::{SystemTime, UNIX_EPOCH},
};

#[derive(Clone, Serialize, Deserialize)]
pub struct Session {
    pub sid: String,
    #[serde(rename = "userId")]
    pub user_id: String,
    #[serde(rename = "cUserId")]
    pub c_user_id: String,
    pub ssecurity: String,
    #[serde(rename = "serviceToken")]
    pub service_token: String,
}

#[derive(Clone, Serialize, Deserialize)]
pub struct DeviceIdentity {
    #[serde(rename = "privateKey")]
    pub private_key: String,
    pub did: String,
}

fn timestamp() -> anyhow::Result<f64> {
    Ok(SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs_f64())
}

fn check_code(value: &Value) -> anyhow::Result<()> {
    let code = value
        .get("code")
        .and_then(Value::as_i64)
        .ok_or_else(|| anyhow::anyhow!("Account response has no code"))?;
    anyhow::ensure!(
        code == 0,
        "Account service response code {code}; details omitted"
    );
    Ok(())
}

pub fn json_response(bytes: &[u8]) -> anyhow::Result<Value> {
    let data = bytes.strip_prefix(b"&&&START&&&").unwrap_or(bytes);
    serde_json::from_slice(data).map_err(|_| anyhow::anyhow!("Invalid account JSON response"))
}

fn string<'a>(value: &'a Value, key: &str) -> anyhow::Result<&'a str> {
    value
        .get(key)
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| anyhow::anyhow!("Account response missing required field {key}"))
}

fn decimal(value: &Value) -> anyhow::Result<String> {
    match value {
        Value::Number(n) if n.is_i64() || n.is_u64() => Ok(n.to_string()),
        Value::String(s) if !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()) => Ok(s.clone()),
        _ => anyhow::bail!("Invalid account integer"),
    }
}

/// Exchange (userId, passToken) from Electron's Xiaomi SSO for an authenticated session.
///
/// passToken 是账号级凭据：同一个 passToken 可以为不同 sid 各换一张 serviceToken，
/// 比如 miconnect（澎湃互联自身）和 micoapi（小爱音箱播放）。
pub fn login_with_passtoken(
    user_id: &str,
    c_user_id: Option<&str>,
    pass_token: &str,
    sid: &str,
) -> anyhow::Result<Session> {
    let cookie = format!("userId={user_id}; passToken={pass_token}");
    let login_url = format!(
        "https://account.xiaomi.com/pass/serviceLogin?_locale=zh_CN&_snsNone=true&sid={sid}&_json=true"
    );
    let r = http::request(
        &login_url,
        None,
        &[
            ("Cookie", &cookie),
            ("User-Agent", "Mozilla/5.0 (X11; Linux x86_64) HyperConnect/2.0"),
        ],
        15,
    )?;
    anyhow::ensure!(r.status == 200, "serviceLogin HTTP status {}", r.status);
    let grant = json_response(&r.body)?;
    check_code(&grant)?;

    let mut resolved_c_uid = grant
        .get("cUserId")
        .and_then(Value::as_str)
        .map(str::to_owned)
        .or_else(|| c_user_id.map(str::to_owned));
    for (k, v) in r.cookies() {
        if k == "cUserId" && !v.is_empty() {
            resolved_c_uid = Some(v);
        }
    }

    let location = string(&grant, "location")?;
    let security = string(&grant, "ssecurity")?;
    let nonce_str = {
        let body_str = String::from_utf8_lossy(&r.body);
        // Extract exact raw integer literal for nonce to avoid f64 precision loss.
        if let Some(pos) = body_str.find("\"nonce\"") {
            let rest = &body_str[pos + 7..];
            let digits: String = rest
                .chars()
                .skip_while(|c| !c.is_ascii_digit())
                .take_while(|c| c.is_ascii_digit())
                .collect();
            if !digits.is_empty() {
                digits
            } else {
                decimal(&grant["nonce"])?
            }
        } else {
            decimal(&grant["nonce"])?
        }
    };

    let mut sts_url = url::Url::parse(location)?;
    let sign = STANDARD.encode(Sha1::digest(
        format!("nonce={nonce_str}&{security}").as_bytes(),
    ));
    sts_url.query_pairs_mut().append_pair("clientSign", &sign);

    let r2 = http::request(
        sts_url.as_str(),
        None,
        &[("User-Agent", "Mozilla/5.0 (X11; Linux x86_64) HyperConnect/2.0")],
        15,
    )?;
    anyhow::ensure!(r2.status == 200, "STS HTTP status {}", r2.status);
    let mut service_token = None;
    for (k, v) in r2.cookies() {
        if k == "serviceToken" && !v.is_empty() {
            service_token = Some(v);
        } else if k == "cUserId" && !v.is_empty() && resolved_c_uid.is_none() {
            resolved_c_uid = Some(v);
        }
    }
    let service_token = service_token
        .ok_or_else(|| anyhow::anyhow!("STS response did not set serviceToken cookie"))?;
    let c_uid = resolved_c_uid.ok_or_else(|| anyhow::anyhow!("Missing cUserId"))?;
    let uid = grant
        .get("userId")
        .and_then(|v| decimal(v).ok())
        .unwrap_or_else(|| user_id.to_owned());

    Ok(Session {
        sid: sid.into(),
        user_id: uid,
        c_user_id: c_uid,
        ssecurity: security.into(),
        service_token,
    })
}

fn encode(value: &str) -> String {
    value
        .bytes()
        .map(|b| {
            if b.is_ascii_alphanumeric() || b"-._~".contains(&b) {
                (b as char).to_string()
            } else {
                format!("%{b:02X}")
            }
        })
        .collect()
}

pub fn signed_query(
    path: &str,
    plaintext: &[u8],
    security: &[u8],
    nonce: &[u8; 12],
    salt: &str,
    iv: &[u8; 12],
) -> anyhow::Result<(Vec<u8>, [u8; 32])> {
    let mut material = security.to_vec();
    material.extend(nonce);
    let key: [u8; 32] = Sha256::digest(material).into();
    let cipher =
        Aes256Gcm::new_from_slice(&key).map_err(|_| anyhow::anyhow!("Invalid request key"))?;
    let mut encrypted = iv.to_vec();
    encrypted.extend(
        cipher
            .encrypt(Nonce::from_slice(iv), plaintext)
            .map_err(|_| anyhow::anyhow!("Request encryption failed"))?,
    );
    let data = STANDARD.encode(encrypted);
    let input = [
        "POST",
        path,
        &format!("data={data}"),
        &format!("rc4_hash__={salt}"),
        &STANDARD.encode(key),
    ]
    .join("&");
    let signature = STANDARD.encode(Sha256::digest(input.as_bytes()));
    let mut fields = [
        ("_nonce", STANDARD.encode(nonce)),
        ("data", data),
        ("rc4_hash__", salt.into()),
        ("signature", signature),
    ];
    fields.sort_unstable_by_key(|(k, _)| *k);
    Ok((
        fields
            .into_iter()
            .map(|(k, v)| format!("{k}={}", encode(&v)))
            .collect::<Vec<_>>()
            .join("&")
            .into_bytes(),
        key,
    ))
}

fn api(session: &Session, path: &str, plaintext: &[u8]) -> anyhow::Result<Value> {
    let mut nonce: [u8; 12] = private::random()?;
    nonce[8..].copy_from_slice(&((timestamp()? / 60.0) as u32).to_be_bytes());
    let salt = URL_SAFE_NO_PAD.encode(private::random::<8>()?);
    let security = STANDARD
        .decode(&session.ssecurity)
        .map_err(|_| anyhow::anyhow!("Invalid private security encoding"))?;
    let (body, key) = signed_query(
        path,
        plaintext,
        &security,
        &nonce,
        &salt,
        &private::random()?,
    )?;
    let cookie = format!(
        "serviceToken={}; cUserId={}",
        session.service_token, session.c_user_id
    );
    let r = http::request(
        &format!("https://idm.api.io.mi.com/app{path}"),
        Some(&body),
        &[
            ("User-Agent", "IDM"),
            ("Content-Type", "application/x-www-form-urlencoded"),
            ("X-XIAOMI-PROTOCAL-FLAG", "PROTOCAL-HTTPS"),
            ("MIOT-ENCRYPT-ALGORITHM", "ENCRYPT-AES"),
            ("SHA-ALGORITHM", "HASH-SHA256"),
            ("Cookie", &cookie),
        ],
        20,
    )?;
    anyhow::ensure!(r.status == 200, "Certificate HTTP status {}", r.status);
    let plain = match STANDARD.decode(r.body.trim_ascii()) {
        Ok(data) if data.len() >= 28 => Aes256Gcm::new_from_slice(&key)
            .unwrap()
            .decrypt(Nonce::from_slice(&data[..12]), &data[12..])
            .map_err(|_| anyhow::anyhow!("Certificate response authentication failed"))?,
        _ => r.body,
    };
    let result = json_response(&plain)?;
    check_code(&result)?;
    Ok(result)
}

pub fn account_certificate(session: &Session, output: &Path) -> anyhow::Result<()> {
    let result = api(
        session,
        "/appgateway/miot/miconnect_server/MiconnectService/common/lv2Cert",
        b"{}\n",
    )?;
    private::save(output, string(&result["result"], "cert")?.as_bytes())
}

fn der(tag: u8, contents: &[u8]) -> Vec<u8> {
    let mut out = vec![tag];
    if contents.len() < 128 {
        out.push(contents.len() as u8);
    } else {
        let n = contents.len().to_be_bytes();
        let start = n.iter().position(|&b| b != 0).unwrap();
        out.push(0x80 | (n.len() - start) as u8);
        out.extend(&n[start..]);
    }
    out.extend(contents);
    out
}

pub fn device_csr(identity: &DeviceIdentity, uid: &str) -> anyhow::Result<String> {
    let bytes = STANDARD.decode(&identity.private_key)?;
    let key = SigningKey::from_slice(&bytes)
        .map_err(|_| anyhow::anyhow!("Invalid private signing key"))?;
    let account_hash =
        URL_SAFE_NO_PAD.encode(Sha256::digest(format!("{}{uid}", identity.did).as_bytes()));
    let cn = format!("lyra.{account_hash}.{}.14", identity.did);
    let mut attributes = vec![6, 3, 0x55, 4, 3];
    attributes.extend(der(0x0c, cn.as_bytes()));
    let subject = der(0x30, &der(0x31, &der(0x30, &attributes)));
    let mut info = vec![2, 1, 0];
    info.extend(subject);
    let public =
        p256::PublicKey::from_sec1_bytes(key.verifying_key().to_encoded_point(false).as_bytes())?;
    info.extend(public.to_public_key_der()?.as_bytes());
    info.extend([0xa0, 0]);
    let info = der(0x30, &info);
    let signature: Signature = key.sign(&info);
    let mut request = info;
    request.extend([0x30, 0x0a, 6, 8, 0x2a, 0x86, 0x48, 0xce, 0x3d, 4, 3, 2]);
    let mut bits = vec![0];
    bits.extend(signature.to_der().as_bytes());
    request.extend(der(3, &bits));
    let encoded = STANDARD.encode(der(0x30, &request));
    Ok(format!(
        "-----BEGIN CERTIFICATE REQUEST-----\n{}\n-----END CERTIFICATE REQUEST-----\n",
        encoded
            .as_bytes()
            .chunks(64)
            .map(|c| std::str::from_utf8(c).unwrap())
            .collect::<Vec<_>>()
            .join("\n")
    ))
}

pub fn device_certificate(session: &Session, directory: &Path) -> anyhow::Result<()> {
    device_certificate_for(session, directory, directory)
}

/// 多账号：device.json（did + 私钥）留在数据根目录共享，证书写进账号自己的目录。
/// 每个账号各登记一张证书，CN 里的账号指纹不同，握手时按对端账号挑。
pub fn device_certificate_for(
    session: &Session,
    identity_dir: &Path,
    cert_dir: &Path,
) -> anyhow::Result<()> {
    std::fs::create_dir_all(cert_dir)?;
    let path = identity_dir.join("device.json");
    let identity: DeviceIdentity = if path.exists() {
        serde_json::from_slice(&std::fs::read(&path)?)?
    } else {
        let key = SigningKey::from_slice(&private::random::<32>()?)
            .map_err(|_| anyhow::anyhow!("Device key generation failed"))?;
        let identity = DeviceIdentity {
            private_key: STANDARD.encode(key.to_bytes()),
            did: URL_SAFE_NO_PAD.encode(private::random::<4>()?),
        };
        private::save(&path, &serde_json::to_vec(&identity)?)?;
        identity
    };
    let csr = device_csr(&identity, &session.user_id)?;
    private::save(&cert_dir.join("device.csr"), csr.as_bytes())?;
    let mut body = serde_json::to_vec(
        &json!({"did":identity.did,"deviceType":14,"csr":csr,"uniDid":"","preDid":"","preUid":0}),
    )?;
    body.push(b'\n');
    let result = api(
        session,
        "/appgateway/miot/miconnect_server/MiconnectService/common/lyra/getCert",
        &body,
    )?;
    private::save(
        &cert_dir.join("device-cert.pem"),
        string(&result["result"], "cert")?.as_bytes(),
    )
}

pub fn read_session(path: &Path) -> anyhow::Result<Session> {
    let session: Session = serde_json::from_slice(&std::fs::read(path)?)?;
    anyhow::ensure!(session.sid == "miconnect" && !session.user_id.is_empty());
    Ok(session)
}

/// 各 sid 的会话文件路径：miconnect 沿用旧的 session.json，其余用 session-<sid>.json。
pub fn session_path(directory: &Path, sid: &str) -> std::path::PathBuf {
    if sid == "miconnect" {
        directory.join("session.json")
    } else {
        directory.join(format!("session-{sid}.json"))
    }
}

/// 读指定 sid 的会话（多个服务可以并存，各存一份）。
pub fn read_session_for(path: &Path, sid: &str) -> anyhow::Result<Session> {
    let session: Session = serde_json::from_slice(&std::fs::read(path)?)?;
    anyhow::ensure!(
        session.sid == sid && !session.user_id.is_empty(),
        "session at {} is for sid={}",
        path.display(),
        session.sid
    );
    Ok(session)
}

// ── 多账号（2026-12-27）────────────────────────────────────────────────
// 一个进程同时持有多个小米账号：主账号沿用数据根目录（session.json /
// lv2-cert.pem / device-cert.pem，老布局不动），副账号各占 accounts/<uid>/。
// device.json（did + 私钥）留在根目录共享——同一台设备对不同账号分别登记证书，
// CN 里的账号指纹是 base64url(sha256(did + uid))，所以每账号一份证书即可。

/// 账号指纹：证书 CN 第 2 段就是它，握手时用来判断对端是否同账号。
pub fn expected_account_hash(did: &str, uid: &str) -> String {
    URL_SAFE_NO_PAD.encode(Sha256::digest(format!("{did}{uid}").as_bytes()))
}

/// uid 只能是纯数字，避免拿它拼路径时被穿越。
pub fn is_valid_uid(uid: &str) -> bool {
    !uid.is_empty() && uid.len() <= 32 && uid.bytes().all(|b| b.is_ascii_digit())
}

/// 一个已登录账号的证书位置。
#[derive(Clone, Debug)]
pub struct AccountRef {
    pub uid: String,
    pub dir: std::path::PathBuf,
}

impl AccountRef {
    pub fn lv2_cert(&self) -> std::path::PathBuf {
        self.dir.join("lv2-cert.pem")
    }

    pub fn device_cert(&self) -> std::path::PathBuf {
        self.dir.join("device-cert.pem")
    }

    pub fn session_file(&self) -> std::path::PathBuf {
        self.dir.join("session.json")
    }

    /// 证书齐了才算这个账号能在握手时被选出来。
    pub fn ready(&self) -> bool {
        self.lv2_cert().is_file() && self.device_cert().is_file()
    }

    /// 对端证书 CN 第 2 段是不是本账号：用「对端 did + 本账号 uid」重算指纹。
    /// 相等当且仅当对端 uid == 本账号 uid（对端用自己 did + 自己 uid 算的 CN）。
    pub fn matches_peer_hash(&self, peer_did: &str, peer_hash: &str) -> bool {
        expected_account_hash(peer_did, &self.uid) == peer_hash
    }
}

/// 副账号目录：accounts/<uid>/。
pub fn account_dir(data_dir: &Path, uid: &str) -> std::path::PathBuf {
    data_dir.join("accounts").join(uid)
}

/// 扫出所有可用副账号（目录名是 uid、证书齐全、session 里的 uid 对得上）。
pub fn list_accounts(data_dir: &Path) -> Vec<AccountRef> {
    let root = data_dir.join("accounts");
    let mut out = Vec::new();
    let Ok(entries) = std::fs::read_dir(&root) else {
        return out;
    };
    for entry in entries.flatten() {
        if !entry.file_type().map(|t| t.is_dir()).unwrap_or(false) {
            continue;
        }
        let uid = entry.file_name().to_string_lossy().into_owned();
        if !is_valid_uid(&uid) {
            continue;
        }
        let account = AccountRef {
            uid,
            dir: entry.path(),
        };
        if !account.ready() {
            continue;
        }
        // session 对不上（比如目录是从别处拷来的）就不算，免得拿错账号的证书去握手。
        match read_session(&account.session_file()) {
            Ok(session) if session.user_id == account.uid => out.push(account),
            _ => {}
        }
    }
    out.sort_by(|a, b| a.uid.cmp(&b.uid));
    out
}
