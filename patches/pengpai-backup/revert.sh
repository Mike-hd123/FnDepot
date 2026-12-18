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

die() { printf '%s\n' "revert: $1" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die '需要 root，请用 sudo 执行'

echo '== 1/4 卸载 shared 挂载 =='
bash "$LIB/mount-share.sh" --umount || true

echo '== 2/4 移除 sudoers、systemd 单元与运行时脚本 =='
rm -rf "$APP/pengpai-patch"
ALIAS="/vol2/1000/backup/PengpaiBackup/小米账号-<ACCOUNT-ID>/backups/guicang-devices"
findmnt -M "$ALIAS" >/dev/null 2>&1 && umount "$ALIAS" || true
rmdir "$ALIAS" 2>/dev/null || true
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
if [ -n "$python_backup" ] && [ -f "$python_backup" ]; then
    cp -a "$python_backup" "$TARGET"
    chown pengpai.yueqihe:pengpai.yueqihe "$TARGET"
    python3 -m py_compile "$TARGET"
    echo "   已还原 $TARGET"
else
    echo '   没有找到备份记录，跳过（请检查 .bak_* 文件）'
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
