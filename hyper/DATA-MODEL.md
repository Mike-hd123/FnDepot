# 澎湃互联 数据面与账号权限隔离（1.3.0-2 起）

> 口径：**一个 fnOS 用户 = 一份独立的文件管理列表 / 备份根 / 接收目录 / 设置 / SMB 段**；
> 小米账号只作为「设备与云能力的来源」挂在用户身上：**一个 fnOS 账号 ↔ 一个小米账号**，
> HC 可以同时持有多个账号的会话（每个账号一份证书，按对端证书挑能对上的那个回应）。
>
> 2026-12-27 口径（用户拍板）：
> - **跟连接设备有关的**（互传 / 妙播 / 远程控制）→ 看小米账号：互传只显示自己账号的设备；
> - **跟系统、应用有关的**（设备名、功能开关、账号范围、用户管理、日志）→ 看 fnOS 账号：
>   管理员能做，普通用户不能；
> - **跟数据有关的**（文件管理、备份、接收目录、删除方式、SMB 凭据、日志级别）→ 每个
>   fnOS 账号各存一份，任何人只能读写自己那份；
> - 角色只有两级：**fnOS 管理员** / **普通用户**（不再区分 uid 1000）。

## 1. 四层归属

| 层 | 归属 | 例子 | 写权限 |
|---|---|---|---|
| L1 系统用户 | fnOS uid | `X-Trim-Userid` 注入的 1000 / 1002 | 系统 |
| L2 账号绑定 | uid ↔ 小米账号 | `users-map.json` 的 `xiaomi` | 仅本机所有者（uid 1000 管理员） |
| L3 用户数据 | 应用 share 下按用途/uid 隔离 | `$SHARE_ROOT/backup/<uid>`、`$SHARE_ROOT/camera/<uid>`、`$SHARE_ROOT/share/<uid>` | 该 uid（经应用） |
| L4 设备级 | 整机一份 | 设备名、妙播、日志级别默认值、远程协助开关 | 仅本机所有者 |

**规则**
1. 一个 fnOS 用户最多绑一个小米账号；一个小米账号最多绑一个用户（`bind` / `bind_account` 双向校验）。
2. 任何接口的读/写范围先由 `_scope_uid()` 定死，**不看 admin**（管理员也只看自己那份数据）。
3. 设备级设置（`_OWNER_WRITE`）只有 uid 1000 管理员能改；其他管理员 403。
4. 本机直连（无网关 header）视作运维通道，仅用于本机调试。

## 1.5 目录结构（2026-12-27 起：一个用户一个目录）

```
$SHARE_ROOT/                      # 应用共享目录（用户数据默认都落这里）
├── data/                         # 通用数据
├── log/                          # 运行日志
├── mixplay/                      # 妙播配置/日志/运行数据
├── backup/<uid>/                 # 备份容器（设备目录在 device/）
├── camera/<uid>/                 # 监控录像
└── share/<uid>/                  # 互传接收目录（share/ 根保留给全局回落）

$VAR/                             # 私有运行态（凭据/PID/身份/配置）
├── users/<uid>/                 # ★ 一个 fnOS 用户 = 一个目录，自包含
│   ├── profile.json             # schemaVersion / username / folders[] / xiaomi? / smb?
│   └── settings.json            # schemaVersion / backup(path,retention,crossDeviceRestore,last_run,last_result) /
│                                #   receiveDir / logging / deleteMode
│                                #   定时维护的 scheduleEnabled/scheduleTime **不在这里**（全局一份，见 2.3）
├── accounts/<tail8>/            # 小米会话（按账号 key，不是按人）
├── shares/<uid>.conf            # samba include 链挂载点（%Y 展开），生成物不算数据源
├── legacy/                      # 迁移前的旧文件与历史备份（.bak_* / dbg-* / app.log）
└── （根目录只留配置与运行态：env / users-map 已迁走 / lyra-storage / backup-state …）
```

