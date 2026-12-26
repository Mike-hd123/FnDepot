# 小米「文件管理器」反编译调查记录

目标：搞清楚手机文件管理里「智能存储」（自动发现、无法手动添加）的设备来源与过滤条件，
让 mike-hyper（澎湃互联）自研 DFS 服务能被文件管理器自动列出。

## 环境
- APK: /vol2/1000/software/Android/文件管理器.apk
- 反编译: jadx 1.5.3 (本目录 jadx/)，java 17
- 产物: raw/（原始解包）、src/（jadx 反编译源码）

## 已确认事实（时间序）
1. dex 中 `DistributedFile` / `智能存储` / `_smb._tcp` / `MI-STORAGE` / `MacSamba` 字面量均为 **0 次**。
2. dex 中存在 `mSelfIsSupportLyra`（lyra 相关 3 处）、`com.miui` 1115 次、SAF `com.android.externalstorage.documents`。
   → 推断云端存储走 SAF DocumentsProvider，过滤逻辑可能在系统 MiConnect 服务而非本 APK。
3. NAS 侧当前广播：`_smb._tcp` = MEPRO → MePro.local:445（系统 samba + wsdd2 + nmbd 在跑）；
   `_workstation._tcp` = 0 条。
4. NAS 侧 DFS/SMB 实测可用：`dfs_data_endpoint_ready`、`dfs_rpc_processed replies=1`；
   `smbclient localhost:1445 -U pengpai.yueqihe` 能列出 `XiaomiStorage`（含 guicang-devices）。
5. 云端目录（pullDeviceInfo）只有 1 台 type=20 设备，即我们自己（DID tbC5wDEv…38D8，与澎湃备份同一身份）；
   备份功能可用，但文件管理器不列出。

## 待查
- [ ] SAF DocumentsProvider 的 authority / root id 列表（哪些 provider 被列出来）
- [ ] lyra 相关类（mSelfIsSupportLyra 的使用点）决定显示/隐藏的条件
- [ ] 是否有 mDNS/WSD 侧的额外服务类型要求

## 反编译结果（jadx 1.5.3，2026-12-23 05:30）
- 反编译产物 8869 个 java 文件；52 处错误（混淆代码正常）。
- 「智能存储」UI 在 `com.android.nas.*`（125 文件），设备来源是
  `com.xiaomi.dist.file.client.kit.DistFileClientManager`（小米 DistributedFile 客户端 SDK，47 文件）。
- **关键过滤条件（硬编码）** `com/android/nas/utils/NasDeviceUtil.java:258-262`：
  ```java
  deviceFilter.setDeviceTypeFilter(20, 4);
  deviceFilter.setMediumTypeFilter(128, 65536, 262144);
  deviceFilter.setTrustedTypeFilter(1, 8);
  ```
  我们云端帧：device_type=20 ✓、medium_types=128 ✓、trusted_types=1 ✓ —— 三项全中。
- SDK 自身不做发现，它 `bindService(new Intent("com.xiaomi.dist.file.client.action.MANAGER"))`
  → 设备列表来自手机端 **MiLink/DistributedFile 系统服务**（`com.milink.service` 侧）。
  所以过滤在我们这边已满足，问题在"系统服务有没有把 NAS 当成文件设备"。
- APK 内 lyra 相关类仅属于 MiShare SDK（tapshare/onehop/mirror），与存储无关。

## 下一步假设（待验证）
手机 MiLink 通过 `_mi-connect._udp` mDNS 发现设备，TXT 里的 `apps=` 位图声明能力。
我们现在广播 `apps=[5]`（抄自抓包），若 DistributedFile 对应某个未置位的 bit，
系统服务就不会把它当文件设备 → 文件管理器不列出。
appsData=`gQAEBIMiww==` → hex `81 00 04 04 83 22 c3`（待解析）。

## 自研栈 vs 澎湃备份（代码审计，2026-12-23 08:00）
模块清单对比（`FnDepot/hyper/app/lyra-protocol` vs `pengpai-1.1.41/unpacked/protocol`）：
- 共有 39 个模块，我们多 `diagnostic_fault.py`、`storage_trace.py`；
  澎湃多 `cloud_devices.py`、`ui_bridge.py`、`qr_directory_probe.py`、`installation_identity.py`、
  `retire_installation.py`、`media_http_server.py`、`media_thumbnail.py`（都属于云端/UI 层）。
- `lyra_advertising.py`、`mdns_advertiser.py`、`runtime_entry.py`：**逐字节相同**。
- `native_udp_server.py` 的 CLI 参数集合完全相同（--identity/--host/--port/--storage-config/--account-storage/
  --network-file/--settings-file/--listen-hosts/--events/--duration）。
- DFS RPC 方法：我们是**超集**（我们 17 个，澎湃 7 个，澎湃无我们缺的方法）。
- 广播报文对比：两者 AppData 结构一致；差异仅 `field(0x0a)`=kcp_port（49522/49523，版本不同）
  与 `field(0x23)`=扩展 state_version（LE16，随 discovery-version 递增），**不是语义差异**。

→ 结论：协议栈代码层面等价，差异只能在运行时行为。
   待确认：DFS 通道的 `distributedfile.init` 是否被手机调用（我们日志长期 `initialized=false`）。

## 08:10 收工状态（用户上班，今晚继续）
- 已恢复用户可用状态：**澎湃备份运行中**（其 runtime 占用 49522），我们的实验实例已停。
- 自研栈代码改动（均未部署，只在源码树 FnDepot/hyper）：
  - `app/lyra-protocol/logical_control.py`：允许对端 auth key index 轮换（原实现直接判协议错误）
  - `app/lyra-protocol/native_udp_server.py`：ValueError 时记录有界 traceback
  - `app/lyra-protocol/dfs_rpc_service.py` + `dfs_runtime.py`：记录手机调用的 RPC 方法名
  - `app/server/miconnect_publish.py`：新增（云端登记，--full 为 17 字段帧，默认 13 字段）
  - `app/server/console.py`：登录成功后自动发布（publish_miconnect_storage）
  - `tools/lyra-kcp.sh`：补 `--storage-config`/`--account-storage`（不带时 DFS 直接不可用）

## 今晚续做（一条命令即可复现）
```bash
cd /vol2/1000/workspace/FnDepot/hyper
sudo appcenter-cli stop pengpai.yueqihe                      # 先停，避免抢云端记录
sudo env TRIM_APPDEST=$PWD/app TRIM_PKGVAR=/vol2/@appdata/mike-hyper \
     LYRA_KCP_PORT=49522 bash tools/lyra-kcp.sh start        # 从源码树跑，补丁才生效
sudo /usr/bin/python3 app/server/miconnect_publish.py --full --kcp-port 49522 --verify
# 然后手机打开文件管理器，看 lyra-kcp.log 里 dfs_rpc_processed 的 method 字段
```
判定口径：手机是否调用 `distributedfile.init`（调了却失败 = 我们的应答有问题；压根不调 = 被手机系统服务拦住）。

---

# 2026-12-23 审核驳回记录（原文见 skill `fnos-app-audit` → references/rejections.md）

## 澎湃互联 1.2.0-5 · rejected（rev_81dd08871a51e710，12-23 02:37 提交）
审核原文：应用中心停止显示成功后，音箱推流子进程仍运行并监听 0.0.0.0:8099（TCP），两次启停均复现。

已定位根因（未动手改）：
- `app/server/console.py` 起推流子进程时用 `start_new_session=True`（= setsid），pid 写在
  `/vol2/@appdata/mike-hyper/music/stream.pid`（`SPEAKER_PIDFILE`）。
- `cmd/main` 的 `stop_all()` **完全没管 speaker**：只停 miplay_core / console / mike-hyper-core / lyra，
  推流进程脱离进程组后无人回收 → 8099 一直监听。
- 现场核对：`stream.pid`=3250570，`mh-speaker serve 8099` 仍在 `0.0.0.0:8099` 监听，且有个
  `bash -c ... setsid ...` 的父壳（3250569，旧启动方式留下的），只按 pid 杀会漏。

修法（待做）：
1. `cmd/main` 新增 `stop_speaker()`：读 `$VAR_DIR/music/stream.pid` → `kill -TERM -<pid>`（整组）
   → 兜底 `pkill -f 'mh-speaker serve'`（覆盖旧 bash 壳）→ 轮询 `ss -tln | grep :8099` 直到释放，超时 `kill -KILL`；
2. `stop_all()` 里**先**停 speaker 再停 console（否则 console 退出前可能再拉起）；
3. 停止完成后校验 8099 已释放，未释放则报错退出（让审核员看到"停不干净"变成可见失败）。

## 待办 Vikunja 2.9.1-1 · rejected（rev_ed94b66181821deb，12-23 09:43 提交）
1. x86 + ARM 两份 manifest 的 `os_min_version` 0.9.27 → **≥ 1.1.3100**（用了统一网关）
2. 3456 端口默认只听 `127.0.0.1`，并把 `service.interface` 接进安装向导开关（默认关公网/IPv6）
自查脚本：`~/.dsh/skills/fnos-app-audit/scripts/precheck_fpk.sh`（当前两个包都会报 os_min_version 不达标）

## 文件管理（未完成，先记录不动）
- 现状：`fileshare` 页有「授权目录 + 广播开关 + 云端注册管理」，上架包曾摘除导航
- 用户 12-23 明确：这块没搞完，先记录，精力放在澎湃互联其他部分
- 待补：具体缺口等用户给方向后再列

## 2026-12-23 18:5x A1 已修并实测
改动：`cmd/main` 新增 `stop_speaker()`（pidfile 整组 kill → `pkill -f mh-speaker` 兜底 → 轮询端口 → 超时 KILL），
`stop_all()` 里**先**停 speaker；停止后端口未释放则 `stopped WITH ERROR` 并 `exit 1`。
同步到 `/vol2/@appcenter/mike-hyper/cmd/main` 与 `/var/apps/mike-hyper/cmd/main`（两份副本）。

实测（三停两启 + 一次负向）：
- 手动 stop → 8099 释放、无 mh-speaker 残留 ✅
- start → 8099 重新监听（新 pid）✅
- 再 stop → 再次释放 ✅
- `appcenter-cli stop mike-hyper`（真实停止路径）→ 日志 `speaker stopped (port 8099 released)` ✅
- 负向：用 dummy 占住 8099 再 stop → `WARN` + `ERROR` + `stopped WITH ERROR`，rc=1 ✅

