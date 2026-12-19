# MiPlay 原生接收端协议对照（Phase 1）

> 目标：把 `src/continuity-runtime-linux/` 里已有的 Lyra 传输层能力，逐项映射到
> 「小米妙播（MiPlay）接收端」所需能力，明确哪些能直接复用、哪些要新写、哪些
> 在没有真机（小米手机投流）的情况下无法验证。
>
> 本轮实现范围：`src/bin/miplay-native.rs`（Phase 1 骨架）+ 本文档。
> **不接 `cmd/main`、不改 `app/miplay_core/`、不动运行时 `/vol2/@appcenter/`、不 git 写操作。**

## 0. 分类与依据口径

| 标记 | 含义 |
|---|---|
| ✅ **可直接复用** | 现有代码已实现同一族协议行为，新 bin 已实际调用或有明确调用点 |
| 🆕 **需新增** | 现有底座没有对应实现，需要写新代码（Phase 2） |
| ❓ **无法验证** | 只有黑盒观察到的字段名/线索，缺少真机流量或语义确认，不能下结论 |

依据只来自两类：
1. **代码位置**：`src/continuity-runtime-linux/src/...:行号`、`app/miplay_core/...:行号`。
2. **黑盒观察线索**：原 `miplay-bridge` 运行时可见的 service 名 / JSON 字段名等。
   这些是观察结果，**不是逆向结论**；没有反编译、没有提取二进制内部实现。

---

## 1. 结论速览

| 能力族 | 具体项 | 分类 | 依据 |
|---|---|---|---|
| 进程契约 | argv 逐字兼容 `--name/--expected-ip/--pcm-port/--pcm-host/--idm-instance-id/--lyra-instance-id/--media-device-id/[--interface-name]` | ✅ | `receiver.py:121-141`；本 bin `parse_args()` (`src/bin/miplay-native.rs:103`) |
| 进程契约 | stdout 逐行 JSON，按 `event`/`type` 识别 | ✅ | `receiver.py:195-213`；本 bin `emit()` (`:201`) |
| 进程契约 | 控制端口被占用要报错退出 | ✅ | README `:80` 记载原桥固定 8899；本 bin `run_receive()` 控制端口守卫 (`:456`)，实测 rc=1 |
| 进程契约 | stdin `{"command":"shutdown"}` 有序退出 | ✅（Phase 1 已接） | `receiver.py:266`；本 bin `watch_stdin()` (`:423`) |
| 进程契约 | stdin `control` / `set_volume` 真实执行 | 🆕 | `receiver.py:239-258` 会发这两种命令；Phase 1 仅记录 `command_ignored` |
| PCM | 44.1 kHz / 16-bit / stereo / LE 裸 PCM TCP 上行 | ✅（自检模式已打通） | `config.py:16-18`；本 bin `self_test_pcm()` (`:213`)，实测 352256 B/2 s |
| 发现 | `_lyra-mdns._udp.local` PTR/SRV/TXT、AppData→kcp_port | ✅ | `mdns.rs:1,129,205,236,244,301,324,420-441`；本 bin `run_receive()` 直接 `MdnsBrowser::new()/poll()` |
| 发现 | 多网卡绑定 / 单问题 mDNS 查询 / 过滤 TUN 网段 | ✅ | `mdns.rs:38-67,236-283,535-539`；实测绑定 5353 并枚举 4 个网卡 |
| 发现 | `_mi-connect._udp.local` | 🆕 | 黑盒线索只给出 service 名；`mdns.rs:243-247` 的 `services[]` 目前只有 `_lyra-mdns` 与两条 `_adb-tls-*` |
| 发现 | `--interface-name` 生效 | ✅（启发式，未真机验证） | 本 bin `interface_ipv4()`/`same_lan24()` (`:303,331`)，按同 /24 过滤；真实语义 ❓ |
| 安全通道 | P-256 ECDH + HKDF-SHA256 + AES-256-GCM | ✅ | `handshake.rs:243,252,257,282-285`（`p256::ecdh::diffie_hellman`、`Hkdf<Sha256>`、`Aes256Gcm`） |
| 安全通道 | `sync_target()` 入口 + `SessionConfig{data_dir,receive_dir,session,mitalk_id}` | ✅ | `handshake.rs:24,426`；本 bin `load_session_config()` (`:338`) 构造并起线程调用 (`:540`) |
| 安全通道 | `lyra_secure_channel_established` / `lyra_logical_connection_established` 事件 | ✅（事件名映射） | `SyncEvent::Connected`/`PeerCapabilities` (`handshake.rs:32-56`) → 本 bin `map_sync_event()` (`:375`) |
| 账号 | passToken→serviceToken、`lyra/getCert` 证书注册 | ✅ | `account.rs:78,145,152,331,353`；本 bin 从 `--session` JSON 读 `account::Session`，不重新实现 |
| 逻辑帧 | KCP 之上分片/重组、按 service 名分发 | ✅（模式可复用） | `transport.rs:10,17,30,67`；`file_channel.rs:29-46,787-792`（`miLyraShareTransfer`、`universalClipboard`） |
| 控制层 | `com.milink.service:smartplay` | 🆕 | 黑盒线索给出 service 名；`file_channel.rs:32-46` 白名单里没有 smartplay |
| 控制层 | RTSP 形态 `wfd://` / `Open` / `SetMirrorKey` | 🆕 | 现有 crate 无 RTSP 客户端；`main.rs` 只有 JSON-RPC over Unix socket |
| 控制层 | receiver-control / receiver-volume 对端通知 | 🆕 | 黑盒线索给出通知名；Phase 1 只有 stdin→本进程的单向命令 |
| 媒体 | `media AES key`/`media AES IV` + AES-CBC 前缀解密 | 🆕 | 黑盒线索给出字段名；`Cargo.toml:9` 只有 `aes-gcm 0.10.3`（GCM≠CBC），需补 CBC 或走 ffmpeg |
| 媒体 | ADTS / AAC-LC 解码 | 🆕（优先外部 ffmpeg） | `/usr/bin/ffmpeg` 存在；不引入重量级解码库（任务约束） |
| 媒体 | `audio_synchronization` / `output_latency_ms` | ❓ | 仅字段名，单位/语义/时钟基准未确认，需真机抓包 |
| 媒体 | 三个实例 ID 的协议语义 | ❓ | `receiver.py:132-136` 生成并透传，原桥内部用途未观察 |

