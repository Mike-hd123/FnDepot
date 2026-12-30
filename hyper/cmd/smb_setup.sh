#!/bin/bash
# smb_setup.sh — SMB 共享 XiaomiStorage 的安装/升级/配置共用段
# （2026-12-28 抽出；2026-12-30 按 1.4.1 审核驳回整改：**完全不碰 /etc/samba**）。
#
# 审核驳回原文：应用以普通应用用户权限运行，无法把 include 与 smb ports 写入系统
# Samba 配置……请改用平台支持的系统共享/授权机制或明确由管理员通过系统设置配置，
# 避免普通权限回调依赖系统配置文件写入。
#
# 整改后的做法：应用自带一个私有 smbd 实例（tools/lyra-smb.sh），监听 1445，
# 配置文件与 passdb 全部落在应用数据目录。本脚本只准备这个私有实例要 include 的东西：
#
#   ${TRIM_PKGVAR}/smb-xiaomi.conf   include 链入口（本脚本写）
#   ${TRIM_PKGVAR}/shares/%U.conf    每个 fnOS 用户一个共享段（运行时按用户生成）
#
# 系统 smbd 与 /etc/samba 在本模式下与本应用无关：安装/升级既不读也不写，
# 因此不需要管理员做任何系统配置，也不存在「宣称成功但实际写不进去」的情况。
#
# 为什么共享段用 %U 而不是 %Y：私有 smbd 下 %Y 在启动时就展开成 0.conf
# （实测连接报 BAD_NETWORK_NAME），%U 才按会话用户名展开。
#
# 调用方须先定义：TRIM_PKGVAR、LOG。
smb_setup() {
    local ours="${TRIM_PKGVAR}/smb-xiaomi.conf"
    [ -d "${TRIM_PKGVAR}" ] || return 0

    # 应用自己的 include 链（属主应用，运行时也能改，不需要 root）
    mkdir -p "${TRIM_PKGVAR}/shares" 2>/dev/null || true
    chmod 700 "${TRIM_PKGVAR}/shares" 2>/dev/null || true
    {
        echo "# 由 cmd/install_callback / upgrade_callback / config_callback 生成；属主应用，可随时改。"
        echo "# 每个 fnOS 用户一个共享段，放在 shares/用户名.conf；%U = 连接账号用户名。"
        echo "# samba 在每次连接时展开 %U 并重读，所以应用改完立即生效、不需要 reload。"
        printf 'include = %s/shares/%%U.conf\n' "${TRIM_PKGVAR}"
    } > "${ours}.tmp" && mv "${ours}.tmp" "$ours" \
        && chmod 600 "$ours"
    echo "smb: 私有 smbd include -> ${TRIM_PKGVAR}/shares/%U.conf" >> "$LOG"
}
