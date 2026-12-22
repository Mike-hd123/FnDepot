#!/bin/bash
# 澎湃备份 - 授权目录投影补丁（单目录改名方案）
# 用法: sudo bash apply-link.sh [--force]
#
# 前提：必须先停应用（Go 二进制被占用无法改）
#   sudo appcenter-cli stop pengpai.yueqihe
#
# 做四件事：
#   1. 磁盘目录 backups/.guicang-devices 改名为 backups/guicang-devices
#   2. Go 二进制 .guicang-devices(16B) -> guicang-devices\0(16B) 等长替换
#   3. Python DEVICE_ROOTS 改名 + mSubPaths + mType=20
#   4. cmd/main 注入 start 钩子 + 安装 link-share.sh + 立即投影
#   5. 修正 config/privilege（见 apply-privilege.sh，SMB 建删权限）
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

HERE="$(cd "$(dirname "$0")" && pwd)"
APP="pengpai.yueqihe"
VAR="/vol1/@appdata/$APP"
[ -d "$VAR" ] || VAR="/vol2/@appdata/$APP"

die() { printf 'ERROR: %s\n' "$1" >&2; exit 1; }

MAIN=""
for base in /var/apps /vol1/@appcenter; do
    [ -f "$base/$APP/cmd/main" ] && { MAIN="$base/$APP/cmd/main"; break; }
done
[ -n "$MAIN" ] || die '找不到 cmd/main'
DEST=""
for base in /vol1/@appcenter /var/apps; do
    [ -d "$base/$APP/protocol" ] && { DEST="$base/$APP"; break; }
done
[ -n "$DEST" ] || die '找不到 protocol 目录'
[ -d "$VAR" ] || die '找不到数据目录'

MS="$DEST/protocol/managed_storage.py"
BIN="$DEST/guicang-console-amd64"
STAMP="$(date +%Y%m%d_%H%M%S)"
STATE="$VAR/pengpai-link.state"

echo "程序目录: $DEST"
echo "数据目录: $VAR"

# 版本检查
if [ -f "$DEST/manifest" ]; then
    ver="$(grep '^version' "$DEST/manifest" 2>/dev/null | head -1 | sed 's/version[[:space:]]*=[[:space:]]*//')"
    case "$ver" in
        1.1.44|"") :;;
        *) [ "${1:-}" = "--force" ] || die "应用版本 $ver 非 1.1.44，如确认兼容请加 --force";;
    esac
fi

# 检查应用是否已停
if pgrep -f 'guicang-console-amd64' >/dev/null 2>&1; then
    die '应用仍在运行，请先执行: sudo appcenter-cli stop pengpai.yueqihe'
fi

# ---------- 1. 磁盘目录改名 ----------
echo '== 1/6 磁盘目录改名 =='
SHARE_ROOT=""
lr=""
if [ -f "$VAR/state/storage-runtime.json" ]; then
    lr="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('localRoot',''))" "$VAR/state/storage-runtime.json" 2>/dev/null)" || lr=""
fi
case "$lr" in
    */backups) SHARE_ROOT="${lr%/backups}";;
    */backups/*) SHARE_ROOT="${lr%%/backups*}";;
esac
[ -n "$SHARE_ROOT" ] || die '无法从 storage-runtime.json 推断备份根'
OLD="$SHARE_ROOT/backups/.guicang-devices"
NEW="$SHARE_ROOT/backups/guicang-devices"

if [ -d "$OLD" ] && [ ! -e "$NEW" ]; then
    mv "$OLD" "$NEW"
    echo "   已改名：.guicang-devices -> guicang-devices"
elif [ -d "$NEW" ] && [ ! -e "$OLD" ]; then
    echo '   已是单目录（不带点），跳过'
else
    die "目录状态异常：OLD=$OLD NEW=$NEW（两者都存在或都不存在）"
fi
# 清理历史遗留的软链接/bind
if [ -L "$NEW" ]; then die "guicang-devices 是软链接，需人工处理"; fi
if findmnt -M "$NEW" >/dev/null 2>&1; then
    umount "$NEW" && echo '   已卸载残留 bind mount'
fi

# ---------- 2. Go 二进制改名 ----------
echo '== 2/6 Go 二进制改名 =='
if grep -q '\.guicang-devices' "$BIN" 2>/dev/null; then
    cp -a "$BIN" "$BIN.bak_$STAMP"
    echo "BIN_BACKUP=$BIN.bak_$STAMP" >> "$STATE"
fi
python3 - "$BIN" <<'PYEOF'
import os, sys
p = sys.argv[1]
with open(p, 'rb') as f:
    d = bytearray(f.read())
old = b'.guicang-devices'
new = b'guicang-devices/'   # 16B 等长；尾随斜杠被 filepath.Join 规整，避免 \0 破坏路径
assert len(old) == len(new) == 16
i = d.find(old)
if i < 0:
    print('   二进制已改过或未找到，跳过')
    sys.exit(0)
d[i:i+16] = new
tmp = p + '.newpatch'
with open(tmp, 'wb') as f:
    f.write(d)
os.chmod(tmp, 0o755)
os.replace(tmp, p)
print('   已替换 offset=%d' % i)
PYEOF

# ---------- 3. Python 改名 ----------
echo '== 3/6 Python 改名 + mSubPaths + mType=20 =='
if ! grep -q "DEVICE_ROOTS = 'guicang-devices'" "$MS" 2>/dev/null; then
    cp -a "$MS" "$MS.bak_$STAMP"
    echo "MS_BACKUP=$MS.bak_$STAMP" >> "$STATE"
fi
python3 "$HERE/lib/rename.patch.py" "$MS"
python3 -m py_compile "$MS" || die 'managed_storage.py 语法校验失败'

# ---------- 4. cmd/main 注入 ----------
echo '== 4/6 cmd/main 注入 start 钩子 =='
if ! grep -q 'pengpai-link-patch' "$MAIN"; then
    cp -a "$MAIN" "$MAIN.bak_$STAMP"
    echo "MAIN_BACKUP=$MAIN.bak_$STAMP" >> "$STATE"
fi
python3 "$HERE/lib/main-link.patch.py" "$MAIN"
bash -n "$MAIN" || die 'cmd/main 语法校验失败'

# ---------- 5. 安装投影脚本 ----------
echo '== 5/6 安装投影脚本 =='
RUNTIME="$DEST/pengpai-patch"
mkdir -p "$RUNTIME"
install -m 0755 "$HERE/lib/link-share.sh" "$RUNTIME/link-share.sh"
chown -R pengpai.yueqihe:pengpai.yueqihe "$RUNTIME" 2>/dev/null || :
bash -n "$RUNTIME/link-share.sh" || die 'link-share.sh 语法校验失败'
echo "INSTALLED_AT=$STAMP" >> "$STATE"

# ---------- 6. 应用运行组（SMB 建删权限） ----------
echo '== 6/6 应用运行组修正 =='
PRIV_DIR="$(cd "$(dirname "$MAIN")/.." && pwd)"
if [ -x "$HERE/apply-privilege.sh" ]; then
    bash "$HERE/apply-privilege.sh"
else
    echo "   WARN: 缺少 apply-privilege.sh，SMB 建删权限可能不生效" >&2
fi

echo
echo '安装完成。启动应用：'
echo "  sudo appcenter-cli start $APP"
echo '启动后钩子会自动投影，也可手动跑：'
echo "  sudo -u pengpai.yueqihe bash $RUNTIME/link-share.sh"