## ⚠ 踩坑：手动起 console 会丢 TRIM_API_TOKEN
用 `cmd/main start`（自己拼 env）起的 console **没有** `TRIM_API_TOKEN`，
`/api/fileshare/info` 变成 `available:false, reason:"TRIM_API_TOKEN 未注入"` → 文件管理页看不到授权目录。
必须用 `sudo appcenter-cli stop mike-hyper && sudo appcenter-cli start mike-hyper`，
重启后 `/api/fileshare/info` 应为 `available:true, folders:["/vol2/1000/download"]`。

## 2026-12-23 20:0x 备份后端迁移（设备在线/离线）
手机文件管理器发现那条先放下（记录见 filemanager-decomp/NOTES.md），改为把备份后端对接过来。

**新数据源（本应用自己的，不再依赖澎湃备份目录权限）**
| 用途 | 路径 | 说明 |
|---|---|---|
| 在线/离线 | `$VAR_DIR/connection-status.json` | 本应用 lyra 栈（native_udp_server.py）每次连上手机就写，schema 与澎湃备份**完全一致**：`state/authenticated/devices[{id,name,model,marketName,osVersion,lastSeen,authenticated}]/transferPeers` |
| 设置/历史 | `$VAR_DIR/backup-state.json` | 从澎湃备份 `application.json` 一次性迁移（settings/receiverEnabled/roots/devices/records），之后由本应用维护 |

**判定规则**：`lastSeen` 在 `BACKUP_ONLINE_WINDOW`（默认 300s）内 **且** `authenticated=true` 才算在线；
持久化的 `online` 字段一律按新鲜度重算（否则设备断开后页面一直显示在线）。

**自动落历史**：`backup_info.remember_devices()`（30s 节流）把在线设备合并进 `backup-state.json` 的 devices[]，
写回 `id/name/model/marketName/osVersion/lastSeen/online` —— 与澎湃备份的做法一致，这样断开后仍能显示「离线 · 最近时间」。
踩过的坑：第一版忘了写 `id`，导致下次读不回来、离线设备直接消失。

**实测**：`/api/backup/info` → `available=True state=True ret=3 recv=True`；
Redmi K60 Pro / Xiaomi Pad 6S Pro 两台都 `online=true` 且带 `last_seen`；页面抽屉显示「● 在线」。

## 2026-12-23 20:3x 回收站功能（迁移澎湃备份）
备份页原来是**只读**的（只有 info/device/batch 三个 GET，一个刷新按钮），所以「回收站」根本没迁，连删除都没有。

**新实现（与澎湃备份同名同结构）**
- 落盘：`<设备目录>/.guicang-trash/<时间戳>__<批次>/payload` + `trash.json`（batch_id/deleted_at/size/files/source）
- 后端（backup_info.py）：`list_trash()` / `trash_batch()` / `restore_trash()` / `purge_trash()` / `auto_purge_trash(days=7)`
- 接口：`GET /api/backup/trash`、`POST /api/backup/trash {name,batch}`、`POST /api/backup/restore {name,trash_id}`、`POST /api/backup/purge {name,trash_id}`
- 前端：抽屉里「移入回收站」按钮（对当前选中批次）+ 备份页底部「回收站」面板（恢复 / 彻底删除），缓存号 `?v=20261223t`
- 保留期：`TRASH_KEEP_DAYS=7`，`auto_purge_trash()` 供后续定时调用

**实测（假批次 99991231_000000 / 99991231_120000 全流程）**：移入 → 列表显示（含大小/文件数/时间）→ 恢复回 `.AllBackup` → 再移入 → 彻底删除，四步全绿；截图 `bkp-trash.png`。

坑：新函数里写了 `_backup_base()`，真实函数名是 `_find_backup_root()` → 接口 500（Empty reply）。已改。

## 2026-12-23 21:0x 备份后端「全迁」剩余四项
| 项 | 实现 | 实测 |
|---|---|---|
| 自动清理（保留份数） | `enforce_retention()`：每设备只留最新 N 份，多的移入回收站；`POST /api/backup/cleanup` + 备份页「立即清理」 | `removed=0 keep=3`（各设备批次数未超限） |
| 回收站过期清理 | `auto_purge_trash(days=7)`，维护线程每 120s 跑一次 | 空回收站 count=0 |
| 批次校验徽标 | `verify_batch()` 逐文件 stat+可读性，结果写 `backup-state.json` 的 `records[]`；批次行显示「✓ 已校验 / ⚠ 校验异常」；`GET /api/backup/records` | K60 批次：`ok=True files=29 size=1.8GB bad=0` |
| 操作日志 | `op_log()` 记 trash/restore/purge/retention/cleanup/verify/schedule，`opLog` 保留 200 条；`GET /api/backup/log` + 备份页「操作日志」 | 页面已显示 restore/trash/verify 记录 |
| 定时备份 | `schedule_status()` + `run_scheduled()`：到点做本地维护（清理+回收站过期+校验）并记录；`POST /api/backup/schedule {force:true}` 可立即跑 | `enabled=false` 时返回 skipped |

**限制（已写进接口 note）**：真正的「发起手机备份」需要手机端主动上报/提供 RPC，我们这边只有 `distributedfile.init` 一个 DFS 方法，没有 backup-trigger；所以到点只做本地维护并记录，UI 上明示。

维护线程：`console.main()` 里 `_maintenance_loop` daemon，每 120s 调 `run_scheduled()` + `auto_purge_trash()`。

⚠ 测试事故：UI 联调时「移入回收站」按钮作用在**当前选中批次**，误把 Pad 的真实批次 `20261214_193750` 移入回收站，随即恢复；已核对两台设备批次都在（K60 `20261214_183230`、Pad `20261214_193750`），回收站 count=0。

## 2026-12-23 21:1x 跨设备恢复开关（迁移 restoreViewSource / restoreDevice）
- 设置项：`settings.crossDeviceRestore`（默认 false），`GET/POST /api/backup/settings` 读写，白名单字段：crossDeviceRestore/retention/autoCleanup/autoVerify/scheduleEnabled/scheduleTime/displayName
- 开关关闭时：`GET /api/backup/restore-sources` 直接拒绝（"跨设备恢复未开启"）
- 开关打开时：列出**其它设备**的批次；`POST /api/backup/restore-cross {target,source,batch}` 用 `shutil.copytree` 复制到目标设备 `.AllBackup/`（复制不搬移，源数据保留；目标已存在同批次则拒绝）
- UI：备份页「跨设备恢复」面板 + 开关按钮（已开启/已关闭）；设备抽屉里出现「从其它设备恢复」列表 + 每行「恢复到本机」
- 实测：假批次 99991231_210000 从 Pad 复制到 K60 → `{"ok":true,"size_human":"6 B","files":1}`，随后清理；两台真实批次完好（K60 20261214_183230 / Pad 20261214_193750）

## 2026-12-23 21:3x 重要：授权目录投影的软链会打断 DFS（恢复/文件管理器全空）
`console.py:_relink_projection()` 在设备目录下建 `download -> /vol2/1000/download`，
备份与我们的 `managed_storage` 都会判定 `Storage_symlink_escape` → 手机端「恢复」列表空、文件管理器看不到本机。
删除软链后立刻恢复（用户实测）。⚠ 该函数在启动与授权变更时都会重建，需改实现（bind mount）或停用。

## 更正：投影软链本身没问题，前提是 smb.conf 的 wide links/follow symlinks
`_relink_projection()` 建 `<设备>/download -> 授权目录` 是补丁既定做法（`patches/pengpai-backup/lib/link-share.sh`）。
关键配套：备份自己的 smb.conf 要 `wide links = yes` + `follow symlinks = yes`（guicang 启动会重写，补丁带守护）。
我们的 `lyra-samba/smb.conf` 已含这两项。仍存在 Python 层 `resolved != target` → `Storage symlink escape` 检查，
手机访问软链路径时会 500；后续要么放宽该检查（仅对 root 内软链放行），要么投影改用真实目录。

## 2026-12-23 21:5x 为「卸载澎湃备份」做的搬迁（第 1 批）
1. **软链逃逸检查放宽（安全版）**：`lyra-protocol/managed_storage.py` 新增 `authorized_roots()`
   （只认 `TRIM_DATA_ACCESSIBLE_PATHS` 注入的、真实存在的目录），`_storage_path()` 的逃逸判定改为：
   解析后仍在 root 内 → 放行；否则仅当落在授权目录内才放行，其余仍抛 `Storage symlink escape`。
2. **smb.conf 守护**：`console.py` 新增 `smb_guard()`，启动时与 `/api/fileshare/info` 都检查
   `wide links` / `follow symlinks`；自己的 `lyra-samba/smb.conf` 可自动补，系统配置（root 属主）只告警。
   实测 `smb_guard.ok=True`。
3. 待办（搬迁第 2 批）：备份**接收**链路（备份的 `backup.reception` 在 Go 侧，我们只有读取/校验）、
   云端 installation identity 对齐、以及「停备份 → 手机跑一次备份」的接管验证。

## 2026-12-23 22:0x 搬迁第 2 批：补齐协议模块 + 备份路径解耦
**补齐（从备份 protocol 复制并验证导入）**
`installation_identity.py`、`retire_installation.py`、`cloud_devices.py`、`qr_directory_probe.py`、
`diagnostic_fields.json`、`ui_bridge.py`（前两者依赖 ui_bridge 的 preflight/verify_account）。
六个模块在本仓库 `PYTHONPATH=.` 下全部 import OK。

**备份路径不再强制 PengpaiBackup**
- `backup_info._backup_root_candidates()`：候选顺序 = `settings.path` → `TRIM_DATA_ACCESSIBLE_PATHS`（系统授权目录）→ 历史默认；
- `_find_backup_root()` 认 4 种层级：`<root>/<账号>/backups/guicang-devices`、`<root>/backups/guicang-devices`、
  `<root>/guicang-devices`、`<root>/<账号>/backups/.guicang-devices`（旧布局只读兼容）；**全程只读，不建目录**。
- `tools/lyra-storage-init.py`：`--local-root` 不存在默认报错（不再 mkdir parents），新增 `--create` 与 `--from-authorized`。
- 实测：备份页仍显示 2 台设备 5.4 GB；不存在的 root 报错且目录未被创建。

