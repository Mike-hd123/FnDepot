# lib/share-root.sh — 澎湃备份「备份根目录」自动定位（被 apply/revert/mount-share 复用）
#
# 补丁包里不允许写死任何账号相关的路径（形如 `<某账号>-<数字>-<哈希>`），
# 所以这里从应用自己的状态文件反推，其次才按目录名扫描兜底。
#
# 优先级：
#   1. 环境变量 PENGPAI_SHARE_ROOT
#   2. 应用状态文件里的 localRoot（去掉末尾的 backups/）
#   3. 扫描 /vol*/<uid>/PengpaiBackup/*/backups

# 应用数据目录（只含应用名，不含任何账号信息）
PENGPAI_STATE_DIR="${PENGPAI_STATE_DIR:-/vol1/@appdata/pengpai.yueqihe/state}"

_pengpai_strip_backups() {
    # /x/y/backups -> /x/y ；其它形态原样返回
    local p="$1"
    case "$p" in
        */backups) printf '%s' "${p%/backups}" ;;
        */backups/) printf '%s' "${p%/backups/}" ;;
        *) printf '%s' "$p" ;;
    esac
}

_pengpai_from_state() {
    local f
    for f in "$PENGPAI_STATE_DIR/storage-runtime.json" \
             "$PENGPAI_STATE_DIR/receivers"/*/storage-runtime.json; do
        [ -f "$f" ] || continue
        local root
        root="$(sed -n 's/.*"localRoot"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$f" 2>/dev/null | head -1)"
        [ -n "$root" ] || continue
        root="$(_pengpai_strip_backups "$root")"
        [ -d "$root" ] || continue
        printf '%s' "$root"
        return 0
    done
    return 1
}

_pengpai_scan() {
    local cand
    for cand in /vol*/[0-9]*/[Pp]engpai[Bb]ackup/*/backups; do
        [ -d "$cand" ] || continue
        printf '%s' "$(dirname "$cand")"
        return 0
    done
    return 1
}

pengpai_share_root() {
    if [ -n "${PENGPAI_SHARE_ROOT:-}" ]; then
        printf '%s' "$PENGPAI_SHARE_ROOT"
        return 0
    fi
    pengpai_share_root_cached="${PENGPAI_SHARE_ROOT_CACHED:-}"
    if [ -n "$pengpai_share_root_cached" ]; then
        printf '%s' "$pengpai_share_root_cached"
        return 0
    fi
    local root
    root="$(_pengpai_from_state)" || root="$(_pengpai_scan)" || return 1
    printf '%s' "$root"
}
