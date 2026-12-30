"""fnOS 用户 ↔ 小米账号映射 + 只读系统 SMB 共享配置。

为什么这么设计（别改成应用去写**系统** SMB 配置）：
- fnOS 的 smbd 按 `include = /etc/samba/users/%Y.share.conf` 加载共享，`%Y` 是**连接账号的 uid**。
  所以每个 fnOS 用户只要有自己的 share.conf，SMB 层就天然隔离。
- 系统那些文件（/etc/samba/**）由管理员与 fnOS 维护，应用**只读**（644 可读，不需要 root）。
- 应用一旦自己写 Samba 配置就得 run-as=root，而官方明确「配置 run-as=root 的应用不能上架」。
  只读方案既保住上架资格，又能拿到共享名和路径。

共享段怎么放（2026-12-26 定稿，实测过）：
- 共享名固定 `XiaomiStorage`，小米生态按名字接入，不能改。
- 每个 fnOS 用户一个段，落在应用自己的 `shares/<uid>.conf`（属主 mike-hyper，随时可写）。
- 由 `smb-xiaomi.conf` 里的一行 `include = .../shares/%Y.conf` 挂进 samba 的 include 链；
  这个文件属主也是应用，所以**整条链都不需要 root**。
- samba 在**每次连接时**展开 `%Y` 并重读这些文件（隔离实例实测：守护启动时展开成 0.conf，
  连接时展开成 1000.conf），所以改完立即生效，不需要 `smbcontrol reload-config`。
- 没配置（没有数据根）的用户**不生成文件** → 他的共享名根本不存在 → 手机端看不到，
  正好对上「没配置之前功能不可用」。

映射表规则（用户拍板）：
- 首次登录自动建立绑定，不预设。
- 同一用户再次登录同一小米账号 → 放行。
- 同一用户换另一个小米账号 → 拒绝（要管理员先解绑）。
"""

import json
import os
import pwd
import re
import secrets
import time

import paths
import ntlm

VAR_DIR = os.environ.get("VAR_DIR", "/var/apps/mike-hyper/var")
# 新布局：一个用户一个目录（users/<uid>/profile.json）。
# 旧布局（单文件 users-map.json）在迁移前仍可读，迁移后挪进 legacy/。
PROFILE_VERSION = 2
LEGACY_MAP_FILE = os.path.join(VAR_DIR, "users-map.json")
MAP_FILE = LEGACY_MAP_FILE          # 兼容老引用，新代码不要再写它
SMB_USERS_DIR = os.environ.get("MH_SMB_USERS_DIR", "/etc/samba/users")
# 全局自定义段：`/etc/samba/smb.conf` 里 include 顺序是
#   include = /etc/samba/smb.custom.conf      ← 先
#   include = /etc/samba/users/%Y.share.conf  ← 后
# samba 同名 section 取第一个，所以这里的段优先，而且**不会被 share_service 重写**
# （实测：加探测段→重启→仍在）。[XiaomiStorage] 就放在这里。
SMB_CUSTOM_CONF = os.environ.get("MH_SMB_CUSTOM_CONF", "/etc/samba/smb.custom.conf")

# 应用自己维护的 include 文件（属主 mike-hyper，应用可写，不需要 root）：
#   <VAR_DIR>/lyra-samba/smb.conf:  私有 smbd 的配置，include 下面这行（应用自己写）
#   <VAR_DIR>/smb-xiaomi.conf:      include = <VAR_DIR>/shares/%U.conf（安装回调写一次）
#   <VAR_DIR>/shares/<用户名>.conf:  该用户自己的 [XiaomiStorage] 段   （应用自己写）
# 2026-12-30 起走私有 smbd：系统 /etc/samba 与本应用无关，既不由本应用写入，
# 也不要求管理员改系统配置（1.4.1 审核即以此驳回）。
SHARES_DIR = os.environ.get("MH_SMB_SHARES_DIR", os.path.join(VAR_DIR, "shares"))
INCLUDE_FILE = os.path.join(VAR_DIR, "smb-xiaomi.conf")

# 我们自己的共享名。共享名固定 XiaomiStorage（手机端只认这个名字，改不动）。
# 注意：系统 `/etc/samba/users/<uid>.share.conf` 由 share_service 每次重建整份重写，
# 所以我们的段**不能**放那里；放应用自己的 shares/<uid>.conf，再 include 进来。
HYPER_SHARE = "XiaomiStorage"

