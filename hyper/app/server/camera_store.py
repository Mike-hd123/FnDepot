"""监控管理：保存摄像头配置（存储根、摄像头、镜头）。

口径：监控配置是**设备级**的（所有 fnOS 账号共用一份，只有管理员能改），
落在设备归属 uid（MH_DEFAULT_UID，默认 1000）的用户目录下。

布局：$VAR/users/<uid>/camera.json

    {
      "v": 2,
      "storageRoot": "<应用共享目录>/camera/<uid>",
      "enabled": true,                 // 本用户监控总开关
      "days": 7,                       // 全局循环天数（1/3/5/7/30）
      "quality": "original",           // 全局清晰度
      "cameras": [
        {"id": "11521067",             // 摄像头 ID（小米 did 前 8 位）
         "did": "1152106756",
         "name": "门口监控",
         "model": "chuangmi.camera.068ac1",
         "accountId": "1501373853", "region": "cn",
         "ip": "192.168.2.13",
         "homeId": "340001729857", "homeName": "家", "roomName": "天井",
         "source": "",                 // 手动 RTSP 源（小米摄像头留空）
         "enabled": true, "dual": false,
         "lenses": [
           {"id": "main", "name": "主摄", "channel": "", "enabled": true,
            "quality": "", "days": 0, "quotaGB": 0, "onLimit": "overwrite"}
         ]}
      ]
    }

录像路径：<存储根>/<设备MAC或摄像头ID>/[<镜头名>]/<YYYYMMDD>/%H%M%S.mp4
（单镜头没有镜头层；多镜头按 MAC / 镜头名 / 日期 / 文件）

循环天数只有 1 / 3 / 5 / 7 / 30；清晰度见 QUALITIES。镜头上的 quality/days 留空
或 0 表示跟随全局。设置高于摄像头能力时由录制端按摄像头最高清晰度取（不放大）。

小米账号的凭据来自应用已登录的小米账号（$VAR/xiaomi-credentials/*.json），
本模块不再保存 go2rtc 的 xiaomi 令牌。
"""

import json
import math
import os
import re

import paths

CAMERA_VERSION = 2
MAX_CAMERAS = 24
MAX_LENSES = 4  # 小米有双摄/三摄型号，留一点余量
DAY_OPTIONS = (1, 3, 5, 7, 30)
DEFAULT_DAYS = 7
QUOTA_MAX_GB = 1000000
ON_LIMITS = ("overwrite", "stop")
SOURCE_SCHEMES = ("rtsp://", "rtsps://", "rtmp://", "http://", "https://", "xiaomi://")

# 清晰度：original = 原画（不转码），其余按目标高度；高于摄像头能力时按摄像头最高取
_DATE_DIR_RE = re.compile(r"^\d{8}$")

QUALITIES = {
    "original": {"label": "原画（不转码）", "height": 0},
    "1080p": {"label": "1080P", "height": 1080},
    "720p": {"label": "720P", "height": 720},
    "480p": {"label": "480P", "height": 480},
}
DEFAULT_QUALITY = "original"

_SEG_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff ()（）]+$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_CTRL_RE = re.compile(r"[\u0000-\u001f\u007f\\]")


# ── 路径校验 ─────────────────────────────────────────────────────────────

def valid_segments(s):
    """POSIX 相对路径段：逐段白名单，拒绝 ..、盘符、控制字符、百分号编码。"""
    if not isinstance(s, str) or not s or len(s) > 240:
        return False
    if _CTRL_RE.search(s) or "%" in s:
        return False
    if s.startswith("/") or s.endswith("/") or "//" in s:
        return False
    for seg in s.split("/"):
        if not seg or seg in (".", "..") or ".." in seg:
            return False
        if re.match(r"^[A-Za-z]:", seg):
            return False
        if re.search(r'[:*?"<>|]', seg):
            return False
        if not _SEG_RE.match(seg):
            return False
    return True


def valid_root(s):
    if not isinstance(s, str) or len(s) < 2 or len(s) > 240 or s != s.strip():
        return False
    if not s.startswith("/"):
        return False
    return valid_segments(s[1:])


_LENS_BAD_RE = re.compile(r"[\\/\x00-\x1f\x7f:]")


def valid_lens_name(s):
    """镜头名会直接当录像子目录名，必须是不能逃出录像根的单个路径段。"""
    if not isinstance(s, str):
        return False
    s = s.strip()
    if not s or len(s) > 30 or s.startswith("."):
        return False
    if ".." in s or _LENS_BAD_RE.search(s) or not _SEG_RE.match(s):
        return False
    return True


