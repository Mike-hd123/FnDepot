//! File-channel control messages and incoming MiDrop file receiver (`miLyraShareTransfer`).
use crate::wire::{self, Field};
use aes_gcm::{
    Aes256Gcm, Nonce,
    aead::{Aead, KeyInit},
};
use p256::ecdsa::{Signature, SigningKey, VerifyingKey, signature::{Signer, Verifier}};
use sha2::{Digest, Sha256};
use std::{collections::VecDeque, path::PathBuf, sync::Arc};

fn bytes(input: &[u8], field: u32) -> anyhow::Result<&[u8]> {
    wire::bytes_field(input, field)
        .ok_or_else(|| anyhow::anyhow!("Missing file-channel byte field {field}"))
}

fn number(input: &[u8], field: u32) -> Option<u64> {
    wire::fields(input)?.into_iter().find_map(|f| match f {
        Field::Integer(n, v) if n == field => Some(v),
        _ => None,
    })
}

pub(crate) struct Incoming {
    pub peer_id: u8,
    pub nonce: u32,
    pub service: &'static str,
}

pub(crate) const SHARE_SERVICE: &str = "com.xiaomi.hyperConnect:miLyraShareTransfer";
pub(crate) const PHONE_SHARE_SERVICE: &str = "com.miui.mishare.connectivity:miLyraShareTransfer";

pub(crate) fn clipboard_service(service: &str) -> bool {
    matches!(
        service,
        "com.xiaomi.hyperConnect:universalClipboard" | "com.milink.service:universalClipboard"
    )
}

pub(crate) fn sync_reply_for_service(
    key: &[u8; 32],
    signing: &SigningKey,
    uid: &str,
    service: &str,
) -> anyhow::Result<Vec<u8>> {
    anyhow::ensure!(
        service == SHARE_SERVICE || service == PHONE_SHARE_SERVICE || clipboard_service(service),
        "Unsupported local service"
    );
    use crate::wire::{integer, message};
    let challenge = crate::private::random::<32>()?;
    let signature: Signature = signing.sign(&challenge);
    let mut proof = message(1, &challenge);
    proof.extend(message(2, signature.to_der().as_bytes()));
    let mut credential = integer(1, 2);
    credential.extend(message(3, &proof));
    let mut group = integer(1, 1);
    group.extend(message(3, &credential));
    let iv = crate::private::random::<12>()?;
    let mut encrypted = iv.to_vec();
    encrypted.extend(
        Aes256Gcm::new_from_slice(key)
            .unwrap()
            .encrypt(Nonce::from_slice(&iv), group.as_slice())
            .map_err(|_| anyhow::anyhow!("File-channel proof encryption failed"))?,
    );
    let salt = crate::private::random::<8>()?;
    let mut hash = Sha256::new();
    hash.update(salt);
    hash.update(Sha256::digest(uid.as_bytes()));
    let mut feature = message(1, &salt);
    feature.extend(message(2, &hash.finalize()));
    let mut sync = integer(1, 15000);
    sync.extend(integer(2, 48));
    sync.extend(integer(3, 1));
    sync.extend(message(4, service.as_bytes()));
    sync.extend(message(5, &feature));
    sync.extend(message(6, &encrypted));
    let mut inner = integer(1, 5);
    inner.extend(message(6, &sync));
    Ok(inner)
}

pub(crate) struct Control<'a> {
    pub kind: u8,
    pub message_id: u16,
    pub body: &'a [u8],
}

pub(crate) struct PortRequest {
    pub channel_type: u32,
    pub client_id: u32,
    pub token: u32,
    pub transfer_key: [u8; 32],
    pub user_key: [u8; 32],
}

pub(crate) struct PortBinding {
    client_id: u32,
    transfer_key: [u8; 32],
    user_key: [u8; 32],
}

