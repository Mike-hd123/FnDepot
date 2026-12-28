"""监控存储：按 fnOS 用户保存摄像头配置（存储根、摄像头、镜头、视频源）。

布局：$VAR/users/<uid>/camera.json

    {
      "v": 1,
      "storageRoot": "/vol2/1000/hyper/camera",
      "cameras": [
        {"id": "cam-1", "name": "门口", "enabled": true, "dual": false,
         "lenses": [
           {"id": "main", "name": "镜头 1", "quality": "2k", "days": 30,
            "path": "", "enabled": true, "quotaGB": 0, "onLimit": "overwrite",
            "source": "rtsp://..."}
         ]}
      ]
    }

规则与前端演示页一致（路径段白名单、天数 1–365、上限 1–1000000 GB、最多 24 台），
由服务端再校验一遍：前端校验只挡手滑，后端校验才是边界。

小米账号令牌（go2rtc 的 `xiaomi:` 段）是全局的，放 $VAR/camera/accounts.json，
只写不读（接口只回 account id，不回令牌值），0600。
"""

import json
import os
import re
import time

import backup_info
import paths

CAMERA_VERSION = 1
MAX_CAMERAS = 24
DAYS_MIN, DAYS_MAX = 1, 365
QUOTA_MAX_GB = 1000000

QUALITIES = {
    "smooth": 0.5,
    "hd": 2.0,
    "ultra": 4.0,
    "2k": 4.0,
    "4k": 8.0,
}
ON_LIMITS = ("overwrite", "stop")
SOURCE_SCHEMES = ("rtsp://", "rtsps://", "rtmp://", "http://", "https://", "xiaomi://")

_SEG_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_CTRL_RE = re.compile(r"[\u0000-\u001f\u007f\\]")


# ── 路径校验（与前端 camValidRoot / camValidSubdir 同一口径）──────────────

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


def valid_subdir(s):
    if not isinstance(s, str) or not s or len(s) > 160 or s != s.strip():
        return False
    return valid_segments(s)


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


def final_path(root, sub):
    r = str(root or "").rstrip("/")
    return "%s/%s" % (r, sub) if sub else r


# ── 规范化（尽量修复 + 缺省，与前端 camCleanState 一致）──────────────────

def default_storage_root(uid):
    """默认存储根：该用户数据容器下的 camera/。

    /vol<N>/<uid>/camera 应用用户往往不可写（mike 家目录是 700），
    而 /vol<N>/<uid>/hyper 是应用自己的数据容器，读写都没问题。
    """
    return backup_info.user_container(uid).rstrip("/") + "/camera"


