# 澎湃备份补丁包

针对 fnOS 应用 **澎湃备份**（`pengpai.yueqihe`，版本基线 **1.1.41**）的一组本地补丁，解决三个问题：

1. 手机文件管理器看不到备份目录（点前缀目录被判隐藏）
2. 手机删不掉自己建的目录/文件（服务端只允许删备份元数据）
3. 多台设备之间无法互传文件

---

## 改了什么

| # | 位置 | 改动 | 解决的问题 |
|---|---|---|---|
| 1 | `protocol/managed_storage.py` | `DEVICE_ROOTS` 由 `.guicang-devices` 改为 `guicang-devices`，并清掉配套的路径改名映射 | 手机按“路径里有没有点开头的父目录”判隐藏，去掉点后整棵树可见 |
| 2 | 同上 | `remove_backup_metadata()` 增加放行分支 + 新增 `_delete_entry()` | 设备根目录下不以点开头、不属于 `.AllBackup`/`.AppBackup` 的普通条目允许删除（目录递归）。`.bak`/`.zip`/`end`/`descript.xml`/备份目录本身仍拒绝 |
| 3 | 同上 | `path_info()` 把设备目录子项填进 `PathInfo.mSubPaths` | 原版始终传空元组，手机端永远显示空目录 |
| 4 | `/var/apps/pengpai.yueqihe/cmd/main` | `start` 就绪后挂载、`stop` 退出后卸载 | 服务生命周期内自动维护 shared 挂载 |
| 5 | systemd | `pengpai-share-mount.service` + `pengpai-share-mount.path` + `pengpai-share-pid.path` | 开机收敛；新设备目录自动补挂；应用启停时自动挂载/卸载 |
| 6 | 磁盘 | 真实目录保持 `backups/.guicang-devices`；手机侧用 bind mount 别名 `backups/guicang-devices` | 应用后端（Go）**不跟随软链接**、只认 `.guicang-devices`，改成不带点真名会让界面备份记录消失；bind mount 别名对目录遍历来说是真目录，两头都能满足 |
| 7 | `/etc/sudoers.d/pengpai-patch` | 允许应用用户免密执行 `$DEST/pengpai-patch/mount-share.sh` | 应用以 `pengpai.yueqihe` 身份运行，没有 root 权限，挂载需要提权 |
| 8 | Python | `DEVICE_ROOTS` 保持 `.guicang-devices`；`path_info` 下发时替换成不带点、`_storage_path` 收回时映射回点目录 | 手机看到不带点的路径，磁盘和后端仍是点目录 |
| 9 | `protocol/dfs_rpc_service.py` + `managed_storage.py` + `dfs_runtime.py` | 实现 `distributedfile.getFileMd5`：`dfs_rpc_service` 分发、`ManagedStorage.file_md5()` 流式算 1 MiB 分块的小写十六进制 MD5、`dfs_runtime` 注入 provider | 原版返回 -32601，手机端 `NASTransferService.checkChunkMd5()` 打一行 `remote md5 is null, network busy, skip md5 check` 就直接跳过校验，备份完成后没有任何远端核对。实现后手机按 300 秒超时等 MD5，端到端校验与断点续传判定才真正生效 |

跨设备共享的实现：每台设备目录下建 `shared/`，全部 bind mount 到同一个物理目录
`<备份根>/shared/`。`<备份根>` 不写死：安装/运行时由 `lib/share-root.sh` 从应用自己的
`state/storage-runtime.json`（`localRoot`）反推，找不到才按 `PengpaiBackup/*/backups` 兜底，
也可用 `PENGPAI_SHARE_ROOT` 显式指定。

所以任何一台设备往 `shared` 里放文件，其他设备立刻能看到。

---

## 目录布局

| 位置 | 内容 | 说明 |
|---|---|---|
| `/vol2/1000/workspace/FnDepot/patches/pengpai-backup/` | 补丁包源码（本目录） | 权威来源，随 FnDepot 一起版本管理 |
| `/vol1/@appcenter/pengpai.yueqihe/pengpai-patch/` | 运行时挂载脚本 | 由 `apply.sh` 装进应用运行环境，`cmd/main` 用 `$DEST/pengpai-patch` 引用 |
| `/etc/systemd/system/pengpai-share-*.{service,path}` | systemd 单元 | 由 `apply.sh` 安装 |
| `/etc/sudoers.d/pengpai-patch` | 提权规则 | 由 `apply.sh` 安装 |

