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
