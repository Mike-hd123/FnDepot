"""澎湃备份信息读取（只读）。

数据来源：
- 旧版备份应用的 application.json —— 设置/保留份数/服务状态（可选，环境变量显式给出）
- 旧版备份应用的 connection-status.json —— 设备连接诊断（可选，环境变量显式给出）
- <备份根>/<账号目录>/backups/guicang-devices/<设备名--设备ID>/ —— 每台设备目录
  - .AllBackup/<批次时间戳>/ —— 一次备份的全部文件
  - download -> 授权目录投影（补丁建的符号链接）

只读，不修改备份数据。路径不可读时返回 available=false，由界面降级提示。

设备来源（三层并集，缺哪层都不报错）：
- 备份目录 <root>/<账号>/backups/guicang-devices/<型号--ID>/ —— 备份过的设备
- application.json 的 devices[] —— 澎湃 console 持久化的"链接过的设备"
  （Go 结构体字段逆向实证：Devices.json:"devices"，字段含 online/lastSeen/model）
- connection-status.json 的 devices[] —— 当前在线（id=sha256(DID)[:12]）

批次详情（什么应用多少数据）直接扫物理目录，不依赖状态文件：
- .AppBackup/<批次>/<包名>/ 或 .AppBackup/<包名>/<批次>/（两种布局都兼容）
- .AllBackup/<批次>/<分类>/（DCIM/图片/下载…逐目录大小）
深目录用时间预算防卡（超时置 truncated=true，界面显示 ≈）。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
import threading
import shutil
import time

import paths

# 旧版备份应用的状态文件（可选只读兼容）。默认不指向任何外部应用路径，
# 需要读历史状态时由环境变量显式给出，避免把别的应用包名/绝对路径写死在包里。
LEGACY_STATE = (os.environ.get("MH_LEGACY_BACKUP_STATE") or "").strip().rstrip("/")
LEGACY_CONN = (os.environ.get("MH_LEGACY_CONN_JSON") or "").strip()
APP_JSON = os.path.join(LEGACY_STATE, "application.json") if LEGACY_STATE else ""
CONN_JSON = LEGACY_CONN

# ── 迁移澎湃备份后端：优先用本应用自己的状态源 ─────────────────────────
# 在线/离线：本应用 lyra 栈（native_udp_server.py）每次连上手机都会写
#   $VAR_DIR/connection-status.json，schema 与澎湃备份完全一致：
#   {"state":"connected","authenticated":true,"devices":[{"id","name","model",
#     "marketName","osVersion","lastSeen","authenticated"}],"transferPeers":{…}}
# 设置/记录：本应用自己的 backup-state.json（settings/records/devices），
#   读不到时才退回澎湃备份的 application.json。
VAR_DIR = (os.environ.get("VAR_DIR") or os.environ.get("TRIM_PKGVAR")
           or "/var/apps/mike-hyper/var")
OWN_CONN_JSON = os.path.join(VAR_DIR, "connection-status.json")
OWN_STATE_JSON = os.path.join(VAR_DIR, "backup-state.json")
# lastSeen 超过这个秒数就判离线（默认 5 分钟；手机断开后 lyra 不会主动清 devices[]）
ONLINE_WINDOW = int(os.environ.get("BACKUP_ONLINE_WINDOW") or 900)


def _state_path():
    """设置/记录来源：优先自己的 backup-state.json，没有可读的旧版状态时仍用自己的。"""
    if os.access(OWN_STATE_JSON, os.R_OK):
        return OWN_STATE_JSON
    if APP_JSON and os.access(APP_JSON, os.R_OK):
        return APP_JSON
    return OWN_STATE_JSON


def _conn_path():
    """在线状态来源：优先本应用 lyra 栈写的 connection-status.json。"""
    if os.access(OWN_CONN_JSON, os.R_OK):
        return OWN_CONN_JSON
    if CONN_JSON and os.access(CONN_JSON, os.R_OK):
        return CONN_JSON
    return OWN_CONN_JSON

# 澎湃备份的六个内容分类（从 guicang-console 逆向实证：
# const contentCategories=[['images',...],['communications',...],['files',...],
# ['system',...],['chats',...],['apps',...]]）——顺序与文案都照抄，保持一致。
CONTENT_CATEGORIES = [
    ("images", "图片"),
    ("communications", "短信、联系人和通话记录"),
    ("files", "音频、视频和文档"),
    ("system", "其他系统应用数据"),
    ("chats", "QQ、微信"),
    ("apps", "第三方应用程序和应用数据"),
]
CATEGORY_LABELS = dict(CONTENT_CATEGORIES)

# .AllBackup 下物理目录 → 澎湃分类
DIR_CATEGORY = {
    "DCIM": "images", "Pictures": "images", "Camera": "images",
    "Download": "files", "Downloads": "files", "Documents": "files",
    "Music": "files", "Movies": "files", "Videos": "files",
    "Recordings": "files", "Audio": "files",
    "SMS": "communications", "CallLog": "communications", "Contacts": "communications",
}

# 聊天类包名（澎湃 chats = QQ、微信）
CHAT_PACKAGES = {
    "com.tencent.mm": "微信",
    "com.tencent.mobileqq": "QQ",
    "com.tencent.tim": "TIM",
    "com.tencent.wework": "企业微信",
}
# 常见应用友好名（未收录的直接显示包名，不猜）
PACKAGE_LABELS = {
    **CHAT_PACKAGES,
    "com.tencent.mm.plugin": "微信",
    "com.xiaomi.channel": "米聊",
    "com.alibaba.android.rimet": "钉钉",
    "com.ss.android.ugc.aweme": "抖音",
    "com.sina.weibo": "微博",
    "com.taobao.taobao": "淘宝",
    "com.jingdong.app.mall": "京东",
    "com.xunmeng.pinduoduo": "拼多多",
    "com.netease.cloudmusic": "网易云音乐",
    "com.tencent.qqmusic": "QQ音乐",
    "com.eg.android.AlipayGphone": "支付宝",
    "com.autonavi.minimap": "高德地图",
    "com.baidu.BaiduMap": "百度地图",
}
# 系统应用：小米/安卓/厂商框架包（归 system，不算第三方 apps）
SYSTEM_PACKAGE_PREFIXES = ("com.miui.", "com.android.", "com.google.", "miui.")


def _classify_package(pkg):
    """包名 → 澎湃分类 key（chats > system > apps）。"""
    if pkg in CHAT_PACKAGES:
        return "chats"
    if pkg.startswith(SYSTEM_PACKAGE_PREFIXES):
        return "system"
    return "apps"


def _package_label(pkg):
    """包名 → 展示名（未收录的返回空串，界面回落到包名）。"""
    return PACKAGE_LABELS.get(pkg, "")


def _classify_dir(dirname):
    """物理数据目录 → 澎湃分类 key（未映射的归 files，不丢数据）。"""

    return DIR_CATEGORY.get(dirname, "files")
# 批次目录名宽容匹配：常见 20261222_090000 / 20261222-090000 / 20261222090000，
# 只拦路径穿越与空白，避免真实布局稍有差异就整页报「批次号非法」。
BATCH_ID = re.compile(r"^[0-9][0-9_-]{5,31}$")

# 布局三（真机实测 2026-12-23，澎湃备份 Android 端实际产物）：
#   .AllBackup/<批次>/ 下直接是文件，不再分目录
#     <应用名>(<包名>).bak            → 一个应用一份备份
#     backup_audio.zip / backup_doc.zip / backup_image.zip → 媒体数据包
#     descript.xml / end             → 清单与结束标记，不计入
APP_BAK = re.compile(r"^(?P<label>.+?)\((?P<pkg>[A-Za-z0-9_.]+)\)\.bak$")
# 媒体数据包统一并到澎湃六分类里（否则 audio 这类新 key 会被界面丢掉）
MEDIA_ZIP = {
    "backup_audio.zip": ("files", "音频、视频和文档"),
    "backup_doc.zip": ("files", "音频、视频和文档"),
    "backup_video.zip": ("files", "音频、视频和文档"),
    "backup_image.zip": ("images", "图片"),
    "backup_images.zip": ("images", "图片"),
}
DEVICE_DIR_ID = re.compile(r"(?:[A-Za-z0-9_ \u4e00-\u9fff-]{1,32}--)?([0-9a-f]{12})$")

# 备份根目录的候选：application.json 的 roots 优先；兜底只按当前用户的卷动态算，
# 不再写死某台开发机的 /vol2/1000。FALLBACK_ROOTS 留给预览/测试注入。
FALLBACK_ROOTS = []


def _legacy_default_roots():
    """旧版澎湃备份的默认位置（按当前用户卷动态推导，只读提示用）。"""
    uid = str(get_scope() or paths.default_uid())
    if not uid.isdigit():
        return []
    return [os.path.join(user_volume(uid), uid, "backup", "PengpaiBackup")]


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _human(n):
    try:
        n = float(n)
    except Exception:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.1f %s" % (n, unit)) if unit != "B" else ("%d B" % n)
        n /= 1024.0
    return "0 B"


def _dir_size(path, limit_files=200000):
    """目录总字节与文件数。大目录只统计一层，避免卡死。"""
    total = 0
    count = 0
    try:
        for entry in os.scandir(path):
            if count >= limit_files:
                break
            try:
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
                    count += 1
                elif entry.is_dir(follow_symlinks=False):
                    for sub in os.scandir(entry.path):
                        if count >= limit_files:
                            break
                        try:
                            if sub.is_file(follow_symlinks=False):
                                total += sub.stat(follow_symlinks=False).st_size
                                count += 1
                        except OSError:
                            pass
            except OSError:
                pass
    except OSError:
        pass
    return total, count


def _budgeted_size(path, budget_seconds=5.0):
    """深扫目录：总字节/文件数/是否超时截断（true 时界面显示 ≈）。"""
    total = 0
    count = 0
    deadline = time.monotonic() + budget_seconds
    try:
        for current, directories, files in os.walk(path, followlinks=False):
            if time.monotonic() > deadline:
                return total, count, True
            for name in files:
                try:
                    total += os.stat(os.path.join(current, name), follow_symlinks=False).st_size
                    count += 1
                except OSError:
                    pass
    except OSError:
        pass
    return total, count, False


def _device_size(path, budget_seconds=5.0):
    """设备目录总占用：深扫 + 时间预算（_dir_size 只算两层，真机布局是三层）。"""
    total, count, cut = _budgeted_size(path, budget_seconds)
    return total, count


def _snapshot_devices():
    """application.json 的 devices[]（澎湃 console 持久化的链接设备）。"""
    cfg = _read_json(_state_path()) or {}
    raw = cfg.get("devices")
    return [d for d in raw if isinstance(d, dict)] if isinstance(raw, list) else []


# 实时在线设备的补充来源。旧版 lyra 栈会写 connection-status.json，但连接现在由
# HyperConnect 管，那个文件早就不更新了（实测 2026-12-27：devices 为空），于是备份页
# 明明连着却显示「未连接」。console.py 启动时注入一个 provider 把 HC 的实时设备列表接进来。
_LIVE_PROVIDER = {"fn": None}


def set_live_provider(fn):
    """注册实时设备来源（返回 connection-status.json 同构的 dict 列表）。"""
    _LIVE_PROVIDER["fn"] = fn


def hc_id_to_device_id(hc_id):
    """HyperConnect 的设备 id（DID 的十六进制）→ 备份目录用的 id。

    备份目录名是 <型号>--sha256(base64url(DID))[:12]（实测对得上），
    而 HC 给的是 DID 字节的 hex，所以要反解成 base64url 再 sha256。
    """
    try:
        raw = binascii.unhexlify(str(hc_id or "").strip())
    except (binascii.Error, ValueError):
        return ""
    if not raw:
        return ""
    did = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return hashlib.sha256(did.encode("ascii")).hexdigest()[:12]


def _live_devices():
    """当前在线的设备（id=sha256(DID)[:12]）：旧版文件 + 注入的实时来源。"""
    conn = _read_json(_conn_path()) or {}
    raw = conn.get("devices")
    rows = [d for d in raw if isinstance(d, dict)] if isinstance(raw, list) else []
    fn = _LIVE_PROVIDER.get("fn")
    if fn is not None:
        try:
            extra = fn()
        except Exception:
            extra = []
        for d in (extra or []):
            if isinstance(d, dict) and d.get("id"):
                rows.append(d)
    return rows


def _device_id_of(dirname):
    match = DEVICE_DIR_ID.match(dirname)
    return match.group(1) if match else ""


def _stamp(epoch):
    try:
        epoch = int(epoch or 0)
    except (TypeError, ValueError):
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch)) if epoch > 0 else ""


_REMEMBER_TS = {"t": 0.0}


def remember_devices(min_interval=30):
    """把当前在线设备合并进 backup-state.json 的 devices[]。

    澎湃备份同样是持久化到 application.json 的 devices[]（online/lastSeen/model/
    marketName/osVersion），本函数把本应用 lyra 栈的实时连接状态落成同样的历史，
    这样设备断开后备份页仍能显示「离线 · 最近时间」。
    """
    now = time.time()
    if now - _REMEMBER_TS["t"] < min_interval:
        return
    _REMEMBER_TS["t"] = now
    live = _live_devices()
    if not live:
        return
    try:
        cfg = _read_json(OWN_STATE_JSON) or {}
        devs = cfg.get("devices") if isinstance(cfg.get("devices"), list) else []
        by_id = {str(d.get("id") or "").strip(): d for d in devs if isinstance(d, dict)}
        changed = False
        for d in live:
            did = str(d.get("id") or "").strip()
            if not did:
                continue
            cur = by_id.get(did) or {}
            merged = dict(cur)
            merged["id"] = did          # 必须留 id，否则下次读不回来（离线设备就丢了）
            for k in ("name", "model", "marketName", "osVersion"):
                if d.get(k):
                    merged[k] = d[k]
            if d.get("accountUid"):
                merged["accountUid"] = str(d["accountUid"])   # 归属哪个小米账号（多用户隔离用）
            last = int(d.get("lastSeen") or now)
            merged["lastSeen"] = last
            merged["online"] = (bool(d.get("authenticated", True))
                                and (now - last) <= ONLINE_WINDOW)
            if merged != cur:
                by_id[did] = merged
                changed = True
        if changed:
            cfg["devices"] = list(by_id.values())
            os.makedirs(os.path.dirname(OWN_STATE_JSON), exist_ok=True)
            tmp = "%s.tmp.%d" % (OWN_STATE_JSON, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False)
            os.replace(tmp, OWN_STATE_JSON)
    except (OSError, ValueError, TypeError):
        pass


def _fresh_online(device, now=None):
    """在线 = lastSeen 在窗口内 且 未标记未认证（不信任持久化的 online 旧值）。"""
    if not isinstance(device, dict):
        return False
    now = now or int(time.time())
    try:
        last = int(device.get("lastSeen") or 0)
    except (TypeError, ValueError):
        return False
    if not last or (now - last) > ONLINE_WINDOW:
        return False
    return bool(device.get("authenticated", True))


def _scope_xiaomi_uid():
    """当前数据范围的 fnOS 用户绑定的小米 userId（没绑返回空串）。"""
    uid = get_scope()
    if not uid:
        return ""
    try:
        import users_map
        row = users_map.get(uid) or {}
        xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
        return str(xi.get("userId") or "").strip()
    except Exception:
        return ""


def _device_owned(device, scope_uid="", xuid=""):
    """这台设备是否属于当前数据范围（多用户隔离用）。

    - 没有数据范围（后台线程 / 本机运维通道）：保持旧行为，一律并入；
    - 有数据范围但没有绑定小米账号：**不并入**（认不出归属就别显示别人的设备）；
    - 有范围有账号：只并入 accountUid 与之一致的设备。
    """
    if not scope_uid:
        return True
    if not xuid:
        return False
    return str((device or {}).get("accountUid") or "").strip() == xuid


def _linked_device_rows(devdir, snap_devs, live_devs, account_folder=""):
    """三层并集：目录设备 ∪ application.json 设备 ∪ 在线设备。

    每行：name/device_id/online/last_seen(+human)/model/market_name/
    os_version/size(+human)/files/has_backup。deviceId 优先匹配；
    marketName/model 兜底对目录 label（同一台手机换 id 不重复展示）。
    """
    rows = []
    if devdir and os.path.isdir(devdir):
        try:
            for entry in sorted(os.scandir(devdir), key=lambda e: e.name):
                if not entry.is_dir(follow_symlinks=False):
                    continue
                device_id = _device_id_of(entry.name)
                if not device_id:
                    continue
                size, files = _device_size(entry.path)
                rows.append({
                    "name": entry.name,
                    "device_id": device_id,
                    "model": entry.name.split("--")[0] if "--" in entry.name else "",
                    "market_name": "", "os_version": "",
                    "online": False, "last_seen": 0, "last_seen_human": "",
                    "size": size, "size_human": _human(size), "files": files,
                    "has_backup": bool(files) or size > 0,
                    "account_folder": account_folder,
                    "from_dir": True,      # 真在磁盘上扫到的设备目录
                })
        except OSError:
            pass

    snap_by_id = {str(d.get("id") or d.get("deviceId") or "").strip(): d
                  for d in snap_devs if str(d.get("id") or d.get("deviceId") or "").strip()}
    live_by_id = {str(d.get("id") or "").strip(): d
                  for d in live_devs if str(d.get("id") or "").strip()}

    # 已收集的目录设备：补在线状态与元数据
    for row in rows:
        snapshot = snap_by_id.get(row["device_id"])
        live = live_by_id.get(row["device_id"])
        if snapshot:
            snap_last = int(snapshot.get("lastSeen") or 0)
            # 持久化的 online 字段可能是旧值（设备已断开），一律按 lastSeen 新鲜度重算
            row["online"] = (bool(snapshot.get("online"))
                             and snap_last and (int(time.time()) - snap_last) <= ONLINE_WINDOW)
            row["last_seen"] = snap_last
            row["model"] = str(snapshot.get("model") or row["model"] or "")
            row["market_name"] = str(snapshot.get("marketName") or "")
            row["os_version"] = str(snapshot.get("osVersion") or "")
        if live:
            last = int(live.get("lastSeen") or row["last_seen"] or int(time.time()))
            fresh = (int(time.time()) - last) <= ONLINE_WINDOW
            # authenticated=false 是握手失败，也不能算在线
            row["online"] = fresh and bool(live.get("authenticated", True))
            row["last_seen"] = last
            row["model"] = str(live.get("model") or row["model"] or "")
            row["market_name"] = str(live.get("marketName") or row["market_name"] or "")
            row["os_version"] = str(live.get("osVersion") or row["os_version"] or "")
        row["last_seen_human"] = _stamp(row["last_seen"])

    # 链接过但没备份过（或备份已清）的设备也展示
    seen_ids = {row["device_id"] for row in rows}
    scope_uid, xuid = get_scope(), _scope_xiaomi_uid()
    for key, device in list(live_by_id.items()) + list(snap_by_id.items()):
        if key in seen_ids:
            continue
        # 多用户（2026-12-27）：全局 backup-state.json 与 HC 实时设备是整机一份，
        # 不能无条件并进任何人的列表，否则别人的设备名/ID/最后在线时间会串过来。
        if not _device_owned(device, scope_uid, xuid):
            continue
        label = str(device.get("marketName") or device.get("model") or device.get("name") or "").strip()
        if not label or label in ("我的手机", "unknown", "未知设备"):
            label = label or "未命名设备"
        duplicate = False
        for row in rows:
            if row["model"].strip().lower() == label.lower():
                # 同一台手机重新配对换了 id：归并到已有行，不重复展示
                if not row["device_id"]:
                    row["device_id"] = key
                duplicate = True
                break
        if duplicate:
            seen_ids.add(key)
            continue
        seen_ids.add(key)
        rows.append({
            "name": label + "--" + key,
            "device_id": key,
            "model": label,
            "market_name": str(device.get("marketName") or ""),
            "os_version": str(device.get("osVersion") or ""),
            "online": _fresh_online(device),
            "last_seen": int(device.get("lastSeen") or 0),
            "last_seen_human": _stamp(device.get("lastSeen") or 0),
            "size": 0, "size_human": "0 B", "files": 0,
            "has_backup": False,
        })
    return rows


def _authorized_paths():
    """系统授权给本应用的目录（TRIM_DATA_ACCESSIBLE_PATHS），作为备份根候选。"""
    raw = os.environ.get("TRIM_DATA_ACCESSIBLE_PATHS") or ""
    out = []
    for item in raw.split(os.pathsep):
        item = item.strip()
        if item and os.path.isdir(item):
            out.append(item.rstrip("/"))
    return out


def _backup_root_candidates():
    """候选备份根：设置的路径 > 系统授权目录 > 历史默认。不创建任何目录。"""
    cfg = _read_json(_state_path()) or {}
    out = []
    p = (cfg.get("settings") or {}).get("path")
    if isinstance(p, str) and p.strip():
        out.append(p.strip().rstrip("/"))
    for r in (cfg.get("roots") or []):
        if isinstance(r, str) and r.strip():
            out.append(os.path.dirname(r.rstrip("/")) or r.rstrip("/"))
    out.extend(_authorized_paths())
    out.extend(FALLBACK_ROOTS)
    out.extend(_legacy_default_roots())
    seen, uniq = set(), []
    for base in out:
        if base and base not in seen:
            seen.add(base)
            uniq.append(base)
    return uniq


DEVICE_DIR_NAMES = ("device", "guicang-devices", ".guicang-devices")


def _devdir_under(base):
    """在给定 base 下按四种层级找设备目录（device 优先，兼容旧名 guicang-devices）。"""
    try:
        for acc in os.scandir(base):
            if not acc.is_dir(follow_symlinks=False):
                continue
            for name in DEVICE_DIR_NAMES:
                for rel in ("device", "backups/device") if name == "device" else ("backups/" + name, name):
                    devdir = os.path.join(acc.path, rel)
                    if os.path.isdir(devdir):
                        return devdir
    except OSError:
        pass
    for rel in ("backups/device", "device",
                "backups/guicang-devices", "guicang-devices",
                "backups/.guicang-devices", ".guicang-devices"):
        devdir = os.path.join(base, rel)
        if os.path.isdir(devdir):
            return devdir
    return None


def _legacy_root(configured):
    """当前备份根没数据时，找一个历史位置里的旧备份（只读提示用）。

    2026-12-27：候选根是全局的，必须只认「本 fnOS 用户空间」里的路径——
    否则子账号会看到别人的路径和体积（用户反馈：子账户显示成别人的备份位置）。
    """
    uid = get_scope()
    for cand in _backup_root_candidates():
        if not cand or cand == configured:
            continue
        if uid and not _owned_by(cand, uid):
            continue
        devdir = _devdir_under(cand)
        if not devdir:
            continue
        size = files = 0
        try:
            for dev in os.scandir(devdir):
                if dev.is_dir(follow_symlinks=False):
                    s1, f1 = _device_size(dev.path)
                    size += s1
                    files += f1
        except OSError:
            pass
        if files:
            return {"path": cand, "size": size, "size_human": _human(size), "files": files}
    return None


# ── 旧布局检测与迁移（2026-12-27）─────────────────────────────────────
# 我们应用的备份目录从来只有两层，**没有 backups/ 那一级**（那是澎湃备份的布局）：
#   旧：<备份根>/小米账号-<尾号>-<key8>/device/<设备>--<id>/   （带账号层）
#   新：<备份根>/device/<设备>--<id>/                        （一人一目录，去掉账号层）
# 备份页打开时检测一次，提示用户点按钮迁移。
_LAYOUT_RELS = ("device", "guicang-devices", ".guicang-devices")
_migration_cache = {}     # root -> (ts, view)；备份页每 10s 轮询，别每次都扫大目录


def _has_entries(path):
    try:
        for _ in os.scandir(path):
            return True
    except OSError:
        pass
    return False


def _device_stats(devdir, budget=2.0):
    """设备目录数 / 文件数 / 字节数（带时间预算，别让大目录卡住轮询）。"""
    devices = files = size = 0
    try:
        for d in os.scandir(devdir):
            if not d.is_dir(follow_symlinks=False):
                continue
            devices += 1
            one_size, one_files = _device_size(d.path, budget_seconds=budget)
            size += one_size
            files += one_files
    except OSError:
        pass
    return devices, files, size


def _user_backup_root(uid):
    """该用户应该放备份的根：备份设置里的 path（必须在自己的空间里），否则默认容器。"""
    try:
        import user_settings
        p = str(user_settings.backup_root(uid) or "").rstrip("/")
    except Exception:
        p = ""
    if p and _owned_by(p, uid):
        return p
    return user_container(uid)


def _bound_account_key(uid):
    """该 fnOS 用户当前绑定的小米账号 accountKey（没有返回空串）。"""
    try:
        import users_map
        row = users_map.get(str(uid or "")) or {}
        xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
        return str(xi.get("accountKey") or "")
    except Exception:
        return ""


def _legacy_layouts(root):
    """root 下属于旧布局的数据：带账号层的目录 + 无账号层的老路径。"""
    items = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return items
    for name in names:
        if not name.startswith("小米账号-"):
            continue
        acc = os.path.join(root, name)
        if not os.path.isdir(acc):
            continue
        for rel in _LAYOUT_RELS:
            devdir = os.path.join(acc, rel)
            if os.path.isdir(devdir) and _has_entries(devdir):
                devices, files, size = _device_stats(devdir)
                items.append({
                    "kind": "account", "path": acc, "deviceDir": devdir, "name": name,
                    "accountKey": name.rsplit("-", 1)[-1],
                    "tail": name[len("小米账号-"):][:4],
                    "devices": devices, "files": files, "size": size,
                    "sizeHuman": _human(size),
                })
                break
    # 无账号层的旧路径：<root>/guicang-devices 是老名字；<root>/device 就是新布局，不算旧
    for rel in _LAYOUT_RELS[1:]:
        devdir = os.path.join(root, rel)
        if os.path.isdir(devdir) and _has_entries(devdir):
            devices, files, size = _device_stats(devdir)
            items.append({
                "kind": "flat", "path": root, "deviceDir": devdir, "name": rel,
                "accountKey": "", "tail": "",
                "devices": devices, "files": files, "size": size,
                "sizeHuman": _human(size),
            })
            break
    return items


def migration_view(uid=None, fresh=False):
    """旧路径检测结果：needed=是否需要迁移，items 逐条（isCurrentAccount 决定能不能迁）。"""
    uid = str(uid or get_scope() or "")
    if not uid:
        return {"needed": False, "items": [], "root": "", "target": ""}
    root = _user_backup_root(uid)
    now = time.time()
    hit = _migration_cache.get(root)
    if hit and not fresh and now - hit[0] < 60:
        return hit[1]
    bound = _bound_account_key(uid)
    items = _legacy_layouts(root)
    for it in items:
        # 无账号层的老路径没有账号标识，只能按当前账号处理
        it["isCurrentAccount"] = (it["kind"] == "flat") or (bool(bound) and it["accountKey"] == bound)
    view = {
        "needed": bool(items),
        "root": root,
        "target": os.path.join(root, "device"),
        "bound": bool(bound),
        "items": items,
        "migratable": [it for it in items if it["isCurrentAccount"]],
        "others": [it for it in items if not it["isCurrentAccount"]],
    }
    _migration_cache[root] = (now, view)
    return view


def migrate_legacy(uid=None):
    """把旧布局里的设备目录挪进 <root>/device（只挪当前绑定账号那份，别人的不碰）。"""
    uid = str(uid or get_scope() or "")
    if not uid:
        return {"ok": False, "error": "缺少用户范围"}
    view = migration_view(uid, fresh=True)
    if not view.get("needed"):
        return {"ok": True, "moved": [], "skipped": [], "note": "没有检测到旧路径数据"}
    target = view["target"]
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "error": "建目标目录失败：%s" % exc}
    moved, skipped, errors = [], [], []
    for it in view["items"]:
        if not it["isCurrentAccount"]:
            skipped.append({"path": it["path"],
                            "reason": "不是当前绑定的小米账号，未迁移（请为该账号建子账号后再备份）"})
            continue
        try:
            entries = [d for d in os.scandir(it["deviceDir"]) if d.is_dir(follow_symlinks=False)]
        except OSError as exc:
            errors.append({"path": it["deviceDir"], "error": str(exc)})
            continue
        for d in entries:
            dst = os.path.join(target, d.name)
            if os.path.exists(dst):
                skipped.append({"path": d.path, "reason": "目标已有同名设备目录"})
                continue
            try:
                os.rename(d.path, dst)
                moved.append({"name": d.name, "from": d.path, "to": dst})
            except OSError as exc:
                errors.append({"path": d.path, "error": str(exc)})
        for p in (it["deviceDir"], os.path.dirname(it["deviceDir"])):
            try:
                os.rmdir(p)
            except OSError:
                pass
    _migration_cache.pop(view["root"], None)
    return {"ok": not errors, "moved": moved, "skipped": skipped, "errors": errors,
            "target": target, "root": view["root"]}


def _find_backup_root():
    """定位备份根，返回 (base, 账号目录, 设备目录)。

    层级：<root>/<账号>/backups/device   （标准，账号层保留多账号扩展）
    兼容 <root>/<账号>/backups/guicang-devices 与旧布局；全程只读。
    """
    uid = get_scope()
    if uid:
        # 多用户：只看该用户自己的容器，不扫全盘候选目录
        base = _container_dir()
        devdir = _devdir_under(base)
        if devdir:
            acc = os.path.dirname(os.path.dirname(devdir))
            if acc == base:
                acc = base
            return base, acc, devdir
        return base, base, None
    configured = ((_read_json(_state_path()) or {}).get("settings") or {}).get("path")
    candidates = [configured.rstrip("/")] if isinstance(configured, str) and configured.strip() and os.path.isdir(configured.strip()) else _backup_root_candidates()
    for base in candidates:
        devdir = _devdir_under(base)
        if devdir:
            # 推账号目录：devdir 形如 <base>/<账号>/backups/device 或 <base>/backups/device
            acc = os.path.dirname(os.path.dirname(devdir))
            if acc == base:
                acc = base
            return base, acc, devdir
    return None, None, None


def _no_perm_hint():
    return ("无读取权限：备份目录当前不属于本应用。"
            "请到「文件管理」页点「选择并授权目录」，把备份根目录授权给本应用后即可查看。")


ACCOUNT_FOLDER_RE = re.compile(r"^小米账号-\d{4}-[0-9a-f]{8,64}$")


# ── 请求级数据范围（2026-12-26 多用户）─────────────────────────────
# 每个 fnOS 用户只能看自己的数据，管理员也一样。范围由 console.py 在每次请求
# 开始时用网关头的 uid 设置；用 threading.local 避免并发请求互相串。
_SCOPE = threading.local()


def set_scope(uid=""):
    """设置本次请求的数据范围（fnOS uid）。传空串 = 回到全局旧行为。"""
    _SCOPE.uid = str(uid or "")


def get_scope():
    return getattr(_SCOPE, "uid", "")


def user_volume(uid):
    """该 fnOS 用户的存储空间：/vol<N>。优先 vol2（mike 的数据在这），
    没有就取第一个存在的卷；都不存在时按 vol2 处理（首次使用、目录待建）。"""
    uid = str(uid or "")
    if not uid:
        return "/vol2"
    for vol in ("vol2", "vol1", "vol3", "vol4"):
        if os.path.isdir("/%s/%s" % (vol, uid)):
            return "/" + vol
    return "/vol2"


def user_container(uid):
    """该 fnOS 用户的备份容器：应用 share 下的 backup/<uid>。

    旧版本的 /vol<N>/<uid>/hyper 仍通过已有 lyra-storage.json / 备份设置识别，
    但新安装、新用户不再默认落到个人卷根目录。
    """
    return paths.share_backup_root(uid)


def user_receive_dir(uid):
    """该 fnOS 用户的互传接收目录：share/share/<uid>。"""
    return paths.share_receive_root(uid)


def _active_storage_root():
    """当前 lyra-storage.json 里实际在用的备份容器（升级兼容）。"""
    try:
        data = json.load(open(os.path.join(VAR_DIR, "lyra-storage.json"),
                              encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    root = str(data.get("localRoot") or "").strip().rstrip("/")
    return root if root.startswith("/") else ""


def _container_dir():
    """该 fnOS 用户的备份根目录。

    2026-12-26 口径：备份根只认**备份设置里的 path**（按 fnOS 用户单独存）；
    没设过就回落该用户第一个授权目录；两者都没有才用应用 share 下的默认位置
    share/backup/<uid>。已有 storage 配置的 localRoot 会保留，绝不回落到别的用户目录。
    """
    cfg = _read_json(_state_path()) or {}
    configured = str(((cfg.get("settings") or {}).get("path") or "")).strip().rstrip("/")
    uid = get_scope()
    if uid:
        try:
            import user_settings
            root = str(user_settings.backup_root(uid) or "").rstrip("/")
        except Exception:
            root = ""
        if root and os.path.isdir(root):
            return root
        # 老数据：备份设置还是全局一份（往往就是 uid 1000 的容器），
        # 只有该路径落在本人空间里才认，否则一律用默认位置。
        if configured and os.path.isdir(configured) and _owned_by(configured, uid):
            return configured
        # 升级兼容：已有 storage 配置的 localRoot 优先，别把老用户的数据“变没”。
        active = _active_storage_root()
        if active and os.path.isdir(active) and _owned_by(active, uid):
            return active
        return user_container(uid)
    container = configured
    if not container or not os.path.isdir(container):
        active = _active_storage_root()
        container = active if active and os.path.isdir(active) else user_container("")
    return container


def _owned_by(path, uid):
    """这个绝对路径是否落在该 fnOS 用户的空间里。

    2026-12-28：先 realpath 再比前缀。原来只做字符串前缀比较，
    用户空间里放一个指向 /vol2/1000/... 的软链接就能绕过（P1#4）。
    2026-12-29：新默认在应用 share 下，按用途再按 uid 隔离。
    """
    p = os.path.realpath(str(path or ""))
    uid = str(uid or "")
    if not uid:
        return False
    if any(p == "/%s/%s" % (v, uid) or p.startswith("/%s/%s/" % (v, uid))
           for v in ("vol1", "vol2", "vol3", "vol4")):
        return True
    return paths.owned_share_path(p, uid)

def _account_device_dirs():
    """返回公共容器下所有账号的 (账号目录名, <账号>/device 路径)。"""
    container = _container_dir()
    out = []
    try:
        for entry in sorted(os.scandir(container), key=lambda e: e.name):
            if not entry.is_dir(follow_symlinks=False) or not ACCOUNT_FOLDER_RE.fullmatch(entry.name):
                continue
            for name in ("device", "guicang-devices", ".guicang-devices"):
                devdir = os.path.join(entry.path, name)
                if os.path.isdir(devdir):
                    out.append((entry.name, devdir))
                    break
    except OSError:
        pass
    return out


def _resolve_device_dir(name, account=""):
    """按账号目录定位单台设备目录（account 为空时先找当前生效账号）。"""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    pairs = list(_account_device_dirs())
    # 多用户改造后的「无账号层」布局：数据直接在 <容器>/device，
    # 不补这一条的话设备详情/批次/恢复源全都报「设备不存在」。
    # 放在最前面：account 为空时优先于历史账号目录。
    _flat = os.path.join(_container_dir(), "device")
    if os.path.isdir(_flat) and _flat not in [d for _f, d in pairs]:
        pairs = [("", _flat)] + pairs
    if account:
        if not ACCOUNT_FOLDER_RE.fullmatch(str(account)):
            return None
        pairs = [p for p in pairs if p[0] == account]
    else:
        try:
            active = str(json.load(open(os.path.join(VAR_DIR, "lyra-storage.json"),
                                        encoding="utf-8")).get("accountFolder") or "")
        except (OSError, ValueError):
            active = ""
        if active:
            pairs = sorted(pairs, key=lambda p: 0 if p[0] == active else 1)
    for _folder, devdir in pairs:
        target = os.path.join(devdir, name)
        if os.path.isdir(target):
            return target
    # 兼容只给型号名的调用（"Redmi K60 Pro"）：按 "<型号>--<设备ID>" 唯一匹配。
    # 找不到就返回 None：不要退化成「账号根目录」，否则会把 .AllBackup 扫描到别的层级，
    # 界面上会出现「设备有 5.8GB」但「可恢复的备份 0 份」（2026-12-24 实测）。
    hits = []
    for _folder, devdir in pairs:
        try:
            entries = os.listdir(devdir)
        except OSError:
            continue
        for entry in entries:
            if entry.startswith(name + "--") and os.path.isdir(os.path.join(devdir, entry)):
                hits.append(os.path.join(devdir, entry))
    if len(hits) == 1:
        return hits[0]
    # 2026-12-30：快照/在线设备行的 model 常缺品牌前缀（"K30 Ultra"），
    # 而目录名带品牌（"Redmi K30 Ultra--<id>"）。若 name 只给型号（无 "--"），
    # 按目录名 "--" 前的型号段做后缀唯一匹配（"K30 Ultra" 是 "Redmi K30 Ultra"
    # 的后缀），避免备份页点设备报「设备不存在」。仅当恰好唯一命中才采用（防误配）。
    if not hits and "--" not in name:
        nm = name.strip()
        seg_hits = []
        for _folder, devdir in pairs:
            try:
                entries = os.listdir(devdir)
            except OSError:
                continue
            for entry in entries:
                if "--" not in entry or not os.path.isdir(os.path.join(devdir, entry)):
                    continue
                model_seg = entry.split("--", 1)[0].strip()
                # 完全相等 或 型号段以 nm 结尾（覆盖缺品牌前缀）
                if model_seg == nm or model_seg.endswith(nm):
                    seg_hits.append(os.path.join(devdir, entry))
        if len(seg_hits) == 1:
            return seg_hits[0]
    return None


def _active_account_folder():
    """当前生效账号目录名（lyra-storage.json 的 accountFolder）。"""
    try:
        return str(json.load(open(os.path.join(VAR_DIR, "lyra-storage.json"),
                                  encoding="utf-8")).get("accountFolder") or "")
    except (OSError, ValueError):
        return ""


def _devdir_for(account=""):
    """按账号取 device 根目录（回收站/清理/校验用）。

    account 为空时**只认当前生效账号**；多账号又判不出当前账号就返回 ""，
    宁可不显示，也不把别的账号的数据端出去。没有账号层（老布局）才退回归根。
    """
    pairs = _account_device_dirs()
    if not pairs:
        _base, _acc, devdir = _find_backup_root()
        return devdir or ""
    if account:
        if not ACCOUNT_FOLDER_RE.fullmatch(str(account)):
            return ""
        hit = [d for f, d in pairs if f == account]
        return hit[0] if hit else ""
    active = _active_account_folder()
    if active:
        hit = [d for f, d in pairs if f == active]
        return hit[0] if hit else ""
    # 多用户改造后的「无账号层」布局：accountFolder 为空时数据直接在 <容器>/device。
    # 必须优先判这一条：否则 pairs 里只剩历史账号目录（例如已空的 1002），
    # 会把备份页指到别人的空目录上，显示成「0 台设备有备份」。
    flat = os.path.join(_container_dir(), "device")
    if os.path.isdir(flat):
        return flat
    if len(pairs) == 1:
        return pairs[0][1]
    return ""


def _device_dir_for(name, account=""):
    """按账号定位单台设备目录：绝不跨账号回退。"""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    devdir = _devdir_for(account)
    if not devdir:
        return None
    target = os.path.join(devdir, name)
    if os.path.isdir(target):
        return target
    # 与 _resolve_device_dir 一致：允许只给型号名（"Redmi K60 Pro"）→ 唯一前缀匹配
    try:
        entries = os.listdir(devdir)
    except OSError:
        return None
    hits = [os.path.join(devdir, e) for e in entries
            if e.startswith(name + "--") and os.path.isdir(os.path.join(devdir, e))]
    return hits[0] if len(hits) == 1 else None


def account_folders():
    """所有账号目录名（老布局没有账号层时返回空列表）。"""
    return [folder for folder, _devdir in _account_device_dirs()]


def overview():
    """概览：服务状态、设备数、总占用、保留份数。

    状态文件（澎湃备份 state/application.json）读不到时**降级**而不是整体判无权限：
    保留份数/接收状态/定时维护显示为未知，备份目录与设备照常展示
    （澎湃备份已停用或已退役时就是这种情形）。
    """
    state_ok = (os.access(OWN_STATE_JSON, os.R_OK)
                or os.access(os.path.dirname(APP_JSON), os.R_OK))
    try:
        remember_devices()
    except Exception:
        pass
    cfg = (_read_json(_state_path()) or {}) if state_ok else {}
    # 有数据范围时用该用户自己的设置（保留份数/定时/路径各自一份）
    settings = _settings()[1] if state_ok else {}
    base, accdir, devdir = _find_backup_root()

    snap_devs, live_devs = _snapshot_devices(), _live_devices()
    devices = []
    acc_pairs = _account_device_dirs()
    # 无账号层布局（多用户改造后 accountFolder 为空）：数据直接在 <容器>/device。
    # 也要扫一遍，否则 acc_pairs 里只剩历史账号目录（例如已清空的 1002），
    # 备份页会被指到别人的空目录，显示成「0 台设备有备份」。
    _flat = os.path.join(_container_dir(), "device")
    if not _active_account_folder() and os.path.isdir(_flat) and _flat not in [d for _f, d in acc_pairs]:
        acc_pairs = list(acc_pairs) + [("", _flat)]
    for folder, acc_devdir in acc_pairs:
        devices.extend(_linked_device_rows(acc_devdir, snap_devs, live_devs, folder))
    # 老布局兜底：账号目录一个都没有（升级前是 <root>/device 这种无账号层结构）时，
    # 退回 _find_backup_root() 的 devdir 按旧逻辑补一行，别让设备列表变空。
    if not acc_pairs and devdir and os.path.isdir(devdir):
        devices.extend(_linked_device_rows(devdir, snap_devs, live_devs, ""))
    # 目录已经有的设备不再被"快照/在线并集"重复加一行；纯在线未备份设备标到当前生效账号
    known_ids = {r["device_id"] for r in devices if r.get("from_dir")}
    try:
        active_folder = str(json.load(open(os.path.join(VAR_DIR, "lyra-storage.json"),
                                           encoding="utf-8")).get("accountFolder") or "")
    except (OSError, ValueError):
        active_folder = ""
    devices = [r for r in devices if r.get("from_dir") or r["device_id"] not in known_ids]
    for r in devices:
        r.pop("from_dir", None)
    for r in devices:
        if not r.get("account_folder"):
            r["account_folder"] = active_folder
    # 每台设备最近一次成功接收的时间（用于"最近备份"展示）
    last_backup = {}
    for item in (cfg.get("receptions") or []):
        if not isinstance(item, dict) or item.get("phase") != "completed":
            continue
        dev = str(item.get("device") or "")
        ts = int(item.get("finished_at") or 0)
        if dev and ts > last_backup.get(dev, 0):
            last_backup[dev] = ts
    for row in devices:
        ts = last_backup.get(row.get("name") or "") or 0
        row["last_backup"] = ts
        row["last_backup_human"] = _stamp(ts) if ts else ""
    total = sum(row["size"] for row in devices if row["has_backup"])
    # 当前备份根为空（换了目录但还没新备份）时，提示历史位置里的旧数据
    legacy = None
    if total == 0:
        legacy = _legacy_root((settings.get("path") or "").strip().rstrip("/"))

    conn = _read_json(_conn_path()) or {}
    hosts = conn.get("hosts") or []

    readable = bool(devdir) and os.access(devdir, os.R_OK)
    # 磁盘容量（首页占比条用）：备份所在文件系统的总量/已用/可用
    disk_total = disk_free = disk_used = 0
    fallback = FALLBACK_ROOTS[0] if FALLBACK_ROOTS else (
        _legacy_default_roots()[0] if _legacy_default_roots() else "")
    probe = devdir or settings.get("path") or fallback
    try:
        probe_dir = probe
        while probe_dir and not os.path.isdir(probe_dir):
            parent = os.path.dirname(probe_dir.rstrip("/"))
            if not parent or parent == probe_dir:
                break
            probe_dir = parent
        if probe_dir:
            stats = os.statvfs(probe_dir)
            disk_total = stats.f_blocks * stats.f_frsize
            disk_free = stats.f_bavail * stats.f_frsize
            disk_used = max(0, disk_total - disk_free)
    except (OSError, AttributeError):
        pass
    scope_uid = get_scope()
    eff_path = str(base or settings.get("path") or "").rstrip("/")
    eff_exists = bool(eff_path) and os.path.isdir(eff_path)
    conf_path = str(settings.get("path") or "").rstrip("/")
    if scope_uid and not _owned_by(conf_path, scope_uid):
        conf_path = ""
    return {
        "available": readable,
        # 状态文件读不到时这三项返回 None（界面显示「未知」），不要伪装成「已停用」
        "receiver_enabled": (bool(cfg.get("receiverEnabled")) if state_ok else None),
        "receiver_paused": (bool(cfg.get("receiverPaused")) if state_ok else None),
        # 2026-12-27：没设过备份目录、默认位置也不存在时 path 返回空，
        # 只给 suggested_path 提示「默认位置（尚未创建）」，别显示成已配置的路径。
        "path": eff_path if (eff_exists or conf_path) else "",
        "path_exists": eff_exists,
        "path_configured": bool(conf_path),
        "suggested_path": eff_path if not eff_exists else "",
        # 只回本用户空间里的路径；别的用户的路径（往往就是 uid 1000 的容器）不给
        "configured_path": conf_path,
        "legacy": legacy,
        # 2026-12-27：旧布局（带账号层 / 老路径）检测，备份页据此提示「需要迁移」
        "migration": migration_view(scope_uid),
        "retention": settings.get("retention") if state_ok else None,
        "schedule_enabled": bool(settings.get("scheduleEnabled")) if state_ok else False,
        "schedule_time": (settings.get("scheduleTime") or "") if state_ok else "",
        "device_count": len(devices),
        "total_size": total,
        "total_size_human": _human(total),
        "disk_total": disk_total,
        "disk_free": disk_free,
        "disk_used": disk_used,
        "disk_total_human": _human(disk_total),
        "disk_free_human": _human(disk_free),
        "disk_used_human": _human(disk_used),
        "hosts": hosts,
        "devices": devices,
        "state_available": state_ok,
        "reason": "" if readable else (_no_perm_hint() if devdir else "未找到备份设备目录（备份服务未初始化）"),
    }


def device_detail(name, account=""):
    """单台设备的备份批次与文件清单。name 为设备目录名（型号--设备ID）。"""
    target = _resolve_device_dir(name, account)
    if target is None:
        return {"ok": False, "error": "设备不存在或不属于当前账号"}
    if not os.path.isdir(target):
        return {"ok": False, "error": "设备不存在"}
    if not os.access(target, os.R_OK):
        return {"ok": False, "error": _no_perm_hint()}
    allb = os.path.join(target, ".AllBackup")
    batches = []
    if os.path.isdir(allb):
        try:
            for b in sorted(os.scandir(allb), key=lambda e: e.name, reverse=True):
                if not b.is_dir(follow_symlinks=False):
                    continue
                size, files = _dir_size(b.path)
                mtime = 0
                try:
                    mtime = int(b.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    pass
                batches.append({
                    "id": b.name,
                    "size": size,
                    "size_human": _human(size),
                    "files": files,
                    "mtime": mtime,
                    "mtime_human": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime else "",
                })
        except OSError:
            pass

    links = []
    try:
        for e in os.scandir(target):
            if e.is_symlink():
                try:
                    links.append({"name": e.name, "target": os.readlink(e.path)})
                except OSError:
                    pass
    except OSError:
        pass

    size, files = _device_size(target)
    # 在线状态与最近连接（与 overview 同源）
    online = False
    last_seen_human = ""
    device_id = _device_id_of(name)
    for row in _linked_device_rows(os.path.dirname(target), _snapshot_devices(),
                                   _live_devices(), account):
        if row["name"] == name or (device_id and row["device_id"] == device_id):
            online = row["online"]
            last_seen_human = row["last_seen_human"]
            break
    return {
        "ok": True,
        "name": name,
        "device_id": device_id,
        "online": online,
        "last_seen_human": last_seen_human,
        "size": size,
        "size_human": _human(size),
        "files": files,
        "batches": batches,
        "linked_dirs": links,
    }


def delete_device(name, account="", confirm=False):
    """删除一台设备的全部备份数据（含回收站），并清掉它的设备记录。

    只允许删当前账号容器里的设备目录；路径必须落在对应 device 根目录内，
    且不能是符号链接。在线设备删掉后会由实时设备来源重新出现（无备份数据）。
    """
    if confirm is not True:
        return {"ok": False, "error": "删除设备需要二次确认"}
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return {"ok": False, "error": "设备名非法"}
    devdir = _devdir_for(account)
    dev = _device_dir_for(name, account)
    if not devdir or not dev:
        return {"ok": False, "error": "设备不存在或不属于当前账号"}
    try:
        real_root = os.path.realpath(devdir)
        real_dev = os.path.realpath(dev)
    except OSError as e:
        return {"ok": False, "error": "设备路径解析失败：%s" % e}
    if os.path.islink(dev) or not os.path.isdir(dev) or \
            not (real_dev == real_root or real_dev.startswith(real_root + os.sep)):
        return {"ok": False, "error": "设备路径异常，拒绝删除"}
    size, files = _device_size(dev, 5.0)
    try:
        shutil.rmtree(dev)
    except OSError as e:
        return {"ok": False, "error": "删除设备失败：%s" % e}
    # 清掉持久化的设备记录，避免离线设备删完目录后仍挂在列表里。
    try:
        cfg = _read_json(OWN_STATE_JSON) or {}
        rows = cfg.get("devices")
        if isinstance(rows, list):
            did = _device_id_of(name)
            xuid = _scope_xiaomi_uid()
            kept = []
            for row in rows:
                if not isinstance(row, dict):
                    kept.append(row)
                    continue
                rid = str(row.get("id") or row.get("deviceId") or "").strip()
                rname = str(row.get("name") or "")
                match = (did and rid == did) or (not did and rname == name)
                if match and (not xuid or not row.get("accountUid")
                              or str(row.get("accountUid")) == xuid):
                    continue
                kept.append(row)
            if len(kept) != len(rows):
                cfg["devices"] = kept
                _write_state(cfg)
    except Exception:
        pass
    op_log("delete_device", name, size=size, files=files)
    return {"ok": True, "freed": size, "freed_human": _human(size),
            "files": files, "name": name}


def batch_detail(name, batch_id, account=""):
    """单个备份批次的"什么应用多少数据"：物理扫描，不依赖状态文件。

    - 应用：.AppBackup/<批次>/<包名>/ 或 .AppBackup/<包名>/<批次>/（两种布局都兼容）
    - 数据目录：.AllBackup/<批次>/<分类>/（DCIM/图片/下载…逐目录大小）
    深扫带 5 秒预算，超时行标 truncated，界面显示 ≈。
    真机验证：管理台备份页点设备 → 批次默认选中最新 → 应用/目录大小
    与 ls -la 对得上；点其它批次切换后数字跟着变。
    """
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return {"ok": False, "error": "设备名非法"}
    if not BATCH_ID.match(batch_id or ""):
        return {"ok": False, "error": "批次号非法（应为 20261222_090000 / 20261222090000 这类目录名）"}
    target = _device_dir_for(name, account)
    if not target:
        return {"ok": False, "error": "设备不存在"}
    if not os.access(target, os.R_OK):
        return {"ok": False, "error": _no_perm_hint()}

    apps = []
    approot = os.path.join(target, ".AppBackup")
    per_batch = os.path.join(approot, batch_id)
    try:
        if os.path.isdir(per_batch):
            # 布局一：.AppBackup/<批次>/<包名>/
            for pkg in os.scandir(per_batch):
                if pkg.is_dir(follow_symlinks=False):
                    size, files, cut = _budgeted_size(pkg.path, 3.0)
                    apps.append({"package": pkg.name, "size": size,
                                 "size_human": _human(size), "files": files,
                                 "truncated": cut})
        elif os.path.isdir(approot):
            # 布局二：.AppBackup/<包名>/<批次>/
            for pkg in os.scandir(approot):
                if not pkg.is_dir(follow_symlinks=False):
                    continue
                slice_dir = os.path.join(pkg.path, batch_id)
                if os.path.isdir(slice_dir):
                    size, files, cut = _budgeted_size(slice_dir, 3.0)
                    apps.append({"package": pkg.name, "size": size,
                                 "size_human": _human(size), "files": files,
                                 "truncated": cut})
        if not apps:
            # 布局三：.AllBackup/<批次>/<应用名>(<包名>).bak
            allflat = os.path.join(target, ".AllBackup", batch_id)
            if os.path.isdir(allflat):
                for f in os.scandir(allflat):
                    if not f.is_file(follow_symlinks=False):
                        continue
                    m = APP_BAK.match(f.name)
                    if not m:
                        continue
                    try:
                        size = f.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
                    apps.append({"package": m.group("pkg"), "label": m.group("label"),
                                 "size": size, "size_human": _human(size),
                                 "files": 1, "truncated": False})
    except OSError:
        pass
    apps.sort(key=lambda a: a["size"], reverse=True)

    categories = []
    allroot = os.path.join(target, ".AllBackup", batch_id)
    try:
        if os.path.isdir(allroot):
            for cat in os.scandir(allroot):
                if cat.is_dir(follow_symlinks=False):
                    size, files, cut = _budgeted_size(cat.path, 3.0)
                    categories.append({
                        "name": cat.name,
                        "label": CATEGORY_LABELS.get(cat.name, cat.name),
                        "size": size, "size_human": _human(size),
                        "files": files, "truncated": cut})
                elif cat.name in MEDIA_ZIP and cat.is_file(follow_symlinks=False):
                    key, label = MEDIA_ZIP[cat.name]
                    try:
                        size = cat.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
                    categories.append({"name": key, "label": label, "category": key,
                                       "size": size, "size_human": _human(size),
                                       "files": 1, "truncated": False})
    except OSError:
        pass
    categories.sort(key=lambda c: c["size"], reverse=True)
    # 应用补展示名与分类（澎湃 chats/system/apps 三分：QQ微信 / 系统 / 第三方）
    for app in apps:
        app["label"] = app.get("label") or _package_label(app["package"]) or app["package"]
        app["category"] = _classify_package(app["package"])
    # 物理目录补澎湃分类
    for cat in categories:
        cat["category"] = cat.get("category") or _classify_dir(cat["name"])

    # application.json 的记录若能对上批次号，补充校验状态（对不上就留空，不猜）
    verified = None
    state = ""
    device_id = _device_id_of(name)
    cfg = _read_json(_state_path()) or {}
    records = cfg.get("records")
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict):
                continue
            rid = str(record.get("id") or record.get("batchId") or "")
            rdev = str(record.get("deviceId") or "")
            if rid == batch_id and (not device_id or not rdev or rdev == device_id):
                state = str(record.get("state") or "")
                verified = bool(record.get("verified")) if record.get("verified") is not None \
                    else (state == "completed" or None)
                break

    # 按澎湃的六个分类聚合（顺序固定，空分类也给出，界面才能像澎湃一样
    # 显示完整分类导航；items 为空表示该类这次没备份）
    grouped = []
    for key, label in CONTENT_CATEGORIES:
        rows = []
        if key in ("chats", "apps", "system"):
            rows = [{"kind": "app", "name": a["package"],
                     "label": a["label"] or a["package"],
                     "size": a["size"], "size_human": a["size_human"],
                     "files": a["files"], "truncated": a["truncated"]}
                    for a in apps if a["category"] == key]
        if key in ("images", "files", "communications"):
            rows = [{"kind": "dir", "name": c["name"], "label": c["name"],
                     "size": c["size"], "size_human": c["size_human"],
                     "files": c["files"], "truncated": c["truncated"]}
                    for c in categories if c["category"] == key]
        rows.sort(key=lambda r: r["size"], reverse=True)
        grouped.append({
            "key": key,
            "label": label,
            "count": len(rows),
            "bytes": sum(r["size"] for r in rows),
            "bytes_human": _human(sum(r["size"] for r in rows)),
            "items": rows,
        })

    return {
        "ok": True,
        "name": name,
        "id": batch_id,
        "apps": apps,
        "apps_count": len(apps),
        "apps_bytes": sum(a["size"] for a in apps),
        "apps_bytes_human": _human(sum(a["size"] for a in apps)),
        "categories": categories,
        "content_categories": grouped,
        "data_bytes": sum(c["size"] for c in categories),
        "data_bytes_human": _human(sum(c["size"] for c in categories)),
        "truncated": any(a["truncated"] for a in apps) or any(c["truncated"] for c in categories),
        "verified": verified,
        "record_state": state,
    }

# ── 回收站（迁移澎湃备份：.guicang-trash/<ts>__<批次>/payload + trash.json）──────
TRASH_DIRNAME = ".guicang-trash"
TRASH_KEEP_DAYS = 7


def _find_device_dir(devdir, name):
    if not devdir or not name:
        return None
    target = os.path.join(devdir, name)
    if os.path.isdir(target):
        return target
    return None


def _trash_entries(devdir, account_folder=""):
    out = []
    if not devdir:
        return out
    try:
        devices = [e for e in os.scandir(devdir) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return out
    for dev in devices:
        tr = os.path.join(dev.path, TRASH_DIRNAME)
        try:
            ents = [e for e in os.scandir(tr) if e.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for ent in ents:
            meta = _read_json(os.path.join(ent.path, "trash.json")) or {}
            size = int(meta.get("size") or 0)
            files = int(meta.get("files") or 0)
            payload = os.path.join(ent.path, "payload")
            if not size and os.path.isdir(payload):
                size, files = _device_size(payload, 3.0)
            out.append({
                "trash_id": ent.name, "device": dev.name,
                "account_folder": account_folder,
                "batch_id": str(meta.get("batch_id") or ""),
                "deleted_at": int(meta.get("deleted_at") or 0),
                "deleted_at_human": _stamp(int(meta.get("deleted_at") or 0)),
                "size": size, "size_human": _human(size), "files": files,
            })
    out.sort(key=lambda x: x["deleted_at"], reverse=True)
    return out


def list_trash(account=""):
    """回收站列表：**严格按账号过滤**，不指定账号时只取当前生效账号。"""
    folder = account or _active_account_folder()
    devdir = _devdir_for(folder)
    if not devdir:
        if not account_folders():
            reason = "未找到备份目录"
        elif folder:
            reason = "账号 %s 下没有备份目录" % folder
        else:
            reason = "无法判定当前生效账号，请先在备份页选择账号"
        return {"available": False, "count": 0, "items": [],
                "total_size_human": _human(0), "keep_days": TRASH_KEEP_DAYS,
                "account": folder, "reason": reason}
    rows = _trash_entries(devdir, folder)
    return {"available": True, "count": len(rows), "account": folder, "reason": "",
            "total_size_human": _human(sum(r["size"] for r in rows)),
            "keep_days": TRASH_KEEP_DAYS, "items": rows}


def _batch_source(dev, batch_id):
    for cand in (os.path.join(dev, ".AllBackup", batch_id),
                 os.path.join(dev, batch_id)):
        if os.path.isdir(cand):
            return cand
    return None


def _safe_token(value):
    return re.sub(r"[^0-9A-Za-z_.-]", "_", str(value))[:64]


def trash_batch(name, batch_id, account=""):
    if not BATCH_ID.fullmatch(batch_id or ""):
        return {"ok": False, "error": "批次号非法（应为 20261222_090000 / 20261222090000 这类目录名）"}
    dev = _device_dir_for(name, account)
    if not dev:
        return {"ok": False, "error": "找不到设备目录：%s" % name}
    src = _batch_source(dev, batch_id)
    if not src:
        return {"ok": False, "error": "找不到该备份批次：%s" % batch_id}
    size, files = _device_size(src, 5.0)
    now = int(time.time())
    tid = "%d__%s" % (now, _safe_token(batch_id))
    dest = os.path.join(dev, TRASH_DIRNAME, tid)
    try:
        os.makedirs(dest, exist_ok=True)
        shutil.move(src, os.path.join(dest, "payload"))
        with open(os.path.join(dest, "trash.json"), "w", encoding="utf-8") as f:
            json.dump({"batch_id": batch_id, "deleted_at": now, "size": size,
                       "files": files, "source": src}, f, ensure_ascii=False)
    except OSError as e:
        return {"ok": False, "error": "移入回收站失败：%s" % e}
    op_log("trash", "%s / %s" % (name, batch_id), size=size, files=files)
    return {"ok": True, "trash_id": tid, "batch_id": batch_id, "size": size,
            "size_human": _human(size), "files": files}


def restore_trash(name, trash_id, account=""):
    dev = _device_dir_for(name, account)
    if not dev:
        return {"ok": False, "error": "找不到设备目录：%s" % name}
    ent = os.path.join(dev, TRASH_DIRNAME, _safe_token(trash_id))
    meta = _read_json(os.path.join(ent, "trash.json")) or {}
    payload = os.path.join(ent, "payload")
    if not os.path.isdir(payload):
        return {"ok": False, "error": "回收站条目已损坏（缺 payload）"}
    batch_id = str(meta.get("batch_id") or "")
    if not batch_id:
        return {"ok": False, "error": "回收站条目缺少批次号"}
    target = os.path.join(dev, ".AllBackup", batch_id)
    if os.path.exists(target):
        return {"ok": False, "error": "目标批次已存在：%s" % batch_id}
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.move(payload, target)
        shutil.rmtree(ent, ignore_errors=True)
    except OSError as e:
        return {"ok": False, "error": "恢复失败：%s" % e}
    op_log("restore", "%s / %s" % (name, batch_id))
    return {"ok": True, "batch_id": batch_id}


def purge_trash(name, trash_id, account=""):
    dev = _device_dir_for(name, account)
    if not dev:
        return {"ok": False, "error": "找不到设备目录：%s" % name}
    ent = os.path.join(dev, TRASH_DIRNAME, _safe_token(trash_id))
    if not os.path.isdir(ent):
        return {"ok": False, "error": "回收站条目不存在"}
    size, files = _device_size(ent, 5.0)
    try:
        shutil.rmtree(ent)
    except OSError as e:
        return {"ok": False, "error": "彻底删除失败：%s" % e}
    op_log("purge", "%s / %s" % (name, trash_id), size=size, files=files)
    return {"ok": True, "freed": size, "freed_human": _human(size), "files": files}


def auto_purge_trash(days=None, account=""):
    """回收站过期自动清理（澎湃备份的 backup.cleanup 行为）。"""
    days = int(days or TRASH_KEEP_DAYS)
    devdir = _devdir_for(account)
    if not devdir:
        return 0
    cutoff = int(time.time()) - days * 86400
    removed = 0
    for row in _trash_entries(devdir, account):
        if row["deleted_at"] and row["deleted_at"] < cutoff:
            if purge_trash(row["device"], row["trash_id"],
                           row.get("account_folder") or account).get("ok"):
                removed += 1
    return removed


def auto_purge_all(days=None):
    """回收站过期清理：所有账号各清一遍，老布局再兜底一次。"""
    folders = account_folders()
    total = 0
    for folder in folders:
        total += auto_purge_trash(days, folder)
    if not folders:
        total += auto_purge_trash(days)
    return total

# ── 自动维护（迁移澎湃备份 backup.cleanup / backup.trash / records 校验）──────────
OPLOG_MAX = 200
SCHEDULE_TICK = 60


def _write_state(cfg):
    """原子写 backup-state.json。"""
    try:
        os.makedirs(os.path.dirname(OWN_STATE_JSON), exist_ok=True)
        tmp = "%s.tmp.%d" % (OWN_STATE_JSON, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
        os.replace(tmp, OWN_STATE_JSON)
        return True
    except OSError:
        return False


def op_log(action, detail="", **extra):
    """操作日志：删除/恢复/清理/校验都记一条（保留最近 200 条）。"""
    cfg = _read_json(OWN_STATE_JSON) or {}
    rows = cfg.get("opLog") if isinstance(cfg.get("opLog"), list) else []
    row = {"at": int(time.time()), "at_human": _stamp(int(time.time())),
           "action": str(action), "detail": str(detail)}
    row.update({k: v for k, v in extra.items() if isinstance(v, (int, float, str, bool))})
    rows.append(row)
    cfg["opLog"] = rows[-OPLOG_MAX:]
    _write_state(cfg)
    return row


def list_op_log(limit=50):
    cfg = _read_json(OWN_STATE_JSON) or {}
    rows = cfg.get("opLog") if isinstance(cfg.get("opLog"), list) else []
    return list(reversed(rows))[:max(1, int(limit))]


def _settings_global():
    """全局旧键（升级兼容用）：backup-state.json 的 settings。"""
    cfg = _read_json(_state_path()) or {}
    st = cfg.get("settings") if isinstance(cfg.get("settings"), dict) else {}
    return cfg, st


# 2026-12-27 口径（用户拍板）：定时维护是**全局一份**设置，只有管理员能改；
# 到点执行时按 fnOS 用户逐个跑，每个用户按自己的「保留份数」清自己容器里的批次。
SCHEDULE_KEYS = ("scheduleEnabled", "scheduleTime")


def _save_global_schedule(patch):
    """写全局定时维护配置（backup-state.json 的 settings）。返回 (changed, error)。"""
    patch = patch if isinstance(patch, dict) else {}
    cfg = _read_json(OWN_STATE_JSON) or {}
    st = cfg.get("settings") if isinstance(cfg.get("settings"), dict) else {}
    want = {}
    for k in SCHEDULE_KEYS:
        if k not in patch:
            continue
        try:
            val = bool(patch[k]) if k == "scheduleEnabled" else str(patch[k] or "").strip()
        except (TypeError, ValueError):
            continue
        if k == "scheduleTime" and val:
            try:
                hh, mm = [int(x) for x in val.split(":")[:2]]
            except (TypeError, ValueError):
                return {}, "定时维护时间格式应为 HH:MM"
            if not (0 <= hh < 24 and 0 <= mm < 60):
                return {}, "定时维护时间格式应为 HH:MM"
            val = "%02d:%02d" % (hh, mm)
        if st.get(k) != val:
            want[k] = val
    if not want:
        return {}, ""
    st = dict(st)
    st.update(want)
    cfg["settings"] = st
    _write_state(cfg)
    return want, ""


def _settings():
    """(配置, 设置)。

    有数据范围时叠加该 fnOS 用户自己的备份设置（user-settings/<uid>.json 的 backup），
    管理员也一样；没有范围（本机直连运维通道）就只读全局旧键。
    """
    cfg, st = _settings_global()
    uid = get_scope()
    if uid:
        try:
            import user_settings
            over = user_settings.load(uid).get("backup")
            if isinstance(over, dict):
                # 定时维护是全局一份：用户设置里就算还留着旧值也不生效，一律以全局为准
                over = {k: v for k, v in over.items() if k not in SCHEDULE_KEYS}
                merged = dict(st)
                merged.update(over)
                st = merged
        except Exception:
            pass
    return cfg, st


def enforce_retention(dry_run=False, account=""):
    """按「保留份数」清理：每台设备只留最新 N 份，多出来的移入回收站。"""
    cfg, st = _settings()
    try:
        keep = int(st.get("retention") or 0)
    except (TypeError, ValueError):
        keep = 0
    if keep <= 0:
        return {"ok": True, "removed": 0, "reason": "保留份数未设置"}
    devdir = _devdir_for(account)
    if not devdir:
        return {"ok": False, "error": "备份目录不可读"}
    removed, details = 0, []
    try:
        devices = [e for e in os.scandir(devdir) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return {"ok": False, "error": "无法枚举设备目录"}
    for dev in devices:
        allb = os.path.join(dev.path, ".AllBackup")
        try:
            batches = sorted([e.name for e in os.scandir(allb)
                              if e.is_dir(follow_symlinks=False)], reverse=True)
        except OSError:
            continue
        for old in batches[keep:]:
            if dry_run:
                details.append({"device": dev.name, "batch": old, "would_move": True})
                removed += 1
                continue
            r = trash_batch(dev.name, old, account)
            if r.get("ok"):
                removed += 1
                details.append({"device": dev.name, "batch": old,
                                "size_human": r.get("size_human"), "files": r.get("files")})
                op_log("retention", "%s / %s" % (dev.name, old),
                       size=int(r.get("size") or 0), files=int(r.get("files") or 0))
    if removed and not dry_run:
        op_log("cleanup", "保留 %d 份，移入回收站 %d 份" % (keep, removed), count=removed)
    return {"ok": True, "removed": removed, "keep": keep, "details": details}


def verify_batch(name, batch_id, budget=20.0, account=""):
    """批次校验：逐文件确认可读、统计大小，结果记进 records[]（澎湃备份的校验徽标）。"""
    if not BATCH_ID.fullmatch(batch_id or ""):
        return {"ok": False, "error": "批次号非法（应为 20261222_090000 / 20261222090000 这类目录名）"}
    dev = _device_dir_for(name, account)
    if not dev:
        return {"ok": False, "error": "找不到设备目录：%s" % name}
    src = _batch_source(dev, batch_id)
    if not src:
        return {"ok": False, "error": "找不到该备份批次：%s" % batch_id}
    total = files = bad = 0
    deadline = time.monotonic() + budget
    issues = []
    for cur, dirs, names in os.walk(src, followlinks=False):
        if time.monotonic() > deadline:
            issues.append("校验超时（已检查 %d 个文件）" % files)
            break
        for fn in names:
            path = os.path.join(cur, fn)
            try:
                st = os.stat(path, follow_symlinks=False)
                if not os.access(path, os.R_OK):
                    bad += 1
                    if len(issues) < 5:
                        issues.append("不可读：%s" % os.path.relpath(path, src))
                total += st.st_size
                files += 1
            except OSError as e:
                bad += 1
                if len(issues) < 5:
                    issues.append("%s：%s" % (os.path.relpath(path, src), e.strerror or e))
    ok = bad == 0 and files > 0
    cfg = _read_json(OWN_STATE_JSON) or {}
    recs = cfg.get("records") if isinstance(cfg.get("records"), list) else []
    rec = {"account": account, "device": name, "batch": batch_id, "ok": ok, "files": files,
           "size": total, "size_human": _human(total), "bad": bad,
           "verified_at": int(time.time()), "verified_at_human": _stamp(int(time.time())),
           "issues": issues}
    recs = [r for r in recs if not (isinstance(r, dict)
                                    and str(r.get("account") or "") == str(account or "")
                                    and r.get("device") == name and r.get("batch") == batch_id)]
    recs.append(rec)
    cfg["records"] = recs[-500:]
    _write_state(cfg)
    op_log("verify", "%s / %s" % (name, batch_id), ok=ok, files=files, bad=bad)
    return {"ok": True, "record": rec}


def list_records(limit=200):
    cfg = _read_json(OWN_STATE_JSON) or {}
    recs = cfg.get("records") if isinstance(cfg.get("records"), list) else []
    out = [r for r in recs if isinstance(r, dict)]
    # 校验记录是全局文件（所有账号/设备都写在同一份 records 里），
    # 按「该设备在本用户容器里真实存在」过滤，否则 uid 1001 也能看到别人的记录。
    if get_scope():
        names = set()
        dirs = [devdir for _f, devdir in _account_device_dirs()]
        dirs.append(os.path.join(_container_dir(), "device"))
        for d in dirs:
            try:
                for n in os.listdir(d):
                    if os.path.isdir(os.path.join(d, n)):
                        names.add(n)
            except OSError:
                pass
        out = [r for r in out if str(r.get("device") or "") in names]
    out.sort(key=lambda r: int(r.get("verified_at") or 0), reverse=True)
    return {"items": out[:max(1, int(limit))]}


def verify_records():
    cfg = _read_json(OWN_STATE_JSON) or {}
    recs = cfg.get("records") if isinstance(cfg.get("records"), list) else []
    # 键带 account：两个账号有同名设备+同名批次时不会互相覆盖（2026-12-25 复核）
    return {(str(r.get("account") or ""), r.get("device"), r.get("batch")): r
            for r in recs if isinstance(r, dict)}


def schedule_status():
    """定时维护状态：下次执行时间、上次执行结果。"""
    cfg, st = _settings()
    sched = cfg.get("schedule") if isinstance(cfg.get("schedule"), dict) else {}
    uid = get_scope()
    last_run = int(sched.get("last_run") or 0)
    last_result = str(sched.get("last_result") or "")
    if uid:
        # 定时维护按 fnOS 用户各跑各的：上次执行时间也各记一份
        try:
            import user_settings
            b = user_settings.load(uid).get("backup")
            if isinstance(b, dict):
                last_run = int(b.get("last_run") or 0)
                last_result = str(b.get("last_result") or "")
        except Exception:
            pass
    now = time.time()
    nxt = ""
    enabled = bool(st.get("scheduleEnabled"))
    when = str(st.get("scheduleTime") or "")
    if enabled and when:
        try:
            hh, mm = [int(x) for x in when.split(":")[:2]]
            lt = time.localtime(now)
            cand = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
            if cand <= now:
                cand += 86400
            nxt = _stamp(int(cand))
        except (TypeError, ValueError):
            nxt = ""
    try:
        users = len(_fnos_uids())
    except Exception:
        users = 0
    return {"enabled": enabled, "time": when, "next_run": nxt,
            "last_run": last_run,
            "last_run_human": _stamp(last_run),
            "last_result": last_result,
            # 配置全局一份（仅管理员可改）；执行时按 fnOS 用户逐个跑
            "scope": "global", "per_user_run": True, "users": users,
            "note": ("定时维护是全局设置（仅管理员可改）：到点后按 fnOS 用户逐个执行——"
                     "每个用户按自己的「保留份数」清理自己容器里的批次，多出的进回收站、"
                     "过期回收站条目一并清理。真正的备份由手机端发起，本机无法主动触发。")}


def run_scheduled(force=False):
    """调度入口：到点执行本地维护；force=True 立即执行一次。"""
    cfg, st = _settings()
    sched = cfg.get("schedule") if isinstance(cfg.get("schedule"), dict) else {}
    uid = get_scope()
    last_run = int(sched.get("last_run") or 0)
    if uid:
        try:
            import user_settings
            b = user_settings.load(uid).get("backup")
            if isinstance(b, dict):
                last_run = int(b.get("last_run") or 0)
        except Exception:
            pass
    now = int(time.time())
    if not force:
        if not st.get("scheduleEnabled"):
            return {"ok": True, "skipped": "定时维护未开启"}
        when = str(st.get("scheduleTime") or "")
        if not when:
            return {"ok": True, "skipped": "未设置时间"}
        try:
            hh, mm = [int(x) for x in when.split(":")[:2]]
        except (TypeError, ValueError):
            return {"ok": True, "skipped": "时间格式不对"}
        lt = time.localtime(now)
        due = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
        if now < due:
            return {"ok": True, "skipped": "未到时间"}
        if last_run >= int(due):
            return {"ok": True, "skipped": "今天已执行"}
    parts = []
    try:
        removed = sum(int(enforce_retention(account=f).get("removed") or 0)
                      for f in (account_folders() or [""]))
        parts.append("清理 %s 份" % removed)
    except Exception as e:
        parts.append("清理失败：%s" % e)
    try:
        n = auto_purge_all()
        parts.append("回收站清理 %s 项" % n)
    except Exception as e:
        parts.append("回收站清理失败：%s" % e)
    result = "；".join(parts)
    if uid:
        try:
            import user_settings
            user_settings.save_backup_settings(uid, {"last_run": now, "last_result": result})
        except Exception:
            pass
    else:
        cfg = _read_json(OWN_STATE_JSON) or {}
        cfg["schedule"] = {"last_run": now, "last_result": result}
        _write_state(cfg)
    op_log("schedule", result, forced=bool(force))
    return {"ok": True, "result": result, "at": now}


def _fnos_uids():
    """可归属数据的 fnOS 用户 uid 列表（后台线程按用户逐个跑用）。"""
    try:
        import users_map
        return [str(u.get("uid") or "") for u in users_map.fnos_users() if u.get("uid")]
    except Exception:
        return []


def run_scheduled_all():
    """定时维护入口（后台线程用）：按 fnOS 用户逐个跑，各自的时间/保留份数互不影响。"""
    out = []
    prev = get_scope()
    uids = _fnos_uids()
    if not uids:
        return out
    for uid in uids:
        if not uid:
            continue
        set_scope(uid)
        try:
            r = run_scheduled()
        except Exception as e:
            r = {"ok": False, "error": str(e)}
        if not r.get("skipped"):
            out.append({"uid": uid, "result": r})
    set_scope(prev)
    return out


def purge_all_users(days=None):
    """回收站过期清理：按 fnOS 用户逐个清（各在自己的容器里，互不影响）。"""
    total = 0
    prev = get_scope()
    uids = _fnos_uids()
    for uid in uids:
        set_scope(uid)
        try:
            total += auto_purge_all(days)
        except Exception:
            pass
    set_scope(prev)
    if not uids:
        total += auto_purge_all(days)
    return total

# ── 跨设备恢复（迁移澎湃备份的 restoreViewSource / restoreDevice 开关）──────────
def settings_view():
    cfg, st = _settings()
    uid = get_scope()
    configured = str(st.get("path") or "").strip().rstrip("/")
    if configured and (not uid or _owned_by(configured, uid)):
        source = "settings"
    elif uid and _user_folders(uid):
        source = "folder"
    else:
        source = "default"
    effective = str((_container_dir() if uid else configured) or "").rstrip("/")
    effective_exists = bool(effective) and os.path.isdir(effective)
    return {
        "crossDeviceRestore": bool(st.get("crossDeviceRestore")),
        "retention": int(st.get("retention") or 0),
        "scheduleEnabled": bool(st.get("scheduleEnabled")),
        "scheduleTime": str(st.get("scheduleTime") or ""),
        "displayName": str(st.get("displayName") or ""),
        # 有数据范围时只报本用户容器，否则别的用户会从备份设置里读到别人的路径。
        # 2026-12-27：没设过自己的备份目录、默认位置也还没建出来时，path 返回空，
        # 只给 suggestedPath 让界面提示「默认位置在这里（尚未创建）」——
        # 否则用户会看到一个自己从没设过、也不存在的路径（「路径串了」）。
        "path": (effective if (source != "default" or effective_exists) else ""),
        "pathExists": effective_exists,
        "suggestedPath": (effective if source == "default" else ""),
        # 是否已在备份页设定过自己的备份目录（没设过时界面提示去设定）
        "pathConfigured": source == "settings",
        "pathSource": source,
    }


def _user_folders(uid):
    """该 fnOS 用户的文件管理授权目录列表（没有就空列表）。"""
    try:
        import users_map
        return users_map.folders(uid)
    except Exception:
        return []


def relink_projection(uid=""):
    """授权目录 / 备份根变更后，重新把授权目录投影到设备目录（非阻塞，失败静默）。

    带 uid：按该 fnOS 用户自己的备份根与授权目录投影（各用户各自的 device 目录）；
    不带：沿用旧行为（lyra-storage.json 的 localRoot + 进程环境里的授权列表）。
    """
    # 运行时 APP_DIR 由启动脚本注入；源码树里 tools 在应用根上一级
    here = os.path.dirname(os.path.abspath(__file__))
    app_dir = os.environ.get("APP_DIR") or os.path.dirname(here)
    cands = [os.path.join(app_dir, "tools", "lyra-link.sh"),
             os.path.join(os.path.dirname(os.path.dirname(here)), "tools", "lyra-link.sh")]
    script = next((c for c in cands if os.path.isfile(c)), "")
    if not script:
        return
    env = dict(os.environ)
    if uid:
        try:
            import user_settings
            root = str(user_settings.backup_root(uid) or "").rstrip("/")
        except Exception:
            root = ""
        if not root:
            return
        env["MH_LINK_ROOT"] = root
        env["MH_LINK_PATHS"] = ":".join(_user_folders(uid))
    try:
        subprocess.Popen(["bash", script], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True, env=env)
    except OSError:
        pass


def update_settings(patch):
    """允许改的字段白名单，其余忽略。

    定时维护（scheduleEnabled / scheduleTime）写全局一份，其他人看到的是同一份配置；
    其余字段（备份根 / 保留份数 / 跨设备恢复 / 显示名）仍按 fnOS 用户各存一份。
    """
    patch = patch if isinstance(patch, dict) else {}
    sched_changed, sched_err = _save_global_schedule(patch)
    if sched_err:
        return {"ok": False, "error": sched_err, "settings": settings_view()}
    allowed = {"crossDeviceRestore": bool, "retention": int,
               "displayName": str, "path": str}
    uid = get_scope()
    if uid:
        try:
            import user_settings
        except Exception:
            user_settings = None
        if user_settings is not None:
            cur = user_settings.backup_settings(uid)
            want = {}
            for k, cast in allowed.items():
                if k not in patch:
                    continue
                try:
                    val = cast(patch[k])
                except (TypeError, ValueError):
                    continue
                if k == "path":
                    val = str(val).strip().rstrip("/")
                    if not val.startswith("/"):
                        return {"ok": False, "error": "备份目录必须是绝对路径",
                                "settings": settings_view()}
                    if not os.path.isdir(val):
                        return {"ok": False, "error": "备份目录不存在或不可读：%s" % val,
                                "settings": settings_view()}
                    if not _owned_by(val, uid):
                        return {"ok": False, "error": "只能把自己的目录设为备份目录（/vol*/%s/）" % uid,
                                "settings": settings_view()}
                if cur.get(k) != val:
                    want[k] = val
            ok, changed = user_settings.save_backup_settings(uid, want)
            if not ok:
                return {"ok": False, "error": "写入用户设置失败", "settings": settings_view()}
            if changed.get("path"):
                try:
                    import users_map
                    users_map.sync_share(uid)   # 备份根变了 → SMB 共享根跟着走
                except Exception:
                    pass
                try:
                    relink_projection(uid)
                except Exception:
                    pass
            if sched_changed:
                changed = dict(changed); changed.update(sched_changed)
            if changed:
                op_log("settings", ", ".join("%s=%s" % (k, v) for k, v in changed.items()))
            return {"ok": True, "changed": changed, "settings": settings_view()}
    # 无数据范围：老全局路径（本机运维通道）
    cfg = _read_json(OWN_STATE_JSON) or {}
    st = cfg.get("settings") if isinstance(cfg.get("settings"), dict) else {}
    changed = {}
    for k, cast in allowed.items():
        if k not in patch:
            continue
        try:
            val = cast(patch[k])
        except (TypeError, ValueError):
            continue
        if st.get(k) != val:
            st[k] = val
            changed[k] = val
    if sched_changed:
        changed = dict(changed); changed.update(sched_changed)
    cfg["settings"] = st
    _write_state(cfg)
    if changed:
        op_log("settings", ", ".join("%s=%s" % (k, v) for k, v in changed.items()))
    return {"ok": True, "changed": changed, "settings": settings_view()}


def restore_sources(name, account=""):
    """跨设备恢复：列出「其它设备」的批次（仅在开关打开时可用）。"""
    st = settings_view()
    if not st["crossDeviceRestore"]:
        return {"ok": False, "enabled": False,
                "error": "跨设备恢复未开启：请先在备份页打开该开关"}
    target = _resolve_device_dir(name, account) if name else None
    devdir = os.path.dirname(target) if target else None
    if not devdir:
        return {"ok": False, "error": "备份目录不可读"}
    out = []
    try:
        devices = [e for e in os.scandir(devdir) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return {"ok": False, "error": "无法枚举设备目录"}
    for dev in devices:
        if dev.name == name:
            continue
        allb = os.path.join(dev.path, ".AllBackup")
        try:
            batches = sorted([e.name for e in os.scandir(allb)
                              if e.is_dir(follow_symlinks=False)], reverse=True)
        except OSError:
            continue
        for b in batches:
            size, files = _device_size(os.path.join(allb, b), 3.0)
            out.append({"device": dev.name, "batch": b,
                        "size": size, "size_human": _human(size), "files": files})
    out.sort(key=lambda x: (x["device"], x["batch"]), reverse=True)
    return {"ok": True, "enabled": True, "items": out}


def restore_from_device(target, source, batch_id, account=""):
    """把 source 设备的批次复制到 target 设备目录（复制不搬移，源数据保留）。

    只允许同一账号内互拷：两个设备目录必须同属一个账号，绝不跨账号搬运数据。
    """
    st = settings_view()
    if not st["crossDeviceRestore"]:
        return {"ok": False, "error": "跨设备恢复未开启"}
    folder = account or _active_account_folder()
    src_dev = _device_dir_for(source, folder)
    dst_dev = _device_dir_for(target, folder)
    if not src_dev or not dst_dev:
        return {"ok": False, "error": "设备目录不存在"}
    if os.path.dirname(src_dev) != os.path.dirname(dst_dev):
        return {"ok": False, "error": "不允许跨账号恢复数据（源与目标不在同一账号）"}
    if source == target:
        return {"ok": False, "error": "源设备与目标设备相同"}
    if not BATCH_ID.fullmatch(batch_id or ""):
        return {"ok": False, "error": "批次号非法（应为 20261222_090000 / 20261222090000 这类目录名）"}
    src = _batch_source(src_dev, batch_id)
    if not src:
        return {"ok": False, "error": "源批次不存在：%s" % batch_id}
    dst = os.path.join(dst_dev, ".AllBackup", batch_id)
    if os.path.exists(dst):
        return {"ok": False, "error": "目标已存在同批次：%s" % batch_id}
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copytree(src, dst, symlinks=True)
    except OSError as e:
        shutil.rmtree(dst, ignore_errors=True)
        return {"ok": False, "error": "复制失败：%s" % e}
    size, files = _device_size(dst, 5.0)
    op_log("restore-cross", "%s → %s / %s" % (source, target, batch_id),
           size=size, files=files)
    return {"ok": True, "batch_id": batch_id, "size": size,
            "size_human": _human(size), "files": files}
