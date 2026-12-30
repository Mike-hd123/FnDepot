# 升级前必须重新应用的本地改动（2026-12-30）

> 这些改动**只存在于运行目录**，已打好的 `mike-hyper-1.4.3-x86.fpk` 不包含它们。
> 下次升级/重装 mike-hyper 后，下面 3 处必须重放，否则问题会复现。

## 一、副账号广播名回落到内置常量「飞牛NAS」

**症状**：副账号（hd123）在手机上显示「飞牛NAS」而不是 NAS 名（MePro）。

**两个原因，都要改：**

### 1. `tools/lyra-accounts.sh` — 补 `--settings-file`（关键）

副账号的 `native_udp_server.py` 启动时漏传 `--settings-file`，导致
`storage_brand.storage_name(None)` 直接返回常量 `STORAGE_NAME = "飞牛NAS"`，
根本不去读配置文件。改法：

```sh
nohup ... native_udp_server.py \
  --identity "$ident" --host "$KCP_HOST" --port "$port" --duration 0 \
  --events "$dir/events.jsonl" --storage-config "$dir/lyra-storage.json" --account-storage \
  --settings-file "$acct_settings" \        # ← 补这一行
  >> "$dir/kcp.log" 2>&1 &
```

### 2. `tools/lyra-accounts.sh` — 继承 `displayName`

账号服务启动时重新生成副账号 settings，原继承列表只有
`advertiseHost` / `assistReachPort`，要加上 `displayName`：

```python
keep = {k: s[k] for k in ('advertiseHost', 'assistReachPort', 'displayName')
        if s.get(k) not in (None, '')}
```

> 端口类（`advertiseKcpPort` / `dataPort` / `proxy*`）**故意不继承**，每账号必须独立。

## 二、主账号改名不自动同步到副账号

**文件**：`server/console.py`

新增 `_sync_account_display_name(name)`，在 `save_device_name()` 里
`_sync_lyra_settings_name(n)` 之后调用。作用是逐个改写
`accounts/<key8>/lyra-settings.json` 的 `displayName`，端口等其他键原样保留。

需要重启应用才加载（`console.py` 是常驻进程）。

## 三、跨网段设备必须在同网段地址上广播（NUC7）

**根因**：小米文件管理器只连手机自己网段可达的地址。手机在 `192.168.5.x`，
NUC7 在 `192.168.2.2`，直接广播 2.2 时手机永远看不到（KCP events 里没有任何
`peer_started`）。

**NUC7 上的正确配置：**

```json
// lyra-settings.json
{"settings": {
  "displayName": "NUC7",
  "assistBroadcast": true,
  "assistTargets": ["192.168.5.2"],
  "advertiseHost": "192.168.5.2",     // 手机同网段的 NAS 地址
  "advertiseKcpPort": 49521            // 走 NAS 的 UDP 代理
}}
```

```json
// lyra-storage.json
{"port": 1445, "advertisePort": 1446}  // 走 NAS 的 TCP 代理
```

**转发链路（NAS 上 `lyra_proxy.py`，由 `lyra-kcp.sh` 拉起）：**

| 手机连 | 代理转发到 | 协议 |
|---|---|---|
| `5.2:49521` | `2.2:49520` | UDP（KCP） |
| `5.2:1446` | `2.2:1445` | TCP（SMB） |

## 四、验证命令

```sh
# 1. 两个账号的 KCP 都必须带 --settings-file
pgrep -f native_udp_server.py | while read p; do tr '\0' ' ' < /proc/$p/cmdline; echo; done

# 2. 副账号广播名应为 MePro
sudo -u mike-hyper env PYTHONPATH=/vol1/@appcenter/mike-hyper/lyra-protocol \
  python3 -c "from storage_brand import storage_name; print(storage_name(
  '/vol1/@appdata/mike-hyper/accounts/938b7661/lyra-settings.json'))"

# 3. 手机是否真的连上（关键字段 peer_started / protocol_progress）
tail -200 /var/apps/mike-hyper/shares/mike-hyper/log/lyra-kcp-events.jsonl \
  | grep -o '"event": "[a-z_]*"' | sort | uniq -c

# 4. 代理端口是否真在监听（UDP 要用 -u，别用 TCP 连测试）
sudo ss -lnup | grep 49521
```

