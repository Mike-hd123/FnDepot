"""MCP（Model Context Protocol）服务：把本应用的读写能力交给 AI 客户端。

2026-12-27 用户拍板的设计：
  · 只在「设置 → AI 接口（MCP）」开关打开时监听，关掉立即释放端口（key 也一并失效）。
  · 只绑 127.0.0.1，不对外开端口；局域网要连请自己走 SSH 隧道/反代。
  · 认证只有一个秘钥（Authorization: Bearer <key> 或 X-MCP-Key: <key>）。
    **持有秘钥 = 管理员全部权限**：内部调本机 API 时固定注入 X-Trim-Isadmin: true，
    等于绕过 fnOS 网关的身份判定。所以秘钥等同于 root，别贴到聊天里。
  · 秘钥落 VAR_DIR/mcp-key.json（0600），界面上可「重新生成」，旧的立刻失效。

协议面：JSON-RPC 2.0 over HTTP（POST /mcp），实现 initialize / tools/list / tools/call /
ping / notifications。响应固定 application/json（MCP 的 streamable-http 允许非 SSE 响应）。
"""

import hmac
import json
import os
import secrets
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVER_NAME = "mike-hyper"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL = "2025-06-18"

MCP_PORT = int(os.environ.get("MCP_PORT", "18083") or 18083)
MCP_BIND = os.environ.get("MCP_BIND", "127.0.0.1")
CONSOLE_PORT = int(os.environ.get("PORT", "18081") or 18081)
DEFAULT_UID = os.environ.get("MH_DEFAULT_UID", "1000")
# 单次工具返回的正文上限：AI 侧上下文很贵，宁可直接截断也别灌满
MAX_TEXT = 20000

KEY_FILE = "mcp-key.json"
_LOCK = threading.RLock()
_STATE = {"srv": None, "thread": None, "key": "", "var_dir": ""}
LOCAL_CALL_TOKEN = ""   # 由 console.py 启动时注入，证明调用来自同一进程


# ── 秘钥 ────────────────────────────────────────────────────────────
def _key_path(var_dir):
    return os.path.join(var_dir, KEY_FILE)


def _read_key(var_dir):
    try:
        with open(_key_path(var_dir), encoding="utf-8") as f:
            return str(json.load(f).get("key") or "")
    except Exception:
        return ""


def _write_key(var_dir, key):
    path = _key_path(var_dir)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"key": key, "created": int(__import__("time").time())}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def key_info(var_dir):
    """界面要看的：秘钥本身 + 生成时间（只给管理员）。"""
    try:
        with open(_key_path(var_dir), encoding="utf-8") as f:
            d = json.load(f)
        return {"key": str(d.get("key") or ""), "created": int(d.get("created") or 0)}
    except Exception:
        return {"key": "", "created": 0}


def ensure_key(var_dir):
    """没有秘钥就生成一个；开关第一次打开时调用。"""
    key = _read_key(var_dir)
    if not key:
        key = secrets.token_urlsafe(32)
        _write_key(var_dir, key)
    with _LOCK:
        _STATE["key"] = key
    return key


def regenerate_key(var_dir):
    """换一把新秘钥：旧的立即失效（服务端每次请求都对比内存里的当前值）。"""
    key = secrets.token_urlsafe(32)
    _write_key(var_dir, key)
    with _LOCK:
        _STATE["key"] = key
    return key


def set_key(var_dir, key):
    """手工指定秘钥（给喜欢自己起名的用户）；空字符串等于重新生成。"""
    key = str(key or "").strip()
    if not key:
        return regenerate_key(var_dir)
    if len(key) < 16:
        raise ValueError("秘钥至少 16 位")
    _write_key(var_dir, key)
    with _LOCK:
        _STATE["key"] = key
    return key


# ── 调本机 API（秘钥 = 管理员，所以这里固定注入 admin 头）──────────────
def _username(uid):
    try:
        import users_map
        row = users_map.get(uid) or {}
        return str(row.get("username") or row.get("name") or "")
    except Exception:
        return ""