# SMB 凭据的密码由应用生成，不接受界面填写（2026-12-30 用户拍板）。
# 去掉易混淆字符（0/O/1/l/I），手机上手输也不容易看错。
_SMB_PW_ALPHABET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_smb_password(length=16):
    """生成一个随机 SMB 密码。只含字母数字，去易混淆字符。"""
    return "".join(secrets.choice(_SMB_PW_ALPHABET) for _ in range(length))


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
    # 含小米账号标识，别给别人读：0o600；临时文件唯一名，防并发写互相覆盖（P1#9）
    paths.atomic_write_text(
        path, json.dumps(data, ensure_ascii=False, indent=2), 0o600)


# ---------------- 映射表 ----------------

def _normalize(row):
    """把一行用户记录收敛成同一个形状。

    2026-12-27：以前 mike 那行只有 dataRoot、hd123 那行只有 folders，
    同样是「一个用户」字段却不一样。现在统一成：
        schemaVersion / username / folders[] / xiaomi? / smb?
    dataRoot 只作为读时的兼容别名（见 _folders_of），不再落盘。
    """
    row = dict(row or {})
    out = {
        "schemaVersion": PROFILE_VERSION,
        "username": str(row.get("username") or ""),
        "folders": _folders_of(row),
    }
    xi = row.get("xiaomi")
    if isinstance(xi, dict) and xi.get("accountKey"):
        out["xiaomi"] = {
            "accountKey": str(xi.get("accountKey") or ""),
            "tail": str(xi.get("tail") or ""),
            "boundAt": int(xi.get("boundAt") or 0),
        }
        if xi.get("userId"):
            out["xiaomi"]["userId"] = str(xi.get("userId"))   # 设备归属判定用
    smb = row.get("smb")
    if isinstance(smb, dict) and smb.get("user"):
        # root：该用户 SMB 共享的根目录（可空 = 走 share_path() 的默认推算）。
        # 用户可以在界面上改成自己的实际路径；留空就用应用 share 下的默认目录。
        out["smb"] = {"user": str(smb.get("user") or ""),
                      "password": str(smb.get("password") or ""),
                      "share": HYPER_SHARE,
                      "root": str(smb.get("root") or "").strip().rstrip("/")}
    return out


_warned_profiles = set()


def _read_profile(uid):
    p = paths.user_profile(uid)
    data = _read_json(p)
    if not isinstance(data, dict) and os.path.isfile(p) and p not in _warned_profiles:
        # 2026-12-27 教训：档案文件在、但属主/权限不对（例如被 root 写成 0600）时，
        # 读出来是 None → 这个用户看起来「没有绑定关系」，互传入口跟着消失，
        # 界面和日志都没有任何提示。这里留一条痕，别再靠猜。
        _warned_profiles.add(p)
        msg = "用户档案读不出来（属主/权限或格式问题）：%s" % p
        try:
            import console
            console.write_user_error(msg)
        except Exception:
            print("[users-map] " + msg, flush=True)
    return data if isinstance(data, dict) else None


