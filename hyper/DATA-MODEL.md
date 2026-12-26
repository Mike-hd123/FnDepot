# 澎湃互联 数据面与账号权限隔离（1.3.0-2 起）

> 口径：**一个 fnOS 用户 = 一份独立的文件管理列表 / 备份根 / 设置 / SMB 段**；
> 小米账号只作为「身份」挂在用户身上，**同一时间本机只有一个活动小米会话**，
> 谁能看到这个会话由绑定关系决定。管理员也不例外（管理员只多出设备级设置与跨用户管理）。

## 1. 四层归属

| 层 | 归属 | 例子 | 写权限 |
|---|---|---|---|
| L1 系统用户 | fnOS uid | `X-Trim-Userid` 注入的 1000 / 1002 | 系统 |
| L2 账号绑定 | uid ↔ 小米账号 | `users-map.json` 的 `xiaomi` | 仅本机所有者（uid 1000 管理员） |
| L3 用户数据 | uid 自己的目录 | `/vol<N>/<uid>/hyper`、`/vol<N>/<uid>/download` | 该 uid（经应用） |
| L4 设备级 | 整机一份 | 设备名、妙播、日志级别默认值、远程协助开关 | 仅本机所有者 |

**规则**
1. 一个 fnOS 用户最多绑一个小米账号；一个小米账号最多绑一个用户（`bind` / `bind_account` 双向校验）。
2. 任何接口的读/写范围先由 `_scope_uid()` 定死，**不看 admin**（管理员也只看自己那份数据）。
3. 设备级设置（`_OWNER_WRITE`）只有 uid 1000 管理员能改；其他管理员 403。
4. 本机直连（无网关 header）视作运维通道，仅用于本机调试。

## 1.5 目录结构（2026-12-27 起：一个用户一个目录）

```
$VAR/
├── users/<uid>/                 # ★ 一个 fnOS 用户 = 一个目录，自包含
│   ├── profile.json             # schemaVersion / username / folders[] / xiaomi? / smb?
│   └── settings.json            # schemaVersion / backup / logging / deleteMode
├── accounts/<tail8>/            # 小米会话（按账号 key，不是按人）
├── shares/<uid>.conf            # samba include 链挂载点（%Y 展开），生成物不算数据源
├── logs/                        # 全部日志（2026-12-27 起）：hc/mixplay/lyra-*/remote/
│                                #   cloud-heartbeat + 事件流 jsonl，由 MH_LOG_DIR 统一下发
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
| 备份根（= SMB 共享根） | `user-settings/<uid>.json → backup.path` | 未设置 → 回落 `folders[0]` → 再回落 `/vol<N>/<uid>/hyper`；未设置且默认位置不存在时接口返回空 + `suggestedPath` |
| 备份数据 | `<备份根>/<账号目录>/device/<设备>--<id>/` | 目录即隔离，跨账号不回退 |
| 互传接收目录 | `/vol<N>/<uid>/download` | 常驻列表，不可取消 |
| 备份/日志/删除方式/保留份数/定时维护 | `users/<uid>/settings.json` | 调度线程按用户各跑一遍，last_run 各自记 |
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

## 3. 小米账号会话归属（单会话模型）

本机同一时间只有一个活动小米会话（core 侧单会话），所以「是否登录」分两层判定：

1. 会话层：HC 里有没有活动登录；
2. 归属层：活动会话的 `accountKey` 是否等于该 uid 绑定的那个。

| 情况 | `/api/account/status` 返回 |
|---|---|
| 绑定 = 活动会话 | `loggedIn=true, own=true`，带 `userId/displayName` |
| 绑定 ≠ 活动会话 | `loggedIn=false, own=false, activeIsOther=true, boundTail=<自己的尾号>`，**不下发别人的 userId/昵称** |
| 未绑定但有活动会话 | `loggedIn=false, activeUnbound=true` |
| 本机所有者（uid 1000） | 保持全量视图，用于运维与换绑 |

- 扫码会话（`/api/account/qr*`）记录发起人 `owner_uid`：别人拿到 sid 也看不到二维码、拿不到轮询结果（返回 `forbidden`）。
- 退出登录（`/api/account/logout`）：只有活动会话的归属者或本机所有者能退，否则 403。

## 4. 接口权限矩阵（网关身份）

| 接口 | 普通用户 | 管理员（非 1000） | 本机所有者（1000 管理员） |
|---|---|---|---|
| `GET /api/whoami`、`/api/status`、`/api/config` | ✅（收敛后） | ✅ | ✅ |
| `GET /api/fileshare/info` | ✅ 自己 | ✅ 自己 | ✅ 自己 |
| `GET /api/backup/{info,settings,schedule,records,trash,reception,device,batch}` | ✅ 自己容器 | ✅ 自己容器 | ✅ 自己容器 |
| `GET /api/account/status` | ✅ 自己归属 | ✅ 自己归属 | ✅ 全量 |
| `POST /api/fileshare/{claim,revoke}`、`/api/backup/settings`、`/api/settings/{logging,delete-mode}`、`/api/my-smb` | ✅ 自己的 | ✅ 自己的 | ✅ |
| `GET /api/users-map`、`/api/accounts-bind` | 403 | 403 | ✅ |
| `GET /api/logs`、`/api/logs/download`、`/api/backup/log` | 403 | ✅ | ✅ |
| `POST /api/users-map`、`/api/accounts-bind`、`/api/backup/schedule`、`/api/settings/{backup-root,receive-dir,account-scope,fs-broadcast,remote-enabled}`、`/api/device-name`、`/api/cloud-registration`、`/api/miplay/*` | 403 | 403 | ✅ |
| `/api/devices`、`/api/transfers`、`/api/send`、`/api/audio`、`/api/miplay`、`/api/hcsettings` | 403 | ✅ | ✅ |

## 5. 兼容与迁移

- `users-map.json` 的 `dataRoot` 降级为 `folders[0]`，老代码只读 `dataRoot` 的行为不变。
- `user-settings/<uid>.json` 缺失时回落全局旧键（`backup-state.json` 的 `settings`、`logging.json`、`lyra-settings.json`），升级后行为不变。
- 首次升级不搬家：旧数据目录原样保留；新用户走 `/vol<N>/<uid>/hyper` 默认容器。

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