def sanitize_lens_name(s, slot=0):
    """把任意来源（用户输入 / 摄像头轨道标签）洗成安全的镜头名。"""
    name = s.strip()[:30] if isinstance(s, str) else ""
    if valid_lens_name(name):
        return name
    # 去掉非法字符后还能用就用；否则回退到按序号起的名字
    cleaned = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff ()（）]", "", name).lstrip(".")[:30]
    if cleaned and valid_lens_name(cleaned):
        return cleaned
    return "主摄" if slot == 0 else ("广角" if slot == 1 else "镜头%d" % (slot + 1))


def valid_source(s):
    """视频源：留空，或 go2rtc 认的 URL（rtsp / rtmp / http / xiaomi）。"""
    if s in (None, ""):
        return True
    if not isinstance(s, str) or len(s) > 1024:
        return False
    if any(c.isspace() or ord(c) < 0x20 for c in s):
        return False
    low = s.lower()
    return any(low.startswith(p) for p in SOURCE_SCHEMES)


def default_storage_root(uid):
    """默认存储根：应用共享目录下的 camera/<uid>/（旧配置的 storageRoot 优先）。"""
    return paths.share_camera_root(uid)


# ── 路径拼接 ─────────────────────────────────────────────────────────────

_MAC_RE = re.compile(r"^[0-9A-F]{12}$")


def normalize_mac(v):
    """MAC 归一化：去掉分隔符、转大写，返回 12 位十六进制；不合法返回空串。"""
    s = re.sub(r"[^0-9A-Fa-f]", "", str(v or "")).upper()
    return s if _MAC_RE.match(s) else ""


def camera_key(cam):
    """摄像头目录名：优先设备 MAC（12 位大写），没有 MAC 才退回摄像头 ID 前 8 位。"""
    mac = normalize_mac((cam or {}).get("mac"))
    if mac:
        return mac
    cid = str((cam or {}).get("id") or "")
    return cid[:8] if len(cid) >= 8 else cid


def camera_dir(root, cam):
    """摄像头录像根目录：<存储根>/<设备 MAC>（无 MAC 时退回摄像头 ID）。"""
    return "%s/%s" % (str(root or "").rstrip("/"), camera_key(cam))


def lens_subdir(cam, lens):
    """镜头层目录名：多镜头才有（单镜头返回空串）。

    只允许单个安全路径段：名字不合法时退回镜头 id（l1..l4 / main / wide），
    防止旧配置或坏数据把录像写到存储根外面。
    """
    if cam.get("dual") or len(cam.get("lenses") or []) > 1:
        name = str((lens or {}).get("name") or "").strip()
        if valid_lens_name(name):
            return name
        lid = str((lens or {}).get("id") or "").strip()
        if valid_lens_name(lid):
            return lid
        return "镜头"
    return ""


# ── 规范化 ───────────────────────────────────────────────────────────────

def _clean_quality(v, default=""):
    if isinstance(v, str) and v in QUALITIES:
        return v
    return default


def _clean_days(v, default=0):
    try:
        d = int(round(float(v)))
    except (TypeError, ValueError):
        return default
    if d == 0:
        return default
    return d if d in DAY_OPTIONS else default


def _clean_lens(raw, slot, multi):
    o = raw if isinstance(raw, dict) else {}
    name = sanitize_lens_name(o.get("name"), slot)
    channel = o.get("channel")
    channel = channel.strip()[:8] if isinstance(channel, str) and channel.strip() else ""
    try:
        qn = float(o.get("quotaGB") or 0)
    except (TypeError, ValueError):
        qn = 0
    if not math.isfinite(qn):
        qn = 0
    quota = int(min(QUOTA_MAX_GB, max(1, round(qn)))) if qn > 0 else 0
    on_limit = o.get("onLimit") if o.get("onLimit") in ON_LIMITS else "overwrite"
    return {
        "id": ("main" if slot == 0 else "wide") if not multi else ("l%d" % (slot + 1)),
        "name": name,
        "channel": channel,
        "enabled": o.get("enabled") is not False,
        "quality": _clean_quality(o.get("quality"), ""),
        "days": _clean_days(o.get("days"), 0),
        "quotaGB": quota,
        "onLimit": on_limit,
    }