## 安装

```bash
sudo bash /vol2/1000/workspace/FnDepot/patches/pengpai-backup/apply.sh
sudo appcenter-cli stop pengpai.yueqihe; sleep 8; sudo appcenter-cli start pengpai.yueqihe
```

`apply.sh` 是幂等的，重复执行不会重复改动（会在必要时把旧钩子升级成新写法）。脚本会：

- 把原文件备份成 `*.bak_<时间戳>`，路径记录在 `/vol1/@appdata/pengpai.yueqihe/pengpai-patch.state`
- 做 Python 语法校验和 shell 语法校验，失败即中止
- 应用版本不是 1.1.41 时拒绝执行，除非加 `--force`
- 安装 `/etc/sudoers.d/pengpai-patch`（0440，`visudo -cf` 校验失败会自动移除并中止）

挂载策略是「收敛」：`mount-share.sh reconcile` 检查 `guicang.pid` 对应的进程是否存活——活着就挂上，不活就全部卸载。触发点有三个：开机、应用目录变化（启停）、设备目录变化（新设备）。

## 回滚

```bash
sudo bash /vol2/1000/workspace/FnDepot/patches/pengpai-backup/revert.sh
sudo appcenter-cli stop pengpai.yueqihe; sleep 8; sudo appcenter-cli start pengpai.yueqihe
```

会还原 Python 文件、启动脚本，卸载并移除 systemd 单元，最后卸载 shared 挂载。

---

## 验证

```bash
# 1) 挂载是否在（每台设备一条）
findmnt -t btrfs | grep '/shared$'

# 2) 共享是否真的同一份（两边应看到同一个文件；SHARE_ROOT 按上面方式取）
sudo ls "$SHARE_ROOT"/backups/guicang-devices/*/shared/

# 3) 手机下发的路径是否已去点
sudo grep -a monitor-path /vol1/@appdata/pengpai.yueqihe/state/rpc-debug.log | tail -3

# 4) 应用是否正常
sudo appcenter-cli status pengpai.yueqihe
```

手机端验收：打开「小米智能存储」，不开「显示隐藏文件」也能看到设备目录和 `shared/`，能删除自己建的目录，两台设备能互相看到对方放进 `shared/` 的文件。

---

## 踩过的坑

- **软链接不管用**：给 `.guicang-devices` 建软链接指回新目录，界面依然空。Go 的目录遍历不跟随软链接，而且它会把不带点的 `guicang-devices` 当成一个「手机备份目录」去按型号改名，日志里会出现 `部分手机备份目录未能按型号改名`。改成 bind mount 别名后恢复正常。
- **挂载点要选真目录**：`shared` 挂载挂在 `backups/.guicang-devices/<设备>/shared`（真路径），通过别名 `guicang-devices` 同样可见；不要两边都挂，否则同一目录会叠两层挂载。

## 已知限制

- **`.AllBackup` 仍是点前缀**：手机文件管理器和 fnOS 文件管理器默认都不显示它。备份本身不受影响（手机按固定路径读写），只是列表里看不到。要彻底去掉需要同时改手机端约定，风险高，未做。
- **`hide dot files = no` 不持久**：应用每次启动都会重写 `smb.conf`，这行改动会被覆盖。它只影响 SMB 客户端是否把点目录显示为隐藏，不影响本补丁的功能。
- **应用升级会覆盖补丁**：`protocol/managed_storage.py` 会被新版本替换。升级后重跑 `apply.sh` 即可（版本号变了需要 `--force`，或重新生成 `patched/managed_storage.py`）。
- **系统级改动**：`/var/apps/pengpai.yueqihe/cmd/main` 和 `/etc/systemd/system/` 都属系统目录，应用卸载重装后会失效，需重跑 `apply.sh`。
