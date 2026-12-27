//! Authenticated device capabilities shared by HyperConnect services.
use crate::wire::{self, Field, message};
use serde::Deserialize;

pub const DEVICE_NAME: &str = "HyperConnect Linux";
pub const FILE_DISCOVERY: &str = "miLyraShare";
pub const FILE_TRANSFER: &str = "miLyraShareTransfer";
pub const PC_PACKAGE: &str = "com.xiaomi.hyperConnect";
pub const PHONE_PACKAGE: &str = "com.miui.mishare.connectivity";
pub const ASSISTANT_PACKAGE: &str = "com.aios.osbot";
pub const ASSISTANT_A2A: &str = "assistantA2a";
pub const ASSISTANT_FILE: &str = "assistantFile";

pub fn local_device_name() -> String {
    if let Ok(name) = std::fs::read_to_string("/etc/hostname") {
        let trimmed = name.trim();
        if !trimmed.is_empty() {
            return trimmed.chars().take(48).collect();
        }
    }
    "Linux PC".to_owned()
}

#[derive(Clone, Debug, Deserialize)]
pub struct Service {
    pub name: String,
    pub package: String,
    #[serde(default)]
    pub data: Vec<u8>,
}

impl Service {
    #[allow(dead_code)]
    pub(crate) fn local_services() -> Vec<Self> {
        Self::local_services_with_mitalk(None)
    }
    pub(crate) fn local_services_with_mitalk(mitalk_id: Option<&str>) -> Vec<Self> {
        let mut list = vec![Self::clipboard(), Self::file_discovery(), Self::file_transfer()];
        if let Some(id) = mitalk_id.map(str::trim).filter(|s| !s.is_empty() && s.len() <= 128) {
            list.push(Self::assistant_file(id));
            list.push(Self::assistant_a2a(id));
        }
        list
    }
    pub fn assistant_file(mitalk_id: &str) -> Self {
        Self {
            name: ASSISTANT_FILE.into(),
            package: ASSISTANT_PACKAGE.into(),
            data: encode_mitalk_tlv(mitalk_id),
        }
    }
    pub fn assistant_a2a(mitalk_id: &str) -> Self {
        Self {
            name: ASSISTANT_A2A.into(),
            package: ASSISTANT_PACKAGE.into(),
            data: encode_mitalk_tlv(mitalk_id),
        }
    }
    pub fn clipboard() -> Self {
        Self {
            name: "universalClipboard".into(),
            package: "com.milink.service".into(),
            data: vec![0],
        }
    }
    pub fn file_discovery() -> Self {
        Self {
            name: FILE_DISCOVERY.into(),
            package: PC_PACKAGE.into(),
            data: vec![0, 0, 0, 0, 0, 0, 0, 1],
        }
    }
    pub fn file_transfer() -> Self {
        Self {
            name: FILE_TRANSFER.into(),
            package: PC_PACKAGE.into(),
            data: vec![],
        }
    }
    pub(crate) fn encode(&self) -> anyhow::Result<Vec<u8>> {
        anyhow::ensure!(
            valid_identifier(&self.name)
                && valid_identifier(&self.package)
                && self.data.len() <= 1024,
            "Invalid service advertisement"
        );
        let mut out = message(1, self.name.as_bytes());
        out.extend(message(2, self.package.as_bytes()));
        if !self.data.is_empty() {
            out.extend(message(3, &self.data));
        }
        Ok(out)
    }
    fn decode(bytes: &[u8]) -> Option<Self> {
        let name = std::str::from_utf8(wire::bytes_field(bytes, 1)?).ok()?;
        let package = std::str::from_utf8(wire::bytes_field(bytes, 2)?).ok()?;
        let data = wire::bytes_field(bytes, 3).unwrap_or_default();
        if !valid_identifier(name) || !valid_identifier(package) || data.len() > 1024 {
            return None;
        }
        Some(Self {
            name: name.into(),
            package: package.into(),
            data: data.into(),
        })
    }
}