## 2026-12-23 21:5x 备份接收会话（复刻 backup.reception）
新模块 `app/server/backup_reception.py`，纯读磁盘证据推状态机：
- 批次目录无 `end` → `receiving`；有 `end` 且实际字节 ≥ descript.xml `<size>` 的 98% → `completed`；否则 `partial`；无 end 且 15 分钟无写入 → `failed`
- 解析 `descript.xml`：`deviceName/deviceId/nasBackupTime/size`、`<bakFile>` 计数
- 结果写 `backup-state.json` 的 `receptions[]`（保留 60 条），完成态自动补一次 `verify_batch()`（进 `records[]`）
- 接口：`GET /api/backup/reception`、`POST /api/backup/reception`（强制扫描）；维护线程每 120s 跑 `scan()`
- UI：备份页「接收状态」块（设备/批次/大小/文件数/阶段，接收中显示百分比与最近写入秒数）
实测：两台设备的历史批次均判 `completed`（Pad 3.7GB/20 文件、K60 1.8GB/27 文件，`end` 存在、声明 20/381）。

## 2026-12-23 22:1x 停备份后的两个症状与根因
1. **文件授权点击失败**：`pickAndAuthorizeSharedDir()` 走飞牛桌面的 trim 桥（`trim-sdk.js` / `TrimApp`），
   在浏览器或 13080 网关里打开时 `isStandaloneWeb=true` → 抛「请从飞牛桌面打开澎湃互联后再选择接收目录」。
   兜底：页面里可手填绝对路径 + 保存（`saveBackupRoot`）。
2. **卸载备份后文件服务/工作台状态会消失**：系统 SMB 共享 `/etc/samba/users/893.share.conf` 里
   `valid users = force user = pengpai.yueqihe`（uid 893），备份目录也属 `pengpai.yueqihe`。
   卸载备份 → 该用户消失 → 共享失效、工作台无文件服务状态。
   搬迁要做（需 root）：目录 `chown -R mike-hyper:AppUsers`；共享改 `valid users/force user = mike-hyper`；
   `lyra-storage.json` 的 user/password 用 mike-hyper 的 smbpasswd 重设。
3. 存储被拒的排障口子：`dfs_runtime._log_storage_error()` 写 `MH_STORAGE_ERROR_LOG`（默认 /tmp/mh-storage-error.log）。

## 2026-12-23 22:2x 接管后真实故障：identity 目录名不一致
`discovery_version.advance_discovery_version(root)` 写死 `<root>/identity/discovery-version.json`，
本应用身份目录是 `<appdata>/lyra-identity` → 存储发布阶段抛
`FileNotFoundError: .../identity/discovery-version.lock` → 手机收到 `dfs_configuration_rejected`。
（备份在跑时我们从未发布过存储，所以这个 bug 一直没暴露。）
修法：`_identity_dir()` 依次探测 `<root>/identity`、`root` 自身。

## 2026-12-23 22:2x SMB 共享从备份移交到本应用（为卸载备份做准备）
- 目录属主：`chown -R mike-hyper:AppUsers`，权限 770
- 新建 `/etc/samba/users/887.share.conf`（mike-hyper uid=887）：共享名 `XiaomiStorage`，
  `valid users/force user = mike-hyper`，其余 vfs/recycle/veto 与原来一致
- 备份那份同名共享改名 `[XiaomiStorage-legacy]` + `available = no`（文件 893.share.conf 保留，可回滚）
- `smbpasswd -a mike-hyper` 建 samba 账号；`lyra-storage.json` 的 user/password 换成 mike-hyper
- 实测：`smbclient -U mike-hyper` 能列 `guicang-devices`；应用重启后存储零报错、手机 connected
- 回滚点：`893.share.conf.bak_20261223_handover`、`lyra-storage.json.bak_20261223_handover`

## 2026-12-23 22:2x 接管后手机看不到本机的真凶（自己埋的）
`dfs_rpc_service.handle_json` 里调试用的 `self.last_params = params` 写在了
`params = message.get('params')` **之前** → 每个带 method 的 RPC 抛 `UnboundLocalError`
→ `dfs_data_endpoint._handle_packet` 捕获后 `_stop()` → 手机侧表现为文件管理器看不到本机、
备份 app 无记录（同时事件里只有 `data_packet_handler_error`，看不到原因）。
修：调整赋值顺序；并把数据通道异常落盘（`MH_DFS_ERROR_LOG`，默认 `/tmp/mh-dfs-error.log`）。

## 2026-12-23 23:0x 手机「看不到目录 / 备份没读写权限」的两个真因
1. **共享只对 mike-hyper 生效**：fnOS 的 `smbd` 按 `include = /etc/samba/users/%Y.share.conf` 加载，
   `%Y` 是连接账号的 uid。原来只有 `887.share.conf`（mike-hyper）定义了 XiaomiStorage，
   手机若沿用缓存凭据（`pengpai.yueqihe`, uid 893）→ 该账号下没有这个共享 → `NT_STATUS_BAD_NETWORK_NAME`
   → 手机侧表现为"没有读写权限"。
   修：`887.share.conf` 与 `893.share.conf` 都定义同名共享，`valid users = pengpai.yueqihe mike-hyper`，
   `force user = mike-hyper`（落盘属主仍是本应用），path 均指向新根 `/vol2/1000/Hyper`。
2. **新目录缺 ACL**：旧备份目录有 `user:mike-hyper:rwx` + default ACL，新目录只有基础 mode。
   已 `setfacl -R -m u:mike-hyper:rwx -m g::rwx -m o::---` 加默认 ACL 补齐。

## 2026-12-23 23:2x 与澎湃备份核对出的结构性错误（手机看不到目录的真因）
对照备份自己的 `state/samba/smb.conf` 才看清它的层级约定：
- 共享根（SMB path）= 账号目录，例如 `…/小米账号-3853-bc378280`
- `localRoot` = 共享根下的 `backups`，**目录名固定为 backups**
- DFS 广告路径 = `/XiaomiStorage/backups` → 手机在共享内解析 `backups` → 命中 `共享根/backups` ✅

我们之前把共享根和 localRoot 都设成 `/vol2/1000/Hyper`，于是 DFS 广告 `/XiaomiStorage/Hyper`，
手机在共享内解析 `Hyper` → `/vol2/1000/Hyper/Hyper`（不存在）→ 空目录 + "没有读写权限"。
修：共享根 `/vol2/1000/Hyper`，localRoot `/vol2/1000/Hyper/backups`（名字 backups），设备目录在其下。
实测：共享根 → `backups`；`backups/` → `guicang-devices`；DFS 广告 `/XiaomiStorage/backups`。

## 2026-12-26 多用户改造：设备级功能分权 + 文件/备份按 fnOS 用户隔离

### 权限模型
- **设备级功能（妙播/互传）只有一套**：一台 NAS 一副声卡、一个广播名，按人拆在物理上不成立。
  所以做法是「共用 + 分权」：所有人能收发文件，**设置只有管理员能改**。
- 身份只认网关注入的 `X-Trim-Userid / X-Trim-Username / X-Trim-Isadmin`，不信客户端自报。
  直连 18081 / app.sock 没有这些头 → 视作本机运维通道（保持原有行为）。

### 为什么不是「应用自己写 Samba 配置」
`config/privilege` 的 `run-as=root` 会让应用**不能上架**（官方原文：配置 run-as=root 的应用不能上架），
所以应用**只读** `/etc/samba/users/<uid>.share.conf`（644 可读，不需要 root），由管理员执行一次系统指令。
应用生成指令、管理员粘贴 —— 这是保住上架资格的关键，不要改成应用去写。

### fnOS 天生按用户分共享
```
/etc/samba/smb.conf:47  include = /etc/samba/users/%Y.share.conf   ← %Y = 连接账号的 uid
```
所以每个 fnOS 用户有自己的 `<uid>.share.conf` 时，SMB 层就天然隔离。SMB 密码走 `passdb = tdbsam`，
跟系统登录密码是两套（`smbpasswd -a` 独立设）。

### 映射表（`<VAR_DIR>/users-map.json`，0600）
- 小米账号 ↔ fnOS 用户 ↔ 数据根 ↔ SMB 凭据，**应用自己维护，不预设**。
- 首次登录自动绑定；同账号放行；**换账号拒绝**（提示管理员先解绑）。
- 凭据只搬运不下发到前端：`/api/whoami` 只回 `smbReady` 布尔值，绝不回显 password。

### 目录去掉小米账号那一级
`accountFolder: ""` 就是正确形态（`managed_storage` 里 folder 为空 → `root = 容器`，
`devices_root = root/'device'`），DFS 虚拟根仍是 `/XiaomiStorage/backups`，**手机侧路径不变**。
实测迁移：`/vol2/1000/hyper/小米账号-3853-bc378280/device` → `/vol2/1000/hyper/device`（5.5G，同卷 rename 秒级）。
`小米账号-1002-938b7661` 未动（空目录，副账号保留）。

### 系统侧一次性动作（管理员做，应用不碰）
`mike(uid 1000)` 的 `1000.share.conf` 原来只有 `[backup]`，没有 `[XiaomiStorage]`
→ 这就是"所有手机只能用 mike-hyper 凭据"的根因。已追加与 887 一致的完整段
（`valid users = mike`、`force user = mike-hyper`，vfs/recycle/veto 齐全），备份 `1000.share.conf.bak_20261226_mh`。
### ⚠️ 上面那句已被实测推翻（2026-12-26 11:17）：手工段**会被系统冲掉**

```
systemctl restart share_service
  重启前：[hyper]=1  [XiaomiStorage]=1
  重启后：[hyper]=1  [XiaomiStorage]=0     ← 手工段被抹掉
```
`share_service` 每次启动都 `Rebuild all shares for user <uid>`，按**它自己的共享列表**
整份重写 `<uid>.share.conf`。不在列表里的段一律消失。所以「管理员 sudo tee 一次」
这条路**不成立**：用户改一次 fnOS 共享设置，手机立刻连不上。

### 正解：改用系统本来就在维护的 `[hyper]` 共享（11:20 已落地并验证）

重建后系统自己生成了这一段（**系统格式**，带快照）：

```ini
[hyper]
	path = /vol2/1000/hyper
	browseable = yes / available = yes / writeable = yes
	vfs objects = full_audit shadow_copy2 trim
	shadow:format = UTC%z-%Y.%m.%d-%H.%M.%S
	shadow:snapdir = /vol2/@snapshot/1000
	veto files = /._*/.DS_Store/.@#local/
```