impl PortBinding {
    pub fn from_user_info(user: &[u8]) -> anyhow::Result<Self> {
        let parsed = (|| -> anyhow::Result<Self> {
            anyhow::ensure!(user.len() <= 4096, "Oversized bulk user info");
            anyhow::ensure!(
                matches!(number(user, 1), Some(1 | 5)),
                "Unsupported bulk peer platform"
            );
            let config = bytes(user, 10)?;
            Ok(Self {
                client_id: u32::try_from(
                    number(config, 1).ok_or_else(|| anyhow::anyhow!("Missing bulk client ID"))?,
                )?,
                transfer_key: bytes(config, 4)?.try_into()?,
                user_key: bytes(config, 5)?.try_into()?,
            })
        })();
        if let Err(error) = &parsed {
            // 解析失败时留下对端 user_info 的原始字节（有上限），用于排查新系统版本的
            // 协议差异；不含本机凭证。
            let limit = user.len().min(512);
            eprintln!(
                "[Continuity] bulk user_info parse failed: {error:#} (len={}, hex={:02x?})",
                user.len(),
                &user[..limit]
            );
        }
        parsed
    }

    pub fn verify(&self, request: &PortRequest) -> anyhow::Result<()> {
        use p256::elliptic_curve::subtle::ConstantTimeEq;
        anyhow::ensure!(
            request.channel_type == 1 && self.client_id == request.client_id,
            "Bulk control identity differs from authenticated request"
        );
        anyhow::ensure!(
            bool::from(
                self.transfer_key.ct_eq(&request.transfer_key)
                    & self.user_key.ct_eq(&request.user_key)
            ),
            "Bulk control keys differ from authenticated request"
        );
        Ok(())
    }
}

pub(crate) fn port_request(control: &Control<'_>) -> anyhow::Result<PortRequest> {
    anyhow::ensure!(control.kind == 2, "Expected peer-port request");
    anyhow::ensure!(control.body.len() <= 512, "Oversized peer-port request");
    let field = |id| -> anyhow::Result<u32> {
        u32::try_from(
            number(control.body, id).ok_or_else(|| anyhow::anyhow!("Missing peer-port integer"))?,
        )
        .map_err(Into::into)
    };
    let client_id = field(1)?;
    anyhow::ensure!(
        (1..=i32::MAX as u32).contains(&client_id),
        "Invalid bulk client ID"
    );
    let channel_type = field(2)?;
    anyhow::ensure!(channel_type == 1, "Unsupported bulk transport type");
    let token = number(control.body, 3).ok_or_else(|| anyhow::anyhow!("Missing bulk nonce"))?;
    anyhow::ensure!(
        token <= u32::MAX as u64 || token >= 0xffff_ffff_8000_0000,
        "Invalid bulk nonce width"
    );
    Ok(PortRequest {
        channel_type,
        client_id,
        token: token as u32,
        transfer_key: bytes(control.body, 4)?.try_into()?,
        user_key: bytes(control.body, 5)?.try_into()?,
    })
}

pub(crate) fn control_packet(kind: u8, message_id: u16, body: &[u8]) -> anyhow::Result<Vec<u8>> {
    let size = u16::try_from(16 + body.len())?;
    let mut packet = vec![0x10, 0, kind, 16];
    packet.extend(size.to_be_bytes());
    packet.push(if message_id == 0 { 0 } else { 0x12 });
    packet.extend(message_id.to_be_bytes());
    packet.resize(16, 0);
    packet.extend(body);
    control(&packet)?;
    Ok(packet)
}

pub(crate) fn port_response(
    request: &PortRequest,
    server_id: u32,
    port: u16,
) -> anyhow::Result<Vec<u8>> {
    use crate::wire::integer;
    anyhow::ensure!(server_id != 0 && port != 0, "Invalid bulk listener");
    let mut body = integer(1, request.client_id.into());
    body.extend(integer(2, server_id.into()));
    body.extend(integer(3, port.into()));
    body.extend(integer(5, 1));
    control_packet(3, 0, &body)
}

