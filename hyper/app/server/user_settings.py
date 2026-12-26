"""按 fnOS 用户拆分的设置（2026-12-26 用户拍板口径）。

作用域：除「功能开关（各服务启停）」与「米家 = 妙播收流音箱」外，
所有设置按 fnOS 用户单独存，管理员也不例外（管理员也只看到自己那份）。

落点：$VAR/user-settings/<uid>.json（0600，含用户级路径，别给别人读）。

兼容：该用户文件不存在 / 字段缺失时，由调用方回落到全局旧键
（backup-state.json 的 settings、logging.json、lyra-settings.json），
保证升级后行为不变。
"""

import json
import os

VAR_DIR = os.environ.get("VAR_DIR", "/var/apps/mike-hyper/var")
DIR = os.path.join(VAR_DIR, "user-settings")


def path(uid):
    """该用户的设置文件路径；uid 非法返回空串。"""
    uid = str(uid or "")
    if not uid.isdigit():
        return ""
    return os.path.join(DIR, "%s.json" % uid)


def load(uid):
    """该用户的设置字典；无文件返回空 dict。"""
    p = path(uid)
    if not p:
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(uid, data):
    """原子写该用户的设置文件。"""
    p = path(uid)
    if not p:
        return False
    try:
        os.makedirs(DIR, exist_ok=True)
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
    """已有设置文件的 uid 列表（调度线程用）。"""
    out = []
    try:
        for name in os.listdir(DIR):
            if name.endswith(".json") and name[:-5].isdigit():
                out.append(name[:-5])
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
