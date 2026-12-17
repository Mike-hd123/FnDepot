# sa-control 任务：MiPlay 净室控制层

你是 Rust 实现者。目标：在净室 crate 里补出 **MiPlay 8899 控制通道**的帧编解码与命令分发，
让接收端能真正应答手机的 `getMediaInfo` / `getState` / `isSameAccount` 等查询。

## 0. 先读这两份（必须）

1. `/vol2/1000/workspace/FnDepot/mike-hyper/docs/miplay-phase2-brief.md` —— 环境硬事实与约束
2. `/vol2/1000/workspace/FnDepot/mike-hyper/src/continuity-runtime-linux/src/bin/miplay-native.rs` 文件头注释

## 1. 你的写入范围（严格遵守，越界即失败）

**只允许**创建/修改：
- `src/miplay/control/mod.rs`
- `src/miplay/control/` 下你新建的任何文件
- `tests/miplay_control.rs`（新建）

**禁止**修改：`src/lib.rs`、`Cargo.toml`、`Cargo.lock`、`src/bin/miplay-native.rs`、
`src/miplay/mod.rs`、`src/miplay/media/**`、`tests/fixtures/**`、任何 `/var/apps/**` 或 `/vol2/@appcenter/**`。
（`src/miplay/mod.rs` 已声明 `pub mod control;`，`Cargo.toml` 已加好 `aes = "0.8.4"`。）

## 2. 要交付的 API（签名照这个来）

```rust
// src/miplay/control/mod.rs
pub mod frame;
pub mod command;
pub mod reply;

/// 一条控制帧
#[derive(Debug, Clone)]
pub struct ControlFrame {
    pub outer_type: u8,       // 实测见过 0 与 4
    pub command_id: u16,      // 实测见过 14,15,22,23,26,27,30,52,53,88,89
    pub body: Vec<u8>,        // 解密后的载荷（JSON 或二进制）
}

impl ControlFrame {
    pub fn json(&self) -> Option<serde_json::Value>;  // body 能当 JSON 解析时返回
}

/// 帧编解码：有状态，持有 AES 会话密钥
pub struct FrameCodec { /* ... */ }

impl FrameCodec {
    /// key 长度 16/24/32。会话密钥未知时的来源由集成方决定，本层只接受注入。
    pub fn new(key: &[u8]) -> anyhow::Result<Self>;
    /// 从字节流里尽可能多地切出完整帧，返回帧 + 消耗的字节数。
    pub fn decode(&mut self, buf: &[u8]) -> anyhow::Result<(Vec<ControlFrame>, usize)>;
    /// 把一帧编码成可写入 socket 的字节。
    pub fn encode(&mut self, frame: &ControlFrame) -> anyhow::Result<Vec<u8>>;
}

/// 命令应答器：给定请求帧，产出应答帧（或 None 表示无需应答）
pub struct Responder { /* ... */ }
impl Responder {
    pub fn new() -> Self;
    /// `is_same_account`: 我们是否与手机属于同一小米账号
    pub fn set_same_account(&mut self, yes: bool);
    pub fn respond(&mut self, request: &ControlFrame) -> anyhow::Result<Option<ControlFrame>>;
}
```

## 3. 帧格式实测（黑盒抓包，必须严格照做）

fixture：`tests/fixtures/miplay-capture-20261217.json`（65 条 `protocol_trace`）
字段：`command_id`、`outer_type`、`direction`（in/out/unhandled）、`wire_body_hex`、
`wire_body_length`、`body_length`、`payload_utf8`、`plaintext_body_utf8`、`sequence`、`encrypted`。

### 3.1 外层前缀

所有帧的 `wire_body_hex` 都以 `000701e0` 开头，随后 **1 字节 pad 计数**，之后是密文：

| cid | outer | wire 总长 | magic4 | pad | mid4 | 密文长 | 明文长 | 校验 |
|---|---|---|---|---|---|---|---|---|
| 26 | 0 | 25 | `000701e0` | `0x10`=16 | `945626fd` | 16 | 0 | pad+pt=ct ✅ |
| 27 | 0 | 25 | `000701e0` | `0x10`=16 | `783fb5f3` | 16 | 0 | ✅ |
| 88 | 0 | 41 | `000701e0` | `0x08`=8  | `7de857f0` | 32 | 24 | ✅ |
| 89 | 0 | 25 | `000701e0` | `0x10`=16 | `fca8b5ee` | 16 | 0 | ✅ |
| 53 | 0 | 25 | `000701e0` | `0x0b`=11 | `739a38ca` | 16 | 5 | ✅ |
| 26 | 4 | 41 | `000701e0` | `0x0c`=12 | `13b56a22` | 32 | 20 | ✅ |
| 22 | 4 | 41 | `000701e0` | `0x10`=16 | `d234b3c8` | 32 | 16 | ✅ |
| 23 | 4 | 25 | `000701e0` | `0x0b`=11 | `276b9619` | 16 | 5 | ✅ |
| 14 | 0 | 25 | `000701e0` | `0x10`=16 | `88fb23ee` | 16 | 0 | ✅ |