日志轮转：`trim_var_logs()` 按体积原地截断 `logs/` 下的常驻日志；
`lyra-kcp-events.jsonl` / `rpc-capture.jsonl` 超 16 MB 触发、保留末尾 4 MB
（原地截断，追加写的子服务不会写丢）。

迁移：`tools/migrate-v2.py`（幂等、只搬不删、旧文件进 `legacy/`）；
读路径新布局优先、旧布局回落，写只写新布局。

## 2. 数据面清单

### 2.1 按用户分（uid 维度）

| 数据 | 落点 | 说明 |
|---|---|---|
| 文件管理授权目录 | `users/<uid>/profile.json → folders[]` | 有序、去重；**只认应用里授权过的**，系统里"顺手共享"的目录不再自动补进来 |
| 备份根（= SMB 共享根） | `user-settings/<uid>.json → backup.path` | 未设置 → 回落 `folders[0]` → 再回落 `$SHARE_ROOT/backup/<uid>`；已有 `lyra-storage.json` 的 `localRoot` 保留兼容 |
| 备份数据 | `<备份根>/<账号目录>/device/<设备>--<id>/` | 目录即隔离，跨账号不回退 |
| 互传接收目录 | `$SHARE_ROOT/share/<uid>` | 常驻列表，不可取消；显式设置过的旧目录保留 |
| 备份/日志/删除方式/保留份数/跨设备恢复 | `users/<uid>/settings.json` | 调度线程按用户各跑一遍，last_run/last_result 各自记 |
| 定时维护配置（开关+时间） | `backup-state.json → settings.scheduleEnabled/scheduleTime` | **全局一份，仅管理员可改**（见 2.3） |
| SMB 共享段 | `shares/<uid>.conf` | `path` = 该用户备份根；`valid users` = 该用户；由 `smb-xiaomi.conf` 的 `%Y` 链挂载 |
| SMB 凭据 | `users/<uid>/profile.json → smb` | 0600，接口不回显密码 |
| 小米账号绑定 | `users/<uid>/profile.json → xiaomi` | `accountKey` + 尾号；决定「当前会话是不是我的」 |

### 2.2 设备级（整机一份，仅本机所有者可改）

| 数据 | 落点 |
|---|---|
| 用户档案本体 | `users/<uid>/profile.json`（一人一个文件，不再共写一份） |
| 设备名 | `device-name` |
| 远程协助 | `remote-enabled.json`、`remote/` 账号目录 |
| 妙播 / 音箱 | `miplay_homes.json`、`miplay_outputs.json`、`mixplay/` |
| 媒体索引 | `media-index.sqlite3`、`media-cache/` |
| 小米登录会话 | `accounts/<accountKey尾号>/`、`lyra-storage.json`、`backup-accounts/` |
| 服务与日志 | `env`、`logging.json`（默认值）、`*.log`、`hc-data`、`hcx-data` |

### 2.3 全局配置的读法

- `/api/status`、`/api/fileshare/info` 的 `smb_guard` 对普通用户收敛：`system=[]`、`fixed=[]`、`shares` 只留自己那一项、`remote.accounts=[]`。
- 日志（`/api/logs`、`/api/logs/download`）、用户映射（`/api/users-map`）、账号绑定视图（`/api/accounts-bind`）仅管理员可读；跨用户管理仅 uid 1000。

- **软链接列表**：`/api/fileshare/info` 的 `rows` 只给「非备份根相关」的授权目录；备份根本身（含其上级/下级）进 `excluded` 并在界面以灰色说明行展示，不做软链接投影（否则自引用成环）。`POST /api/fileshare/claim` 对备份根相关路径直接拒绝。

### 2.3 定时维护（全局一份，执行按用户逐个）

- 配置：`scheduleEnabled` / `scheduleTime` 存 `backup-state.json` 的 `settings`，
  **全机一份，只有管理员能改**（`POST /api/backup/settings` 带这两个字段而调用方非管理员 → 403）。
- 执行：调度线程 `run_scheduled_all()` 遍历 `users_map.fnos_users()`，**一个用户一个用户地跑**
  `run_scheduled()`；每个用户按自己的「保留份数」清理自己容器里的批次，互不影响。
