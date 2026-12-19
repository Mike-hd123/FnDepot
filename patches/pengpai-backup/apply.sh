#!/bin/bash
# 澎湃备份补丁包 · 安装脚本（幂等，可重复执行）
#
# 用法：sudo bash apply.sh [--force]
#
# 做的事：
#   1. 备份并替换 protocol/managed_storage.py
#        · 去掉目录名点前缀（.guicang-devices → guicang-devices）
#        · 放开普通条目删除（备份载荷仍拦截）
#        · 把设备目录子项填进 PathInfo.mSubPaths（否则手机显示空目录）
#   2. 给启动脚本 /var/apps/pengpai.yueqihe/cmd/main 加钩子
#        · start：服务就绪后挂载 shared/
#        · stop ：服务停止后卸载 shared/
#   3. 安装 systemd 单元（开机补挂 + 新设备目录自动补挂）
#   4. 立即执行一次挂载
#
# 不重启应用：装完请自行重启应用（或执行 systemctl restart pengpai.yueqihe）。

set -euo pipefail

APP='/vol1/@appcenter/pengpai.yueqihe'
PROTOCOL="$APP/protocol"
TARGET="$PROTOCOL/managed_storage.py"
MAIN='/var/apps/pengpai.yueqihe/cmd/main'
MANIFEST='/var/apps/pengpai.yueqihe/manifest'
BASELINE_VERSION='1.1.41'
PKG_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
LIB="$PKG_DIR/lib"
# 备份根目录一律自动探测，补丁包里不写任何与账号相关的路径。
# shellcheck disable=SC1091
source "$LIB/share-root.sh"
SHARE_ROOT="$(pengpai_share_root)" || die '找不到备份根目录，请设置 PENGPAI_SHARE_ROOT 后重试'
STATE='/vol1/@appdata/pengpai.yueqihe/pengpai-patch.state'
STAMP="$(date +%Y%m%d_%H%M%S)"
FORCE="${1:-}"

die() { printf '%s\n' "apply: $1" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die '需要 root，请用 sudo 执行'

version="$(awk -F= '/^version/{gsub(/[ \t]/,"",$2);print $2;exit}' "$MANIFEST" 2>/dev/null || true)"
if [ -n "$version" ] && [ "$version" != "$BASELINE_VERSION" ] && [ "$FORCE" != '--force' ]; then
    die "当前应用版本 $version，补丁基线是 $BASELINE_VERSION。确认无误请加 --force"
fi

echo '== 1/5 Python 补丁 =='
# 三个文件都打：managed_storage 提供实现，dfs_rpc_service 负责分发
# distributedfile.getFileMd5（断点续传/端到端校验），dfs_runtime 注入 provider。
PY_FILES='managed_storage.py dfs_rpc_service.py dfs_runtime.py'
for name in $PY_FILES; do
    source_file="$PKG_DIR/patched/$name"
    target_file="$PROTOCOL/$name"
    [ -f "$target_file" ] || die "找不到 $target_file"
    [ -f "$source_file" ] || die "补丁包缺少 patched/$name"
    if cmp -s "$source_file" "$target_file"; then
        echo "   $name 已是补丁版本，跳过"
        continue
    fi
    backup="$target_file.bak_$STAMP"
    cp -a "$target_file" "$backup"
    cp -a "$source_file" "$target_file"
    chown pengpai.yueqihe:pengpai.yueqihe "$target_file"
    echo "   $name 已替换，原文件备份到 $backup"
    printf '%s\n' "PYTHON_BACKUP_$name=$backup" >> "$STATE"
done
python3 -m py_compile $PROTOCOL/managed_storage.py $PROTOCOL/dfs_rpc_service.py $PROTOCOL/dfs_runtime.py \
    || die 'Python 语法校验失败，已中止（可执行 revert.sh 回滚）'

echo '== 2/5 启动脚本钩子 =='
if ! grep -q '# pengpai-patch' "$MAIN"; then
    main_backup="$MAIN.bak_$STAMP"
    cp -a "$MAIN" "$main_backup"
    printf '%s\n' "MAIN_BACKUP=$main_backup" >> "$STATE"
fi
python3 "$LIB/main.patch.py" "$MAIN"
bash -n "$MAIN" || die '启动脚本语法校验失败，已中止（可执行 revert.sh 回滚）'

echo '== 3/5 安装挂载脚本到应用目录 =='
RUNTIME_DIR="$APP/pengpai-patch"
mkdir -p "$RUNTIME_DIR"
install -m 0755 "$LIB/mount-share.sh" "$RUNTIME_DIR/mount-share.sh"
chown -R pengpai.yueqihe:pengpai.yueqihe "$RUNTIME_DIR"
bash -n "$RUNTIME_DIR/mount-share.sh" || die '挂载脚本语法校验失败'
echo "   已安装 $RUNTIME_DIR/mount-share.sh"

echo '== 3.2/5 不带点别名（bind mount） =='
# 应用后端（Go）遍历目录时不跟随软链接，只认磁盘上的 .guicang-devices；
# 手机侧需要不带点的 guicang-devices，所以用 bind mount 做别名。
echo "   备份根目录：$SHARE_ROOT"
REAL="$SHARE_ROOT/backups/.guicang-devices"
ALIAS="$SHARE_ROOT/backups/guicang-devices"
if [ -d "$REAL" ]; then
    mkdir -p "$ALIAS"
    if findmnt -M "$ALIAS" >/dev/null 2>&1; then
        echo '   别名已挂载，跳过'
    else
        mount --bind "$REAL" "$ALIAS" && echo '   已建立 backups/guicang-devices -> .guicang-devices'
    fi
fi

echo '== 3.5/5 systemd 单元 =='
install -m 0644 "$LIB/pengpai-share-mount.service" /etc/systemd/system/pengpai-share-mount.service
# .path 里的监听路径每台机器都不同，用探测结果渲染模板后再落地
sed "s|@SHARE_ROOT@|$SHARE_ROOT|g" "$LIB/pengpai-share-mount.path" \
    > /etc/systemd/system/pengpai-share-mount.path
install -m 0644 "$LIB/pengpai-share-pid.path" /etc/systemd/system/pengpai-share-pid.path
systemctl daemon-reload
systemctl enable --now pengpai-share-mount.service >/dev/null 2>&1 || true
systemctl enable --now pengpai-share-mount.path >/dev/null 2>&1 || true
systemctl enable --now pengpai-share-pid.path >/dev/null 2>&1 || true
echo '   已安装并启用（开机收敛 + 新设备目录 + 应用启停）'

echo '== 4/5 sudoers =='
install -m 0440 "$LIB/sudoers-pengpai-patch" /etc/sudoers.d/pengpai-patch
if ! visudo -cf /etc/sudoers.d/pengpai-patch >/dev/null; then
    rm -f /etc/sudoers.d/pengpai-patch
    die 'sudoers 校验失败，已移除该文件'
fi
echo '   已安装（应用用户可免密执行挂载脚本）'

echo '== 5/5 立即挂载 =='
bash "$LIB/mount-share.sh"

printf '%s\n' "INSTALLED_AT=$STAMP" >> "$STATE"
echo
echo '安装完成。请重启应用使其加载新代码：'
echo '  sudo appcenter-cli stop pengpai.yueqihe; sleep 8; sudo appcenter-cli start pengpai.yueqihe'