fn encode_mitalk_tlv(mitalk_id: &str) -> Vec<u8> {
    let bytes = mitalk_id.as_bytes();
    let len = u8::try_from(bytes.len()).unwrap_or(u8::MAX);
    let mut out = Vec::with_capacity(2 + usize::from(len));
    out.push(1);
    out.push(len);
    out.extend_from_slice(&bytes[..usize::from(len)]);
    out
}

fn valid_identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 256
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}

#[derive(Clone, Debug)]
pub struct Peer {
    pub name: String,
    pub id: String,
    pub device_type: u64,
    pub services: Vec<Service>,
    /// 对端证书里的账号指纹是否与本机一致。账号范围设为「附近所有设备」时，
    /// 不同账号的对端也能连上，但这里会是 false，剪贴板/镜像等仅同账号能力随之下线。
    pub same_account: bool,
    /// 多账号（2026-12-27）：对端属于本机的哪个账号（命中本机某个账号时填它的 uid）。
    /// 控制台按它把设备归到对应的 fnOS 用户，避免跨用户看到别人的设备。
    pub account_uid: Option<String>,
}

impl Peer {
    pub fn can_share_files(&self) -> bool {
        self.services
            .iter()
            .any(|s| s.name == FILE_DISCOVERY && (s.package == PHONE_PACKAGE || s.package == PC_PACKAGE))
            && self
                .services
                .iter()
                .any(|s| s.name == FILE_TRANSFER && (s.package == PHONE_PACKAGE || s.package == PC_PACKAGE))
    }
}

pub fn peer(payload: &[u8]) -> Option<Peer> {
    if payload.first() != Some(&0) {
        return None;
    }
    let packet = &payload[1..];
    let command = wire::fields(packet)?.into_iter().find_map(|f| match f {
        Field::Integer(1, n) => Some(n),
        _ => None,
    })?;
    let device = match command {
        1 => wire::bytes_field(wire::bytes_field(packet, 5)?, 2)?,
        2 => wire::bytes_field(wire::bytes_field(packet, 6)?, 3)?,
        _ => return None,
    };
    let name = std::str::from_utf8(wire::bytes_field(device, 1)?).ok()?;
    let id = std::str::from_utf8(wire::bytes_field(device, 3)?).ok()?;
    if name.len() > 256
        || name.chars().any(char::is_control)
        || !(8..=128).contains(&id.len())
        || id.len() % 2 != 0
        || !id.bytes().all(|b| b.is_ascii_hexdigit())
    {
        return None;
    }
    let mut device_type = None;
    let mut services = Vec::new();
    for field in wire::fields(device)? {
        match field {
            Field::Integer(2, n) => device_type = Some(n),
            Field::Bytes(14, value) => {
                if services.len() == 128 {
                    return None;
                }
                services.push(Service::decode(value)?);
            }
            _ => (),
        }
    }
    Some(Peer {
        name: name.into(),
        id: id.into(),
        device_type: device_type?,
        services,
        same_account: true,
        account_uid: None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encodes_assistant_services_with_mitalk_tlv() {
        let suid = "v1:4:pc_25478280bca7a96cbff6c0aeaae05c4d";
        let svcs = Service::local_services_with_mitalk(Some(suid));
        let a2a = svcs.iter().find(|s| s.name == ASSISTANT_A2A).unwrap();
        let file = svcs.iter().find(|s| s.name == ASSISTANT_FILE).unwrap();
        assert_eq!(a2a.package, ASSISTANT_PACKAGE);
        assert_eq!(file.package, ASSISTANT_PACKAGE);
        assert_eq!(a2a.data[0], 1);
        assert_eq!(usize::from(a2a.data[1]), suid.len());
        assert_eq!(&a2a.data[2..], suid.as_bytes());
        let decoded = Service::decode(&a2a.encode().unwrap()).unwrap();
        assert_eq!(decoded.data, a2a.data);
    }
}
