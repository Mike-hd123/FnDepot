//! 8899 控制通道的**字节层**：wire_body 头解析 + AES-CBC/PKCS#7。
//!
//! 事实来源：
//!   * `tests/fixtures/miplay-capture-20261217.json`（65 条 protocol_trace）
//!   * `/tmp/pb.pcap`、`/tmp/phone_browse.pcap` 的 TCP 8899 真实载荷
//!
//! wire_body 布局（fixture 的 `wire_body_hex` 就是这一段）：
//!
//! ```text
//! offset 0..4   magic  = 00 07 01 e0
//! offset 4      pad    = PKCS#7 填充字节数（实测 8/11/12/13/16）
//! offset 5..9   mid    = 4 字节，每帧不同，语义未知（疑似 nonce/counter）
//! offset 9..    ct     = AES-CBC 密文，长度恒为 16 的倍数
//! ```
//!
//! 不变式（65 条抓包全部成立）：`pad + 明文长 == 密文长`。
//!
//! TCP 层还观察到一个 **9 字节外层包裹**（IN 方向）：
//!
//! ```text
//! offset 0..2   u16 LE = 0x0024（观察到的固定值，语义未验证）
//! offset 2..4   u16 LE = 命令字；外观观察：cid=word&0xff，outer=(word>>8)-1
//! offset 4..8   u32 LE = 递增计数（语义未验证）
//! offset 8      u8     = 后随 wire_body 的字节数（25/41/...）
//! offset 9..             wire_body
//! ```
//!
//! OUT 方向同时存在「只发 9 字节包裹（无 wire_body）」与「裸 wire_body」两种写法，
//! 因此 `FrameCodec::decode` 同时接受带包裹帧与裸 wire_body 帧；裸帧无法恢复
//! cid/outer，统一记为 0（见 `ControlFrame` 的字段注释与交付说明）。

use aes::cipher::{BlockDecrypt, BlockEncrypt, KeyInit, generic_array::GenericArray};

/// wire_body 魔数 `00 07 01 e0`。
pub const MAGIC: [u8; 4] = [0x00, 0x07, 0x01, 0xE0];
/// wire_body 头长：magic4 + pad1 + mid4。
pub const WIRE_HEADER_LEN: usize = 9;
/// AES 块长。
pub const BLOCK: usize = 16;
/// TCP 外层包裹长度（pcap 推断，未由 fixture 覆盖）。
pub const OUTER_LEN: usize = 9;
/// pcap 中 IN 方向包裹头两字节的固定值。
pub const OUTER_TAG: [u8; 2] = [0x24, 0x00];

/// 从 wire_body 头上读出的结构（不含密文）。供测试与诊断使用。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WireHeader {
    pub pad: u8,
    pub mid: [u8; 4],
    pub ct_len: usize,
}

impl WireHeader {
    /// 不变式 `pad + 明文长 == 密文长`。pad 合法时返回明文长，否则 None。
    pub fn plaintext_len(&self) -> Option<usize> {
        if self.pad == 0 || self.pad as usize > BLOCK || self.pad as usize > self.ct_len {
            None
        } else {
            Some(self.ct_len - self.pad as usize)
        }
    }
}

/// 解析 wire_body 头。返回 `(WireHeader, 密文切片)`。
///
/// 不对截断输入报错：调用方决定是否继续等待更多字节。
pub fn parse_wire_header(buf: &[u8]) -> anyhow::Result<(WireHeader, &[u8])> {
    if buf.len() < WIRE_HEADER_LEN {
        anyhow::bail!(
            "wire_body 截断: 需要至少 {} 字节头, 实际 {}",
            WIRE_HEADER_LEN,
            buf.len()
        );
    }
    if buf[..4] != MAGIC {
        anyhow::bail!(
            "未知 wire_body magic: {:02x?} (期望 {:02x?})",
            &buf[..4],
            MAGIC
        );
    }
    let pad = buf[4];
    let mut mid = [0u8; 4];
    mid.copy_from_slice(&buf[5..9]);
    let ct = &buf[WIRE_HEADER_LEN..];
    Ok((WireHeader { pad, mid, ct_len: ct.len() }, ct))
}

/// 构造 wire_body 头（不加密）。
pub fn build_wire_header(pad: u8, mid: [u8; 4]) -> [u8; WIRE_HEADER_LEN] {
    let mut h = [0u8; WIRE_HEADER_LEN];
    h[..4].copy_from_slice(&MAGIC);
    h[4] = pad;
    h[5..9].copy_from_slice(&mid);
    h
}

/// PKCS#7 填充长度：明文长合法时落在 1..=16。
pub fn pkcs7_pad_len(plain_len: usize) -> u8 {
    (BLOCK - (plain_len % BLOCK)) as u8
}

/// 校验并剥离 PKCS#7 填充；返回 `None` 表示 pad 异常（调用方按约定原样返回密文）。
pub fn strip_pkcs7(plain: &[u8], pad: u8) -> Option<&[u8]> {
    let n = pad as usize;
    if n == 0 || n > BLOCK || n > plain.len() {
        return None;
    }
    // 真实抓包的 pad 计数与不变式一致；这里不强制每个填充字节都等于 pad，
    // 只按计数剥离，避免第三方实现使用非标准填充时 panic。
    Some(&plain[..plain.len() - n])
}

/// 会话密钥包装：只接受 16/24/32 字节，由集成方注入。
enum AesCbc {
    A128(aes::Aes128),
    A192(aes::Aes192),
    A256(aes::Aes256),
}