def _api(path, method="GET", body=None, uid=None, timeout=45):
    uid = str(uid or DEFAULT_UID)
    headers = {
        "X-Trim-Userid": uid,
        "X-Trim-Username": _username(uid) or "mcp",
        "X-Trim-Isadmin": "true",
        "Accept": "application/json",
    }
    if LOCAL_CALL_TOKEN:
        headers["X-Local-Token"] = LOCAL_CALL_TOKEN
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    url = "http://127.0.0.1:%d%s" % (CONSOLE_PORT, path)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            code = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        code = e.code
    except Exception as e:
        return {"ok": False, "error": "本机接口不可达：%s" % e, "_http": 0}
    try:
        obj = json.loads(raw) if raw.strip() else {}
    except Exception:
        obj = {"ok": False, "error": (raw or "")[:400]}
    if isinstance(obj, dict):
        obj.setdefault("_http", code)
    return obj


def _uid_arg(args):
    """工具参数里的可选 uid（默认本机所有者 1000）。"""
    # 只认纯数字：uid 会被拼进 X-Trim-Userid 头，脏值至少别带着换行/路径字符往下走
    uid = str(args.get("uid") or "").strip()
    if not uid.isdigit():
        return DEFAULT_UID
    return uid


# ── 工具实现 ────────────────────────────────────────────────────────
def _t_status(args):
    return {"status": _api("/api/status"), "identity": _api("/api/whoami")}


def _t_devices(args):
    uid = _uid_arg(args)
    if args.get("refresh"):
        _api("/api/refresh", "POST", {}, uid=uid)
    return _api("/api/devices", uid=uid)


def _t_backup_overview(args):
    return _api("/api/backup/info", uid=_uid_arg(args))


def _t_backup_records(args):
    return _api("/api/backup/records", uid=_uid_arg(args))


def _t_backup_trash(args):
    acc = str(args.get("account") or "")
    return _api("/api/backup/trash" + ("?account=" + urllib_quote(acc) if acc else ""),
                uid=_uid_arg(args))


def _t_fileshare(args):
    d = _api("/api/fileshare/info", uid=_uid_arg(args))
    if isinstance(d, dict):
        # 只留界面/决策会用到的字段，别把整页状态灌给 AI
        keep = ("available", "reason", "rows", "excluded", "backup_root", "data_root",
                "default_root", "receive_dir", "broadcast", "folders")
        d = {k: d.get(k) for k in keep if k in d}
    return d


def _t_miplay(args):
    return {"outputs": _api("/api/miplay/outputs", uid=_uid_arg(args)),
            "audio_devices": _api("/api/audio/devices", uid=_uid_arg(args))}


def _t_account(args):
    return {"account": _api("/api/account/status", uid=_uid_arg(args)),
            "cloud_registration": _api("/api/cloud-registration/status", uid=_uid_arg(args))}


def _t_received(args):
    return _api("/api/received", uid=_uid_arg(args))


def _t_transfers(args):
    return _api("/api/transfers", uid=_uid_arg(args))


def _t_logs(args):
    try:
        lines = max(10, min(1000, int(args.get("lines") or 120)))
    except Exception:
        lines = 120
    return _api("/api/logs?lines=%d" % lines, uid=_uid_arg(args))


def _t_users(args):
    return {"users_map": _api("/api/users-map", uid=_uid_arg(args)),
            "bindings": _api("/api/accounts-bind", uid=_uid_arg(args))}


def _t_refresh(args):
    return _api("/api/refresh", "POST", {}, uid=_uid_arg(args))


def _t_cleanup(args):
    return _api("/api/backup/cleanup", "POST", {}, uid=_uid_arg(args))


def _t_trash_batch(args):
    name = str(args.get("device") or "").strip()
    batch = str(args.get("batch") or "").strip()
    if not name or not batch:
        return {"ok": False, "error": "需要 device（设备目录名）与 batch（批次 id）"}
    return _api("/api/backup/trash", "POST",
                {"name": name, "batch": batch, "account": str(args.get("account") or "")},
                uid=_uid_arg(args))


def _t_trash_restore(args):
    name = str(args.get("device") or "").strip()
    tid = str(args.get("trash_id") or "").strip()
    if not name or not tid:
        return {"ok": False, "error": "需要 device 与 trash_id"}
    return _api("/api/backup/restore", "POST",
                {"name": name, "trash_id": tid, "account": str(args.get("account") or "")},
                uid=_uid_arg(args))