struct ProbeOutput(std::net::UdpSocket);
impl std::io::Write for ProbeOutput {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        self.0.send(bytes)
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[derive(Clone, Debug)]
pub struct ReceiveManifestInfo {
    pub first_name: String,
    pub file_count: usize,
    pub total_size: u64,
}

pub(crate) struct ClipboardSend {
    index: usize,
    id: u32,
    ready: bool,
    offset: u64,
    ending: bool,
}

pub(crate) struct FileReceiver {
    listener: std::net::TcpListener,
    datagram: std::net::UdpSocket,
    peer: std::net::IpAddr,
    stream: Option<std::net::TcpStream>,
    started: std::time::Instant,
    last_activity: std::time::Instant,
    done: bool,
    reliable: Option<kcp::Kcp<ProbeOutput>>,
    transfer_key: [u8; 32],
    message_count: u16,
    bytes: crate::file_transport::BytesAssembler,
    expected: Option<Vec<(String, Vec<u8>, u64)>>,
    receive_directory: PathBuf,
    data_key: Option<[u8; 16]>,
    receivers: Vec<(u32, usize, crate::file_stream::Receiver)>,
    saved: Vec<bool>,
    saved_pending: Option<u32>,
    manifest_pending: Option<ReceiveManifestInfo>,
    progress_pending: Option<(u64, u64)>,
    completion: Option<Vec<u8>>,
    tcp_pending: Vec<u8>,
    clipboard: Option<Arc<crate::clipboard_files::Offer>>,
    sends: VecDeque<ClipboardSend>,
    sent: u32,
    sent_pending: Option<u32>,
}

impl FileReceiver {
    pub fn open(
        local: std::net::IpAddr,
        peer: std::net::IpAddr,
        transfer_key: [u8; 32],
        receive_directory: PathBuf,
    ) -> anyhow::Result<Self> {
        anyhow::ensure!(
            !local.is_unspecified(),
            "Bulk listener requires a specific local interface"
        );
        let listener = std::net::TcpListener::bind((local, 0))?;
        listener.set_nonblocking(true)?;
        let datagram = std::net::UdpSocket::bind(listener.local_addr()?)?;
        datagram.set_nonblocking(true)?;
        Ok(Self {
            listener,
            datagram,
            peer,
            stream: None,
            started: std::time::Instant::now(),
            last_activity: std::time::Instant::now(),
            done: false,
            reliable: None,
            transfer_key,
            message_count: 0,
            bytes: crate::file_transport::BytesAssembler::default(),
            expected: None,
            receive_directory,
            data_key: None,
            receivers: Vec::new(),
            saved: Vec::new(),
            saved_pending: None,
            manifest_pending: None,
            progress_pending: None,
            completion: None,
            tcp_pending: Vec::new(),
            clipboard: None,
            sends: VecDeque::new(),
            sent: 0,
            sent_pending: None,
        })
    }

    pub fn serve_clipboard(&mut self, offer: Arc<crate::clipboard_files::Offer>) {
        self.clipboard = Some(offer);
    }

    pub fn take_sent(&mut self) -> Option<u32> {
        self.sent_pending.take()
    }

    fn send_pending(&mut self) -> anyhow::Result<()> {
        let (Some(offer), Some(reliable), Some(send)) = (
            self.clipboard.as_ref(),
            self.reliable.as_mut(),
            self.sends
                .iter_mut()
                .find(|send| send.ready && !send.ending),
        ) else {
            return Ok(());
        };
        if !send.ready || send.ending {
            return Ok(());
        }
        for _ in 0..4 {
            if reliable.wait_snd() >= 64 {
                break;
            }
            let bytes = offer.read(send.index, send.offset)?;
            let ending = bytes.is_empty();
            let message = crate::file_transport::sdk_data(
                send.id,
                i64::try_from(send.offset)?,
                &bytes,
            )?;
            reliable.send(&crate::file_transport::seal(&self.transfer_key, &message)?)?;
            send.offset += bytes.len() as u64;
            send.ending = ending;
            self.last_activity = std::time::Instant::now();
            if ending {
                break;
            }
        }
        reliable.flush()?;
        Ok(())
    }

    pub fn port(&self) -> anyhow::Result<u16> {
        Ok(self.listener.local_addr()?.port())
    }

    pub fn running(&self) -> bool {
        !self.done
    }

    pub fn take_manifest(&mut self) -> Option<ReceiveManifestInfo> {
        self.manifest_pending.take()
    }

    pub fn take_saved(&mut self) -> Option<u32> {
        self.saved_pending.take()
    }

    pub fn take_progress(&mut self) -> Option<(u64, u64)> {
        self.progress_pending.take()
    }

    pub fn completed(&self) -> bool {
        if self.clipboard.is_some() {
            self.sent > 0 && self.sends.is_empty()
        } else {
            !self.saved.is_empty() && self.saved.iter().all(|saved| *saved)
        }
    }

    fn finish(&mut self) -> anyhow::Result<()> {
        self.done = true;
        self.stream.take();
        anyhow::ensure!(
            self.sends.is_empty() && (self.clipboard.is_none() || self.completed()),
            "File connection ended before transfer completed"
        );
        if self.clipboard.is_none() {
            anyhow::ensure!(
                self.completed(),
                "File connection ended before all files were saved"
            );
        }
        Ok(())
    }

