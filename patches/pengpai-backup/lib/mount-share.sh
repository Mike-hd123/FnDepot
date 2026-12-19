#!/bin/bash
# 澎湃备份公共目录挂载助手
#
# 模式（默认 reconcile）：
#   reconcile  按应用运行状态收敛：应用在跑就把 shared/ 挂上，不在跑就全部卸载
#   --mount    强制挂载
#   --umount   强制卸载
#
# 目的：每台设备目录下建 shared/，全部 bind mount 到同一个物理目录，
#      使所有设备在手机文件管理器里看到同一个「共享」文件夹，可互相传文件。
#
# 幂等：已挂载的跳过；重复执行不会堆叠。

set -u

SHARE_ROOT="$(source "$(dirname -- "$0")/share-root.sh" && pengpai_share_root)" || {
    echo "pengpai-share: 找不到备份根目录（可设 PENGPAI_SHARE_ROOT）" >&2
    exit 1
}
DEVICE_BASE="$SHARE_ROOT/backups/.guicang-devices"
ALIAS="$SHARE_ROOT/backups/guicang-devices"
COMMON="$SHARE_ROOT/shared"
OWNER="${PENGPAI_OWNER:-pengpai.yueqihe}"
PIDFILE="${PENGPAI_PIDFILE:-/vol1/@appdata/pengpai.yueqihe/guicang.pid}"
PENGPAI_LOG="${PENGPAI_LOG:-/vol1/@appdata/pengpai.yueqihe/pengpai-patch.log}"

mode="${1:-reconcile}"
mode="${mode#--}"

log() { printf '%s %s\n' "$(date '+%F %T')" "$*" >> "$PENGPAI_LOG" 2>/dev/null || :; }

app_running() {
    local pid
    pid="$(cat -- "$PIDFILE" 2>/dev/null)" || return 1
    case "$pid" in ''|*[!0-9]*) return 1;; esac
    [ "$pid" -gt 1 ] && kill -0 "$pid" 2>/dev/null
}

do_umount() {
    local n=0 dev target _
    for dev in "$DEVICE_BASE"/*/; do
        [ -d "$dev" ] || continue
        target="${dev}shared"
        for _ in 1 2 3 4 5 6 7 8; do
            findmnt -M "$target" >/dev/null 2>&1 || break
            umount "$target" || break
            n=$((n + 1))
        done
    done
    log "mode=umount umounted=$n uid=$(id -u)"
    echo "pengpai-share: 已卸载 $n 个 shared 挂载"
}

do_mount() {
    local mounted=0 dev target _
    # 手机侧用的不带点别名：bind mount 而不是软链接，
    # 因为应用后端（Go）遍历目录时不跟随软链接，会认不出备份目录。
    mkdir -p "$ALIAS"
    if [ -d "$DEVICE_BASE" ] && ! findmnt -M "$ALIAS" >/dev/null 2>&1; then
        mount --bind "$DEVICE_BASE" "$ALIAS"
    fi
    mkdir -p "$COMMON"
    chown "$OWNER:$OWNER" "$COMMON" 2>/dev/null
    chmod 0770 "$COMMON" 2>/dev/null
    for dev in "$DEVICE_BASE"/*/; do
        [ -d "$dev" ] || continue
        target="${dev}shared"
        mkdir -p "$target"
        chown "$OWNER:$OWNER" "$target" 2>/dev/null
        chmod 0770 "$target" 2>/dev/null
        findmnt -M "$target" >/dev/null 2>&1 && continue
        mount --bind "$COMMON" "$target" && mounted=$((mounted + 1))
    done
    log "mode=mount mounted=$mounted uid=$(id -u)"
    echo "pengpai-share: 新挂载 $mounted 个设备目录"
}

log "invoked mode=$mode uid=$(id -u)"

if [ ! -d "$DEVICE_BASE" ]; then
    [ "$mode" = 'umount' ] && exit 0
    log "skip: 设备目录不存在 $DEVICE_BASE"
    echo "pengpai-share: 设备目录不存在，跳过"
    exit 0
fi

case "$mode" in
    umount) do_umount ;;
    mount)  do_mount ;;
    reconcile)
        if app_running; then
            do_mount
        else
            do_umount
        fi
        ;;
    *) log "unknown mode=$mode"; echo "pengpai-share: 未知模式 $mode" >&2; exit 2 ;;
esac