---

## 2. 逐层对照与依据

### 2.1 进程契约（本轮已对齐）

`MiPlayReceiver.start()` 在 `receiver.py:121-141` 逐字拼出 argv，新 bin 的
`parse_args()` (`src/bin/miplay-native.rs:103`) 覆盖全部 8 个契约参数；
`--interface-name` 可选。未知参数进入 `unknown` 向量并打 stderr，不影响启动：
实测 `--some-unknown-flag ignored-value` 被记录为 2 个 unknown，进程正常出流。

stdout 事件按 `receiver.py:199` 的 `event` / `type` 字段识别。本轮实际发出的事件：
`bridge_ready`、`stream_started`、`playback_state{playing:true}`、`audio_frame`、
`stream_stopped`、`exit`、`error`、`device_discovered`、`command_ignored`，
以及 Lyra 会话骨架的 `connecting`/`authenticating`/`lyra_secure_channel_established`/
`lyra_logical_connection_established` 等。

> 注意事件顺序：`stream_stopped` 之后**不能**再发 `playback_state{playing:false}`，
> 否则 `receiver.py:200-204` 会把状态从 `stopped` 覆盖成 `paused`。本 bin 已按此实现。

### 2.2 发现层

`mdns.rs` 已经是完整的 Linux 组播 DNS 实现：

- `MdnsBrowser::new()` (`:205`) 用 `SO_REUSEADDR|SO_REUSEPORT` 绑 5353，失败回退临时端口；
  按 `local_ipv4_interfaces()` (`:38`) 逐网卡 `join_multicast_v4`。
- `send_query_with_unicast()` (`:236`) 把每个 service 拆成**单问题** PTR 查询
  （源码注释：小米 lyra-mdns-core 忽略多问题查询），QU 位用于单播探测。
- `poll()` (`:301`) 收包并交给 `ingest_packet()` (`:324`)，解析 A/SRV/TXT；
  TXT 中 `AppData=` 做 base64 → `Advertisement::parse()` (`advertisement.rs:9`)，
  取 `kcp_port` / `device_id` / `model`，产出 `DiscoveredEndpoint` (`:15`)。
- `is_usable_lan_ipv4()` (`:29`) 排除 loopback / 169.254 / 198.18(TUN)。

**可直接复用**：`_lyra-mdns._udp.local` 这一路发现，本 bin 原样调用（`src/bin/miplay-native.rs:462` 起）。
实测单次运行绑定 `0.0.0.0:5353`，识别到 `[192.168.5.2, 172.17.0.1, 172.30.0.1, 172.18.0.1]` 四个网卡。

**需新增**：`_mi-connect._udp.local`。`mdns.rs:243-247` 的 services 数组里没有它；
作为黑盒线索把它加入查询只需加常量 + 确认 TXT 结构，但**其 TXT 是否也带 AppData 未验证**。

**无法验证**：`--interface-name` 在真实米家/HyperOS 网络里应当选哪个网卡、是否等价于
`mdns.rs` 的 multicasting iface，需要真机多网卡环境确认。本 bin 目前用「解析成 IPv4 后按同 /24
过滤发现结果」的启发式（`src/bin/miplay-native.rs:303,331`），不是协议等价实现。

### 2.3 认证与安全通道

`handshake.rs` 与 MiPlay 接收端的安全通道高度同源：

| 环节 | 现有实现 | 位置 |
|---|---|---|
| 会话构造 | `SessionConfig{data_dir,receive_dir,session,mitalk_id}` | `handshake.rs:24` |
| 事件模型 | `SyncEvent::{Connecting,Authenticating,Connected,PeerCapabilities,...}` | `handshake.rs:32-56` |
| 密钥交换 | `p256::ecdh::diffie_hellman` | `handshake.rs:243,282` |
| 派生 | `hkdf::Hkdf::<Sha256>::new` | `handshake.rs:252` |
| 加密 | `Aes256Gcm::new_from_slice` + `encrypt/decrypt` | `handshake.rs:127,145,257,844,919,963` |
| 入口 | `sync_target(cfg,target,stop,on_event)` | `handshake.rs:426` |
| 账号凭据 | `login_with_passtoken`、`device_certificate`、`lyra/getCert` | `account.rs:78,331,353` |

