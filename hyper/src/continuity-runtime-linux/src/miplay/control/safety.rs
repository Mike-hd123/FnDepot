//! 8899 控制通道的 **SafetyData 加密层**。
//!
//! 全部结构都由真机抓包字节验证，见 `docs/miplay-native-protocol.md` 第 11 节。
//!
//! ## authKey 的来源
//!
//! ```text
//! authKey = lowercase_hex(MD5(map(recvIP + recvPort + sendIP + sendPort)))
//! map：数字 '0'..'9' 映射成 'a'..'j'
//! 顺序：对端（音箱 :8899）在前，本端发送方在后
//! ```
//!
//! 两次真机投流逐字符命中（`40b5111a…` / `24973c51…`）。这个推导与设备身份
//! 无关 —— 之前试遍 `md5(did)`、`md5(ssecurity)`、`md5(privateKey)` 全部失败，
//! 就是因为 key 来自 **TCP 四元组地址**。
//!
//! ## 加密
//!
//! ```text
//! AES-128-CBC
//! key = authKey 的前 16 个 ASCII 字节
//! IV  = 上一帧密文的末 16 字节（收 / 发两个方向各自维护一条链）
//! ```
//!
//! ## 信封
//!
//! ```text
//! offset 0..4  = 00 07 01 e0
//! offset 4     = pad（填充字节数）
//! offset 5..9  = integrity（u32 大端）
//! offset 9..   = 密文（16 的倍数）
//! ```
//!
//! **注意**：早期版本把 `offset 5..9` 当成「每帧不同的 mid」是错的，它是
//! integrity 校验值。
//!
//! ## integrity
//!
//! CRC32 变体：多项式 `0x04C11DB7`、初值 `0xFFFFFFFF`、表项做 `swap_bytes`，
//! **只覆盖密文部分**（不含 pad 与 integrity 自身）。四条真机帧全部复现。

use aes::Aes128;
use cbc::cipher::{block_padding::NoPadding, BlockDecryptMut, BlockEncryptMut, KeyIvInit};
use md5::{Digest, Md5};
use std::net::SocketAddrV4;

/// 信封魔数。
pub const ENVELOPE_MAGIC: [u8; 4] = [0x00, 0x07, 0x01, 0xe0];
/// 信封头长度（magic 4 + pad 1 + integrity 4）。
pub const ENVELOPE_HEAD: usize = 9;
/// AES 块长度。
pub const BLOCK: usize = 16;

type Enc = cbc::Encryptor<Aes128>;
type Dec = cbc::Decryptor<Aes128>;

/// 由 TCP 四元组推导 authKey（32 个 hex 字符）。
///
/// `receiver` 是对端音箱地址（`:8899`），`sender` 是本端地址。
pub fn derive_auth_key(receiver: SocketAddrV4, sender: SocketAddrV4) -> String {
    let concat = format!(
        "{}{}{}{}",
        receiver.ip(),
        receiver.port(),
        sender.ip(),
        sender.port()
    );
    let mapped: Vec<u8> = concat
        .bytes()
        .map(|b| {
            if b.is_ascii_digit() {
                b - b'0' + b'a'
            } else {
                b
            }
        })
        .collect();
    hex_lower(&Md5::digest(&mapped))
}