def _clean_camera(raw, idx, seen_ids, seen_names):
    o = raw if isinstance(raw, dict) else {}
    cid = o.get("id")
    if not (isinstance(cid, str) and _ID_RE.match(cid)) or cid in seen_ids:
        cid = "cam-%d" % (idx + 1)
        while cid in seen_ids:
            cid = cid + "x"
    seen_ids.add(cid)
    name = o.get("name")
    name = name.strip()[:30] if isinstance(name, str) and name.strip() else "未命名摄像头"
    if name in seen_names:
        name = "%s %d" % (name, idx + 1)
    seen_names.add(name)
    rl = [x for x in (o.get("lenses") or []) if isinstance(x, dict)] if isinstance(o.get("lenses"), list) else []
    multi = len(rl) > 1
    if not rl:
        lenses = [_clean_lens(None, 0, False)]
    else:
        lenses = [_clean_lens(rl[i], i, multi) for i in range(min(len(rl), MAX_LENSES))]
    if len(lenses) > 1:
        used = set()
        for lens in lenses:
            base = lens["name"]
            cand = base
            n = 2
            while cand in used:
                suffix = " %d" % n
                cand = base[:30 - len(suffix)] + suffix
                n += 1
            lens["name"] = cand
            used.add(cand)
    out = {
        "id": cid,
        "name": name,
        "enabled": o.get("enabled") is not False,
        "dual": len(lenses) > 1,
        "lenses": lenses,
        "quality": _clean_quality(o.get("quality"), ""),
        "days": _clean_days(o.get("days"), 0),
        "source": "",
        "did": "", "model": "", "accountId": "", "region": "cn", "ip": "",
        "homeId": "", "homeName": "", "roomName": "",
        "mac": normalize_mac(o.get("mac")),
    }
    for k in ("did", "model", "accountId", "region", "ip", "homeId", "homeName", "roomName"):
        v = o.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()[:120]
    out["region"] = re.sub(r"[^a-z0-9]", "", str(out.get("region") or "").lower())[:8] or "cn"
    src = o.get("source")
    if isinstance(src, str) and valid_source(src.strip()):
        out["source"] = src.strip()
    return out


def default_state(uid):
    return {"v": CAMERA_VERSION, "storageRoot": default_storage_root(uid),
            "enabled": True, "days": DEFAULT_DAYS, "quality": DEFAULT_QUALITY,
            "cameras": []}


def clean_state(raw, uid):
    """把任意 JSON 洗成可用配置；坏结构回退默认，不抛异常。"""
    if not isinstance(raw, dict) or raw.get("v") != CAMERA_VERSION:
        return default_state(uid)
    root = raw.get("storageRoot")
    if not (isinstance(root, str) and valid_root(root)):
        root = default_storage_root(uid)
    seen_ids, seen_names, cams = set(), set(), []
    rcs = raw.get("cameras")
    if isinstance(rcs, list):
        for i, rc in enumerate(rcs[:MAX_CAMERAS]):
            if not isinstance(rc, dict):
                continue
            cams.append(_clean_camera(rc, i, seen_ids, seen_names))
    return {
        "v": CAMERA_VERSION,
        "storageRoot": root,
        "enabled": raw.get("enabled") is not False,
        "days": _clean_days(raw.get("days"), DEFAULT_DAYS),
        "quality": _clean_quality(raw.get("quality"), DEFAULT_QUALITY),
        "cameras": cams,
    }


# ── 读写 ─────────────────────────────────────────────────────────────────

def camera_path(uid):
    return os.path.join(paths.user_dir(uid), "camera.json")