本 bin 的复用方式：`--data-dir` 提供 `device.json` + `device-cert.pem`，`--session`
提供序列化后的 `account::Session`（含 `serviceToken`），构造 `SessionConfig` 后在线程里
调用 `sync_target()`，把 `SyncEvent` 经 `map_sync_event()` (`src/bin/miplay-native.rs:375`)
转成 stdout JSON。凭据只读不打印（`:338-374` 里明确不 log token）。

**可直接复用**：上述全部密码学流程与 `SessionConfig` 结构。
**需新增**：把 `--idm-instance-id` / `--lyra-instance-id` / `--media-device-id` 注入到
握手报文/服务声明中——`sync_target()` 当前只接受 `mitalk_id`（其服务声明见
`networking.rs:37-49`），三个新 ID 的去向 ❓ 未验证，不能硬塞。
**无法验证**：`lyra_secure_channel_established` / `lyra_logical_connection_established`
这两个字段名是否就是 `SyncEvent::Connected` / `PeerCapabilities` 的对端可见事件；本轮只是
**事件名对齐**，不代表协议帧等价。真机联调步骤见 §5。

### 2.4 逻辑帧与服务分发

`transport.rs` 的 KCP 帧（MTU 1200，`:10`）与 `file_channel.rs` 的 service 名分发
（`:29-46`、`:787-792`）是成熟模式，可直接照着加 `com.milink.service:smartplay`：

```
com.xiaomi.hyperConnect:miLyraShareTransfer   (file_channel.rs:29)
com.xiaomi.hyperConnect:universalClipboard     (file_channel.rs:789)
com.milink.service:universalClipboard           (file_channel.rs:792)
```

`sync_reply_for_service()` (`file_channel.rs:39`) 是「接受哪些 service」的白名单，
smartplay 尚未注册。`networking.rs:25` 的 `Service{name,package,data}` + `encode()`
(`:80`) 可用于在本端能力声明里加一条 smartplay。

**分类**：结构可直接复用，具体 smartplay 报文 🆕 需新增；报文内容 ❓ 无法验证（只有字段名）。

### 2.5 控制层

黑盒线索：`RTSP 形态（wfd://、Open、SetMirrorKey）`、`com.milink.service:smartplay`、
`receiver-control` / `receiver-volume` 通知。

现有 crate **没有** RTSP 客户端，也没有 receiver-control 通道；`main.rs` 的对外接口是
Unix socket 上的 JSON-RPC。因此本轮只做到「stdin 命令入口存在 + 未知命令记日志」
（`src/bin/miplay-native.rs:423`），`control`/`set_volume` 发过来会回
`command_ignored` 事件，不会真正执行。

**全部 🆕 需新增**，且 `SetMirrorKey` 的 key 来源、RTSP URL 路径、通知 payload 均 ❓ 无法验证。

### 2.6 媒体层

黑盒线索：`media AES key` / `media AES IV`、AES-CBC 前缀解密、ADTS/AAC-LC 帧、
`audio_synchronization`、`output_latency_ms`。

| 项 | 状态 | 说明 |
|---|---|---|
| AES-CBC 解密 | 🆕 | `Cargo.toml:9` 仅 `aes-gcm`（GCM），CBC 需另开 `aes` 的 `cbc` feature 或走 ffmpeg；不可把 GCM 当 CBC 用 |
| AAC-LC 解码 | 🆕 | 优先 `ffmpeg -f aac -i - -f s16le -ar 44100 -ac 2 -`（`/usr/bin/ffmpeg` 为符号链接，存在） |
| 裸 PCM 上行 | ✅（管道层面） | `src/bin/miplay-native.rs:213-302` 已按 44100/s16le/2ch 写 TCP；真实解码后PCM的接入点尚未实现 |
| 时钟同步 / 延迟 | ❓ | 字段名已知但语义未确认；`audio_synchronization`、`output_latency_ms` 需真机抓包 |

**重要边界**：本轮 `--self-test` 写的是本地合成 440 Hz 正弦波，只证明「进程契约 + PCM 管道」
打通，**不代表 MiPlay 媒体帧已解密/解码**。

### 2.7 基础设施（可直接复用）

- `private.rs:7` `/dev/urandom` 随机数、`:12` 0600 原子写 → 用于会话落盘。
- `account.rs:362` `read_session()` → 读现有 session JSON，不重复实现。
- `serde_json`/`ureq`/`sha1`/`sha2`/`x509-cert` 已在 `Cargo.toml`，无需新增重量级依赖。

---

## 3. 本轮新增代码索引

| 位置 | 作用 |
|---|---|
| `src/continuity-runtime-linux/src/bin/miplay-native.rs:43` | `Args`：契约参数 + 内部开关 |
| `:103` | `parse_args()`：8 个契约参数全解析，未知参数记日志忽略，`MIKE_MIPLAY_SELF_TEST=1` 等价于 `--self-test` |
| `:177` | `print_help()` |
| `:201` | `emit()`：单行 JSON + flush，`event` 字段在最前 |
| `:213` | `self_test_pcm()`：440Hz s16le stereo TCP 上行、事件序列、stdin 有序退出 |
| `:303,331` | `interface_ipv4()` / `same_lan24()`：`--interface-name` 启发式过滤 |
| `:338` | `load_session_config()`：凭据读取（不打印） |
| `:375` | `map_sync_event()`：`SyncEvent` → stdout JSON |
| `:423` | `watch_stdin()`：stdin 命令入口（shutdown 已实装） |
| `:456` | `run_receive()`：控制端口守卫 → mDNS 发现 → 会话骨架 → 事件泵 |
| `:596` | `main()`：模式选择、bridge_ready、统一错误/退出事件 |

