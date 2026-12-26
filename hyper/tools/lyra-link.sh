#!/bin/bash
# lyra-link.sh — 授权目录投影：把系统授权目录软链到每台手机设备目录下
#
# 语义：手机文件管理器只显示「不带点的子目录」，所以把授权目录投影成
#   <storage-root>/guicang-devices/<设备>/<授权目录名> -> <授权目录>
# 软链目标必须在系统授权列表内，否则 DFS 存储层会按逃逸拒绝。
#
# 幂等：已存在同名（文件/软链）跳过；每次授权变更或应用启动调用一次。
# 用法：bash tools/lyra-link.sh [--quiet]
set -uo pipefail

QUIET=0
[ "${1:-}" = "--quiet" ] && QUIET=1
VAR_DIR="${TRIM_PKGVAR:-${VAR_DIR:-/var/apps/mike-hyper/var}}"
APP_DIR="${TRIM_APPDEST:-${APP_DIR:-/usr/local/apps/@appcenter/mike-hyper}}"
STORAGE="$VAR_DIR/lyra-storage.json"
LOG="${MH_LINK_LOG:-${MH_LOG_DIR:-$VAR_DIR}/link.log}"

log() { [ "$QUIET" = 1 ] || { mkdir -p "$(dirname "$LOG")" 2>/dev/null; echo "[$(date '+%F %T')] $*" >> "$LOG"; }; }

# 多用户：MH_LINK_ROOT / MH_LINK_PATHS 由 console.py 按 fnOS 用户注入
# （各自的备份根 + 该用户授权目录）；不注入时沿用旧行为（全局 localRoot）。
if [ -n "${MH_LINK_ROOT:-}" ]; then
    ROOT="${MH_LINK_ROOT%/}"
    ACCOUNT=""
    AUTH="${MH_LINK_PATHS:-}"
else
[ -f "$STORAGE" ] || { log "缺 storage 配置：$STORAGE"; exit 0; }

# localRoot 就是 SMB 共享根；设备目录在它下面
ROOT=$(python3 - "$STORAGE" <<'PY' 2>/dev/null
import json,sys
d=json.load(open(sys.argv[1]))
print(d.get('localRoot',''))
PY
)
[ -n "$ROOT" ] || { log "storage 配置里没有 localRoot"; exit 0; }

ACCOUNT=$(python3 - "$STORAGE" <<'INNER' 2>/dev/null
import json,sys
print(json.load(open(sys.argv[1])).get("accountFolder",""))
INNER
)
AUTH="${TRIM_DATA_ACCESSIBLE_PATHS:-}"
fi

DEVICES="$ROOT/device"
[ -n "$ACCOUNT" ] && DEVICES="$ROOT/$ACCOUNT/device"
[ -d "$DEVICES" ] || DEVICES="$ROOT/guicang-devices"
[ -d "$DEVICES" ] || DEVICES="$ROOT/.guicang-devices"
[ -d "$DEVICES" ] || { log "设备目录不存在：$DEVICES"; exit 0; }

[ -z "$AUTH" ] && { log "TRIM_DATA_ACCESSIBLE_PATHS 为空，跳过投影"; exit 0; }

printf '%s\n' "$AUTH" | tr ':' '\n' | while IFS= read -r src; do
    [ -z "$src" ] && continue
    src="${src%/}"
    [ -d "$src" ] || continue
    # 排除备份根（账号目录 / localRoot / 上级）及其祖先/子孙，防止投影循环
    skip=0
    for base in "$ROOT" "$(dirname "$ROOT")" "$(dirname "$(dirname "$ROOT")")"; do
        [ -n "$base" ] || continue
        case "$src" in "$base"|"$base"/*) skip=1; break ;; esac
        case "$base/" in "$src"/*) skip=1; break ;; esac
    done
    [ "$skip" = 1 ] && continue
    name="$(basename "$src")"
    for dev in "$DEVICES"/*/; do
        [ -d "$dev" ] || continue
        link="${dev%/}/$name"
        if [ -e "$link" ] || [ -L "$link" ]; then
            continue
        fi
        if ln -s "$src" "$link" 2>/dev/null; then
            log "投影 $(basename "$dev")/$name -> $src"
        else
            log "投影失败：$link -> $src"
        fi
    done
done

log "投影完成（设备目录：$DEVICES）"
exit 0
