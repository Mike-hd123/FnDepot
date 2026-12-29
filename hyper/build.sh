#!/bin/bash
# build.sh — fnpack 标准构建（模板）
#
# 用法:
#   MAIN_BIN=mike-hyper-core SIGN=0 ./build.sh [/path/out.fpk]
#   MAIN_BIN=mike-hyper-core ./build.sh                # 默认 SIGN=1（商店签名包）
#
# 开关:
#   SIGN=1|0        1=fnpack 默认签名（商店用）；0=--nosign（本地调试）
#   ARCH=x86|arm64  输出名带 arch；arm64 需要 app/ 里放 arm64 二进制
#   MAIN_BIN=mike-hyper-core  必填，app/$MAIN_BIN 必须存在且 >1MB
#
# 规则:
#   - 在临时 staging 目录组装 app/、cmd/、config/、wizard/、manifest、图标，再跑 fnpack
#   - 不直接 sed 源 manifest，不污染源目录；构建结束清理 staging
#   - 打包前扫描占位符，未替换直接 FATAL
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"

APP_NAME="mike-hyper"
VERSION="1.4.2"
ARCH="${ARCH:-x86}"
SIGN="${SIGN:-1}"
MAIN_BIN="${MAIN_BIN:-mike-hyper-core}"
OUT="${1:-/vol2/1000/download/${APP_NAME}-${VERSION}-${ARCH}.fpk}"

die() { echo "FATAL: $*" >&2; exit 1; }

case "$ARCH" in
  x86|amd64|x86_64) ARCH="x86" ;;
  arm64|arm|aarch64) ARCH="arm64" ;;
  *) die "不支持的 ARCH=$ARCH（可选 x86 / arm64）" ;;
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
         config/privilege config/resource manifest wizard/config wizard/uninstall \
         ui/config; do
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
  # 用 PCRE 后视断言排除 shell heredoc（<<'X' / <<EOF / <<"X" 的 `<` 前面紧跟 `<` 或内容含 `<`），
  # 只留真正的模板占位符 <NAME>；否则 `cmd <<'PY' >/dev/null` 这类行会被误判为未替换占位符。
  hits="$(grep -RInP '(?<!<)<[^<>]{1,60}>' \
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

# ---- 1.5 开源依赖目录（缺失时自动拉取，保证可复现构建）----
# MiPlay 内核只需 miservice + aiohttp；两者及其传递依赖均为 MIT/Apache-2.0/BSD-3/PSF-2.0。
# 版本与已实测通过的运行时保持一致。
PYLIBS="app/pylibs"
if [ ! -d "$PYLIBS/miservice" ] || [ ! -d "$PYLIBS/aiohttp" ]; then
  PY312="${PY312:-/var/apps/python312/target/bin/python3}"
  [ -x "$PY312" ] || die "缺 $PY312：manifest 声明 install_dep_apps=python312，请先安装 python312 依赖应用"
  echo "== 拉取开源依赖到 $PYLIBS（miservice 3.0.1 + aiohttp 3.14.5）=="
  rm -rf "$PYLIBS"
  "$PY312" -m pip install --quiet --disable-pip-version-check \
    --target "$PYLIBS" \
    -i "${PIP_INDEX:-https://pypi.tuna.tsinghua.edu.cn/simple}" \
    "miservice==3.0.1" "aiohttp==3.14.5" || die "开源依赖安装失败（检查网络或 PIP_INDEX）"
fi

# ---- 2. staging 组装 ----
[ -d app ] || die "缺 app/ 目录：先把主程序和前端放进 app/，再打包"
STAGING="$(mktemp -d "${TMPDIR:-/tmp}/fnapp-build.XXXXXX")"
cleanup() { rm -rf "$STAGING"; }
trap cleanup EXIT

mkdir -p "$STAGING/app"
cp -a app/. "$STAGING/app/"
cp -a cmd config wizard manifest "$STAGING/"
rm -f "$STAGING/wizard/install"

# ---- 2.0 tools/ 必须进包 ----
# cmd/main 直接调 ${APP_DIR}/tools/lyra-kcp.sh、lyra-accounts.sh、lyra-smb.sh 等；
# 漏了 tools/ 时启动脚本只打一行 WARN 就跳过，文件共享/备份/多账号全部静默不工作。
# 历史上这个目录是手工拷到运行时的，所以「本机跑得好好的、重装就坏」。
# 注意：fnpack 只打白名单顶层条目（app.tgz / cmd / config / manifest / wizard ...），
# 顶层自建目录会被丢掉。所以 tools/ 放进 app/ 内（app.tgz 解到 APPDEST 根，
# app/tools → ${APP_DIR}/tools，正是 cmd/main 期望的位置）。
[ -d tools ] || die "缺 tools/ 目录：lyra-* 子服务脚本与排障工具都在这里，必须进包"
mkdir -p "$STAGING/app/tools"
for f in tools/lyra-*.sh tools/lyra-*.py tools/mdns-verify.py \
         tools/smb-port-fwd.py \
         tools/miplay-advert.sh tools/miplay-advert-meopro1.py \
         tools/migrate-pengpai-data.sh tools/migrate-v2.py tools/relay-probe.sh; do
  [ -f "$f" ] && cp -a "$f" "$STAGING/app/tools/"