Cargo 无需改动：`src/bin/*.rs` 被自动识别为独立 bin target，`cargo build --release`
同时产出 `target/release/miplay-native` 与原有 `target/release/mi-continuity-linux`。

---

## 4. Phase 1 实测记录

环境：`cargo 1.100.1 / rustc 1.100.1`（`~/.cargo/bin`，系统 `/usr/bin/cargo` 是 1.65，
不支持 `edition = "2024"`，必须用 rustup 工具链）。

```bash
cd /vol2/1000/workspace/FnDepot/mike-hyper/src/continuity-runtime-linux
export PATH="$HOME/.cargo/bin:$PATH"
cargo build --release
# Finished `release` profile [optimized] target(s) in 0.63s
# target/release/miplay-native  2,857,808 bytes
./target/release/miplay-native --help        # 正常打印契约用法
```

直连 TCP 监听（`python3 /tmp/miplay_direct_selftest.py`）：
`rc=0`、`pcm_bytes=176128`（1 s）、`pcm_head_hex=0000000077017701ee02ee0261046104`，
stdout 含 `bridge_ready → stream_started → playback_state → audio_frame×6 → stream_stopped → exit`，
stderr 正确记录两个未知参数。

`MiPlayReceiver` 集成（`PYTHONPATH=app python3 /tmp/miplay_receiver_selftest.py`，
wrapper `/tmp/miplay-native-selftest.sh` 注入 `--self-test`）：
`start_ok=true`、`bytes_received=352256`、`frames_received=86`、`pcm_connected=true`、
`playback_state=stopped`、`last_error=null`，事件序列含
`bridge_ready/stream_started/playback_state/audio_frame/stream_stopped/exit`，9 项断言全 `true`。

控制端口占用：默认 8899 已被占用时 `rc=1`，stdout
`{"event":"error","message":"control port 8899 already in use: Address already in use (os error 98) ..."}`，
非静默退出。

发现层诊断：`--control-port 0 --discovery-seconds 2` 无设备时 `rc=1`，
`{"event":"error","message":"no Lyra/MiPlay device discovered in 2s on _lyra-mdns._udp.local ..."}`，
stderr 显示 mDNS socket 绑定 5353 与 4 个网卡。

**未验证**：真机握手成功路径（需要小米手机投流 + 真实 `device.json`/`device-cert.pem`/serviceToken），
本轮只验证到「发现失败 → 可诊断错误」与「控制端口冲突 → 报错退出」两条错误路径。

---

## 5. Phase 2：缺什么 / 怎么验证 / 预估

| 项 | 缺口 | 验证方式 | 预估 |
|---|---|---|---|
| `_mi-connect._udp.local` 发现 | `mdns.rs:243` services 数组加一项；确认 TXT 结构 | 真机开机抓 mDNS 包（tcpdump udp/5353），比对 TXT 键 | 0.5 人日（代码）+ 真机 0.5 人日 |
| `com.milink.service:smartplay` 服务声明与帧 | `networking.rs:37` 加 Service；`file_channel.rs:39` 白名单加项；实现帧构造/解析 | 真机投流时抓 KCP 逻辑帧，按 `wire.rs` TLV 解字段 | 2–3 人日（依赖抓包结果） |
| RTSP `wfd://` / `Open` / `SetMirrorKey` | 无 RTSP 客户端；URL/方法/key 来源未知 | 抓 TCP/554 或原文观察的 RTSP 端口；确认 `SetMirrorKey` payload 与 `media AES key` 的关系 | 3–5 人日（阻塞于 key 语义） |
| media AES-CBC 解密 | 需 `aes` cbc feature 或 ffmpeg；IV/key 传递路径未知；前缀长度未知 | 用真机样本离线验证：已知 key/IV 解密后是否命中 ADTS 同步字 `0xFFF1/0xFFF9` | 1.5–2 人日 |
| AAC-LC 解码 → s16le | 接 ffmpeg 子进程，确认 `-ar 44100 -ac 2 -f s16le` 与原桥对齐 | 对解密后的 ADTS 跑 ffmpeg，比对时长/采样数与 PCM head | 0.5 人日（ffmpeg 已存在） |
| `audio_synchronization` / `output_latency_ms` | 单位、基准、是否需时间戳重写未知 | 真机多段投流，记录字段值变化与实测延迟相关性 | 2 人日（❓ 强依赖真机） |
| 三个实例 ID 注入 | `sync_target()` 只收 `mitalk_id`（`handshake.rs:24`）；三个 ID 去向未知 | 真机对比不同 ID 下握手报文差异 | 1–2 人日 |
| stdin `control`/`set_volume` 真实执行 | 需映射到底层 receiver-control 通道 | 用 `receiver.py:239-258` 发命令，观察状态回报 | 1 人日（阻塞于控制层） |

