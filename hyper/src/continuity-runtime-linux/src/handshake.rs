//! Xiaomi Lyra authenticated KCP session handler for Linux.
use crate::{
    account, private,
    transport::Transport,
    wire::{self, integer, message},
};
use aes_gcm::{
    Aes256Gcm, Nonce,
    aead::{Aead, KeyInit},
};
use base64::{
    Engine,
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
};
use p256::{SecretKey, elliptic_curve::sec1::ToEncodedPoint};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    net::{SocketAddr, UdpSocket},
    path::PathBuf,
    sync::{
        Arc, RwLock,
        atomic::{AtomicBool, AtomicU8, Ordering},
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

pub struct SessionConfig {
    pub data_dir: PathBuf,
    pub receive_dir: PathBuf,
    /// 每个小米账号自己的接收目录（键 = 小米账号 uid）。
    /// 2026-12-27 多用户：一个 fnOS 用户绑一个小米账号，接收目录按用户分，
    /// 所以这里必须是共享可写的表——会话是长连接、按对端地址复用，
    /// 用值拷贝的话改了设置老会话还往旧目录写。
    pub receive_dirs: Arc<RwLock<HashMap<String, PathBuf>>>,
    pub session: account::Session,
    pub mitalk_id: Option<String>,
    /// 除主账号外的已登录账号（2026-12-27 多账号）。
    /// 主账号的证书仍在 data_dir 根目录，副账号在 accounts/<uid>/；
    /// 握手时按对端证书里的账号指纹挑一个能对上的账号回应。
    pub accounts: Vec<account::AccountRef>,
}

impl SessionConfig {
    /// 该小米账号的接收目录：表里有就用表里的，没有就回落到全局默认。
    pub fn receive_dir_for(&self, account_uid: &str) -> PathBuf {
        self.receive_dirs
            .read()
            .ok()
            .and_then(|m| m.get(account_uid).cloned())
            .unwrap_or_else(|| self.receive_dir.clone())
    }

    /// 本机所有可用于握手的账号，主账号排在最前。
    /// 主账号证书不全（还没登记）时自动跳过，副账号同理。
    pub fn local_accounts(&self) -> Vec<account::AccountRef> {
        let mut out = Vec::new();
        let primary = account::AccountRef {
            uid: self.session.user_id.clone(),
            dir: self.data_dir.clone(),
        };
        if account::is_valid_uid(&primary.uid) && primary.ready() {
            out.push(primary);
        }
        for item in &self.accounts {
            if !out.iter().any(|a| a.uid == item.uid) && item.ready() {
                out.push(item.clone());
            }
        }
        out
    }
}

/// 互传账号范围（对应手机端「可发现范围」的三档）。
pub const SCOPE_SAME_ACCOUNT: u8 = 0;
pub const SCOPE_ALL_DEVICES: u8 = 1;
pub const SCOPE_OFF: u8 = 2;

/// 默认「同账号」：证书里的账号指纹必须与本机 user_id 一致，否则握手直接失败。
static ACCOUNT_SCOPE: AtomicU8 = AtomicU8::new(SCOPE_SAME_ACCOUNT);

pub fn set_account_scope(scope: u8) {
    ACCOUNT_SCOPE.store(scope, Ordering::Relaxed);
}

pub fn account_scope() -> u8 {
    ACCOUNT_SCOPE.load(Ordering::Relaxed)
}

pub fn account_scope_name(scope: u8) -> &'static str {
    match scope {
        SCOPE_ALL_DEVICES => "all",
        SCOPE_OFF => "off",
        _ => "same",
    }
}

pub fn parse_account_scope(value: &str) -> u8 {
    match value.trim().to_ascii_lowercase().as_str() {
        "all" | "all_devices" | "everyone" | "nearby" | "1" | "true" => SCOPE_ALL_DEVICES,
        "off" | "disabled" | "none" | "closed" | "2" => SCOPE_OFF,
        _ => SCOPE_SAME_ACCOUNT,
    }
}

#[derive(Clone, Debug)]
pub enum SyncEvent {
    Connecting(SocketAddr),
    Authenticating,
    Connected,
    PeerCapabilities(crate::networking::Peer),
    IncomingStarted {
        operation_id: String,
        file_name: String,
        file_count: usize,
        total_size: u64,
    },
    IncomingProgress {
        operation_id: String,
        received: u64,
        total: u64,
    },
    IncomingCompleted {
        operation_id: String,
        files: u32,
    },
    IncomingFailed {
        operation_id: String,
        error: String,
    },
    ClipboardSent(usize),
    ClipboardReceived(usize),
    ClipboardImageOffered,
}

fn nested<'a>(input: &'a [u8], path: &[u32]) -> anyhow::Result<&'a [u8]> {
    path.iter().try_fold(input, |bytes, &id| {
        wire::bytes_field(bytes, id).ok_or_else(|| anyhow::anyhow!("Missing handshake field"))
    })
}

fn number(input: &[u8], id: u32) -> anyhow::Result<u64> {
    wire::fields(input)
        .and_then(|fields| {
            fields.into_iter().find_map(|f| match f {
                wire::Field::Integer(n, v) if n == id => Some(v),
                _ => None,
            })
        })
        .ok_or_else(|| anyhow::anyhow!("Missing handshake integer"))
}

fn server_suites(notify: &[u8]) -> anyhow::Result<&[u8]> {
    let suites = nested(notify, &[1])?;
    anyhow::ensure!(
        number(suites, 1)? == 1 && number(suites, 3)? == 16 && number(suites, 4)? == 8,
        "Unsupported server cipher suite"
    );
    anyhow::ensure!(nested(suites, &[2])?.len() == 32, "Invalid server random");
    let public = nested(suites, &[5])?;
    let bytes = nested(public, &[2])?;
    anyhow::ensure!(
        number(public, 1)? == 1 && bytes.len() == 65 && bytes.first() == Some(&4),
        "Invalid server ephemeral key format"
    );
    Ok(suites)
}

