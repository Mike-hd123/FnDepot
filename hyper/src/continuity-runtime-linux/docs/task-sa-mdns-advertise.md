# 任务书：净室补 mDNS 自广播（sa-mdns-advertise）

## 背景

净室 `miplay-native` 目前只能**发 PTR 查询**，不能**发应答/广播**，所以小米手机
在妙播里搜不到它。原版第三方 `miplay-bridge` 每轮广播两个服务，手机才看得见。

本任务：在净室里补上广播能力，让手机能发现我们，从而可以真机验证控制帧解析。

## 写入范围（严格遵守，禁止越界）

允许新建/修改：
- `src/miplay/advertise.rs`（新建）
- `src/miplay/mod.rs`（只加一行 `pub mod advertise;`）
- `src/bin/miplay-native.rs`（只改 `run_control_only`，加广播启动）
- `tests/miplay_advertise.rs`（新建）

禁止修改：`src/mdns.rs`、`src/advertisement.rs`、`src/networking.rs`、
`src/miplay/control/*`、`src/miplay/media/*`、`Cargo.toml`。

## 真机抓包实录（唯一事实源）

抓包文件 `/tmp/mdns-announce.pcap`（LINUX_SLL2，linktype=276）。
以下 hex 是 DNS 载荷（UDP 之后，从 DNS header 开始）。

### 1) `_lyra-mdns._udp.local` 完整应答（277 字节，flags=0x8400 an=4）

```
0000840000000004000000000a5f6c7972612d6d646e73045f756470056c6f63616c
00000c00010000007800200842354230423943300a5f6c7972612d6d646e73045f75
6470056c6f63616c000842354230423943300a5f6c7972612d6d646e73045f75647005
6c6f63616c00002180010000007800160000000014e9084235423042394330056c6f63
616c000842354230423943300a5f6c7972612d6d646e73045f756470056c6f63616c00
0010800100000078004030417070446174613d4142455574624335774456344141555a
42424d4141776f4441634677415145674977416a416959410e4d656469756d54797065
3d323536084235423042394330056c6f63616c0000018001000000780004c0a80502
```

解析出的 4 条记录：

| 名字 | 类型 | TTL | 内容 |
|---|---|---|---|
| `_lyra-mdns._udp.local` | PTR | 120 | `B5B0B9C0._lyra-mdns._udp.local` |
| `B5B0B9C0._lyra-mdns._udp.local` | SRV | 120 | pri=0 weight=0 **port=5353** target=`B5B0B9C0.local` |
| `B5B0B9C0._lyra-mdns._udp.local` | TXT | 120 | `AppData=<base64>` + `MediumType=256` |
| `B5B0B9C0.local` | A | 120 | `192.168.5.2` |

注意：TXT 里 `AppData=` 的值 base64 解出来是 30 字节：

```
001114b5b0b9c03578000519041300030a0301c170010120230023022600
```

按 `src/advertisement.rs` 的解析规则可验证：
- flags = 0x0011
- device_type = 0x14
- device_id = `b5 b0 b9 c0`
- flags&1 → 跳过 2 字节 `35 78`
- tag 0 (extended) len 5 → `19 04 13 00 03`
- tag 10 (connection) len 3 → `01 c1 70`，f=1 所以 kcp_port = 0xc170 = 49520
- tag 1 len 1 → `20`
- tag 0x23 len 0 → 空
- tag 0x23 len 2 → `26 00`

### 2) `_mi-connect._udp.local` 应答（224 字节，flags=0x8400 an=1）

```
0000840000000001000000030b5f6d692d636f6e6e656374045f756470056c6f
63616c00000c0001000000780014114d6550726f2852366a4b347a7845703129
c00cc02e0021800100000078001a00000000dd5a114d6550726f2852366a4b34
7a7845703129c01dc02e0010800100000078005c0e76657273696f6e3d313936
36303808617070733d5b355d0a666c6167733d4367453d0a6e616d653d4d6550
726f0b6964486173683d556a5a71056465763d34057365633d32156170707344
6174613d6751414542494d6977773d3dc0540001800100000078000400000000
```