## 五、备份位置

| 文件 | 备份 |
|---|---|
| `tools/lyra-accounts.sh` | `.bak_20261230`、`.bak_20261230_1930` |
| `server/console.py` | `.bak_20261230_1930` |
| NUC7 `lyra-settings.json` | `.bak_20261230_1947` |
| NUC7 `lyra-storage.json` | `.bak_20261230_1947` |

## 六、踩过的坑（别再犯）

1. **给副账号写配置必须用 `sudo -u mike-hyper`**，用 `sudo python3` 会把
   `smbpasswd` / `shares/*.conf` 写成 root 属主，私有 smbd 读不到 →
   所有账号认证失败（本次事故之一，452 条 Permission denied）。
2. **`appcenter-cli stop` 报 success 不等于杀干净**，要复核进程和监听端口。
3. **UDP 端口不能用 TCP 连接测试**，会误报 ConnectionRefused。
4. **广播地址必须是手机同网段可达的**，跨网段设备走 NAS 代理。

## 七、❌ 副账号**不能**共用主账号 DID（2026-12-30 晚已证伪）

> 结论先行：**每个小米账号必须一套独立 identity（独立 DID）**。
> 手机端会校验 NAS 证书的 `account_hash`，共用 DID 必然连不上。

### 协议层的硬约束

`app/lyra-protocol/account_pair_server.py`：

```python
# :328 服务端自校验
if not hmac.compare_digest(own.uid_hash,
        b64url(hashlib.sha256((own.did + account_id).encode()).digest())):
    raise HandshakeError("own_certificate_account_mismatch")

# :423-432 对端（手机）校验
expected_uid = b64url(hashlib.sha256((identity.did + self._account_id).encode()).digest())
if not hmac.compare_digest(identity.uid_hash, expected_uid):
    raise HandshakeError("peer_not_same_account")
```

证书 CN 格式 `lyra.<account_hash>.<DID>.<type>`，其中
`account_hash = base64url(sha256(DID + 小米账号uid))`。
**一个 KCP 进程的 `account_id` 是启动时定死的**，所以一个进程只能服务一个账号。

### 实测记录（不要重试）

| 尝试 | 结果 |
|---|---|
| 副账号共用主账号 `device-hash`（同 DID）+ 同 mDNS 实例名 | 副账号广播把主账号顶掉，主账号 `peer_expired` |
| 同 DID + 独立 `--instance-id` / `--device-short-id`（`938B7661`） | 证书能签发、云端能发布，但手机端按 DID 关联凭证时混淆，主账号连不上 |
| 主账号证书换成 `H(主DID + hd123账号uid)`，服务端放开 `:328` 自校验 | **mike 手机直接连不上**；恢复原证书后 21:30:01 自动重连成功 |

第三条是决定性的：证明**手机端会拿自己登录的账号去校验 NAS 证书的 `account_hash`**。
所以「同 DID + 代码区分」这条路在客户端侧走不通，不是服务端改得宽就能解决。

### 正确形态

```
主账号  accounts 不参与：lyra-identity/         DID=tbC5wDEv…  instance=B5B0B9C0  KCP 49520
副账号  accounts/<key8>/identity/               DID=8v9vAEcv…  instance=F2FF6F00  KCP 49538
```

手机端出现**多条同名「MePro」是预期行为**（每条对应一个小米账号的存储根）。
要靠名字区分，就改 `displayName`（例如「MePro(主)」「MePro(hd123)」）。

### 回滚/清理备忘