fn frame(kind: u8, body: &[u8]) -> anyhow::Result<Vec<u8>> {
    let size = u16::try_from(body.len() + 4)?;
    let mut out = vec![kind, 4];
    out.extend(size.to_be_bytes());
    out.extend(body);
    Ok(out)
}

fn logical_encrypted(
    reply: &[u8],
    session_key: &[u8; 32],
    inner: &[u8],
) -> anyhow::Result<Vec<u8>> {
    let incoming = nested(reply, &[2, 1])?;
    logical_packet(
        number(incoming, 2)?,
        number(incoming, 1)?,
        number(incoming, 3)?,
        session_key,
        inner,
    )
}

fn logical_packet(
    source: u64,
    destination: u64,
    nonce: u64,
    session_key: &[u8; 32],
    inner: &[u8],
) -> anyhow::Result<Vec<u8>> {
    let iv = private::random::<12>()?;
    let mut encrypted = iv.to_vec();
    encrypted.extend(
        Aes256Gcm::new_from_slice(session_key)
            .unwrap()
            .encrypt(Nonce::from_slice(&iv), inner)
            .map_err(|_| anyhow::anyhow!("Logical message encryption failed"))?,
    );
    let mut logical = integer(1, source);
    logical.extend(integer(2, destination));
    logical.extend(integer(3, nonce));
    logical.extend(integer(4, 1));
    logical.extend(message(5, &encrypted));
    frame(17, &message(2, &message(1, &logical)))
}

fn encrypted_payload(key: &[u8; 32], plaintext: &[u8]) -> anyhow::Result<Vec<u8>> {
    let iv = private::random::<12>()?;
    let mut body = vec![1, 1];
    body.extend(iv);
    body.extend(
        Aes256Gcm::new_from_slice(key)
            .unwrap()
            .encrypt(Nonce::from_slice(&iv), plaintext)
            .map_err(|_| anyhow::anyhow!("Networking message encryption failed"))?,
    );
    frame(0x29, &body)
}

fn certificate_key(cert: &x509_cert::Certificate) -> anyhow::Result<p256::ecdsa::VerifyingKey> {
    use p256::pkcs8::DecodePublicKey;
    use x509_cert::der::Encode;
    Ok(p256::ecdsa::VerifyingKey::from_public_key_der(
        &cert.tbs_certificate.subject_public_key_info.to_der()?,
    )?)
}

/// 验证对端凭据，并判断它对上本机哪个账号。
///
/// 多账号（2026-12-27）：`accounts` 是本机所有已登录账号。每个账号各有一份 lv2 证书，
/// 逐个当锚点试：issuer 对得上的那份才用来验签。账号归属不看锚点，而是用
/// 「对端 did + 本账号 uid」重算指纹跟对端证书 CN 第 2 段比对——相等当且仅当同账号
/// （对端是用它自己的 did + 它自己的 uid 算的 CN）。
fn verify_credential(
    credential: &[u8],
    accounts: &[account::AccountRef],
    peer_type: u64,
    server_public: &[u8],
    client_public: &[u8],
) -> anyhow::Result<(p256::ecdsa::VerifyingKey, Option<account::AccountRef>)> {
    use p256::ecdsa::{Signature, signature::Verifier};
    use x509_cert::der::{Decode, DecodePem, Encode};
    let cert = x509_cert::Certificate::from_der(nested(credential, &[1])?)?;
    anyhow::ensure!(
        cert.signature_algorithm == cert.tbs_certificate.signature
            && cert.signature_algorithm.oid.to_string() == "1.2.840.10045.4.3.2",
        "Unsupported peer certificate signature algorithm"
    );
    let signature = cert
        .signature
        .as_bytes()
        .ok_or_else(|| anyhow::anyhow!("Invalid certificate signature bits"))?;
    let signature = Signature::from_der(signature)?;
    let signed = cert.tbs_certificate.to_der()?;

    // 逐账号当锚点：issuer 对得上才验签，验过的第一份就是可信锚点。
    let mut issuer_seen = false;
    let mut trusted: Option<(account::AccountRef, x509_cert::Certificate)> = None;
    let mut last_err: Option<anyhow::Error> = None;
    for item in accounts {
        let Ok(bytes) = std::fs::read(item.lv2_cert()) else {
            continue;
        };
        let Ok(anchor) = x509_cert::Certificate::from_pem(&bytes) else {
            continue;
        };
        if cert.tbs_certificate.issuer != anchor.tbs_certificate.subject {
            continue;
        }
        issuer_seen = true;
        match certificate_key(&anchor) {
            Ok(key) => match key.verify(&signed, &signature) {
                Ok(()) => {
                    trusted = Some((item.clone(), anchor));
                    break;
                }
                Err(err) => {
                    last_err = Some(anyhow::anyhow!(
                        "Peer certificate signature verification failed: {err}"
                    ))
                }
            },
            Err(err) => last_err = Some(err),
        }
    }
    anyhow::ensure!(issuer_seen, "Peer certificate issuer mismatch");
    let Some((trusted_account, anchor)) = trusted else {
        return Err(last_err
            .unwrap_or_else(|| anyhow::anyhow!("Peer certificate signature verification failed")));
    };

    let now = SystemTime::now().duration_since(UNIX_EPOCH)?;
    for item in [&cert, &anchor] {
        let validity = &item.tbs_certificate.validity;
        anyhow::ensure!(
            validity.not_before.to_unix_duration() <= now
                && now <= validity.not_after.to_unix_duration(),
            "Certificate is outside its validity period"
        );
    }
    let common_names: Vec<_> = cert
        .tbs_certificate
        .subject
        .0
        .iter()
        .flat_map(|r| r.0.iter())
        .filter(|a| a.oid.to_string() == "2.5.4.3")
        .collect();
    anyhow::ensure!(common_names.len() == 1, "Ambiguous peer CN");
    let cn = std::str::from_utf8(common_names[0].value.value())?;
    let parts: Vec<_> = cn.split('.').collect();
    anyhow::ensure!(
        parts.len() == 4 && parts[0] == "lyra" && parts[3] == peer_type.to_string(),
        "Peer certificate device type mismatch"
    );
    let did = URL_SAFE_NO_PAD.decode(parts[2])?;
    anyhow::ensure!((4..=128).contains(&did.len()), "Invalid certificate DID");

    // 归属判定：对端 CN 第 2 段 == sha256(对端 did + 本账号 uid) 即为同账号。
    let matched = accounts
        .iter()
        .find(|item| item.matches_peer_hash(parts[2], parts[1]))
        .cloned();
    let same_account = matched.is_some();
    match account_scope() {
        SCOPE_OFF => anyhow::bail!("Interconnect is disabled by account scope"),
        // 「附近所有设备」：不同账号也放行，但下游按 same_account=false 收敛能力。
        SCOPE_ALL_DEVICES => {}
        _ => anyhow::ensure!(
            same_account,
            "Peer certificate belongs to a different account"
        ),
    }
    let mut signed = server_public.to_vec();
    signed.extend(client_public);
    certificate_key(&cert)?
        .verify(&signed, &Signature::from_der(nested(credential, &[2])?)?)
        .map_err(|_| anyhow::anyhow!("Peer ephemeral-key signature verification failed"))?;
    let _ = trusted_account;
    Ok((certificate_key(&cert)?, matched))
}

