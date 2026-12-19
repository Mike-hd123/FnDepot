#!/bin/bash
# 澎湃备份补丁包 · 回滚脚本
#
# 用法：sudo bash revert.sh
#
# 恢复 apply.sh 做过的全部改动：Python 文件、启动脚本、systemd 单元、shared 挂载。

set -euo pipefail

APP='/vol1/@appcenter/pengpai.yueqihe'
TARGET="$APP/protocol/managed_storage.py"
MAIN='/var/apps/pengpai.yueqihe/cmd/main'
STATE='/vol1/@appdata/pengpai.yueqihe/pengpai-patch.state'
LIB="$(cd -- "$(dirname -- "$0")" && pwd)/lib"
# shellcheck disable=SC1091
source "$LIB/share-root.sh"

die() { printf '%s\n' "revert: $1" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die '需要 root，请用 sudo 执行'

echo '== 1/4 卸载 shared 挂载 =='
bash "$LIB/mount-share.sh" --umount || true

echo '== 2/4 移除 sudoers、systemd 单元与运行时脚本 =='
rm -rf "$APP/pengpai-patch"
SHARE_ROOT="$(pengpai_share_root || true)"
if [ -n "$SHARE_ROOT" ]; then
    ALIAS="$SHARE_ROOT/backups/guicang-devices"
    findmnt -M "$ALIAS" >/dev/null 2>&1 && umount "$ALIAS" || true
    rmdir "$ALIAS" 2>/dev/null || true
else
    echo '   没探测到备份根目录，跳过别名卸载（可手动 umount）'
fi
rm -f /etc/sudoers.d/pengpai-patch
systemctl disable --now pengpai-share-pid.path >/dev/null 2>&1 || true
systemctl disable --now pengpai-share-mount.path >/dev/null 2>&1 || true
systemctl disable --now pengpai-share-mount.service >/dev/null 2>&1 || true
rm -f /etc/systemd/system/pengpai-share-mount.service /etc/systemd/system/pengpai-share-mount.path /etc/systemd/system/pengpai-share-pid.path
systemctl daemon-reload

python_backup=''
main_backup=''
if [ -f "$STATE" ]; then
    python_backup="$(awk -F= '/^PYTHON_BACKUP=/{v=$2} END{print v}' "$STATE")"
    main_backup="$(awk -F= '/^MAIN_BACKUP=/{v=$2} END{print v}' "$STATE")"
fi

echo '== 3/4 还原 Python =='
restored=0
for name in managed_storage.py dfs_rpc_service.py dfs_runtime.py; do
    target_file="$APP/protocol/$name"
    backup="$(awk -F= -v k="PYTHON_BACKUP_$name" '$1==k{sub(/^[^=]*=/,"");v=$0} END{print v}' "$STATE" 2>/dev/null || true)"
    # 兼容旧状态文件：早先只有 managed_storage.py 一条 PYTHON_BACKUP。
    if [ -z "$backup" ] && [ "$name" = 'managed_storage.py' ]; then
        backup="$python_backup"
    fi
    if [ -n "$backup" ] && [ -f "$backup" ]; then
        cp -a "$backup" "$target_file"
        chown pengpai.yueqihe:pengpai.yueqihe "$target_file"
        echo "   已还原 $target_file"
        restored=$((restored + 1))
    else
        echo "   $name 没有找到备份记录，跳过（请检查 .bak_* 文件）"
    fi
done
if [ "$restored" -gt 0 ]; then
    python3 -m py_compile "$APP/protocol/managed_storage.py" \
        "$APP/protocol/dfs_rpc_service.py" "$APP/protocol/dfs_runtime.py" || die 'Python 语法校验失败'
fi

echo '== 4/4 还原启动脚本 =='
if [ -n "$main_backup" ] && [ -f "$main_backup" ]; then
    cp -a "$main_backup" "$MAIN"
    bash -n "$MAIN"
    echo "   已还原 $MAIN"
else
    echo '   没有找到备份记录，跳过（请检查 .bak_* 文件）'
fi

rm -f "$STATE"
echo
echo '回滚完成。请重启应用：'
echo '  sudo appcenter-cli stop pengpai.yueqihe; sleep 8; sudo appcenter-cli start pengpai.yueqihe'
