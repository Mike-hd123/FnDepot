//! miplay::media 集成测试：通过公开 API 验证 CBC / ADTS / AAC 全链路。

use mi_continuity_linux::miplay::media::{MediaDecoder, aac, adts, cbc};
use std::{fs, time::Duration};

fn fixture() -> Vec<u8> {
    fs::read(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/tests/fixtures/sine440-2s.aac"
    ))
    .expect("sine440-2s.aac fixture")
}

fn hex(s: &str) -> Vec<u8> {
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap())
        .collect()
}

#[test]
fn cbc_nist_sp800_38a_f2_1() {
    let key = hex("2b7e151628aed2a6abf7158809cf4f3c");
    let iv = hex("000102030405060708090a0b0c0d0e0f");
    let ct = hex("7649abac8119b246cee98e9b12e9197d5086cb9b507219ee95db113a917678b273bed6b8e3c1743b7116e69e222295163ff1caa1681fac09120eca307586e1a7");
    let plain = hex("6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e5130c81c46a35ce411e5fbc1191a0a52eff69f2445df4f9b17ad2b417be66c3710");
    assert_eq!(cbc::decrypt_blocks(&key, &iv, &ct).unwrap(), plain);
    // 宽松 API 不误剥 NIST 向量（末尾 0x10 但并非全 0x10 填充）
    assert_eq!(cbc::decrypt_cbc(&key, &iv, &ct).unwrap(), plain);
}

#[test]
fn cbc_aes192_aes256_vectors() {
    let iv = hex("000102030405060708090a0b0c0d0e0f");
    let plain = hex("6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e5130c81c46a35ce411e5fbc1191a0a52eff69f2445df4f9b17ad2b417be66c3710");
    // 由 openssl enc -aes-{192,256}-cbc -nopad 对 NIST 明文加密得到（已与官方向量交叉核对）
    for (key, ct) in [
        (
            "8e73b0f7da0e6452c2f32b99ac700f692688f27f1c3514a4",
            "bc358f290a82c98815c582c4fa52512eb491e2ce940ca22fcd957daf20293613b5436cb84df980d1201f1884b8178e6fa333dd27c1cd13eeab8ea08d50354cfa",
        ),
        (
            "603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4",
            "f58c4c04d6e5f1ba779eabfb5f7bfbd69cfc4e967edb808d679f777bc6702c7d39f23369a9d9bacfa530e26304231461b2eb05e2c39be9fcda6c19078c6a9d1b",
        ),
    ] {
        assert_eq!(cbc::decrypt_blocks(&hex(key), &iv, &hex(ct)).unwrap(), plain);
    }
}

#[test]
fn adts_fixture_frames() {
    let data = fixture();
    let (frames, consumed) = adts::split_frames(&data);
    assert_eq!(consumed, data.len());
    assert!(frames.len() > 50);
    assert_eq!(frames.iter().map(|f| f.bytes.len()).sum::<usize>(), data.len());
    for f in &frames {
        assert!(adts::looks_like_adts(&f.bytes));
        assert_eq!(f.header.sample_rate().unwrap(), 44100);
        assert_eq!(f.header.frame_length, f.bytes.len());
    }
}

#[test]
fn aac_decodes_fixture_via_ffmpeg() {
    let data = fixture();
    let mut dec = aac::FfmpegAac::new().expect("ffmpeg 必须可用");
    let pcm = dec.feed_and_read(&data).unwrap();
    let expected = 44100 * 2 * 2 * 2;
    assert!(pcm.len() >= expected * 9 / 10 && pcm.len() <= expected * 11 / 10, "len={}", pcm.len());
    assert!(pcm.iter().any(|&b| b != 0));
}

#[test]
fn media_decoder_end_to_end() {
    let data = fixture();
    let mut dec = MediaDecoder::with_timeouts(
        &[0x2b, 0x7e, 0x15, 0x16, 0x28, 0xae, 0xd2, 0xa6, 0xab, 0xf7, 0x15, 0x88, 0x09, 0xcf, 0x4f, 0x3c],
        &[0u8; 16],
        Duration::from_millis(800),
        Duration::from_millis(200),
    )
    .unwrap();
    let out = dec.push_encrypted(&data).unwrap(); // 明文 ADTS 路径
    assert_eq!(out.sample_rate, 44100);
    assert_eq!(out.channels, 2);
    assert!(out.pcm.len() > 300_000, "len={}", out.pcm.len());
    assert!(out.pcm.iter().any(|&b| b != 0));
}

#[test]
fn media_decoder_bad_params() {
    assert!(MediaDecoder::new(&[0u8; 17], &[0u8; 16]).is_err());
    assert!(MediaDecoder::new(&[0u8; 16], &[0u8; 8]).is_err());
}