- 结果：`last_run` / `last_result` 记在 `users/<uid>/settings.json → backup`，所以
  `GET /api/backup/schedule` 的 `enabled/time` 对所有人相同，`last_run/last_result` 各是各的。
- 兼容：用户设置里残留的旧 `scheduleEnabled/scheduleTime` 一律被忽略（`_settings()` 里剔除），以全局为准。

## 3. 小米账号归属（多账号模型）

HC 可以同时持有多份小米会话（主账号在 `data_dir/`，副账号在 `accounts/<小米uid>/`），
握手时按对端证书挑「能对上的那个账号」回应。归属判定看**绑定关系**，不看谁是管理员：

| 情况 | `/api/account/status` | `/api/whoami.interconnect` |
|---|---|---|
| 绑定的账号已登录 | `loggedIn=true, own=true`，带 `userId/displayName` | `true` |
| 绑定了但没在线 | `loggedIn=false, own=false, boundTail=<自己的尾号>` | `false` + `interconnectReason=account-offline` |
| 没绑定 | `bound=false` | `false` + `interconnectReason=no-binding` |
| 档案读不出来 | 等同未绑定（会写一条错误日志） | `false` + `interconnectReason=profile-unreadable` |

**绑定规则（一一对应，换绑必须走解绑）**

1. 一个 fnOS 账号最多绑一个小米账号，一个小米账号最多绑一个 fnOS 账号（`users_map.bind` /
   `bind_account` 双向校验，任一侧冲突都拒绝并说明「请管理员先解绑」）。
2. 绑定只发生在**用户自己扫码登录**的那一刻（登录回调里自动 `bind`）；
   管理员在「用户管理」里只能**解绑**，不能替人绑。
3. 换绑流程：管理员解绑 → 用户自己在「设置 → 小米账号」扫码重新绑定。
4. 扫码会话记录发起人 `owner_uid`：别人拿到 sid 也看不到二维码、拿不到轮询结果。
5. 退出登录：只有会话归属者或管理员能退。

**设备可见性**：`/api/devices`、`/api/send` 一律按「你自己绑定的那个小米账号」过滤
（`_visible_devices`），管理员也不例外 —— 管理员身份管的是系统/应用设置，不是别人的设备。

**设备控制（HyperClix）也按账号过滤**（2026-12-27）：HyperClix 自己用局域网发现列设备、
不认识小米账号，所以在反代层做映射 —— HC 的 `interconnect.listDevices` 现在带 `addr`（ip:port），
`/control/api/devices` 的响应按「自己账号设备的 IP」过滤，`POST /control/api/connect` 的 ip
不在自己账号名下直接 403；HyperClix 账号库里没有该用户小米账号的登录态时也拒绝连接
（它是拿自己账号库里第一个账号去连手机的，放过去等于用别人的账号）。

## 4. 接口权限矩阵（2026-12-27 口径）

