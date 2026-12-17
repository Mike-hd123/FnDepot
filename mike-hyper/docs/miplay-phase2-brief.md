# MiPlay 净室实现 Phase 2 任务简报（内部）

> 给子代理的共同前提。只描述**事实与约束**，不含结论猜测。

## 1. 环境硬事实

| 项 | 事实 |
|---|---|
| 仓库 | `/vol2/1000/workspace/FnDepot/mike-hyper/src/continuity-runtime-linux` |
| crate | `mi-continuity-linux` v1.2.0，`edition = "2024"` |
| **必须用** | `export PATH="$HOME/.rustup/toolchains/stable-x86_64-unknown-linux-gnu/bin:$PATH"`（cargo 1.100.1 / rustc 1.100.1） |
| **不能用** | 系统 `/usr/bin/cargo`（1.65，不支持 edition 2024） |
| 网络 | **crates.io 完全不可达**（curl 返回 000）。只能 `cargo build --offline` |
| 离线缓存 | `~/.cargo/registry` 有 232 个 crate。**`aes 0.8.4` / `cipher 0.4.4` / `inout 0.1.4` / `block-padding 0.3.3` 已在缓存**（`aes-gcm` 的传递依赖），`Cargo.lock` 已锁定 |
| **没有** `cbc` crate | 必须用 `aes::cipher::BlockDecrypt` + 手写 CBC 链 + 手写 PKCS#7，不可新增依赖 |
| ffmpeg | `/usr/bin/ffmpeg` 8.1.1 可用，含 `aac` / `aac_fixed` / `libfdk_aac` 解码器 |
| 构建验证 | `cargo build --release --offline` 与 `cargo test --offline --lib` 均可通过（现有 38 个测试全绿） |

## 2. 实测证据（唯一可信来源）

**事件流**：`/vol2/1000/workspace/captures/bridge-events-20261217-193140.jsonl`（354 条）
**PCM 抓包**：`/tmp/pcm-loop.pcap`、`/tmp/pcm2.pcap`、`/tmp/pcm3.pcap`（合计 3.1MB，全部非零=0）

### 2.1 控制通道（TCP 8899）实测序列

手机 `192.168.5.192:41200` → NAS `192.168.5.2:8899`。序列号 198–230：

| seq | 方向 | command_id | outer_type | 明文/密文 |
|---|---|---|---|---|
| 198–211 | in/out | 26 / 27 | 0 | 密文，wire_body 25 字节 |
| 212–222 | in | 88 | 0 | 密文，解密后是 JSON |
| 212–222 | out | 89 | 0 | 密文，明文体 `0000000001` |
| 215 | in | 88 | 0 | `{"sourceName":"K60 Pro","mSourceBtMac":"FBB3..."}` |
| **218** | **in** | **88** | 0 | **`{"isSameAccount":0}`** ← 手机判定接收端非同一小米账号 |
| 219 | in/out | 52 / 53 | 0 | 明文体 `0000000001` |
| **223** | **in** | **26** | **4** | **`{"getMediaInfo":"1"}`** ← 第三方 bridge 标记 `unhandled` |
| 224 | in/out | 14 / 15 | 0 | 明文体 `0000000032` |
| 225 | in | 22 | 4 | `{"getState":"1"}` |
| 226 | in | 26 | 4 | `{"getMediaInfo":"1"}`（第二次，仍 unhandled） |

`full_command_id` = 1050 对应 `command_id=26` + `outer_type=4`。

### 2.2 握手阶段实测

9 条 `interconnect_stage` 事件，**全部** `playable: false`、`vendor_attestation_verified: false`。
其中 1 条 `identity_exchanged`：`account_bound: false`、`identity_provenance: "local_system"`。

### 2.3 从未出现过的事件（抓包里 0 次）

`SetMirrorKey`、`media_key_selected`、`encrypted_media_expected`、`media_opening`、
`source_open_command`、`play_source`、`decrypt media AES-CBC`、`decode AAC-LC`、
`audio_pcm_decoded`、任何 `wfd://` / RTSP / `com.milink.service:smartplay` 字样。

### 2.4 第三方 bridge 二进制字符串（黑盒线索，仅协议样本，不可抄代码）

`/vol2/@appcenter/mike-hyper/mixplay/.venv/lib/python3.12/site-packages/mixplay/bin/miplay-bridge`

关键串：`media AES key`、`media AES IV`、`decrypt media AES-CBC prefix`、`AAC-LC`、`AAC-SSR`、`AAC-LTP`、
`pes_payload_bytes`、`buffered_adts_bytes`、`decode AAC-LC frame`、`audio_pcm_decoded`、
`aac_payload_prefix_hex`、`aac_first_element_id`、`initialize AAC-LC decoder`、
`parse SetMirrorKey JSON`、`authKey`、`Keystream`、`Keystream_keys_ready`、
`play_source`、`media_opening`、`source_open_command`、`safety_auth_received`、
`tv_unprotected_stream`、`same_control_session`、`media_key_selected`、`encrypted_media_expected`。

该二进制内 **`cookie` / `userId` / `passToken` 各 0 命中**，即它不读小米账号。

## 3. 我们自己的既有代码（可复用）

| 文件 | 行数 | 可用内容 |
|---|---|---|
| `src/bin/miplay-native.rs` | 656 | argv 契约（8 参数）、`emit()` JSON 事件、`self_test_pcm()`、mDNS 发现、`handshake::sync_target` 接线、stdin 命令入口、`run_receive()` |
| `src/account.rs` | 366 | `login_with_passtoken()`（passToken→serviceToken）、`Session { user_id, service_token, .. }`、`read_session()`、`device_certificate()` |
| `src/handshake.rs` | 1005 | `SessionConfig`、`sync_target()`、`SyncEvent` 枚举、P-256 ECDH + HKDF + AES-256-GCM、`:389` 已算 `account_id = Sha256(user_id)` 并放进 device message |
| `src/mdns.rs` | 541 | `MdnsBrowser`、`DiscoveredEndpoint`、`:423` 已解析 TXT 的 `AppData=` |
| `src/wire.rs` | — | protobuf 基础字段读写 |

**当前 `miplay-native.rs` 明确未实现**（文件头注释原文）：RTSP `wfd://` / `Open` / `SetMirrorKey`、
`com.milink.service:smartplay`、media AES-CBC decrypt、AAC-LC decode、
`audio_synchronization` / `output_latency_ms` 时钟处理。

## 4. 硬约束

1. **不改运行时**：`/var/apps/mike-hyper/**` 一律只读。不要重启、不要替换 `/vol2/@appcenter/mike-hyper/**`。
2. **不碰第三方二进制**：只能 `strings` 读它做协议样本，不得反编译、复制、嵌入其代码。
3. **不新增依赖**（网络不通），只许用 `Cargo.lock` 里已有的 crate。
4. **不 git commit / push**。只改工作区文件。
5. 改动前对要修改的文件留 `.bak_20261217` 备份。
6. 交付必须能 `cargo build --release --offline` 通过且 `cargo test --offline --lib` 全绿。
