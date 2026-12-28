#!/bin/bash
# lyra-link.sh — 授权目录投影：把系统授权目录软链到每台手机设备目录下
#
# 语义：手机文件管理器只显示「不带点的子目录」，所以把授权目录投影成
#   <storage-root>/guicang-devices/<设备>/<授权目录名> -> <授权目录>
# 软链目标必须在系统授权列表内，否则 DFS 存储层会按逃逸拒绝。
#
# 幂等：已存在同名（文件/软链）跳过；每次授权变更或应用启动调用一次。
# 排除：备份根（防止循环）、监控录像存储根（不给手机经软链看到/删除录像）。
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
# 全局模式：按「备份根 = 本 ROOT」的用户自己的文件管理授权目录投影。
# 不能直接用 TRIM_DATA_ACCESSIBLE_PATHS：监控选目录也会写进它，但那些不是
# 文件管理授权目录（2026-12-28 修：/vol2/1000/videos 曾被投影给手机）。
AUTH=$(python3 - "$VAR_DIR" "$ROOT" <<'PY' 2>/dev/null
import glob, json, os, sys
var, root = sys.argv[1], sys.argv[2].rstrip('/')
out = []
for f in sorted(glob.glob(os.path.join(var, 'users', '*', 'profile.json'))):
    d = os.path.dirname(f)
    try:
        p = json.load(open(f, encoding='utf-8'))
    except Exception:
        continue
    folders = [str(x).rstrip('/') for x in (p.get('folders') or []) if str(x).startswith('/')]
    broot = ''
    try:
        s = json.load(open(os.path.join(d, 'settings.json'), encoding='utf-8'))
        b = s.get('backup') if isinstance(s.get('backup'), dict) else {}
        broot = str(b.get('path') or s.get('backupPath') or '').rstrip('/')
    except Exception:
        pass
    if not broot:
        for c in folders:
            if os.path.isdir(c):
                broot = c
                break
    if broot == root:
        for c in folders:
            if c not in out:
                out.append(c)
print(':'.join(out))
PY
)
[ -n "$AUTH" ] || AUTH="${TRIM_DATA_ACCESSIBLE_PATHS:-}"
fi

DEVICES="$ROOT/device"
[ -n "$ACCOUNT" ] && DEVICES="$ROOT/$ACCOUNT/device"
[ -d "$DEVICES" ] || DEVICES="$ROOT/guicang-devices"
[ -d "$DEVICES" ] || DEVICES="$ROOT/.guicang-devices"
[ -d "$DEVICES" ] || { log "设备目录不存在：$DEVICES"; exit 0; }

# 监控录像存储根（users/*/camera.json 的 storageRoot）：不投影，也不允许经软链删录像
CAM_ROOTS=$(python3 - "$VAR_DIR" <<'PY' 2>/dev/null
import glob, json, os, sys
out = []
for f in sorted(glob.glob(os.path.join(sys.argv[1], 'users', '*', 'camera.json'))):
    try:
        d = json.load(open(f, encoding='utf-8'))
    except Exception:
        continue
    r = str(d.get('storageRoot') or '').rstrip('/')
    if r.startswith('/') and r not in out:
        out.append(r)
print('\n'.join(out))
PY
)

is_cam() {
    # $1 路径：是否落在某个监控根内（含相等）
    local p="$1" c
    while IFS= read -r c; do
        [ -z "$c" ] && continue
        case "$p" in "$c"|"$c"/*) return 0 ;; esac
    done <<< "$CAM_ROOTS"
    return 1
}

# 清理遗留软链：指向监控根、或指向「授权了但不属于文件管理列表」的目录（如监控选过的 videos）
for dev in "$DEVICES"/*/; do
    [ -d "$dev" ] || continue
    for link in "${dev%/}"/*; do
        [ -L "$link" ] || continue
        tgt="$(readlink -f "$link" 2>/dev/null || true)"
        [ -n "$tgt" ] || continue
        drop=0
        if is_cam "$tgt"; then
            drop=1
        else
            while IFS= read -r a; do
                [ -z "$a" ] && continue
                a="${a%/}"
                case "$tgt" in "$a"|"$a"/*)
                    case ":$AUTH:" in *":$a:"*) ;; *) drop=1 ;; esac
                    ;;
                esac
            done <<< "$(printf '%s\n' "${TRIM_DATA_ACCESSIBLE_PATHS:-}" | tr ':' '\n')"
        fi
        if [ "$drop" = 1 ]; then
            rm -f "$link" && log "移除软链：$link -> $tgt"
        fi
    done
done

[ -z "$AUTH" ] && { log "没有可投影的文件管理授权目录（设备目录：$DEVICES）"; exit 0; }

printf '%s\n' "$AUTH" | tr ':' '\n' | while IFS= read -r src; do
    [ -z "$src" ] && continue
    src="${src%/}"
    [ -d "$src" ] || continue
    # 排除备份根（账号目录 / localRoot）及其祖先/子孙，防止投影循环；
    # 但备份根父目录下的兄弟目录（如 /vol2/1000/download）是正常授权目录，不能一并排除
    skip=0
    case "$src" in "$ROOT"|"$ROOT"/*) skip=1 ;; esac
    case "$ROOT" in "$src"|"$src"/*) skip=1 ;; esac
    [ "$skip" = 1 ] && continue
    # 排除监控录像目录（它自己、它的上下级）
    if is_cam "$src"; then continue; fi
    while IFS= read -r cam; do
        [ -z "$cam" ] && continue
        case "$cam" in "$src"|"$src"/*) skip=1 ;; esac
    done <<< "$CAM_ROOTS"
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
