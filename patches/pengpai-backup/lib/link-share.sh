#!/bin/bash
# 澎湃备份 - 授权目录投影（单目录改名版）
#
# 前提：磁盘上 backups/guicang-devices 是唯一目录（不带点），
#       Python DEVICE_ROOTS 和 Go 二进制字符串都已改成 guicang-devices。
#
# 作用：
#   1. 读 TRIM_DATA_ACCESSIBLE_PATHS，把每个授权目录投影到每台设备目录下
#      链接名 = 授权目录 basename；同名已存在则跳过
#   2. 确保应用自己的 smb.conf 开 wide links + follow symlinks，重载 smbd
#
# 以应用用户（pengpai.yueqihe）身份运行，无 sudo/systemd/bind mount。

set -u
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

VAR="${TRIM_PKGVAR:-/vol1/@appdata/pengpai.yueqihe}"
LOG="$VAR/pengpai-link.log"
log() { printf '%s %s\n' "$(date '+%m-%d %H:%M:%S')" "$*" >> "$LOG" 2>/dev/null || :; }


find_share_root() {
    local lr=""
    if [ -f "$VAR/state/storage-runtime.json" ]; then
        lr="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('localRoot',''))" "$VAR/state/storage-runtime.json" 2>/dev/null)" || lr=""
    fi
    case "$lr" in
        */backups) printf '%s\n' "${lr%/backups}"; return 0;;
        */backups/*) printf '%s\n' "${lr%%/backups*}"; return 0;;
    esac
    local d
    for d in /vol1/1000/backup/PengpaiBackup/*/backups /vol2/1000/backup/PengpaiBackup/*/backups; do
        [ -d "$d" ] && { printf '%s\n' "${d%/backups}"; return 0; }
    done
    return 1
}

SHARE_ROOT="$(find_share_root)" || { log "找不到备份根，跳过"; exit 0; }
BACKUPS="$SHARE_ROOT/backups"
# 单目录方案：唯一设备目录就是不带点的 guicang-devices
REAL="$BACKUPS/guicang-devices"
[ -d "$REAL" ] || { log "设备目录不存在：$REAL"; exit 0; }

# --- 投影授权目录 ---
AUTH="${TRIM_DATA_ACCESSIBLE_PATHS:-}"
[ -z "$AUTH" ] && { log "TRIM_DATA_ACCESSIBLE_PATHS 为空，跳过投影"; exit 0; }

printf '%s\n' "$AUTH" | tr ':' '\n' | while IFS= read -r src; do
    [ -z "$src" ] && continue
    [ -d "$src" ] || continue
    # 排除备份根及其祖先/子孙（避免递归投影备份给自己）
    case "$src" in
        "$SHARE_ROOT"|"$SHARE_ROOT"/*|"$BACKUPS"|"$BACKUPS"/*) continue;;
    esac
    case "$SHARE_ROOT/" in
        "$src"/*) continue;;
    esac
    name="$(basename "$src")"
    for dev in "$REAL"/*/; do
        [ -d "$dev" ] || continue
        link="$dev$name"
        if [ -e "$link" ] || [ -L "$link" ]; then
            :  # 同名已存在，跳过
        else
            ln -s "$src" "$link" 2>/dev/null && log "投影 $(basename "$dev")/$name -> $src" \
                || log "投影失败：$link -> $src"
        fi
    done
done

# --- smb.conf 开 wide links + follow symlinks ---
SMB="$VAR/state/receivers/original/samba/smb.conf"
if [ -f "$SMB" ]; then
    need_reload=0
    grep -q '^[[:space:]]*wide links = yes' "$SMB" || {
        sed -i 's/^[[:space:]]*wide links = .*/wide links = yes/' "$SMB"
        grep -q 'wide links' "$SMB" || sed -i '/^\[global\]/a wide links = yes' "$SMB"
        need_reload=1
    }
    grep -q '^[[:space:]]*follow symlinks = yes' "$SMB" || {
        sed -i 's/^[[:space:]]*follow symlinks = .*/follow symlinks = yes/' "$SMB"
        grep -q 'follow symlinks' "$SMB" || sed -i '/^\[global\]/a follow symlinks = yes' "$SMB"
        need_reload=1
    }
    if [ "$need_reload" = 1 ]; then
        log "smb.conf 已更新，重载 smbd"
        smbd_pid="$(pgrep -f 'smbd --foreground' | head -1 || :)"
        [ -n "$smbd_pid" ] && kill -HUP "$smbd_pid" 2>/dev/null || :
    fi
fi

# --- 延迟二次校正（2026-12-22）---
# guicang 每次启动会在服务就绪后重写 smb.conf，把 wide links/follow symlinks
# 改回 no；本钩子跑在它之前，会被覆盖。这里起一个后台任务，稍后重新校正。
# 同一时间只允许一个后台任务（用锁文件防重复）。
LOCK="$VAR/.link-share-late.lock"
if [ -f "$SMB" ] && [ ! -f "$LOCK" ]; then
    : > "$LOCK" 2>/dev/null || :
    ( sleep 20
      for i in 1 2 3; do
          ch=0
          grep -q '^[[:space:]]*wide links = yes' "$SMB" || {
              sed -i 's/^[[:space:]]*wide links = .*/wide links = yes/' "$SMB"
              grep -q 'wide links' "$SMB" || sed -i '/^\[global\]/a wide links = yes' "$SMB"
              ch=1
          }
          grep -q '^[[:space:]]*follow symlinks = yes' "$SMB" || {
              sed -i 's/^[[:space:]]*follow symlinks = .*/follow symlinks = yes/' "$SMB"
              grep -q 'follow symlinks' "$SMB" || sed -i '/^\[global\]/a follow symlinks = yes' "$SMB"
              ch=1
          }
          if [ "$ch" = 1 ]; then
              log "延迟校正：smb.conf 已被重写，已改回 wide links/follow symlinks = yes"
              sp="$(pgrep -f 'smbd --foreground' | head -1 || :)"
              [ -n "$sp" ] && kill -HUP "$sp" 2>/dev/null || :
          fi
          sleep 15
      done
      rm -f "$LOCK" 2>/dev/null || :
    ) >/dev/null 2>&1 &
fi

log "投影收敛完成"