- 主账号 identity 备份：`/vol1/@appdata/mike-hyper/lyra-identity.bak_20261230_2120`
- 副账号完整备份：`/vol1/@appdata/mike-hyper/accounts/938b7661.bak_20261230_2038`
- 云端旧 DID 记录用 `server/miconnect_retire.py --did <DID>` 注销

## 八、代理端口占用优化：20 → 3（2026-12-30 夜）

### 症状

`lyra_proxy.py` 一个进程监听 **19 个 UDP + 1 个 TCP**：

```
49521（KCP）+ 49522~49537（16 个数据端口）+ 1446（SMB）
```

### 根因

`dataPortRange: 16` 是**候选池大小**，不是并发使用数。
`dfs_data_endpoint.py:53` 的实际逻辑是**顺序尝试绑定，取第一个可用的**：

```python
candidates = range(port, port + port_count) if port else (0,)
for candidate in candidates:
    try:
        sock.bind((str(local_ip), candidate))
        break
    except OSError:
        continue
```

但代理必须覆盖整个候选范围（不知道最终会落到哪个），所以listen 全部。

### 优化

| 位置 | 字段 | 改前 | 改后 |
|---|---|---|---|
| NUC7 `lyra-settings.json` | `dataPortRange` | 16 | **1** |
| NAS `lyra-settings.json` | `proxyDataPortRange` | 16 | **1** |

代理启动参数变化：

```
改前: --udp 49521:49520 --udp-range 49522:16 --tcp 1446:1445   → 17 UDP + 1 TCP
改后: --udp 49521:49520 --udp-range 49522:1  --tcp 1446:1445   →  2 UDP + 1 TCP
```

### 结果

| 项 | 优化前 | 优化后 |
|---|---|---|
| 代理固定监听 | 20 | **3** |
| 全部 UDP 监听（KCP/代理/副账号） | 19 | **4**（49520/49521/49522/49538） |

`38363` / `40925` / `32829` / `39404` / `47634` 这类是 NAT 映射的**临时端口**，随用随释放，不算固定占用。

### 风险

`dataPortRange=1` 意味着数据端口**固定在 49522**，没有备选。
若该端口被占用，NUC7 的 DFS 数据通道会建立失败。
NUC7 上 49522 已确认空闲；若以后加装其他服务，注意避开。

### 备份

| 文件 | 备份 |
|---|---|
| NUC7 `lyra-settings.json` | `.bak_20261230_2235` |
| NAS `lyra-settings.json` | `.bak_20261230_2235` |
| NAS / NUC7（直连实验） | `.bak_20261230_2230` |

## 九、端口总账（精确版，2026-12-30 深夜）

### 统计方法

按 **进程属主** 过滤（`os.stat('/proc/<pid>').st_uid == mike-hyper`），
排除系统 smbd(445)、Home Assistant(1900/8123/9584/44513/56619)、
系统级 `/bin/go2rtc`(18554/18555) 等**同名不同主**的端口。
（早前一次统计把 Home Assistant 的端口混进来了，已修正。）

### 固定监听（启动即绑定，15 个）

| # | 端口 | 协议 | 用途 | 能否关闭 |
|---|---|---|---|---|
| 1 | 5353 | UDP | mDNS 广播（主/副/核心/网桥共享） | ❌ 必需 |
| 2 | 15353 | UDP | 协助广播（`ASSIST_PORT`） | ❌ 必需 |
| 3 | 49520 | UDP | 主账号 KCP | ❌ 必需 |
| 4 | 49521 | UDP | 代理 KCP → NUC7 | ❌ 跨网段必需 |
| 5 | 49522 | UDP | 代理数据通道 | ❌ 必需 |
| 6 | 49538 | UDP | 副账号 KCP | ❌ 必需 |
| 7 | 1445 | TCP | NAS 自身私有 SMB | ❌ 必需 |
| 8 | 1446 | TCP | 代理 SMB → NUC7 | ❌ 跨网段必需 |
| 9 | 18081 | TCP | 控制台 Web（单入口） | ❌ 必需 |
| 10 | 18083 | TCP | MCP / AI 接口（仅 127.0.0.1） | ⚠️ 有开关，可关 |
| 11 | 8099 | TCP | 音箱推流 `mh-speaker` | ⚠️ 依赖功能使用 |
| 12 | 8899 | TCP | `miplay-rust-bridge` | ⚠️ 依赖功能使用 |
| 13 | 18821 | TCP | `miplay_core.cli` | ⚠️ 依赖功能使用 |
| 14 | 49530 | TCP | 主账号媒体 HTTP | ❌ 必需（见下） |
| 15 | 49531 | TCP | 副账号媒体 HTTP | ❌ 必需 |