fn verify_finished(
    secret: &SecretKey,
    random: &[u8],
    notify_reply: &[u8],
    finished_reply: &[u8],
) -> anyhow::Result<[u8; 32]> {
    let notify = nested(notify_reply, &[2, 1, 5, 7, 2, 6, 3])?;
    let suites = server_suites(notify)?;
    anyhow::ensure!(random.len() == 32, "Invalid client random");
    let public_bytes = nested(suites, &[5, 2])?;
    let peer = p256::PublicKey::from_sec1_bytes(public_bytes)?;
    let shared = p256::ecdh::diffie_hellman(secret.to_nonzero_scalar(), peer.as_affine());
    let mut context = random.to_vec();
    context.extend(nested(suites, &[2])?);
    let salt = [
        0x32, 0x9b, 0xfc, 0x53, 0x39, 0x36, 0x55, 0xd7, 0x5a, 0xb0, 0x83, 0x98, 0xca, 0x91, 0x91,
        0xef, 0xfa, 0xa3, 0x37, 0xf2, 0xe0, 0xbe, 0xb5, 0x73, 0xb1, 0xf9, 0xa3, 0xd0, 0x15, 0x57,
        0x64, 0x80,
    ];
    let mut session_key = [0; 32];
    hkdf::Hkdf::<Sha256>::new(Some(&salt), shared.raw_secret_bytes())
        .expand(&context, &mut session_key)
        .map_err(|_| anyhow::anyhow!("Session key derivation failed"))?;
    let encrypted = nested(finished_reply, &[2, 1, 5, 7, 2, 6, 5, 1])?;
    anyhow::ensure!(encrypted.len() >= 28, "Truncated server Finished");
    let plaintext = Aes256Gcm::new_from_slice(&session_key)
        .unwrap()
        .decrypt(Nonce::from_slice(&encrypted[..12]), &encrypted[12..])
        .map_err(|_| anyhow::anyhow!("Server Finished GCM verification failed"))?;
    let mut expected = shared.raw_secret_bytes().to_vec();
    expected.extend(public_bytes);
    anyhow::ensure!(
        plaintext == expected,
        "Server Finished key confirmation mismatch"
    );
    Ok(session_key)
}

fn client_finished(
    cfg: &SessionConfig,
    identity: &account::DeviceIdentity,
    secret: &SecretKey,
    reply: &[u8],
    info: &[u8],
) -> anyhow::Result<(Vec<u8>, p256::ecdsa::VerifyingKey, bool, Option<String>)> {
    use p256::ecdsa::{Signature, SigningKey, signature::Signer};
    use x509_cert::der::{DecodePem, Encode};
    let notify = nested(reply, &[2, 1, 5, 7, 2, 6, 3])?;
    let server_public = nested(server_suites(notify)?, &[5, 2])?;
    let peer = p256::PublicKey::from_sec1_bytes(server_public)?;
    let shared = p256::ecdh::diffie_hellman(secret.to_nonzero_scalar(), peer.as_affine());
    let encrypted = nested(notify, &[2])?;
    anyhow::ensure!(encrypted.len() >= 28, "Truncated peer credential");
    let cipher = Aes256Gcm::new_from_slice(shared.raw_secret_bytes()).unwrap();
    let credential = cipher
        .decrypt(Nonce::from_slice(&encrypted[..12]), &encrypted[12..])
        .map_err(|_| anyhow::anyhow!("Peer credential GCM verification failed"))?;
    let client_public = secret.public_key().to_encoded_point(false);
    let accounts = cfg.local_accounts();
    anyhow::ensure!(
        !accounts.is_empty(),
        "No local account certificate available for handshake"
    );
    let (peer_key, peer_account) = verify_credential(
        &credential,
        &accounts,
        number(info, 5)?,
        server_public,
        client_public.as_bytes(),
    )?;
    let peer_same_account = peer_account.is_some();
    // 用「对端所属账号」的证书回应：对端会拿它的 uid 重算指纹来验我们，
    // 拿错账号的证书会被判成不同账号。对不上时退回主账号（SCOPE_ALL 下的旧行为）。
    let responder = peer_account
        .clone()
        .or_else(|| accounts.first().cloned())
        .expect("accounts is not empty");
    let own_cert =
        x509_cert::Certificate::from_pem(&std::fs::read(responder.device_cert())?)?;
    let signing = SigningKey::from_slice(&STANDARD.decode(&identity.private_key)?)?;
    anyhow::ensure!(
        certificate_key(&own_cert)? == *signing.verifying_key(),
        "Local certificate/key mismatch"
    );
    let mut signed = client_public.as_bytes().to_vec();
    signed.extend(server_public);
    let signature: Signature = signing.sign(&signed);
    let mut own_credential = message(1, &own_cert.to_der()?);
    own_credential.extend(message(2, signature.to_der().as_bytes()));
    let iv = private::random::<12>()?;
    let mut encrypted = iv.to_vec();
    encrypted.extend(
        cipher
            .encrypt(Nonce::from_slice(&iv), own_credential.as_slice())
            .map_err(|_| anyhow::anyhow!("Client credential encryption failed"))?,
    );
    let mut pair = integer(1, 3);
    pair.extend(message(4, &message(1, &encrypted)));
    let mut handshake = integer(1, 2);
    handshake.extend(integer(2, 4));
    handshake.extend(message(6, &pair));
    let mut auth = integer(1, 1);
    auth.extend(message(2, &handshake));
    let mut inner = integer(1, 6);
    inner.extend(message(7, &auth));
    let incoming = nested(reply, &[2, 1])?;
    let mut logical = integer(1, number(incoming, 2)?);
    logical.extend(integer(2, number(incoming, 1)?));
    logical.extend(integer(3, number(incoming, 3)?));
    logical.extend(message(5, &inner));
    Ok((
        frame(17, &message(2, &message(1, &logical)))?,
        peer_key,
        peer_same_account,
        peer_account.map(|item| item.uid),
    ))
}