done
chmod +x "$STAGING/app/tools"/* 2>/dev/null || true
chmod -R a+rX "$STAGING/app/tools" 2>/dev/null || true
find "$STAGING/app/tools" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
echo "   app/tools/: $(ls "$STAGING/app/tools" | wc -l) 个文件"

# ---- 2.1 剔除第三方专有发行版 ----
# 商店审核要求：包内不得携带需书面授权方可再分发的模块。
# MiPlay 内核改为 app/miplay_core（自研）+ app/bin/miplay-rust-bridge（自研）
# + app/pylibs（仅 MIT/Apache-2.0/BSD-3/PSF-2.0 等可自由再分发的开源依赖）。
# 这里直接移除第三方发行版目录（含其 venv、3 个预编译桥接与冲突的 LICENSE/METADATA）。
if [ -d "$STAGING/app/mixplay" ]; then
  rm -rf "$STAGING/app/mixplay"
  echo "   已剔除第三方 MiPlay 发行版（app/mixplay）"
fi
for f in app/pylibs app/miplay_core app/bin/miplay-rust-bridge; do
  [ -e "$STAGING/$f" ] || die "缺少自研 MiPlay 运行时组件 $f"
done

# ---- 2.2 清掉 Python 字节码缓存（本机开发编译会留下 __pycache__/.pyc）----
find "$STAGING/app" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
find "$STAGING/app" -name "*.pyc" -delete 2>/dev/null || true
[ -f ICON.PNG ] && cp ICON.PNG "$STAGING/"
[ -f ICON_256.PNG ] && cp ICON_256.PNG "$STAGING/"

mkdir -p "$STAGING/app/ui/images"
cp ui/config "$STAGING/app/ui/config"
[ -d ui/images ] && cp -a ui/images/. "$STAGING/app/ui/images/"

# sidecar 默认不打包；需要时显式 COPY_SIDECAR=1，把 gateway_proxy.py 放进 app/gateway/
if [ "${COPY_SIDECAR:-0}" = "1" ] && [ -f sidecar/gateway_proxy.py ]; then
  mkdir -p "$STAGING/app/gateway"
  cp sidecar/gateway_proxy.py "$STAGING/app/gateway/"
fi

# ---- 3. 在 staging 内替换版本/ changelog 占位符（manifest + 启动脚本 + 控制台） ----
sed -i -E "s|^version[[:space:]]*=.*|version                    = ${VERSION}|" "$STAGING/manifest"
for _f in manifest cmd/main app/server/console.py; do
  if [ -f "$STAGING/$_f" ]; then
    sed -e "s|1.2.0-3|${VERSION}|g" \
        -e "s|<版本>|${VERSION}|g" \
        "$STAGING/$_f" > "$STAGING/$_f.tmp"
    mv "$STAGING/$_f.tmp" "$STAGING/$_f"
  fi
done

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
case "$FPK_LIST" in *cmd/main*) echo "✅ cmd/main 在包内" ;; *) die "缺 cmd/main" ;; esac
case "$FPK_LIST" in *app.tgz*) echo "✅ app.tgz 在包内" ;; *) die "缺 app.tgz" ;; esac
case "$INNER_LIST" in *ui/config*) echo "✅ ui/config 在 app.tgz 内层" ;; *) die "app.tgz 内无 ui/config" ;; esac
case "$INNER_LIST" in *"$MAIN_BIN"*) echo "✅ 主程序 $MAIN_BIN 在 app.tgz 内" ;; *) die "app.tgz 内无 $MAIN_BIN" ;; esac
case "$INNER_LIST" in *.bak*|*~*|*.orig*) die "app.tgz 内含备份文件" ;; *) echo "✅ app.tgz 无备份污染" ;; esac
case "$INNER_LIST" in *__pycache__*|*.pyc) die "app.tgz 内含 Python 字节码缓存" ;; *) echo "✅ app.tgz 无 pycache 污染" ;; esac

# 许可证闸门：包内不得出现第三方 MiPlay 专有发行版任何残留（商店审核红线）
case "$INNER_LIST" in
  *mixplay_hub*|*/site-packages/mixplay/*|*miplay-bridge*|*airplay-bridge*|*dlna-bridge*)
    die "包内仍有第三方 MiPlay 专有模块残留（需书面授权方可再分发，审核会驳回）" ;;
  *) echo "✅ 包内无第三方 MiPlay 专有模块" ;;
esac
case "$INNER_LIST" in
  *bin/miplay-rust-bridge*) echo "✅ 自研 MiPlay 桥接在包内" ;;
  *) die "缺自研桥接 bin/miplay-rust-bridge" ;;
esac
case "$INNER_LIST" in
  *pylibs/miservice*) echo "✅ 开源依赖 pylibs 在包内" ;;
  *) die "缺开源依赖目录 pylibs（miservice 未找到）" ;;
esac
# tools/ 在 app.tgz 内（解到 APPDEST 根 = ${APP_DIR}/tools）：缺了文件共享/备份会静默不工作
for _t in tools/lyra-kcp.sh tools/lyra-accounts.sh tools/lyra-smb.sh tools/lyra-link.sh; do
  case "$INNER_LIST" in
    *"$_t"*) ;;
    *) die "缺 $_t（cmd/main 依赖它，缺了文件共享/备份会静默跳过）" ;;
  esac
done
echo "✅ app.tgz 内 tools/ 子服务脚本齐全"
printf '%s\n' "$MANIFEST_IN" | grep -E "^(version|appname|maintainer|distributor)" || true
echo "$MANIFEST_IN" | grep -Eq "^version[[:space:]]+=[[:space:]]+${VERSION}[[:space:]]*$" \
  && echo "✅ 包内版本 = ${VERSION}" || die "包内版本与 ${VERSION} 不符"

echo ""
echo "完成。产物在 $OUT —— 铁律：不自动安装，装哪先问用户。"