### 媒体 HTTP 为什么不能关

手机端通过 DFS RPC 取地址，不是硬编码端口：

```
dfs_rpc_service.py:36   'distributedfile.getMediaURL'      -> 'media_url'
dfs_rpc_service.py:37   'distributedfile.queryThumbnail'   -> 'thumbnail_url'
media_service.py:181    'http://%s:%d/m/%s' % (server.host, server.port, ...)
```

URL 由服务端**运行时生成**，端口写在里面。所以：
- ✅ 端口可以改成任意值（不破坏兼容）
- ❌ 不能整个关掉（关掉后 `getMediaURL` 无 provider，媒体浏览/缩略图失效）

### 运行期动态端口（不计入固定占用）

```
代理 UDP NAT 出站：32829 39404 46095 47634 47866 50589 51225 60021 60569
miplay PCM：        39005 42043
```

这些是 `bind(0)` 选出的临时端口，随连接建立/释放，**不是预留范围**。

### 优化前后对比

| 项 | 优化前 | 优化后 | 差额 |
|---|---|---|---|
| 代理固定 UDP | 17 | 2 | **−15** |
| go2rtc（0 摄像头） | 3 | 0 | **−3** |
| 固定端口合计 | 33 | **15** | **−18** |

### 已确认无优化空间

- **5353 多进程共享**：mDNS 需要 `SO_REUSEADDR`，4 个进程绑同一端口是设计使然
- **15353 assist**：独立于 mDNS，不能合并（mDNS 走 5353 组播，assist 走单播）
- **445/139**：我们的 smbd 用 1445，不碰系统 445，这是**有意隔离**

### 遗留：新增第三台跨网段设备会再加 2 个端口

`lyra_proxy.py` 是**单 target 设计**（一个进程一对 `--target-host`）。
每增加一台跨网段 NAS，就要再起一个代理进程 = +2 固定端口（1 UDP KCP + 1 TCP SMB，数据端口已压缩到 1）。

若要支持 N 台，需要改造为多 target 复用同一进程——**未实施**。

## 十、心跳静默停摆 76 分钟的根因与修复（2026-12-30 深夜）

### 现象

`cloud-heartbeat.log` 从 21:22:17 直接跳到 22:38:24，中间 **1 小时 16 分无任何记录**。

### 误判修正

一开始判断「console.py 死了」。**这个判断是错的**：

```
app.log:2081  [2026-12-30 22:31:23] dfs rpc distributedfile.getPathInfo ...
```

22:31 还有 RPC 日志，说明进程活着。停的是**心跳线程的日志输出**，不是进程。

### 真正根因

`console.py` 的 `cloud_heartbeat_once()`：

```python
out = cloud_registration("publish")     # ← 在 try 外面
...
```

而 `cloud_registration()` 的 publish 分支里：

```python
if action == "publish":
    port = os.environ.get("LYRA_KCP_PORT", "49520")
    adv_host, adv_port = _advertise_settings()   # ← 也在 try 外面
```

`_advertise_settings()` / `local_ipv4()` 一旦抛异常：

1. `cloud_heartbeat_once()` 整体抛出
2. 被 `_cloud_heartbeat_loop()` 的 `except Exception` 捕获
3. 该分支**只累加 fails 计数，不写任何日志**
4. 循环继续，下一次同样失败 → **永久静默**

