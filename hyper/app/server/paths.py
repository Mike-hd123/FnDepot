"""数据面路径统一入口（2026-12-27 起）。

口径：**一个 fnOS 用户 = 一个目录**，自包含；设备级配置与账号会话另放。
布局：

    $VAR/users/<uid>/profile.json   用户档案：username / 绑定小米账号 / SMB 凭据 / 授权目录列表
    $VAR/users/<uid>/settings.json  用户设置：备份 / 日志 / 删除方式 / 保留份数
    $VAR/legacy/                    迁移前的旧文件（保留一个版本后清理）

兼容：旧布局（$VAR/users-map.json、$VAR/user-settings/<uid>.json）在迁移前仍可读，
由各模块自己回落；这里只提供新路径，不碰旧文件。
"""

import os
import tempfile

VAR_DIR = os.environ.get("VAR_DIR", "/var/apps/mike-hyper/var")


def _clean_root(value):
    value = str(value or "").strip()
    return value.rstrip("/") if value else ""


def default_uid():
    """设备级默认归属 uid；仅用于没有请求上下文的旧接口。"""
    return str(os.environ.get("MH_DEFAULT_UID") or "1000").strip() or "1000"


def share_root():
    """应用共享目录根。

    解析顺序与 cmd/main 一致：显式 SHARE_ROOT > TRIM_DATA_SHARE_PATHS 第一项
    > fnOS 应用共享目录兜底。所有用户数据默认都从这里派生，不能指向某台开发机。
    """
    root = _clean_root(os.environ.get("SHARE_ROOT") or os.environ.get("MH_SHARE_ROOT"))
    if root:
        return root
    raw = os.environ.get("TRIM_DATA_SHARE_PATHS") or ""
    for item in raw.split(":"):
        item = _clean_root(item)
        if item and not item.startswith("/vol0/"):
            return item
    # 独立启动 console 时可能只传了 MIXPLAY_CONF_DIR，从 .../mixplay/config 反推。
    conf = _clean_root(os.environ.get("MIXPLAY_CONF_DIR"))
    if conf:
        parts = conf.split("/")
        if len(parts) >= 3 and parts[-1] == "config" and parts[-2] == "mixplay":
            return "/".join(parts[:-3]) or "/"
    return "/var/apps/mike-hyper/shares/mike-hyper"


def share_path(*parts):
    return os.path.join(share_root(), *[str(p).strip("/") for p in parts if str(p)])


def share_user_dir(uid, *parts):
    """share 下按用户隔离的目录：share/<用途>/<uid>/..."""
    uid = str(uid or "").strip() or default_uid()
    if not uid.isdigit():
        uid = default_uid()
    return os.path.join(share_root(), *[str(p).strip("/") for p in parts if str(p)],
                        uid)


def share_backup_root(uid=""):
    return share_user_dir(uid, "backup")


def share_camera_root(uid=""):
    return share_user_dir(uid, "camera")


def share_receive_root(uid=""):
    return share_user_dir(uid, "share")


def share_data_root():
    return share_path("data")


def share_log_root():
    return share_path("log")


def _under(path, base):
    path = os.path.realpath(str(path or ""))
    base = os.path.realpath(str(base or ""))
    return bool(base) and (path == base or path.startswith(base + os.sep))


def owned_share_path(path, uid):
    """该路径是否落在本 fnOS 用户在 share 下的隔离目录里。"""
    uid = str(uid or "").strip()
    if not uid.isdigit():
        return False
    return any(_under(path, share_user_dir(uid, name))
               for name in ("backup", "camera", "share"))


def users_dir():
    return os.path.join(VAR_DIR, "users")


def user_dir(uid):
    return os.path.join(users_dir(), str(uid or ""))


def user_profile(uid):
    return os.path.join(user_dir(uid), "profile.json")


def user_settings(uid):
    return os.path.join(user_dir(uid), "settings.json")


def legacy_dir():
    return os.path.join(VAR_DIR, "legacy")


def valid_uid(uid):
    """uid 必须是纯数字（防止 ../ 之类的路径穿越）。"""
    return str(uid or "").isdigit()


def atomic_write_text(path, text, mode=0o600):
    """原子写文本文件：同目录唯一临时文件 + os.replace。

    临时名带 pid 与随机后缀。以前固定用 `<path>.tmp`，两个进程/线程同时写同一目标
    会互相覆盖临时文件，先替换的把后写的带飞（P1#9 并发写 tmp 同名）。
    """
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".",
                               suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
