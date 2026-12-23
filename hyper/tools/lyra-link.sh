#!/usr/bin/env bash
# lyra-link.sh — 授权目录投影到每台设备目录（自研栈版，替代旧补丁 link-share.sh）
#
# 作用：把应用的授权目录（RECEIVE_DIR，及可选的 TRIM_DATA_ACCESSIBLE_PATHS）
#       以软链形式投影到 backups/guicang-devices/<每台设备>/<basename> 下，
#       让手机在每台设备目录里都能看到并管理这些目录。
#
# 幂等：同名软链已存在则跳过；排除备份根自身及其祖先/子孙，避免递归投影。
# 触发：随 lyra-kcp 子服务启动调用一次；并由现有 cron 链定时检查（新授权/新设备自动补）。
# 不碰 .AllBackup：只增软链，从不删改任何真实目录。
set -uo pipefail

VAR_DIR="${TRIM_PKGVAR:-/var/apps/mike-hyper/var}"
ENV_FILE="${VAR_DIR}/env"
STORAGE="${VAR_DIR}/lyra-storage.json"
LOG_DIR="${LYRA_LOG_DIR:-${VAR_DIR}}"
LOG="${LOG_DIR}/lyra-link.log"

log() { printf '%s %s\n' "$(date '+%m-%d %H:%M:%S')" "$*" >> "$LOG" 2>/dev/null || :; }

# 从 storage 配置读 localRoot，定位备份根
[ -f "$STORAGE" ] || exit 0
LOCALROOT="$(python3 -c "import json; print(json.load(open('$STORAGE')).get('localRoot',''))" 2>/dev/null)" || exit 0
# 影子目录跟着备份根走：REAL = <备份根>/guicang-devices（任意 localRoot 都适用）
[ -n "$LOCALROOT" ] || exit 0
BACKUPS="$LOCALROOT"
SHARE_ROOT="$(dirname "$LOCALROOT")"
REAL="${BACKUPS}/guicang-devices"
if [ ! -d "$REAL" ]; then
  mkdir -p "$REAL" 2>/dev/null || { log "无法创建影子目录 $REAL（权限不足）"; exit 0; }
fi

# 授权目录集合：优先取 fnOS 开放 API（trim.file.getSharedAccessibleFolders，与界面同源），
# 取不到再退回 env（RECEIVE_DIR + TRIM_DATA_ACCESSIBLE_PATHS）。
AUTH_LIST=""
APP_DIR="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)"
if [ -n "$APP_DIR" ] && [ -d "${APP_DIR}/server" ]; then
  AUTH_LIST="$(python3 - "${APP_DIR}/server" <<'PYEOF' 2>/dev/null
import sys
sys.path.insert(0, sys.argv[1])
try:
    import trim_api
    print(':'.join(trim_api.shared_folders()))
except Exception:
    pass
PYEOF
)"
fi
if [ -z "$AUTH_LIST" ]; then
  [ -f "$ENV_FILE" ] && AUTH_LIST="$(grep -E '^RECEIVE_DIR=' "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2-)"
  [ -n "${TRIM_DATA_ACCESSIBLE_PATHS:-}" ] && AUTH_LIST="${AUTH_LIST}:${TRIM_DATA_ACCESSIBLE_PATHS}"
fi
[ -z "$AUTH_LIST" ] && { log "无授权目录，跳过"; exit 0; }

changed=0
printf '%s\n' "$AUTH_LIST" | tr ':' '\n' | while IFS= read -r src; do
  [ -z "$src" ] && continue
  [ -d "$src" ] || continue
  # 排除备份根自身及祖先/子孙，避免把备份投影给自己
  case "$src" in
    "$SHARE_ROOT"|"$SHARE_ROOT"/*|"$BACKUPS"|"$BACKUPS"/*) continue;;
  esac
  case "$SHARE_ROOT/" in "$src"/*) continue;; esac
  name="$(basename "$src")"
  for dev in "$REAL"/*/; do
    [ -d "$dev" ] || continue
    link="${dev}${name}"
    if [ -e "$link" ] || [ -L "$link" ]; then continue; fi
    if ln -s "$src" "$link" 2>/dev/null; then
      log "投影 $(basename "$dev")/$name -> $src"
      changed=1
    else
      log "投影失败：$link -> $src"
    fi
  done
done

# 清理：撤销授权后，把指向失效目标的软链删掉（只动 $REAL 下的软链，且不在保留集里才删）
if [ -d "$REAL" ]; then
  for dev in "$REAL"/*/; do
    [ -d "$dev" ] || continue
    for l in "$dev"*; do
      [ -L "$l" ] || continue
      tgt="$(readlink "$l" 2>/dev/null)" || continue
      [ -n "$tgt" ] || continue
      if ! printf '%s\n' "$AUTH_LIST" | tr ':' '\n' | grep -Fxq -- "$tgt"; then
        rm -f -- "$l" && log "撤销投影 $(basename "$dev")/$(basename "$l")"
      fi
    done
  done
fi

# 软链属主保持本应用用户即可：系统 smbd 以 force user 跟随到目标文件，软链属主不影响访问。
# （原 chown -h 需要 root，且与新方案无关，故移除。）

[ "$changed" = 1 ] && log "投影收敛完成（新增）" || :
exit 0