### 修复（4 处）

| # | 位置 | 改动 |
|---|---|---|
| 1 | 新增 `_append_heartbeat_log(ok, accounts, detail)` | 统一日志入口，替代内联写文件 |
| 2 | `cloud_heartbeat_once` session 缺失分支 | 补写 `FAIL accounts=0 跳过：未登录小米账号` |
| 3 | `_cloud_heartbeat_loop` 异常分支 | 补写 `FAIL accounts=0 心跳异常: <类型>: <消息>` |
| 4 | `cloud_registration` publish 分支 | `_advertise_settings()` 包 try，失败退化为 `("", 0)` |

**现在任何一条失败路径都会留下记录**，不会再「静默」。

### 备份

`console.py.bak_20261230_2255`

---

## 十一、代理多 target 改造（单进程服务多台跨网段 NAS）

### 问题

`lyra_proxy.py` 原来是单 `--target-host` 设计。每加一台跨网段 NAS 就要再起一个代理进程。
配置失败后还发现：**每加一台 = 多一个进程 + 多占 3 个端口**。

### 改动一：代理层（`lyra_proxy.py`）

端口对语法升级为 **`LISTEN[@HOST]:TARGET`**：

```
--udp 49521@192.168.2.2:49520 --udp 49541@192.168.6.2:49520
--tcp 1446@192.168.2.2:1445   --tcp 1447@192.168.6.2:1445
```

- 裸 `LISTEN:TARGET` 仍可用，回落到 `--target-host` → **完全向后兼容**
- `--target-host` 变为可选（每个 pair 自带 `@HOST` 时可省）
- `--udp-range` 同样支持 `START[@HOST]:COUNT`

### 改动二：配置层（`lyra-kcp.sh`）

新增 `proxyPeers` 数组（推荐），旧的 `proxyTargetHost` 等单数字段**仍兼容**，等价于只有一个 peer。

```json
"proxyPeers": [
  {"host":"192.168.2.2","kcpListen":49521,"kcpTarget":49520,
   "smbListen":1446,"smbTarget":1445,"dataPort":49522,"dataRange":1},
  {"host":"192.168.6.2","kcpListen":49541,"kcpTarget":49520,
   "smbListen":1447,"smbTarget":1445,"dataPort":49542,"dataRange":1}
]
```

`proxy_peers()` 输出每行一台 peer 的 7 个字段，`start_proxy()` 遍历拼装参数。

### 验证结果

| 场景 | 进程数 | 固定端口 | NUC7 连通 |
|---|---|---|---|
| 单 peer（旧配置） | 1 | 3 | ✅ |
| **双 peer（实测）** | **1** | **6** | ✅ |

双 peer 启动参数：

```
--udp 49521@192.168.2.2:49520 --udp-range 49522@192.168.2.2:1
--udp 49541@192.168.6.2:49520 --udp-range 49542@192.168.6.2:1
--tcp 1446@192.168.2.2:1445  --tcp 1447@192.168.6.2:1445
```

### 重要澄清：端口数仍会线性增长

改造解决的是**进程数不涨**（永远 1 个），但**端口仍按 peer 线性增长**：

| peer 数 | 进程 | 固定端口 |
|---|---|---|
| 1 | 1 | 3 |
| 2 | 1 | 6 |
| 3 | 1 | 9 |

因为同一台 NAS 上不同 peer 必须监听不同端口，无法共用。
要真正「加设备不涨端口」，需要按 KCP conv 值分流到不同 peer（未实施）。

### 备份

| 文件 | 备份 |
|---|---|
| `lyra_proxy.py` | `.bak_20261230_2300` |
| `lyra-kcp.sh` | `.bak_20261230_2305` |
| `lyra-settings.json`（双 peer 实验） | `.bak_20261230_2310` |

---

