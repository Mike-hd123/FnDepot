# 多用户与权限模型：现状评估 + 目标设计

> 2026-12-27 写。触发原因：普通用户看不到「设备互传」、接收目录改不了、用户档案被写成 root 属主后整个用户静默失效。
> 结论先说：**三层结构（fnOS 账号 → 小米账号 → 数据空间）方向是对的，不用推翻**；
> 问题出在**权限判定散在多处、角色名字有三个但实际只有两级、设置归属边界模糊、失败静默**。

---

## 1. 三层模型（应该长什么样）

| 层 | 是什么 | 一个用户几条 | 数据落在哪 | 谁决定 |
|---|---|---|---|---|
| L1 fnOS 账号 | 登录身份，网关 `X-Trim-*` 注入 | 1 | `$VAR/users/<uid>/`、`/vol<N>/<uid>/` | fnOS 系统 |
| L2 小米账号 | 设备与云能力的来源（互传/备份/云端登记） | 0 或 1 | HC 会话 `hc-data/.../accounts/<小米uid>/` | 用户自己扫码绑定 |
| L3 数据空间 | 备份、接收文件、软链接、SMB 段 | 1 | `<备份根>/device/…`、`<接收目录>` | 该用户自己 |

**关键口径**：L2 决定「能不能用某个功能」，L1 决定「看到谁的数据」，两者正交。
现在代码里最大的混乱是把这两件事都塞给了 `admin`。

---

## 2. 现状：权限判定有 5 个来源

| # | 判定点 | 位置 | 作用 |
|---|---|---|---|
| 1 | 网关身份 | `_gateway_user()`，`X-Trim-Userid/Username/Isadmin` | 基础身份；**没有头 = 运维通道（全权）** |
| 2 | `_is_admin()` | 同上 `Isadmin` 头 | 单个布尔 |
| 3 | `_is_owner()` | `uid == "1000" and admin` | 设备级/跨用户 |
| 4 | 三个后端名单 | `_ADMIN_ONLY_API_PREFIX`（前缀）、`_POST_USER_ALLOWED`（普通用户可 POST）、`_OWNER_WRITE`（仅所有者） | 真正的拦截 |
| 5 | 前端四张表 + 两套函数 | `ADMIN_HIDE` / `ADMIN_DISABLE` / `OWNER_HIDE` / `OWNER_DISABLE`、`navAllowed()`、`applyPermissions()`、`isOwner()`（6 处）、`me.admin`（18 处） | 只做显隐 |

实测（`hd123`，普通用户，网关头直连 18081）：

| 接口 | 实测 | 是否合理 |
|---|---|---|
| `GET /api/users-map`、`/api/accounts-bind` | 403 | ✅ |
| `GET /api/logs`、`/api/backup/log` | 403 | ✅ |
| `GET /api/devices`、`/api/transfers`、`/api/received` | 200，只返回自己账号的设备 | ✅ |
| `POST /api/settings/receive-dir` | 400（校验）/ 200 | ✅ 刚改成每用户 |
| `POST /api/settings/logging`、`delete-mode`、`/api/backup/settings`、`/api/fileshare/claim` | 400/200（放行） | ✅ 每用户 |
| `POST /api/settings/backup-root` | 403 | ⚠️ 与 `POST /api/backup/settings` 重复：前端按 `isOwner()` 二选一，两个接口写同一份数据 |
| `POST /api/device-name`、`/api/settings/fs-broadcast`、`account-scope`、`/api/miplay/*`、`/api/remote/start` | 403 | ✅ 设备级 |
| `GET /api/backup/{info,trash,records}` | 200，只看到 `/vol2/1002/hyper` | ✅ 无跨用户泄漏 |

---

## 3. 不合理的地方（按严重度）

### S1 绑定关系是单点，失效还静默（今天的事故现场）

`users/<uid>/profile.json` 读不出来（属主/权限/格式任一问题）→ `load_map()` 返回空 →
`whoami.mapped = null` → `interconnect=false` → 互传入口消失、账号显示未登录。
**界面、日志都没有任何提示**，只能靠人猜。

> 已加固：读不出来会写一条错误日志。但"一个文件坏了整个用户失效"这个失败模式还在。

### S2 角色有三个名字，实际只有两级

- 文档写「普通用户 / 管理员 / 本机所有者」三级；
- 代码里 `admin` 与 `owner` 混用：`_admin_only_api()` 放行**任何** admin 访问设备级接口（`/api/devices`、`/api/send`、`/api/miplay`…），
  但 `_visible_devices()` 只给 `uid==1000` 全量，其他 admin 仍只看自己账号；
- 前端 `me.admin` 18 处、`isOwner()` 6 处、`navAllowed()` 又混着 `me.interconnect` —— **同一件事三种判法**。

结果：非 1000 的 admin 是一个「什么都能点、但看到的都是自己那份」的模糊角色。

