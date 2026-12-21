# 澎湃备份 - 授权目录投影补丁（单目录改名方案）

针对 fnOS 应用 **澎湃备份**（`pengpai.yueqihe`，基线 1.1.44），把系统已授权的 NAS 目录投影到每台手机备份设备目录下，让手机文件管理器能直接浏览。

**已实测通过**（2026-12-21，手机端确认可见）。

## 核心原理：磁盘单目录改名

澎湃备份把设备目录放在 `backups/.guicang-devices/`（带点）。手机文件管理器按"路径里有没有点开头的父目录"判隐藏，所以看不到。

**解法**：直接把磁盘目录改名为不带点的 `guicang-devices`，Go 二进制和 Python 里的字符串一起改。改完只有一个目录，不是 bind 也不是软链接。

```
改前: backups/.guicang-devices/<设备>/     ← 手机判隐藏
改后: backups/guicang-devices/<设备>/      ← 手机可见
```

三层必须同步改，缺一个都不行：

| 层 | 改动 |
|---|---|
| **磁盘** | `.guicang-devices` → `guicang-devices`（mv，唯一目录） |
| **Go 二进制** | `guicang-console-amd64` 里 `.guicang-devices`(16B) → `guicang-devices/`(16B) 等长替换（尾随斜杠被 `filepath.Join` 规整；**不能用 `\0`**，否则路径被截断导致界面读不到备份记录） |
| **Python** | `managed_storage.py` 的 `DEVICE_ROOTS = 'guicang-devices'` |

## 为什么不用 bind mount / 软链接

试过，都不行：
- **软链接做去点别名**：Go 后端遍历 `backups/` 时把软链接误认成设备目录，界面备份记录会乱
- **bind mount 别名**：能用但需要 root，且是"两个目录"不是"一个目录"，不符合目标
- **FUSE 投影**：内核禁止 FUSE 提供 `system.*` xattr（fnOS 的 smbd 靠 `system.trim_acl` 做权限检查），smbd 访问必 ACCESS_DENIED。内核级死路。

## 改了什么

| 文件 | 作用 |
|---|---|
| `apply-link.sh` | 一键安装：磁盘改名 + Go 二进制改名 + Python 改名 + cmd/main 注入 + 装投影脚本 |
| `lib/rename.patch.py` | Python 补丁：`DEVICE_ROOTS` 改名 + `mType=20` + `mSubPaths` |
| `lib/main-link.patch.py` | 给 `cmd/main` 注入 start 钩子（幂等） |
| `lib/link-share.sh` | 投影脚本：读授权列表建符号链接 + 改 smb.conf + 重载 smbd |
| `revert-link.sh` | 回滚全部改动 |

### 投影部分（授权目录）

用户在 fnOS 系统设置页把目录授权给澎湃备份后，系统注入 `TRIM_DATA_ACCESSIBLE_PATHS`。`link-share.sh` 读这个变量，把每个授权目录用**符号链接**投影到每台设备目录下（这部分用符号链接是对的——smbd 开 `wide links=yes` 会跟随，手机看到普通目录）。

```
<设备目录>/download -> /vol2/1000/download
<设备目录>/backup   （已存在同名则跳过）
```

排除规则：备份根及其祖先/子孙不投影（避免递归）。

### smb.conf

```
wide links = yes
follow symlinks = yes
```

应用每次启动会重写 smb.conf，所以 `link-share.sh` 每次跑都会检查并补上，SIGHUP 重载 smbd。

## 安装

**必须先停应用**（Go 二进制被占用无法改）：

```bash
sudo appcenter-cli stop pengpai.yueqihe
sudo bash apply-link.sh
sudo appcenter-cli start pengpai.yueqihe
```

启动后 `cmd/main` 的 start 钩子会自动跑 `link-share.sh`，投影链接自动重建。

## 回滚

```bash
sudo appcenter-cli stop pengpai.yueqihe
sudo bash revert-link.sh
sudo appcenter-cli start pengpai.yueqihe
```

回滚会从 `.bak_<时间戳>` 还原 cmd/main、managed_storage.py、Go 二进制，并把目录改回 `.guicang-devices`。

## 验证

```bash
# 1) 磁盘只有一个不带点目录
ls -la /vol2/1000/backup/PengpaiBackup/*/backups/ | grep guicang-devices

# 2) Go 二进制已改
python3 -c "d=open('/vol1/@appcenter/pengpai.yueqihe/guicang-console-amd64','rb').read(); print('old=%d new=%d'%(d.count(b'.guicang-devices'), d.count(b'guicang-devices')))"

# 3) Python 已改
grep 'DEVICE_ROOTS = ' /vol1/@appcenter/pengpai.yueqihe/protocol/managed_storage.py

# 4) 投影链接
find /vol2/1000/backup/PengpaiBackup/*/backups/guicang-devices -maxdepth 2 -type l -printf '%f -> %l\n'

# 5) SMB 实测
U=$(sudo python3 -c "import json;print(json.load(open('/vol1/@appdata/pengpai.yueqihe/state/storage-runtime.json'))['user'])")
P=$(sudo python3 -c "import json;print(json.load(open('/vol1/@appdata/pengpai.yueqihe/state/storage-runtime.json'))['password'])")
printf '%s\n' "$P" | HOME=/tmp smbclient '//127.0.0.1/XiaomiStorage' -p 1445 -U "$U" -m SMB3 \
  -c 'cd "backups\guicang-devices\Redmi K60 Pro--8490554e0210"; ls'
```

手机端验收：小米智能存储里能看到设备目录和 `download`，能打开里面的文件。

## 关键约束

- **Go 二进制改名必须停应用**（`Text file busy`）。用临时文件 + `os.replace` 原子替换。
- **等长替换**：`.guicang-devices`(16B) → `guicang-devices/`(16B)，文件大小不变，不影响其他字符串偏移。尾随斜杠会被 `filepath.Join` 规整掉；**绝不能用 `\0` 填充**——Go 字符串按长度截取，NUL 会进入路径，导致 Go 后端读不到 `.AllBackup` 备份记录（界面空白）。这个坑实测踩过。
- **应用升级会覆盖**：Go 二进制、managed_storage.py、smb.conf、cmd/main 都会被新版本冲掉，升级后重跑 `apply-link.sh`。
- **授权目录仍需系统设置页手动授权**（补丁不提供授权 UI；fnOS 开放 API `pickSharedFile` 可后续加）。
- 文件权限：授权目录里 owner 非 pengpai 且无 pengpai TrimACL ACE 的老文件，SMB 读会失败；系统授权时 ACE 带继承，新文件自动继承。