impl AesCbc {
    fn new(key: &[u8]) -> anyhow::Result<Self> {
        match key.len() {
            16 => Ok(Self::A128(aes::Aes128::new_from_slice(key)?)),
            24 => Ok(Self::A192(aes::Aes192::new_from_slice(key)?)),
            32 => Ok(Self::A256(aes::Aes256::new_from_slice(key)?)),
            n => anyhow::bail!("会话密钥长度必须为 16/24/32, 实际 {n}"),
        }
    }

    fn decrypt_block(&self, block: &mut aes::cipher::Block<aes::Aes128>) {
        match self {
            Self::A128(c) => c.decrypt_block(block),
            Self::A192(c) => c.decrypt_block(block),
            Self::A256(c) => c.decrypt_block(block),
        }
    }

    fn encrypt_block(&self, block: &mut aes::cipher::Block<aes::Aes128>) {
        match self {
            Self::A128(c) => c.encrypt_block(block),
            Self::A192(c) => c.encrypt_block(block),
            Self::A256(c) => c.encrypt_block(block),
        }
    }
}

/// AES-CBC 上下文。`FrameCodec` 持有它；IV 固定为零（见交付说明：未验证假设）。
pub struct Cbc {
    cipher: AesCbc,
}

impl Cbc {
    pub fn new(key: &[u8]) -> anyhow::Result<Self> {
        Ok(Self { cipher: AesCbc::new(key)? })
    }

    /// 手写 CBC 解密：IV=0，逐块 `D(Ci) XOR C(i-1)`。
    pub fn decrypt(&self, ct: &[u8]) -> anyhow::Result<Vec<u8>> {
        if ct.is_empty() {
            return Ok(Vec::new());
        }
        if ct.len() % BLOCK != 0 {
            anyhow::bail!("密文长 {} 不是 16 的倍数", ct.len());
        }
        let mut out = Vec::with_capacity(ct.len());
        let mut prev = [0u8; BLOCK];
        for chunk in ct.chunks_exact(BLOCK) {
            let mut block = GenericArray::clone_from_slice(chunk);
            self.cipher.decrypt_block(&mut block);
            for i in 0..BLOCK {
                block[i] ^= prev[i];
            }
            out.extend_from_slice(&block);
            prev.copy_from_slice(chunk);
        }
        Ok(out)
    }

    /// 手写 CBC 加密：IV=0，逐块 `E(Pi XOR C(i-1))`。
    pub fn encrypt(&self, plain: &[u8]) -> anyhow::Result<Vec<u8>> {
        if plain.len() % BLOCK != 0 {
            anyhow::bail!("待加密数据长 {} 不是 16 的倍数", plain.len());
        }
        let mut out = Vec::with_capacity(plain.len());
        let mut prev = [0u8; BLOCK];
        for chunk in plain.chunks_exact(BLOCK) {
            let mut block = GenericArray::clone_from_slice(chunk);
            for i in 0..BLOCK {
                block[i] ^= prev[i];
            }
            self.cipher.encrypt_block(&mut block);
            out.extend_from_slice(&block);
            prev.copy_from_slice(&block);
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wire_header_from_fixture_empty_body() {
        // fixture seq198 cid26 outer0: pad=16, ct=16 字节
        let wb = hex_decode("000701e010945626fd73e83333f65d719afebcbc5aec0b3ac0");
        let (h, ct) = parse_wire_header(&wb).unwrap();
        assert_eq!(h.pad, 16);
        assert_eq!(h.mid, [0x94, 0x56, 0x26, 0xfd]);
        assert_eq!(h.ct_len, 16);
        assert_eq!(ct.len(), 16);
        assert_eq!(h.plaintext_len(), Some(0)); // pad + 0 == 16
    }

    #[test]
    fn wire_header_from_fixture_get_media_info() {
        // fixture seq223 cid26 outer4: pad=12, ct=32, 明文长 20
        let wb = hex_decode("000701e00c13b56a22a4ccafc4466bf45ddc79b7374761fccec871e265af8aeb7598443456d2a61c97");
        let (h, _) = parse_wire_header(&wb).unwrap();
        assert_eq!(h.pad, 12);
        assert_eq!(h.mid, [0x13, 0xb5, 0x6a, 0x22]);
        assert_eq!(h.ct_len, 32);
        assert_eq!(h.plaintext_len(), Some(20));
    }

    #[test]
    fn cbc_roundtrip_zero_iv() {
        let key = [0x11u8; 16];
        let cbc = Cbc::new(&key).unwrap();
        let plain = b"{\"getMediaInfo\":\"1\"}"; // 20 字节
        let pad = pkcs7_pad_len(plain.len());
        assert_eq!(pad, 12);
        let mut padded = plain.to_vec();
        padded.extend(std::iter::repeat_n(pad, pad as usize));
        let ct = cbc.encrypt(&padded).unwrap();
        assert_eq!(ct.len(), 32);
        let pt = cbc.decrypt(&ct).unwrap();
        assert_eq!(strip_pkcs7(&pt, pad).unwrap(), plain);
    }

    #[test]
    fn bad_pad_is_reported_not_panicked() {
        let wb = hex_decode("000701e0ff13b56a22a4ccafc4466bf45ddc79b7374761fccec871e265af8aeb7598443456d2a61c97");
        let (h, _) = parse_wire_header(&wb).unwrap();
        assert_eq!(h.pad, 0xff);
        assert_eq!(h.plaintext_len(), None);
    }

    fn hex_decode(s: &str) -> Vec<u8> {
        (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap()).collect()
    }
}
