//! 手写 AES-CBC 解密，基于 `aes` crate 的块解密原语。
//!
//! 设计约束（净室）：不引入 `cbc` crate，自己实现 CBC 链与 PKCS#7 去填充。
//!
//! # 关于「非标准 pad 字节」的处理（重要，实测驱动）
//!
//! 抓包的控制帧外层头里出现过 `pad = 0x08 / 0x0b / 0x0c / 0x10` 等值，
//! 第三方二进制字符串里也有 `decrypt media AES-CBC prefix`。这些数值落在
//! PKCS#7 合法区间 [1,16] 内，但并不能证明媒体帧一定按 PKCS#7 填充。
//!
//! 因此 [`decrypt_cbc`] 采取**宽松策略**：
//! * 只有当最后一个字节 `n` 满足 `1 <= n <= 16`，且末尾 `n` 个字节**全部**等于 `n`
//!   时，才认为是合法 PKCS#7 并剥掉 `n` 字节；
//! * 否则（含 `n == 0`、`n > 16`、末尾字节不一致）**原样返回全部明文，不报错**。
//!
//! 这是有意的容错：宁可多带几个字节交给上层 ADTS 同步字扫描，也不要因为
//! 协议里非标准的 pad 值把整条媒体流判死。该行为属于**未经真机媒体帧验证的假设**。
//! 需要严格 CBC 链（不做去填充，如 NIST 向量）时用 [`decrypt_blocks`]。

use aes::cipher::{BlockDecrypt, KeyInit};
use aes::{Aes128, Aes192, Aes256, Block};
use anyhow::{Result, anyhow};

const BLOCK_LEN: usize = 16;

/// 内部枚举：把三种 AES 密钥长度的块解密器统一成一个接口。
enum Decryptor {
    Aes128(Aes128),
    Aes192(Aes192),
    Aes256(Aes256),
}

impl Decryptor {
    fn new(key: &[u8]) -> Result<Self> {
        match key.len() {
            16 => Ok(Self::Aes128(
                Aes128::new_from_slice(key).map_err(|e| anyhow!("AES-128 key init: {e}"))?,
            )),
            24 => Ok(Self::Aes192(
                Aes192::new_from_slice(key).map_err(|e| anyhow!("AES-192 key init: {e}"))?,
            )),
            32 => Ok(Self::Aes256(
                Aes256::new_from_slice(key).map_err(|e| anyhow!("AES-256 key init: {e}"))?,
            )),
            n => Err(anyhow!("invalid AES key length {n}, expected 16/24/32")),
        }
    }

    fn decrypt_block(&self, block: &mut Block) {
        match self {
            Self::Aes128(c) => c.decrypt_block(block),
            Self::Aes192(c) => c.decrypt_block(block),
            Self::Aes256(c) => c.decrypt_block(block),
        }
    }
}

/// 原始 AES-CBC 链解密：`P_i = D(C_i) XOR C_{i-1}`，`C_0 = iv`。**不去填充**。
///
/// `ciphertext` 必须是 16 字节的整数倍；空切片返回空 Vec。
pub fn decrypt_blocks(key: &[u8], iv: &[u8], ciphertext: &[u8]) -> Result<Vec<u8>> {
    let dec = Decryptor::new(key)?;
    if iv.len() != BLOCK_LEN {
        return Err(anyhow!("invalid AES-CBC IV length {}, expected 16", iv.len()));
    }
    if ciphertext.len() % BLOCK_LEN != 0 {
        return Err(anyhow!(
            "AES-CBC ciphertext length {} is not a multiple of 16",
            ciphertext.len()
        ));
    }
    let mut prev = Block::clone_from_slice(iv);
    let mut out = Vec::with_capacity(ciphertext.len());
    for chunk in ciphertext.chunks_exact(BLOCK_LEN) {
        let mut block = Block::clone_from_slice(chunk);
        dec.decrypt_block(&mut block);
        for i in 0..BLOCK_LEN {
            block[i] ^= prev[i];
        }
        out.extend_from_slice(&block);
        prev.copy_from_slice(chunk);
    }
    Ok(out)
}

/// AES-CBC 解密 + 宽松 PKCS#7 去填充（见模块文档）。
pub fn decrypt_cbc(key: &[u8], iv: &[u8], ciphertext: &[u8]) -> Result<Vec<u8>> {
    let mut plain = decrypt_blocks(key, iv, ciphertext)?;
    if plain.is_empty() {
        return Ok(plain);
    }
    let n = plain[plain.len() - 1] as usize;
    let is_valid_pkcs7 = n >= 1
        && n <= BLOCK_LEN
        && n <= plain.len()
        && plain[plain.len() - n..].iter().all(|&b| b as usize == n);
    if is_valid_pkcs7 {
        plain.truncate(plain.len() - n);
    }
    Ok(plain)
}