它是 fnOS「共享设置」里的既有共享（`Rebuild user sharing shares for 1000 on vol0
done, count: 2` = backup + hyper）。**系统维护、重启保留、重装不丢**。

关键差异（也是它比手工段更对的地方）：

| | 手工 `[XiaomiStorage]` | 系统 `[hyper]` |
|---|---|---|
| 身份 | `force user = mike-hyper`，所有文件都成应用账号的 | 无 force，**就是连接账号本身** |
| 实测写入属主 | `mike-hyper` | **`mike`**（正确的用户身份） |
| 系统重建 | 被抹掉 | 保留 |
| 维护方 | 手工 sudo | fnOS `share_service` |

应用侧改动（已完成，工作区未提交）：
- `users_map.HYPER_SHARE`：`XiaomiStorage` → **`hyper`**
- `console.sync_storage_to_identity()`：`want_share` **强制** `HYPER_SHARE`，
  不再继承映射表里的历史值（老值 `XiaomiStorage` 会被写回 `lyra-storage.json`，已踩过）
- `users_map.set_storage/set_smb`：share 固定 `HYPER_SHARE`，不从 `cur` 继承
- `managed_storage.py`：校验从写死 `== 'XiaomiStorage'` 改成 `in ('hyper','XiaomiStorage')`
- `app.js`：列表状态改「未配共享（fnOS 共享设置里没开 hyper）」

实测（重启 `share_service` 之后再测一遍，证明持久）：
```
ManagedStorage 初始化 ✅   share=hyper  dfs_root=/hyper  手机路径=/hyper/device
web=1 hc=1   备份 available=True 2 台 5.4GB
/api/my-smb?verify=1 → verified=True  share=hyper  user=mike
smbclient //127.0.0.1/hyper -p 1445 -U mike → 能列 device/
```

### ✅ 正解（2026-12-26 11:30 实测）：段放 `smb.custom.conf`，共享名保持 `XiaomiStorage`

`/etc/samba/smb.conf` 的 include 顺序：
```
46:  include = /etc/samba/smb.custom.conf        ← 先
47:  include = /etc/samba/users/%Y.share.conf    ← 后
48:  include = /etc/samba/users/%Y.timas.conf
```
samba 同名 section **取第一个**，所以 `smb.custom.conf` 里的段优先；而且
**share_service 不会删它**（实测：往 custom.conf 追加 `[MHProbeDoNotUse]` →
`systemctl restart share_service` → 段仍在，只有 `[global]` 被重写、md5 变）。

所以把 `[XiaomiStorage]` 放进 `/etc/samba/smb.custom.conf`：
- 手机端共享名仍是 `XiaomiStorage`（不用改手机）
- 系统重建不会抹掉（重启 share_service 后 `verified: True` 仍成立）
- `<uid>.share.conf` 里不用再手工补段

配套：`users_map.smb_shares(uid)` 改成**同时读 custom.conf + <uid>.share.conf**，
同名以 custom.conf 为准（与 include 顺序一致），并跳过 `[global]`。

### 🔑 同一共享名按用户分流：`%U` 在 path 里生效（已实测）

```ini
[MHProbe]
	path = /vol2/1000/hyper/probe/%U
```
用 `mike` 连 `//127.0.0.1/MHProbe` → 直接落在 `/vol2/1000/hyper/probe/mike/`，
列出的就是该目录下的 `who.txt`。**一个 section 就能让不同用户看到不同目录。**

落地形态（要按用户隔离时）：
```ini
[XiaomiStorage]
	path = /vol2/1000/hyper/%U        ← %U = SMB 连接账号名
	force user = mike-hyper           ← 文件属主统一，避免跨用户权限问题
```
- 手机端只认 `XiaomiStorage`，DFS 路径都是 `/XiaomiStorage/device`
- 底层分别落 `/vol2/1000/hyper/mike/device`、`/vol2/1000/hyper/<其他用户>/device`
- 前提：DFS 下发给每台手机的 SMB 凭据必须是**各自的账号**
  （`users-map.json` 每个 uid 一条 `smb.user`，多账号各跑独立 `native_udp_server` 实例）
- 目录由应用创建（`force user=mike-hyper`，应用有写权），无需 root

注意：`%U` 取的是 **SMB 连接账号**，不是 fnOS 登录用户。如果所有手机都用同一个
SMB 账号连（当前 `lyra-storage.json` 里 user 是全局单值），`%U` 就恒定，
隔离不会发生。要做真隔离必须先让每个 fnOS 用户有自己的 SMB 凭据。

### 🎯 最终方案（2026-12-26 11:41 落地并实测）：`smb.custom.conf` + `path = /vol2/%Y/hyper`

用户定的三条硬约束（别再改）：
1. **共享名必须 `XiaomiStorage`** —— 手机端只认这个名字
2. **路径按 fnOS 用户 id 自动生成**（`/vol2/1000`、`/vol2/1001` 这种），不许管理员手填
3. **每个用户要有自己的 SMB 账号**

实现（`/etc/samba/smb.custom.conf`）：
```ini
[XiaomiStorage]
	path = /vol2/%Y/hyper
	force user = mike-hyper
	...
```

关键点：**`%Y` = 连接账号的 uid**，是 fnOS 给 samba 打的扩展，和 `include = /etc/samba/users/%Y.share.conf` 里同一个变量。
实测 `path = /vol2/%Y/probe` + `mike` 连接 → 直接落在 `/vol2/1000/probe/`。所以一个 section
就能让每个 fnOS 用户自动落到自己的 `/vol<卷>/<uid>/hyper`，**路径零手配**。

为什么放 `smb.custom.conf` 而不是 `<uid>.share.conf`：

| | `<uid>.share.conf` | `smb.custom.conf` |
|---|---|---|
| 系统重建 | 整份重写，手工段必被抹（实测 1→0） | 自定义 section 保留（实测） |
| 与 samba 的优先级 | 后 include，同名被覆盖 | 先 include，同名胜出 |

`mike(uid 1000)` 实测：`verified: True`，`path` 显示 `/vol2/1000/hyper`，
能看到 `device/`、写入成功，**数据零迁移**（因为它的数据本来就在 `/vol2/1000/hyper`）。

### 这个方案还剩 3 个真缺口（审计结论，2026-12-26）

1. **卷号写死 `/vol2`**。fnOS 的用户目录是 `/vol<存储空间号>/<uid>`，同一 uid 在 vol1/vol2 都可能有目录
   （本机 `/vol1/1000` 是空的、`/vol2/1000` 有数据）。数据若在 vol1，`path = /vol2/%Y/hyper` 就指错。
   缓解：应用检测 `localRoot` 的卷，与 custom.conf 的 path 比对不一致就告警。
2. **新用户的 `<uid>/hyper` 目录没人创建**。应用是 uid 887，写不了 `/vol2/1001`（属主 1001）。
   fnOS 建用户只建 `/vol<卷>/<uid>` 本身，不会建 `hyper` 子目录 → 该用户 SMB 连不上（目录不存在）。
   可行解：管理员建一次；或走 fnOS「共享文件夹」让系统建目录并配 ACL；或安装时用 root 预建。
3. **`custom.conf` 仍需手工写一次**。应用写不了 `/etc/samba/smb.custom.conf`（root 644）。
   换台机器要重做。这是当前唯一无法自动化的步骤（除非安装阶段提权）。

另外注意：**隔离只在「路径层」成立**，因为 `force user = mike-hyper` 让所有文件属主统一是应用账号。
要让文件属主也变成真实用户，得去掉 `force user` 并解决目录 ACL —— 那是另一件事。

### 🏁 最终架构（2026-12-26 11:55 落地）：安装回调写一次，之后应用自己维护

用户的三条硬约束不变（共享名 `XiaomiStorage` / 路径按 uid 自动 / 每用户自己的 SMB 账号），
实现方式从「手工 tee」升级成「安装时写一次」：

```
cmd/install_callback (root)  ──┐
cmd/config_callback  (root)  ──┤ 调 smb_setup()
                               │   ① /etc/samba/smb.custom.conf 里只写一行
                               │      include = /vol2/@appdata/mike-hyper/smb-xiaomi.conf
                               │      （幂等：已存在就不再追加）
                               │   ② 写 smb-xiaomi.conf（属主 mike-hyper 600，应用自己也能改）
                               │   ③ smbcontrol smbd reload-config
                               ↓
                       smb-xiaomi.conf 里的 [XiaomiStorage] path = <模板>
```

**为什么两个回调都有 root**：`mike-woc` 的 `install_callback` 里有
`systemctl stop/disable`、`rm -f /etc/systemd/system/...`、`ip link del` —— 这些必须 root，
实证安装回调以 root 执行。`config_callback` 同样（fnOS「添加数据访问权限」回调）。

**path 模板怎么来**（不用人配、不用管卷号）：读 `lyra-storage.json` 的 `localRoot`，
把路径里「目录名 == 该目录属主 uid」的那一段换成 `%Y`：
```
/vol2/1000/hyper  →  /vol2 (属主 root, 不是数字) → /vol2
                  →  /vol2/1000 (属主 uid=1000 == 段名) → %Y
                  →  /vol2/1000/hyper (属主 887, 段名非数字) → /hyper
结果：/vol2/%Y/hyper
```
实测：`dataRoot=/vol2/1000/hyper template=/vol2/%Y/hyper`，`include` 幂等只有 1 行。

**为什么改路径必须由回调做**：`smbcontrol smbd reload-config` 和 `SIGHUP smbd` 都要求 root
（实测应用身份报 `Could not init messaging context, not root?`）。应用改了 include 文件
但 samba 不会自动重载（实测不 reload 就 `NT_STATUS_BAD_NETWORK_NAME`），所以 reload 放回调里。

**配套修的应用侧**：`users_map.smb_shares()` 现在会跟进 `include =` 链（深度 ≤3，防环），
因为段已经不在 custom.conf 本身了。`path` 显示时把 `%Y` 替换成查询的 uid，`pathRaw` 保留原始值。

### 👤 管理员「小米账号 ↔ fnOS 用户」绑定/解绑（2026-12-26 12:1x 落地）

界面上「用户管理 → 小米账号绑定」列出**扫过码的账号**（数据来自 `backup-accounts.json`），
未绑定的可以直接指定 fnOS 用户，已绑定的可以解绑。接口：