fn hex_lower(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

// ---------------- integrity（CRC32 变体） ----------------

const fn build_integrity_table() -> [u32; 256] {
    let mut table = [0u32; 256];
    let mut i = 0usize;
    while i < 256 {
        let mut crc = (i as u32) << 24;
        let mut bit = 0;
        while bit < 8 {
            crc = if (crc & 0x8000_0000) != 0 {
                (crc << 1) ^ 0x04c1_1db7
            } else {
                crc << 1
            };
            bit += 1;
        }
        table[i] = crc.swap_bytes();
        i += 1;
    }
    table
}

static INTEGRITY_TABLE: [u32; 256] = build_integrity_table();

/// 计算 integrity。只覆盖密文。
pub fn integrity(bytes: &[u8]) -> u32 {
    bytes.iter().fold(u32::MAX, |acc, &b| {
        let idx = ((acc as u8) ^ b) as usize;
        INTEGRITY_TABLE[idx] ^ (acc >> 8)
    })
}

// ---------------- 单向 CBC 链 ----------------

/// 单个方向（收或发）的 CBC 状态。收发必须各持一个实例。
#[derive(Clone)]
pub struct DirectionalCipher {
    key: [u8; 16],
    iv: [u8; 16],
}

impl DirectionalCipher {
    /// 从 32 hex 字符的 authKey 建立。key 与初始 IV 都是前 16 个 ASCII 字节。
    pub fn from_auth_key(auth_key_hex: &str) -> anyhow::Result<Self> {
        anyhow::ensure!(
            auth_key_hex.len() >= 16,
            "authKey 至少 16 个字符，实际 {}",
            auth_key_hex.len()
        );
        let key_bytes = auth_key_hex.as_bytes();
        let mut key = [0u8; 16];
        key.copy_from_slice(&key_bytes[..16]);
        Ok(Self { key, iv: key })
    }

    /// 当前 IV（便于调试与测试）。
    pub fn iv(&self) -> [u8; 16] {
        self.iv
    }

    /// 把链接到「上一帧密文的末 16 字节」。
    ///
    /// 真实场景：会话中途接管时，本方向的 IV 来自同方向上一帧的密文尾。
    pub fn chain_from(&mut self, previous_ciphertext: &[u8]) -> anyhow::Result<()> {
        anyhow::ensure!(
            previous_ciphertext.len() >= BLOCK,
            "上一帧密文不足 16 字节：{}",
            previous_ciphertext.len()
        );
        let tail = &previous_ciphertext[previous_ciphertext.len() - BLOCK..];
        self.iv.copy_from_slice(tail);
        Ok(())
    }

    /// 加密一个明文，返回完整信封（含 magic / pad / integrity）。
    ///
    /// `plaintext` 通常已经是「OPack 头 + JSON」的完整内层字节。
    pub fn seal(&mut self, plaintext: &[u8]) -> anyhow::Result<Vec<u8>> {
        let pad = BLOCK - plaintext.len() % BLOCK; // 1..=16
        let mut buf = Vec::with_capacity(plaintext.len() + pad);
        buf.extend_from_slice(plaintext);
        buf.extend(std::iter::repeat_n(0u8, pad));

        let ct = Enc::new(&self.key.into(), &self.iv.into())
            .encrypt_padded_vec_mut::<NoPadding>(&buf);

        let mut out = Vec::with_capacity(ENVELOPE_HEAD + ct.len());
        out.extend_from_slice(&ENVELOPE_MAGIC);
        out.push(pad as u8);
        out.extend_from_slice(&integrity(&ct).to_be_bytes());
        out.extend_from_slice(&ct);

        // 链推进：下一帧 IV = 本帧密文末 16 字节
        if ct.len() >= BLOCK {
            self.iv.copy_from_slice(&ct[ct.len() - BLOCK..]);
        }
        Ok(out)
    }

    /// 解密一个完整信封，返回去掉填充后的明文。
    pub fn open(&mut self, envelope: &[u8]) -> anyhow::Result<Vec<u8>> {
        anyhow::ensure!(
            envelope.len() >= ENVELOPE_HEAD + BLOCK,
            "信封太短：{} 字节",
            envelope.len()
        );
        anyhow::ensure!(
            envelope[..4] == ENVELOPE_MAGIC,
            "信封魔数不符：{:02x?}",
            &envelope[..4]
        );
        let pad = envelope[4] as usize;
        anyhow::ensure!(
            (1..=BLOCK).contains(&pad),
            "填充长度越界：{pad}"
        );
        let expected = u32::from_be_bytes([envelope[5], envelope[6], envelope[7], envelope[8]]);
        let ct = &envelope[ENVELOPE_HEAD..];
        anyhow::ensure!(
            ct.len() % BLOCK == 0,
            "密文长度不是 16 的倍数：{}",
            ct.len()
        );
        let got = integrity(ct);
        anyhow::ensure!(
            got == expected,
            "integrity 校验失败：收到 {expected:08x}，算出 {got:08x}"
        );

        let mut buf = Dec::new(&self.key.into(), &self.iv.into())
            .decrypt_padded_vec_mut::<NoPadding>(ct)
            .map_err(|e| anyhow::anyhow!("CBC 解密失败：{e}"))?;

        anyhow::ensure!(
            buf.len() >= pad,
            "明文比填充还短：{} < {pad}",
            buf.len()
        );
        buf.truncate(buf.len() - pad);

        if ct.len() >= BLOCK {
            self.iv.copy_from_slice(&ct[ct.len() - BLOCK..]);
        }
        Ok(buf)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn addr(s: &str) -> SocketAddrV4 {
        s.parse().unwrap()
    }

    fn unhex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
            .collect()
    }

    /// 两次真机投流的 authKey 都逐字符命中。
    #[test]
    fn derives_auth_key_like_real_capture() {
        // run1
        let got = derive_auth_key(addr("192.168.5.2:8899"), addr("192.168.5.192:43214"));
        assert_eq!(got, "40b5111a1ad5d58202b210ecfd47b95f");
        // run2
        let got = derive_auth_key(addr("192.168.5.2:8899"), addr("192.168.5.192:42272"));
        assert_eq!(got, "24973c51dad2269c0a2322a9d288bf98");
    }

    /// 真机帧的 integrity 字段复现（run2 的 cmd 2 in / cmd 3 in）。
    #[test]
    fn integrity_matches_real_frames() {
        // cmd=2 in, integrity 字段 = 0e9d8a76
        let c2in = unhex(
            "000701e0020e9d8a761a9468ed86975d2c330fcd8637069c43cd89cc0596bb24\
             99224245cb60b8a208427af1fad4f6d6c5fce500de07a5d2561927d5fa47dcb8\
             042c95e2d46e3510bf",
        );
        assert_eq!(integrity(&c2in[ENVELOPE_HEAD..]), 0x0e9d_8a76);

        // cmd=3 in, integrity 字段 = 70e42d66
        let c3in = unhex(
            "000701e00f70e42d6604a846f706603e6dcefc7652f62cbbf9d8443ee63fabe1\
             20989d67047b7b4a72a1c8a89f4a73df50931e2e51ebb222a06a5eec3f8e941e\
             613bea51507a66ce537662891e566b3ea5d95a2c42e48e9730ec7dc588330d10\
             e750a602c04b399361d3d99f03d1bbebd8fe65a7533254f450d04254cc9a770e\
             80735475a615481715",
        );
        assert_eq!(integrity(&c3in[ENVELOPE_HEAD..]), 0x70e4_2d66);
    }

    /// 用真机 authKey 解开真机 cmd=3 in：明文是 OPack 头 + JSON。
    #[test]
    fn opens_real_frame_with_chained_iv() {
        let ak = "24973c51dad2269c0a2322a9d288bf98";
        let c2in = unhex(
            "000701e0020e9d8a761a9468ed86975d2c330fcd8637069c43cd89cc0596bb24\
             99224245cb60b8a208427af1fad4f6d6c5fce500de07a5d2561927d5fa47dcb8\
             042c95e2d46e3510bf",
        );
        let c3in = unhex(
            "000701e00f70e42d6604a846f706603e6dcefc7652f62cbbf9d8443ee63fabe1\
             20989d67047b7b4a72a1c8a89f4a73df50931e2e51ebb222a06a5eec3f8e941e\
             613bea51507a66ce537662891e566b3ea5d95a2c42e48e9730ec7dc588330d10\
             e750a602c04b399361d3d99f03d1bbebd8fe65a7533254f450d04254cc9a770e\
             80735475a615481715",
        );
        let mut c = DirectionalCipher::from_auth_key(ak).unwrap();
        // 本方向上一帧就是 cmd=2 in
        c.chain_from(&c2in[ENVELOPE_HEAD..]).unwrap();
        let pt = c.open(&c3in).unwrap();
        assert_eq!(&pt[..9], &[0x03, b'a', b'c', b'k', 0x1e, 0x00, 0x00, 0x00, 0x68]);
        assert!(
            pt[9..].starts_with(b"{\n\t\"authMsgAck\": \"45dd43f3"),
            "明文尾部不符：{:?}",
            String::from_utf8_lossy(&pt[9..40.min(pt.len())])
        );
    }

    /// seal → open 往返，并且 IV 链随帧推进。
    #[test]
    fn seal_open_roundtrip_and_chain() {
        let ak = "24973c51dad2269c0a2322a9d288bf98";
        let mut enc = DirectionalCipher::from_auth_key(ak).unwrap();
        let mut dec = DirectionalCipher::from_auth_key(ak).unwrap();

        let p1 = b"{\n\t\"authMsg\": \"3e94fe0be218d1057eafcef534de7eff\" \n} \n";
        let e1 = enc.seal(p1).unwrap();
        assert_eq!(&e1[..4], &ENVELOPE_MAGIC);
        assert_eq!(dec.open(&e1).unwrap(), p1);

        let p2 = b"{\n\t\"result\": \"0\" \n} \n";
        let e2 = enc.seal(p2).unwrap();
        assert_eq!(dec.open(&e2).unwrap(), p2);

        // 解完第二帧后，IV 应等于第二帧密文末 16 字节
        let ct2 = &e2[ENVELOPE_HEAD..];
        assert_eq!(dec.iv().as_slice(), &ct2[ct2.len() - BLOCK..]);
    }

    #[test]
    fn rejects_broken_integrity() {
        let ak = "24973c51dad2269c0a2322a9d288bf98";
        let mut enc = DirectionalCipher::from_auth_key(ak).unwrap();
        let mut dec = DirectionalCipher::from_auth_key(ak).unwrap();
        let mut e = enc.seal(b"{\"x\":1}").unwrap();
        let last = e.len() - 1;
        e[last] ^= 0xff;
        assert!(dec.open(&e).is_err());
    }

    #[test]
    fn padding_is_one_to_sixteen() {
        let ak = "24973c51dad2269c0a2322a9d288bf98";
        let mut c = DirectionalCipher::from_auth_key(ak).unwrap();
        for len in [0usize, 1, 15, 16, 17, 31, 32] {
            let e = c.seal(&vec![0x41u8; len]).unwrap();
            let pad = e[4] as usize;
            assert!((1..=16).contains(&pad), "len={len} pad={pad}");
            assert_eq!(e.len(), ENVELOPE_HEAD + (len + pad));
        }
    }
}