**关键结论（65 条抓包全部验证，无例外）**：
- 帧头恒为 **9 字节**：`magic4(000701e0) + pad(1B) + mid(4B)`
- 密文从 offset 9 开始，长度**恒为 16 的倍数**
- 不变式：**`pad + 明文长 == 密文长`**（12 种命令/方向组合全部成立）
- `mid4` 每帧都不同，与 sequence 无明显关系，语义未知（疑似 nonce/counter）



### 3.2 命令 ID 与载荷实测

| cid | 方向 | 明文 |
|---|---|---|
| 26 | in | `{"getMediaInfo":"1"}`（outer=4）← **第三方 bridge 标记 unhandled，正是我们要补的** |
| 22 | in | `{"getState":"1"}`（outer=4） |
| 88 | in | `{"canAlonePlayCtrl":"1"}` / `{"sourceName":"K60 Pro","mSourceBtMac":"FBB3..."}` / **`{"isSameAccount":0}`** |
| 14 | in | 空 |
| 52 | in | 空 |
| 30 | in | 空 |
| 27 | out | 空（对 26 的应答） |
| 89 | out | 空（对 88 的应答） |
| 23 | out | 二进制 5 字节 `0000000003` |
| 53 | out | 二进制 5 字节 `0000000001` |
| 15 | out | 二进制 5 字节 `0000000032` |

### 3.3 握手阶段实测（9 条 `interconnect_stage`）

全部 `playable: false`、`vendor_attestation_verified: false`；
`identity_exchanged` 那条：`account_bound: false`、`identity_provenance: "local_system"`。

### 3.4 第三方二进制字符串（只有名字，无语义）

`parse SetMirrorKey JSON`、`SetMirrorKey is missing `、`authKey`、`Keystream`、`Keystream_keys_ready`、
`play_source`、`media_opening`、`source_open_command`、`safety_challenge_sent`、
`tv_unprotected_stream`、`same_control_session`、`media_key_selected`、`encrypted_media_expected`、
`Open URL does not start with wfd://`、`parse Open IPv4 address`、`parse Open RTSP port`、
`mediaInfo`/`mediaInfoEx`/`mediaMetaData`/`mTitle`/`mArtist`/`mDuration`/`mPosition`/`mCoverUrl`、
`sourceName`/`alonePlayCapacity`/`canHeadsetCtrl`/`canRevCtrl`/`deviceType`/`model`/`needAblum`/`needLrc`/`needPos`/`romVersion`/`support`、
`mediaState`/`playState`、`FUSIONPLAY_MIPLAY_DIAGNOSTIC_ACCOUNT_ID`。

**注意**：`SetMirrorKey`、`wfd://`、`Open` 在抓包里**从未出现过**，属于未验证区域。
你的实现要**留出接口**（能解析、能构造），但**不要假装知道 payload 语义**，
解析失败要返回明确错误而不是 panic。

## 4. 必须做到的行为

1. **`decode` 容错**：输入被截断时不报错，返回 `(已切出的帧, 已消耗字节数)`；
   遇到未知 magic 要能**跳过 1 字节重新同步**（抓包里出现过 `invalid MiPlay control header` 类故障）
2. **pad 字节异常**（`0x0b`/`0x0c`/`0x10` 等 > 块长的值）时不要崩，按「密文长 - pad」算明文长，
   若算出负数或越界则原样返回密文并在 `ControlFrame` 上标记
3. **`Responder::respond`**：
   - `getMediaInfo`（cid 26 / outer 4）→ 返回带 `mediaInfo` 结构的应答（字段用 §3.4 列的名字）
   - `getState`（cid 22 / outer 4）→ 返回 `mediaState` / `playState`
   - `isSameAccount`（cid 88）→ 按 `set_same_account()` 的值应答
   - `canAlonePlayCtrl` → 应答 `alonePlayCapacity`
   - 未知命令 → 返回 `None`，并在 `Responder` 里记一条计数，便于诊断
4. **单测覆盖**：用 fixture 里的真实 `wire_body_hex` 造回归测试——
   断言 pad 计数、密文长、明文长与表里一致；断言 `{"getMediaInfo":"1"}` 能被识别为 cid 26 / outer 4

## 5. 验证命令（必须自己跑通再交回）

```bash
cd /vol2/1000/workspace/FnDepot/mike-hyper/src/continuity-runtime-linux
export PATH="$HOME/.rustup/toolchains/stable-x86_64-unknown-linux-gnu/bin:$PATH"
cargo build --release --offline
cargo test --offline --lib
cargo test --offline --test miplay_control
```

全部必须绿。网络不通，**不要** `cargo add` 任何东西。

## 6. 交回格式

用中文回一段：
1. 实际建了哪些文件（路径）
2. 帧格式的最终结论（前缀/pad/长度关系，用实测表证明）
3. 命令分发表覆盖了哪些、哪些是猜的
4. 测试命令的最终输出（贴 `test result:` 那几行）
5. 明确列出「我不知道/没验证」的点
