# sa-media 任务：MiPlay 净室媒体层

你是 Rust 实现者。目标：在净室 crate 里补出 **MiPlay 媒体层**，把「加密媒体帧」变成「可播 PCM」。

## 0. 先读这两份（必须）

1. `/vol2/1000/workspace/FnDepot/mike-hyper/docs/miplay-phase2-brief.md` —— 环境硬事实与约束
2. `/vol2/1000/workspace/FnDepot/mike-hyper/src/continuity-runtime-linux/src/bin/miplay-native.rs` 的文件头注释（说明哪些没实现）

## 1. 你的写入范围（严格遵守，越界即失败）

**只允许**创建/修改：
- `src/miplay/media/mod.rs`
- `src/miplay/media/` 下你新建的任何文件
- `tests/miplay_media.rs`（新建）
- `tests/fixtures/` 下你新建的 fixture

**禁止**修改：`src/lib.rs`、`Cargo.toml`、`Cargo.lock`、`src/bin/miplay-native.rs`、
`src/miplay/mod.rs`、`src/miplay/control/**`、任何 `/var/apps/**` 或 `/vol2/@appcenter/**`。
（`src/miplay/mod.rs` 已经声明了 `pub mod media;`，`Cargo.toml` 已经加好 `aes = "0.8.4"`，直接用。）

## 2. 要交付的 API（签名请照这个来，集成方会按此调用）

```rust
// src/miplay/media/mod.rs
pub mod cbc;
pub mod adts;
pub mod aac;

/// 一条媒体帧解密 + 解码后的结果
pub struct DecodedAudio {
    pub pcm: Vec<u8>,          // s16le，双声道交错
    pub sample_rate: u32,      // 通常 44100
    pub channels: u16,         // 通常 2
}

/// 有状态解码器：连续喂入媒体帧，产出 PCM
pub struct MediaDecoder { /* ... */ }

impl MediaDecoder {
    /// key 长度必须是 16/24/32；iv 长度 16。返回 Err 表示参数非法。
    pub fn new(key: &[u8], iv: &[u8]) -> anyhow::Result<Self>;
    /// 喂入一段「加密的」媒体载荷（可能是 CBC 密文或已解密的 ADTS，见 §3）
    pub fn push_encrypted(&mut self, payload: &[u8]) -> anyhow::Result<DecodedAudio>;
    /// 直接喂 ADTS 字节（用于测试与明文路径）
    pub fn push_adts(&mut self, adts: &[u8]) -> anyhow::Result<DecodedAudio>;
}
```

## 3. 协议事实（黑盒抓包得来，别改）

### 3.1 控制帧外层结构（供你理解，control 层自己实现，你不用管）

实测 `wire_body_hex` 帧头恒为 **9 字节**：`magic4(000701e0) + pad(1B) + mid(4B)`，
密文从 offset 9 开始，长度恒为 16 的倍数，且满足 **`pad + 明文长 == 密文长`**。
例：

| 命令 | wire 总长 | magic4 | pad | mid4 | 密文长 | 明文长 |
|---|---|---|---|---|---|---|
| cid=26 in | 25 | `000701e0` | `10`(=16) | `945626fd` | 16 | 0 |
| cid=88 in | 41 | `000701e0` | `08`(=8)  | `7de857f0` | 32 | 24 |
| cid=53 out | 25 | `000701e0` | `0b`(=11) | `739a38ca` | 16 | 5 |
| cid=26 outer=4 in | 41 | `000701e0` | `0c`(=12) | `13b56a22` | 32 | 20 |

（65 条抓包全部验证，无例外。`mid4` 语义未知，疑似 nonce。）

### 3.2 媒体层黑盒线索（第三方二进制字符串，只有名字，无语义）

`media AES key`、`media AES IV`、`decrypt media AES-CBC prefix`、
`AAC-LC`/`AAC-SSR`/`AAC-LTP`、`pes_payload_bytes`、`buffered_adts_bytes`、
`decode AAC-LC frame`、`audio_pcm_decoded`、`aac_payload_prefix_hex`、
`aac_first_element_id`、`initialize AAC-LC decoder`。