    fn receive_pending(&mut self) -> anyhow::Result<()> {
        if self.tcp_pending.is_empty() {
            return Ok(());
        }
        let key = self
            .data_key
            .as_ref()
            .ok_or_else(|| anyhow::anyhow!("File data arrived before key negotiation"))?;
        let mut consumed = 0;
        while self.tcp_pending.len() - consumed >= 10 {
            let rest = &self.tcp_pending[consumed..];
            let size = crate::file_stream::record_size(rest)?;
            if size > rest.len() {
                break;
            }
            let chunk = crate::file_stream::open(key, &rest[..size])?;
            let receiver = self
                .receivers
                .iter_mut()
                .find(|(id, _, _)| *id == chunk.stream)
                .ok_or_else(|| anyhow::anyhow!("Unrequested file data stream"))?;
            if receiver.2.push(chunk)? {
                self.saved[receiver.1] = true;
            }
            let received = self.receivers.iter().map(|(_, _, r)| r.received()).sum();
            let total = self
                .expected
                .as_ref()
                .unwrap()
                .iter()
                .map(|(_, _, size)| *size)
                .sum();
            self.progress_pending = Some((received, total));
            consumed += size;
        }
        self.tcp_pending.drain(..consumed);
        anyhow::ensure!(
            self.tcp_pending.len() <= crate::file_stream::MAX_RECORD + 10,
            "Oversized pending file data"
        );
        if !self.saved.is_empty() && self.saved.iter().all(|saved| *saved) {
            if let Some(completion) = self.completion.take() {
                self.saved_pending = Some(u32::try_from(self.saved.len())?);
                let message = crate::file_transport::byte_message(0, &completion)?;
                let encrypted = crate::file_transport::seal(&self.transfer_key, &message)?;
                let reliable = self.reliable.as_mut().ok_or_else(|| {
                    anyhow::anyhow!("File event transport closed before completion")
                })?;
                reliable.send(&encrypted)?;
                reliable.flush()?;
            }
        }
        Ok(())
    }