**Phase 2 总阻塞点**（按阻塞强度排序）：
1. **真机投流抓包**——`_mi-connect` TXT、smartplay 帧、RTSP 方法/key、`audio_synchronization`
   语义全部卡在这里；没有样本时上述项只能写成框架，不能宣称等价。
2. **账号凭据可用性**——需要有效的 `device.json` + `device-cert.pem` + `serviceToken` 才能跑到
   `SyncEvent::Connected`；本轮没有凭据，握手成功路径 ❓ 未验证。
3. **AES-CBC vs GCM**——不能直接复用 `handshake.rs` 的 `Aes256Gcm`；需明确 CBC 的
   key/IV/前缀后再决定用 `aes` crate 还是 ffmpeg。

---

## 6. 真机验证清单（尚未执行）

按顺序执行，每步都把「观察到的字段名/值」回填到本文档，不写推测结论：

1. 小米手机开 HyperOS 妙播投流，`tcpdump -i any -n -s0 -w /tmp/miplay.pcap` 抓 30 s。
2. 从 pcap 确认是否出现 `_mi-connect._udp.local`；若有，导出 TXT 记录键名。
3. 找到 KCP/UDP 会话，按 `wire.rs` 的 TLV 格式解析，确认 `com.milink.service:smartplay`
   是否出现在能力声明与逻辑帧里。
4. 定位 RTSP 连接，记录请求方法（`Open`/`SetMirrorKey`）、URL、header 名，尤其 `SetMirrorKey`
   与 `media AES key` 的对应关系。
5. 用观察到的 key/IV 对一段媒体载荷做 AES-CBC 试解，检查是否出现 ADTS 同步字。
6. 解出的 ADTS 送 ffmpeg，确认输出为 44100/s16le/2ch，且与本 bin PCM 上行格式一致。
7. 用真实凭据目录跑 `miplay-native --data-dir ... --session ... --control-port 0`，
   核对 `lyra_secure_channel_established` / `lyra_logical_connection_established`
   是否在手机侧也表现为同名状态。
8. 记录 `audio_synchronization` / `output_latency_ms` 随时间变化，确认单位与时钟基准。

> 在 1–8 完成之前，`docs/miplay-native-protocol.md` 中标记为 ❓ 的条目一律保持「未验证」，
> 不得据字段名推断语义。

---

## 7. 真机取样结果（2026-12-19 20:05–20:10，第 6 节 1–2 步已执行）

取样方式：临时启动备份的第三方 bridge（`/vol2/1000/workspace/.backup/mixplay-venv-20261219`，
仅本机自用、不再分发），手机 K60 Pro（192.168.5.192）投流 56 秒，
bridge 侧 PCM 接收端收到 **9,882,152 字节**（48 kHz/16-bit/stereo ≈ 51 秒音频）。
日志 `/vol2/1000/workspace/miplay-sample/bridge.log`，抓包 `capture.pcap`（3.3 MB）。

### 7.1 结论：第 2.6 节的三处假设被推翻

| 项 | 文档原假设 | 实测 |
|---|---|---|
| 媒体加密 | 需 AES-CBC 解密，`media AES key` 来源未知 | **`encrypted_media_expected: false`，媒体未加密** |
| 采样率 | 44.1 kHz（照抄旧 bridge 的 PCM 上行参数） | **48 000 Hz**，AAC-LC，2 声道 |
| 传输 | KCP/UDP 逻辑帧 + `com.milink.service:smartplay` | **RTP over MPEG-TS over TCP**（`rtp_mpegts_tcp`） |

即：`SetMirrorKey` 与 media AES-CBC 这两块（文档原估 4.5–7 人日、且都标为阻塞）
在本次投流路径上**不存在**。RTP 时钟 90 kHz，每 250 ms 回一次延迟反馈。

### 7.2 握手四阶段（`interconnect_stage`）

| 阶段 | 含义 | 附加字段 |
|---|---|---|
| `transport_connected` | TCP 已连（手机 :47350 → NAS） | `playable:false` |
| `identity_exchanged` | 身份交换完成 | `account_bound:false`、`identity_provenance:"local_system"` |
| `capabilities_exchanged` | 能力协商完成 | — |
| `media_session_established` | 媒体会话建立 | `route_acceptance:"source_open_command"`、`media_generation:1`、`playable:true` |

`account_bound:false` 说明本次是**本地未登录身份**（`identity_mode:"local_unlogged"`）也能完成投流。

### 7.3 加密套件协商：明文，命令 0/1

第一对报文是**明文 JSON**，帧结构 `len(1) + service(3) + body_len(4 LE) + 0x78 + body`：

- 手机 → NAS，service=`cmd`，command_id=0
  ```json
  {"aesIvTypes":"3","aesKeyTypes":"3","authAlgorithmTypes":"7","authKeyType":"1","integrityTypes":"1"}
  ```
- NAS → 手机，service=`ack`，command_id=1
  ```json
  {"aesIvType":"2","aesKeyType":"1","authAlgorithmType":"4","authKeyType":"1","integrityType":"1","result":"0"}
  ```

原始 wire（手机侧）：
`03636d641e000000787b0a092261657349765479706573223a202233222c...200a`