### S3 设置归属边界模糊

| 设置 | 现在存哪 | 谁能改 | 问题 |
|---|---|---|---|
| 接收目录 | `users/<uid>/settings.json` | 自己 | ✅ 刚改 |
| 备份根 | `users/<uid>/settings.json` | 自己 | ⚠️ 两个写接口（见上表） |
| 删除方式 / 日志 / 保留份数 | 每用户 | 自己 | ✅ |
| 设备名 / 四个功能开关 / 账号范围 / 妙播 / 远程协助 | 全局 | 仅所有者 | ⚠️ 开关一关，**所有用户**的对应入口都消失（`navState` 全局） |
| 用户映射 / 账号绑定视图 | 全局 | 仅所有者（只读+解绑） | ✅ |

### S4 隔离靠代码，不靠系统权限

实测：应用进程 uid 887（`mike-hyper`）、`CapEff=0`，但**能写** `/vol2/1002/download`（属主 hd123、`0700`）。
fnOS 这层没有真正拦住 → 所有跨用户隔离完全依赖应用里每个接口都记得 `_scope_uid()`。
目前主路径都做了，但这属于「一次疏忽就泄漏」的架构。

### S5 SMB 的 `force user` 与目录属主不一致

```
shares/1002.conf: path = /vol2/1002/hyper / valid users = hd123 / force user = mike-hyper
```

- hd123 通过 SMB 写的文件，unix 属主是 **mike-hyper**（不是 hd123）；
- 而 `/vol2/1002/download` 属主是 **hd123**；
- 同一个人的两份数据属主不同，以后换应用运行用户、或改用系统权限隔离都会踩。

### S6 绑定流程对用户不透明

- 绑定只发生在「用户自己扫码登录」那一刻（`users_map.bind(uid, key)` 在登录回调里）；
- 管理员**只能解绑**，不能替人绑（这是对的，但界面上「未绑定 · 由用户自己扫码绑定」没告诉用户**去哪儿扫**）；
- 普通用户看不到「我绑的是哪个账号、尾号多少、在线吗」的完整视图（设置页有状态，但失败了不解释原因）。

### S7 文档与实现漂移

`DATA-MODEL.md` 仍写着：单一活动小米会话、`/api/devices` 普通用户 403、接收目录常驻不可改 —— 都已过时。

### S8 前端「隐藏即权限」

`ADMIN_HIDE` 这类列表靠元素 id 维护，改了 HTML id 就悄悄失效；历史遗留的 `classList.toggle('hidden')` 与 `navAllowed()` 打架，正是今天「入口看不见」的直接原因。

---

## 4. 目标设计

### 4.1 角色：只保留两个

| 角色 | 判定 | 能做什么 |
|---|---|---|
| 本机所有者 | `uid == 1000 && isadmin` | 自己那份数据 + 设备级配置 + 跨用户视图（用户映射/账号绑定/日志） |
| 普通用户 | 其他所有人（**包括 fnOS 里的其他 admin**） | 只有自己那份数据 + 需要绑定小米账号的能力 |

理由：设备级配置是"这台机器"的属性，只能有一个主人；fnOS 的 admin 位是系统管理权限，
不代表「可以改这台 NAS 上别人家的备份目录」。若将来真要分级，再加 `viewer` 角色，别复用 admin。

### 4.2 能力表（前后端共用一份）

后端出一张表，接口路径 → `{scope, roles, method}`：

```python
PERMISSIONS = {
  "/api/backup/info":      {"scope": "own",   "roles": "*",     "methods": ("GET",)},
  "/api/settings/receive-dir": {"scope": "own", "roles": "*",   "methods": ("POST",)},
  "/api/users-map":        {"scope": "all",   "roles": "owner", "methods": ("GET",)},
  "/api/device-name":      {"scope": "all",   "roles": "owner", "methods": ("POST",)},
  "/api/devices":          {"scope": "own-account", "roles": "*", "methods": ("GET",)},
  ...
}
```

- 替换 `_ADMIN_ONLY_API_PREFIX` / `_POST_USER_ALLOWED` / `_OWNER_WRITE` 三个名单（保留一个 `_gate` 函数读表）；
- `/api/whoami` 返回 `capabilities: ["transfer", "backup", "set-receive-dir", ...]`，
  前端只按 capabilities 显隐，不再散落 `me.admin` / `isOwner()`；
- 前端 `navAllowed()` 只看 capabilities。

### 4.3 数据归属：一份数据一个写入口

