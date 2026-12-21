#!/bin/bash
# 澎湃备份授权目录投影补丁 - 回滚（单目录改名方案）
# 用法: sudo bash revert-link.sh
# 注意：必须先停应用
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

APP="pengpai.yueqihe"
VAR="/vol1/@appdata/$APP"
[ -d "$VAR" ] || VAR="/vol2/@appdata/$APP"

MAIN=""
for base in /var/apps /vol1/@appcenter; do
    [ -f "$base/$APP/cmd/main" ] && { MAIN="$base/$APP/cmd/main"; break; }
done
[ -n "$MAIN" ] || { echo '找不到 cmd/main' >&2; exit 1; }
DEST=""
for base in /vol1/@appcenter /var/apps; do
    [ -d "$base/$APP/protocol" ] && { DEST="$base/$APP"; break; }
done
[ -n "$DEST" ] || { echo '找不到 protocol 目录' >&2; exit 1; }
MS="$DEST/protocol/managed_storage.py"
BIN="$DEST/guicang-console-amd64"

if pgrep -f 'guicang-console-amd64' >/dev/null 2>&1; then
    echo '应用仍在运行，请先: sudo appcenter-cli stop pengpai.yueqihe' >&2
    exit 1
fi

echo '=== 1/5 还原 cmd/main ==='
latest="$(ls -1t "$MAIN".bak_* 2>/dev/null | head -1 || :)"
if [ -n "$latest" ] && grep -q 'pengpai-link-patch' "$MAIN"; then
    cp -a "$latest" "$MAIN"; echo "   已从 $latest 还原"
else
    echo '   无需还原'
fi

echo '=== 2/5 还原 managed_storage.py ==='
latest="$(ls -1t "$MS".bak_* 2>/dev/null | head -1 || :)"
if [ -n "$latest" ] && grep -q "DEVICE_ROOTS = 'guicang-devices'" "$MS"; then
    cp -a "$latest" "$MS"; echo "   已从 $latest 还原"
else
    echo '   无需还原'
fi

echo '=== 3/5 还原 Go 二进制 ==='
latest="$(ls -1t "$BIN".bak_* 2>/dev/null | head -1 || :)"
if [ -n "$latest" ]; then
    cp -a "$latest" "$BIN"; echo "   已从 $latest 还原"
else
    echo '   无备份，跳过'
fi

echo '=== 4/5 磁盘目录改回带点 ==='
SHARE_ROOT=""
lr=""
if [ -f "$VAR/state/storage-runtime.json" ]; then
    lr="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('localRoot',''))" "$VAR/state/storage-runtime.json" 2>/dev/null)" || lr=""
fi
case "$lr" in
    */backups) SHARE_ROOT="${lr%/backups}";;
    */backups/*) SHARE_ROOT="${lr%%/backups*}";;
esac
if [ -n "$SHARE_ROOT" ]; then
    NEW="$SHARE_ROOT/backups/guicang-devices"
    OLD="$SHARE_ROOT/backups/.guicang-devices"
    if [ -d "$NEW" ] && [ ! -e "$OLD" ]; then
        mv "$NEW" "$OLD"; echo '   已改回 .guicang-devices'
    else
        echo '   目录状态无需改动'
    fi
fi

echo '=== 5/5 移除投影脚本 ==='
rm -f "$DEST/pengpai-patch/link-share.sh"

echo
echo '回滚完成。启动应用：'
echo "  sudo appcenter-cli start $APP"