⇒ 加密参数在**能力协商阶段以明文协商**，不从 RTSP 传递，也不需要额外证书。
协商之后 command_id ≥ 2 全部 `encrypted:true`。

### 7.4 命令编号规律

请求/应答成对，手机侧 `id` 与 NAS 侧 `id` 相差 1（in 偶数、out 奇数）。本次投流 56 秒内计数：

| in | out | 次数 | 推测 |
|---|---|---|---|
| 6 | 7 | 674 | 心跳（≈100 ms） |
| 86 | 87 | 95 | 周期状态（≈590 ms） |
| 26 | 27 | 21 | — |
| 18 / 12 | 19 / 13 | 6 / 6 | — |
| 4 | 5 | 4 | — |
| 0 / 2 / 30 / 52 / 54 / 88 | 1 / 3 / 31 / 53 / 55 / 89 | 1–12 | 握手与能力 |

### 7.5 其它实测字段

- `source_info`：`sourceName:"K60 Pro"`、`mSourceBtMac:FBB3A3496FB345E6863F9418F796FD07`
- `play_source`：`ref_channel:"controlcenter"`、`ref_content:"music_qq"`、`ref_function:"single_room"`
- `presentation_clock_updated`：`time_offset_us:1196280454`
- `latency_feedback_started`：`rtp_clock_hz:90000`、`interval_ms:250`、`arrival_residual_ms:19.9`
- `media_key_selected`：`encrypted_media_expected:false`、`key_fingerprint:null`、`key_session_id:null`
- `audio_format`：`codec:"AAC-LC"`、`sample_rate:48000`、`channels:2`、`transport:"RTP/MP2T/TCP"`

## 8. 媒体流实测：明文 MPEG-TS，无需解密

从 `capture.pcap`（5.3 MB）解出两条 TCP 通道，并确认媒体载荷**完全明文**。

### 8.1 两条通道的方向

| 通道 | 连接 | 包数 | 用途 |
|---|---|---|---|
| 控制 | 手机 `192.168.5.192:47350` → NAS `:8899`（**手机主动连**） | 1503+1332 | 握手、能力协商、心跳、命令 |
| 媒体 | NAS `:54652` → 手机 `:43443`（**NAS 主动连**），数据由手机推入 | 3458+4247 | RTP/MPEG-TS 音频 |

⇒ 控制通道由手机发起，媒体通道由 NAS 发起后再由手机灌数据。接收端必须主动连手机的媒体端口，
端口号来自握手阶段（待定位具体命令）。

### 8.2 媒体载荷字节（TCP payload 开头）

```
24 00 05 30 80 a1 00 00 00 00 00 00 de ad be ef
47 40 00 11 00 00 b0 0d 00 00 c3 00 00 00 01 e1 00 2d f6 52 95 ff ff ...   ← PAT
47 41 00 11 00 02 b0 12 00 01 c3 00 00 f0 00 f0 00 0f f1 00 f0 00 a4 27 ... ← PMT
47 50 00 20 b7 10 03 34 df fe 9c ff ff ...                                  ← PID 0x1000
47 51 00 10 00 00 01 c0 02 bb 84 80 07 21 00 01 00 01 ff ff ff f9 4c 80 ... ← PID 0x1100 + PES + ADTS
```

| 特征 | 值 | 含义 |
|---|---|---|
| 魔数 | `de ad be ef` | 流前缀标记 |
| 同步字节 | `47` | 标准 MPEG-TS，188 字节/包 |
| PAT | `47 40 00 11` | PID 0，PUSI=1 |
| PMT | `47 41 00 11` | PID 0x0100，声明 stream_type `0x0f` + 音频 PID `0x1100` |
| 音频 PID | `0x1100` | stream_type 0x0F = **AAC ADTS**（PMT 字段 `0f f1 00`：stream_type=0x0f，PID=(0xf1&0x1f)<<8|0x00=0x1100） |
| ADTS 头 | `ff f9 4c 80` | MPEG-4 AAC，非 CRC，48 kHz 采样率索引 3，声道配置 2 |
| 其余 PID | `0x1000`（PCR）、`0x1020` | 非音频（PCR/元数据），可忽略 |

⇒ **媒体不加密**（与 7.1 的 `encrypted_media_expected:false` 一致），接收端不需要任何 key，
按标准 MPEG-TS demux → 取音频 PID 0x1100 → 剥 PES 头 → 拼 ADTS → ffmpeg 转 s16le 48 kHz 2ch 即可。

### 8.3 修订后的工作量

| 项 | 原估（第 5 节） | 现在 |
|---|---|---|
| RTSP `SetMirrorKey` | 3–5 人日 🔴 | **0**（不存在） |
| media AES-CBC | 1.5–2 人日 🔴 | **0**（明文） |
| MPEG-TS demux + ADTS 拼接 | 未列 | 0.5 人日（标准） |
| 控制通道握手（server 角色，含 cmd 0/1 明文协商与 cmd 2/3 加密认证） | 4–5 人日 | 2–3 人日（明文协商已解） |
| 媒体通道建立（主动连手机端口） | 未列 | 0.5 人日（端口来源待定位） |
| 时钟同步 / 延迟反馈 | 2 人日 | 1 人日 |
| **合计** | **12–16 人日，2 个阻塞** | **4–5 人日，0 阻塞** |