fn client_hello(public_key: &[u8], random: &[u8; 32]) -> Vec<u8> {
    let mut key = integer(1, 1);
    key.extend(message(2, public_key));
    let mut suites = integer(1, 1);
    suites.extend(message(2, random));
    suites.extend(integer(3, 16));
    suites.extend(integer(4, 8));
    suites.extend(message(5, &key));
    let mut notify = message(1, &suites);
    notify.extend(message(2, &integer(1, 1)));
    notify.extend(message(3, &integer(1, 1)));
    let mut pair = integer(1, 1);
    pair.extend(message(2, &notify));
    let mut frame = integer(1, 2);
    frame.extend(integer(2, 4));
    frame.extend(message(6, &pair));
    frame
}

fn sync_auth(uid: &str, salt: &[u8; 8], connection_nonce: u32, hello: &[u8]) -> Vec<u8> {
    let mut hash = Sha256::new();
    hash.update(salt);
    hash.update(Sha256::digest(uid.as_bytes()));
    let mut feature = message(1, salt);
    feature.extend(message(2, &hash.finalize()));
    let mut handshake = integer(1, 1);
    handshake.extend(message(2, hello));
    let mut auth_inner = integer(1, 6);
    auth_inner.extend(message(7, &handshake));
    let mut sync = integer(1, 10000);
    sync.extend(integer(2, 16));
    sync.extend(message(4, b"00150323"));
    sync.extend(message(5, &feature));
    sync.extend(message(8, &auth_inner));
    let mut inner = integer(1, 5);
    inner.extend(message(6, &sync));
    let mut logical = integer(1, 1);
    logical.extend(integer(3, u64::from(connection_nonce)));
    logical.extend(message(5, &inner));
    message(2, &message(1, &logical))
}

fn networking_probe(
    cfg: &SessionConfig,
    account: &account::AccountRef,
    identity: &account::DeviceIdentity,
    key: &[u8; 32],
) -> anyhow::Result<Vec<u8>> {
    use p256::ecdsa::{Signature, SigningKey, signature::Signer};
    use x509_cert::der::{DecodePem, Encode};
    let did = URL_SAFE_NO_PAD.decode(&identity.did)?;
    let local_name = crate::networking::local_device_name();
    let mut device = message(1, local_name.as_bytes());
    device.extend(message(37, local_name.as_bytes()));
    device.extend(integer(2, 14));
    let device_id: String = did.iter().map(|b| format!("{b:02X}")).collect();
    let account_id: String = Sha256::digest(account.uid.as_bytes())
        .iter()
        .map(|b| format!("{b:02X}"))
        .collect();
    device.extend(message(3, device_id.as_bytes()));
    device.extend(message(4, account_id.as_bytes()));
    device.extend(integer(16, 2));
    device.extend(integer(18, 131072));
    device.extend(integer(21, 128));
    device.extend(message(23, device_id.as_bytes()));
    device.extend(integer(10, 5));
    for service in crate::networking::Service::local_services_with_mitalk(cfg.mitalk_id.as_deref()) {
        device.extend(message(14, &service.encode()?));
    }
    let certificate = x509_cert::Certificate::from_pem(&std::fs::read(account.device_cert())?)?;
    let challenge = private::random::<32>()?;
    let signing = SigningKey::from_slice(&STANDARD.decode(&identity.private_key)?)?;
    let signature: Signature = signing.sign(&challenge);
    let mut cert_cred = message(1, &challenge);
    cert_cred.extend(message(2, &certificate.to_der()?));
    cert_cred.extend(message(3, signature.to_der().as_bytes()));
    let mut credential = integer(1, 3);
    credential.extend(message(4, &cert_cred));
    let mut group = integer(1, 1);
    group.extend(message(3, &credential));
    device.extend(message(15, &group));
    let mut sync = integer(1, 1);
    sync.extend(message(2, &device));
    let mut networking = integer(1, 1);
    networking.extend(integer(3, 1));
    networking.extend(message(5, &sync));
    let mut plaintext = vec![0];
    plaintext.extend(networking);
    encrypted_payload(key, &plaintext)
}

