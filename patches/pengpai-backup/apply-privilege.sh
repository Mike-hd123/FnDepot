#!/bin/bash
# 澎湃备份 - 应用运行组修正（让内置 smbd 拿回 AppUsers 组权限位）
#
# 用法: sudo bash apply-privilege.sh [--force]
#
# 背景（2026-12-22 查实）：
#   fnOS 拉起第三方应用时按 config/privilege 决定进程身份，默认只给
#   "主组 = <appname> 组"，附加组为空。澎湃备份的 guicang-console 和它
#   fork 出来的 smbd 因此只有 Gid=pengpai.yueqihe(887)、Groups={887}，
#   而接收目录 /vol2/1000/download 是 mike-hyper:AppUsers(901) 2775，
#   组权限位对 smbd 永久失效 -> 手机端新建/删除目录一律 ACCESS_DENIED。
#
#   原厂 privilege 为 {"defaults":{"run-as":"package"}}，没有 groupname，
#   fnOS 就把主组设成应用自己的组。实测把 groupname 指向 AppUsers 后
#   进程变成 Gid=901，组权限位恢复，SMB 层建/写/删全部通过。
#
#   join-groups 在这里不管用：fnOS 会跳过 join-groups 中等于该应用用户
#   原始主组(gid 901)的组名，写 ["AppUsers"] 无效（写 ["audio"] 却生效）。
#   所以只能用 groupname 改主组。
#
# 做两件事：
#   1. 备份并重写 /var/apps/<app>/config/privilege，groupname=AppUsers
#   2. 校验 JSON 与文件属性（必须保持 root:root 644）
#
# 注意：应用升级/重装会用 FPK 包内的 privilege 覆盖，升级后需重跑本脚本。
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

HERE="$(cd "$(dirname "$0")" && pwd)"
APP="pengpai.yueqihe"
TARGET_GROUP="AppUsers"

die() { printf 'ERROR: %s\n' "$1" >&2; exit 1; }

# 定位应用目录（/var/apps 是实际运行目录，@appcenter 是程序目录）
APPDIR=""
for base in /var/apps /vol1/@appcenter /vol2/@appcenter; do
    [ -f "$base/$APP/config/privilege" ] && { APPDIR="$base/$APP"; break; }
done
[ -n "$APPDIR" ] || die "找不到 $APP/config/privilege"

PRIV="$APPDIR/config/privilege"
STAMP="$(date +%Y%m%d_%H%M%S)"

# 组必须存在，否则 fnOS 解析会失败
getent group "$TARGET_GROUP" >/dev/null 2>&1 || die "系统里没有 $TARGET_GROUP 组"

echo "应用目录: $APPDIR"
echo "目标组:   $TARGET_GROUP (gid $(getent group "$TARGET_GROUP" | cut -d: -f3))"

# 期望内容
WANT='{
  "defaults": {
    "run-as": "package"
  },
  "username": "pengpai.yueqihe",
  "groupname": "AppUsers"
}'

# 已经是目标状态就跳过（幂等）
if python3 - "$PRIV" "$TARGET_GROUP" <<'PYEOF'
import json, sys
p, g = sys.argv[1], sys.argv[2]
try:
    d = json.load(open(p))
except Exception:
    sys.exit(1)
sys.exit(0 if d.get("groupname") == g else 1)
PYEOF
then
    echo '   privilege 已是目标状态，跳过'
else
    cp -a "$PRIV" "$PRIV.bak_$STAMP"
    echo "   备份 -> $PRIV.bak_$STAMP"
    printf '%s\n' "$WANT" > "$PRIV"
    echo "   已写入 groupname=$TARGET_GROUP"
fi

# 属性必须与 fnOS 原厂一致，否则 trim 可能拒绝读取
chown root:root "$PRIV"
chmod 0644 "$PRIV"

# 校验
python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$PRIV" || die 'privilege JSON 语法错误'
echo -n "   属性: "; stat -c '%a %U:%G' "$PRIV"

echo
echo '完成。重启应用生效：'
echo "  sudo appcenter-cli stop $APP && sudo appcenter-cli start $APP"
echo '生效后核对（Groups 应为空、Gid 应为 901）：'
echo "  sudo grep -E '^Gid|^Groups' /proc/\$(cat /vol1/@appdata/$APP/guicang.pid)/status"
echo '功能核对（应在 /vol2/1000/download 建目录成功）：'
echo '  sudo -u pengpai.yueqihe bash /vol1/@appcenter/'$APP'/pengpai-patch/link-share.sh'
