#!/bin/bash
# build.sh — fnpack 标准构建（模板）
#
# 用法:
#   MAIN_BIN=<主程序名> SIGN=0 ENTRY_MODE=port ./build.sh [/path/out.fpk]
#   MAIN_BIN=<主程序名> ./build.sh                # 默认 SIGN=1（商店签名包）
#
# 开关:
#   SIGN=1|0        1=fnpack 默认签名（商店用）；0=--nosign（本地调试）
#   ENTRY_MODE=port|gateway   port=裸端口入口 ui/config；gateway=统一网关 ui/config.gateway
#   ARCH=x86|arm64  输出名带 arch；arm64 需要 app/ 里放 arm64 二进制
#   MAIN_BIN=<主程序名>  必填，app/$MAIN_BIN 必须存在且 >1MB
#
# 规则:
#   - 在临时 staging 目录组装 app/、cmd/、config/、wizard/、manifest、图标，再跑 fnpack
#   - 不直接 sed 源 manifest，不污染源目录；构建结束清理 staging
#   - 打包前扫描占位符，未替换直接 FATAL
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"

APP_NAME="<appname>"
VERSION="<上游版本>-<本地版本号>"
ARCH="${ARCH:-x86}"
SIGN="${SIGN:-1}"
ENTRY_MODE="${ENTRY_MODE:-port}"
MAIN_BIN="${MAIN_BIN:-<主程序名>}"
OUT="${1:-/vol2/1000/download/${APP_NAME}-${VERSION}-${ARCH}.fpk}"

die() { echo "FATAL: $*" >&2; exit 1; }

case "$ARCH" in
  x86|amd64|x86_64) ARCH="x86" ;;
  arm64|arm|aarch64) ARCH="arm64" ;;
  *) die "不支持的 ARCH=$ARCH（可选 x86 / arm64）" ;;
esac
case "$ENTRY_MODE" in
  port|gateway) ;;
  *) die "不支持的 ENTRY_MODE=$ENTRY_MODE（可选 port / gateway）" ;;
esac
case "$SIGN" in
  1|0) ;;
  *) die "SIGN 只能是 1 或 0" ;;
esac

case "$APP_NAME" in
  ''|*'<'*|*'>'*) die "APP_NAME 未替换（当前: $APP_NAME）" ;;
esac
case "$VERSION" in
  ''|*'<'*|*'>'*) die "VERSION 未替换（当前: $VERSION）" ;;
esac

# ---- 0. 前置检查 ----
for f in cmd/main cmd/install_init cmd/install_callback cmd/upgrade_init cmd/upgrade_callback \
         cmd/uninstall_init cmd/uninstall_callback cmd/config_init cmd/config_callback \
         config/privilege config/resource manifest wizard/install wizard/config \
         ui/config ui/config.gateway; do
  [ -e "$f" ] || die "缺必需文件 $f"
done

case "$MAIN_BIN" in
  ''|*'<'*|*'>'*) die "MAIN_BIN 未设置：MAIN_BIN=<app/ 下的主程序名>" ;;
esac
[ -f "app/$MAIN_BIN" ] || die "app/$MAIN_BIN 不存在：先编译或拷入主程序"
[ "$(stat -c '%s' "app/$MAIN_BIN")" -gt 1000000 ] \
  || die "app/$MAIN_BIN 不足 1MB，不像真二进制（漏编译会出几十 KB 空包）"

for f in ICON.PNG ICON_256.PNG; do
  [ -e "$f" ] || die "缺 $f：fnpack 打包必需商店/桌面图标，先从现役应用拷入模板根目录"
done

# ---- 1. 占位符残留闸门 ----
# 只扫会被打进包的文件；跳过 README/AGENT/build.sh 自身与整行注释。
scan_placeholders() {
  local hits sidecar_hits
  # 注意：这里不要在源码里写出连续的占位符字面量，否则用户全局替换时会连扫描规则一起改掉。
  hits="$(grep -RInE '<[^>]{1,60}>' \
            manifest cmd config ui wizard 2>/dev/null \
          | grep -vE ':[0-9]+:[[:space:]]*#' \
          | grep -vE '<(unset|nonexistent|stderr|stdout)>' || true)"
  # sidecar 里有合法的 HTML 标签，只查真正的模板占位符。
  local sidecar_re
  sidecar_re="$(printf '<%s>|<%s>|<%s>' 'appname' 'PORT' 'username')"
  sidecar_hits="$(grep -RInE "$sidecar_re" sidecar 2>/dev/null \
          | grep -vE ':[0-9]+:[[:space:]]*#' || true)"
  [ -n "$sidecar_hits" ] && hits="${hits}${hits:+$'\n'}${sidecar_hits}"
  if [ -n "$hits" ]; then
    echo "FATAL: 模板占位符未替换，先全局替换再打包：" >&2
    printf '%s\n' "$hits" >&2
    exit 1
  fi
}
scan_placeholders

# ---- 2. staging 组装 ----
[ -d app ] || die "缺 app/ 目录：先把主程序和前端放进 app/，再打包"
STAGING="$(mktemp -d "${TMPDIR:-/tmp}/fnapp-build.XXXXXX")"
cleanup() { rm -rf "$STAGING"; }
trap cleanup EXIT