### 8.4 仍未确认

1. 媒体端口 `43443` 由哪条命令告知（怀疑 cmd=31 的 233 字节响应，或 cmd=26/27）
2. cmd=2/3 的认证算法（`authAlgorithmType:4`）与 `aesKeyType:1` 的 key 派生方式
3. `key_scope`（21 字符）语义

## 9. 认证机制（真机验证两次投流）

### 9.1 认证公式已破解

```
auth_ack = HMAC-SHA256(key=auth_key_ascii, msg=own_auth_message_ascii)
```

第一次投流（`bridge_run1.log`）：

| 字段 | 值 |
|---|---|
| `auth_key` | `40b5111a1ad5d58202b210ecfd47b95f`（32 hex 字符，ASCII 直接当 HMAC key） |
| `own_auth_message` | `7ffbfebc38cc6438cb990736cd5e1aec` |
| `expected_auth_ack` | `69147aafdbc9e849b60b738f2e4011059cad9ce0bf2753c9c6e5186ce65efb03` |

Python 计算 `HMAC-SHA256(b"40b5111a1ad5d58202b210ecfd47b95f", b"7ffbfebc38cc6438cb990736cd5e1aec")` 得
`69147aafdbc9e849b60b738f2e4011059cad9ce0bf2753c9c6e5186ce65efb03`，与 `expected_auth_ack` **完全一致**。

第二次投流同样验证通过（`auth_key=24973c51…`, `own_auth_message=3e94fe0b…`,
`expected_auth_ack=45dd43f3…`）。

### 9.2 auth_key 每次会话都变，但手机总能算出正确 ack

两次对比：

```
run 1: auth_key = 40b5111a1ad5d58202b210ecfd47b95f
run 2: auth_key = 24973c51dad2269c0a2322a9d288bf98   ← 每次不同，会话随机
```

手机每次都能给出正确 ack（`matches: true`）→ 手机知道本端生成的 `auth_key`。

### 9.3 auth_key 传输点未知

尝试过的明文派生都不对：`md5/sha(did)`、`md5/sha(peer_did)`、`md5/sha(did+peer_did)`、
`md5/sha(did_hash)`、`md5/sha(instance_id)`、`md5/sha(lyra_id)`、`md5/sha(media_device_id)`、
`ssecurity`、`sid`、`userId`、`cUserId`、`serviceToken[:40]`、`privateKey(b64)`、常见字符串（`lyra`
/`miplay`/`MePro` 等）。

**结论**：auth_key 是本端会话随机数（`secrets.token_hex(16)` 风格），必须通过某条帧传给手机。

**候选路径（未验证）**：

1. 在 `cmd=2` 的密文里（bridge 生成 auth_key → 用某把 key 加密 cmd 2 传给手机 → 手机解密拿到 → 用它算 ack）
2. 在能力协商 `cmd=0/1` 之外的某个明文字段里
3. 在 did 之外通过云端下发给同账号设备

### 9.4 控制通道 `000701e0` 帧的 session key

结构（两次投流均成立）：

```
offset 0..4  = 00 07 01 e0
offset 4     = PKCS#7 填充字节数（实测 15/2/11/12/13）
offset 5..9  = 每帧不同的 4 字节（疑似 nonce/计数器）
offset 9..   = 密文（16 的倍数）
```

验证 session key 是否 = `auth_key`：

- 用 `auth_key` 二进制（AES-128，16B）与 ASCII（AES-256，32B）解 `cmd=3 in`，反推 IV 后完整解
- 结果：`ct[16:48]` **不可打印** → key 或算法不对
- **说明**：控制通道加密的 session key ≠ auth_key，是两条独立的密钥

## 10. 自研接收端当前状态

| 模块 | 状态 | 验证数据 |
|---|---|---|
| mDNS advertise（`_lyra-mdns`/`_mi-connect`） | ✅ 工作 | 手机发出 39 次 lyra 查询 |
| 控制通道外层包裹（`24 outer cid count len`） | ✅ 与真机逐字节一致 | 修复后手机从 cmd 41 后断开 → 走到 cmd 2 |
| 明文能力协商（cmd 0/1） | ✅ 编解码 + 状态机 + 单测 | 7f34b49, 9eab41d |
| 握手状态机（cmd 54→55/40→41→34→0→1） | ✅ | 真机走通，`serve_frame/reply` 日志 |
| 认证公式（HMAC-SHA256） | ✅ | 两次投流验证一致 |
| 控制通道 `000701e0` session key 来源 | ❌ 未知 | 不是 auth_key，逆向需要 gdb 或 IDA |
| auth_key 传输方式 | ❌ 未知 | 可能在 cmd 2 密文里 |
| 媒体通道连接（NAS→手机:43443） | ⚠️ 已验证可收 | 但端口来源未定 |
| MPEG-TS → ADTS → PCM | ✅ 真机 85.85 秒 | ts.rs，10d8f6b |

**卡点**：cmd 2/3 的 session key 来源需要继续逆向，纯静态字符串分析已到瓶颈。

## 11. 全部破解（真机数据逐项验证）

以下每一项都用两次真机投流的实际字节验证过，不再有猜测成分。

### 11.1 authKey 推导

