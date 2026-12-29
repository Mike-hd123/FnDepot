#!/bin/bash
# smb_setup.sh — SMB 共享 XiaomiStorage 的安装/升级共用段（2026-12-28 抽出）。
#
# 手机端只认共享名 XiaomiStorage，且要按 fnOS 用户隔离路径，所以：
#   段本身 → ${TRIM_PKGVAR}/smb-xiaomi.conf（属主应用，应用自己也能改）
#   只往 /etc/samba/smb.custom.conf 写一行 include（安装/升级时一次，幂等）
# 不能把段写进 /etc/samba/users/<uid>.share.conf —— share_service 每次重启都整份重写它。
# path 用 %Y（fnOS 给 samba 的扩展 = 连接账号 uid），所以每个用户自动落到 /vol<N>/<uid>/...
# 本函数以 root 执行（安装/升级/配置回调），负责写文件 + reload；运行时应用是 package，只读。
#
# 调用方须先定义：TRIM_PKGVAR、LOG、SHARE_ROOT（数据根兜底）。
# 以前只有 install_callback 有这段，升级后 include 链丢了 SMB 共享就没了（P1#7）。
smb_setup() {
    local conf="/etc/samba/smb.custom.conf"
    local ours="${TRIM_PKGVAR}/smb-xiaomi.conf"
    local inc="include = ${ours}"
    local root="" tpl="" out="" seg cur=""
    [ -d "${TRIM_PKGVAR}" ] || return 0
    # 数据根：优先 lyra-storage.json 的 localRoot（应用实际在用），退回 data-share
    if [ -f "${TRIM_PKGVAR}/lyra-storage.json" ]; then
        root="$(sed -n 's/.*"localRoot"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
                "${TRIM_PKGVAR}/lyra-storage.json" 2>/dev/null | head -1)"
    fi
    [ -n "$root" ] || root="${SHARE_ROOT:-}"
    # 模板：路径里「目录名 == 该目录属主 uid」的那一段换成 %Y
    if [ -n "$root" ]; then
        local IFS='/'
        for seg in $root; do
            [ -z "$seg" ] && continue
            cur="${cur}/${seg}"
            if [ "$(stat -c %u "$cur" 2>/dev/null)" = "$seg" ]; then
                out="${out}/%Y"
            else
                out="${out}/${seg}"
            fi
        done
        unset IFS
        tpl="$out"
    fi
    [ -n "${tpl:-}" ] || tpl="${SHARE_ROOT:-/var/apps/mike-hyper/shares/mike-hyper}/backup/%Y"
    echo "smb: dataRoot=${root:-?} template=${tpl}" >> "$LOG"

    # ① custom.conf 里只留一行 include（已有就不动，避免重复堆叠）
    if [ -f "$conf" ] && ! grep -qxF "$inc" "$conf" 2>/dev/null; then
        cp -a "$conf" "${conf}.bak_$(date +%Y%m%d_%H%M%S)" 2>/dev/null || true
        _werr="$(printf '\n# 澎湃互联：SMB 共享由应用维护，这里只放一行 include（见 smb-xiaomi.conf）\n%s\n' "$inc" >> "$conf" 2>&1)" \
            || true
        # run-as=package 的包回调不一定是 root（2026-12-28 NUC7 实测写不进 /etc/samba）。
        # 回调环境恰好配了免密 sudo 就再试一次；没有就落到下面的复核 WARN。
        if ! grep -qxF "$inc" "$conf" 2>/dev/null; then
            printf '\n# 澎湃互联：SMB 共享由应用维护，这里只放一行 include（见 smb-xiaomi.conf）\n%s\n' "$inc" \
                | sudo -n tee -a "$conf" >/dev/null 2>&1 \
                || echo "WARN: 写 $conf 失败（SMB 隔离不生效）：${_werr:-未知错误}" >> "$LOG"
        fi
    fi
    # 写完复核：2026-12-27 实测过「静默失败」——手机端表现为共享不存在，
    # 但日志里只有一句 WARN，排查很费劲。这里把最终状态明确记下来。
    if grep -qxF "$inc" "$conf" 2>/dev/null; then
        echo "smb: custom.conf include 已在位" >> "$LOG"
    else
        echo "WARN: custom.conf 仍缺 include 行（手机端会看不到 XiaomiStorage 共享）" >> "$LOG"
        echo "WARN: 修复（管理员 SSH 执行一次）：printf '\\n%s\\n' '$inc' | sudo tee -a $conf" >> "$LOG"
    fi

    # ①b 1445 是小米智能存储固定端口：系统 smbd 必须也监听它（`smb ports = 445 1445`）。
    #     低权回调写不了 /etc/samba 时，由应用侧本机转发 1445→445 兜底（tools/lyra-smb.sh）。
    if [ -f "$conf" ] && ! grep -qE '^[[:space:]]*smb[[:space:]]+ports[[:space:]]*=' "$conf" 2>/dev/null; then
        _ptmp="$(mktemp)"
        awk 'BEGIN{done=0} {print} /^\[global\][[:space:]]*$/ && !done {print "\tsmb ports = 445 1445"; done=1}' \
            "$conf" > "$_ptmp" 2>/dev/null
        if [ -s "$_ptmp" ] && grep -q 'smb ports' "$_ptmp" 2>/dev/null; then
            cp -a "$conf" "${conf}.bak_$(date +%Y%m%d_%H%M%S)" 2>/dev/null || true
            if ! cat "$_ptmp" > "$conf" 2>/dev/null; then
                sudo -n cp "$_ptmp" "$conf" 2>/dev/null || true
            fi
        fi
        rm -f "$_ptmp" 2>/dev/null || true
    fi
    if grep -qE '^[[:space:]]*smb[[:space:]]+ports[[:space:]]*=' "$conf" 2>/dev/null; then
        echo "smb: smb ports 已在位（1445 由系统 smbd 监听）" >> "$LOG"
    else
        echo "WARN: $conf 缺少 smb ports = 445 1445（1445 由应用本机转发兜底）" >> "$LOG"
    fi

    # ② 写 include 链（应用可维护的那份）：smb-xiaomi.conf 只放一行 include，
    #    真正的共享段由应用按用户生成在 shares/UID.conf（共享名固定 XiaomiStorage，
    #    小米生态按名字接入）。这样运行时改共享不需要 root、也不用重跑本脚本。
    mkdir -p "${TRIM_PKGVAR}/shares" 2>/dev/null || true
    chown mike-hyper:mike-hyper "${TRIM_PKGVAR}/shares" 2>/dev/null || true
    chmod 700 "${TRIM_PKGVAR}/shares" 2>/dev/null || true
    {
        echo "# 由 cmd/install_callback / upgrade_callback / config_callback 生成；属主 mike-hyper，应用可改。"
        echo "# 每个 fnOS 用户一个共享段，放在 shares/UID.conf；%Y = 连接账号的 uid。"
        echo "# samba 在每次连接时展开 %Y 并重读，所以应用改完立即生效、不需要 reload。"
        printf 'include = %s/shares/%%Y.conf\n' "${TRIM_PKGVAR}"
    } > "${ours}.tmp" && mv "${ours}.tmp" "$ours" \
        && chown mike-hyper:mike-hyper "$ours" 2>/dev/null \
        && chmod 600 "$ours"
    echo "smb: include -> ${TRIM_PKGVAR}/shares/%Y.conf" >> "$LOG"

    # ③ 清历史遗留：系统 <uid>.share.conf 里若还有 [XiaomiStorage]，会盖住我们按用户
    #    生成的段（系统 include 排在后面）。只删这一段，文件其余内容原样保留。
    for uf in /etc/samba/users/*.share.conf; do
        [ -f "$uf" ] || continue
        grep -q '^\[XiaomiStorage\]' "$uf" 2>/dev/null || continue
        cp -a "$uf" "${uf}.bak_$(date +%Y%m%d_%H%M%S)" 2>/dev/null || true
        awk 'BEGIN{skip=0} /^\[/{skip=($0 ~ /^\[XiaomiStorage\]/)} !skip{print}' "$uf" > "${uf}.new" \
            && cat "${uf}.new" > "$uf" && rm -f "${uf}.new"
        echo "smb: 已清掉 ${uf} 里的旧 [XiaomiStorage] 段" >> "$LOG"
    done

    # ④ 让 smbd 重读（应用自己没权限做这件事，所以放在 root 回调里）
    smbcontrol smbd reload-config 2>/dev/null || echo "WARN: smbcontrol reload 失败" >> "$LOG"
    echo "smb: XiaomiStorage 段由应用按用户生成（${TRIM_PKGVAR}/shares/UID.conf）" >> "$LOG"
}