/// 连接一台已发现的对端设备。
///
/// 多账号（2026-12-27）：局域网里只看得见对端的 did，看不出它属于哪个小米账号，
/// 所以按「主账号 → 其它账号」逐个试；对端账号对不上（或干脆不回应）就换下一个。
/// 命中后本次连接全程用那个账号的身份与证书。
pub fn sync_target(
    cfg: &SessionConfig,
    target: SocketAddr,
    stop: &AtomicBool,
    on_event: &dyn Fn(SyncEvent),
) -> anyhow::Result<()> {
    let accounts = cfg.local_accounts();
    anyhow::ensure!(
        !accounts.is_empty(),
        "No local account certificate available for handshake"
    );
    let total = accounts.len();
    let mut last_err: Option<anyhow::Error> = None;
    for (index, account) in accounts.iter().enumerate() {
        if stop.load(Ordering::Relaxed) {
            break;
        }
        match sync_target_as(cfg, account, target, stop, on_event) {
            Ok(()) => return Ok(()),
            Err(err) => {
                if index + 1 < total && looks_like_account_mismatch(&err) {
                    last_err = Some(err);
                    continue;
                }
                return Err(err);
            }
        }
    }
    Err(last_err.unwrap_or_else(|| anyhow::anyhow!("No account left to try")))
}

/// 这个失败是不是「账号对不上」，值得换下一个账号重试。
fn looks_like_account_mismatch(err: &anyhow::Error) -> bool {
    let text = format!("{err:#}");
    text.contains("different account")
        || text.contains("issuer mismatch")
        || text.contains("Peer credential GCM verification failed")
        || text.contains("Phone authentication timed out")
}