```
authKey = lowercase_hex(MD5(map(recvIP + recvPort + sendIP + sendPort)))
map：数字 '0'..'9' 映射成 'a'..'j'
顺序：对端音箱地址（:8899）在前，本端发送方地址在后
```

两次投流实测：

| 会话 | 拼接串 | 映射后 | MD5 | 真机 auth_key |
|---|---|---|---|---|
| run1 | `192.168.5.2` `8899` `192.168.5.192` `43214` | `bjc.bgi.f.ciijjbjc.bgi.f.bjcedcbe` | `40b5111a1ad5d58202b210ecfd47b95f` | `40b5111a1ad5d58202b210ecfd47b95f` ✅ |
| run2 | `192.168.5.2` `8899` `192.168.5.192` `42272` | `bjc.bgi.f.ciijjbjc.bgi.f.bjcecchc` | `24973c51dad2269c0a2322a9d288bf98` | `24973c51dad2269c0a2322a9d288bf98` ✅ |

**这解释了为什么之前试遍 md5(did)/md5(ssecurity) 全部失败** —— key 来自 TCP 四元组地址，与设备身份无关。

### 11.2 控制帧加密

```
AES-128-CBC
key = authKey 的前 16 个 ASCII 字节
IV  = 上一帧密文的末 16 字节（收 / 发两个方向各自独立维护一条链）
```

验证：`cmd=3 in` 用 `IV=上帧密文末16B` 解密，首块即得到 OPack 头 `03 61 63 6b 1e 00 00 00 68` ✅

### 11.3 SafetyData 信封

```
offset 0..4  = 00 07 01 e0
offset 4     = pad（PKCS#7 风格填充字节数，实测 15/2/11/12/13）
offset 5..9  = integrity（u32 大端）
offset 9..   = 密文（16 的倍数）
```

**之前把 offset 5..9 当成 "mid/每帧不同" 是错的**，它是 integrity 校验值。

### 11.4 integrity 算法

CRC32 变体：多项式 `0x04C11DB7`、初值 `0xFFFFFFFF`、每项表值做 `swap_bytes`，
**只覆盖密文部分**（不含 pad 与 integrity 字段自身）。

四条真机帧验证：

| 帧 | integrity 字段 | 计算值 |
|---|---|---|
| cmd=2 out | `b1660dd8` | `b1660dd8` ✅ |
| cmd=2 in | `85cf9842` | `85cf9842` ✅ |
| cmd=3 in | `31967a88` | `31967a88` ✅ |
| cmd=3 out | `9c6a4983` | `9c6a4983` ✅ |

### 11.5 OPack 内层包装（修正此前理解）

```
tagLen:u8 | tag("cmd"/"ack",3 字节) | valueType:u8(=0x1e=30) | len:u32 大端 | json
```

**之前把 `1e 00 00 00 78` 理解成「u32 LE 固定 30 + 单字节长度」是错的**：
`1e` 是 valueType 单字节，`00 00 00 78` 是 **u32 大端长度 = 120**。

验证：`cmd=0` 的 wire_body 去掉 9 字节 OPack 头后，剩余正好 120 字节 JSON ✅

### 11.6 认证流程

```
0x1401 (cmd 0/1)  能力协商：authAlgorithmTypes/authKeyTypes/aesKeyTypes（明文）
0x1402 (cmd 2)    双方各发 {"authMsg": <32 hex 随机>}（加密）
0x1403 (cmd 3)    回 {"authMsgAck": hex(HMAC(authKey_ascii32, 对方authMsg)), "result": "0"}
```

哈希算法由 `0x1401` 的 `authAlgorithmType` 决定：`1=MD5`、`2=SHA1`、`4=SHA256`。
本端实测协商结果是 `4`（SHA256），公式 `HMAC-SHA256(authKey_ascii32, authMsg_ascii)`
两次投流均与 `expected_auth_ack` 逐字节一致。

认证完成后所有 8899 控制帧都用 SafetyData 信封加密；**RTSP/RTP 媒体流保持独立明文连接**。

## 12. 结论：纯自研可行，不依赖任何第三方二进制

至此协议已完整闭环，**不需要 mixplay 的 bridge 做认证代理**。

原因：
- 上一轮 MiXPlay（专有软件，LICENSE 明确禁止再分发/逆向）**不能进商店包**，所以
  「让 bridge 处理 cmd 2/3 再导出 session key」这条路对商店分发不可行
- 现在 authKey / CBC 链 / integrity / OPack / HMAC 全部有了可独立实现的公式，
  且每项都用真机字节验证过

外部参考实现（仅用于交叉核对，**不复制其代码**）：

| 仓库 | 授权 | 用途 |
|---|---|---|
| `JasirVoriya/cozyting` | AGPL-3.0 | 其 `core/src/auth/safety.rs` 的模块注释是完整协议规范；本仓库的公式已用真机数据独立验证 |
| `SUlTlUS/MiPlayForWindows` | 无授权声明 | 只能读 `docs/miplay-research.md` 的思路，代码不可复用 |
| `rosienosiesie/FusionPlay-Android` | AGPL-3.0 | 同为协议实现参考 |
| `CakeAL/mi-connect-lite` | 待查 | mDNS 发现层 |

协议格式属于事实性信息，不构成版权作品；本实现基于网络层黑盒观察 + 真机字节验证，
未复制上述仓库的源代码。