```
GET  /api/accounts-bind   仅管理员；返回 accounts（含 boundUid/boundUser/dataRoot/isCurrent）
                          + users（可选的 fnOS 用户）+ mapped（现有的按用户视图）
POST /api/accounts-bind   仅管理员；{accountKey, uid, username} 绑定
                          {accountKey, unbind:true, confirm:true} 解绑（不带 confirm 返回 400）
```

映射表新增三个函数（都在 `users_map.py`）：`bind_account()`（账号→用户方向，两边都查冲突）、
`unbind_account()`（按账号解绑，返回被解绑的 uid）、`account_bindings()`（账号→绑定信息）。

**可选 fnOS 用户的判据**：`/vol1`、`/vol2` 是 `d--------- root:root`（700），应用身份
**列不出目录**（实测 Permission denied），但 `/vol<N>/<uid>` 本身能 `stat`（`isdir` 为真）。
所以 `fnos_users()` 遍历 `/etc/passwd` 再逐个 `isdir`。这个判据顺带把应用账号排掉：
mike-hyper(887)、pengpai.yueqihe(893)、Harness(905)、wechat-on-cloud(919) 都没有
`/vol<N>/<uid>`，真实用户 mike(1000) 有 vol1+vol2、hd123(1002) 有 vol2。

实测：绑定副账号→hd123 成功；改绑已占用的用户被拒；账号已绑别人也被拒；
解绑不带 confirm 返回 `needConfirm`；带 confirm 解绑后回到「未绑定」，主账号链路不受影响。

### ⚠ 解绑为什么必须警告「备份数据要自己处理」

解绑只解除「账号 ↔ 用户」关系，**不删任何备份**。而备份数据的归属只由目录决定
（`<数据根>/device/` 或 `accountFolder` 那一层）。所以：

- 解绑后把账号绑到**另一个** fnOS 用户 → 那台会拿到另一个用户目录
- 或者同一个 fnOS 用户以后绑了**别的小米账号** → 新账号会继承旧数据目录里的备份

**备份包本身不带小米账号标识**：`descript.xml` 里只有 `deviceName / nasBackupTime /
deviceId / miuiVersion / size / packages`，没有 accountKey。所以「恢复时校验账号」
在当前布局下**无法做数据级校验**，只能靠目录归属。界面弹窗把这两条都写进去了，
并建议为恢复开启账号校验。

补充：跨设备恢复那条路径已经禁止跨账号了 —— `backup_info.restore_from_device()` 里有
`if os.path.dirname(src_dev) != os.path.dirname(dst_dev): 不允许跨账号恢复数据`。

### 🔒 侧边栏权限审计（2026-12-26 12:2x）：补 13 项前端 + 4 个后端 GET

**后端原本就是安全的**：`do_POST` 用白名单（`_POST_USER_ALLOWED` 只有 `/api/send`、
`/api/refresh`、`/api/ping`、`/api/backup/verify`、`/api/my-smb`），白名单之外的 POST
普通用户一律 403。实测 backup/settings、cleanup、purge、restore、settings/logging、
device-name、miplay/name、miplay/outputs、fileshare/revoke、config 全部被挡。

**漏的是 GET**（之前只拦了二维码/退出/日志下载/账号绑定）：

| 接口 | 问题 |
|---|---|
| `/api/logs` | **普通用户能读到 12KB 日志正文**（内部 API 调用 + 报错），已拦 |
| `/api/settings/logging` | 日志级别/保留天数设置，已拦 |
| `/api/backup/log` | 备份操作日志，已拦 |

保留给普通用户的只读接口：`/api/config`、`/api/backup/info`、`/api/backup/settings`
（备份页要显示保留策略）、`/api/miplay/outputs`、`/api/my-smb`、`/api/whoami`。

**前端补的 13 项**（`ADMIN_HIDE` 10 + `ADMIN_DISABLE` 3）：

| 类型 | 控件 |
|---|---|
| 隐藏（设置类下拉/危险操作/日志入口） | `accountScope` `familySelect` `deleteMode` `regMore` `bkpAccountSelect` `bkpTrashBatch` `viewLogs` `logsMore` `logLevel` `logKeep` |
| 只读（要显示当前值） | `receiveDir` `bkRootDir` `deviceName` |
| 动态按钮补 `admin-only` | `data-multi`（启用多账号）`data-rm`（删账号记录）`data-cross`（跨设备恢复） |

**动态渲染的按钮靠 `.admin-only` 类，不靠 `ADMIN_HIDE`**：CSS 里
`body[data-role="user"] .admin-only{display:none}`，所以新加的按钮只要带这个类就自动跟随。
实测（CDP 注入网关 header）：普通用户角色下动态造的 `admin-only` 按钮不可见、
`regPublish` 不可见、两个管理面板隐藏；管理员角色下全部可见；两侧页面 0 报错。

### 🧑‍🤝‍🧑 数据按 fnOS 用户隔离（2026-12-26 12:4x 落地）：管理员也只能看自己的

需求：文件互传 / 文件管理 / 备份设置及其数据，每个账号只能看自己的，**管理员不例外**；
选账号的控件注释掉；妙播只有 uid 1000 的管理员能设置，其他账号只看状态。

**做法：请求级数据范围（scope）**。`console.py` 每次请求开头
`backup_info.set_scope(self._scope_uid())`，scope 只认网关注入的 `X-Trim-Userid`；
直连 18081 没有头时用 `MH_DEFAULT_UID`（默认 1000，本机运维通道）。
`backup_info` 用 `threading.local()` 存，避免并发请求互相串。

| 函数 | 作用 |
|---|---|
| `user_volume(uid)` | 该用户所在存储空间：优先 vol2，否则第一个存在的 `/vol<N>/<uid>` |
| `user_container(uid)` | `/vol<N>/<uid>/hyper`（和 SMB 的 `path = /vol2/%Y/hyper` 同一布局，不用迁数据） |
| `user_receive_dir(uid)` | `/vol<N>/<uid>/download` |

`_container_dir()` / `_find_backup_root()` / `_resolve_device_dir()` / `_devdir_for()`
全部跟着 scope 走。实测每用户读到的数据：

| 接口 | uid 1000 | uid 1001 |
|---|---|---|
| `/api/received` | `/vol2/1000/download`，1 个文件 | `/vol1/1001/download`，0 |
| `/api/fileshare/info` | `['/vol2/1000/download']` | `[]` |
| `/api/backup/info` | `/vol2/1000/hyper`，2 台，5.4 GB | `/vol1/1001/hyper`，0 台 |
| `/api/backup/records` | 4 条 | 0 条 |
| `/api/backup/accounts` | 2 个账号 | 0 个 |
| `/api/backup/settings` | path=`/vol2/1000/hyper` | path=`/vol1/1001/hyper` |
| 别人的设备 `/api/backup/device?name=…` | ok=True，1 批 | `设备不存在或不属于当前账号` |

**跨用户管理视图只给本机所有者**：`_is_owner()` = `admin && uid == 1000`
（本机直连视作运维通道）。`/api/accounts-bind`、`/api/users-map` 的 GET/POST
对别的管理员一律 403 —— 否则 1001 的管理员能在「文件管理」页看到 mike、hd123
的共享路径和备份份数（实测确实泄露过，已修）。

**妙播只给所有者**：`/api/miplay/outputs`、`/api/miplay/sync-devices`、
`/api/miplay/name`、`/api/audio/device` 的 POST 走 `_is_owner()`；
前端 `familySelect` / `saveMiplayOutputs` 隐藏，`mixEnabled` 禁用并加
`.switch-line.owner-only`（提示「仅本机所有者可改」）。其他人照旧能看到状态
（`refreshMiplayOutputs` 仍可见）。

**注释掉的两个选账号控件**（HTML 注释保留，可回滚）：`#accountScope`（互传的可发现
范围）、`#bkpAccountSelect`（备份页的账号下拉）。`app.js` 里读 `#accountScope`
的地方改成防御式（`const scopeEl = $('#accountScope'); scope = scopeEl ? scopeEl.value : 'same'`）。

**修掉的两个坑**：
1. `_resolve_device_dir()` 只看账号目录，不看无账号层布局的 `<容器>/device`，
   导致每台设备的详情/批次都报「设备不存在」。现在把 flat 目录补进候选列表最前面。
2. `/api/fileshare/revoke` 接受任意绝对路径、不校验归属 —— 别的管理员能把 mike
   的共享目录撤掉。现在要求路径在本用户 `/vol<N>/<uid>/` 下。

**仍是设备级、不按用户分的**：保留份数、定时维护、跨设备恢复、删除模式、
广播名与开关、日志设置。这些都是全机一份配置；数据本身已按用户隔离。

**设备级配置仍是全机一份，写权限收紧到所有者（2026-12-26 12:5x，用户选 B 方案）**：
保留份数、定时维护、跨设备恢复、删除模式、广播名与开关、日志设置、备份根目录、
小米账号登录 —— 这些不按用户分，但**只有 uid 1000 的管理员能改**，其他管理员只看状态。

后端：`_OWNER_WRITE` 元组 + 一条门禁（`do_POST` 里管理员白名单之后）：

```python
if p in self._OWNER_WRITE and not self._is_owner():
    return 403 "这是设备级设置，仅本机所有者（uid 1000）的管理员可修改"
```

覆盖 19 个写接口：`/api/remote/{start,stop}`、`/api/backup/{settings,schedule,accounts}`、
`/api/device-name`、`/api/settings/{receive-dir,account-scope,backup-root,fs-broadcast,
remote-enabled,logging,delete-mode}`、`/api/cloud-registration`、`/api/account/{qr,logout}`、
`/api/{accounts-bind,users-map}`、`/api/audio/device`、`/api/miplay/{outputs,sync-devices,name}`。
实测 14 个写接口对 uid 1001 管理员全部 403，对 uid 1000 正常。

**数据类写操作仍按管理员放行**（只作用于自己的容器）：`/api/backup/{trash,restore,
restore-cross,cleanup,purge,verify}`、`/api/fileshare/revoke`（已加归属校验）。
`/api/backup/reception` 虽是 POST 但只是重扫状态，不进 owner 门禁。

前端三档：`body[data-role]` + `body[data-owner]`，
`OWNER_HIDE`（25 项，直接隐藏）与 `OWNER_DISABLE`（6 个开关，保留可见但禁用，
加 `.switch-line.owner-only` 提示「仅本机所有者可改」）。
实测：所有者 25 项全可见、6 开关全可用；别的管理员与普通用户 25 项全隐藏、6 开关全禁用；页面 0 报错。