fn sync_target_as(
    cfg: &SessionConfig,
    account: &account::AccountRef,
    target: SocketAddr,
    stop: &AtomicBool,
    on_event: &dyn Fn(SyncEvent),
) -> anyhow::Result<()> {
    // 多用户（2026-12-27）：收到的文件落到「这个小米账号所属 fnOS 用户」的目录里。
    // 没配过就回落到全局默认（老行为不变）。
    let receive_dir = cfg.receive_dir_for(&account.uid);
    let identity: account::DeviceIdentity =
        serde_json::from_slice(&std::fs::read(cfg.data_dir.join("device.json"))?)?;
    let did = URL_SAFE_NO_PAD.decode(&identity.did)?;
    anyhow::ensure!(did.len() == 4, "Invalid local device identity");

    let key = loop {
        if let Ok(key) = SecretKey::from_slice(&private::random::<32>()?) {
            break key;
        }
    };
    let random = private::random::<32>()?;
    let hello = client_hello(key.public_key().to_encoded_point(false).as_bytes(), &random);
    let auth = sync_auth(
        &account.uid,
        &private::random()?,
        u32::from_be_bytes(private::random()?),
        &hello,
    );
    let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis() as u64;
    let request = wire::sync_request_with_auth(
        u32::from_be_bytes(did.try_into().unwrap()),
        u32::from_be_bytes(private::random()?),
        now,
        Some(&auth),
    );
    on_event(SyncEvent::Connecting(target));
    let socket = UdpSocket::bind(if target.is_ipv4() {
        "0.0.0.0:0"
    } else {
        "[::]:0"
    })?;
    socket.connect(target)?;
    let local_ip = socket.local_addr()?.ip();
    let mut transport = Transport::new(socket)?;
    transport.send(&request)?;
    on_event(SyncEvent::Authenticating);

    let started = Instant::now();
    let mut last_received = started;
    let mut last_kcp_ping: Option<Instant> = None;
    let mut info = None;
    let mut finished_sent = false;
    let mut server_notify = None;
    let mut authenticated = false;
    let mut active_key = None;
    let mut peer_key = None;
    // 对端证书的账号指纹是否与本机一致；「附近所有设备」下会因对端不同账号而为 false。
    let mut same_account = true;
    // 多账号：对端命中了本机哪个账号（没命中为 None）
    let mut peer_account: Option<String> = None;
    let mut network_ready = false;

    let mut file_connection: Option<(u8, u32)> = None;
    let mut file_service: Option<&'static str> = None;
    let mut file_port_binding: Option<crate::file_channel::PortBinding> = None;
    let mut port_probe: Option<crate::file_channel::FileReceiver> = None;
    let mut incoming_op_id: Option<String> = None;
    let mut outgoing: Option<crate::share_sender::Sender> = None;
    let mut share_scan = Instant::now() - Duration::from_secs(1);
    let mut clipboard_offer: Option<std::sync::Arc<crate::clipboard_files::Offer>> = None;
    let mut clipboard_count = crate::clipboard::change_count();
    let mut clipboard_scan = Instant::now();
    let mut initial_clipboard = true;
    let mut last_text: Option<String> = None;
    let mut sequence = private::random::<1>()?[0];

    loop {
        if stop.load(Ordering::Relaxed) {
            break;
        }
        if let Some(sender) = outgoing.as_mut() {
            let result = sender.poll();
            if result.is_ok() {
                last_received = last_received.max(sender.last_activity());
            }
            match result {
                Ok(true) => {
                    outgoing = None;
                    file_connection = None;
                    file_service = None;
                }
                Err(error) => {
                    let _ = sender.request.fail(&format!("{error:#}"));
                    outgoing = None;
                    file_connection = None;
                    file_service = None;
                }
                Ok(false) => (),
            }
        }
        if network_ready
            && outgoing.is_none()
            && file_connection.is_none()
            && share_scan.elapsed() >= Duration::from_millis(100)
        {
            share_scan = Instant::now();
            if let Ok(Some(request)) = crate::share_queue::Request::next_for(target) {
                let sender = crate::share_sender::Sender::new(request)?;
                let signing = p256::ecdsa::SigningKey::from_slice(
                    &STANDARD.decode(&identity.private_key)?,
                )?;
                let inner = crate::file_channel::sync_reply_for_service(
                    active_key.as_ref().unwrap(),
                    &signing,
                    &account.uid,
                    crate::file_channel::PHONE_SHARE_SERVICE,
                )?;
                let mut logical = integer(1, 2);
                logical.extend(integer(3, sender.nonce.into()));
                logical.extend(message(5, &inner));
                transport.send(&frame(17, &message(2, &message(1, &logical)))?)?;
                outgoing = Some(sender);
            }
        }
        if let Some(probe) = port_probe.as_mut() {
            let result = probe.poll();
            if let Some(files) = probe.take_sent() {
                last_received = Instant::now();
                on_event(SyncEvent::ClipboardSent(files as usize));
            }
            if let Some(info_m) = probe.take_manifest() {
                let op = format!(
                    "recv-{:016x}",
                    u64::from_ne_bytes(private::random().unwrap_or([0; 8]))
                );
                incoming_op_id = Some(op.clone());
                on_event(SyncEvent::IncomingStarted {
                    operation_id: op,
                    file_name: info_m.first_name,
                    file_count: info_m.file_count,
                    total_size: info_m.total_size,
                });
            }
            if let Some((received, total)) = probe.take_progress() {
                last_received = Instant::now();
                if let Some(op) = incoming_op_id.as_ref() {
                    on_event(SyncEvent::IncomingProgress {
                        operation_id: op.clone(),
                        received,
                        total,
                    });
                }
            }
            if let Some(files) = probe.take_saved() {
                if let Some(op) = incoming_op_id.take() {
                    on_event(SyncEvent::IncomingCompleted {
                        operation_id: op,
                        files,
                    });
                }
            }
            if let Err(error) = result {
                let completed = probe.completed();
                port_probe = None;
                file_port_binding = None;
                file_service = None;
                if !completed {
                    if let Some(op) = incoming_op_id.take() {
                        on_event(SyncEvent::IncomingFailed {
                            operation_id: op,
                            error: format!("{error:#}"),
                        });
                    }
                }
            }
        }

        if network_ready && active_key.is_some() && clipboard_scan.elapsed() >= Duration::from_millis(350) {
            clipboard_scan = Instant::now();
            let snapshot = crate::clipboard::read_update(clipboard_count, initial_clipboard);
            initial_clipboard = false;
            if let Some((count, content)) = snapshot {
                clipboard_count = count;
                clipboard_offer = None;
                if file_service.is_some_and(crate::file_channel::clipboard_service) {
                    port_probe = None;
                    file_connection = None;
                    file_port_binding = None;
                    file_service = None;
                }
                let text = match content {
                    crate::clipboard::Content::Text(text) => Some(text),
                    content @ (crate::clipboard::Content::Files(_)
                    | crate::clipboard::Content::Image(_)) => {
                        let image = matches!(&content, crate::clipboard::Content::Image(_));
                        sequence = (sequence % 127) + 1;
                        if let Ok(offer) = crate::clipboard_files::Offer::from_content(content, sequence) {
                            let _ = transport.send(&encrypted_payload(
                                active_key.as_ref().unwrap(),
                                &offer.announcement(),
                            )?);
                            if image {
                                on_event(SyncEvent::ClipboardImageOffered);
                            }
                            clipboard_offer = Some(std::sync::Arc::new(offer));
                            last_text = None;
                        }
                        None
                    }
                    crate::clipboard::Content::Unsupported => None,
                };
                if let Some(text) = text.filter(|t| Some(t) != last_text.as_ref()) {
                    sequence = (sequence % 127) + 1;
                    if let Some(payload) = crate::message_center::text_payload(&text, sequence) {
                        transport.send(&encrypted_payload(
                            active_key.as_ref().unwrap(),
                            &payload,
                        )?)?;
                        on_event(SyncEvent::ClipboardSent(text.len()));
                    }
                    last_text = Some(text);
                }
            }
        }

        anyhow::ensure!(
            authenticated || started.elapsed() < Duration::from_secs(20),
            "Phone authentication timed out"
        );
        let last_activity = last_received.max(transport.last_peer_activity());
        if authenticated {
            if last_activity.elapsed() >= Duration::from_secs(4)
                && last_kcp_ping.is_none_or(|t| t.elapsed() >= Duration::from_secs(4))
            {
                let _ = transport.ping();
                last_kcp_ping = Some(Instant::now());
            }
            if last_activity.elapsed() >= Duration::from_secs(10)
                || transport
                    .unacked_elapsed()
                    .is_some_and(|d| d >= Duration::from_secs(6))
            {
                anyhow::bail!("Phone connection timed out");
            }
        }

        let wait = outgoing
            .as_ref()
            .map(crate::share_sender::Sender::control_wait)
            .or_else(|| {
                port_probe
                    .as_ref()
                    .filter(|p| p.running())
                    .map(|_| Duration::from_millis(5))
            })
            .unwrap_or(Duration::from_millis(25));

        let reply = match transport.receive(Instant::now() + wait)? {
            Some(reply) => {
                last_received = Instant::now();
                reply
            }
            None => continue,
        };
        if reply.len() < 4 {
            continue;
        }
        if let Ok(device) = nested(&reply[4..], &[2, 2, 4, 2]) {
            info = Some(device.to_vec());
        }
        if !finished_sent && nested(&reply[4..], &[2, 1, 5, 7, 2, 6, 3]).is_ok() {
            let (finished, verified_peer, peer_same_account, peer_account_uid) = client_finished(
                cfg,
                &identity,
                &key,
                &reply[4..],
                info.as_deref()
                    .ok_or_else(|| anyhow::anyhow!("Missing peer device info"))?,
            )?;
            peer_key = Some(verified_peer);
            same_account = peer_same_account;
            peer_account = peer_account_uid;
            transport.send(&finished)?;
            finished_sent = true;
            server_notify = Some(reply[4..].to_vec());
        }
        if nested(&reply[4..], &[2, 1, 5, 7, 2, 6, 5]).is_ok() {
            let session_key = verify_finished(
                &key,
                &random,
                server_notify
                    .as_deref()
                    .ok_or_else(|| anyhow::anyhow!("Unexpected server Finished"))?,
                &reply[4..],
            )?;
            authenticated = true;
            active_key = Some(session_key);
            let mut req = message(2, b"00150323");
            req.extend(integer(4, 16));
            req.extend(integer(5, 10000));
            req.extend(integer(6, 256));
            req.extend(integer(7, 1));
            let mut inner = integer(1, 1);
            inner.extend(message(2, &req));
            transport.send(&logical_encrypted(&reply[4..], &session_key, &inner)?)?;
        }
        if let (Some(session_key), Ok(logical)) =
            (active_key.as_ref(), nested(&reply[4..], &[2, 1]))
        {
            if let (Some(sender), Some(peer)) = (outgoing.as_mut(), peer_key.as_ref()) {
                if number(logical, 2).unwrap_or(0) == 2
                    && number(logical, 3).unwrap_or(0) == u64::from(sender.nonce)
                    && number(logical, 4).unwrap_or(0) == 0
                    && nested(logical, &[5]).is_ok_and(|body| number(body, 1).unwrap_or(0) == 4)
                {
                    let code = nested(logical, &[5, 5])
                        .ok()
                        .and_then(|b| number(b, 1).ok())
                        .unwrap_or(0);
                    let _ = sender
                        .request
                        .fail(&format!("Peer closed share channel (code {code})"));
                    outgoing = None;
                    file_connection = None;
                    file_service = None;
                    continue;
                }
                if number(logical, 2).unwrap_or(0) == 2
                    && number(logical, 4).unwrap_or(0) == 0
                    && number(logical, 3).unwrap_or(0) == u64::from(sender.nonce)
                {
                    let incoming = match crate::file_channel::incoming_share_response(
                        logical,
                        session_key,
                        peer,
                        sender.nonce,
                    ) {
                        Ok(Some(incoming)) => incoming,
                        Ok(None) => continue,
                        Err(error) => {
                            let _ = sender.request.fail(&format!("{error:#}"));
                            outgoing = None;
                            file_connection = None;
                            file_service = None;
                            continue;
                        }
                    };
                    sender.peer = Some(incoming.peer_id);
                    file_connection = Some((incoming.peer_id, incoming.nonce));
                    file_service = Some(crate::file_channel::PHONE_SHARE_SERVICE);
                    transport.send(&logical_packet(
                        2,
                        incoming.peer_id.into(),
                        incoming.nonce.into(),
                        session_key,
                        &sender.logical_request(),
                    )?)?;
                    continue;
                }
            }
            if let Some(peer) = peer_key.as_ref() {
                if let Ok(Some(incoming)) = crate::file_channel::incoming(logical, session_key, peer)
                {
                    if outgoing.is_some() {
                        continue;
                    }
                    if crate::file_channel::clipboard_service(incoming.service)
                        && clipboard_offer.is_none()
                    {
                        continue;
                    }
                    file_port_binding = None;
                    port_probe = None;
                    file_service = Some(incoming.service);
                    let signing = p256::ecdsa::SigningKey::from_slice(
                        &STANDARD.decode(&identity.private_key)?,
                    )?;
                    let inner = crate::file_channel::sync_reply_for_service(
                        session_key,
                        &signing,
                        &account.uid,
                        incoming.service,
                    )?;
                    let mut response = integer(1, 2);
                    response.extend(integer(2, incoming.peer_id.into()));
                    response.extend(integer(3, incoming.nonce.into()));
                    response.extend(message(5, &inner));
                    transport.send(&frame(17, &message(2, &message(1, &response)))?)?;
                    file_connection = Some((incoming.peer_id, incoming.nonce));
                }
            }
            if number(logical, 4).unwrap_or(0) != 1 {
                if let Ok(body) = nested(logical, &[5])
                    && number(body, 1).unwrap_or(0) == 4
                    && file_connection
                        == Some((
                            u8::try_from(number(logical, 1)?)?,
                            u32::try_from(number(logical, 3)?)?,
                        ))
                    && number(logical, 2).unwrap_or(0) == 2
                {
                    let code = nested(body, &[5])
                        .ok()
                        .and_then(|b| number(b, 1).ok())
                        .unwrap_or(0);
                    if let Some(mut sender) = outgoing.take() {
                        let _ = sender
                            .request
                            .fail(&format!("Peer closed share channel (code {code})"));
                    }
                    file_connection = None;
                    file_port_binding = None;
                    if !port_probe.as_ref().is_some_and(|p| p.completed()) {
                        if let Some(op) = incoming_op_id.take() {
                            on_event(SyncEvent::IncomingFailed {
                                operation_id: op,
                                error: format!("Peer closed channel (code {code})"),
                            });
                        }
                    }
                    port_probe = None;
                    file_service = None;
                    continue;
                }
            }
            if number(logical, 4).unwrap_or(0) == 1 {
                let encrypted = nested(logical, &[5])?;
                anyhow::ensure!(encrypted.len() >= 28, "Truncated encrypted logical frame");
                let plaintext = Aes256Gcm::new_from_slice(session_key)
                    .unwrap()
                    .decrypt(Nonce::from_slice(&encrypted[..12]), &encrypted[12..])
                    .map_err(|_| anyhow::anyhow!("Logical frame auth failed"))?;
                if number(logical, 2).unwrap_or(0) == 2 {
                    anyhow::ensure!(
                        file_connection
                            == Some((
                                u8::try_from(number(logical, 1)?)?,
                                u32::try_from(number(logical, 3)?)?
                            )),
                        "Unexpected file-channel connection identity"
                    );
                    if let Some(sender) = outgoing.as_mut() {
                        let response = nested(&plaintext, &[3])?;
                        let code = number(response, 1).unwrap_or(0) as u32 as i32;
                        if code != 0 {
                            let _ = sender
                                .request
                                .fail(&format!("Peer rejected share channel (code {code})"));
                            outgoing = None;
                            file_connection = None;
                            file_service = None;
                            continue;
                        }
                        let mut ack = integer(1, 3);
                        ack.extend(message(4, &[]));
                        transport.send(&logical_encrypted(&reply[4..], session_key, &ack)?)?;
                        let mut payload = vec![sender.peer.unwrap(), 0];
                        payload.extend(sender.port_request()?);
                        transport.send(&frame(0x29, &payload)?)?;
                        continue;
                    }
                    if number(&plaintext, 1)? == 1 {
                        let request = nested(&plaintext, &[2])?;
                        anyhow::ensure!(
                            Some(nested(request, &[2])?) == file_service.map(str::as_bytes),
                            "Unexpected file-channel service"
                        );
                        file_port_binding = Some(crate::file_channel::PortBinding::from_user_info(
                            nested(request, &[3])?,
                        )?);
                        let mut response = integer(1, 2);
                        response.extend(message(3, &integer(3, 1)));
                        transport.send(&logical_encrypted(&reply[4..], session_key, &response)?)?;
                    }
                    continue;
                }
                if number(&plaintext, 1)? == 2 {
                    let response = nested(&plaintext, &[3])?;
                    anyhow::ensure!(
                        number(response, 1).unwrap_or(0) == 0,
                        "Phone rejected logical connection"
                    );
                    let mut ack = integer(1, 3);
                    ack.extend(message(4, &[]));
                    transport.send(&logical_encrypted(&reply[4..], session_key, &ack)?)?;
                    transport.send(&networking_probe(cfg, account, &identity, session_key)?)?;
                    network_ready = true;
                    on_event(SyncEvent::Connected);
                }
            }
        }
        if let Ok(heartbeat) = nested(&reply[4..], &[2, 2, 6]) {
            let mut physical = integer(2, 5);
            physical.extend(message(7, heartbeat));
            transport.send(&frame(9, &message(2, &message(2, &physical)))?)?;
        }
        if reply[0] == 0x29 && reply.len() >= 34 {
            if let Some(key) = active_key.as_ref() {
                if reply[4] == 2 && file_connection.is_none() {
                    continue;
                }
                if file_connection.is_some() && reply[4] == 2 && matches!(reply[5], 0 | 1) {
                    let plaintext = if reply[5] == 1 {
                        Aes256Gcm::new_from_slice(key)
                            .unwrap()
                            .decrypt(Nonce::from_slice(&reply[6..18]), &reply[18..])
                            .map_err(|_| anyhow::anyhow!("File-channel payload auth failed"))?
                    } else {
                        reply[6..].to_vec()
                    };
                    if let Ok(control) = crate::file_channel::control(&plaintext) {
                        if let Some(sender) = outgoing.as_mut() {
                            if let Err(error) = sender.connect(&control, target) {
                                let _ = sender.request.fail(&format!("{error:#}"));
                                return Err(error);
                            }
                            continue;
                        }
                        if control.kind == 2 {
                            let req = crate::file_channel::port_request(&control)?;
                            file_port_binding
                                .as_ref()
                                .ok_or_else(|| anyhow::anyhow!("Missing bulk port binding"))?
                                .verify(&req)?;
                            let mut probe = crate::file_channel::FileReceiver::open(
                                local_ip,
                                target.ip(),
                                req.transfer_key,
                                receive_dir.clone(),
                            )?;
                            if file_service.is_some_and(crate::file_channel::clipboard_service) {
                                let offer = clipboard_offer
                                    .as_ref()
                                    .ok_or_else(|| anyhow::anyhow!("Expired clipboard offer"))?;
                                probe.serve_clipboard(offer.clone());
                            }
                            let response =
                                crate::file_channel::port_response(&req, 1, probe.port()?)?;
                            let mut payload = vec![file_connection.unwrap().0, 0];
                            payload.extend(response);
                            transport.send(&frame(0x29, &payload)?)?;
                            port_probe = Some(probe);
                        }
                    }
                    continue;
                }
                if reply[4] == 1 && reply[5] == 1 {
                    let plaintext = Aes256Gcm::new_from_slice(key)
                        .unwrap()
                        .decrypt(Nonce::from_slice(&reply[6..18]), &reply[18..])
                        .map_err(|_| anyhow::anyhow!("Networking payload auth failed"))?;
                    if let Some(mut peer) = crate::networking::peer(&plaintext) {
                        // 账号范围「附近所有设备」时，不同账号的对端也会走到这里；
                        // 把真实结论带给上层，剪贴板/镜像等仅同账号能力据此收敛。
                        peer.same_account = same_account;
                        peer.account_uid = peer_account.clone();
                        let summary: Vec<String> = peer
                            .services
                            .iter()
                            .map(|s| format!("{}:{}:{}", s.name, s.package, s.data.len()))
                            .collect();
                        eprintln!("[Continuity] Peer services: {:?}", summary);
                        on_event(SyncEvent::PeerCapabilities(peer));
                    }
                    if let Some(ev) = crate::message_center::clipboard_event(&plaintext) {
                        if let crate::message_center::ClipboardEvent::Text(text) = ev {
                            if last_text.as_deref() != Some(text) {
                                clipboard_offer = None;
                                if file_service.is_some_and(crate::file_channel::clipboard_service) {
                                    port_probe = None;
                                    file_connection = None;
                                    file_port_binding = None;
                                    file_service = None;
                                }
                                if let Ok(seq) = crate::clipboard::write(text) {
                                    clipboard_count = seq;
                                    last_text = Some(text.to_owned());
                                    on_event(SyncEvent::ClipboardReceived(text.len()));
                                }
                            }
                        }
                    } else if plaintext.first() == Some(&1) {
                        eprintln!(
                            "[Continuity] Incoming non-clipboard message_center packet ({} bytes): {:02x?}",
                            plaintext.len(),
                            &plaintext[..plaintext.len().min(96)]
                        );
                    }
                }
            }
        }
    }
    Ok(())
}