def _save_user(uid, row):
    """只写这个用户自己的档案。

    以前每次 add_folder/bind 都要「读整份 users-map.json → 改 → 整份重写」，
    两个用户同时改会互相覆盖（没有锁）。改成一人一个文件后天然无争用。
    """
    uid = str(uid or "")
    if not uid.isdigit():
        return False
    p = paths.user_profile(uid)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        data = _normalize(row)
        data["updatedAt"] = _now()
        tmp = "%s.tmp.%d" % (p, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
        return True
    except OSError:
        return False


def load_map():
    """{uid: {username, folders[], xiaomi?, smb?}}。

    先读新布局 users/<uid>/profile.json，再回落旧 users-map.json
    （迁移脚本跑过之后旧文件会进 legacy/，回落自然失效）。
    """
    users = {}
    try:
        for name in sorted(os.listdir(paths.users_dir())):
            if not name.isdigit():
                continue
            data = _read_profile(name)
            if isinstance(data, dict):
                users[name] = _normalize(data)
    except OSError:
        pass
    old = (_read_json(LEGACY_MAP_FILE) or {}).get("users")
    if isinstance(old, dict):
        for uid, row in old.items():
            uid = str(uid)
            if uid.isdigit() and uid not in users and isinstance(row, dict):
                users[uid] = _normalize(row)
    return users


def save_map(users):
    """整份写回（迁移/批量用）。日常改单个用户请直接用 _save_user。"""
    for uid, row in (users or {}).items():
        _save_user(uid, row)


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


def bind(uid, username, account_key, tail="", user_id=""):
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
    # 反向也要唯一：一个 fnOS 账号 ↔ 一个小米账号。
    # 否则同一个小米账号被两个用户各扫一次，就出现「一号多绑」，
    # 两边都会把对方账号的设备当成自己的。
    for other_uid, other_row in users.items():
        if other_uid == uid:
            continue
        oxi = other_row.get("xiaomi") if isinstance(other_row.get("xiaomi"), dict) else {}
        if oxi.get("accountKey") == key:
            return False, "该小米账号已绑定 %s，请管理员先在那里解绑" % (
                other_row.get("username") or other_uid)
    if bound == key:
        # 已绑同一账号：补一次 share 视图（管理员可能刚配好 SMB）
        if user_id and not xi.get("userId"):
            xi["userId"] = str(user_id)
            row["xiaomi"] = xi
        row.setdefault("xiaomi", xi)
        users[uid] = row
        _save_user(uid, row)
        return True, ""
    row["username"] = username
    row["xiaomi"] = {"accountKey": key, "tail": str(tail or ""), "boundAt": _now()}
    if user_id:
        row["xiaomi"]["userId"] = str(user_id)
    users[uid] = row
    _save_user(uid, row)
    return True, ""


def set_smb(uid, user=None, password=None, share=HYPER_SHARE, root=None):
    """给某个 fnOS 用户配 SMB 账号与共享根目录。密码由应用随机生成。

    user    必须是该 fnOS 用户名（SMB 账号名 = 系统用户名，实测 Samba 强制要求
            每个 SMB 账号都能在 unix passwd 里找到，虚拟账号会报
            "smbpasswd database is corrupt!"）。None = 保留原值。
    password 界面不再填写。None 或空串 = 保留已有密码；只有「原来就没有」时才生成
            新的。需要重置密码请显式传 None 且先清掉原值，或直接调 reset_smb_password。
    root    SMB 共享根目录。None = 不改；空串 = 回到默认推算（share_path）。
    share   共享名，固定 XiaomiStorage。
    """
    uid = str(uid or "")
    if not uid:
        return False, "缺少 uid"
    users = load_map()
    row = users.get(uid) or {}
    cur = row.get("smb") if isinstance(row.get("smb"), dict) else {}
    cur_user = str(cur.get("user") or "")
    cur_pw = str(cur.get("password") or "")
    cur_root = str(cur.get("root") or "")

    new_user = str(user if user is not None else cur_user).strip()
    new_pw = str(password or "").strip() or cur_pw
    if not new_pw:
        # 首次配置：应用生成随机密码（用户拍板：界面不填密码，密码由我们管）
        new_pw = generate_smb_password()
    new_root = cur_root if root is None else str(root or "").strip().rstrip("/")
    if new_root and not new_root.startswith("/"):
        return False, "共享根目录必须是绝对路径"

    row["smb"] = {"user": new_user, "password": new_pw,
                  "share": HYPER_SHARE, "root": new_root}
    users[uid] = row
    _save_user(uid, row)
    return True, ""


def reset_smb_password(uid):
    """重新随机生成某用户的 SMB 密码（界面上「重新生成」按钮用）。"""
    uid = str(uid or "")
    if not uid:
        return False, "缺少 uid", ""
    users = load_map()
    row = users.get(uid) or {}
    cur = row.get("smb") if isinstance(row.get("smb"), dict) else {}
    if not cur.get("user"):
        return False, "该用户还没配 SMB 账号", ""
    pw = generate_smb_password()
    row["smb"] = {"user": str(cur.get("user") or ""), "password": pw,
                  "share": HYPER_SHARE,
                  "root": str(cur.get("root") or "")}
    users[uid] = row
    _save_user(uid, row)
    return True, "", pw


def set_storage(uid, data_root=None, user=None, password=None, share=HYPER_SHARE,
                root=None):
    """管理员给某个 fnOS 用户配「数据根 + SMB 凭据」。

    data_root：该用户数据落在哪（授权目录）；配了就不再走 <容器>/<账号目录> 那层。
    2026-12-26 起它只是「文件管理列表的第一项」：授权目录是列表，
    不再由一次授权升格成全局唯一的数据根（见 add_folder）。
    user/password：该用户连 SMB 用的账号与密码。密码由应用随机生成（2026-12-30 起
    界面不再填写），这里传空 = 保留原值，原本也没有才生成。
    root：SMB 共享根目录（可空 = 用 share_path 默认推算）。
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
        cur = _folders_of(row)
        root = root.rstrip("/")
        if root in cur:
            cur.remove(root)
        cur.insert(0, root)             # 指定的目录排到第一项
        row["folders"] = cur
        row["dataRoot"] = cur[0]        # 降级为列表第一项，仅供旧逻辑读取
    if user is not None or password is not None or root is not None:
        cur = row.get("smb") if isinstance(row.get("smb"), dict) else {}
        new_user = str(user if user is not None else cur.get("user") or "").strip()
        new_pw = str(password or "").strip() or str(cur.get("password") or "")
        if not new_pw:
            new_pw = generate_smb_password()
        new_root = (str(cur.get("root") or "") if root is None
                    else str(root or "").strip().rstrip("/"))
        if new_root and not new_root.startswith("/"):
            return False, "共享根目录必须是绝对路径"
        row["smb"] = {
            "user": new_user,
            "password": new_pw,
            # 共享名固定为系统管理的那个，不从历史值继承（老值是手工段的名字，
            # 系统重建时会被抹掉，留着只会把错名写回 lyra-storage.json）。
            "share": HYPER_SHARE,
            "root": new_root,
        }
    users[uid] = row
    _save_user(uid, row)
    return True, ""


def _folders_of(row):
    """从映射表的一行算出「文件管理授权目录列表」（有序、去重）。

    老数据只有 dataRoot：迁移成单元素列表，并保持它在第一项，
    这样 data_root(uid) 的返回值对老用户完全不变。
    """
    out = []
    raw = (row or {}).get("folders")
    if isinstance(raw, list):
        for p in raw:
            p = str(p or "").strip().rstrip("/")
            if p.startswith("/") and p not in out:
                out.append(p)
    legacy = str((row or {}).get("dataRoot") or "").strip().rstrip("/")
    if legacy.startswith("/") and legacy not in out:
        out.insert(0, legacy)
    return out


def folders(uid):
    """该 fnOS 用户的文件管理授权目录列表（互相独立，可增删）。"""
    return _folders_of(get(uid) or {})


def backup_related(path, backup_root):
    """这个路径是不是备份根本身、它的祖先或子孙（= 不能做软链接投影）。

    软链接投影是「设备目录/<目录名> -> 授权目录」，而备份根本身就是设备目录的
    挂载位置。把备份根加进投影列表会自引用成环，所以列表里一律排除。
    """
    p = str(path or "").rstrip("/")
    root = str(backup_root or "").rstrip("/")
    if not p or not root:
        return False
    return p == root or p.startswith(root + "/") or root.startswith(p + "/")


def camera_related(path, uid=None):
    """这个路径是不是监控录像存储根（含其子目录或祖先目录）。

    监控目录由相机模块自己授权给应用（pickDir 会写进 TRIM_DATA_ACCESSIBLE_PATHS），
    但它不是「文件管理授权目录」：不该投影成软链给手机，也不该能被手机删录像。
    用户自己的数据根如果恰好是录像根的上级，仍按数据根放行，避免误伤主目录。
    """
    p = str(path or "").rstrip("/")
    if not p:
        return False
    try:
        import camera_store
        roots = camera_store.storage_roots()
        if uid:
            current = str((camera_store.load(str(uid)) or {}).get("storageRoot") or "").rstrip("/")
            if current and current not in roots:
                roots.append(current)
    except Exception:
        roots = []
    if any(p == c or p.startswith(c + "/") for c in roots):
        return True
    if any(c.startswith(p + "/") for c in roots):
        if uid and p == data_root(str(uid)):
            return False
        return True
    return False


def link_targets(uid, backup_root=""):
    """该用户可做软链接投影的目录 = 授权目录列表排除备份根相关项。"""
    if not backup_root:
        try:
            import backup_info
            backup_root = str(backup_info._container_dir() or "").rstrip("/")
        except Exception:
            backup_root = ""
    return [p for p in folders(uid)
            if not backup_related(p, backup_root) and not camera_related(p, uid)]


def add_folder(uid, path):
    """把一次授权追加进该用户的文件管理列表（去重）。

    只动列表，**不改写**备份根 / SMB 共享根 / 迁移目标（口径见 README 铁律 2）。
    返回 (ok, reason, 最新列表)。
    """
    uid = str(uid or "")
    path = str(path or "").strip().rstrip("/")
    if not uid:
        return False, "缺少 uid", []
    if not path.startswith("/"):
        return False, "目录必须是绝对路径", []
    users = load_map()
    row = users.get(uid) or {}
    cur = _folders_of(row)
    if camera_related(path, uid):
        return False, "监控录像存储目录或其上级目录不能加入文件管理", cur
    if path not in cur:
        cur.append(path)
    row["folders"] = cur
    row["dataRoot"] = cur[0]            # 第一项同步进旧字段，兼容旧读取方
    users[uid] = row
    _save_user(uid, row)
    return True, "", cur


def remove_folder(uid, path):
    """从该用户的文件管理列表里删掉一项（其余保持原顺序）。"""
    uid = str(uid or "")
    path = str(path or "").strip().rstrip("/")
    if not uid:
        return False, "缺少 uid", []
    users = load_map()
    row = users.get(uid) or {}
    cur = [p for p in _folders_of(row) if p != path]
    row["folders"] = cur
    if cur:
        row["dataRoot"] = cur[0]
    else:
        row.pop("dataRoot", None)
    users[uid] = row
    _save_user(uid, row)
    return True, "", cur


def data_root(uid):
    """兼容读取：数据根 = 文件管理列表的第一项（没有列表就是空串）。"""
    cur = folders(uid)
    return cur[0] if cur else ""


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


def bind_account(account_key, uid, username="", tail="", user_id=""):
    """管理员手动把某个小米账号绑到指定 fnOS 用户（账号 → 用户 方向）。

    和 bind(uid, ...) 的区别：那个是「这个用户第一次扫码时认领账号」，
    这个是管理员在界面上指定「这个账号归哪个用户」，方向相反。
    两边都查，避免一个账号挂两个用户、或一个用户挂两个账号。
    """
    key, uid = str(account_key or ""), str(uid or "")
    if not key or not uid:
        return False, "缺少小米账号标识或 fnOS 用户"
    users = load_map()
    owner = ""
    for u, row in users.items():
        xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
        if xi.get("accountKey") == key:
            owner = u
            break
    if owner and owner != uid:
        return False, "该小米账号已绑定 %s，请先在那里解绑" % (users[owner].get("username") or owner)
    row = users.get(uid) or {"username": username}
    xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
    bound = str(xi.get("accountKey") or "")
    if bound and bound != key:
        return False, "该用户已绑定别的小米账号（尾号 %s），请先解绑" % (xi.get("tail") or "?")
    if bound == key:
        return True, ""
    if username:
        row["username"] = username
    row["xiaomi"] = {"accountKey": key, "tail": str(tail or ""), "boundAt": _now()}
    if user_id:
        row["xiaomi"]["userId"] = str(user_id)
    users[uid] = row
    _save_user(uid, row)
    return True, ""


def unbind_account(account_key):
    """按小米账号解绑（不是按 uid）。返回被解绑的 uid，没绑返回空串。"""
    key = str(account_key or "")
    if not key:
        return ""
    users = load_map()
    hit = ""
    for uid, row in users.items():
        xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
        if xi.get("accountKey") == key:
            row.pop("xiaomi", None)
            users[uid] = row
            hit = uid
            break
    if hit:
        _save_user(uid, row)
    return hit


def account_bindings():
    """小米账号 key → 它绑在哪个 fnOS 用户上（给管理界面用）。"""
    out = {}
    for uid, row in load_map().items():
        xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
        key = str(xi.get("accountKey") or "")
        if key:
            out[key] = {"uid": uid, "username": row.get("username", ""),
                        "tail": xi.get("tail", ""),
                        "boundAt": _stamp(xi.get("boundAt")),
                        "dataRoot": str(row.get("dataRoot") or "")}
    return out


def unbind(uid):
    users = load_map()
    row = users.get(str(uid or ""))
    if not row:
        return False
    row.pop("xiaomi", None)
    users[str(uid)] = row
    _save_user(uid, row)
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
    # custom.conf 是全局段（优先，且系统不重写）；<uid>.share.conf 是该用户专属。
    # 两个文件合并，同名段以 custom.conf 为准（与 samba 的 include 顺序一致）。
    #
    # custom.conf 里现在只放一行 `include = <appdata>/smb-xiaomi.conf`（安装/配置回调写的），
    # 真正的 [XiaomiStorage] 段在那个文件里。所以必须跟进 include 链，否则读不到共享。
    def _expand(target):
        # 私有 smbd 下 %U = 连接账号的**用户名**，%Y 在私有实例里运行时不展开
        # （系统 smbd 里 %Y 才是 uid）。读文件时必须先替换，否则会去开一个叫
        # 字面 `%U.conf` 的文件，永远读不到共享段。
        row = get(uid) or {}
        name = str(row.get("username") or "")
        return target.replace("%U", name).replace("%Y", str(uid or ""))

    def _read(p, depth=0):
        try:
            with open(_expand(p), encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return ""
        if depth >= 3:            # 防 include 环
            return text
        extra = []
        for line in text.splitlines():
            m = re.match(r"^\s*include\s*=\s*(.+?)\s*$", line)
            if not m:
                continue
            target = m.group(1).strip()
            if not target.startswith("/") or target == "registry":
                continue          # 相对路径/registry 一律不跟
            extra.append(_read(target, depth + 1))
        return text + "\n" + "\n".join(extra) if extra else text

    def _rows_from(text):
        out = []
        for sec in _parse_share_conf(text):
            if sec["name"].lower() == "global":
                continue          # [global] 不是共享，别混进列表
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
            # path 里可能带 %U / %Y 变量，前端要看到「这个用户实际落在哪」，先替换掉。
            raw_path = keys.get("path", "")
            shown_path = raw_path
            if raw_path:
                row = get(uid) or {}
                shown_path = (raw_path
                              .replace("%U", str(row.get("username") or ""))
                              .replace("%Y", str(uid or "")))
            out.append({
                "name": sec["name"],
                "path": shown_path,
                "pathRaw": raw_path,
                "validUsers": keys.get("valid users", ""),
                "readOnly": read_only,
            })
        return out

    # 2026-12-30 修：私有 smbd 模式下共享段在应用自己的 SHARES_DIR/<用户名>.conf，
    # 系统 /etc/samba 里没有（审核也要求应用不写系统配置）。以前只读系统两条路径
    # → hyper_share() 恒为 None → 界面报「系统里还没有 XiaomiStorage 共享」，
    # 把管理员引去向 fnOS 建系统共享，实际私有 smbd 早就提供这个共享了。
    #
    # 顺序：应用私有共享段优先（它就是当前生效的那份），再兼容系统 smbd 模式
    # （custom.conf 先、<uid>.share.conf 后，同名 section 取第一个）。
    row = get(uid) or {}
    username = str(row.get("username") or "").strip()
    sources = []
    if username:
        sources.append(_read(os.path.join(SHARES_DIR, "%s.conf" % username)))
    sources.append(_read(SMB_CUSTOM_CONF))
    sources.append(_read(os.path.join(SMB_USERS_DIR, "%s.share.conf" % str(uid or ""))))
    rows, seen = [], set()
    for parsed in (_rows_from(text) for text in sources):
        for row in parsed:
            if row["name"] in seen:
                continue
            seen.add(row["name"])
            rows.append(row)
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
        folders = _folders_of(row)
        out.append({
            "uid": key,
            "username": row.get("username", ""),
            "bound": bool(xi.get("accountKey")),
            "xiaomiTail": xi.get("tail", ""),
            "boundAt": _stamp(xi.get("boundAt")),
            # share 为 None 表示管理员还没给这个用户配 SMB，此时不能下发凭据
            "share": share,
            "smbReady": bool((row.get("smb") or {}).get("user")),
            # SMB 共享根（手机连上来看到的那个根）：用户可在界面改成自己的实际路径。
            "smbRoot": share_path(key),
            # dataRoot 只作兼容别名：新布局不再落盘这个字段，取文件管理列表第一项。
            # 之前直接读 row["dataRoot"] 会恒为空，界面「数据根目录」输入框跟着空白（P1#10）。
            "dataRoot": folders[0] if folders else "",
            "folders": folders,
        })
    return out


def fnos_users():
    """可作为数据归属的 fnOS 用户 = 有 /vol<N>/<uid> 目录的那些。

    不能用 os.listdir("/vol2")：/vol1 和 /vol2 是 d--------- root:root（700），
    应用身份列不出目录（实测 Permission denied）。但 /vol<N>/<uid> 本身可以直接
    stat（isdir 返回 True），所以改成遍历 /etc/passwd 再逐个试。

    这个判据也自动排除应用账号：mike-hyper(887)、pengpai.yueqihe(893)、
    Harness(905)、wechat-on-cloud(919) 都没有 /vol<N>/<uid>，真实用户 mike(1000)
    有 /vol1/1000 和 /vol2/1000。
    """
    out = []
    try:
        with open("/etc/passwd", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split(":")
                if len(parts) < 7 or not parts[2].isdigit():
                    continue
                name, uid = parts[0], parts[2]
                n = int(uid)
                if n < 1000 or n >= 60000:      # 排除系统账号与 libvirt-qemu(64055)
                    continue
                vols = [v for v in ("vol1", "vol2", "vol3", "vol4")
                        if os.path.isdir(os.path.join("/" + v, uid))]
                if not vols:
                    continue                    # 没有数据目录 = 应用账号，不给绑
                out.append({"uid": uid, "username": name, "volumes": vols})
    except OSError:
        pass
    return sorted(out, key=lambda x: int(x["uid"]))

# ── 每用户共享段（2026-12-26 方案 D）──────────────────────────────────────
# 一个 fnOS 用户一个文件，共享名固定 XiaomiStorage（小米生态按名字接入）。
# 只有配了数据根的用户才生成 —— 没配置 = 没有共享 = 手机端看不到。

SHARE_BODY = """\
# 由澎湃互联按 fnOS 用户生成，请勿手改（应用会覆盖）。
# 共享名固定 XiaomiStorage：小米生态（文件管理器 / 手机备份）按名字接入，改名即失效。
# 该用户：{user}（uid {uid}）
[{share}]
\tpath = {path}
\tvalid users = {user}
\tbrowseable = yes
\tavailable = yes
\twriteable = yes
\thide special files = yes
\thide unreadable = yes
\toplocks = yes
\tforce user = {force_user}
\tcreate mask = 0660
\tdirectory mask = 0770
\tvfs objects = full_audit trim recycle
\trecycle:repository = .recycle/%U
\trecycle:keeptree = yes
\trecycle:versions = yes
\trecycle:touch = no
\trecycle:maxsize = 0
\trecycle:exclude = *.tmp,*.temp
\tveto files = /.pengpai-backup-managed/.guicang-managed/.guicang-restore/.guicang-trash/.recycle/
"""

INCLUDE_BODY = """\
# 由 cmd/install_callback / config_callback 生成；属主 mike-hyper，应用可改。
# 每个 fnOS 用户一个共享段，放在 shares/<用户名>.conf。
# %U = 连接账号的用户名（实测：私有 smbd 下 %U 运行时按会话展开并重读，
# 所以应用改完立即生效、不需要 reload；%Y 在私有实例里不展开，别改回去）。
include = {shares}/%U.conf
"""


def _force_user():
    """共享段里 force user 用谁：默认就是应用自己的运行身份（mike-hyper）。"""
    env = os.environ.get("MH_SMB_FORCE_USER")
    if env:
        return env
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        return "mike-hyper"


def share_path(uid):
    """该用户的 SMB 共享根目录（手机连上来看到的那个根）。

    优先级（2026-12-30 用户拍板：新用户默认应用 share 下，用户手动改才变）：
      ① profile 里显式设的 smb.root（界面上改的那个）
      ② 备份设置里的 path（老用户升级沿用，不搬迁数据）
      ③ 应用 share 下的默认目录 backup/<uid>（新用户落这里）
    全都拿不到才返回空串（= 不生成共享）。

    注意：**授权目录（folders）不参与**。它管的是「文件管理能看到哪些目录」，
    不是 SMB 共享根。以前把 folders[0] 当共享根，会让新用户默认落到
    /vol2/<uid>/xxx 而不是应用 share 下，与拍板口径不符（2026-12-30 修正）。
    """
    row = get(uid) or {}
    smb = row.get("smb") if isinstance(row.get("smb"), dict) else {}
    explicit = str(smb.get("root") or "").strip().rstrip("/")
    if explicit.startswith("/"):
        return explicit
    try:
        import user_settings
        root = user_settings.backup_root(uid)
        if root:
            return str(root).rstrip("/")
    except Exception:
        pass
    # 新用户没有单独设置时，默认共享根也落到应用 share 下，不能返回空让 SMB 消失。
    try:
        import backup_info
        return backup_info.user_container(uid).rstrip("/")
    except Exception:
        return ""


def share_file(uid):
    """该用户的共享段文件名。

    2026-12-30 起**必须用用户名**：私有 smbd 下 `include = .../shares/%U.conf`
    的 `%U` 是连接账号的**用户名**，实测 `%Y`（系统 smbd 里是 uid）在私有实例
    里运行时不展开（启动时变成 0.conf，连接直接 BAD_NETWORK_NAME）。
    拿不到用户名就返回空串（调用方据此判定「不生成共享」）。
    """
    row = get(uid) or {}
    name = str(row.get("username") or "").strip()
    if not name:
        return ""
    safe = re.sub(r"[^A-Za-z0-9._-]", "", name)
    return os.path.join(SHARES_DIR, safe + ".conf") if safe else ""


def include_line():
    """全局 smb.conf 里那行 include —— %U = 连接账号用户名。"""
    return "include = %s/%%U.conf" % SHARES_DIR


def sync_share(uid):
    """按映射表生成/删除某个 fnOS 用户的共享段。

    返回 (ok, reason)：
      ok=True  → 已生成（或已按「未配置」删除）
      ok=False → 写失败（原因给前端）
    """
    uid = str(uid or "")
    if not uid:
        return False, "缺少 uid"
    row = get(uid) or {}
    user = str(row.get("username") or "")
    path = share_path(uid)
    target = share_file(uid)
    if not user or not path:
        # 没配置（没有数据根 / 没有用户名）→ 不提供共享，顺手清掉旧文件
        if not target:
            # 连用户名都没有（极早期数据），旧文件无从定位；sync_all_shares 会按
            # 「不在 wanted 集合里」清掉 shares 目录下所有残留 .conf。
            return True, "缺少用户名，不提供 %s 共享" % HYPER_SHARE
        try:
            os.remove(target)
        except FileNotFoundError:
            pass
        except OSError as exc:
            return False, "清理旧共享段失败：%s" % exc
        return True, "未配置数据根，不提供 %s 共享" % HYPER_SHARE
    try:
        # 新用户默认根可能还没建；Samba 的 path 不存在会表现为共享打不开。
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            pass
        os.makedirs(SHARES_DIR, exist_ok=True)
        body = SHARE_BODY.format(share=HYPER_SHARE, path=path, user=user,
                                 uid=uid, force_user=_force_user())
        paths.atomic_write_text(target, body, 0o600)
    except OSError as exc:
        return False, "写共享段失败：%s" % exc
    return True, ""


def smb_targets():
    """所有启用了 SMB 的用户 → [{uid, username, password, path}]。

    私有 smbd 按这个清单生成 shares/<用户名>.conf 与 smbpasswd。
    只收录「配了 SMB 账号 + 有密码 + 系统 passwd 里确实有该用户」的记录：
    Samba 强制要求 SMB 账号能在 unix passwd 里找到，虚拟账号会报
    `smbpasswd database is corrupt!`（实测日志原文）。
    """
    out = []
    for uid, row in sorted(load_map().items(),
                           key=lambda x: int(x[0]) if str(x[0]).isdigit() else 0):
        smb = row.get("smb") if isinstance(row.get("smb"), dict) else {}
        user = str(smb.get("user") or "").strip()
        pw = str(smb.get("password") or "")
        if not user or not pw:
            continue
        try:
            ent = pwd.getpwnam(user)
        except KeyError:
            continue                    # 系统里没有这个用户，Samba 会拒绝
        path = share_path(uid)
        if not path:
            continue
        out.append({"uid": str(uid), "username": user,
                    "password": pw, "path": path,
                    "sys_uid": ent.pw_uid})
    return out


def write_smbpasswd(path):
    """按映射表重写 smbpasswd 文件（私有 smbd 的 passdb）。

    返回 (ok, count, errors)。密码由应用生成，界面不填；条目格式与系统
    smbpasswd 写的一致（见 ntlm.smbpasswd_line）。
    """
    rows = smb_targets()
    lines, errors = [], []
    for r in rows:
        try:
            lines.append(ntlm.smbpasswd_line(r["username"], r["sys_uid"],
                                             r["password"]))
        except Exception as exc:                     # 单条失败不该拖垮整个文件
            errors.append("%s: %s" % (r["username"], exc))
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        paths.atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""),
                                0o600)
    except OSError as exc:
        return False, 0, errors + [str(exc)]
    return True, len(lines), errors


def sync_all_shares():
    """启动对账：按映射表重生成所有共享段，并删掉没有对应配置的残留文件。"""
    out = {"written": [], "removed": [], "errors": []}
    wanted = set()
    for row in view():
        uid = str(row.get("uid") or "")
        ok, reason = sync_share(uid)
        if ok:
            target = share_file(uid)
            if share_path(uid) and target:
                wanted.add(os.path.basename(share_file(uid)))
            else:
                out["removed"].append(uid)
        else:
            out["errors"].append("%s: %s" % (uid, reason))
    try:
        for name in os.listdir(SHARES_DIR):
            if not name.endswith(".conf") or name in wanted:
                continue
            try:
                os.remove(os.path.join(SHARES_DIR, name))
                out["removed"].append(name[:-5])
            except OSError:
                pass
    except FileNotFoundError:
        pass
    except OSError as exc:
        out["errors"].append("扫描 shares 目录失败：%s" % exc)
    out["written"] = sorted(wanted)
    return out


def ensure_include():
    """确保 smb-xiaomi.conf 里那行 include 在（应用可写，不需要 root）。"""
    want = include_line()
    try:
        text = open(INCLUDE_FILE, encoding="utf-8", errors="replace").read()
    except OSError:
        text = ""
    if want in text:
        return True, ""
    body = INCLUDE_BODY.format(shares=SHARES_DIR)
    try:
        os.makedirs(VAR_DIR, exist_ok=True)
        paths.atomic_write_text(INCLUDE_FILE, body, 0o600)
    except OSError as exc:
        return False, "写 %s 失败：%s" % (INCLUDE_FILE, exc)
    return True, "已写入 include 行"
