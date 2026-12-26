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
**实测 `share-management` 不会冲掉手工追加的段**（跑一次后 md5 与 mtime 均未变）。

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