解析：

| 名字 | 类型 | TTL | 内容 |
|---|---|---|---|
| `_mi-connect._udp.local` | PTR | 120 | `MePro(R6jK4zxEp1)` + 压缩指针 |
| `MePro(R6jK4zxEp1)._mi-connect._udp.local` | SRV | 120 | pri=0 weight=0 **port=0xdd5a=56666** target=同名 |
| 同上 | TXT | 120 | 7 条 key=value（见下） |
| `MePro(R6jK4zxEp1)._mi-connect._udp.local` | A | 120 | **0.0.0.0**（注意：不是真实 IP） |

TXT 七条（顺序必须一致）：

```
version=196608
apps=[5]
flags=CgE=
name=MePro
idHash=UjZq
dev=4
sec=2
appsData=gQAEBI...
```

（`appsData` 的值见抓包原文；本次实现可原样沿用 `gQAEBI` 前缀 + 固定尾巴，
或直接从抓包 hex 里复制整条 TXT，不要求理解语义。**字节级事实源以
`tests/fixtures/mdns-announce-20261217.pcap` 为准**，上方 hex 由该 pcap 精确导出。）

### 3) 另一轮 247 字节的变体（round=1，TTL refresh）

```
0000840000000001000000030a5f6c7972612d6d646e73045f756470056c6f63616c00
000c000100000078000b084341433133314646c00cc02d0021800100000078001100
00000014e9084341433133314646c01cc02d0010800100000078008634417070446174
613d41454146797345782f7741464753515141514d4b41774861726745426741494654
575651636d386c41514d3d0f4d656469756d547970653d383139320443483d302a4465
627567496e666f3d7b6d73673a7265706c792c2069666e616d653a2c2076343a302e23
2e232e307d1054533d31373937353133323639323931c04a0001800100000078000400
000000
```

这个变体带 `DebugInfo={msg:reply, ifname:, v4:0.#.#.0}` 和 `TS=<毫秒时间戳>`，
A 记录是 `0.0.0.0`。**本任务不要求复刻这个变体**，只做上面 1) 和 2) 两种即可。

## 要实现的东西

### `src/miplay/advertise.rs`

```rust
pub struct Advertiser {
    // 持有 UdpSocket（SO_REUSEADDR + SO_REUSEPORT + 绑定 0.0.0.0:5353 + join 224.0.0.251）
}

impl Advertiser {
    /// ipv4 = 本机 LAN IP；lyra_instance = 8 位 hex 大写如 "B5B0B9C0"
    /// name = "MePro"；id_hash = 4 字符如 "R6jK"
    pub fn bind(ipv4: Ipv4Addr, lyra_instance: &str, name: &str, id_hash: &str) -> anyhow::Result<Self>;

    /// 发一轮完整广播（两个服务各一包）
    pub fn announce(&mut self) -> anyhow::Result<()>;

    /// 处理收到的查询：如果对方在问 _lyra-mdns / _mi-connect，就单播应答
    pub fn handle_query(&mut self, from: SocketAddr, dns: &[u8]);

    /// 主循环：announce 一次 → 收包处理 → 每 60s 重播一次
    pub fn serve(&mut self, shutdown: Arc<AtomicBool>, on_event: impl FnMut(&str, serde_json::Value)) -> anyhow::Result<()>;
}
```

关键实现点：

1. **socket 选项**：必须 `SO_REUSEADDR` + `SO_REUSEPORT`，否则和系统 avahi
   抢 5353 会失败。用 `libc` 直接 setsockopt（Cargo.toml 里已有 libc 依赖，
   不要新增依赖）。
2. **组播加入**：`setsockopt(IPPROTO_IP, IP_ADD_MEMBERSHIP)` 加入 224.0.0.251，
   接口选本机 LAN 网卡。
