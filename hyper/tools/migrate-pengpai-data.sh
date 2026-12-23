#!/usr/bin/env bash
# migrate-pengpai-data.sh — 澎湃→澎湃互联 存量数据一次性迁移（目录名去点前缀）
#
# 背景：澎湃用 .guicang-devices（点前缀，手机浏览视图不可见）；自研栈用
# guicang-devices（无点，手机可见——这是刻意的改进）。本脚本把存量设备目录
# 平移过去。手机备份 App 不感知目录名（路径经 getPathInfo 按设备号动态定位），
# 配对信任按 DID 存在手机侧，不受影响。
#
# 幂等：目标已存在且源不存在时直接跳过。--rollback 一键还原。
#
# 如何测试:
#   演练（不动数据）: bash migrate-pengpai-data.sh --root <storage根> --dry-run
#   真机前提: 澎湃已停止（appcenter-cli stop pengpai.yueqihe）
#   执行后验证: ls <storage根>/guicang-devices/ 应看到原有设备目录；
#              手机文件管理器刷新 → 设备目录下能看到历史备份内容。
set -euo pipefail

ROOT=""
DRY=0
ROLLBACK=0
while [ $# -gt 0 ]; do
  case "$1" in
    --root) ROOT="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --rollback) ROLLBACK=1; shift ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done
[ -n "$ROOT" ] || { echo "用法: $0 --root <storage根> [--dry-run|--rollback]" >&2; exit 2; }
[ -d "$ROOT" ] || { echo "storage 根不存在: $ROOT" >&2; exit 1; }

SRC="$ROOT/.guicang-devices"
DST="$ROOT/guicang-devices"

run() { [ "$DRY" = 1 ] && echo "[dry-run] $*" || "$@"; }

if [ "$ROLLBACK" = 1 ]; then
  [ -d "$DST" ] || { echo "目标不存在，无需回滚: $DST"; exit 0; }
  [ -e "$SRC" ] && { echo "源仍存在，人工介入（两个目录都在，不能自动合并）: $SRC" >&2; exit 1; }
  echo "回滚: $DST -> $SRC"
  run mv "$DST" "$SRC"
  echo "完成。澎湃可重新启动。"
  exit 0
fi

if [ ! -d "$SRC" ]; then
  if [ -d "$DST" ]; then echo "源不存在、目标已存在——已是迁移后状态，跳过。"; exit 0; fi
  echo "源与目标都不存在（新装场景），无事可做。"; exit 0
fi
if [ -d "$DST" ]; then
  echo "源与目标同时存在，拒绝自动合并（可能自研栈已新建过设备目录）。" >&2
  echo "人工处理建议：把 $DST 里的新目录逐个移入 $SRC 后再重跑，或反之。" >&2
  exit 1
fi

echo "迁移: $SRC -> $DST"
run mv "$SRC" "$DST"
echo "完成。验证: ls $DST（应看到原设备目录）；回滚: $0 --root $ROOT --rollback"