def storage_roots():
    """所有用户显式配置的监控存储根（不含默认根）。用于把监控目录排除出授权投影 / 文件管理列表。"""
    out = []
    try:
        names = sorted(os.listdir(paths.users_dir()))
    except OSError:
        names = []
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(camera_path(name), encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        r = str(raw.get("storageRoot") or "").rstrip("/")
        if r and valid_root(r) and r not in out:
            out.append(r)
    return out


def load(uid):
    try:
        with open(camera_path(uid), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        raw = None
    return clean_state(raw, uid)


def save(uid, state):
    paths.atomic_write_text(camera_path(uid), json.dumps(state, ensure_ascii=False, indent=2))
    return state


def find_camera(state, cid):
    for c in state.get("cameras") or []:
        if c.get("id") == cid:
            return c
    return None


def next_camera_id(state):
    used = {c.get("id") for c in (state.get("cameras") or [])}
    n = len(used) + 1
    while ("cam-%d" % n) in used:
        n += 1
    return "cam-%d" % n


def camera_id_for(raw, state):
    """摄像头 ID：小米摄像头取 did 前 8 位，手动源用 cam-N。"""
    did = str((raw or {}).get("did") or "").strip()
    if did.isdigit() and len(did) >= 8:
        return did[:8]
    return next_camera_id(state)


# ── 校验 ─────────────────────────────────────────────────────────────────

def validate_camera(state, raw, editing_id=""):
    """校验一台摄像头（服务端边界）；返回 (camera, error)。"""
    if not isinstance(raw, dict):
        return None, "摄像头参数格式不对"
    name = str(raw.get("name") or "").strip()
    if not name:
        return None, "请填写摄像头名称"
    if len(name) > 30:
        return None, "摄像头名称最长 30 个字"
    for other in state.get("cameras") or []:
        if other.get("id") != editing_id and other.get("name", "").strip().lower() == name.lower():
            return None, "已有同名摄像头「%s」，请换个名称" % name
    did = str(raw.get("did") or "").strip()
    if did and not did.isdigit():
        return None, "摄像头 ID 格式不对"
    source = str(raw.get("source") or "").strip()
    if not valid_source(source):
        return None, "视频源要以 rtsp:// rtmp:// http(s):// 或 xiaomi:// 开头"
    if not did and not source:
        return None, "请选择小米摄像头，或填写 RTSP 视频源"
    rl = raw.get("lenses")
    if not isinstance(rl, list) or not rl:
        rl = [{}]
    if len(rl) > MAX_LENSES:
        return None, "最多支持 %d 个镜头" % MAX_LENSES
    multi = len(rl) > 1
    lenses = []
    for i, r in enumerate(rl):
        if not isinstance(r, dict):
            return None, "第 %d 个镜头参数格式不对" % (i + 1)
        lname = str(r.get("name") or "").strip()
        if not lname:
            return None, "请填写第 %d 个镜头的名称" % (i + 1)
        if len(lname) > 30:
            return None, "第 %d 个镜头名称最长 30 个字" % (i + 1)
        if not valid_lens_name(lname):
            return None, ("第 %d 个镜头名称不能包含 / \\ : .. 等路径字符，"
                          "也不能以点开头（它会用作录像子目录名）" % (i + 1))
        q = r.get("quality")
        if q not in (None, "") and q not in QUALITIES:
            return None, "第 %d 个镜头的清晰度不在支持列表里" % (i + 1)
        d = r.get("days")
        if d not in (None, "", 0):
            try:
                di = int(d)
            except (TypeError, ValueError):
                di = -1
            if di not in DAY_OPTIONS:
                return None, "第 %d 个镜头的循环天数只能是 1 / 3 / 5 / 7 / 30" % (i + 1)
        quota_raw = r.get("quotaGB")
        quota = 0
        if quota_raw not in (None, "", 0):
            try:
                qn = float(quota_raw)
            except (TypeError, ValueError):
                qn = -1
            if (not math.isfinite(qn) or qn != int(qn)
                    or qn < 1 or qn > QUOTA_MAX_GB):
                return None, "第 %d 个镜头的占用上限要填 1–%d 的整数 GB，或留空不设上限" % (i + 1, QUOTA_MAX_GB)
            quota = int(qn)
        on_limit = r.get("onLimit") if r.get("onLimit") in ON_LIMITS else "overwrite"
        ch = str(r.get("channel") or "").strip()
        if ch and not ch.isdigit():
            return None, "第 %d 个镜头的通道号只能是数字（留空用默认通道）" % (i + 1)
        lenses.append({
            "id": ("main" if i == 0 else "wide") if not multi else ("l%d" % (i + 1)),
            "name": lname,
            "channel": ch,
            "enabled": r.get("enabled") is not False,
            "quality": q or "",
            "days": int(d) if d not in (None, "", 0) else 0,
            "quotaGB": quota,
            "onLimit": on_limit,
        })
    if multi:
        lnames = [l["name"] for l in lenses]
        if len(set(lnames)) != len(lnames):
            return None, "镜头名称不要相同，方便区分"
        if source and not did:
            return None, "手动 RTSP 源只支持单镜头；多镜头请用小米账号摄像头"
    cq = raw.get("quality")
    if cq not in (None, "") and cq not in QUALITIES:
        return None, "清晰度不在支持列表里"
    cd = raw.get("days")
    if cd not in (None, "", 0):
        try:
            cdi = int(cd)
        except (TypeError, ValueError):
            cdi = -1
        if cdi not in DAY_OPTIONS:
            return None, "循环天数只能是 1 / 3 / 5 / 7 / 30"
    cid = raw.get("id") if isinstance(raw.get("id"), str) else ""
    if not _ID_RE.match(cid or ""):
        cid = camera_id_for(raw, state)
    if editing_id and cid != editing_id:
        cid = editing_id
    # 同一摄像头 ID 不能重复（did 前 8 位可能撞车）
    for other in state.get("cameras") or []:
        if other.get("id") != editing_id and other.get("id") == cid:
            return None, "已有摄像头 ID 为「%s」的配置（摄像头 ID 取 did 前 8 位），请先删除再添加" % cid
    mac = normalize_mac(raw.get("mac"))
    if mac:
        for other in state.get("cameras") or []:
            if other.get("id") != editing_id and normalize_mac(other.get("mac")) == mac:
                return None, "已有 MAC 为「%s」的摄像头配置，请先删除再添加" % mac
    return {
        "id": cid,
        "name": name,
        "enabled": raw.get("enabled") is not False,
        "dual": multi,
        "lenses": lenses,
        "quality": cq or "",
        "days": int(cd) if cd not in (None, "", 0) else 0,
        "source": source,
        "did": did,
        "model": str(raw.get("model") or "").strip()[:80],
        "accountId": str(raw.get("accountId") or "").strip()[:32],
        "region": re.sub(r"[^a-z0-9]", "", str(raw.get("region") or "cn").strip().lower())[:8] or "cn",
        "ip": str(raw.get("ip") or "").strip()[:64],
        "homeId": str(raw.get("homeId") or "").strip()[:32],
        "homeName": str(raw.get("homeName") or "").strip()[:60],
        "roomName": str(raw.get("roomName") or "").strip()[:60],
        "mac": mac,
    }, ""


# ── 录像文件 ─────────────────────────────────────────────────────────────

def list_recordings(uid, camera_id="", day="", limit=400):
    """列出该用户监控根下已配置摄像头的 mp4，按摄像头/日期分组。

    只读该用户配置里出现过的目录（不扫任意路径），避免越权读别人目录。
    """
    state = load(uid)
    items = []
    root = state.get("storageRoot") or ""
    for c in state.get("cameras") or []:
        if camera_id and c.get("id") != camera_id:
            continue
        base = camera_dir(root, c)
        if not os.path.isdir(base):
            continue
        for dirpath, _dirs, files in os.walk(base):
            for fn in files:
                if not fn.lower().endswith((".mp4", ".mkv", ".ts", ".flv")):
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                rel = os.path.relpath(full, base)
                parts = rel.split(os.sep)
                d, lens_name = "", ""
                if len(parts) >= 2:
                    if _DATE_DIR_RE.match(parts[0]):
                        # 旧布局：日期/镜头/文件
                        d = parts[0]
                        lens_name = parts[1] if len(parts) >= 3 else ""
                    else:
                        # 新布局：镜头/日期/文件
                        lens_name, d = parts[0], parts[1]
                lens = next((x for x in (c.get("lenses") or []) if lens_name and x.get("name") == lens_name), None)
                if lens is None:
                    lens = (c.get("lenses") or [{}])[0]
                if day and d != day:
                    continue
                items.append({
                    "camera": c.get("id"),
                    "cameraName": c.get("name"),
                    "lens": lens.get("id"),
                    "lensName": lens.get("name"),
                    "date": d,
                    "name": fn,
                    "path": rel,
                    "size": st.st_size,
                    "mtime": int(st.st_mtime),
                })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items[: max(1, min(int(limit or 400), 2000))]


def recording_usage(uid):
    """统计该用户监控根下已配置摄像头的录像文件实际总大小与个数（不设条目上限）。

    与 list_recordings 一样只扫配置里出现过的目录，避免越权读别人目录。
    """
    state = load(uid)
    total = 0
    count = 0
    root = state.get("storageRoot") or ""
    for c in state.get("cameras") or []:
        base = camera_dir(root, c)
        if not os.path.isdir(base):
            continue
        for dirpath, _dirs, files in os.walk(base):
            for fn in files:
                if not fn.lower().endswith((".mp4", ".mkv", ".ts", ".flv")):
                    continue
                try:
                    total += os.stat(os.path.join(dirpath, fn)).st_size
                    count += 1
                except OSError:
                    continue
    return {"bytes": total, "files": count}