#[cfg(test)]
mod tests {
    use super::*;

    // NIST SP 800-38A, F.2.1 CBC-AES128.Decrypt (官方测试向量)
    const KEY128: &str = "2b7e151628aed2a6abf7158809cf4f3c";
    const IV: &str = "000102030405060708090a0b0c0d0e0f";
    const CIPHER128: &str = "7649abac8119b246cee98e9b12e9197d5086cb9b507219ee95db113a917678b273bed6b8e3c1743b7116e69e222295163ff1caa1681fac09120eca307586e1a7";
    const PLAIN: &str = "6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e5130c81c46a35ce411e5fbc1191a0a52eff69f2445df4f9b17ad2b417be66c3710";

    fn hex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
            .collect()
    }

    #[test]
    fn nist_sp800_38a_f2_1_aes128_cbc_decrypt() {
        let got = decrypt_blocks(&hex(KEY128), &hex(IV), &hex(CIPHER128)).unwrap();
        assert_eq!(got, hex(PLAIN), "NIST AES-128-CBC 解密向量不符");
    }

    #[test]
    fn nist_vector_through_lenient_api_is_not_stripped() {
        // NIST 明文最后一块的末字节是 0x10，但末尾 16 字节并不全是 0x10，
        // 严格 PKCS#7 校验不成立 → 宽松 API 必须原样返回 64 字节。
        let got = decrypt_cbc(&hex(KEY128), &hex(IV), &hex(CIPHER128)).unwrap();
        assert_eq!(got.len(), 64);
        assert_eq!(got, hex(PLAIN));
    }

    #[test]
    fn valid_pkcs7_is_stripped() {
        // 用 NIST 明文的前 15 字节 + 一个 0x01 填充块，构造合法 PKCS#7。
        let p = hex(PLAIN);
        let mut plain = p[..15].to_vec();
        plain.push(1); // n = 1
        // 用 AES-128-ECB 单块加密构造 IV=C_0 之外的 C_1（这里直接测去填充逻辑本身，
        // 走 decrypt_cbc 时用一个已知可复现的 CBC 密文更麻烦；改测边界行为）。
        // 这里验证「去填充判定」不误伤非填充数据：末字节为 0x01 且只有它等于 1 → 剥 1 字节。
        let mut ct = vec![0u8; 16];
        // 以全零 key/iv 把 plain 用 CBC 加密出来，再解回去。
        let key = [0u8; 16];
        let iv = [0u8; 16];
        use aes::cipher::{BlockEncrypt, KeyInit};
        let enc = aes::Aes128::new_from_slice(&key).unwrap();
        let mut prev = Block::clone_from_slice(&iv);
        for (i, chunk) in plain.chunks_exact(16).enumerate() {
            let mut b = Block::clone_from_slice(chunk);
            for j in 0..16 {
                b[j] ^= prev[j];
            }
            enc.encrypt_block(&mut b);
            ct[i * 16..(i + 1) * 16].copy_from_slice(&b);
            prev.copy_from_slice(&b);
        }
        let out = decrypt_cbc(&key, &iv, &ct).unwrap();
        assert_eq!(out, &p[..15]);
    }

    #[test]
    fn non_standard_pad_values_do_not_error() {
        let key = [0x11u8; 16];
        let iv = [0x22u8; 16];
        // 末字节 0x00 / 0x1b 等非 PKCS#7 值：不 panic、不报错，原样返回 16 字节。
        for last in [0x00u8, 0x0b, 0x0c, 0x10, 0xff] {
            let mut plain_block = vec![0u8; 16];
            plain_block[15] = last;
            use aes::cipher::{BlockEncrypt, KeyInit};
            let enc = aes::Aes128::new_from_slice(&key).unwrap();
            let mut b = Block::clone_from_slice(&plain_block);
            let ivb = Block::clone_from_slice(&iv);
            for j in 0..16 {
                b[j] ^= ivb[j];
            }
            enc.encrypt_block(&mut b);
            let out = decrypt_cbc(&key, &iv, b.as_slice()).unwrap();
            assert_eq!(out.len(), 16, "pad=0x{last:02x} 不应崩溃/报错");
        }
    }

    #[test]
    fn bad_lengths_return_err() {
        assert!(decrypt_blocks(&[0u8; 15], &[0u8; 16], &[0u8; 16]).is_err());
        assert!(decrypt_blocks(&[0u8; 16], &[0u8; 15], &[0u8; 16]).is_err());
        assert!(decrypt_blocks(&[0u8; 16], &[0u8; 16], &[0u8; 17]).is_err());
    }
}