## 十二、未解决：console.py 仍会无预警退出

修复心跳日志后，`console.py` 仍在 22:55 启动后约 10–90 秒内消失一次。
`appcenter-cli status` 仍显示 `start`，但进程不在、18081 无监听 —— **这就是记忆中「app.sock 锁」那种假运行态**。

### 已排除

| 可能 | 结论 |
|---|---|
| 内核 OOM | `dmesg` 无 killed process |
| 段错误 | `dmesg` 无 segfault |
| 我改的心跳补丁 | 21:22 那次死亡早于 22:55 的改动，属既有问题 |
| `lyra-kcp.sh stop` 误杀 | kill 只按 PID 文件精确操作，不碰 console |

### 真正的盲区

`/var/log/apps/mike-hyper.log` **0 字节** —— appcenter 没捕获 console 的 stdout/stderr，
所以崩溃 traceback **无处可查**。这是下一步必须解决的：先让崩溃留痕，才谈得上定位。

### 恢复方法（已验证有效）

```sh
sudo appcenter-cli stop mike-hyper      # 即使报 success 也要复核
sleep 8
ps -eo args | grep -E 'console\.py|mike-hyper-core' | grep -v grep   # 必须为空
sudo appcenter-cli start mike-hyper
sleep 25
pgrep -fc 'console\.py'                 # 必须 ≥1
```

## 十三、重大教训：dataPortRange=1 会打断 DFS 数据通道（已回滚）

### 事故

2026-12-31 00:24 前后，手机端访问 NUC7 失败。NUC7 侧日志：

```
{"event": "data_bootstrap_timeout"}          ×5
{"event": "dfs_data_progress", "state": "data_bootstrap_timeout"}   ×5
```

KCP 主通道正常（`peer_started`、`protocol_progress state=synced` 都在），
**但 DFS 数据通道建立超时** → 表现为「能看到设备，点进去打不开」。

### 根因

夜里为省端口，把 `dataPortRange` 从 16 改成 1：

| 位置 | 改前 | 改后 |
|---|---|---|
| NUC7 `lyra-settings.json` | `dataPortRange: 16` | `1` |
| NAS `lyra-settings.json` | `proxyDataPortRange: 16` | `1` |

`dfs_data_endpoint.py:53` 的绑定逻辑：

```python
candidates = range(port, port + port_count) if port else (0,)
for candidate in candidates:
    try:
        sock.bind((str(local_ip), candidate))
        break
    except OSError:
        continue
```

**`port_count` 不是「实际只用 1 个」的意思，而是「可用的候选池大小」。**
DFS 在运行期会开**不止一个**数据端点（日志里 `dfs_data_endpoint_ready` 交替出现
49522 与 43040/45060/34315 等多个端口），range=1 时第二个端点必然绑不上，
于是数据通道超时。

**之前 port 20→3 的优化是错的**，错在把「候选池」当成了「并发数」。

### 回滚

| 位置 | 回滚值 |
|---|---|
| NUC7 `dataPortRange` | `16` |
| NAS `proxyDataPortRange` | `16` |

重启两边后验证：

```
00:29:29  dfs_data_progress   {'state': 'data_application_packet_processed'}   ← 恢复
00:29:30  dfs_rpc_processed   {'initialized': True, 'replies': 1, ...}
（data_bootstrap_timeout 不再出现）
```

### 备份

| 文件 | 备份 |
|---|---|
| NUC7 `lyra-settings.json` | `.bak_restore16` |
| NAS `lyra-settings.json` | `.bak_20261230_2310` |

### 正确的优化方向（未实施）

代理必须监听整个候选范围，这是**无法回避**的——它不知道对端会落到哪个端口。

要真正省端口，只有一条路：**让两端都用固定单端口，并确认 DFS 在单端点下能工作**。
需要先验证「DFS 是否一定要求多个并发端点」，再决定 range 最小值。
**在没有这个验证之前，不要再动 `dataPortRange`。**