| 接口 | 普通用户 | 管理员 |
|---|---|---|
| `GET /api/whoami`、`/api/status`、`/api/config` | ✅（收敛到自己） | ✅ |
| `GET /api/fileshare/info`、`/api/backup/{info,settings,schedule,records,trash,reception,device,batch}` | ✅ 自己容器 | ✅ |
| `GET /api/account/status` | ✅ 自己归属 | ✅（带 admin 全量视图） |
| `GET /api/devices`、`/api/transfers`、`/api/received` | ✅ 只看自己账号 | ✅ 只看自己账号 |
| `POST /api/send`、`/api/refresh` | ✅ 只能发给自己账号的设备 | ✅ 同上 |
| `POST /api/fileshare/{claim,revoke}`、`/api/backup/settings`、`/api/backup/schedule`、`/api/settings/{logging,delete-mode,receive-dir}`、`/api/my-smb`、`/api/cloud-registration`、`/api/backup/migrate`、`/api/account/{qr,logout}` | ✅ 自己那份 | ✅ |
| `POST /api/backup/settings` 带 `scheduleEnabled`/`scheduleTime` | 403（全局设置，仅管理员） | ✅ |
| `GET /api/miplay/outputs`、`GET /api/audio/devices` | ✅ 只读（妙播页对所有人可见；家庭下拉是筛选，所有人可用） | ✅ |
| `GET /api/miplay/accounts`、`POST /api/miplay/account` | 403（妙播加载哪个米家账号仅管理员可切） | ✅ |
| `GET /api/accounts-bind`、`/api/users-map` | 403 | ✅ 只回绑定关系与状态，**不下发任何目录** |
| `POST /api/accounts-bind {unbind,confirm}` | 403 | ✅ 解绑＝注销云端登记 + 退出该小米账号登录 + 解除绑定（备份数据不删） |
| `GET /api/hcsettings` | 403 | ✅ 整机一份的 HC 设置（含下载目录），仅管理员 |
| `POST /api/settings/logging` | 403 | ✅ 与 GET 一致，仅管理员 |
| `/control/*`（除 `/api/devices`、`/api/connect`） | 403，除非当前选中设备属于自己 | ✅ |
| `GET /api/remote/status`、`/control/*`（设备控制反代） | ✅ 只列/只连自己绑定账号的设备（`accountReady=false` 时禁止连接） | ✅ 同样只列自己账号的设备 |
| `POST /api/remote/{start,stop}` | 403（设备控制服务启停是设备级） | ✅ |
| `GET /api/users-map`、`/api/accounts-bind`、`/api/logs`、`/api/backup/log`、`/api/accounts/archived` | 403 | ✅ |
| `POST /api/users-map`、`/api/accounts-bind`（解绑）、`/api/device-name`、`/api/settings/{backup-root,account-scope,fs-broadcast,remote-enabled}`、`/api/remote/{start,stop}`、`/api/miplay/*`、`/api/audio/device`、`/api/accounts/import` | 403 | ✅ |

## 5. 兼容与迁移

- `users-map.json` 的 `dataRoot` 降级为 `folders[0]`，老代码只读 `dataRoot` 的行为不变。
- `users/<uid>/settings.json` 缺失时回落全局旧键（`backup-state.json` 的 `settings`、`logging.json`、`lyra-settings.json`），升级后行为不变。
- 首次升级不搬家：旧数据目录原样保留；新用户走 `$SHARE_ROOT/backup/<uid>`、`$SHARE_ROOT/camera/<uid>`、`$SHARE_ROOT/share/<uid>` 默认目录。

## 6. 验证清单（双身份，网关头直连 18081）

```bash
# 以 hd123（非管理员）身份
curl -H 'X-Trim-Userid: 1002' -H 'X-Trim-Username: hd123' -H 'X-Trim-Isadmin: false' \
     http://127.0.0.1:18081/api/account/status      # 期望 loggedIn=false、无别人 userId、activeIsOther=true
curl -H 'X-Trim-Userid: 1002' -H 'X-Trim-Username: hd123' -H 'X-Trim-Isadmin: false' \
     http://127.0.0.1:18081/api/fileshare/info      # 期望 rows=[]、backup_root_configured=false
curl -H 'X-Trim-Userid: 1002' -H 'X-Trim-Username: hd123' -H 'X-Trim-Isadmin: false' \
     http://127.0.0.1:18081/api/backup/info         # 期望 path=""、suggested_path=/vol2/1002/hyper
curl -H 'X-Trim-Userid: 1002' -H 'X-Trim-Username: hd123' -H 'X-Trim-Isadmin: false' \
     http://127.0.0.1:18081/api/users-map           # 期望 403
# 以 mike（本机所有者）身份
curl -H 'X-Trim-Userid: 1000' -H 'X-Trim-Username: mike' -H 'X-Trim-Isadmin: true' \
     http://127.0.0.1:18081/api/fileshare/info      # 期望 rows=[/vol2/1000/hyper]、configured=true、exists=true
```