**测过的一个空操作**：拿 `/api/fileshare/revoke` 打 `/vol1/1001/download` 返回 ok，
但底层 `trim.file.getSharedAccessibleFolders` 只有 `/vol2/1000/hyper` 和
`/vol2/1000/download` —— fnOS 的 del 对不存在的路径也返回成功，别被 `ok:true` 骗。

### 🎨 界面改造（2026-12-26 16:0x，按设计审计 P0+P1+P2 落地，未做深色模式）

审计结论见 `mh-audit/界面设计审计与改造方案.md`（9 维度打分 + 逐页清单）。
用户拍板「不重构、瘦身工具条、全干、深色模式先不做」。改动只碰 `web/index.html`、
`web/style.css`、`web/app.js` 三个文件，没有拆文件、没有引框架。

**P0 六项（功能性）**

| # | 改了什么 | 实测 |
|---|---|---|
| 1 | 移动端 sticky 失效：`.app` 的 `overflow-x:hidden` 让它变成滚动容器，sticky 子元素跟着内容滚走 | 390×844 滚 700px 后 header `top=0` |
| 2 | 备份页空状态矛盾：`loadAccountList()` 把 `bkFilterAccount` 设成 `items[0].folder`，平铺布局设备 `account_folder=''` → 筛成 0 | 设备区恒显示 2 张卡 |
| 3 | 删掉注释掉下拉后残留的「附近所有设备」说明 | 页面无该字样 |
| 4 | badge 编号与侧边栏顺序对齐（users 05→06、remote 06→05） | 01..07 单调递增 |
| 5 | 卡片窄按钮换行：全局 `button{white-space:nowrap}` + `.acc-unbind/.acc-bind/.dir-edit{flex:none;min-width:64px}` | 64×27 单行 |
| 6 | 非所有者不再请求 `/api/accounts-bind`、`/api/users-map`（`isOwner()` 前置返回） | 首屏 24→21 个请求 |

**P1 六项（结构）**

- **顶部横幅 → 55px 工具条**：标题 + 4 个可点击状态胶囊（`<a href="#page">`）+ 全局刷新。
  原来 150px 渐变横幅占首屏 1/6。
- **空状态升级**：新增 `emptyState({icon,text,sub,cta,href})`，7 处列表改成图标 + 人话 + 下一步。
- **原生 confirm → 应用内弹窗**：新增 `uiConfirm({title,body,ok,danger})`，10 处全部替换，
  支持 Esc / 点遮罩关闭；实测「立即清理」弹窗标题与取消正常。
- **文件管理页拆面板**：原来一个「文件服务设置」面板同时管授权目录 + 删除方式 + 一个保存按钮，
  现在拆成「授权目录」和「删除文件方式」两个面板。
- **骨架屏**：8 处加载占位换成 `.skel-list`（shimmer，`prefers-reduced-motion` 下关掉）。
- **轮询感知可见性**：`document.hidden` 时跳过 `loadStatus`/`pollTransfer`，回到前台立刻补一次。

**P2 三项（可选，深色模式没做）**

- 首次使用引导：互传页顶部 `#onboardPanel`，3 步（登录小米账号 / 授权目录 / 手机连上），
  全完成自动隐藏，可「不再提示」（`localStorage.mh-onboard-off`）。
- 可访问性：全局 `:focus-visible`、`prefers-reduced-motion`、`--muted` 提亮到 `#4b5563`（AA 以上）。
- 页面内导航：用户管理、备份信息加 sticky 子导航（`#subnav`），非所有者看不到跨用户那两项。

**踩到的两个坑**

1. 全局 `button{white-space:nowrap}` 会连带把 `.bkp-dev` / `.bkp-record` 这两个「button 当卡片用」
   的块挤成一行（实测 `white-space` 继承自 button）。已给这两个类加 `white-space:normal`。
2. `.subnav` 是 `<nav>`，被全局 `nav{flex-direction:column}` 顶成竖排一长条，
   必须显式写 `flex-direction:row`。

### 🔄 去掉「刷新」按钮 · 小米账号人人可登录 · 用户管理页对非管理员隐藏（2026-12-26 16:3x）

**① 刷新按钮 → 自动刷新调度器**

用户要求「不要刷新按钮，前端定时自动刷新」。删掉顶部的 `#refreshAll` 及其处理器，
改成一张任务表 + 1 秒一跳的调度器（`app.js` 里 `AUTO_REFRESH` / `autoRefreshTick`）：

| 任务 | 间隔 | 触发范围 |
|---|---|---|
| `pollTransfer` | 3s | 全局（传输进度） |
| `loadStatus` | 5s | 全局（顶部状态胶囊） |
| `loadDevices` / `loadReceived` | 5s | 仅互传页 |
| `loadFileShare` | 10s | 仅文件管理页 |
| `loadBackupInfo` | 10s | 仅备份信息页（**取代原来那个 20s 专用定时器**） |
| `loadAccount` | 10s | 仅设置页（小米账号状态） |
| `loadMySmb`（+`loadUsersMap` 仅所有者） | 20s | 仅用户管理页 |

为什么不是「真·每秒全刷」：`/api/status` 每次都要去问 HC 子服务，1 秒一次是纯浪费；
调度器 1 秒一跳、任务各自按间隔走，效果上就是「一直在自动更新」。

三个刹车条件（少一个都会打扰人）：
- `document.hidden` → 后台标签页完全不发请求；
- 当前页不是任务所属页 → 跳过；
- 焦点在 `INPUT/SELECT/TEXTAREA`，或确认弹窗 `.confirm-backdrop` 开着 → 跳过。

`visibilitychange` 回前台时把所有任务的时间戳清零，立刻补一轮。
实测（uid 1000，互传页静置）：12s 内 10 个请求（transfers 每 3s、status 每 5s）；
把焦点放进「接收目录」输入框后 9s 内 **0 个请求**，失焦后 7s 内恢复 9 个。
备份页实测 `/api/backup/info` + `/api/backup/schedule` 每 10s 一次。

**② 小米账号登录对普通用户开放**

原来 `accountLogin/accountLogout/cancelQr` 同时挂在 `ADMIN_HIDE` 和 `OWNER_HIDE` 上，
普通用户看不到、非所有者管理员也看不到。现在两处都移出：

- 后端 `_POST_USER_ALLOWED` 增加 `/api/account/qr`、`/api/account/logout`；
- 后端 `_OWNER_WRITE` 去掉这两个；GET 侧敏感拦截里也去掉 `account/qr*` 与 `logout`；
- 前端 `USER_POST_ALLOWED`（`api()` 的客户端闸）同样要加，否则请求根本发不出去。

⚠️ **语义**：小米账号登录是**全机一份**（`hyperconnect-continuity/session.json` 只有一个）。
谁登录，本机当前账号就切成谁的；各账号会话会留档（`backup-accounts.json`），可切回。
设置页说明文案已写明这点。`users_map.bind()` 仍然保证「一个 fnOS 用户只串一个小米账号」。

**③ 用户管理页对非管理员完全不可见**

`showPage()` 里加门禁（`name === 'users' && me.loaded && !me.admin` → 回落 transfer），
`applyPermissions()` 里把侧边栏 `.nav[data-page="users"]` 和 `#users` 一起 `hidden`。
实测普通用户：nav `display:none`、`#users display:none`、`location.hash='#users'` 后
当前页仍是 transfer；别的管理员（uid 1001 + admin）照旧能进。

**踩到的坑：前端 `api()` 白名单会静默吞掉 POST。**
`api()` 里有一道客户端闸：`me.loaded && !me.admin` 时，不在 `USER_POST_ALLOWED` 的写请求
直接 `return {ok:false,error:'仅管理员可执行此操作'}` —— **不发网络请求、不报错、只在 toast 里闪 4 秒**。
第一次测普通用户点「扫码登录」时页面毫无反应、Network 面板里连请求都没有，就是这里拦的。
顺带发现 `/api/my-smb`（普通用户填自己的 Samba 密码）也一直被这道闸拦着，
后端明明放行过（`_POST_USER_ALLOWED` 里早就加了），等于普通用户从来存不了自己的 SMB 密码。
现在 `USER_POST_ALLOWED` = send / refresh / ping / backup-verify / account-qr / account-logout / my-smb。

**前端版本戳**：`?v=20261227j`（本轮 j；上一轮 f）。

### 🐞 「授权还是提示仅管理员」的真凶：前端 api() 白名单（2026-12-26 20:1x）

用户第二次实测仍提示“管理员才行”，而后端日志**一条请求都没有**。真凶不是飞牛宿主，是
`app.js` 里那份 `USER_POST_ALLOWED`：

```js
// 改之前
const USER_POST_ALLOWED = ['/api/send','/api/refresh','/api/ping','/api/backup/verify',
                           '/api/account/qr','/api/account/logout','/api/my-smb'];
```

非管理员的 POST 不在名单里时，`api()` **直接 return `{ok:false, error:'仅管理员可执行此操作'}`
而不发请求** —— 所以宿主选择器明明授权成功了，回填 `/api/fileshare/claim` 被前端自己拦掉，
用户看到的就是“仅管理员”，后端连日志都没有。踩坑记录里早有这一条，这次又中。

**修法**：名单补 `/api/fileshare/claim`、`/api/diag/client`，同时把已收归管理员的
`/api/send`、`/api/refresh`、`/api/ping` 移出名单（它们现在后端也 403，留着只会误导）。

**同时加了排障打点**（这类失败后端收不到请求，只能靠前端回传）：
`reportClientError()` 会往 `POST /api/diag/client` 写日志，打点位置 = 页面加载（带版本号
`APP_VERSION`）、选择器进门、`pickUserFile` 返回/抛错、`authorizeSharedFile` 返回、claim 被拒。

自测（以 hd123 身份打开页面）：

```
[WARN] 客户端报错[page-load] uid=1002 user=hd123 admin=False: v=20261227r
[WARN] 客户端报错[授权目录] uid=1002 user=hd123 admin=False: 当前不是飞牛桌面宿主环境
```

前端 `?v=20261227r`。**注意**：飞牛桌面里那个窗口不刷新就会一直跑旧 JS，改完前端要让用户
关掉应用窗口重开（这次就是这么发现的）。

### 🔒 互传/妙播收归管理员 + 备份跨用户泄露收口（2026-12-26 20:0x，用户拍板）

用户拍板：**互传和妙播先只能管理员用，非管理员隐藏**；后续重点放「文件管理 + 备份」的多账号。

