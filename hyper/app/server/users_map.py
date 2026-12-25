"""fnOS 用户 ↔ 小米账号映射 + 只读系统 SMB 共享配置。

为什么这么设计（别改成应用去写 SMB 配置）：
- fnOS 的 smbd 按 `include = /etc/samba/users/%Y.share.conf` 加载共享，`%Y` 是**连接账号的 uid**。
  所以每个 fnOS 用户只要有自己的 share.conf，SMB 层就天然隔离。
- 这份配置由管理员手工维护（建共享 + smbpasswd），应用**只读**（644 可读，不需要 root）。
- 应用一旦自己写 Samba 配置就得 run-as=root，而官方明确「配置 run-as=root 的应用不能上架」。
  只读方案既保住上架资格，又能拿到共享名和路径。

映射表规则（用户拍板）：
- 首次登录自动建立绑定，不预设。
- 同一用户再次登录同一小米账号 → 放行。
- 同一用户换另一个小米账号 → 拒绝（要管理员先解绑）。
"""

import json
import os
import re
import time

VAR_DIR = os.environ.get("VAR_DIR", "/var/apps/mike-hyper/var")
MAP_FILE = os.path.join(VAR_DIR, "users-map.json")
SMB_USERS_DIR = os.environ.get("MH_SMB_USERS_DIR", "/etc/samba/users")

# 我们自己的共享名。管理员按这个名字给每个用户配 share.conf。
HYPER_SHARE = "XiaomiStorage"


def _now():
    return int(time.time())


def _stamp(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts)))
    except (TypeError, ValueError, OSError):
        return ""


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)          # 含小米账号标识，别给别人读
    except OSError:
        pass


# ---------------- 映射表 ----------------

def load_map():
    """{uid: {username, xiaomi:{accountKey,tail,boundAt}, share:{name,path}}}"""
    data = _read_json(MAP_FILE)
    users = (data or {}).get("users")
    if not isinstance(users, dict):
        users = {}
    return users


def save_map(users):
    _write_json(MAP_FILE, {"version": 1, "users": users, "updatedAt": _now()})


def get(uid):
    return load_map().get(str(uid or ""))


def find_by_xiaomi(account_key):
    key = str(account_key or "")
    if not key:
        return None
    for uid, row in load_map().items():
        xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
        if xi.get("accountKey") == key:
            return dict(row, uid=uid)
    return None


def bind(uid, username, account_key, tail=""):
    """建立/校验绑定。

    返回 (ok, reason)：
      ok=True  → 已绑定（可能是本次新建）
      ok=False → 该用户已绑了别的小米账号，必须管理员解绑
    """
    uid, username, key = str(uid or ""), str(username or ""), str(account_key or "")
    if not uid or not key:
        return False, "缺少 uid 或小米账号标识"
    users = load_map()
    row = users.get(uid) or {"username": username}
    xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
    bound = str(xi.get("accountKey") or "")
    if bound and bound != key:
        return False, "该用户已绑定其他小米账号（尾号 %s），请管理员先解绑" % (xi.get("tail") or "?")
    if bound == key:
        # 已绑同一账号：补一次 share 视图（管理员可能刚配好 SMB）
        row.setdefault("xiaomi", xi)
        users[uid] = row
        save_map(users)
        return True, ""
    row["username"] = username
    row["xiaomi"] = {"accountKey": key, "tail": str(tail or ""), "boundAt": _now()}
    users[uid] = row
    save_map(users)
    return True, ""


def set_smb(uid, user, password, share=HYPER_SHARE):
    """管理员填该用户连 SMB 用的凭据。

    应用不生成、不校验、不回显密码 —— 只是搬运给 DFS 服务下发。
    user 必须是该 fnOS 用户名（smbd 按连接账号 uid 加载 users/<uid>.share.conf）。
    """
    uid = str(uid or "")
    if not uid:
        return False, "缺少 uid"
    users = load_map()
    row = users.get(uid) or {}
    row["smb"] = {"user": str(user or ""), "password": str(password or ""),
                  "share": str(share or HYPER_SHARE)}
    users[uid] = row
    save_map(users)
    return True, ""