3. **发包目标**：`224.0.0.251:5353`，`IP_MULTICAST_TTL=255`，
   `IP_MULTICAST_IF` 指到本机 LAN 网卡。
4. **名字编码**：自己写 `encode_name()`，不要改 `src/mdns.rs` 的私有函数。
5. **压缩指针**：可以不实现，直接把名字完整重复写（DNS 允许）。
   但注意总长度不能超 1500。
6. **必须发 A 记录**，因为手机要用它连回来。`_lyra-mdns` 的 A 用真实 LAN IP；
   `_mi-connect` 的 A 按抓包用 `0.0.0.0`。
7. **AppData 构造**：按上面第 1 节的 30 字节结构现场拼，不要硬编码
   `b5b0b9c0`（device_id 应该从 `lyra_instance` 派生或作为参数传入）。

### `tests/miplay_advertise.rs`

必须有的断言：

1. 生成的 `_lyra-mdns` 包能被本仓库 `src/mdns.rs` 的解析路径识别出
   `B5B0B9C0._lyra-mdns._udp.local` 的 SRV/A/TXT。
2. 生成的 `_lyra-mdns` 包里的 `AppData=` base64 解码后，能被
   `advertisement::Advertisement::parse` 成功解析，且 `device_id` 与入参一致。
3. 生成的 `_mi-connect` 包 TXT 包含全部 7 个 key。
4. 两包长度都 ≤ 1500。
5. 反复 announce 100 次不 panic、不泄漏。

### `miplay-native.rs` 集成

在 `run_control_only` 里：

```rust
// 启动广播线程
let adv_shutdown = shutdown.clone();
thread::spawn(move || {
    match advertise::Advertiser::bind(ipv4, &lyra_instance, &name, &id_hash) {
        Ok(mut adv) => { let _ = adv.serve(adv_shutdown, |n, f| emit(n, f)); }
        Err(e) => emit("advertise_error", json!({"error": e.to_string()})),
    }
});
```

新增命令行开关：
- `--no-advertise`：跳过广播（默认开启）
- `--advertise-ip <IP>`：显式指定广播 IP，缺省自动探测 LAN IP

事件名（用 `emit` 发 JSON）：
- `advertise_listening`：`{"ipv4":..., "lyra_instance":...}`
- `advertise_announce`：`{"round":N, "bytes":B}`
- `advertise_query`：`{"from":..., "service":...}`
- `advertise_error`：`{"error":...}`

## 验收标准

```bash
cd /vol2/1000/workspace/FnDepot/mike-hyper/src/continuity-runtime-linux
export PATH="$HOME/.rustup/toolchains/stable-x86_64-unknown-linux-gnu/bin:$PATH"
cargo build --release --offline     # 必须零 error
cargo test --offline --test miplay_advertise   # 全绿
cargo test --offline                # 已有 84 个测试不能挂
```

然后**在机器上实测**（这一步必须做，不能只跑单测）：

```bash
# 1. 停掉原版 bridge，释放 5353 竞争（可选，有 REUSEPORT 也不冲突）
# 2. 起净室
./target/release/miplay-native --control-only --control-port 8899 ... --advertise-ip 192.168.5.2
# 3. 另开一个终端抓包验证
sudo tcpdump -i any -s0 -nn -X "udp port 5353 and src host 192.168.5.2" -c 20
# 4. 用 python 解包，确认 _lyra-mdns 和 _mi-connect 两个 PTR/SRV/TXT/A 都在
```

解析脚本可复用本任务书上方那段 Python（SLL2 → IPv4 → UDP → DNS）。

## 汇报要求

交回时说明：
- 实现了哪些、没实现哪些（尤其压缩指针、TTL refresh 变体）
- 单测数量与实际结果
- **实测抓包证据**：贴出解析出的记录表，证明手机能看见
- 任何你认为「按抓包推断但没验证」的地方，必须明确标注