| 数据 | 归属 | 写入口（唯一） |
|---|---|---|
| 接收目录 / 备份根 / 删除方式 / 日志 / 保留份数 / 跨设备恢复 | 每用户 | `/api/backup/settings`、`/api/settings/{receive-dir,logging,delete-mode}`（**删掉 `/api/settings/backup-root`**，或反过来只留它） |
| 设备名 / 功能开关 / 账号范围 / 妙播 / 远程 | 全局 | 仅管理员；普通用户只读展示（妙播页对所有人可见） |
| 定时维护（开关+时间） | 全局一份 | `/api/backup/settings`，仅管理员；执行按用户逐个 |
| 账号绑定 | 每用户（只能自己扫码） | 登录回调自动 bind；解绑 `/api/accounts-bind`（owner） |

### 4.4 失败可见

`/api/whoami` 增 `reason`：`no-binding`（没绑小米账号）/ `profile-unreadable`（档案读不出来）/ `account-offline`（绑了但没登录）。
前端据此给明确引导，而不是"入口消失"。

### 4.5 SMB

`force user` 改成该共享对应的 fnOS 用户；目录属主同步（`chown <uid>`）。
若坚持由应用用户持有，则 `force user` 保持 `mike-hyper` 但要把 `/vol<N>/<uid>/hyper` 与 `/vol<N>/<uid>/download` 属主统一，避免两份数据两种属主。

---

## 5. 落地顺序（每步可独立验证）

| 步 | 内容 | 风险 | 验证 |
|---|---|---|---|
| P0 | `whoami.reason` + 前端提示 + 更新 DATA-MODEL.md | 低 | 双身份 curl + 档案故意 chown 后看提示 |
| P1 | 后端 PERMISSIONS 表替换三个名单；`whoami.capabilities` | 中（接口行为要逐一回归） | 现有矩阵脚本（hd123/mike 各 20 个接口） |
| P2 | 前端改用 capabilities；删掉 ADMIN_HIDE 等四张表 | 中 | 双身份点一遍所有页面 |
| P3 | 备份根写入口去重（删 `backup-root` 或 `backup/settings` 二选一） | 低 | 两个身份各存一次 |
| P4 | SMB `force user` + 目录属主统一 | 中（要动系统 SMB 段与 chown） | smbclient 实测两账号 |

---

## 6. 已拍板（2026-12-27 用户确认）

1. **角色只看 fnOS 账号**：管理员 = `isadmin=true`，普通用户 = 其他人；不再区分 uid 1000。
   → 已实现：后端 `_is_owner()` 语义改为「管理员即可」，前端 `isAdmin()` 统一替换 `isOwner()`。
2. **文件相关配置一个账号一份**：文件管理（软链接/删除方式/SMB 账号）、备份（备份根/保留份数/
   定时维护）、接收目录、日志，全部按 fnOS 账号各存一份，任何人只能改自己那份。
   → 已实现（备份根统一走 `/api/backup/settings`，去掉 `/api/settings/backup-root` 的前端双写）。
3. **一个 fnOS 账号 ↔ 一个小米账号**：换绑必须先由管理员解绑，再由用户自己扫码重新绑定。
   → 已实现：`users_map.bind` 补了「该小米账号已绑定别人」的反向校验（以前只校验用户侧）。
4. **互传设备只看自己账号**：`_visible_devices` 对所有人按绑定账号过滤，管理员也不例外。
5. **妙播：所有用户都能看，只有管理员能改**（12-27 追加）。
   **米家账号是整机一份（一套音箱），不按 fnOS 用户分**；妙播页有「米家账号」下拉（仅管理员），
   可以切换加载哪个扫过码的米家账号（`GET /api/miplay/accounts`、`POST /api/miplay/account`）。
   切换会把该账号的 userId/passToken 写进妙播 cookie 并按它的云端设备重建音箱列表。
   家庭下拉只是「看哪个家庭」的筛选，所有人可用；改输出设备仍只给管理员。
   → 已实现：`navAllowed('mixplay')` 恒 true；`GET /api/miplay/outputs`、`GET /api/audio/devices`
   放开只读（`_READ_ONLY_FOR_ALL`）；保存输出设备 / 改显示名 / 同步设备仍只给管理员；
   非管理员页面上勾选框、家庭下拉全部锁死，并显示「妙播设置只有管理员能修改」。
6. **定时维护：全局一份，只有管理员能改；执行时按用户逐个来**（12-27 追加）。
   → 已实现：`scheduleEnabled`/`scheduleTime` 存 `backup-state.json → settings`（全局）；
   普通用户 `POST /api/backup/settings` 带这两个字段 → 403；
   调度线程 `run_scheduled_all()` 遍历 `fnos_users()` 逐个跑，各人按自己的保留份数清自己容器，
   `last_run`/`last_result` 仍按用户各记一份。用户设置里残留的旧定时值被忽略。

页面可见性（实测 zz9）：

| 角色 | 侧边栏 |
|---|---|
| 普通用户 · 已绑小米账号 | 设备互传 · 妙播 · 文件管理 · 备份信息 · 设置 |
| 普通用户 · 未绑小米账号 | 妙播 · 文件管理 · 备份信息 · 设置（设置页会提示怎么绑） |
| 管理员 | 全部（远程控制看开关） |