def set_storage(uid, data_root=None, user=None, password=None, share=HYPER_SHARE):
    """管理员给某个 fnOS 用户配「数据根 + SMB 凭据」。

    data_root：该用户数据落在哪（授权目录）；配了就不再走 <容器>/<账号目录> 那层。
    user/password：该用户连 SMB 用的凭据，smbd 按连接账号 uid 加载 users/<uid>.share.conf。
    密码落在 0600 的映射文件里（跟 lyra-storage.json 一样是明文，靠文件权限保护），接口不回显。
    """
    uid = str(uid or "")
    if not uid:
        return False, "缺少 uid"
    users = load_map()
    row = users.get(uid) or {}
    if data_root:
        root = str(data_root).strip()
        if not root.startswith("/"):
            return False, "数据目录必须是绝对路径"
        row["dataRoot"] = root
    if user is not None or password is not None:
        cur = row.get("smb") or {}
        row["smb"] = {
            "user": str(user if user is not None else cur.get("user") or ""),
            "password": str(password if password is not None else cur.get("password") or ""),
            "share": str(share or cur.get("share") or HYPER_SHARE),
        }
    users[uid] = row
    save_map(users)
    return True, ""


def data_root(uid):
    row = get(uid) or {}
    return str(row.get("dataRoot") or "")


def smb(uid):
    row = get(uid) or {}
    v = row.get("smb")
    return v if isinstance(v, dict) and v.get("user") else None


def import_legacy_storage(storage_json):
    """把现有 lyra-storage.json 的凭据导入映射表，避免升级后文件服务立即失效。

    只在该账号还没配过 smb 时导入；已有配置不覆盖。
    """
    data = _read_json(storage_json)
    if not isinstance(data, dict):
        return None
    key = str(data.get("accountKey") or "")
    if not key:
        return None
    hit = find_by_xiaomi(key)
    if not hit:
        return None
    uid = str(hit.get("uid") or "")
    if smb(uid):
        return None
    ok, _ = set_smb(uid, data.get("user"), data.get("password"), data.get("share"))
    return uid if ok else None


def unbind(uid):
    users = load_map()
    row = users.get(str(uid or ""))
    if not row:
        return False
    row.pop("xiaomi", None)
    users[str(uid)] = row
    save_map(users)
    return True


# ---------------- 只读系统 SMB 配置 ----------------

def _parse_share_conf(text):
    """解析 [name] + key = value 的 ini 风格（samba 用 tab 缩进）。"""
    out, cur = [], None
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        m = re.match(r"^\[([^\]]+)\]$", line)
        if m:
            cur = {"name": m.group(1), "keys": {}}
            out.append(cur)
            continue
        if cur is None or "=" not in line:
            continue
        k, v = line.split("=", 1)
        cur["keys"][k.strip().lower()] = v.strip()
    return out


def smb_shares(uid):
    """读该 fnOS 用户在 SMB 里的共享列表（应用只读，不改）。

    文件不存在 / 无权限 → 返回空列表，调用方按「未配置」处理。
    """
    path = os.path.join(SMB_USERS_DIR, "%s.share.conf" % str(uid or ""))
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return []
    rows = []
    for sec in _parse_share_conf(text):
        keys = sec["keys"]
        if keys.get("available", "yes").lower() == "no":
            continue
        # read only 优先；没写就看 writeable（samba 两个拼写都认）
        ro = keys.get("read only")
        if ro is not None:
            read_only = ro.lower() in ("yes", "true", "1")
        else:
            wr = keys.get("writeable", keys.get("writable", "yes")).lower()
            read_only = wr in ("no", "false", "0")
        rows.append({
            "name": sec["name"],
            "path": keys.get("path", ""),
            "validUsers": keys.get("valid users", ""),
            "readOnly": read_only,
        })
    return rows


def hyper_share(uid):
    """该用户 SMB 里指向澎湃互联的那个共享；没有就 None。"""
    for row in smb_shares(uid):
        if row["name"] == HYPER_SHARE:
            return row
    return None


def view(uid=None):
    """给前端/诊断用：某用户（或全部）的映射与 SMB 视图。"""
    users = load_map()
    if uid is not None:
        users = {str(uid): users.get(str(uid), {})}
    out = []
    for key, row in sorted(users.items(), key=lambda x: int(x[0]) if x[0].isdigit() else 0):
        xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
        share = hyper_share(key)
        out.append({
            "uid": key,
            "username": row.get("username", ""),
            "bound": bool(xi.get("accountKey")),
            "xiaomiTail": xi.get("tail", ""),
            "boundAt": _stamp(xi.get("boundAt")),
            # share 为 None 表示管理员还没给这个用户配 SMB，此时不能下发凭据
            "share": share,
            "smbReady": bool((row.get("smb") or {}).get("user")),
            "dataRoot": str(row.get("dataRoot") or ""),
        })
    return out