mkdir -p "$STAGING/app"
cp -a app/. "$STAGING/app/"
cp -a cmd config wizard manifest "$STAGING/"
[ -f ICON.PNG ] && cp ICON.PNG "$STAGING/"
[ -f ICON_256.PNG ] && cp ICON_256.PNG "$STAGING/"

mkdir -p "$STAGING/app/ui/images"
if [ "$ENTRY_MODE" = "gateway" ]; then
  cp ui/config.gateway "$STAGING/app/ui/config"
else
  cp ui/config "$STAGING/app/ui/config"
  # fnOS 桌面入口的 port 是数字；模板里用带引号的占位符，替换后在这里归一成 int。
  sed -i -E 's/("port"[[:space:]]*:[[:space:]]*)"([0-9]+)"/\1\2/' "$STAGING/app/ui/config"
  grep -qE '"port"[[:space:]]*:[[:space:]]*[0-9]+' "$STAGING/app/ui/config" \
    || die "ui/config 的 port 不是数字：检查 <PORT> 是否已替换为纯数字"
fi
[ -d ui/images ] && cp -a ui/images/. "$STAGING/app/ui/images/"

# sidecar 默认不打包；需要时显式 COPY_SIDECAR=1，把 gateway_proxy.py 放进 app/gateway/
if [ "${COPY_SIDECAR:-0}" = "1" ] && [ -f sidecar/gateway_proxy.py ]; then
  mkdir -p "$STAGING/app/gateway"
  cp sidecar/gateway_proxy.py "$STAGING/app/gateway/"
fi

# ---- 3. 在 staging 内替换 manifest 版本/ changelog 占位符 ----
sed -e "s|<上游版本>-<本地版本号>|${VERSION}|g" \
    -e "s|<版本>|${VERSION}|g" \
    "$STAGING/manifest" > "$STAGING/manifest.tmp"
mv "$STAGING/manifest.tmp" "$STAGING/manifest"

# ---- 4. fnpack 打包 ----
command -v fnpack >/dev/null || die "fnpack 不在 PATH"
FN_ARGS=(build -d "$STAGING")
[ "$SIGN" = "0" ] && FN_ARGS+=(--nosign)
if ! ( cd "$STAGING" && fnpack "${FN_ARGS[@]}" ); then
  if [ "$SIGN" = "1" ]; then
    die "fnpack 签名打包失败：检查开发者证书是否导入，或 SIGN=0 走本地无签名调试"
  else
    die "fnpack 打包失败"
  fi
fi
FPK="$(ls -t "$STAGING"/*.fpk 2>/dev/null | head -1 || true)"
[ -n "$FPK" ] || die "fnpack 未产出 fpk"
mkdir -p "$(dirname "$OUT")"
cp "$FPK" "$OUT"

# ---- 5. 自检 ----
# 注意：set -o pipefail 下不要 `tar | grep -q`（grep 命中即退，tar 收 SIGPIPE 141）。
echo "=== 自检 ==="
echo "产物: $OUT  $(($(stat -c '%s' "$OUT") / 1024 / 1024))MB  sha256=$(sha256sum "$OUT" | cut -d' ' -f1)"
FPK_LIST="$(tar tzf "$OUT" 2>/dev/null || true)"
INNER_LIST="$(tar xzOf "$OUT" app.tgz 2>/dev/null | tar tzf - 2>/dev/null || true)"
MANIFEST_IN="$(tar -xOf "$OUT" manifest 2>/dev/null || true)"
[ -n "$FPK_LIST" ] && echo "✅ fpk 是合法 gzip+tar"
printf '%s\n' "$FPK_LIST" | grep -q '^cmd/main$' && echo "✅ cmd/main 在包内" || die "缺 cmd/main"
printf '%s\n' "$FPK_LIST" | grep -q '^app.tgz$' && echo "✅ app.tgz 在包内" || die "缺 app.tgz"
printf '%s\n' "$INNER_LIST" | grep -q '^ui/config' && echo "✅ ui/config 在 app.tgz 内层" || die "app.tgz 内无 ui/config"
printf '%s\n' "$INNER_LIST" | grep -Fq "$MAIN_BIN" && echo "✅ 主程序 $MAIN_BIN 在 app.tgz 内" || die "app.tgz 内无 $MAIN_BIN"
printf '%s\n' "$INNER_LIST" | grep -qE '\.bak|~$|\.orig$' && die "app.tgz 内含备份文件" || echo "✅ app.tgz 无备份污染"
printf '%s\n' "$MANIFEST_IN" | grep -E "^(version|appname|maintainer|distributor)" || true
printf '%s\n' "$MANIFEST_IN" | grep -Eq "^version[[:space:]]+=[[:space:]]+${VERSION}[[:space:]]*$" \
  && echo "✅ 包内版本 = ${VERSION}" || die "包内版本与 ${VERSION} 不符"

echo ""
echo "完成。产物在 $OUT —— 铁律：不自动安装，装哪先问用户。"