## 6.3 用户管理只有一张「飞牛账号 ↔ 小米账号」表（2026-12-27）

界面上「小米账号绑定」与「用户映射」已合并成一个面板，页面内导航与面板小标题都去掉了，
只显示绑定关系 + 解绑按钮（不显示任何目录）：

- `/api/accounts-bind` 返回 `{users, unbound}`：
  `users` = **全部飞牛账号**（含从没绑定过、映射表里没有的，标成未绑定），带 `bound/tail/boundAt/isCurrent`；
  `unbound` = 认得出来但没有归属的小米账号（没有备份数据的副账号以前不出现，管理员就没法解绑）。
  **不下发 dataRoot / folder / folders / share**。
- `/api/users-map` 仍在（其它调用点用），对**其它用户**清空 `folders` / `dataRoot` / `share.path`。

### 解绑做三件事（`unbind_mi_account`）

| 步骤 | 实现 |
|---|---|
| 注销本机在该小米账号云端的登记 | `cloud_registration("retire", accountKey)`（副账号用它自己的 session/identity） |
| 退出该小米账号的登录状态 | 主账号 → `account_logout()`（整机登出）；副账号 → `interconnect.syncAccount{loggedIn:false, userId}` |
| 解除飞牛账号 ↔ 小米账号绑定 | `users_map.unbind_account(accountKey)`，并删掉 `xiaomi-credentials/<userId>.json` |

备份数据不动。任一步失败不回滚，结果里的 `warning` 会写明哪一步没成功。
两个都认不出来（既没绑定关系、也解析不出 userId）时返回 400，不假装成功。

## 6.3.1 审计补漏（2026-12-27 下午）

- **设备归属过滤**：全局 `backup-state.json` 的 `devices[]` 与 HC 实时设备是整机一份，
  `_linked_device_rows()` 并入「只在线、没备份过」的设备时按 `accountUid` 过滤；
  `remember_devices()` 现在会记下 `accountUid`。绑定关系里也存了 `xiaomi.userId`
  （`_backfill_binding_userids()` 启动时回填），用来判定「这台设备归谁」。
- **`/api/hcsettings` 收回管理员**：它返回整机一份的 HC 设置，里面有别人的下载目录。
- **日志设置**：GET 与 POST 都只给管理员（之前 GET 拦、POST 放行，能写不能读）。
- **删掉 `_ADMIN_WRITE`**：`_is_owner()` 就是 fnOS 管理员，这层检查永远为真，已成死代码。
- **设备控制**：非管理员除 `/api/devices`、`/api/connect` 外的 `/control/*` 接口，
  要求「当前选中的设备属于自己」，避免别人连着时串会话。
- **解绑时清妙播登录态**：若妙播正在用被解绑的账号，一并清掉它的 `xiaomi.cookie` 并重启。

## 6.4 设备控制（HyperClix）也按账号过滤（2026-12-27）

设备控制页对所有人可见，但设备列表与「连接」都收在自己绑定的小米账号里：

| 层 | 做法 |
|---|---|
| 设备列表 | 反代 `/control/api/devices` 时按 HC 的 `addr`（ip:port）对回账号，只留自己账号的设备 |
| 连接 | `POST /control/api/connect` 先校验 ip 属于自己账号；HyperClix 账号库里没有该用户小米账号的登录态时也拒绝（否则它会拿别人的账号去连） |
| 启停 | `POST /api/remote/{start,stop}` 仍是管理员（设备级服务） |

## 6.5 前端 POST 白名单（易漏）

`api()` 对非管理员的写请求先查前端 `USER_POST_ALLOWED`，不在名单里的**根本不会发出去**
（服务器日志里什么都没有，界面只能报「保存失败」）。

- 2026-12-27 事故：后端已放行 `/api/settings/receive-dir`，前端名单漏了 → 普通用户选完接收目录
  点保存必然失败。已补齐，并让前端拦截时也报一条 `api/blocked` 诊断，别再静默。
- 现状：前端 17 条 = 后端 `_POST_USER_ALLOWED` 17 条，逐条一致（改任一边必须同步另一边）。

## 7. 还没做的（下一步）

- P1：后端三个名单合并成一张 `PERMISSIONS` 表（现在仍是 `_ADMIN_ONLY_API_PREFIX` +
  `_POST_USER_ALLOWED` + `_ADMIN_WRITE`，语义已对齐，但仍是三处）；
- P2：`/api/whoami` 的 `capabilities` 数组（现在前端仍按 `me.admin` / `me.interconnect` 判断）；
- P4：SMB `force user` 与目录属主统一（现状 `shares/<uid>.conf` 里 `force user = mike-hyper`）。
