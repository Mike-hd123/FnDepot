"""按 fnOS 用户拆分的设置（2026-12-26 用户拍板口径）。

作用域：除「功能开关（各服务启停）」与「米家 = 妙播收流音箱」外，
所有设置按 fnOS 用户单独存，管理员也不例外（管理员也只看到自己那份）。

落点：$VAR/users/<uid>/settings.json（0600，含用户级路径，别给别人读）。
2026-12-27 起与 profile.json 同目录（一个用户一个目录）；
旧布局 $VAR/user-settings/<uid>.json 迁移前仍可读。

兼容：该用户文件不存在 / 字段缺失时，由调用方回落到全局旧键
（backup-state.json 的 settings、logging.json、lyra-settings.json），
保证升级后行为不变。
"""

import json
import os

import paths

VAR_DIR = paths.VAR_DIR
LEGACY_DIR = os.path.join(VAR_DIR, "user-settings")   # 旧布局，迁移后进 legacy/
DIR = LEGACY_DIR                                      # 兼容老引用
SETTINGS_VERSION = 2


def path(uid):
    """该用户的设置文件路径（新布局）；uid 非法返回空串。"""
    uid = str(uid or "")
    if not uid.isdigit():
        return ""
    return paths.user_settings(uid)


def legacy_path(uid):
    uid = str(uid or "")
    if not uid.isdigit():
        return ""
    return os.path.join(LEGACY_DIR, "%s.json" % uid)


def _read(p):
    if not p:
        return None
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def load(uid):
    """该用户的设置字典；新布局优先，无文件回落旧布局，都没有返回空 dict。"""
    data = _read(path(uid))
    if data is not None:
        return data
    return _read(legacy_path(uid)) or {}


def save(uid, data):
    """原子写该用户的设置文件。"""
    p = path(uid)
    if not p:
        return False
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if isinstance(data, dict):
            data.setdefault("schemaVersion", SETTINGS_VERSION)
        tmp = "%s.tmp.%d" % (p, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
        return True
    except OSError:
        return False


def get(uid, key, default=None):
    return load(uid).get(key, default)


def put(uid, key, value):
    data = load(uid)
    data[key] = value
    return save(uid, data)


def users():
    """有设置文件的 uid 列表（调度线程用）：新布局 + 旧布局并集。"""
    out = set()
    try:
        for name in os.listdir(paths.users_dir()):
            if name.isdigit() and os.path.isfile(os.path.join(paths.users_dir(), name, "settings.json")):
                out.add(name)
    except OSError:
        pass
    try:
        for name in os.listdir(LEGACY_DIR):
            if name.endswith(".json") and name[:-5].isdigit():
                out.add(name[:-5])
    except OSError:
        pass
    return sorted(out, key=lambda x: int(x))


def backup_root(uid):
    """该 fnOS 用户的备份根（也是 SMB 共享根）。空串 = 未配置。

    口径：备份设置里的 path 为准；未设置时回落该用户第一个授权目录
    （界面会提示「请在备份页设定备份目录」）。
    """
    uid = str(uid or "")
    if not uid:
        return ""
    data = load(uid)
    b = data.get("backup") if isinstance(data.get("backup"), dict) else {}
    p = str(b.get("path") or data.get("backupPath") or "").strip().rstrip("/")
    if p.startswith("/") and os.path.isdir(p):
        return p
    try:
        import users_map
        for cand in users_map.folders(uid):
            if os.path.isdir(cand):
                return cand
    except Exception:
        pass
    return ""


def backup_settings(uid):
    """该用户的备份设置（与全局旧键合并后的结果）。"""
    try:
        import backup_info
        _cfg, global_st = backup_info._settings_global()
    except Exception:
        global_st = {}
    merged = dict(global_st or {})
    over = load(uid).get("backup")
    if isinstance(over, dict):
        merged.update(over)
    return merged


def save_backup_settings(uid, patch):
    """把备份设置增量写进该用户的文件，返回 (ok, changed)。"""
    uid = str(uid or "")
    if not uid:
        return False, {}
    data = load(uid)
    cur = data.get("backup")
    if not isinstance(cur, dict):
        cur = {}
    changed = {}
    for k, v in (patch or {}).items():
        if cur.get(k) != v:
            cur[k] = v
            changed[k] = v
    data["backup"] = cur
    ok = save(uid, data)
    return ok, changed