**为什么要收**：这两个功能跑在本机当前登录的那**一个小米账号**的会话上（`hc-data/.../session.json`
里的 userId/serviceToken），不按 fnOS 用户分。实测 hd123 能直接看到 mike 账号（尾号 3853）的
`K60 Pro`、`Pad6SP` 两台设备 —— 跨账号泄露。

**收法（双保险）**

| 层 | 做法 |
|---|---|
| 后端 | `_admin_only_api()` 前缀拦截 `/api/devices`、`/api/transfers`、`/api/ping`、`/api/refresh`、`/api/send`、`/api/audio*`、`/api/miplay*`、`/api/hcsettings`，非管理员 403（`adminOnly: true`） |
| 前端 | `showPage()` 拦截 hash 直达；`applyPermissions()` 把 nav 与整页一起隐藏；状态胶囊只留「文件」；`AUTO_REFRESH` 里互传相关任务标 `adminOnly` 跳过 |

实测：hd123 `GET /api/devices` → 403、`POST /api/send` → 403；页面 nav 只剩 `fileshare/backup/settings`，
胶囊只剩「文件」，落地页 `fileshare`；mike 侧完全不变。

**顺手修掉的三处备份跨用户泄露**（用 hd123 身份实测发现，都已复测清零）

| 接口 | 漏了什么 | 修法 |
|---|---|---|
| `/api/backup/info` | `configured_path=/vol2/1000/hyper`（全局设置里的别人的目录） | 只有管理员回显，普通用户置空 |
| `/api/backup/accounts` | `userId/displayName=1501373853`（当前登录的是 mike 的账号）、`container=/vol2/1000/hyper` | 账号不属于当前用户时置空身份并给 `foreignAccount: true`；容器改用 scope 的 `_container_dir()` |
| `/api/backup/reception` | 直接读全局 `backup-state.json` 的 `receptions[]`，把 mike 的两台设备与批次列给 hd123 | `status(uid)` 按「设备目录是否落在本人容器里」过滤 |

**授权失败留痕**：新增 `POST /api/diag/client`（普通用户白名单内），前端授权失败时把宿主返回的
原文回传，写进 `log/app.log`（注意 app_log 的目录是 `$SHARE_ROOT/log`，不是 `@appdata/app.log`）。
自测已通过：`[WARN] 客户端报错[自测] uid=1002 ...`。

### 📚 飞牛的「共享」到底怎么分用户（2026-12-26 19:3x 查实）

结论：**共享是按用户分的**，而且是「按用户空间里的目录自动生成」，不需要谁手工配。

| 层 | 位置 | 粒度 |
|---|---|---|
| 每用户每协议的共享配置 | `/usr/trim/var/share_service/<uid>/{smb,nfs,ftp,webdav,dlna}.conf` | **按用户** |
| 生成的 SMB 段 | `/etc/samba/users/<uid>.share.conf`（由 `include = .../%Y.share.conf` 在**连接时**加载） | **按用户**，天然隔离 |
| 应用共享区 | `/vol2/@appshare/<appid>/` | **按应用**（不是用户） |

**自动注册**：用户空间 `/vol<N>/<uid>/` 的顶层目录会被 share_service 直接注册成该用户的共享，
共享名 = 目录名。实测（18:19 我建的探测目录）：

```
[smb]Rebuild user sharing shares for 1002 on vol2 done, count: 2
Need to create share folder '/vol2/1002/.mh-probe', name '.mh-probe'
Remove share folder: .mh-probe            ← 目录删掉后自动摘掉
```

现在的实际状态：`1000.share.conf` 有 `[backup]` + `[hyper]`（`/vol2/1000/hyper` 被自动注册），
`1002.share.conf` 只有 `[backup]`（hd123 空间里目前只有它）。两段都**没有 valid users**，
但 include 按 `%Y` 加载，所以别人连不上别人的段。

**可见范围模式**（`FileManagerSetting.App` 里的枚举 `Disabled=1 / Allowed=2 / Partial=3`）：

| mode | 含义 | 现状 |
|---|---|---|
| 1 | 禁用该协议 | nfs 两个用户都是 1 |
| 2 | 全部（该用户空间所有顶层目录） | **hd123 的 smb=2** |
| 3 | 部分（白名单 `items`） | mike 的 smb=3 |

文件管理器还有三类视图：`我的文件`（自己空间）、`团队文件`（共享给团队）、`他人共享`。

**对本应用的影响**：用户一旦有了 `/vol<N>/<uid>/hyper`，fnOS 会自动给他一个名为 `hyper` 的 SMB 共享；
我们的 `[XiaomiStorage]` 只是在此之上提供一个**固定名**（小米生态只认这个名字）。
所以「默认是 uid 的 share 文件夹」本来就是 fnOS 的行为，我们不需要自己建共享、也不需要自己建目录
——只要目录存在，系统自动给；目录不存在（`/vol2/1002` 权限 000）时才需要 root 建一次。

### 🧭 数据目录口径定稿：不分 uid，授权进来就带了（2026-12-26 19:2x，用户拍板）

用户原话：「不用 uid 分了，用户授权进来就带了，设置什么是什么就行，默认是 uid 的 share 文件夹」。

所以**「备份设置按 uid 分区」这一步取消**（本来也没开工）。现状与改动：

| 项 | 口径 |
|---|---|
| 备份设置（保留份数、定时、清理等） | `backup-state.json` 里**全局一份**，没有 uid 维度；管理员设置即全局生效 |
| 数据根 | `users_map.data_root(uid)` = 用户授权进来的那个目录（`/api/fileshare/claim` 写入） |
| 没授权时的默认位置 | `/vol<N>/<uid>/hyper`（`backup_info.user_container`），只作兜底展示，不自动建目录 |
| 备份容器 | `backup_info._container_dir()` 现在**跟着 dataRoot 走**：dataRoot 存在就用它，否则回落默认位置 |
| SMB 共享 | `users_map.share_path(uid)` 只认 dataRoot —— 没授权就没有段，也就没有 `XiaomiStorage` |

实测（应用身份，未改盘上配置）：

```
uid=1000 → 备份容器=/vol2/1000/hyper
uid=1002 → 备份容器=/vol2/1002/hyper（默认位置）
数据根临时指到 /vol2/1000/download → 容器=/vol2/1000/download     ← 设置什么是什么
数据根指向不存在的目录         → 容器=/vol2/1000/hyper            ← 回落默认
```

界面：文件管理「授权目录」面板多一行数据目录提示 —— 已授权显示「数据目录：<path>（备份、手机浏览、
SMB 共享 XiaomiStorage 都用它）」，未授权显示「还没授权目录。默认位置：<默认位置>；点选择器选它即可」。
`/api/whoami` 与 `/api/fileshare/info` 新增 `dataRoot` / `defaultRoot`（只报目录，不带 per-uid 设置）。

### 🔑 「授权目录」为什么普通用户做不了 —— 是系统限制，但系统另有一条用户级通路（2026-12-26 19:0x 查实）

结论：**`authorizeSharedFile` 这条是飞牛宿主的硬限制（要管理员）**，但宿主同时提供了一条
**用户级**授权通路 `pickUserFile` / `authorizeUserFile`，那条**不查管理员**。我们之前用错了通路。

证据来自宿主自己的前端包（不是猜测）：

```
/usr/trim/www/assets/index-ChoLSUiy.js
  pickSharedFile:      if(!VZ.state?.isAdmin){ WE.error(t('common.adminOnlyOperation')); return }   ← 查管理员
  authorizeSharedFile: if(!VZ.state?.isAdmin){ WE.error(t('common.adminOnlyOperation')); return }   ← 查管理员
  authorizeUserFile:   return R7(await C(_6(e)))                                                    ← 不查
  pickUserFile:        取路径 → C6({appName, paths}) → 返回（选择 + 授权一步完成）
  /usr/trim/www/locales/zh-CN/os.json: common.adminOnlyOperation = 仅管理员可进行此操作
```

底层接口也是两套（`/usr/trim/www/assets/openapi-DODK_2Di.js`）：

| 通路 | 接口 | 语义 | 管理员 |
|---|---|---|---|
| `authorizeSharedFile` / `pickSharedFile` | `POST /app-center/openapi/v1/app/authorization-paths/folder` | 应用级授权（整个应用可访问） | **要** |
| `authorizeUserFile` / `pickUserFile` | `POST /app-center/openapi/v1/user/authorization-paths` | 用户级授权（该用户 + 该应用） | 不要 |

**改法**：`pickAndAuthorizeSharedDir()` 按角色分流 —— 管理员沿用应用级（现有链路不动）；
普通用户走 `pickUserFile`（宿主内部已完成授权，返回的路径即可用）。前端 `?v=20261227m`。

**同时加了运行时校验**：`POST /api/fileshare/claim` 会用 `os.listdir()` 真读一次，
读不进去就 403 并说清「这一项需要管理员用授权目录授权，或让管理员按同样属主权限建目录」，
避免用户填完 SMB 密码才发现目录不可用。

### 🔐 SMB 改成「每用户一个共享段」（方案 D，2026-12-26 17:3x，用户拍板）

用户定调：**单活多用户**；自己的目录自己的配置；只有功能开关归管理员；没配置之前功能不可用。
共享名**必须固定 `XiaomiStorage`**（小米生态按名字接入）。

**系统本来就是按用户分的**（实测）：`smb.conf:47 include = /etc/samba/users/%Y.share.conf`；
`1000.share.conf` 里有系统自己的 `[backup]`，`1002.share.conf` 是 0 字节，`893.share.conf` 里
还留着旧澎湃备份的 `[XiaomiStorage]`。隔离实例实测：守护进程启动时 `%Y`→`0.conf`，
**连接时**→`1000.conf`，所以 per-user 文件是每次连接重读的 → 改完立即生效，不需要 reload。

**现在的链路（整条都在应用自己的目录里，运行时不需要 root）**
```
/etc/samba/smb.custom.conf        include = <VAR>/smb-xiaomi.conf      ← 安装回调写一次
<VAR>/smb-xiaomi.conf             include = <VAR>/shares/%Y.conf       ← 应用自己写
<VAR>/shares/<uid>.conf           [XiaomiStorage] path=… valid users=<用户名>  ← 应用按用户生成
```
- `users_map.sync_share(uid)`：有 `dataRoot` 才生成，没有就**删文件**（= 该用户没有这个共享）。
- `sync_all_shares()` 启动对账；触发点 = `/api/users-map` 保存、`/api/my-smb` 保存、
  `/api/fileshare/claim`、小米账号登录成功、应用启动。