**重要：`media AES key` 从哪里来，抓包里从未出现过 `SetMirrorKey` 事件，即真实 key 来源未知。**
所以你的实现必须做到：**算法正确、可注入 key、有单测覆盖，但不假设 key 从哪来**。

### 3.3 抓包 fixture 位置

`tests/fixtures/miplay-capture-20261217.json` —— 65 条 `protocol_trace`，
字段含 `command_id`/`outer_type`/`direction`/`wire_body_hex`/`payload_utf8`/`plaintext_body_utf8` 等。
**注意：抓包里没有真实媒体帧**，媒体通道从未建立。别指望从里面找 AAC 数据。

## 4. 三个子模块的分工

### `cbc.rs` —— AES-CBC 解密（手写，不许新增依赖）

- 只用 `aes = "0.8.4"` 的 `aes::cipher::{BlockDecrypt, KeyInit, Block}`
- 自己实现 CBC 链：`P_i = D(C_i) XOR C_{i-1}`，`C_0 = IV`
- 自己实现 PKCS#7 去填充（注意 pad 字节可能为 0，抓包里有 `0b`/`0c`/`10` 这种非标准值 →
  **当 pad 字节 > 16 或 > 块长时，不要报错崩掉，原样返回并在文档里记一笔**）
- 必须支持 `key` 16/24/32 字节（AES-128/192/256）
- 单测：用 NIST SP 800-38A 的 AES-128-CBC 官方测试向量（F.2.1 节，已知 key/iv/明文/密文）

### `adts.rs` —— ADTS 帧解析

- 解析 7 字节 ADTS 头（`0xFFFx` 同步字、profile、sampling_frequency_index、
  channel_configuration、frame_length、number_of_raw_data_blocks_in_frame）
- 从一段字节流里切出所有完整 ADTS 帧；不完整尾巴要能留在缓冲里等下次
- 采样率表要完整（index 0..=12）
- 单测：用 `tests/fixtures/sine440-2s.aac`（ffmpeg 生成的 2 秒 440Hz AAC，已存在），
  断言能切出 > 50 帧、每帧 `frame_length` 与切片长度一致、总长度等于文件长度

### `aac.rs` —— AAC-LC 解码（调 ffmpeg 子进程）

- 用 `std::process::Command` 起 `ffmpeg`，参数形如：
  `-hide_banner -loglevel error -f aac -i pipe:0 -f s16le -ar 44100 -ac 2 pipe:1`
- 用长驻子进程（`MediaDecoder` 持有 `Child` + stdin/stdout），不要每帧起一次
- 写入 ADTS 帧到 stdin，从 stdout 读 s16le
- 读不到数据时不要阻塞死等：用短超时或非阻塞读，返回空 `pcm`
- **ffmpeg 不存在或起不来时，返回明确的 `anyhow` 错误，不要 panic**
- 单测：把 `sine440-2s.aac` 整个喂进去，断言输出 PCM 长度 ≈ 44100*2*2*2 = 352800 字节（±10%），
  且至少有一个样本非零

## 5. 验证命令（必须自己跑通再交回）

```bash
cd /vol2/1000/workspace/FnDepot/mike-hyper/src/continuity-runtime-linux
export PATH="$HOME/.rustup/toolchains/stable-x86_64-unknown-linux-gnu/bin:$PATH"
cargo build --release --offline
cargo test --offline --lib
cargo test --offline --test miplay_media
```

全部必须绿。网络不通，**不要** `cargo add` 任何东西，**不要**让 cargo 尝试联网。

## 6. 交回格式

用中文回一段：
1. 实际建了哪些文件（路径）
2. 三个子模块各自实现了什么，哪些是**已用单测证明**的，哪些是**未验证的假设**
3. 测试命令的最终输出（贴 `test result:` 那几行）
4. 明确列出「我不知道/没验证」的点
