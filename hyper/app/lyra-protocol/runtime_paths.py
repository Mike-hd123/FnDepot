"""Lyra 子服务运行路径（不依赖 server/paths.py）。

默认值全部从平台环境变量派生：
  VAR_DIR / TRIM_PKGVAR     -> 私有状态、身份、日志
  SHARE_ROOT / TRIM_DATA_SHARE_PATHS -> 应用共享目录
"""
import os
from pathlib import Path


def var_dir():
    return Path(os.environ.get("VAR_DIR") or os.environ.get("TRIM_PKGVAR")
                or "/var/apps/mike-hyper/var")


def log_dir():
    return Path(os.environ.get("MH_LOG_DIR") or (var_dir() / "logs"))


def share_root():
    root = str(os.environ.get("SHARE_ROOT") or os.environ.get("MH_SHARE_ROOT") or "").strip()
    if root:
        return Path(root.rstrip("/"))
    raw = os.environ.get("TRIM_DATA_SHARE_PATHS") or ""
    for item in raw.split(":"):
        item = item.strip().rstrip("/")
        if item and not item.startswith("/vol0/"):
            return Path(item)
    return Path("/var/apps/mike-hyper/shares/mike-hyper")


def identity_dir():
    return var_dir() / "lyra-identity"


def log_file(env_name, filename):
    """排障日志文件：显式环境变量优先，否则落 $MH_LOG_DIR/<filename>。"""
    raw = os.environ.get(env_name)
    path = Path(raw) if raw else (log_dir() / filename)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return path