def _t_trash_purge(args):
    if not args.get("confirm"):
        return {"ok": False, "error": "彻底删除不可恢复：确认要删就带 confirm=true 再调一次"}
    name = str(args.get("device") or "").strip()
    tid = str(args.get("trash_id") or "").strip()
    if not name or not tid:
        return {"ok": False, "error": "需要 device 与 trash_id"}
    return _api("/api/backup/purge", "POST",
                {"name": name, "trash_id": tid, "account": str(args.get("account") or "")},
                uid=_uid_arg(args))


def _t_remote(args):
    action = str(args.get("action") or "status")
    uid = _uid_arg(args)
    if action == "status":
        return _api("/api/remote/status", uid=uid)
    if action in ("start", "stop"):
        return _api("/api/remote/" + action, "POST", {}, uid=uid, timeout=90)
    return {"ok": False, "error": "action 只支持 status / start / stop"}


def _t_send(args):
    ids = args.get("deviceIds") or []
    if isinstance(ids, str):
        ids = [ids]
    paths = args.get("filePaths") or []
    if isinstance(paths, str):
        paths = [paths]
    if not ids or not paths:
        return {"ok": False, "error": "需要 deviceIds（设备 id 数组）与 filePaths（绝对路径数组）"}
    return _api("/api/send", "POST", {"deviceIds": ids, "filePaths": paths}, uid=_uid_arg(args))


_SWITCHES = {
    # 功能名 → (接口, 请求体构造)
    "transfer": ("/api/settings/account-scope",
                 lambda on: {"account_scope": "same" if on else "off"}),
    "mixplay": ("/api/audio/device", lambda on: {"enabled": bool(on)}),
    "fileshare": ("/api/settings/fs-broadcast", lambda on: {"enabled": bool(on)}),
    "remote": ("/api/settings/remote-enabled", lambda on: {"enabled": bool(on)}),
}


def _t_switch(args):
    feature = str(args.get("feature") or "").strip()
    if feature not in _SWITCHES:
        return {"ok": False, "error": "feature 只支持：%s" % "、".join(_SWITCHES)}
    on = bool(args.get("enabled"))
    path, build = _SWITCHES[feature]
    return _api(path, "POST", build(on), uid=_uid_arg(args), timeout=90)


def _t_broadcast_targets(args):
    """读取或设置定向发现目标、定向发现开关、NAS 协助对端及协助广播开关。"""
    if ("targets" in args or "targetedDiscovery" in args
            or "assist" in args or "assistTargets" in args):
        body = {}
        if "targets" in args:
            body["targets"] = args.get("targets")
        if "targetedDiscovery" in args:
            body["targetedDiscovery"] = bool(args.get("targetedDiscovery"))
        if "assistTargets" in args:
            body["assistTargets"] = args.get("assistTargets")
        if "assist" in args:
            body["assist"] = bool(args.get("assist"))
        return _api("/api/settings/broadcast-targets", "POST", body, uid=_uid_arg(args))
    return _api("/api/settings/broadcast-targets", uid=_uid_arg(args))


def urllib_quote(s):
    from urllib.parse import quote
    return quote(str(s), safe="")