def _clean_lens(raw, slot):
    o = raw if isinstance(raw, dict) else {}
    name = o.get("name")
    name = name.strip()[:30] if isinstance(name, str) and name.strip() else ("镜头 1" if slot == 0 else "广角")
    quality = o.get("quality") if o.get("quality") in QUALITIES else "ultra"
    try:
        days = int(round(float(o.get("days", 30))))
    except (TypeError, ValueError):
        days = 30
    days = max(DAYS_MIN, min(DAYS_MAX, days))
    path = ""
    p = o.get("path")
    if isinstance(p, str) and p.strip() and valid_subdir(p.strip()):
        path = p.strip()
    try:
        qn = float(o.get("quotaGB") or 0)
    except (TypeError, ValueError):
        qn = 0
    quota = int(min(QUOTA_MAX_GB, max(1, round(qn)))) if qn > 0 else 0
    on_limit = o.get("onLimit") if o.get("onLimit") in ON_LIMITS else "overwrite"
    source = o.get("source") if isinstance(o.get("source"), str) else ""
    source = source.strip() if valid_source(source.strip()) else ""
    return {
        "id": "main" if slot == 0 else "wide",
        "name": name,
        "quality": quality,
        "days": days,
        "path": path,
        "enabled": o.get("enabled") is not False,
        "quotaGB": quota,
        "onLimit": on_limit,
        "source": source,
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
    if not rl:
        lenses = [_clean_lens(None, 0)]
    elif len(rl) == 1:
        lenses = [_clean_lens(rl[0], 0)]
    else:
        lenses = [_clean_lens(rl[0], 0), _clean_lens(rl[1], 1)]
    return {
        "id": cid,
        "name": name,
        "enabled": o.get("enabled") is not False,
        "dual": len(lenses) > 1,
        "lenses": lenses,
    }


def default_state(uid):
    return {"v": CAMERA_VERSION, "storageRoot": default_storage_root(uid), "cameras": []}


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
    return {"v": CAMERA_VERSION, "storageRoot": root, "cameras": cams}


# ── 读写 ─────────────────────────────────────────────────────────────────

def camera_path(uid):
    return os.path.join(paths.user_dir(uid), "camera.json")


def load(uid):
    """读该用户的配置（不存在或损坏都回默认）。"""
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
    rl = raw.get("lenses")
    if not isinstance(rl, list) or not rl:
        return None, "至少要有 1 个镜头"
    if len(rl) > 2:
        return None, "最多支持 2 个镜头"
    cam_enabled = raw.get("enabled") is not False
    lenses = []
    for i, r in enumerate(rl):
        if not isinstance(r, dict):
            return None, "第 %d 个镜头参数格式不对" % (i + 1)
        lname = str(r.get("name") or "").strip()
        if not lname:
            return None, "请填写第 %d 个镜头的名称" % (i + 1)
        if len(lname) > 30:
            return None, "第 %d 个镜头名称最长 30 个字" % (i + 1)
        if r.get("quality") not in QUALITIES:
            return None, "第 %d 个镜头的清晰度不在支持列表里" % (i + 1)
        try:
            days = int(r.get("days"))
        except (TypeError, ValueError):
            days = None
        if days is None or not (DAYS_MIN <= days <= DAYS_MAX):
            return None, "循环天数要填 %d–%d 的整数（第 %d 个镜头）" % (DAYS_MIN, DAYS_MAX, i + 1)
        path = str(r.get("path") or "").strip()
        if path and not valid_subdir(path):
            return None, ("第 %d 个镜头的存放子目录必须是存储根内的相对路径："
                          "不能以 / 开头、不能含 ..、盘符、反斜杠、编码空字符或 : * ? \" < > |" % (i + 1))
        quota_raw = r.get("quotaGB")
        quota = 0
        if quota_raw not in (None, "", 0):
            try:
                qn = float(quota_raw)
            except (TypeError, ValueError):
                qn = -1
            if qn != int(qn) or qn < 1 or qn > QUOTA_MAX_GB:
                return None, "第 %d 个镜头的占用上限要填 1–%d 的整数 GB，或留空不设上限" % (i + 1, QUOTA_MAX_GB)
            quota = int(qn)
        on_limit = r.get("onLimit") if r.get("onLimit") in ON_LIMITS else "overwrite"
        source = str(r.get("source") or "").strip()
        if not valid_source(source):
            return None, "第 %d 个镜头的视频源要以 rtsp:// rtmp:// http(s):// 或 xiaomi:// 开头" % (i + 1)
        if len(rl) > 1 and any(x["name"] == lname for x in lenses):
            return None, "双摄的两个镜头名称不要相同，方便区分"
        lenses.append({
            "id": "main" if i == 0 else "wide",
            "name": lname,
            "quality": r.get("quality"),
            "days": days,
            "path": path,
            "enabled": r.get("enabled") is not False,
            "quotaGB": quota,
            "onLimit": on_limit,
            "source": source,
        })
    # 最终存储位置不能撞车（同用户内）
    if cam_enabled:
        root = state.get("storageRoot") or ""
        seen = {}
        for c in state.get("cameras") or []:
            if c.get("id") == editing_id or not c.get("enabled"):
                continue
            for l in c.get("lenses") or []:
                if l.get("enabled"):
                    seen[final_path(root, l.get("path", "")).lower()] = c.get("name")
        for i, l in enumerate(lenses):
            if not l["enabled"]:
                continue
            eff = final_path(root, l["path"]).lower()
            if eff in seen:
                return None, "子目录「%s」和「%s」的镜头最终存储位置重复，请换一个" % (
                    l["path"] or "（存储根目录）", seen[eff])
            for j, other in enumerate(lenses):
                if j != i and other["enabled"] and final_path(root, other["path"]).lower() == eff:
                    return None, "两个镜头会用同一个最终存储位置（%s），请给至少一个镜头填写不同的子目录" % eff
            seen[eff] = name
    cid = raw.get("id") if isinstance(raw.get("id"), str) else ""
    if not _ID_RE.match(cid or ""):
        cid = next_camera_id(state)
    return {
        "id": cid,
        "name": name,
        "enabled": cam_enabled,
        "dual": len(lenses) > 1,
        "lenses": lenses,
    }, ""


# ── 小米账号令牌（go2rtc 的 xiaomi 段）────────────────────────────────

def accounts_path():
    return os.path.join(paths.VAR_DIR, "camera", "accounts.json")


def load_accounts():
    try:
        with open(accounts_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if str(k).isdigit() and isinstance(v, str) and v.strip()}


def save_accounts(data):
    out = {}
    for k, v in (data or {}).items():
        k, v = str(k).strip(), str(v).strip()
        if k.isdigit() and v:
            out[k] = v
    paths.atomic_write_text(accounts_path(), json.dumps(out, ensure_ascii=False, indent=2))
    return out


def parse_account_line(line):
    """接受 `userid: token` 一行（go2rtc xiaomi 段写法）。返回 (uid, token) 或 None。"""
    line = str(line or "").strip()
    if ":" not in line:
        return None
    uid, token = line.split(":", 1)
    uid, token = uid.strip(), token.strip()
    if not uid.isdigit() or not token or len(token) > 2048:
        return None
    return uid, token


# ── 录像文件 ─────────────────────────────────────────────────────────────

def _rec_roots(state):
    """所有镜头的最终目录（去重）。"""
    out, seen = [], set()
    root = state.get("storageRoot") or ""
    if not valid_root(root):
        return out
    for c in state.get("cameras") or []:
        for l in c.get("lenses") or []:
            d = final_path(root, l.get("path", ""))
            if d not in seen:
                seen.add(d)
                out.append(d)
    return out


def list_recordings(uid, camera_id="", day="", limit=400):
    """列出该用户监控根下的 mp4，按摄像头/日期分组。

    只读该用户配置里出现过的目录（不扫任意路径），避免越权读别人目录。
    """
    state = load(uid)
    items = []
    root = state.get("storageRoot") or ""
    for c in state.get("cameras") or []:
        if camera_id and c.get("id") != camera_id:
            continue
        for l in c.get("lenses") or []:
            base = final_path(root, l.get("path", ""))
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
                    d = rel.split(os.sep)[0] if os.sep in rel else ""
                    if day and d != day:
                        continue
                    items.append({
                        "camera": c.get("id"),
                        "cameraName": c.get("name"),
                        "lens": l.get("id"),
                        "lensName": l.get("name"),
                        "date": d,
                        "name": fn,
                        "path": rel,
                        "size": st.st_size,
                        "mtime": int(st.st_mtime),
                    })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items[: max(1, min(int(limit or 400), 2000))]
