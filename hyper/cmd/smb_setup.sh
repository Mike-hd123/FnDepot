#!/bin/bash
# smb_setup.sh — SMB 共享 XiaomiStorage 的安装/升级共用段
# （2026-12-28 抽出；2026-12-30 按 1.4.1 审核驳回整改：**不再写系统 Samba 配置**）。
#
# 审核驳回原文：应用以普通应用用户权限运行，无法把 include 与 smb ports 写入系统
# Samba 配置……请改用平台支持的系统共享/授权机制或明确由管理员通过系统设置配置，
# 避免普通权限回调依赖系统配置文件写入。
#
# 现在的分工：
#   应用自己那份 → ${TRIM_PKGVAR}/smb-xiaomi.conf（属主应用，运行时也能改）
#   共享段         → 应用按用户生成在 ${TRIM_PKGVAR}/shares/UID.conf
#   系统那份       → **只检测、不写**。缺了就给一条管理员可复制的命令，写进日志。
#
# 为什么不能写 /etc/samba/users/<uid>.share.conf —— share_service 每次重启都整份重写它。
# 为什么现在也不写 smb.custom.conf —— 应用是 run-as=package 的普通用户，写进去就是
# 「宣称成功但实际失败」，正是本次被驳回的原因；拿不到权限时把差距明确暴露出来。
#
# 调用方须先定义：TRIM_PKGVAR、LOG、SHARE_ROOT（数据根兜底）。
smb_setup() {
    local conf="/etc/samba/smb.custom.conf"
    local ours="${TRIM_PKGVAR}/smb-xiaomi.conf"
    local inc="include = ${ours}"
    local root="" tpl="" seg cur="" out=""
    [ -d "${TRIM_PKGVAR}" ] || return 0

    # 数据根：优先 lyra-storage.json 的 localRoot（应用实际在用），退回 data-share
    if [ -f "${TRIM_PKGVAR}/lyra-storage.json" ]; then
        root="$(sed -n 's/.*"localRoot"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
                "${TRIM_PKGVAR}/lyra-storage.json" 2>/dev/null | head -1)"
    fi
    [ -n "$root" ] || root="${SHARE_ROOT:-}"
    # 模板：路径里「目录名 == 该目录属主 uid」的那一段换成 %Y。
    # 仅用于日志展示（系统 smbd 模式的路径写法）；私有 smbd 模式下实际共享路径
    # 由 users_map.share_path 逐用户算出，写进 shares/<用户名>.conf。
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

    # ① 系统 include 链：只检测、不写。缺了就给一条管理员可复制的命令。
    if [ -f "$conf" ] && grep -qxF "$inc" "$conf" 2>/dev/null; then
        echo "smb: custom.conf include 已在位" >> "$LOG"
    else
        echo "WARN: 系统 Samba 未包含应用配置（$conf 缺 include 行；应用无权限写该文件）" >> "$LOG"
        echo "WARN: 需管理员执行一次：" >> "$LOG"
        echo "WARN:   printf '\\n# 澎湃互联\\n%s\\n' '$inc' | sudo tee -a $conf" >> "$LOG"
        echo "WARN:   smbcontrol smbd reload-config" >> "$LOG"
    fi

    # ①b 1445 是小米智能存储固定端口：系统 smbd 得也监听它。
    #     应用侧始终有 1445->445 的本机转发兜底（tools/lyra-smb.sh），所以这里只提示。
    if [ -f "$conf" ] && grep -qE '^[[:space:]]*smb[[:space:]]+ports[[:space:]]*=' "$conf" 2>/dev/null; then
        echo "smb: smb ports 已在位（1445 由系统 smbd 监听）" >> "$LOG"
    else
        echo "WARN: $conf 缺 smb ports = 445 1445；应用侧 1445->445 转发兜底仍然可用" >> "$LOG"
    fi

    # ② 写应用自己的 include 链（应用目录，可随时改，不需要 root）
    mkdir -p "${TRIM_PKGVAR}/shares" 2>/dev/null || true
    chown mike-hyper:mike-hyper "${TRIM_PKGVAR}/shares" 2>/dev/null || true
    chmod 700 "${TRIM_PKGVAR}/shares" 2>/dev/null || true
    {
        echo "# 由 cmd/install_callback / upgrade_callback / config_callback 生成；属主 mike-hyper，应用可改。"
        # 2026-12-30 起统一用 %U（连接账号用户名）。私有 smbd 下 %Y 运行时不展开
        # （实测：启动时变成 0.conf，连接报 BAD_NETWORK_NAME），%U 才按会话展开。
        echo "# 每个 fnOS 用户一个共享段，放在 shares/<用户名>.conf；%U = 连接账号用户名。"
        echo "# samba 在每次连接时展开 %U 并重读，所以应用改完立即生效、不需要 reload。"
        printf 'include = %s/shares/%%U.conf\n' "${TRIM_PKGVAR}"
    } > "${ours}.tmp" && mv "${ours}.tmp" "$ours" \
        && chown mike-hyper:mike-hyper "$ours" 2>/dev/null \
        && chmod 600 "$ours"
    echo "smb: include -> ${TRIM_PKGVAR}/shares/%U.conf" >> "$LOG"

    # ③ 系统 users/*.share.conf 里若还留着旧 [XiaomiStorage]，会盖住我们按用户生成的段
    #    （系统 include 排在后面）。只检测 + 提示，不再代管理员改系统文件。
    local stale=0 uf
    for uf in /etc/samba/users/*.share.conf; do
        [ -f "$uf" ] || continue
        if grep -q '^\[XiaomiStorage\]' "$uf" 2>/dev/null; then
            stale=$((stale+1))
            echo "WARN: ${uf} 里还有旧 [XiaomiStorage] 段，会盖住应用配置；建议管理员删除该段" >> "$LOG"
        fi
    done
    [ "$stale" -gt 0 ] && echo "WARN: 共 ${stale} 个系统 share.conf 含旧段" >> "$LOG"

    # ④ 让 smbd 重读（有权限才做得到；失败不影响应用自己那套 include 链）
    smbcontrol smbd reload-config 2>/dev/null || true
    echo "smb: XiaomiStorage 段由应用按用户生成（${TRIM_PKGVAR}/shares/UID.conf）" >> "$LOG"
}