_TOOLS = [
    # ── 只读 ──
    {"name": "hyper_status", "run": _t_status,
     "description": "澎湃互联应用的总体状态：版本、Web/互传/妙播/设备控制/网关各服务是否在跑、当前身份。",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "hyper_devices", "run": _t_devices,
     "description": "列出小米账号下发现的设备（在线状态、类型、id）。refresh=true 会先让本机重新广播一次。",
     "inputSchema": {"type": "object", "properties": {
         "refresh": {"type": "boolean", "description": "是否先重新发现一次（默认 false）"},
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份查（默认 1000）"}},
         "additionalProperties": False}},
    {"name": "hyper_backup_overview", "run": _t_backup_overview,
     "description": "备份总览：可用空间、备份根目录、每台设备的备份量与最近备份时间、回收站占用。",
     "inputSchema": {"type": "object", "properties": {
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份查（默认 1000）"}},
         "additionalProperties": False}},
    {"name": "hyper_backup_records", "run": _t_backup_records,
     "description": "备份批次列表（每台设备的每次备份、大小、时间、校验状态）。",
     "inputSchema": {"type": "object", "properties": {
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份查（默认 1000）"}},
         "additionalProperties": False}},
    {"name": "hyper_backup_trash", "run": _t_backup_trash,
     "description": "回收站条目：被删批次（进回收站）与过期清理掉的记录，可按账号过滤。",
     "inputSchema": {"type": "object", "properties": {
         "account": {"type": "string", "description": "只查某个备份账号目录（留空=当前账号）"},
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份查（默认 1000）"}},
         "additionalProperties": False}},
    {"name": "hyper_fileshare", "run": _t_fileshare,
     "description": "文件管理状态：软链接目录清单、备份根目录、接收目录、广播是否在跑。",
     "inputSchema": {"type": "object", "properties": {
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份查（默认 1000）"}},
         "additionalProperties": False}},
    {"name": "hyper_miplay", "run": _t_miplay,
     "description": "妙播状态：当前输出设备（小米音箱/本机声卡）与可用声卡列表。",
     "inputSchema": {"type": "object", "properties": {
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份查（默认 1000）"}},
         "additionalProperties": False}},
    {"name": "hyper_account", "run": _t_account,
     "description": "小米账号登录状态与云端登记状态（手机「智能存储」能否列出本机取决于它）。",
     "inputSchema": {"type": "object", "properties": {
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份查（默认 1000）"}},
         "additionalProperties": False}},
    {"name": "hyper_received", "run": _t_received,
     "description": "互传接收目录里的文件（谁在什么时候发来的）。",
     "inputSchema": {"type": "object", "properties": {
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份查（默认 1000）"}},
         "additionalProperties": False}},
    {"name": "hyper_transfers", "run": _t_transfers,
     "description": "当前互传进度（空闲/收发中、百分比、当前文件）。",
     "inputSchema": {"type": "object", "properties": {
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份查（默认 1000）"}},
         "additionalProperties": False}},
    {"name": "hyper_logs", "run": _t_logs,
     "description": "应用运行日志尾部（默认 120 行）。排障用，含内部 API 调用记录。",
     "inputSchema": {"type": "object", "properties": {
         "lines": {"type": "integer", "description": "要多少行（10-1000，默认 120）"}},
         "additionalProperties": False}},
    {"name": "hyper_users", "run": _t_users,
     "description": "跨用户视图：fnOS 用户 → 小米账号的绑定表与用户映射（仅管理员）。",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    # ── 写操作 ──
    {"name": "hyper_refresh", "run": _t_refresh,
     "description": "让本机重新向局域网广播一次互传发现（手机「重新发现」的等价动作）。",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "hyper_backup_cleanup", "run": _t_cleanup,
     "description": "按每人的「保留份数」立刻清理备份：多出的批次进回收站，过期的回收站条目被删。",
     "inputSchema": {"type": "object", "properties": {
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份执行（默认 1000）"}},
         "additionalProperties": False}},
    {"name": "hyper_backup_trash_batch", "run": _t_trash_batch,
     "description": "把一个备份批次移进回收站（可再恢复）。需要设备目录名与批次 id。",
     "inputSchema": {"type": "object", "properties": {
         "device": {"type": "string", "description": "设备目录名，如「Redmi K60 Pro--8490554e0210」"},
         "batch": {"type": "string", "description": "批次 id"},
         "account": {"type": "string", "description": "备份账号目录（留空=当前账号）"},
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份执行（默认 1000）"}},
         "required": ["device", "batch"], "additionalProperties": False}},
    {"name": "hyper_backup_trash_restore", "run": _t_trash_restore,
     "description": "从回收站恢复一个批次回到原设备目录。",
     "inputSchema": {"type": "object", "properties": {
         "device": {"type": "string", "description": "设备目录名"},
         "trash_id": {"type": "string", "description": "回收站条目 id"},
         "account": {"type": "string", "description": "备份账号目录（留空=当前账号）"},
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份执行（默认 1000）"}},
         "required": ["device", "trash_id"], "additionalProperties": False}},
    {"name": "hyper_backup_trash_purge", "run": _t_trash_purge,
     "description": "彻底删除一个回收站条目（不可恢复）。必须带 confirm=true。",
     "inputSchema": {"type": "object", "properties": {
         "device": {"type": "string", "description": "设备目录名"},
         "trash_id": {"type": "string", "description": "回收站条目 id"},
         "confirm": {"type": "boolean", "description": "确认不可恢复，必须为 true"},
         "account": {"type": "string", "description": "备份账号目录（留空=当前账号）"},
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份执行（默认 1000）"}},
         "required": ["device", "trash_id", "confirm"], "additionalProperties": False}},
    {"name": "hyper_remote_control", "run": _t_remote,
     "description": "设备控制（手机投屏）的查看/启停：action=status|start|stop。start 约需 6-10 秒。",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["status", "start", "stop"]}},
         "required": ["action"], "additionalProperties": False}},
    {"name": "hyper_send", "run": _t_send,
     "description": "把本机文件发给手机/平板（设备需在自己账号下在线）。",
     "inputSchema": {"type": "object", "properties": {
         "deviceIds": {"type": "array", "items": {"type": "string"}, "description": "目标设备 id 列表"},
         "filePaths": {"type": "array", "items": {"type": "string"},
                       "description": "本机绝对路径列表（HyperConnect 进程侧可见）"},
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份执行（默认 1000）"}},
         "required": ["deviceIds", "filePaths"], "additionalProperties": False}},
    {"name": "hyper_set_switch", "run": _t_switch,
     "description": "切换功能开关：transfer（互传）、mixplay（妙播广播）、fileshare（文件共享/备份）、remote（设备控制）。",
     "inputSchema": {"type": "object", "properties": {
         "feature": {"type": "string", "enum": ["transfer", "mixplay", "fileshare", "remote"]},
         "enabled": {"type": "boolean"},
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份执行（默认 1000）"}},
         "required": ["feature", "enabled"], "additionalProperties": False}},
    {"name": "hyper_broadcast_targets", "run": _t_broadcast_targets,
     "description": "读取或设置定向发现及协助广播：targets 是手机等定向发现目标，targetedDiscovery 是定向发现开关，assistTargets 是 NAS 协助对端（各自最多 32 个 IPv4），assist 是协助广播开关；都不传则读取。协助广播仅处理文件管理，需两台 NAS 都开启并互相加入对端列表。",
     "inputSchema": {"type": "object", "properties": {
         "targets": {"type": "array", "items": {"type": "string"},
                     "description": "手机等定向发现的 IPv4 目标列表；传空数组清空；不传则保持"},
         "targetedDiscovery": {"type": "boolean",
                               "description": "定向发现开关：关闭后停止向额外 IPv4 地址发送公告，已保存目标保留"},
         "assistTargets": {"type": "array", "items": {"type": "string"},
                           "description": "NAS 协助广播对端 IPv4 列表；传空数组清空；不传则保持"},
         "assist": {"type": "boolean",
                    "description": "协助广播开关：开启后检测 NAS 对端并互相中继文件管理公告"},
         "uid": {"type": "string", "description": "以哪个 fnOS 用户的身份执行（默认 1000）"}},
         "additionalProperties": False}},
]

_BY_NAME = {t["name"]: t for t in _TOOLS}


def tool_specs():
    """给界面/自检看的工具清单（不含实现）。"""
    return [{"name": t["name"], "description": t["description"],
             "inputSchema": t["inputSchema"]} for t in _TOOLS]


def call_tool(name, args):
    t = _BY_NAME.get(name)
    if not t:
        raise KeyError(name)
    args = args if isinstance(args, dict) else {}
    try:
        return t["run"](args)
    except Exception as e:  # 工具内部异常不该把 MCP 连接搞断
        return {"ok": False, "error": "工具执行失败：%s" % e}


# ── JSON-RPC 分发 ───────────────────────────────────────────────────
class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _handle_rpc(req):
    """返回 result；notification 返回 None。"""
    method = str(req.get("method") or "")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}
    if method == "initialize":
        return {
            "protocolVersion": str(params.get("protocolVersion") or DEFAULT_PROTOCOL),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": ("澎湃互联（mike-hyper）控制台。秘钥等同管理员全部权限；"
                             "读操作随意，写/删除类先确认清楚再调。"),
        }
    if method.startswith("notifications/"):
        return None
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tool_specs()}
    if method == "tools/call":
        name = str(params.get("name") or "")
        if name not in _BY_NAME:
            raise RpcError(-32602, "未知工具：%s" % name)
        result = call_tool(name, params.get("arguments"))
        text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        truncated = len(text) > MAX_TEXT
        if truncated:
            text = text[:MAX_TEXT] + "\n…（已截断，共 %d 字符）" % len(text)
        return {"content": [{"type": "text", "text": text}], "isError": False,
                "structuredContent": {"truncated": truncated}}
    if method == "resources/list":
        return {"resources": []}
    if method == "prompts/list":
        return {"prompts": []}
    raise RpcError(-32601, "不支持的方法：%s" % method)


def _dispatch_one(req):
    """处理单条 JSON-RPC；notification（无 id）返回 None。"""
    if not isinstance(req, dict):
        raise RpcError(-32600, "请求格式错误")
    is_notification = "id" not in req
    mid = req.get("id")
    try:
        result = _handle_rpc(req)
    except RpcError as e:
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": e.message}}
    except Exception as e:
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32603, "message": "内部错误：%s" % e}}
    if is_notification or result is None:
        return None
    return {"jsonrpc": "2.0", "id": mid, "result": result}


class _Handler(BaseHTTPRequestHandler):
    server_version = "PengpaiMCP/" + SERVER_VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # 不把秘钥/请求体写进日志

    # -- 工具 --
    def _send(self, code, obj, extra_headers=None):
        body = b"" if obj is None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _authorized(self):
        cur = _STATE.get("key") or ""
        if not cur:
            return False
        auth = str(self.headers.get("Authorization") or "")
        token = ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        if not token:
            token = str(self.headers.get("X-MCP-Key") or "").strip()
        return bool(token) and hmac.compare_digest(token, cur)

    def do_GET(self):
        # 不做 SSE：告诉客户端「这里没有事件流」，它就会用普通 JSON 响应
        self._send(405, {"error": "只接受 POST /mcp（本服务不提供 SSE 事件流）"},
                   {"Allow": "POST"})

    def do_POST(self):
        if not self._authorized():
            self._send(401, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32001, "message": "秘钥无效或服务未启用"}},
                       {"WWW-Authenticate": 'Bearer realm="mike-hyper"'})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n <= 0 or n > 2 * 1024 * 1024:
            self._send(400, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32600, "message": "请求体为空或过大"}})
            return
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8", "replace"))
        except Exception as e:
            self._send(400, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "JSON 解析失败：%s" % e}})
            return
        if isinstance(payload, list):
            out = [r for r in (_dispatch_one(x) for x in payload) if r is not None]
            if not out:
                self._send(202, None)
            else:
                self._send(200, out)
            return
        try:
            resp = _dispatch_one(payload)
        except RpcError as e:
            self._send(200, {"jsonrpc": "2.0", "id": payload.get("id") if isinstance(payload, dict) else None,
                             "error": {"code": e.code, "message": e.message}})
            return
        if resp is None:
            self._send(202, None)
        else:
            self._send(200, resp)


# ── 启停 ────────────────────────────────────────────────────────────
def running():
    srv = _STATE.get("srv")
    return srv is not None


def status():
    return {"running": running(), "bind": MCP_BIND, "port": MCP_PORT,
            "url": "http://%s:%d/mcp" % (MCP_BIND, MCP_PORT),
            "tools": len(_TOOLS)}


def start(var_dir, console_port=None, local_token=""):
    """启动监听（幂等）。var_dir 用来读秘钥；console_port 默认取 PORT 环境变量。"""
    global CONSOLE_PORT, LOCAL_CALL_TOKEN
    if console_port:
        CONSOLE_PORT = int(console_port)
    if local_token:
        LOCAL_CALL_TOKEN = local_token
    with _LOCK:
        _STATE["var_dir"] = var_dir
        ensure_key(var_dir)
        if _STATE.get("srv") is not None:
            return True, ""
        try:
            srv = ThreadingHTTPServer((MCP_BIND, MCP_PORT), _Handler)
        except OSError as e:
            return False, "MCP 端口 %d 起不来：%s" % (MCP_PORT, e)
        srv.daemon_threads = True
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5},
                              name="mcp-server", daemon=True)
        th.start()
        _STATE["srv"] = srv
        _STATE["thread"] = th
    return True, ""


def stop():
    with _LOCK:
        srv = _STATE.get("srv")
        _STATE["srv"] = None
        _STATE["thread"] = None
    if srv is not None:
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            srv.server_close()
        except Exception:
            pass
    return True