    pub fn poll(&mut self) -> anyhow::Result<()> {
        use std::io::Read;
        if self.done {
            return Ok(());
        }
        if self.last_activity.elapsed().as_secs() >= 60 {
            return self.finish();
        }
        let mut packet = [0; 65536];
        for _ in 0..32 {
            match self.datagram.recv_from(&mut packet) {
                Ok((count, address)) if address.ip() == self.peer => {
                    crate::file_transport::validate_datagram(&packet[..count])?;
                    if self.reliable.is_none() {
                        self.datagram.connect(address)?;
                        let output = ProbeOutput(self.datagram.try_clone()?);
                        let mut reliable = kcp::Kcp::new(0x12345678, output);
                        reliable.set_nodelay(true, 20, 2, true);
                        reliable.set_wndsize(32, 128);
                        reliable.set_mtu(1400)?;
                        self.reliable = Some(reliable);
                    }
                    self.reliable.as_mut().unwrap().input(&packet[..count])?;
                }
                Ok(_) => (),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                Err(e) => return Err(anyhow::Error::new(e).context("File UDP receive failed")),
            }
        }
        if let Some(reliable) = self.reliable.as_mut() {
            reliable.update(self.started.elapsed().as_millis() as u32)?;
            reliable.flush_ack()?;
            if let Ok(length) = reliable.peeksize() {
                anyhow::ensure!(self.message_count < 512, "Too many bulk control messages");
                anyhow::ensure!(
                    length <= crate::file_transport::MAX_PACKET,
                    "Oversized bulk control"
                );
                let mut message = vec![0; length];
                let count = reliable.recv(&mut message)?;
                anyhow::ensure!(count == length, "Incomplete reliable bulk record");
                self.message_count += 1;
                if let Ok(plaintext) = crate::file_transport::open(&self.transfer_key, &message) {
                    self.last_activity = std::time::Instant::now();
                    if let Ok(packet) = crate::file_transport::frame(&plaintext) {
                        if let Some(offer) = self.clipboard.as_ref() {
                            match (packet.kind, packet.tag) {
                                (0x100, 1) => {
                                    let fields = crate::file_transport::nodes(packet.value)?;
                                    anyhow::ensure!(
                                        fields.len() == 1
                                            && fields[0].kind == 5
                                            && fields[0].tag == 0,
                                        "Invalid clipboard byte frame"
                                    );
                                    let reply = offer.reply(fields[0].value)?;
                                    reliable.send(&crate::file_transport::seal(
                                        &self.transfer_key,
                                        &crate::file_transport::sdk_bytes(&reply.message)?,
                                    )?)?;
                                    if let Some(index) = reply.file {
                                        anyhow::ensure!(
                                            self.sends.len() < 128,
                                            "Too many clipboard file requests"
                                        );
                                        let id = (u32::from_ne_bytes(crate::private::random()?)
                                            & 0x3fff_ffff)
                                            + 1;
                                        anyhow::ensure!(
                                            self.sends.iter().all(|s| s.id != id),
                                            "Duplicate stream identity"
                                        );
                                        let source = offer.check(index)?;
                                        reliable.send(&crate::file_transport::seal(
                                            &self.transfer_key,
                                            &crate::file_transport::sdk_stream(
                                                id,
                                                source.size,
                                                &source.name,
                                                source.mime,
                                            )?,
                                        )?)?;
                                        self.sends.push_back(ClipboardSend {
                                            index,
                                            id,
                                            ready: false,
                                            offset: 0,
                                            ending: false,
                                        });
                                    }
                                }
                                (0x100, 2) => {
                                    let (id, event) =
                                        crate::file_transport::sdk_event_value(&packet)?;
                                    let send =
                                        self.sends.iter_mut().find(|s| s.id == id).ok_or_else(
                                            || anyhow::anyhow!("Unknown clipboard stream identity"),
                                        )?;
                                    match event {
                                        2 => send.ready = true,
                                        3 => {
                                            anyhow::ensure!(
                                                send.ready
                                                    && send.offset
                                                        == offer.check(send.index)?.size,
                                                "Premature clipboard completion"
                                            );
                                            self.sends.retain(|s| s.id != id);
                                            self.sent += 1;
                                            self.sent_pending = Some(self.sent);
                                        }
                                        _ => {
                                            anyhow::bail!("Phone cancelled clipboard file request")
                                        }
                                    }
                                }
                                _ => anyhow::bail!("Unsupported clipboard SDK frame"),
                            }
                            reliable.flush()?;
                            return Ok(());
                        }
                        if packet.kind == 0x100 && packet.tag == 1 {
                            let fields = crate::file_transport::nodes(packet.value)?;
                            if let Some(data) = fields
                                .iter()
                                .find(|field| field.kind == 5 && field.tag == 0)
                            {
                                if let Some(complete) = self.bytes.push(data.value)? {
                                    if self.expected.is_none() {
                                        let manifest = crate::file_protocol::request(&complete)?;
                                        let total_size: u64 =
                                            manifest.files.iter().map(|f| f.size).sum();
                                        let first_name = manifest
                                            .files
                                            .first()
                                            .map(|f| f.name.to_owned())
                                            .unwrap_or_default();
                                        self.manifest_pending = Some(ReceiveManifestInfo {
                                            first_name,
                                            file_count: manifest.files.len(),
                                            total_size,
                                        });
                                        self.saved = vec![false; manifest.files.len()];
                                        self.completion =
                                            Some(crate::file_protocol::completion(&manifest));
                                        self.expected = Some(
                                            manifest
                                                .files
                                                .iter()
                                                .map(|f| (f.name.into(), f.id.to_vec(), f.size))
                                                .collect(),
                                        );
                                        let response = crate::file_protocol::accept(&manifest);
                                        let message =
                                            crate::file_transport::byte_message(0, &response)?;
                                        let encrypted = crate::file_transport::seal(
                                            &self.transfer_key,
                                            &message,
                                        )?;
                                        reliable.send(&encrypted)?;
                                        reliable.flush()?;
                                    }
                                }
                                if let Some(offer) =
                                    crate::file_transport::stream_offer(data.value)?
                                {
                                    let (index, size) = self
                                        .expected
                                        .as_ref()
                                        .and_then(|files| {
                                            files.iter().enumerate().find_map(
                                                |(i, (name, id, size))| {
                                                    (name == offer.name
                                                        && id.as_slice() == offer.tag
                                                        && offer
                                                            .length
                                                            .is_none_or(|length| *size == length))
                                                    .then_some((i, *size))
                                                },
                                            )
                                        })
                                        .ok_or_else(|| {
                                            anyhow::anyhow!(
                                                "Stream differs from accepted file manifest"
                                            )
                                        })?;
                                    anyhow::ensure!(
                                        !self.saved[index],
                                        "File already received in this transfer"
                                    );
                                    if !self
                                        .receivers
                                        .iter()
                                        .any(|(id, i, _)| *id == offer.id && *i == index)
                                    {
                                        anyhow::ensure!(
                                            self.receivers.iter().all(|(id, i, _)| *id
                                                != offer.id
                                                && *i != index),
                                            "Conflicting file stream identity"
                                        );
                                        self.receivers.push((
                                            offer.id,
                                            index,
                                            crate::file_stream::Receiver::new(
                                                offer.id,
                                                &self.receive_directory,
                                                offer.name,
                                                size,
                                            )?,
                                        ));
                                    }
                                    let received =
                                        self.receivers.iter().map(|(_, _, r)| r.received()).sum();
                                    let total = self
                                        .expected
                                        .as_ref()
                                        .unwrap()
                                        .iter()
                                        .map(|(_, _, size)| *size)
                                        .sum();
                                    self.progress_pending = Some((received, total));
                                    let message = crate::file_transport::stream_begin(offer.id)?;
                                    let encrypted =
                                        crate::file_transport::seal(&self.transfer_key, &message)?;
                                    reliable.send(&encrypted)?;
                                    reliable.flush()?;
                                }
                            }
                        }
                        return Ok(());
                    }
                } else if let Ok(Some(response)) =
                    crate::file_transport::negotiation_reply(&message, 1)
                {
                    reliable.send(&response)?;
                    if self.clipboard.is_some() {
                        reliable.flush()?;
                        return Ok(());
                    }
                    let challenge = crate::private::random::<16>()?;
                    self.data_key = Some(challenge);
                    let offer = crate::file_transport::data_socket_offer(
                        self.listener.local_addr()?.port(),
                        &challenge,
                    )?;
                    reliable.send(&crate::file_transport::seal(&self.transfer_key, &offer)?)?;
                    reliable.flush()?;
                    return Ok(());
                }
                return self.finish();
            }
        }
        if self.stream.is_none() {
            match self.listener.accept() {
                Ok((stream, address)) if address.ip() == self.peer => {
                    stream.set_nonblocking(true)?;
                    self.stream = Some(stream);
                }
                Ok(_) => (),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => (),
                Err(e) => return Err(anyhow::Error::new(e).context("File TCP accept failed")),
            }
        }
        if let Some(stream) = self.stream.as_mut() {
            let mut bytes = [0; 65536];
            match stream.read(&mut bytes) {
                Ok(0) => return self.finish(),
                Ok(count) => {
                    self.last_activity = std::time::Instant::now();
                    self.tcp_pending.extend(&bytes[..count]);
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => (),
                Err(e) => return Err(anyhow::Error::new(e).context("File TCP read failed")),
            }
        }
        self.receive_pending()?;
        self.send_pending()?;
        Ok(())
    }
}

pub(crate) fn control(packet: &[u8]) -> anyhow::Result<Control<'_>> {
    anyhow::ensure!(
        (16..=u16::MAX as usize).contains(&packet.len()),
        "Invalid channel control length"
    );
    anyhow::ensure!(
        packet[0] == 0x10 && packet[1] == 0 && packet[3] == 16,
        "Unsupported channel control header"
    );
    anyhow::ensure!(
        u16::from_be_bytes([packet[4], packet[5]]) as usize == packet.len(),
        "Channel control length mismatch"
    );
    anyhow::ensure!(
        (1..=7).contains(&packet[2]),
        "Unsupported channel control type"
    );
    anyhow::ensure!(
        matches!(packet[6], 0 | 0x12) && packet[9..16].iter().all(|&b| b == 0),
        "Unsupported channel control options"
    );
    let message_id = u16::from_be_bytes([packet[7], packet[8]]);
    anyhow::ensure!(
        (packet[6] == 0) == (message_id == 0),
        "Invalid channel control message ID"
    );
    Ok(Control {
        kind: packet[2],
        message_id,
        body: &packet[16..],
    })
}

pub(crate) fn incoming(
    logical: &[u8],
    key: &[u8; 32],
    peer: &VerifyingKey,
) -> anyhow::Result<Option<Incoming>> {
    incoming_to(logical, key, peer, 0)
}

pub(crate) fn incoming_to(
    logical: &[u8],
    key: &[u8; 32],
    peer: &VerifyingKey,
    destination: u8,
) -> anyhow::Result<Option<Incoming>> {
    if number(logical, 4).unwrap_or(0) != 0 {
        return Ok(None);
    }
    let Ok(inner) = bytes(logical, 5) else {
        return Ok(None);
    };
    if number(inner, 1) != Some(5) {
        return Ok(None);
    }
    let sync = bytes(inner, 6)?;
    let sync_fields =
        wire::fields(sync).ok_or_else(|| anyhow::anyhow!("Malformed file-channel sync info"))?;
    let mut service_fields = sync_fields
        .iter()
        .filter(|field| matches!(field, Field::Integer(4, _) | Field::Bytes(4, _)));
    let service_name = match service_fields.next() {
        Some(Field::Bytes(_, value)) => Some(*value),
        None => None,
        _ => anyhow::bail!("Invalid file-channel service name"),
    };
    anyhow::ensure!(
        service_fields.next().is_none(),
        "Duplicate file-channel service name"
    );
    let service = match service_name {
        None | Some(b"") if destination == 2 => PHONE_SHARE_SERVICE,
        Some(b"com.xiaomi.hyperConnect:miLyraShareTransfer") => SHARE_SERVICE,
        Some(b"com.xiaomi.hyperConnect:universalClipboard") => {
            "com.xiaomi.hyperConnect:universalClipboard"
        }
        Some(b"com.milink.service:universalClipboard") => "com.milink.service:universalClipboard",
        Some(b"com.miui.mishare.connectivity:miLyraShareTransfer") if destination != 0 => {
            PHONE_SHARE_SERVICE
        }
        _ => return Ok(None),
    };
    anyhow::ensure!(logical.len() <= 4096, "Oversized file-channel request");
    anyhow::ensure!(
        number(logical, 2).unwrap_or(0) == u64::from(destination),
        "Unexpected file-channel destination"
    );
    let peer_id = u8::try_from(number(logical, 1).unwrap_or(0))?;
    anyhow::ensure!(peer_id > 1, "Invalid file-channel source");
    let nonce =
        u32::try_from(number(logical, 3).ok_or_else(|| anyhow::anyhow!("Missing channel nonce"))?)?;
    let encrypted = bytes(sync, 6)?;
    anyhow::ensure!(
        (28..=2048).contains(&encrypted.len()),
        "Invalid file-channel credential size"
    );
    let clear = Aes256Gcm::new_from_slice(key)
        .unwrap()
        .decrypt(Nonce::from_slice(&encrypted[..12]), &encrypted[12..])
        .map_err(|_| anyhow::anyhow!("File-channel credential authentication failed"))?;
    anyhow::ensure!(
        number(&clear, 1) == Some(1),
        "Unsupported file-channel credential group"
    );
    let credential = bytes(&clear, 3)?;
    anyhow::ensure!(
        number(credential, 1) == Some(2),
        "Unsupported file-channel credential type"
    );
    let proof = bytes(credential, 3)?;
    let challenge = bytes(proof, 1)?;
    anyhow::ensure!(challenge.len() == 32, "Invalid file-channel challenge");
    peer.verify(challenge, &Signature::from_der(bytes(proof, 2)?)?)
        .map_err(|_| anyhow::anyhow!("File-channel peer signature failed"))?;
    Ok(Some(Incoming {
        peer_id,
        nonce,
        service,
    }))
}

pub(crate) fn incoming_share_response(
    logical: &[u8],
    key: &[u8; 32],
    peer: &VerifyingKey,
    nonce: u32,
) -> anyhow::Result<Option<Incoming>> {
    if number(logical, 2) != Some(2) || number(logical, 3) != Some(u64::from(nonce)) {
        return Ok(None);
    }
    let inner = bytes(logical, 5)?;
    if number(inner, 1) != Some(5) {
        return Ok(None);
    }
    let response = incoming_to(logical, key, peer, 2)?;
    anyhow::ensure!(
        response
            .as_ref()
            .is_some_and(|r| r.service == PHONE_SHARE_SERVICE),
        "Unexpected share response service"
    );
    Ok(response)
}