- 回调里新增：写 include 行、建 `shares/` 目录、**清掉 `/etc/samba/users/*.share.conf`
  里历史遗留的 `[XiaomiStorage]`**（系统 include 在后，不清会盖住我们的）、`smbcontrol reload`。
- 卸载回调新增 `smb_cleanup()`：摘掉 `smb.custom.conf` 里的 include 行并 reload。

**实测（都是真连接）**
| 场景 | 结果 |
|---|---|
| mike 连 `XiaomiStorage`（段来自 `shares/1000.conf`） | 进 `/vol2/1000/hyper`，看到 `device` 等目录 |
| 临时把 `1000.conf` 挪走 | 共享列表里**没有** `XiaomiStorage`；访问 → `NT_STATUS_BAD_NETWORK_NAME` |
| 恢复文件（不 reload） | 立刻又能进 —— 证明连接时重读 |
| hd123（没配数据根） | 没有 `1002.conf` → 共享不存在；`/api/my-smb` 返回「还没填过 SMB 密码」 |
| `smb_guard` | `ok:true, shares:["1000"], warnings:[]` |
| `/api/fileshare/claim` 越界（`/vol9/1002/x`） | 403 且就地撤销授权 |
| 应用账号 887/893 | 不再是「任何 samba 账号都能连」：没生成段就没有共享名；段内 `valid users=<用户名>` |

**踩坑（重要）**：应用自己解析 samba 配置时会去 open `shares/%Y.conf` 这个字面路径 →
读不到共享 → 「我的 SMB」误报「系统里还没有 XiaomiStorage 共享」。已在 `users_map._read()`
里对 include 目标做 `%Y`/`%U` 替换。

**同时修掉的 P0（审计里那三项）**
1. 「我的 SMB 密码」面板从「用户管理」页**搬到「设置」页** —— 否则普通用户永远填不了密码。
2. `fsAddDir` 移出 `ADMIN_HIDE`：普通用户也能授权自己的目录；授权后前端调
   `/api/fileshare/claim` 回填（首次授权即定数据根，并立刻生成 SMB 段）。
3. 四处「未配置即不可用」文案：文件管理「还没授权你的目录」、备份「还没配置备份目录 · 去授权」。
4. 切号前 `uiConfirm`：写明「本机同一时间只服务一个小米账号，登录后当前账号会从 xxx 切成你的」。

前端版本戳 `?v=20261227l`。

### 🧹 清掉 hd123 落在 mike 容器里的空账号目录（2026-12-26 18:0x）

`/vol2/1000/hyper/小米账号-1002-938b7661`（0 字节，只有一个空 `device`）是 hd123 登录时
全局 `localRoot` 还是 mike 的产物。**光删目录会被重建** —— `backup-accounts.json` 里
还留着该账号的记录，扫描时会照记录建目录。所以两步：

1. `backup-accounts.json` 移除 uidLast4=1002 那条（备份 `.bak_20261226_1002`），保留
   `backup-accounts/<key>` 会话存档（登录可恢复）；
2. 再 `rm -rf` 目录。

**踩坑（第二次同类）**：用 root 重写 `var/backup-accounts.json` 后属主变成 `root:root`，
应用（mike-hyper）读不了 → `load_backup_accounts()` 吞掉 OSError 返回空 →
`/api/backup/accounts` 显示「账号数 0」、备份页账号下拉变空。
改完必须 `chown mike-hyper:mike-hyper` + `chmod 600`。以后动 var 下任何 JSON 都要顺手 chown。

清理后实测：mike 备份 2 台 5.4 GB 正常、SMB 正常、`shares/1000.conf` 仍在、
hd123 `my-smb` 仍返回「还没填过 SMB 密码」（未配置即不可用），目录不再重建。

### 关于「run-as=root 能不能上架」（2026-12-26 核实）

官方文档原文（`core-concepts/privilege`）：
> 配置 `run-as=root`，或 Web 服务、后台监听进程**长期**以 root 运行的应用不能上架。
> **安装准备确需特权时**，应将特权操作限制在必要范围，并在对外提供服务前降到包用户运行。

即：长期 root 不行；**安装阶段一次性提权是允许的**。实测本机已装应用：

```
mike-woc(云微):  {"run-as":"package"}   groups=901(AppUsers),994(docker),934(TrimApiUsers)
fnstream:        {"run-as":"root"}
nodejs_v22/v24:  {"run-as":"root"}
trim.media/photos/preview/text-editor: root（官方）
```

云微控制 Docker **不是靠 root**，是靠 `docker` 组（994）——`sudo -u wechat-on-cloud
docker ps` 能列出容器，privilege 里仍是 `package`。

但注意：**root 也解决不了上面那个问题**。写 `share.conf` 的障碍不是权限（root 当然能写），
而是**系统会重写**。所以有 root 也只够「装一次」，用户改共享设置后照样没了。

### 已实测（模拟网关 header）
| 用例 | 结果 |
|---|---|
| 普通用户改日志等级 | 403「仅管理员可执行此操作」 |
| 管理员改日志等级 | 放行 |
| 普通用户发文件 | 放行（白名单） |
| 本机直连改设置 | 放行（运维通道） |
| 普通用户要登录二维码 | 403 |
| 普通用户读/写用户映射 | 403 |
| 首绑 / 同账号 / 换账号 | 成功 / 放行 / 拒绝 |
| 前端非管理员 | 登录、备份设置、日志、授权目录、映射面板全部隐藏，开关禁用 |

### 升级兼容
没绑定过的小米账号（如 1002）`find_by_xiaomi` 返回空 → 继续走原来的账号目录布局，行为不变。

## 2026-12-26 停用多账号切换：一个 fnOS 账号只对应一个小米账号

### 改了什么（代码不删，只注释/停用，便于回滚）
- 「设备互传」页的「账号与云端注册」面板：**账号卡片列表（点击切换）**、**用小米账号登录（分裂按钮 + 登记当前账号）**、
  **该面板里的扫码框** 全部用 HTML 注释停用；面板改名「当前小米账号与云端注册」。
- 新增只读一行 `#acctCurrent`：显示当前 fnOS 账号、它绑定的小米账号尾号与绑定时间、登录状态。
  数据来自 `/api/whoami` 的 `mapped.xiaomi` + `/api/account/status`。
- **保留**：云端注册（重新登记本机 / 注销 / 登记列表）——它本来就是「本机一条、对所有账号生效」，与切换无关。
- 登录/退出统一走「设置 → 小米账号」（那里一直有，之前是重复入口）。

### 回滚
`index.html` 里三段注释都标了「回滚：删掉这段注释符号」；`app.js` 的 `loadAccountList` / `acctSelect`
原函数完整保留（只把「渲染卡片」那一步改成 `if (!box) return`）。

### 为什么 loadAccountList 不能直接早退
`bkActiveFolder` / `bkDevices` 是备份页和回收站筛账号的依据，`#acctList` 没了也必须照样备好，
所以早退点挪到了渲染那一步。`bkAccountsCache`、`setActiveAccount` 等副作用一律保留。

### 顺手修掉两个迁移遗留的回归（`backup_info.py`）
1. `_devdir_for("")`：`accountFolder` 为空时（无账号层布局）原先会落到 `pairs` 里唯一的历史账号目录
   （已清空的 `小米账号-1002-938b7661/device`），备份页被指到别人的空目录。
   修：优先判 `<容器>/device`。
2. 设备列表去重原先用 `account_folder` 真值判断，而新布局下它是空串（假值）→ 同一台设备出现两行
   （一行真实大小、一行 0 B）。修：磁盘扫出来的行打 `from_dir` 标记，按标记去重，返回前再摘掉。
   实测：备份页从「0 台设备有备份 / 0 B」恢复成「2 台设备有备份 / 5.4 GB」（1.8G + 3.7G）。

## 2026-12-26 手机「进去无法连接 / 没权限」的真因：dfs_root 与磁盘路径不一致

`managed_storage.py` 里 `dfs_root` 必须等于「`self.root` 相对共享根的真实路径」。
手机拿到 `PathInfo.mAbsolutePath` 后**直接拼成 SMB 路径**去连 1445 的 `XiaomiStorage`，
指错就是「连不上 / 没权限 / 路径没配好」，服务端日志却一片正常（RPC 全过、探测全过）。

| 布局 | root | dfs_root（正确） |
|---|---|---|
| 账号层 | `<容器>/<账号目录>` | `/XiaomiStorage/<账号目录>` |
| 无账号层 | `<容器>` | `/XiaomiStorage`（设备目录 `device/` 在其下） |

原实现无账号层时写 `'/' + share + '/' + self.directory`（`backups`），而磁盘上没有 `backups/`
→ 手机按 `/XiaomiStorage/backups/...` 连 SMB → 目录不存在。已改为 `'/' + share + ('/'+folder if folder else '')`。

### 怎么定位的（可复用）
`/tmp/mh-dfs-rpc.log`（`MH_DFS_RPC_LOG` 可覆盖）记录手机每次 RPC 与拒绝原因，
里面能看到手机**实际在用哪个路径**。本次抓到的是迁移前的旧路径
`/XiaomiStorage/小米账号-3853-bc378280/device/...`，顺藤查出 dfs_root 算错。
`getPathInfo` 的 OUT 行原本打 `getattr(x,'path')` 恒为 `?`，已改成打 `absolute_path`。

### 手机侧凭据从哪来
不是手机存的：`distributedfile.init` 的回调里由服务端下发 SMB 描述符
（`distributedfile_wire` 的 `mUserName / mPassword / mPort`），值取自 `lyra-storage.json`。
所以换账号/换密码只要服务端配置对，手机端无需手填。

### 互传能否区分是哪个账号发的
- 协议层：DFS 只带对端 deviceId，**没有小米账号字段**。
- 但账号维度是拿得到的：每个账号有**独立的** `native_udp_server` 实例
  （`accounts/<key>/identity` + 独立端口，主账号 49520、副账号 49523）和独立的
  `lyra-storage.json` / `events.jsonl`，所以「哪个实例收到的」= 「哪个账号」。
- 现状缺口：接收目录是**全局单值** `RECEIVE_DIR`（`/vol2/1000/download`），没按账号分，
  所以落到同一个目录后无法回溯归属。要做就按实例分流到 `<接收根>/<账号尾号>/`，
  或在接收记录里写账号。
