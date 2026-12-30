#!/usr/bin/env python3
"""澎湃互联 Web 控制台后端（Python 标准库，无第三方依赖）。

- 监听 0.0.0.0，供 fnOS 应用中心 port 入口访问；妙播 内部 Web 仍只监听 127.0.0.1。
- 与 HyperConnect headless 保持一条长连接（Rust 端 headless 只 accept 一次），
  按 JSON-RPC id 复用；控制连接断开时调用 cmd/main hc-restart 重建。
- 接收目录来自 RECEIVE_DIR 环境变量（cmd/main 从 $VAR/env 注入），不写死。
"""
import base64
import ipaddress
import http.client
import http.cookiejar
import glob
import hashlib
import json
import os
import secrets
import grp
import queue
import re
import select
import shlex
import signal
import socket
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socketserver

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 2026-12-30 P0：供给链在 console 进程里直接 import cryptography / requests
# （lab_identity / installation_identity / qr_directory_probe 顶层依赖），
# 而以前 console 的 sys.path 只有 server 目录，没有 app/pylibs →
# 副账号供给的「生成 identity」「申请证书」必然 ImportError。这里统一补齐，
# cmd/main 启动时也会通过 PYTHONPATH 传入（双保险）。
for _p in (os.path.join(_APP_ROOT, "server"),
           os.path.join(_APP_ROOT, "pylibs"),
           os.path.join(_APP_ROOT, "lyra-protocol")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import backup_info
import camera_store
import backup_reception
import mcp_service
import paths
import trim_api
import users_map


def _smbd_running():
    """文件广播（系统 smbd）是否在跑。"""
    try:
        out = subprocess.run(["pgrep", "-x", "smbd"],
                             capture_output=True, text=True, timeout=3)
        return bool((out.stdout or "").strip())
    except Exception:
        return False


SMB_GUARD_KEYS = ("wide links", "follow symlinks")
SMB_CONF_OURS = os.path.join(os.environ.get("VAR_DIR") or "/var/apps/mike-hyper/var",
                             "lyra-samba", "smb.conf")
# 系统共享配置：主配置 + 本应用运行账号自己的 users/<uid>.share.conf。
# 不要写死别的应用的 uid——那个应用一旦卸载，这里就会读不到文件、误报软链投影不生效。
SMB_CONF_SYSTEM = ("/etc/samba/smb.conf",
                   "/etc/samba/users/%d.share.conf" % os.getuid())


def _smb_conf_missing(path):
    """检查 smb.conf 里 wide links / follow symlinks 是否为 yes（软链投影的前提）。"""
    try:
        text = open(path, "r", encoding="utf-8", errors="replace").read()
    except OSError:
        return None
    low = text.lower()
    missing = []
    for key in SMB_GUARD_KEYS:
        if not re.search(r"(?m)^\s*" + re.escape(key) + r"\s*=\s*yes\s*$", low):
            missing.append(key)
    return missing


def smb_guard(fix=True):
    """软链投影的守护：确保 wide links / follow symlinks 在。

    自己渲染的 smb.conf 直接补；系统共享配置属主是 root，只报告不修改（返回 warnings）。
    """
    out = {"ours": SMB_CONF_OURS, "system": SMB_CONF_SYSTEM, "fixed": [], "warnings": []}
    # 2026-12-30 起默认私有 smbd 模式（审核驳回：应用无权写 /etc/samba）。
    # 想切回"系统 smbd"模式才需要显式设 LYRA_SMB_OWN=0。
    own_smbd = os.environ.get("LYRA_SMB_OWN", "1") == "1"
    missing = _smb_conf_missing(SMB_CONF_OURS)
    if missing is None:
        # 系统 smbd 模式（默认）本来就不渲染私有 smb.conf，只有私有 smbd 才需要它
        if own_smbd:
            out["warnings"].append("未找到本应用 smb.conf，软链投影可能不生效")
    elif missing and fix:
        try:
            with open(SMB_CONF_OURS, "a", encoding="utf-8") as f:
                if not f.tell() == 0:
                    pass
                for key in missing:
                    f.write("\n%s = yes\n" % key)
            out["fixed"] = list(missing)
        except OSError as e:
            out["warnings"].append("补 smb.conf 失败：%s" % e)
    elif missing:
        out["warnings"] = list(missing)
    # 私有 smbd 模式下共享段由应用自己生成并 include，系统 /etc/samba 与本应用无关，
    # 不再检查（旧「系统 smbd 模式」才需要管理员往 smb.custom.conf 写 include 行）。
    if not own_smbd:
        sys_missing = None
        for path in SMB_CONF_SYSTEM:
            missing_here = _smb_conf_missing(path)
            if missing_here is None:
                continue
            sys_missing = missing_here if sys_missing is None else [k for k in sys_missing if k in missing_here]
        if sys_missing is None:
            out["warnings"].append("读不到系统共享配置 %s" % ", ".join(SMB_CONF_SYSTEM))
        elif sys_missing:
            out["warnings"].append("系统共享缺少 %s（需 root 修，属主不是本应用）" % "/".join(sys_missing))
    try:
        have = set()
        for name in os.listdir(users_map.SHARES_DIR):
            if name.endswith(".conf"):
                have.add(name[:-5])
        out["shares"] = sorted(have)
        # 共享段按**用户名**命名（%U 展开的是用户名），缺段检查也要按用户名比对。
        missing = []
        for r in users_map.view():
            uid = str(r.get("uid") or "")
            name = str(r.get("username") or "")
            if name and name not in have and users_map.share_path(uid):
                missing.append(name)
        if missing:
            out["warnings"].append("这些用户有共享根但没有共享段：%s（重启应用或重新保存一次用户配置）"
                                   % ",".join(missing))
    except OSError:
        out["shares"] = []
    out["ok"] = not out["warnings"]
    return out


def _smb_display_name():
    cfg = backup_info._read_json(backup_info.APP_JSON) or {}
    return str((cfg.get("settings") or {}).get("displayName") or "")

APP_DIR = os.environ.get("APP_DIR", "/usr/local/apps/@appcenter/mike-hyper")
PORT = int(os.environ.get("PORT", "18081") or 18081)
HC_SOCKET = os.environ.get("HC_SOCKET", "/var/apps/mike-hyper/var/hc.sock")
RECEIVE_DIR = os.environ.get("RECEIVE_DIR", "")
# 互传账号范围（与手机端「可发现范围」三档对齐）：
#   same = 仅同小米账号设备（默认） / all = 附近所有设备 / off = 关闭互传
ACCOUNT_SCOPE_CHOICES = ("same", "all", "off")
ACCOUNT_SCOPE_LABELS = {"same": "仅同小米账号设备", "all": "附近所有设备", "off": "关闭"}
ACCOUNT_SCOPE = (os.environ.get("ACCOUNT_SCOPE", "") or "").strip().lower()
if ACCOUNT_SCOPE not in ACCOUNT_SCOPE_CHOICES:
    # 兼容早期只写了布尔开关的配置。
    ACCOUNT_SCOPE = "all" if os.environ.get("ALLOW_DIFFERENT_ACCOUNT", "0").strip().lower() in (
        "1", "true", "yes", "on") else "same"
MIXPLAY_PORT = os.environ.get("MIXPLAY_PORT", "18820")
WEB_BIND = os.environ.get("WEB_BIND", "127.0.0.1")

def _manifest_version():
    """读安装目录 manifest 的 version（env 没传 VERSION 时的兜底）。

    以前这里写死 "1.3.0-1"，升级后 /api/status 仍报老版本号，界面和排障都被带偏
    （复核低危项）。cmd/main 会从 manifest 读版本并传 VERSION，这里只是兜底。
    """
    for _p in (os.path.join(APP_DIR, "manifest"),
               "/var/apps/mike-hyper/manifest",
               os.path.join(os.path.dirname(os.path.dirname(
                   os.path.dirname(os.path.abspath(__file__)))), "manifest")):
        try:
            with open(_p, encoding="utf-8", errors="replace") as _f:
                for _line in _f:
                    if _line.startswith("version"):
                        return _line.split("=", 1)[1].strip()
        except OSError:
            continue
    return "unknown"


VERSION = os.environ.get("VERSION") or _manifest_version()
# 同进程内部调用令牌：本机 TCP 上 SO_PEERCRED 取不到对端 uid（实测返回 -1），
# 网关代理转发与 MCP 服务都跑在本进程里，靠这个启动期随机令牌证明「自己人」。
# 客户端自带的 X-Local-Token 会在网关代理入口被剥掉，外部无法伪造。
LOCAL_CALL_TOKEN = secrets.token_hex(24)
VAR_DIR = os.environ.get("VAR_DIR", "/var/apps/mike-hyper/var")
ENV_FILE = os.path.join(VAR_DIR, "env")
# 统一广播名：妙播与文件共享共用同一个值，默认取 NAS 设备名
DEVICE_NAME_FILE = os.path.join(VAR_DIR, "device-name")
# 设备控制（HyperClix）是否启用：决定侧边栏入口是否展示、服务是否允许启动
REMOTE_ENABLED_FILE = os.path.join(VAR_DIR, "remote-enabled.json")
# AI 接口（MCP）：开关打开才监听 127.0.0.1:18083。持有秘钥 = 管理员全部权限
# （mcp_service 调本机 API 时固定注入 X-Trim-Isadmin: true），所以秘钥等同 root。
MCP_ENABLED_FILE = os.path.join(VAR_DIR, "mcp-enabled.json")
MCP_SETTING = "/api/settings/mcp-enabled"
MCP_API = "/api/mcp"
# 妙播广播开关：独立于 local_speaker.enabled（后者是声卡输出开关，不是服务开关）
MIXPLAY_ENABLED_FILE = os.path.join(VAR_DIR, "mixplay-enabled.json")
MIXPLAY_CONF_DIR = os.environ.get("MIXPLAY_CONF_DIR") or \
    os.path.join(paths.share_root(), "mixplay", "config")
MIXPLAY_CONFIG = os.path.join(MIXPLAY_CONF_DIR, "config.json")
# 应用共享目录：优先 SHARE_ROOT；独立启动时从 mixplay/config 反推。
_SHARE_ROOT = paths.share_root()
DEFAULT_RECEIVE_DIR = os.path.join(_SHARE_ROOT, "share")
HC_DATA_DIR = os.environ.get("HC_DATA_DIR") or os.path.join(VAR_DIR, "hc-data")
HC_ACCOUNT_DIR = os.path.join(HC_DATA_DIR, "hyperconnect-continuity")
# 音箱推流（MiNA）用的数据目录与命令行入口
SPEAKER_DIR = os.path.join(VAR_DIR, "music")
SPEAKER_BIN = os.path.join(APP_DIR, "bin", "mh-speaker")
SPEAKER_STREAM_PORT = int(os.environ.get("MH_SPEAKER_STREAM_PORT") or "8099")
SPEAKER_FANOUT_PORT = int(os.environ.get("MH_PCM_FANOUT_PORT") or "39005")
SPEAKER_PIDFILE = os.path.join(SPEAKER_DIR, "stream.pid")
ACCOUNT_DEVICE_ID_FILE = os.path.join(VAR_DIR, "account-device-id")
ACCOUNT_BASE_URL = "https://account.xiaomi.com"
ACCOUNT_UA = "MiHome/6.0.0 (Linux; Android 10) AppleWebKit/537.36"
ACCOUNT_QR_TTL = 300
MIPLAY_OUTPUTS_FILE = os.path.join(VAR_DIR, "miplay_outputs.json")
MULTI_OUTPUT_UNSUPPORTED_REASON = "当前引擎不支持多台同时播放"

# ---------------- 设备控制（HyperClix 远程控制） ----------------
# 独立的 Rust 守护进程 + 浏览器桥，跑在 127.0.0.1:REMOTE_PORT；
# 控制台通过 /control/* 反代到它，保持单入口（18081）。
REMOTE_DIR = os.environ.get("HCX_DIR") or os.path.join(APP_DIR, "remote")
REMOTE_PORT = int(os.environ.get("HCX_PORT", "18082") or 18082)
REMOTE_DATA = os.path.join(VAR_DIR, "hcx-data")
LOGS_DIR = os.environ.get("MH_LOG_DIR") or paths.share_log_root()
REMOTE_LOG = os.path.join(LOGS_DIR, "remote.log")
REMOTE_PID = os.path.join(VAR_DIR, "remote.pid")
REMOTE_ACCOUNTS = os.path.join(REMOTE_DATA, "hyperclix", "accounts")
REMOTE_LOCK = threading.Lock()
REMOTE_PROXY_PREFIX = "/control"


def remote_bin(name):
    return os.path.join(REMOTE_DIR, name)


def remote_local_ip():
    """投屏走局域网直连：优先沿用 妙播 的对外地址，其次自动探测。"""
    for key in ("MIKE_MIPLAY_HOST", "TRIM_HOST_IP", "HOST_IP"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("223.5.5.5", 80))
            return probe.getsockname()[0]
    except OSError:
        return ""


def _remote_port_open(timeout=0.4):
    try:
        with socket.create_connection(("127.0.0.1", REMOTE_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _remote_pid():
    try:
        with open(REMOTE_PID, "r", encoding="utf-8") as f:
            return int((f.read() or "").strip() or 0)
    except (OSError, ValueError):
        return 0


def _remote_pid_alive():
    pid = _remote_pid()
    if pid <= 0:
        return False
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            cmdline = f.read().decode("utf-8", "replace")
    except OSError:
        return False
    return "hyperclix" in cmdline


def _remote_accounts():
    try:
        return sorted(n for n in os.listdir(REMOTE_ACCOUNTS)
                      if not n.startswith(".") and os.path.isdir(os.path.join(REMOTE_ACCOUNTS, n)))
    except OSError:
        return []


def remote_status():
    return {
        "available": os.path.isfile(remote_bin("hyperclixd")) and os.path.isfile(remote_bin("hyperclix-web")),
        "running": _remote_port_open(),
        "port": REMOTE_PORT,
        "ip": remote_local_ip(),
        "accounts": _remote_accounts(),
    }


def _remote_stop_locked():
    pid = _remote_pid()
    if pid > 0:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pid, sig)
            except OSError:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
            for _ in range(16):
                if not _remote_port_open():
                    break
                time.sleep(0.25)
            if not _remote_port_open():
                break
    try:
        os.unlink(REMOTE_PID)
    except OSError:
        pass


def remote_stop():
    with REMOTE_LOCK:
        _remote_stop_locked()
    return True, ""


def remote_start():
    """启动设备控制服务（幂等）。dbus-run-session 兜住守护进程与浏览器桥同一条会话总线。"""
    with REMOTE_LOCK:
        if _remote_port_open():
            return True, ""
        if not (os.path.isfile(remote_bin("hyperclixd")) and os.path.isfile(remote_bin("hyperclix-web"))):
            return False, "设备控制运行时缺失：%s" % REMOTE_DIR
        if not _remote_accounts():
            return False, "还没有手机登录态：%s 下没有账号，请先导入" % REMOTE_ACCOUNTS
        if _remote_pid_alive():
            _remote_stop_locked()
        logs = os.path.join(REMOTE_DATA, "logs")
        os.makedirs(logs, exist_ok=True)
        env = dict(os.environ)
        for key in ("http_proxy", "https_proxy", "all_proxy",
                    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            env.pop(key, None)
        env["XDG_DATA_HOME"] = REMOTE_DATA
        env.setdefault("HOME", VAR_DIR)
        script = "\n".join([
            "cd " + shlex.quote(REMOTE_DIR),
            shlex.quote(remote_bin("hyperclixd")) + " --log-dir " + shlex.quote(logs)
            + " >>" + shlex.quote(REMOTE_LOG) + " 2>&1 &",
            "sleep 6",
            "exec " + shlex.quote(remote_bin("hyperclix-web"))
            + " --local-ip " + shlex.quote(remote_local_ip())
            + " --port " + str(REMOTE_PORT)
            # 对手机宣告的设备名跟「设置 → 设备名称」一致，别再用上游硬编码的 fnOS
            + " --name " + shlex.quote(read_device_name())
            # stdout 以前被丢弃，启动行（含设备名）看不到，一并写进日志
            + " >>" + shlex.quote(REMOTE_LOG) + " 2>&1",
        ])
        try:
            proc = subprocess.Popen(["dbus-run-session", "--", "bash", "-c", script], env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            return False, "启动设备控制服务失败：%s" % exc
        try:
            with open(REMOTE_PID, "w", encoding="utf-8") as f:
                f.write(str(proc.pid))
        except OSError:
            pass
        for _ in range(40):
            if _remote_port_open():
                return True, ""
            if proc.poll() is not None:
                break
            time.sleep(0.5)
        return _remote_port_open(), "设备控制服务启动超时（看 %s）" % REMOTE_LOG


def _peer_uid(sock):
    """取连接对端进程的 uid（Linux SO_PEERCRED）；取不到返回 -1。"""
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                struct.calcsize("3i"))
        return struct.unpack("3i", creds)[1]
    except Exception:
        return -1


def _trusted_peer(sock):
    """可信对端：root（fnOS 统一网关）或应用自身进程（如 MCP 服务）。"""
    return _peer_uid(sock) in (0, os.getuid())


def _tunnel_websocket(handler, backend_port, rest, backend_host="127.0.0.1"):
    """把 WebSocket 握手与后续字节原样对接到 backend（HTTP 头已由调用方解析完）。"""
    try:
        backend = socket.create_connection((backend_host, backend_port), timeout=10)
    except OSError:
        try:
            handler.send_error(503, "websocket backend is not running")
        except Exception:
            pass
        return
    handler.close_connection = True
    client = handler.connection
    try:
        lines = ["GET %s HTTP/1.1" % rest]
        for key, value in handler.headers.items():
            if key.lower() == "host":
                continue
            lines.append("%s: %s" % (key, value))
        lines.append("Host: %s:%d" % (backend_host, backend_port))
        backend.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace"))
        backend.settimeout(15)
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = backend.recv(4096)
            if not chunk:
                raise OSError("backend closed during handshake")
            head += chunk
            if len(head) > 65536:
                raise OSError("handshake too large")
        blob, leftover = head.split(b"\r\n\r\n", 1)
        if b" 101 " not in blob.split(b"\r\n", 1)[0]:
            raise OSError("backend refused websocket upgrade")
        client.sendall(blob + b"\r\n\r\n")
        if leftover:
            client.sendall(leftover)
        client.settimeout(None)
        backend.settimeout(None)
        peers = [client, backend]
        while True:
            ready, _, broken = select.select(peers, [], peers, 300)
            if broken or not ready:
                break
            for src in ready:
                data = src.recv(65536)
                if not data:
                    raise OSError("peer closed")
                (backend if src is client else client).sendall(data)
    except Exception:
        pass
    finally:
        try:
            backend.close()
        except Exception:
            pass



def cmd_main_path():
    """fnOS 把 cmd/main 装在 /var/apps/<app>/，appdir 里只有运行资产。"""
    p = os.path.join(APP_DIR, "cmd", "main")
    if os.path.isfile(p):
        return p
    return "/var/apps/mike-hyper/cmd/main"


def default_mixplay_name():
    """默认广播名就是 NAS 设备名（主机名）。"""
    try:
        name = socket.gethostname().split(".")[0].strip()
    except Exception:
        name = ""
    return name or "mike-hyper"


def default_device_name():
    """统一广播名的默认值：NAS 设备名（主机名）。"""
    return default_mixplay_name()


def load_logging_config(uid=None):
    """读取日志配置（等级 + 保留天数），缺省 info / 3 天。

    有 fnOS 用户时读该用户自己的（user-settings/<uid>.json 的 logging），
    没有就回落全局 logging.json（升级兼容）。
    """
    data = {}
    if uid:
        try:
            import user_settings
            over = user_settings.load(uid).get("logging")
            if isinstance(over, dict):
                data = over
        except Exception:
            data = {}
    if not data:
        try:
            with open(LOG_CONFIG_FILE, encoding="utf-8") as f:
                data = json.load(f) or {}
        except Exception:
            data = {}
    level = str(data.get("level") or "info").lower()
    try:
        days = int(data.get("keep_days") or 3)
    except (TypeError, ValueError):
        days = 3
    if level not in LOG_LEVELS:
        level = "info"
    if days not in LOG_KEEP_DAYS:
        days = 3
    return level, days


def save_logging_config(level, days, uid=None):
    level = str(level or "").lower()
    try:
        days = int(days)
    except Exception:
        return False, "保留天数必须是数字"
    if level not in LOG_LEVELS:
        return False, "日志等级只支持 debug / info / error"
    if days not in LOG_KEEP_DAYS:
        return False, "保留天数只支持 1 / 3 / 5 / 7"
    if uid:
        try:
            import user_settings
            data = user_settings.load(uid)
            data["logging"] = {"level": level, "keep_days": days}
            if not user_settings.save(uid, data):
                return False, "写入用户设置失败"
        except Exception as e:
            return False, "写入用户设置失败：%s" % e
    else:
        try:
            os.makedirs(VAR_DIR, exist_ok=True)
            tmp = LOG_CONFIG_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"level": level, "keep_days": days}, f, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, LOG_CONFIG_FILE)
        except Exception as e:
            return False, "写入日志配置失败：%s" % e
    LOG_STATE["level"], LOG_STATE["keep_days"] = level, days
    app_log(level, "日志配置已更新：level=%s keep_days=%d" % (level, days))
    prune_logs(force=True)
    return True, "日志配置已保存"


def _trim_log(path, keep_bytes, trigger_bytes=None):
    """把超大日志原地截断成「末尾 keep_bytes」，返回释放的字节数。

    常驻子服务是 `nohup ... >> log` 追加写，rename 轮转会留下「旧文件继续长、
    新文件永远空」的坑；原地截断保持 inode 不变，追加写会自动落到新末尾。
    """
    trigger = trigger_bytes or keep_bytes
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0
    if size <= trigger:
        return 0
    try:
        with open(path, "r+b") as f:
            f.seek(max(0, size - keep_bytes))
            tail = f.read()
            f.seek(0)
            f.write(tail)
            f.truncate()
    except OSError:
        return 0
    return size - len(tail)


VAR_LOG_LIMITS = (
    ("mixplay-core.log", 8 * 1024 * 1024),
    ("mixplay.log", 2 * 1024 * 1024),
    ("hc.log", 4 * 1024 * 1024),
    ("lyra-mdns.log", 2 * 1024 * 1024),
    ("lyra-kcp.log", 2 * 1024 * 1024),
    ("lyra-link.log", 1024 * 1024),
    ("link.log", 1024 * 1024),
    ("remote.log", 1024 * 1024),
)


def ensure_logs_dir():
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
    except OSError:
        pass


def trim_var_logs():
    """按大小截断 $VAR 下的常驻日志（含副账号子服务日志），返回释放字节数。"""
    freed = 0
    for name, limit in VAR_LOG_LIMITS:
        freed += _trim_log(os.path.join(LOGS_DIR, name), limit // 4, limit)
    # 事件流（只诊断用）：以前无限增长，按 16MB 触发、留末尾 4MB
    for name in ("lyra-kcp-events.jsonl", "rpc-capture.jsonl"):
        freed += _trim_log(os.path.join(LOGS_DIR, name), 4 * 1024 * 1024, 16 * 1024 * 1024)
    for pattern, limit in ((os.path.join(VAR_DIR, "accounts", "*", "kcp.log"), 4 * 1024 * 1024),
                           (os.path.join(VAR_DIR, "accounts", "*", "mdns.log"), 2 * 1024 * 1024),
                           (os.path.join(VAR_DIR, "music", "*.log"), 2 * 1024 * 1024),
                           (os.path.join(VAR_DIR, "lyra-samba", "smbd.log"), 2 * 1024 * 1024)):
        for path in glob.glob(pattern):
            freed += _trim_log(path, limit // 4, limit)
    # LOG_DIR 下的 lyra-kcp.log / lyra-smb.log 由子服务直接追加，同样按体积截断
    for path in glob.glob(os.path.join(LOG_DIR, "*.log")):
        if os.path.basename(path) == "app.log":
            continue
        freed += _trim_log(path, 512 * 1024, 2 * 1024 * 1024)
    return freed


def app_log(level, message):
    """按配置等级写 app.log（低于当前等级的不写）。"""
    if _LOG_RANK.get(level, 20) < _LOG_RANK.get(LOG_STATE.get("level", "info"), 20):
        return
    try:
        line = "[%s] [%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), level.upper(), message)
        os.makedirs(LOG_DIR, exist_ok=True)
        target = os.path.join(LOG_DIR, "app.log")
        _trim_log(target, 2 * 1024 * 1024, 8 * 1024 * 1024)
        with open(target, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


_DIAG_LOCK = threading.Lock()
_SECRET_QUERY_RE = re.compile(
    r"(?i)\b(token|access_token|auth|authorization|password|passwd|secret|key)=([^&\s]+)")


def _redact_text(value):
    """日志里不落 token/密码等查询值。"""
    try:
        return _SECRET_QUERY_RE.sub(lambda m: m.group(1) + "=[REDACTED]", str(value or ""))
    except Exception:
        return ""


def _diag_url(raw):
    """返回 (path, query_keys, has_token)，只保留参数名，不保留参数值。"""
    try:
        parts = urllib.parse.urlsplit(str(raw or ""))
        keys = sorted({str(k) for k, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)})
        has_token = any(k.lower() in {"token", "access_token", "auth", "authorization", "key"} for k in keys)
        return parts.path or "/", keys, has_token
    except Exception:
        return str(raw or "").split("?", 1)[0] or "/", [], False


def web_diag_log(kind, **fields):
    """写 web-diag.log（JSONL）。用于排查「页面空白但后端没收到 API」。

    只记录路径/参数名/身份/状态码/耗时，不记录 token、密码或完整查询串。
    文件由 trim_var_logs 统一按 2MB 截断。
    """
    try:
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": str(kind)}
        for key, value in fields.items():
            if value is None:
                continue
            if isinstance(value, str):
                rec[key] = _redact_text(value)[:800]
            else:
                rec[key] = value
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
        os.makedirs(LOG_DIR, exist_ok=True)
        target = os.path.join(LOG_DIR, "web-diag.log")
        with _DIAG_LOCK:
            _trim_log(target, 512 * 1024, 2 * 1024 * 1024)
            with open(target, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def prune_logs(force=False):
    """按大小截断常驻日志 + 按保留天数清理历史日志（app.log 按日期改名归档）。"""
    # 体积截断很便宜（十几条 stat），每次都做，避免 6 小时窗口里把盘吃满
    try:
        trim_var_logs()
    except Exception:
        pass
    now = time.time()
    if not force and now - LOG_STATE.get("checked", 0) < 6 * 3600:
        return
    LOG_STATE["checked"] = now
    level, days = LOG_STATE.get("level", "info"), int(LOG_STATE.get("keep_days", 3))
    today = time.strftime("%Y-%m-%d")
    try:
        src = os.path.join(LOG_DIR, "app.log")
        if os.path.isfile(src) and time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(src))) != today:
            os.replace(src, os.path.join(LOG_DIR, "app-%s.log" % time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(src)))))
    except Exception:
        pass
    cutoff = now - days * 86400
    try:
        for name in os.listdir(LOG_DIR):
            if not (name.startswith("app-") or name.startswith("lyra-")):
                continue
            if not (name.endswith(".log") or ".log." in name):
                continue
            path = os.path.join(LOG_DIR, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.unlink(path)
            except OSError:
                continue
    except OSError:
        pass


def _relink_projection(uid=None):
    """授权变更后重新投影软链到设备目录（非阻塞，失败静默）。

    带 uid：按该 fnOS 用户自己的备份根与授权目录投影（各用户各自的 device 目录）；
    不带：沿用旧行为（lyra-storage.json 的 localRoot + 进程环境里的授权列表）。
    """
    try:
        backup_info.relink_projection(str(uid or ""))
    except Exception:
        pass


def read_device_name():
    """统一广播名：mike-hyper 侧 device-name 为准，未设置时回退设备名。"""
    try:
        with open(DEVICE_NAME_FILE, "r", encoding="utf-8") as f:
            n = f.read().strip()
        if n:
            return n
    except Exception:
        pass
    return default_device_name()


CLOUD_HEARTBEAT_LOG = os.path.join(LOGS_DIR, "cloud-heartbeat.log")
CLOUD_HEARTBEAT_SEC = max(30, int(os.environ.get("MH_HEARTBEAT_SEC") or 90))
CLOUD_HEARTBEAT_STATE = {"ok": None, "at": 0, "fails": 0, "skipped": ""}


def local_ipv4():
    """本机局域网 IPv4；优先默认路由，避免虚拟网/隧道抢走 192.168.5.1。"""
    for target in (("8.8.8.8", 80), ("192.168.5.1", 53)):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(target)
                return s.getsockname()[0]
            finally:
                s.close()
        except OSError:
            continue
    return ""


def _advertise_settings():
    """可选的对外发布覆盖（用于同网段代理/多网段场景）。"""
    try:
        settings = load_lyra_settings().get("settings") or {}
    except Exception:
        settings = {}
    host = str(settings.get("advertiseHost") or "").strip()
    port = settings.get("advertiseKcpPort")
    if type(port) is not int or not 1024 <= port <= 65535:
        port = None
    return host, port


def _heartbeat_session():
    return os.path.join(VAR_DIR, "hc-data/hyperconnect-continuity/session.json")


def account_kcp_port(account, index):
    """副账号 KCP 端口：优先用登记时分配的 kcpPort，否则按序号 KCP_PORT+index。"""
    try:
        port = int(account.get("kcpPort") or 0)
    except (TypeError, ValueError):
        port = 0
    if 1024 < port < 65536:
        return port
    base = int(os.environ.get("LYRA_KCP_PORT") or 49520)
    used = _reserved_kcp_ports()
    cand = base + index
    while cand in used:
        cand += 1
    return cand


def account_identity_dir(key):
    """副账号独立 identity（含自己的 account-uid.json）。

    2026-12-30 P0：缺失时**绝不回退主 identity**。以前这里回退主 identity，
    供给失败（identity 没生成）的副账号会被心跳用主账号证书 + 副账号端口
    publish 到云端，既破坏主账号记录，也让手机连到错误身份。
    """
    path = os.path.join(VAR_DIR, "accounts", str(key or "")[:8], "identity")
    if os.path.isfile(os.path.join(path, "account-uid.json")):
        return path
    return ""


def _publish_subprocess(session_path, identity, name, host, port):
    """用带 requests 的系统 python 起子进程发布（console 自带的运行时没有 requests）。

    返回 (ok, 摘要)。凭证只走子进程内存，不进日志。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    # 不带 --full：与主账号 publish 用同一套 13 字段最小帧。
    # 实测扩展字段（account_id/origin_account_id/lyra_switch）会让文件管理器不列出设备。
    cmd = ["/usr/bin/python3", os.path.join(here, "miconnect_publish.py"),
           "--session", session_path, "--identity", identity,
           "--name", name, "--kcp-port", str(port)]
    if host:
        cmd += ["--host", host]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)
    lines = [x for x in (r.stdout or "").strip().splitlines() if x.strip()]
    if lines:
        brief = lines[-1][:160]
    else:
        err = [x for x in (r.stderr or "").strip().splitlines() if x.strip()]
        brief = err[-1][:160] if err else "rc=%d" % r.returncode
    return r.returncode == 0, brief


def _append_heartbeat_log(ok, accounts, detail):
    """写一行心跳日志（统一入口）。所有心跳路径都必须留痕——
    2026-12-30：异常分支和 session 缺失分支过去都静默返回，
    导致心跳停了 1 小时 16 分无人知晓。"""
    line = "%s %s accounts=%d %s\n" % (
        time.strftime("%F %T"), "OK" if ok else "FAIL", accounts, detail)
    try:
        with open(CLOUD_HEARTBEAT_LOG, "a", encoding="utf-8") as f:
            f.write(line)
        try:
            with open(CLOUD_HEARTBEAT_LOG, encoding="utf-8") as f:
                lines = f.readlines()[-200:]
            with open(CLOUD_HEARTBEAT_LOG, "w", encoding="utf-8") as f:
                f.writelines(lines)
        except OSError:
            pass
    except OSError:
        pass


def cloud_heartbeat_once():
    """发一次云端在线心跳（= 重新 publish 设备记录），结果写 cloud-heartbeat.log。"""
    if not os.path.isfile(_heartbeat_session()):
        CLOUD_HEARTBEAT_STATE.update({"skipped": "未登录小米账号", "ok": None})
        _append_heartbeat_log(False, 0, "跳过：未登录小米账号（session.json 不存在）")
        return False
    out = cloud_registration("publish")
    ok = bool(out.get("ok"))
    detail = str(out.get("error") or out.get("message") or "published")[:160]
    # 多账号同时在线：同一 DID 用各账号留档 session 各 publish 一次。
    # 每个账号用自己的 identity（account_uid 不同）和自己的 KCP 端口，
    # 否则云端记录里的 account_id/端口是错的，手机侧看不到对应账号的存储。
    pub_accounts = 1
    fails = []
    try:
        cur = os.path.realpath(_heartbeat_session())
        cur_uid = str(json.load(open(cur, encoding="utf-8")).get("userId") or "")
        name = (load_lyra_settings().get("settings") or {}).get("displayName") or default_device_name()
        host = _advertise_settings()[0] or local_ipv4()
        idx = 0
        for acc in load_backup_accounts():
            key = str(acc.get("accountKey") or "")
            entry = os.path.join(ACCOUNT_SESSIONS_DIR, key, "session.json")
            # 只有「同时在线」的账号才有监听进程；给没监听的账号发记录会让手机
            # 连到一个没人监听的 kcp_port，表现为一直转圈连不上。
            if not key or not os.path.isfile(entry) or not acc.get("multiEnabled"):
                continue
            # 2026-12-30 P0：发布前必须校验独立 identity 与会话完整。
            # 以前 identity 缺失会回退主 identity，用主证书 + 副端口发云端记录。
            ident = account_identity_dir(key)
            iok, iwhy = (_identity_health(ident, str(acc.get("uid") or ""))
                         if ident else (False, "缺少独立 identity"))
            if not iok:
                ok = False
                fails.append("尾号%s:%s" % (acc.get("uidLast4") or "????", iwhy[:70]))
                continue
            try:
                sess = json.loads(open(entry, encoding="utf-8").read())
            except (OSError, ValueError):
                sess = None
            if not _session_ready(sess):
                ok = False
                fails.append("尾号%s:会话不完整，跳过发布" % (acc.get("uidLast4") or "????"))
                continue
            sub = account_subservice(key)
            if not (sub.get("kcp") and sub.get("mdns")):
                ok = False
                fails.append("尾号%s:子服务未存活，跳过发布" % (acc.get("uidLast4") or "????"))
                continue
            idx += 1
            if os.path.realpath(entry) == cur or str(acc.get("uid") or "") == cur_uid:
                continue
            good, brief = _publish_subprocess(
                entry, account_identity_dir(key), name, host, account_kcp_port(acc, idx))
            pub_accounts += 1
            if not good:
                ok = False
                fails.append("尾号%s:%s" % (acc.get("uidLast4") or "????", brief[:80]))
    except Exception as e:
        fails.append("%s: %s" % (type(e).__name__, e))
    if fails:
        detail = (detail + " | " + "; ".join(fails))[:400]
    line = "%s %s accounts=%d %s\n" % (time.strftime("%F %T"), "OK" if ok else "FAIL",
                                        pub_accounts, detail)
    try:
        with open(CLOUD_HEARTBEAT_LOG, "a", encoding="utf-8") as f:
            f.write(line)
        # 只留最近 200 行，避免无限增长
        try:
            with open(CLOUD_HEARTBEAT_LOG, encoding="utf-8") as f:
                lines = f.readlines()[-200:]
            with open(CLOUD_HEARTBEAT_LOG, "w", encoding="utf-8") as f:
                f.writelines(lines)
        except OSError:
            pass
    except OSError:
        pass
    CLOUD_HEARTBEAT_STATE.update({"ok": ok, "at": int(time.time()),
                                  "fails": 0 if ok else CLOUD_HEARTBEAT_STATE.get("fails", 0) + 1})
    return ok


def cloud_heartbeat_status():
    out = dict(CLOUD_HEARTBEAT_STATE)
    out["interval_sec"] = CLOUD_HEARTBEAT_SEC
    try:
        with open(CLOUD_HEARTBEAT_LOG, encoding="utf-8") as f:
            out["last_line"] = f.readlines()[-1].strip() if True else ""
    except OSError:
        out["last_line"] = ""
    return out


def _cloud_account_paths(account_key=""):
    """按账号取云端调用要用的 (session, identity, is_main)。

    每个账号在 backup-accounts/<accountKey>/session.json 有自己的会话；
    identity 目录：主账号是 lyra-identity，副账号是 accounts/<accountKey 前 8 位>/identity。
    同一台设备在两个账号的云端目录里各有一条 deviceType=20 记录，所以查询/注销
    都必须带上账号，否则永远只动到主账号那一份。
    """
    main_key = ""
    try:
        with open(os.path.join(VAR_DIR, "lyra-storage.json"), encoding="utf-8") as f:
            main_key = str(json.load(f).get("accountKey") or "")
    except Exception:
        pass
    if not account_key or account_key == main_key:
        return (os.path.join(VAR_DIR, "hc-data/hyperconnect-continuity/session.json"),
                os.path.join(VAR_DIR, "lyra-identity"), True)
    if not re.fullmatch(r"[0-9a-f]{16,64}", account_key):
        raise ValueError("账号标识不合法")
    return (os.path.join(VAR_DIR, "backup-accounts", account_key, "session.json"),
            os.path.join(VAR_DIR, "accounts", account_key[:8], "identity"), False)


def _scoped_cloud_key(uid, account_key, owner):
    """云端登记按账号隔离：**所有人都只能用自己绑定的那个小米账号**（2026-12-27 口径）。

    管理员也不例外 —— 管理员身份管的是系统/应用设置，不是别人的设备与云端登记。
    参数 owner / account_key 保留只为兼容旧调用（不再有「指定任意账号」的例外）。
    """
    row = users_map.get(str(uid or "")) or {}
    xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
    key = str(xi.get("accountKey") or "")
    if not key:
        return "", "你还没有绑定自己的小米账号"
    return key, ""


def _cloud_account_kcp_port(account_key=""):
    """副账号自己的 KCP 端口（同时在线实例的），主账号用环境变量里的那个。"""
    for x in load_backup_accounts():
        if str(x.get("accountKey") or "") == account_key:
            port = x.get("kcpPort")
            if isinstance(port, int) and 1024 <= port <= 65535:
                return port
    return None


def cloud_registration(action, account_key="", did=""):
    """云端注册管理：status 查询 / list 列设备 / publish 重新登记 / retire 注销。

    account_key 为空或等于主账号时走主账号会话；指定副账号时用该账号自己的
    session 与 identity，于是四个动作都只作用于这个账号的云端目录。
    子进程执行，凭证不进日志。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        session, identity, is_main = _cloud_account_paths(account_key)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    if not os.path.isfile(session):
        return {"ok": False, "error": "该账号没有云端会话（需先登录一次）"}
    if not os.path.isdir(identity):
        return {"ok": False, "error": "该账号缺少 identity 目录"}
    if action == "list":
        cmd = ["/usr/bin/python3", os.path.join(here, "miconnect_retire.py"),
               "--session", session, "--identity", identity, "--list"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except Exception as e:
            return {"ok": False, "error": str(e)[:160]}
        try:
            payload = json.loads((r.stdout or "").strip().splitlines()[-1])
        except Exception:
            return {"ok": False, "error": "解析云端目录失败"}
        payload["ok"] = r.returncode == 0
        return payload
    if action == "publish":
        port = os.environ.get("LYRA_KCP_PORT", "49520")
        if not is_main:
            own = _cloud_account_kcp_port(account_key)
            if own:
                port = str(own)
        try:
            adv_host, adv_port = _advertise_settings()
        except Exception:
            adv_host, adv_port = "", 0
        if is_main and adv_port:
            port = str(adv_port)
        cmd = ["/usr/bin/python3", os.path.join(here, "miconnect_publish.py"),
               "--session", session, "--identity", identity, "--kcp-port", port]
        try:
            name = (load_lyra_settings().get("settings") or {}).get("displayName") or default_device_name()
            cmd += ["--name", str(name)]
            ip = adv_host or local_ipv4()
            if ip:
                cmd += ["--host", ip]
        except Exception:
            pass
    else:
        tool = os.path.join(here, "miconnect_retire.py")
        if not os.path.isfile(tool):
            return {"ok": False, "error": "缺少 miconnect_retire.py"}
        cmd = ["/usr/bin/python3", tool, "--session", session, "--identity", identity]
        if action == "status":
            cmd.append("--status")
        elif did:
            # 按 did 注销云端目录里的某一台（其它设备登记的记录），不动本机
            cmd += ["--did", str(did)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except Exception as e:
        return {"ok": False, "error": str(e)[:160]}
    out = (r.stdout or "").strip().splitlines()
    payload = {}
    for line in reversed(out):
        try:
            payload = json.loads(line)
            break
        except Exception:
            continue
    if r.returncode != 0:
        err = (r.stderr or "").strip().splitlines()
        return {"ok": False, "error": (err[-1][:160] if err else "调用失败")}
    payload["ok"] = True
    return payload


def load_lyra_settings():
    """读 lyra-settings.json（DFS 运行时也读这份：广播名、删除方式）。"""
    try:
        with open(os.path.join(VAR_DIR, "lyra-settings.json"), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_lyra_setting(key, value):
    """只改一个键，其余键原样保留（displayName / deleteMode 互不覆盖）。"""
    data = load_lyra_settings()
    settings = data.get("settings")
    if not isinstance(settings, dict):
        settings = {}
    settings[key] = value
    data["settings"] = settings
    path = os.path.join(VAR_DIR, "lyra-settings.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


MAX_BROADCAST_TARGETS = 32


def normalize_broadcast_targets(values, label="广播目标"):
    """定向发现目标：最多 32 个有效 IPv4（不含回环/链路本地/组播/保留），去重。

    与 mdns_advertiser.py / discovery_targets.py 的校验口径保持一致。
    """
    if values is None:
        return [], ""
    if not isinstance(values, list):
        return None, "目标列表格式不对"
    if len(values) > MAX_BROADCAST_TARGETS:
        return None, "定向发现最多添加 %d 个目标 IP" % MAX_BROADCAST_TARGETS
    out = []
    for i, v in enumerate(values):
        s = v.strip() if isinstance(v, str) else ""
        try:
            a = ipaddress.IPv4Address(s)
        except (ipaddress.AddressValueError, TypeError):
            return None, ("第 %d 个%s应为有效 IPv4 地址，不支持回环、链路本地、"
                          "组播或保留地址" % (i + 1, label))
        first = int(a) >> 24
        if not (0 < first < 224) or a.is_loopback or a.is_link_local:
            return None, ("第 %d 个%s应为有效 IPv4 地址，不支持回环、链路本地、"
                          "组播或保留地址" % (i + 1, label))
        s = str(a)
        if s not in out:
            out.append(s)
    return out, ""


def load_broadcast_targets():
    settings = load_lyra_settings().get("settings")
    if not isinstance(settings, dict):
        return []
    raw = settings.get("broadcastTargets")
    if not isinstance(raw, list):
        return []
    return [str(x) for x in raw if isinstance(x, str)]


def load_targeted_discovery():
    """定向发现开关；旧配置没有该键时默认开启，保持升级前行为。"""
    settings = load_lyra_settings().get("settings")
    if not isinstance(settings, dict):
        return True
    raw = settings.get("targetedDiscovery")
    return True if raw is None else raw is True


def load_assist_broadcast():
    """协助广播开关：只有显式开启才允许探测/中继其他 NAS 的公告。"""
    settings = load_lyra_settings().get("settings")
    return bool(isinstance(settings, dict) and settings.get("assistBroadcast") is True)


def load_assist_targets():
    """NAS 协助对端列表；旧配置没有 assistTargets 时回退到旧的共用列表。"""
    settings = load_lyra_settings().get("settings")
    if not isinstance(settings, dict):
        return []
    raw = settings.get("assistTargets")
    if raw is None:
        raw = settings.get("broadcastTargets")
    if not isinstance(raw, list):
        return []
    return [str(x) for x in raw if isinstance(x, str)]


PROXY_SETTING_KEYS = ("proxyTargetHost", "proxyListenKcpPort", "proxyTargetKcpPort",
                      "proxyListenSmbPort", "proxyTargetSmbPort", "proxyDataPort",
                      "proxyDataPortRange", "advertiseHost", "advertiseKcpPort",
                      "assistReachPort")


def load_proxy_settings():
    """读取同网段代理/对外发布覆盖设置（lyra-settings.json 的 settings 段）。"""
    settings = load_lyra_settings().get("settings")
    if not isinstance(settings, dict):
        return {}
    return {k: settings.get(k) for k in PROXY_SETTING_KEYS if settings.get(k) is not None}


def normalize_proxy_settings(data):
    """校验代理/对外发布设置，返回 (updates, err)；值为 None 表示清除该键。"""
    if not isinstance(data, dict):
        return None, "参数必须是对象"
    updates = {}
    for name in ("proxyTargetHost", "advertiseHost"):
        if name not in data:
            continue
        v = data.get(name)
        s = str(v).strip() if v is not None else ""
        if not s:
            updates[name] = None
            continue
        try:
            ipaddress.ip_address(s)
        except ValueError:
            return None, "%s 必须是合法 IP 地址" % name
        updates[name] = s
    for name, lo, hi in (("proxyListenKcpPort", 1024, 65535),
                         ("proxyTargetKcpPort", 1024, 65535),
                         ("proxyListenSmbPort", 1024, 65535),
                         ("proxyTargetSmbPort", 1024, 65535),
                         ("proxyDataPort", 1024, 65535),
                         ("advertiseKcpPort", 1024, 65535),
                         ("assistReachPort", 1, 65535),
                         ("proxyDataPortRange", 1, 64)):
        if name not in data:
            continue
        v = data.get(name)
        if v is None or (isinstance(v, str) and not v.strip()):
            updates[name] = None
            continue
        if isinstance(v, bool):
            return None, "%s 必须是整数" % name
        try:
            iv = int(v)
        except (TypeError, ValueError):
            return None, "%s 必须是整数" % name
        if not lo <= iv <= hi:
            return None, "%s 超出范围（%d-%d）" % (name, lo, hi)
        updates[name] = iv
    return updates, ""


def save_lyra_settings(updates):
    """批量改 lyra-settings.json 的 settings 段；值为 None 表示删除该键。"""
    data = load_lyra_settings()
    settings = data.get("settings")
    if not isinstance(settings, dict):
        settings = {}
    for key, value in updates.items():
        if value is None:
            settings.pop(key, None)
        else:
            settings[key] = value
    data["settings"] = settings
    path = os.path.join(VAR_DIR, "lyra-settings.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def delete_mode(uid=None):
    """该 fnOS 用户的删除方式；没设过就回落全局旧值（升级兼容）。"""
    value = ""
    if uid:
        try:
            import user_settings
            value = str((user_settings.load(uid) or {}).get("deleteMode") or "")
        except Exception:
            value = ""
    if not value:
        value = str((load_lyra_settings().get("settings") or {}).get("deleteMode") or "")
    value = value.strip().lower()
    return value if value in DELETE_MODES else "system"


def save_delete_mode(mode, uid=None):
    mode = str(mode or "").strip().lower()
    if mode not in DELETE_MODES:
        return False, "删除方式只能是 system（系统回收站）或 direct（直接删除）"
    if uid:
        try:
            import user_settings
            data = user_settings.load(uid)
            data["deleteMode"] = mode
            if not user_settings.save(uid, data):
                return False, "写入用户设置失败"
        except Exception as e:
            return False, str(e)
    else:
        try:
            save_lyra_setting("deleteMode", mode)
        except Exception as e:
            return False, str(e)
    return True, "删除方式已保存：" + DELETE_MODE_LABELS[mode]


def _sync_lyra_settings_name(name):
    """把广播名同步到 DFS 运行时读取的 settings 文件（文件共享侧与妙播同名）。"""
    try:
        save_lyra_setting("displayName", name)
    except Exception:
        pass


def _sync_account_display_name(name):
    """把广播名同步到每个副账号自己的 settings 文件。

    副账号的 KCP 用 accounts/<key8>/lyra-settings.json 作为 --settings-file，
    storage_brand.storage_name() 读的就是这里；而账号服务只在启动时继承一次，
    主账号改名不写这里的话副账号会一直用旧名（或回落到 storage_brand 的常量
    「飞牛NAS」）。这里逐账号原地改 displayName，端口等其他键原样保留。
    """
    root = os.path.join(VAR_DIR, "accounts")
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return 0
    done = 0
    for entry in entries:
        path = os.path.join(root, entry, "lyra-settings.json")
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        settings = data.get("settings")
        if not isinstance(settings, dict):
            settings = {}
        if settings.get("displayName") == name:
            continue
        settings["displayName"] = name
        data["settings"] = settings
        try:
            tmp = "%s.tmp.%d" % (path, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            done += 1
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return done


def save_device_name(name):
    """保存统一广播名：先落 device-name，再同步到妙播 local_speaker.airplay_name。

    文件共享侧的广播名与本机同一份：同步写 lyra-settings.json（DFS 运行时的
    --settings-file），使妙播与文件共享在手机上显示同一个名字。
    """
    n = str(name or "").strip()
    if not n or len(n) > 48 or any(c in n for c in "\r\n\t"):
        return False, "名称需为 1–48 字符且不能含换行/制表符"
    try:
        os.makedirs(VAR_DIR, exist_ok=True)
        tmp = "%s.tmp.%d" % (DEVICE_NAME_FILE, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(n + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, DEVICE_NAME_FILE)
    except Exception as e:
        err = "写入 %s 失败：%s" % (DEVICE_NAME_FILE, e)
        write_user_error(err)
        return False, err
    _sync_lyra_settings_name(n)
    _sync_account_display_name(n)
    return save_miplay_name(n)


def ensure_device_name():
    """首次运行时把设备名写进 device-name，保证两处读同一个值。"""
    try:
        if os.path.isfile(DEVICE_NAME_FILE):
            return
        save_device_name(default_device_name())
    except Exception:
        pass


WEB_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
MAX_FRAME = 16 * 1024 * 1024
RECEIVE_DIR_SETTING = "/api/settings/receive-dir"
ACCOUNT_SCOPE_SETTING = "/api/settings/account-scope"
BACKUP_ROOT_SETTING = "/api/settings/backup-root"
FS_BROADCAST_SETTING = "/api/settings/fs-broadcast"
REMOTE_ENABLED_SETTING = "/api/settings/remote-enabled"
CLOUD_REG_SETTING = "/api/cloud-registration"
LOGGING_SETTING = "/api/settings/logging"
DELETE_MODE_SETTING = "/api/settings/delete-mode"
BROADCAST_TARGETS_SETTING = "/api/settings/broadcast-targets"
LYRA_PROXY_SETTING = "/api/settings/proxy"
DELETE_MODES = ("system", "direct")
DELETE_MODE_LABELS = {"system": "放到系统回收站", "direct": "直接删除"}
LOG_DIR = os.environ.get("LOG_DIR") or paths.share_log_root()
LOG_CONFIG_FILE = os.path.join(VAR_DIR, "logging.json")
LOG_LEVELS = ("debug", "info", "error")
LOG_KEEP_DAYS = (1, 3, 5, 7)
_LOG_RANK = {"debug": 10, "info": 20, "error": 40}
LOG_STATE = {"level": "info", "keep_days": 3, "checked": 0.0}
AUDIO_DEVICE_RE = re.compile(r"^(?:default|null|(?:hw|plughw|plug|dmix|dsnoop):[A-Za-z0-9_.,=/\-]+)$")


class HCClient:
    """HyperConnect headless 控制通道：长连接 + id 复用 + 事件缓存。"""

    def __init__(self):
        self.sock = None
        self.lock = threading.RLock()
        self.pending = {}
        self.next_id = 1
        self.devices_cache = []
        self.transfer_cache = {"running": False, "status": "idle", "progress": 0}
        self.last_error = ""
        self.reader = None
        self._stop = threading.Event()

    def _connect(self):
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect(HC_SOCKET)
            s.settimeout(None)
            self.sock = s
            self.last_error = ""
            self.reader = threading.Thread(target=self._read_loop, daemon=True)
            self.reader.start()
            # headless 首次连接后配置：接收目录精确指向用户配置目录 + 开启发现
            # 必须在读线程启动后再发 RPC，否则响应无人消费会超时。
            try:
                self._raw_call("interconnect.acceptPrivacyConsent", {}, timeout=5)
                if RECEIVE_DIR:
                    self._raw_call("interconnect.setFeatureSetting", {
                        "key": "fileTransferSaveDirectory", "value": RECEIVE_DIR}, timeout=5)
            except Exception as e:
                self.last_error = "初始化 HC 设置失败: %s" % e
            return True
        except Exception as e:
            self.last_error = "连接 HC socket 失败: %s" % e
            self.sock = None
            return False

    def _restart_hc(self):
        """headless accept 一次性；控制连接断开必须重启 HC 才能再连。"""
        main = cmd_main_path()
        try:
            subprocess.run([main, "hc-restart"], timeout=20,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            self.last_error = "重启 HC 失败: %s" % e
        for _ in range(20):
            if os.path.exists(HC_SOCKET):
                return True
            time.sleep(0.5)
        return False

    def ensure(self):
        with self.lock:
            if self.sock is not None:
                return True
            if os.path.exists(HC_SOCKET) and self._connect():
                return True
            if self._restart_hc() and self._connect():
                return True
            return False

    @staticmethod
    def _send_frame(s, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        s.sendall(struct.pack(">I", len(body)) + body)

    def _raw_call(self, method, params, timeout=8):
        s = self.sock
        if s is None:
            raise RuntimeError("HC 控制连接不可用")
        call_id = self.next_id
        self.next_id += 1
        q = queue.Queue(maxsize=1)
        self.pending[call_id] = q
        try:
            self._send_frame(s, {"jsonrpc": "2.0", "id": call_id,
                                 "method": method, "params": params})
            try:
                resp = q.get(timeout=timeout)
            except queue.Empty:
                raise TimeoutError("HC RPC 超时: %s" % method)
            if "error" in resp:
                raise RuntimeError(str(resp["error"]))
            return resp.get("result", {})
        finally:
            self.pending.pop(call_id, None)

    def call(self, method, params=None, timeout=8):
        with self.lock:
            if not self.ensure():
                return {"_error": self.last_error or "HC 不可用", "devices": [], "running": False}
            try:
                return self._raw_call(method, params or {}, timeout=timeout)
            except (OSError, BrokenPipeError, ConnectionResetError) as e:
                self.last_error = str(e)
                self.sock = None
                if self._restart_hc() and self._connect():
                    try:
                        return self._raw_call(method, params or {}, timeout=timeout)
                    except Exception as e2:
                        return {"_error": str(e2)}
                return {"_error": self.last_error}
            except Exception as e:
                return {"_error": str(e)}

    def _read_loop(self):
        s = self.sock
        try:
            while not self._stop.is_set() and s is self.sock:
                header = self._recv_exact(s, 4)
                if not header:
                    break
                length = struct.unpack(">I", header)[0]
                if length == 0 or length > MAX_FRAME:
                    break
                body = self._recv_exact(s, length)
                if not body:
                    break
                msg = json.loads(body.decode("utf-8"))
                if "id" in msg and ("result" in msg or "error" in msg):
                    q = self.pending.get(msg["id"])
                    if q is not None:
                        try:
                            q.put_nowait(msg)
                        except queue.Full:
                            pass
                elif msg.get("method") == "interconnect.deviceListChanged":
                    self.devices_cache = msg.get("params", {}).get("devices", [])
                elif "transfer" in msg.get("method", ""):
                    p = msg.get("params", {})
                    self.transfer_cache.update({k: p[k] for k in
                                                ("running", "status", "progress", "operationId") if k in p})
        except Exception as e:
            self.last_error = "HC 读取线程: %s" % e
        finally:
            if s is self.sock:
                self.sock = None

    @staticmethod
    def _recv_exact(s, n):
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = s.recv(n - len(buf))
            except (OSError, TimeoutError):
                return b""
            if not chunk:
                return b""
            buf.extend(chunk)
        return bytes(buf)


HC = HCClient()
START_TIME = time.time()


_HUMAN_CACHE = {"t": 0.0, "v": None}


def _human_account_uids():
    """真人 fnOS 账号：主组是 Users 的那些。

    应用自建的服务账号（例如云微的 wechat-selkies）有自己的同名主组，
    它们不该出现在「用户管理」里（也绑不了小米账号）。
    读不到 /etc/passwd 时返回 None 表示不过滤。
    """
    now = time.time()
    if _HUMAN_CACHE["v"] is not None and now - _HUMAN_CACHE["t"] < 60:
        return _HUMAN_CACHE["v"]
    try:
        users_gid = None
        with open("/etc/group", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split(":")
                if len(parts) >= 3 and parts[0] == "Users" and parts[2].isdigit():
                    users_gid = int(parts[2])
                    break
        out = set()
        with open("/etc/passwd", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split(":")
                if len(parts) < 7 or not parts[2].isdigit():
                    continue
                n = int(parts[2])
                if n < 1000 or n >= 60000:
                    continue
                if users_gid is not None and parts[3].isdigit() and int(parts[3]) != users_gid:
                    continue          # 应用服务账号：主组不是 Users
                out.add(parts[2])
        _HUMAN_CACHE["t"] = now
        _HUMAN_CACHE["v"] = out
        return out
    except Exception:
        _HUMAN_CACHE["t"] = now
        _HUMAN_CACHE["v"] = None
        return None


_LIVE_CACHE = {"t": 0.0, "v": []}


def _backup_live_from_hc():
    """把 HyperConnect 的实时设备列表喂给备份页（HC 的 id 要换算成备份目录的 id）。

    备份页的「已连接」原来只看旧版 lyra 栈写的 connection-status.json，那个文件早就
    不再更新了，于是手机明明连着也显示「未连接」。这里接上 HC 的实时状态。
    结果缓存 3 秒：一次页面加载会查好几遍，HC 挂掉时也不至于每次请求都等 8 秒。
    """
    now_c = time.time()
    if now_c - _LIVE_CACHE["t"] < 3.0:
        return list(_LIVE_CACHE["v"])
    out = []
    try:
        r = HC.call("interconnect.listDevices", {}, timeout=8)
    except Exception:
        return out
    if not isinstance(r, dict) or r.get("_error"):
        return out
    now = int(time.time())
    for d in r.get("devices") or []:
        if not isinstance(d, dict):
            continue
        if not (d.get("online") or str(d.get("connectionState") or "") == "connected"):
            continue
        did = backup_info.hc_id_to_device_id(d.get("id"))
        if not did:
            continue
        out.append({
            "id": did,
            "deviceId": did,
            "name": str(d.get("name") or d.get("modelName") or ""),
            "model": str(d.get("modelName") or d.get("name") or ""),
            "marketName": str(d.get("marketName") or ""),
            "osVersion": "",
            "lastSeen": now,
            "authenticated": True,
            "online": True,
            "accountUid": str(d.get("accountUid") or ""),
            "addr": str(d.get("addr") or ""),
        })
    _LIVE_CACHE["t"] = now_c
    _LIVE_CACHE["v"] = out
    return out


backup_info.set_live_provider(_backup_live_from_hc)


# ---------- 小米账号：应用内二维码登录（不依赖其它应用） ----------
def _account_device_id():
    try:
        with open(ACCOUNT_DEVICE_ID_FILE, "r", encoding="utf-8") as f:
            did = (f.read() or "").strip()
            if len(did) >= 8:
                return did
    except Exception:
        pass
    did = secrets.token_hex(16)
    try:
        os.makedirs(VAR_DIR, exist_ok=True)
        tmp = ACCOUNT_DEVICE_ID_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(did)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, ACCOUNT_DEVICE_ID_FILE)
    except Exception:
        pass
    return did


def _account_strip(raw):
    return raw.replace("&&&START&&&", "").strip()


class XiaomiQRLogin:
    """小米 Passport 二维码登录，纯标准库。"""

    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self.device_id = _account_device_id()
        self.headers = {
            "User-Agent": ACCOUNT_UA,
            "Cookie": "sdkVersion=3.8.6; deviceId=%s" % self.device_id,
        }
        self.poll_url = ""
        self.login_url = ""
        self.qr_bytes = b""
        self.created = time.time()
        self.state = "waiting"
        self.credentials = None

    def _get(self, url, params=None, timeout=25):
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=self.headers)
        with self.opener.open(req, timeout=timeout) as r:
            return r.read()

    def _json(self, url, params=None, timeout=25):
        raw = self._get(url, params, timeout).decode("utf-8", "replace")
        return json.loads(_account_strip(raw))

    @staticmethod
    def _absolute(url):
        if url.startswith("http://") or url.startswith("https://"):
            return url
        return ACCOUNT_BASE_URL + (url if url.startswith("/") else "/" + url)

    def start(self):
        d = self._json(ACCOUNT_BASE_URL + "/pass/serviceLogin",
                       {"sid": "miconnect", "_json": "true"})
        sign, qs, callback = d.get("_sign"), d.get("qs"), d.get("callback")
        if not (sign and qs and callback):
            raise RuntimeError("小米登录初始化失败：缺少 sign/qs/callback")
        d2 = self._json(ACCOUNT_BASE_URL + "/longPolling/loginUrl", {
            "bizDevice": "", "appName": "", "showType": "qr-code",
            "sid": "miconnect", "qs": qs, "callback": callback,
            "_sign": sign, "_json": "true",
        })
        self.login_url = d2.get("loginUrl") or ""
        qr_url = d2.get("qr") or ""
        lp_url = d2.get("lp") or ""
        if not (self.login_url and qr_url and lp_url):
            raise RuntimeError("小米登录初始化失败：缺少 loginUrl/qr/lp")
        self.poll_url = self._absolute(lp_url)
        self.qr_bytes = self._get(self._absolute(qr_url), timeout=20)
        return self

    def poll(self):
        if self.state != "waiting" or not self.poll_url:
            return self.state
        if time.time() - self.created > ACCOUNT_QR_TTL:
            self.state = "expired"
            return self.state
        try:
            d = self._json(self.poll_url, timeout=35)
        except Exception:
            return self.state
        code = d.get("code")
        if code == 0:
            uid = str(d.get("userId") or d.get("pUserId") or "").strip()
            pt = str(d.get("passToken") or "").strip()
            if uid and pt:
                self.credentials = {
                    "userId": uid,
                    "passToken": pt,
                    "cUserId": str(d.get("cUserId") or "").strip(),
                    "nickName": str(d.get("nickName") or d.get("displayName") or "").strip(),
                }
                self.state = "confirmed"
        elif code in (87001, 70014):
            self.state = "expired"
        return self.state


ACCOUNT_LOCK = threading.RLock()
ACCOUNT_SESSIONS = {}


def publish_miconnect_storage():
    """把本设备以 deviceType=20 注册进小米账号云端目录，使手机「智能存储」可见。

    复用本应用已有的 miconnect 会话和 lyra-identity；凭证不进日志。
    """
    tool = os.path.join(os.path.dirname(os.path.abspath(__file__)), "miconnect_publish.py")
    if not os.path.isfile(tool):
        return False, "publisher_not_found"
    try:
        r = subprocess.run(["/usr/bin/python3", tool], capture_output=True, text=True, timeout=25)
        if r.returncode == 0:
            return True, ""
        detail = (r.stderr or r.stdout or "").strip()
        return False, (detail.splitlines()[-1][:160] if detail else "publish_failed")
    except Exception as e:
        return False, str(e)[:160]


def _account_cleanup():
    now = time.time()
    for sid, s in list(ACCOUNT_SESSIONS.items()):
        if now - s.created > ACCOUNT_QR_TTL + 30:
            ACCOUNT_SESSIONS.pop(sid, None)


def account_start(uid=""):
    """开一次扫码登录会话，并记下发起人的 fnOS uid。

    会话按发起人归属：别人拿到 sid 也看不到二维码、拿不到轮询结果
    （2026-12-27，防止普通用户抢管理员的扫码会话）。
    """
    with ACCOUNT_LOCK:
        _account_cleanup()
        s = XiaomiQRLogin().start()
        sid = secrets.token_hex(16)
        s.owner_uid = str(uid or "")
        ACCOUNT_SESSIONS[sid] = s
        return sid, s


def _session_owner_ok(session, gw):
    """二维码会话是否属于当前请求者。本机直连（无网关头）视作运维通道放行。"""
    owner = str(getattr(session, "owner_uid", "") or "")
    uid = str((gw or {}).get("uid") or "")
    if not owner or not uid:
        return True
    if owner == uid:
        return True
    # 管理员即可（2026-12-27 口径统一，不再区分 uid 1000）
    return bool((gw or {}).get("admin"))


def account_poll(sid, gw=None):
    with ACCOUNT_LOCK:
        s = ACCOUNT_SESSIONS.get(sid)
    if not s:
        return {"state": "expired"}
    if not _session_owner_ok(s, gw):
        return {"state": "forbidden", "error": "这个二维码不是你的登录会话，请重新扫码"}
    state = s.poll()
    if state == "confirmed" and s.credentials:
        cred = s.credentials
        try:
            save_xiaomi_cred(cred)      # 供妙播「米家账号」切换用（0600，不落日志）
        except Exception:
            pass
        # 多账号（2026-12-27）：先看当前主账号是谁，决定这次扫码是「换主账号」还是「加副账号」。
        # 副账号只做互传——妙播/音箱/存储/备份这些是全局单例，仍归主账号，不能被副账号顶掉。
        cur = HC.call("interconnect.getAccountStatus", {}, timeout=6)
        primary_uid = str(cur.get("userId") or "") if cur.get("loggedIn") else ""
        secondary = bool(primary_uid) and str(cred.get("userId") or "") != primary_uid
        res = HC.call("interconnect.syncAccount", {
            "loggedIn": True,
            "userId": cred["userId"],
            "cUserId": cred.get("cUserId") or None,
            "passToken": cred["passToken"],
            "nickName": cred.get("nickName") or None,
        }, timeout=12)
        if secondary:
            # 副账号也要绑定到当前 fnOS 用户：否则该用户 _user_account_uid() 为空，
            # 看不到自己账号的设备、互传全 403（2026-12-28 修 P1#3）。
            bind_error = ""
            prov_started = False
            try:
                uid = str((gw or {}).get("uid") or "")
                xuid = str(cred.get("userId") or "")
                key = _backup_account_key(xuid) if xuid else ""
                if key and uid:
                    ok, reason = users_map.bind(uid, (gw or {}).get("name", ""), key,
                                               user_id=xuid)
                    if not ok:
                        bind_error = reason
                    else:
                        users_map.sync_share(uid)
                        # 副账号的完整供给（会话落档 / identity / 证书 / storage /
                        # 独立 KCP+mDNS）放后台跑：证书申请要访问小米服务器，
                        # 同步做会把扫码轮询卡住（这里本身是 35s long poll）。
                        # 2026-12-30 修：以前这里直接 return，副账号手机永远发现不了。
                        threading.Thread(
                            target=_provision_secondary_bg,
                            args=(uid, str((gw or {}).get("name") or ""), key, dict(cred)),
                            daemon=True).start()
                        prov_started = True
            except Exception as exc:
                bind_error = "绑定失败：%s" % exc
            with ACCOUNT_LOCK:
                ACCOUNT_SESSIONS.pop(sid, None)
            if bind_error:
                return {
                    "state": "confirmed",
                    "userId": cred["userId"],
                    "displayName": cred.get("nickName") or cred["userId"],
                    "accepted": False,
                    "error": bind_error,
                    "secondary": True,
                }
            return {
                "state": "confirmed",
                "userId": cred["userId"],
                "displayName": cred.get("nickName") or cred["userId"],
                "accepted": "_error" not in res,
                "error": res.get("_error", ""),
                "secondary": True,
                "bound": True,
                "provision": prov_started,
                "note": "已作为副账号加入互传；妙播/音箱/备份仍归主账号",
            }
        # —— 以下副作用只对主账号执行 ——
        # 复用同一份小米登录：把 userId/passToken 写入内置 妙播 并重启子服务使其生效。
        # 不打印/不回显凭证；同步失败不影响 HC 登录结果。
        mp_ok, mp_warning = sync_account_to_miplay(cred)
        # 同一次扫码顺手把音箱（micoapi）令牌也换出来，省得再扫一次。
        sp_ok, sp_warning = sync_account_to_speaker(cred)
        if sp_ok:
            start_speaker_stream()
        mc_ok, mc_warning = publish_miconnect_storage()
        snap, snap_warn = snapshot_account_session()   # 留档本账号会话，供多账号验证
        with ACCOUNT_LOCK:
            ACCOUNT_SESSIONS.pop(sid, None)
        # 账号 ↔ fnOS 用户绑定：首次登录自动建，已绑别的账号直接拒（防止一个系统用户串两个小米账号）。
        # 全新安装时 lyra-storage.json 还不存在，不能再拿 _storage_account_key() 当 key 来源，
        # 否则绑定被整段跳过 → 界面一直报「没和当前飞牛账号绑定」（2026-12-28 P0）。
        xuid = str(cred.get("userId") or "")
        key = _storage_account_key() or (_backup_account_key(xuid) if xuid else "")
        uid = str((gw or {}).get("uid") or "")
        bind_error = ""
        try:
            if key and uid:
                ok, reason = users_map.bind(uid, (gw or {}).get("name", ""), key,
                                           user_id=xuid)
                if not ok:
                    bind_error = reason
                else:
                    # 升级场景：把现有 lyra-storage.json 的凭据搬进映射表，避免文件服务立刻失效
                    users_map.import_legacy_storage(os.path.join(VAR_DIR, "lyra-storage.json"))
                    # 该用户的 [XiaomiStorage] 段按最新配置重写（没配数据根就不提供共享）
                    users_map.sync_share(uid)
                    # 新装首次登录：先补出 lyra-identity，再初始化 storage 配置
                    id_ok, id_msg = _ensure_identity(xuid)
                    if not id_ok:
                        bind_error = id_msg
                    # 新装首次登录：lyra-storage.json 还没有，先按刚建好的绑定初始化，
                    # 再让 sync_storage_to_identity 对齐（两者互相依赖会死锁）。
                    if not bind_error:
                        iok, imsg = _ensure_storage_config(uid, xuid)
                        if not iok:
                            bind_error = imsg
        except Exception as exc:
            bind_error = "绑定失败：%s" % exc
        # 存储绑定以身份目录 account_uid 为准；登录后顺手对齐一次，
        # 免得备份目录和身份不属于同一账号（DFS 会直接拒掉文件服务）。
        if not bind_error:
            try:
                sync_storage_to_identity()
            except Exception:
                pass
        if bind_error:
            return {
                "state": "confirmed",
                "userId": cred["userId"],
                "displayName": cred.get("nickName") or cred["userId"],
                "accepted": False,
                "error": bind_error,
            }
        return {
            "state": "confirmed",
            "userId": cred["userId"],
            "displayName": cred.get("nickName") or cred["userId"],
            "accepted": "_error" not in res,
            "error": res.get("_error", ""),
            "miplaySynced": bool(mp_ok),
            "miplayWarning": mp_warning or "",
            "speakerReady": bool(sp_ok),
            "speakerWarning": sp_warning or "",
            "miConnectSynced": bool(mc_ok),
            "miConnectWarning": mc_warning or "",
            "sessionArchived": bool(snap),
            "sessionWarning": snap_warn or "",
        }
    if state in ("expired", "failed"):
        with ACCOUNT_LOCK:
            ACCOUNT_SESSIONS.pop(sid, None)
    return {"state": state}


def account_status(uid=None, admin=False):
    """小米账号状态（2026-12-27 多账号口径）。

    HC 现在能同时持有多个小米账号会话，所以「是否登录」按 fnOS 用户的绑定来判：
      · 他绑定的 accountKey 能在 HC 的账号列表里找到 → 他自己的账号在线（own=True），
        并且只把他自己那个账号的 userId / 昵称给他；
      · 找不到 → 只回「你绑定的是尾号 xxxx」，绝不下发别人的 userId。
    本机所有者（uid 1000 管理员）保持全量视图，用于运维与换绑。
    """
    res = HC.call("interconnect.getAccountStatus", {}, timeout=8)
    err = res.get("_error", "")
    logged_in = bool(res.get("loggedIn"))
    # 多账号：列表里带着别人的 userId，默认只给个数，管理员才拿全量。
    try:
        listed = HC.call("interconnect.listAccounts", {}, timeout=6)
        accounts = listed.get("accounts") or []
    except Exception:
        accounts = []
    out = {
        "ok": not err,
        "loggedIn": logged_in,
        "extraAccounts": int(res.get("extraAccounts") or max(0, len(accounts) - 1)),
        "userId": res.get("userId") or "",
        "displayName": res.get("displayName") or "",
        "tokenAvailable": bool(res.get("tokenAvailable")),
        "localSession": os.path.isfile(os.path.join(HC_ACCOUNT_DIR, "session.json")),
        "error": err,
    }
    uid = str(uid or "")
    if not uid:
        return out
    row = users_map.get(uid) or {}
    xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
    bound_key = str(xi.get("accountKey") or "")
    mine_row = None
    for item in accounts:
        xu = str(item.get("userId") or "")
        if xu and bound_key and _backup_account_key(xu) == bound_key:
            mine_row = item
            break
    own = bool(mine_row) and bool((mine_row or {}).get("tokenAvailable"))
    out.update({
        "own": own,
        "bound": bool(bound_key),
        "boundTail": str(xi.get("tail") or ""),
        # 多账号下「本机是别人的账号」不再阻断，保留字段只为前端兼容
        "activeIsOther": False,
        "activeUnbound": False,
        # 互传能不能用：管理员不限，普通用户要求自己的账号已在 HC 里
        "interconnect": bool(admin or own),
    })
    if mine_row is not None:
        out.update({
            "loggedIn": True,
            "userId": str(mine_row.get("userId") or ""),
            "displayName": str(mine_row.get("displayName") or mine_row.get("userId") or ""),
            "tokenAvailable": bool(mine_row.get("tokenAvailable")),
            "localSession": True,
        })
    elif not admin:
        out.update({"loggedIn": False, "userId": "", "displayName": "",
                    "tokenAvailable": False, "localSession": False})
    # 多账号明细只给本机所有者（管理员）
    if admin:
        out["accounts"] = accounts
    return out


# ── 备份账号登记（记录登录过的小米账号，供多账号同时在线使用）──────────────
BACKUP_ACCOUNTS = os.path.join(VAR_DIR, "backup-accounts.json")


def _backup_account_key(uid):
    """与 lyra-protocol/managed_storage.storage_account_key 同一算法。"""
    return hashlib.sha256(b"guicang/storage-account/v1\0" + uid.encode("ascii")).hexdigest()


def _secondary_identity_root(key):
    """副账号 identity 的父目录：accounts/<key8>（每账号一份，与主 identity 平级）。"""
    return os.path.join(VAR_DIR, "accounts", str(key or "")[:8])


def _session_ready(data):
    """会话是否完整到可用于证书申请 / 发布（sid=miconnect + serviceToken + ssecurity）。"""
    return (isinstance(data, dict)
            and str(data.get("userId") or "").isdigit()
            and str(data.get("sid") or "") == "miconnect"
            and bool(data.get("serviceToken"))
            and bool(data.get("ssecurity")))


def _snapshot_secondary_session(xuid, key, cred):
    """把副账号的小米会话落档到 backup-accounts/<key>/session.json。

    tools/lyra-accounts.sh 的 list_accounts 要求这个文件在，否则副账号不会被起
    任何子服务（没有 KCP 监听、没有 mDNS 广播 → 手机根本发现不了这台 NAS）。
    HC 按 userId 分目录存会话：主账号在根上，副账号在 accounts/<userId>/。

    2026-12-30 修：以前 HC 还没落盘时会用扫码结果造一份最小会话（缺
    sid/serviceToken/ssecurity），而且之后文件存在就直接 return，永远不会
    再补成完整会话 → 证书申请 / 发布都拿不到完整凭据。现在只接受完整会话；
    HC 文件可能晚一点才出现（最多等 ~20 秒）；已有最小会话会被完整会话覆盖升级。
    """
    dst_dir = os.path.join(ACCOUNT_SESSIONS_DIR, key)
    dst = os.path.join(dst_dir, "session.json")
    src = os.path.join(HC_ACCOUNT_DIR, "accounts", str(xuid), "session.json")
    if os.path.isfile(dst):
        try:
            cur = json.loads(open(dst, encoding="utf-8").read())
        except (OSError, ValueError):
            cur = None
        if _session_ready(cur) and str(cur.get("userId") or "") == str(xuid):
            return True, ""
    data = None
    for _ in range(14):
        if os.path.isfile(src):
            try:
                cand = json.loads(open(src, encoding="utf-8").read())
            except (OSError, ValueError):
                cand = None
            if _session_ready(cand) and str(cand.get("userId") or "") == str(xuid):
                data = cand
                break
        time.sleep(1.5)
    if not isinstance(data, dict):
        return False, "HC 会话尚未落盘（缺 serviceToken/ssecurity），请稍后重新扫码"
    try:
        os.makedirs(dst_dir, mode=0o700, exist_ok=True)
    except OSError as exc:
        return False, "创建会话目录失败：%s" % exc
    tmp = dst + ".tmp.%d" % os.getpid()
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False, "写会话失败：%s" % exc
    return True, ""


def _record_secondary_account(xuid, key, name, cred):
    """把副账号登记进 backup-accounts 并置 multiEnabled（list_accounts 的必要条件）。"""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    items = load_backup_accounts()
    cur = next((x for x in items if x.get("accountKey") == key), None)
    if cur is None:
        cur = {"accountKey": key, "uid": str(xuid), "uidLast4": str(xuid)[-4:],
               "folder": _account_folder_name(xuid, key), "firstAt": now, "count": 0}
        items.append(cur)
    cur["lastAt"] = now
    cur["count"] = int(cur.get("count") or 0) + 1
    cur["multiEnabled"] = True
    if name:
        cur["displayName"] = str(name)
    save_backup_accounts(items)
    try:
        ensure_account_ports()
    except Exception:
        pass
    return cur


def _identity_core_ok(ident, xuid):
    """identity 的最小健康检查：账号绑定 + device-hash + signing-key 配套。

    证书还没申请时（首次供给中间态）也能用；不验 cert2/cert3。
    所有文件都必须是普通文件（不能是软链——软链到主 identity 会串号）。
    """
    from pathlib import Path
    ident = Path(ident)
    if ident.is_symlink() or not ident.is_dir():
        return False, "identity 目录缺失或为符号链接"
    for name in ("account-uid.json", "device-hash.bin", "signing-key.pem"):
        p = ident / name
        if p.is_symlink() or not p.is_file():
            return False, "缺少 %s" % name
    try:
        binding = json.loads((ident / "account-uid.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "account-uid.json 无法解析"
    if str(binding.get("account_uid") or "") != str(xuid):
        return False, "identity 绑定的不是该小米账号"
    try:
        did = (ident / "device-hash.bin").read_bytes()
    except OSError as exc:
        return False, "读取 device-hash 失败：%s" % str(exc)[:80]
    if len(did) != 32:
        return False, "device-hash 长度异常"
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = serialization.load_pem_private_key(
            (ident / "signing-key.pem").read_bytes(), password=None)
        if (not isinstance(key, ec.EllipticCurvePrivateKey)
                or not isinstance(key.curve, ec.SECP256R1)):
            return False, "signing-key 类型异常"
    except Exception as exc:
        return False, "signing-key 无法读取：%s" % str(exc)[:80]
    return True, ""


def _identity_health(ident, xuid):
    """完整健康检查：core + cert2/cert3，且 cert3 的 uid_hash/设备/公钥都与本 identity 配套。

    对应握手侧的 own_certificate_account_mismatch / own_certificate_key_mismatch
    检查；不健康的 identity 不允许启动子服务或 publish（否则会用主证书发副账号记录）。
    """
    ok, why = _identity_core_ok(ident, xuid)
    if not ok:
        return False, why
    from pathlib import Path
    ident = Path(ident)
    for name in ("mijia-cert2.pem", "mijia-cert3.pem"):
        p = ident / name
        if p.is_symlink() or not p.is_file():
            return False, "缺少 %s" % name
    try:
        import base64
        import hashlib
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        key = serialization.load_pem_private_key(
            (ident / "signing-key.pem").read_bytes(), password=None)
        cert2 = x509.load_pem_x509_certificate((ident / "mijia-cert2.pem").read_bytes())
        cert3 = x509.load_pem_x509_certificate((ident / "mijia-cert3.pem").read_bytes())
        if cert3.public_key().public_numbers() != key.public_key().public_numbers():
            return False, "cert3 与 signing-key 不配套"
        did = (ident / "device-hash.bin").read_bytes()
        did_b64 = base64.urlsafe_b64encode(did).decode().rstrip("=")
        uid_hash = base64.urlsafe_b64encode(
            hashlib.sha256((did_b64 + str(xuid)).encode()).digest()).decode().rstrip("=")
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")   # CN 超长是协议要求的，解析时会告警
            attrs = cert3.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        parts = attrs[0].value.split(".") if attrs else []
        if len(parts) < 4 or parts[0] != "lyra":
            return False, "cert3 主题格式异常"
        if parts[1] != uid_hash or parts[2] != did_b64:
            return False, "cert3 的账号/设备绑定与 identity 不符"
        if parts[3] != "20":
            return False, "cert3 不是 NAS 设备证书"
        pub = cert2.public_key()
        if isinstance(pub, ec.EllipticCurvePublicKey):
            pub.verify(cert3.signature, cert3.tbs_certificate_bytes,
                       ec.ECDSA(cert3.signature_hash_algorithm))
        else:
            from cryptography.hazmat.primitives.asymmetric import padding
            pub.verify(cert3.signature, cert3.tbs_certificate_bytes,
                       padding.PKCS1v15(), cert3.signature_hash_algorithm)
    except Exception as exc:
        return False, "identity 证书校验失败：%s" % str(exc)[:100]
    return True, ""


def _ensure_secondary_identity(key, xuid):
    """副账号 identity：已有且健康就跳过，缺失则生成，残缺则失败（不覆盖、不软链主身份）。

    每个副账号一份独立 device-hash + signing-key + uni-did。不能按
    tools/lyra-accounts.sh prepare_account 的软链方案：那样 cert3 还是主账号的，
    CN 里的 uid_hash 按主账号算，握手会 own_certificate_account_mismatch /
    peer_not_same_account。
    """
    root = _secondary_identity_root(key)
    ident = os.path.join(root, "identity")
    ok, why = _identity_core_ok(ident, xuid)
    if ok:
        return True, ""
    if os.path.isdir(ident) and not os.path.islink(ident):
        try:
            has_files = bool(os.listdir(ident))
        except OSError:
            has_files = True
        if has_files:
            # 已有残缺/串号的身份：不自动覆盖（可能是另一个账号的），交给人工处理。
            return False, "identity 不完整或不属于该账号：%s" % why
    sys.path.insert(0, os.path.join(APP_DIR, "lyra-protocol"))
    try:
        from pathlib import Path
        from lab_identity import csr_for_account
        csr_for_account(Path(ident), str(xuid))
    except Exception as exc:
        return False, "生成 identity 失败：%s" % str(exc)[:160]
    ok, why = _identity_core_ok(ident, xuid)
    if not ok:
        return False, "identity 校验失败：%s" % why
    return True, ""


def _credentials_from_session(key, cred):
    """从 backup-accounts/<key>/session.json 构造 enroll 需要的 4 元组。

    留档会话里已经有 ssecurity / serviceToken / cUserId（snapshot_account_session
    存的是完整登录态），所以申请证书不需要重新扫码，也不需要拿 passToken 去换。
    """
    path = os.path.join(ACCOUNT_SESSIONS_DIR, str(key or ""), "session.json")
    try:
        data = json.loads(open(path, encoding="utf-8").read())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    ssecurity = str(data.get("ssecurity") or "")
    service_token = str(data.get("serviceToken") or "")
    c_user_id = str(data.get("cUserId") or "")
    user_id = str(data.get("userId") or "")
    if not (ssecurity and service_token and c_user_id and user_id.isdigit()):
        return None
    try:
        import requests
    except ImportError:
        return None
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 Chrome/131 Safari/537.36"})
    session.cookies.set("serviceToken", service_token, domain=".xiaomi.com",
                        path="/", secure=True)
    session.cookies.set("cUserId", c_user_id, domain=".xiaomi.com", path="/")
    authorized = {"userId": user_id, "cUserId": c_user_id, "ssecurity": ssecurity}
    pass_token = str((cred or {}).get("passToken") or "")
    if pass_token:
        authorized["passToken"] = pass_token
    return session, authorized, c_user_id, service_token


def _credentials_from_pass_token(cred):
    """用 passToken 复用小米会话（免扫码），返回 enroll 需要的 4 元组。

    参考 qr_directory_probe.authorize 的扫码流程，只是跳过扫码：
    passToken 设进 cookie 后访问 serviceLogin，小米会直接放行并跳转。
    拿不到就返回 None（让调用方提示重新扫码），不影响已有配置。
    """
    try:
        import requests
    except ImportError:
        return None
    pass_token = str((cred or {}).get("passToken") or "")
    if not pass_token:
        return None
    try:
        session = requests.Session()
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 Chrome/131 Safari/537.36"})
        device_id = _account_device_id()
        for domain in (".xiaomi.com", ".mi.com"):
            session.cookies.set("passToken", pass_token, domain=domain,
                                path="/", secure=True)
            if device_id:
                session.cookies.set("deviceId", device_id, domain=domain,
                                    path="/", secure=True)

        # ① serviceLogin：拿 _sign / qs / callback
        r = session.get(ACCOUNT_BASE_URL + "/pass/serviceLogin",
                        params={"sid": "miconnect", "_json": "true"}, timeout=20)
        login = json.loads(_account_strip(r.text))
        if not (login.get("_sign") and login.get("qs") and login.get("callback")):
            return None

        # ② longPolling/loginUrl：带 passToken 后小米可能直接给 ssecurity
        params = {"sid": "miconnect", "_json": "true",
                  **{k: login[k] for k in ("_sign", "callback", "qs") if k in login}}
        r2 = session.get(ACCOUNT_BASE_URL + "/longPolling/loginUrl",
                         params=params, timeout=25)
        qr = json.loads(_account_strip(r2.text))

        authorized = None
        if qr.get("code") == 0 and qr.get("ssecurity"):
            authorized = qr
        else:
            # ③ 免扫码：直接访问 loginUrl，让 passToken 生效并跳转
            login_url = qr.get("loginUrl") or ""
            if not login_url:
                return None
            r3 = session.get(login_url, timeout=25, allow_redirects=True)
            try:
                payload = json.loads(_account_strip(r3.text))
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("ssecurity"):
                authorized = payload

        if not isinstance(authorized, dict) or not authorized.get("ssecurity"):
            return None

        # ④ 完成 service login，拿 serviceToken
        location = authorized.get("location") or ""
        if location:
            session.get(location, timeout=20, allow_redirects=True)
        token = next((c.value for c in session.cookies
                      if c.name == "serviceToken"), None)
        user = authorized.get("cUserId") or next(
            (c.value for c in session.cookies if c.name == "cUserId"), None)
        if not token or not user:
            return None
        return session, authorized, user, token
    except Exception:
        return None


def _enroll_secondary_certificates(key, cred):
    """给副账号申请 cert2/cert3（证书 CN 的 uid_hash 必须按副账号算）。

    已有证书且与本账号 identity 配套就跳过。申请需要完整 session（ssecurity + serviceToken），
    account_poll 只拿到 passToken，所以用 passToken 复用会话；拿不到就返回失败，
    让调用方提示「需要重新扫码」，不影响已有配置。
    """
    ident = os.path.join(_secondary_identity_root(key), "identity")
    xuid = str((cred or {}).get("userId") or "")
    ok, why = _identity_health(ident, xuid)
    if ok:
        return True, ""
    if (os.path.isfile(os.path.join(ident, "mijia-cert3.pem"))
            or os.path.isfile(os.path.join(ident, "mijia-cert2.pem"))):
        # 已有证书但不配套：不覆盖已有证书，直接失败交给人工。
        return False, "已有证书与本账号不配套：%s" % why
    # 优先用留档会话（含 ssecurity/serviceToken，免扫码）；退化到 passToken 复用。
    credentials = _credentials_from_session(key, cred) or _credentials_from_pass_token(cred)
    if not credentials:
        return False, "无法用 passToken 复用会话，需要重新扫码"
    sys.path.insert(0, os.path.join(APP_DIR, "lyra-protocol"))
    try:
        from installation_identity import enroll
        enroll(_secondary_identity_root(key), credentials)
    except Exception as exc:
        return False, "申请证书失败：%s" % str(exc)[:160]
    ok, why = _identity_health(ident, xuid)
    if not ok:
        return False, "证书校验失败：%s" % why
    return True, ""


def _ensure_user_smb(uid, name):
    """确保该 fnOS 用户有可用的 SMB 凭据，并同步共享段与私有 smbd passdb。

    2026-12-30 P0：界面删掉「我的 SMB 凭据」面板后，新用户（包括新装主账号
    与副账号）没有任何入口生成 SMB 凭据；副账号 storage 的 user 因此是空串，
    私有 smbd 的 passdb 里也没有这个用户 → 手机连上却进不去共享。
    """
    uid = str(uid or "")
    if not uid.isdigit():
        return False, "缺少 fnOS 用户 uid"
    cfg = users_map.smb(uid) or {}
    if not (cfg.get("user") and cfg.get("password")):
        user = str(name or cfg.get("user") or "").strip()
        if not user:
            return False, "缺少 fnOS 用户名，无法生成 SMB 凭据"
        ok, err = users_map.set_smb(uid, user=user, root=None)
        if not ok:
            return False, "生成 SMB 凭据失败：%s" % (err or "")
    sok, sreason = users_map.sync_share(uid)
    if not sok:
        return False, "重写 SMB 共享段失败：%s" % (sreason or "")
    if not _rewrite_smb_passdb():
        return False, "重写 SMB passdb 失败"
    return True, ""


def ensure_bound_smb_credentials():
    """启动对账：给已绑定小米账号/有数据根但还没有 SMB 凭据的 fnOS 用户补上凭据。

    2026-12-30 修：界面删掉「我的 SMB 凭据」面板后，新用户没有入口生成凭据，
    私有 smbd 的 passdb 里也没有他 → 手机连上却进不去共享。这里只补缺失的，
    不覆盖已有凭据；补完重写共享段与 passdb。
    """
    created = []
    for uid, row in (users_map.load_map() or {}).items():
        if not str(uid).isdigit() or not isinstance(row, dict):
            continue
        xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
        if not (xi.get("accountKey") or row.get("folders")):
            continue
        cfg = row.get("smb") if isinstance(row.get("smb"), dict) else {}
        if cfg.get("user") and cfg.get("password"):
            continue
        name = str(row.get("username") or "").strip()
        if not name:
            continue
        ok, _err = users_map.set_smb(uid, user=name, root=None)
        if ok:
            created.append(uid)
    if created:
        for uid in created:
            users_map.sync_share(uid)
        _rewrite_smb_passdb()
    return created


def _ensure_secondary_storage(uid, xuid, key):
    """副账号的 accounts/<key8>/lyra-storage.json（DFS 配置，accountKey 必须对得上）。"""
    root_dir = _secondary_identity_root(key)
    path = os.path.join(root_dir, "lyra-storage.json")
    uid = str(uid or "")
    try:
        import user_settings
        root = str(user_settings.backup_root(uid) or "").rstrip("/")
    except Exception:
        root = ""
    if not root:
        root = users_map.share_path(uid)
    if not root:
        root = backup_info.user_container(uid)
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        pass
    smb_cfg = users_map.smb(uid) or {}
    if not (smb_cfg.get("user") and smb_cfg.get("password")):
        return False, "该用户还没有 SMB 凭据"
    cfg = {
        "user": str(smb_cfg.get("user") or ""),
        "port": 1445,
        "share": users_map.HYPER_SHARE,
        "directory": "backups",
        "localRoot": root,
        "accountKey": key,
        # 绑定 fnOS 用户 = 扁平布局：数据直接落 <根>/device，不再写账号层目录。
        "accountFolder": "",
        "enabled": fs_share_enabled(),
        "smbProfile": os.path.join(VAR_DIR, "users", uid, "profile.json"),
    }
    try:
        cur = json.load(open(path, encoding="utf-8")) if os.path.isfile(path) else {}
    except (OSError, ValueError):
        cur = {}
    if not isinstance(cur, dict):
        cur = {}
    same = (cur.get("accountKey") == key
            and cur.get("user") == cfg["user"]
            and cur.get("localRoot") == cfg["localRoot"]
            and cur.get("accountFolder") == ""
            and cur.get("smbProfile") == cfg["smbProfile"]
            and cur.get("enabled") == cfg["enabled"])
    if same:
        return True, ""
    try:
        os.makedirs(root_dir, mode=0o700, exist_ok=True)
    except OSError as exc:
        return False, "创建账号目录失败：%s" % exc
    try:
        paths.atomic_write_text(path, json.dumps(cfg, ensure_ascii=False, indent=2), 0o600)
    except OSError as exc:
        return False, "写存储配置失败：%s" % exc
    return True, ""


def _start_account_services(key=None):
    """起（或重启）账号级子服务：KCP 监听 + mDNS 广播。

    2026-12-30 修：nohup 后台脚本即使进程立刻退出也常返回 0，只看 returncode
    会把失败当成功。这里启动后校验 pid 文件里的进程确实存活。
    """
    script = os.path.join(APP_DIR, "tools", "lyra-accounts.sh")
    if not os.path.isfile(script):
        return False, "缺少 lyra-accounts.sh"
    try:
        r = subprocess.run(["bash", script, "start"], capture_output=True,
                           text=True, timeout=90)
    except Exception as exc:
        return False, "启动子服务失败：%s" % str(exc)[:160]
    detail = (r.stderr or r.stdout or "").strip()
    if r.returncode != 0:
        return False, (detail.splitlines()[-1][:160] if detail else "启动失败")
    if key:
        keys = [str(key)]
    else:
        keys = [str(a.get("accountKey") or "") for a in load_backup_accounts()
                if a.get("multiEnabled")]
    dead = []
    for k in keys:
        if not k:
            continue
        d = os.path.join(VAR_DIR, "accounts", k[:8])
        for name in ("kcp", "mdns"):
            if not _pid_alive(os.path.join(d, name + ".pid")):
                dead.append("%s:%s" % (k[:8], name))
    if dead:
        return False, "子服务未存活：" + ", ".join(dead[:4])
    return True, ""


def _write_provision_status(key, ok, message, steps=None):
    """副账号供给结果落盘（给界面和排障用）：accounts/<key8>/provision-status.json。"""
    d = os.path.join(VAR_DIR, "accounts", str(key or "")[:8])
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        paths.atomic_write_text(
            os.path.join(d, "provision-status.json"),
            json.dumps({"ok": bool(ok), "message": message or "",
                        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "steps": steps or []},
                       ensure_ascii=False, indent=2), 0o600)
    except OSError:
        pass


def _read_provision_status(key):
    d = os.path.join(VAR_DIR, "accounts", str(key or "")[:8])
    try:
        data = json.load(open(os.path.join(d, "provision-status.json"), encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def provision_secondary_account(uid, name, key, cred):
    """副账号扫码后的完整供给（主账号首登那套的对应版本）。

    2026-12-30 修：以前 secondary 分支只做 bind + sync_share 就 return，
    导致副账号没有账号档案、没有 identity、没有 storage、没有独立 KCP+mDNS
    → 手机发现不了、连不上（连上也没有可写共享）。

    幂等：每一步都先检查现状，已有且对得上就跳过，不覆盖用户已有配置。
    2026-12-30 修 P0：任一步失败即停，**不登记、不分配端口、不启动、不发布**；
    结果写 accounts/<key8>/provision-status.json，界面可看到失败原因。
    """
    xuid = str((cred or {}).get("userId") or "")
    if not xuid.isdigit() or not key:
        return False, "缺少账号标识"
    uid = str(uid or "")
    if not uid:
        return False, "缺少 fnOS 用户标识"
    notes = []
    steps = []
    for label, fn in (
        ("会话落档", lambda: _snapshot_secondary_session(xuid, key, cred)),
        ("生成 identity", lambda: _ensure_secondary_identity(key, xuid)),
        ("申请证书", lambda: _enroll_secondary_certificates(key, cred)),
        ("SMB 凭据", lambda: _ensure_user_smb(uid, name)),
        ("生成存储配置", lambda: _ensure_secondary_storage(uid, xuid, key)),
    ):
        try:
            ok, why = fn()
        except Exception as exc:
            ok, why = False, str(exc)[:160]
        steps.append({"step": label, "ok": bool(ok), "why": why or ""})
        if not ok:
            notes.append("%s：%s" % (label, why))
            break                       # 失败即停：后续步骤依赖前面的产物
    if not notes:
        ok, why = _identity_health(
            os.path.join(_secondary_identity_root(key), "identity"), xuid)
        steps.append({"step": "identity 校验", "ok": bool(ok), "why": why or ""})
        if not ok:
            notes.append("identity 校验：%s" % why)
    if notes:
        msg = "；".join(notes)
        _write_provision_status(key, False, msg, steps)
        return False, msg
    _record_secondary_account(xuid, key, name, cred)
    ok, why = _start_account_services(key)
    steps.append({"step": "启动子服务", "ok": bool(ok), "why": why or ""})
    if not ok:
        # 启动失败：撤回 multiEnabled，避免心跳给没有监听的账号 publish。
        try:
            items = load_backup_accounts()
            for x in items:
                if x.get("accountKey") == key:
                    x["multiEnabled"] = False
            save_backup_accounts(items)
        except Exception:
            pass
        msg = "启动子服务：%s" % why
        _write_provision_status(key, False, msg, steps)
        return False, msg
    _write_provision_status(key, True, "供给完成", steps)
    return True, ""


def _provision_secondary_bg(uid, name, key, cred):
    """后台跑副账号供给，结果写日志 + provision-status.json（不阻断扫码返回）。"""
    try:
        ok, note = provision_secondary_account(uid, name, key, cred)
        msg = "副账号供给 %s: %s" % (str(key)[:8], "完成" if ok else note)
    except Exception as exc:
        msg = "副账号供给 %s 失败: %s" % (str(key)[:8], str(exc)[:200])
    try:
        print("[account] " + msg, file=sys.stderr, flush=True)
    except Exception:
        pass


def _account_folder_name(uid, key):
    return "小米账号-%s-%s" % (str(uid)[-4:], key[:8])


def load_backup_accounts():
    try:
        data = json.load(open(BACKUP_ACCOUNTS, encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [x for x in (data.get("accounts") or []) if isinstance(x, dict)]


def save_backup_accounts(items):
    tmp = BACKUP_ACCOUNTS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"accounts": items}, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, BACKUP_ACCOUNTS)
    try:
        os.chmod(BACKUP_ACCOUNTS, 0o600)
    except OSError:
        pass


ACCOUNT_SESSIONS_DIR = os.path.join(VAR_DIR, "backup-accounts")


def snapshot_account_session():
    """把当前登录的小米会话留档到 backup-accounts/<accountKey>/session.json。

    每个账号一份，不回显凭证；供后续按账号分别向云端注册 deviceType=20 验证。
    """
    src = os.path.join(HC_ACCOUNT_DIR, "session.json")
    try:
        data = json.loads(open(src, encoding="utf-8").read())
    except (OSError, ValueError):
        return None, "读不到当前会话"
    uid = str(data.get("userId") or data.get("cUserId") or "").strip()
    if not uid.isdigit():
        return None, "会话缺少合法 userId"
    key = _backup_account_key(uid)
    folder = os.path.join(ACCOUNT_SESSIONS_DIR, key)
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        dst = os.path.join(folder, "session.json")
        with open(dst, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.chmod(dst, 0o600)
    except OSError as e:
        return None, "留档失败：%s" % e
    return {"uid": uid, "accountKey": key, "folder": folder}, ""


def record_backup_account():
    """把当前登录的小米账号登记进列表（重复登录只更新 lastAt/count）。"""
    st = account_status()
    uid = str(st.get("userId") or "").strip()
    if not st.get("loggedIn") or not uid.isdigit():
        return None, "当前没有登录的小米账号，请先扫码登录"
    key = _backup_account_key(uid)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    items = load_backup_accounts()
    cur = next((x for x in items if x.get("accountKey") == key), None)
    if cur is None:
        cur = {"accountKey": key, "uid": uid, "uidLast4": uid[-4:],
               "folder": _account_folder_name(uid, key), "firstAt": now, "count": 0}
        items.append(cur)
    cur["lastAt"] = now
    cur["count"] = int(cur.get("count") or 0) + 1
    if st.get("displayName"):
        cur["displayName"] = st.get("displayName")
    save_backup_accounts(items)
    try:
        snapshot_account_session()
    except Exception:
        pass
    return cur, ""


# ── 副账号目录软隔离（统一 share 备份根，一套凭据 + 目录权限隔离）──
# 说明：早期版本按账号建系统用户 + /etc/samba/users/<user>.share.conf，并在
# backup-accounts.json 里存明文 SMB 口令。这条路已废弃：
#   - 审核不接受「应用去改系统 Samba 配置 / 建系统用户」；
#   - 明文口令落 json 本身是风险；
#   - 实际方案是系统 smbd 共享同一个根，靠账号目录权限做软隔离。


def sync_secondary_smb_state():
    """软隔离联动：主账号未登录时，非当前账号目录降为只读；登录后恢复可写。"""
    logged = bool(account_status().get("loggedIn"))
    active = storage_account_folder()
    changed = False
    for acc in load_backup_accounts():
        folder = acc.get("folder") or ""
        if not folder or folder == active:
            continue
        path = _account_storage_dir(acc)
        if not path or not os.path.isdir(path):
            continue
        want = 0o750 if logged else 0o550
        try:
            if (os.stat(path).st_mode & 0o777) != want:
                os.chmod(path, want)
                changed = True
        except OSError:
            pass
    return changed


def _account_storage_dir(acc):
    """副账号备份落盘目录（localRoot/accountFolder）；读不到时回退旧布局。"""
    key = str(acc.get("accountKey") or "")
    folder = str(acc.get("folder") or "")
    if key:
        cfg_path = os.path.join(VAR_DIR, "accounts", key[:8], "lyra-storage.json")
        try:
            cfg = json.load(open(cfg_path, encoding="utf-8"))
        except (OSError, ValueError):
            cfg = None
        if isinstance(cfg, dict):
            root = str(cfg.get("localRoot") or "").rstrip("/")
            # accountFolder 为空字符串表示扁平布局；不能再用 `or folder`
            # 回落到旧账号目录，否则会把旧目录当成当前数据目录。
            if "accountFolder" in cfg:
                af = str(cfg.get("accountFolder") or "").rstrip("/")
            else:
                af = str(folder or "").rstrip("/")
            if root:
                return os.path.join(root, af) if af else root
    if folder:
        return os.path.join(backup_info.user_container(
            backup_info.get_scope() or paths.default_uid()), folder)
    return ""


def _reserved_kcp_ports():
    """主账号与同网段代理占用的 UDP 端口：副账号 KCP 端口必须避开。"""
    base = int(os.environ.get("LYRA_KCP_PORT") or 49520)
    used = {base}
    try:
        settings = load_lyra_settings().get("settings") or {}
    except Exception:
        settings = {}
    if settings.get("proxyTargetHost"):
        try:
            used.add(int(settings.get("proxyListenKcpPort") or 49521))
        except (TypeError, ValueError):
            used.add(49521)
        try:
            data_port = int(settings.get("proxyDataPort") or 49522)
            data_range = int(settings.get("proxyDataPortRange") or 16)
            used.update(range(data_port, data_port + max(0, data_range)))
        except (TypeError, ValueError):
            pass
    return used


def ensure_account_ports():
    """给已启用同时在线的账号补齐 kcpPort（避开主端口与彼此冲突），返回是否有改动。

    端口必须落盘：子服务监听、云端 publish、UI 展示三处同值，否则手机拿到的
    kcp_port 指向没人监听的端口。
    """
    items = load_backup_accounts()
    base = int(os.environ.get("LYRA_KCP_PORT") or 49520)
    used = _reserved_kcp_ports()
    changed = False
    for acc in items:
        try:
            port = int(acc.get("kcpPort") or 0)
        except (TypeError, ValueError):
            port = 0
        if 1024 < port < 65536 and port not in used:
            acc["kcpPort"] = port
            used.add(port)
            continue
        key = str(acc.get("accountKey") or "")
        # 与 tools/lyra-accounts.sh 的 list_accounts 口径保持一致：
        # 只有「启用了同时在线的账号，且留档会话还在」才分配端口。
        if not acc.get("multiEnabled") or not key:
            continue
        if not os.path.isfile(os.path.join(ACCOUNT_SESSIONS_DIR, key, "session.json")):
            continue
        cand = base + 1
        while cand in used:
            cand += 1
        acc["kcpPort"] = cand
        used.add(cand)
        changed = True
    if changed:
        save_backup_accounts(items)
    return changed


# 旧代码把备份容器写死成 /vol2/1000/hyper；现在按 share/backup/<uid> 派生。
# 保留常量名给旧调用点，但值随 SHARE_ROOT / MH_DEFAULT_UID 变化。
HYPER_CONTAINER = backup_info.user_container(paths.default_uid())


def storage_account_folder():
    """当前生效的备份账号目录名（lyra-storage.json 的 accountFolder）。"""
    try:
        data = json.load(open(os.path.join(VAR_DIR, "lyra-storage.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("accountFolder") or "")


def _storage_account_key():
    """当前 lyra-storage.json 的 accountKey；读不到返回空。"""
    try:
        with open(os.path.join(VAR_DIR, "lyra-storage.json"), encoding="utf-8") as f:
            return str(json.load(f).get("accountKey") or "")
    except (OSError, ValueError):
        return ""



def _hc_account_uids():
    """HC 当前持有的小米账号 userId 列表（主 + 副，多账号）。"""
    res = HC.call("interconnect.listAccounts", {}, timeout=6)
    return [str(a.get("userId") or "") for a in (res.get("accounts") or []) if a.get("userId")]


def _user_account_uid(uid):
    """这个 fnOS 用户绑定的那个小米账号 userId（必须已经在 HC 里登录）；没有返回空串。

    绑定关系记在 users/<uid>/profile.json 的 xiaomi.accountKey，而 accountKey 是
    sha256("guicang/storage-account/v1\0" + 小米userId) 算出来的，所以能反查。
    """
    uid = str(uid or "")
    if not uid:
        return ""
    row = users_map.get(uid) or {}
    key = str((row.get("xiaomi") or {}).get("accountKey") or "")
    if not key:
        return ""
    for xuid in _hc_account_uids():
        if xuid and _backup_account_key(xuid) == key:
            return xuid
    return ""


def _visible_devices(devices, uid):
    """按账号过滤设备：**所有人都只看自己绑定的那个小米账号的设备**（2026-12-27 口径）。

    管理员也不例外 —— 管理员身份管的是系统/应用设置，不是别人的设备。
    没绑小米账号（或账号没在线）就返回空列表。
    """
    if not isinstance(devices, list):
        return []
    want = _user_account_uid(uid)
    if not want:
        return []
    return [d for d in devices if str(d.get("accountUid") or "") == want]


def _port_listening(port, timeout=0.4):
    """本机 TCP 端口是否在监听（IPv4/IPv6 都试）。"""
    if not port:
        return False
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect((host, int(port)))
            return True
        except OSError:
            continue
        finally:
            s.close()
    return False


def _storage_port():
    """lyra-storage.json 里记录的 SMB 端口（读不到返回 0）。"""
    try:
        with open(os.path.join(VAR_DIR, "lyra-storage.json"), encoding="utf-8") as f:
            return int(json.load(f).get("port") or 0)
    except (OSError, ValueError):
        return 0


def _smb_probe_ports():
    """手机用的 SMB 专用端口：小米智能存储固定 1445，不认 445。

    1445 由 lyra-smb.sh 保证（系统 smbd 自己监听，或应用起本机转发 1445→445），
    这里只探测它，不回退到 445。
    """
    return [_storage_port() or 1445]


def _rewrite_smb_passdb():
    """重写私有 smbd 的 passdb（密码改了就跟着改）。

    Samba 的 smbpasswd backend 每次认证都重新读文件，所以改完立即生效，
    不需要重启 smbd（重启会打断正在传输的手机）。
    """
    try:
        path = os.path.join(VAR_DIR, "lyra-samba", "smbpasswd")
        ok, _n, _errs = users_map.write_smbpasswd(path)
        return ok
    except Exception:
        return False


def _probe_smb(uid):
    """用映射表里存下的凭据真连一次 SMB，判断手机到底能不能连上。

    为什么需要：系统开了 unix password sync，用户一旦在 fnOS 里改登录密码，
    Samba 密码会被同步成新密码，映射表里存的那份就悄悄失效了（面板还显示"已配置"）。
    这里主动连一次，把 LOGON_FAILURE 之类翻译成人话。

    不打印、不回显任何凭据；只返回 (ok, 原因)。
    """
    cfg = users_map.smb(uid) or {}
    user, pw = cfg.get("user"), cfg.get("password")
    if not user or not pw:
        return False, "还没授权备份目录（点上面的按钮选一次即可）"
    share = users_map.hyper_share(uid)
    if not share:
        # 没设数据根时本来就不会有共享段，别把「你还没设备份目录」说成「系统没开共享」
        if not (users_map.get(uid) or {}).get("dataRoot") and not users_map.folders(uid):
            return False, "你还没设备份目录（设完会自动开 %s 共享）" % users_map.HYPER_SHARE
        # 2026-12-30：共享段由应用自己生成在 <VAR_DIR>/shares/<用户名>.conf，
        # 与系统 /etc/samba 无关（审核要求应用不写系统配置）。这里不再提示
        # 「去 fnOS 建系统共享」，那会把管理员引向错误方向。
        return False, ("私有 smbd 还没生成 %s 共享段（检查该用户的 SMB 账号与共享根）"
                       % users_map.HYPER_SHARE)
    last = ""
    for port in _smb_probe_ports():
        cmd = ["smbclient", "//127.0.0.1/" + share["name"], "-p", str(port), "-m", "SMB3",
               "-U", str(user), "-c", "ls"]
        try:
            proc = subprocess.run(cmd, input=(str(pw) + "\n").encode(),
                                  capture_output=True, timeout=8)
        except (OSError, subprocess.SubprocessError) as exc:
            last = "探测失败：%s" % exc
            continue
        blob = (proc.stderr or b"") + b"\n" + (proc.stdout or b"")
        reason = ""
        for status, why in (
                (b"NT_STATUS_LOGON_FAILURE", "凭据失效（系统登录密码改过会连带影响），点上面的按钮重新授权一次"),
                (b"NT_STATUS_ACCESS_DENIED", "被拒绝访问（该账号不在共享的 valid users 里）"),
                (b"NT_STATUS_BAD_NETWORK_NAME", "私有 smbd 里没有 %s 共享（共享段没生成或没被加载）" % users_map.HYPER_SHARE),
                (b"NT_STATUS_CONNECTION_REFUSED", "SMB 服务没在监听"),
                (b"NT_STATUS_HOST_UNREACHABLE", "连不上 SMB 服务")):
            if status in blob:
                reason = why
                break
        if reason:
            last = reason
            continue
        if proc.returncode:
            last = "SMB 连接失败（返回码 %d）" % proc.returncode
            continue
        return True, ""
    return False, (last or "SMB 服务没在监听")


def _app_user():
    """本应用运行时落盘用的系统账号（share.conf 的 force user 要用它）。"""
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return os.environ.get("TRIM_USERNAME", "mike-hyper")


def migrate_account_data(uid):
    """把「账号层目录」里的 device/ 挪到该用户的数据根下（去掉账号那一级）。

    同卷是 rename，秒级；跨卷才会真搬。目标已有数据时拒绝，避免覆盖。
    迁移完由调用方再跑 sync_storage_to_identity() 让配置跟上。
    """
    # 备份根以该用户的备份设置为准；users_map.data_root() 只是文件管理列表
    # 的第一项，副账号可能把它设成下载目录，不能拿来当备份根。
    try:
        import user_settings
        target_root = str(user_settings.backup_root(uid) or "").rstrip("/")
    except Exception:
        target_root = ""
    if not target_root:
        target_root = users_map.data_root(uid)
    if not target_root:
        return False, "该用户还没配数据根"
    try:
        with open(os.path.join(VAR_DIR, "lyra-storage.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return False, "读不到当前存储配置"
    old_root = str(cfg.get("localRoot") or "")
    old_folder = str(cfg.get("accountFolder") or "")
    if not old_root:
        return False, "读不到当前存储配置"
    if not old_folder:
        # 配置已经对齐成「无账号层」时，旧目录还留在原地（例如升级后先重启过）。
        # 按 accountKey 前 8 位反查，唯一命中才继续，避免猜错目录。
        suffix = str(cfg.get("accountKey") or "")[:8]
        cands = []
        if suffix:
            try:
                cands = [n for n in os.listdir(old_root)
                         if n.startswith("小米账号-") and n.endswith("-" + suffix)
                         and os.path.isdir(os.path.join(old_root, n))]
            except OSError as e:
                return False, "读不到旧数据根：%s" % e
        if len(cands) != 1:
            return True, "已经是无账号层布局，无需迁移"
        old_folder = cands[0]
    src = os.path.join(old_root, old_folder, "device")
    dst = os.path.join(target_root, "device")
    if os.path.realpath(src) == os.path.realpath(dst):
        return True, "路径相同，无需迁移"
    if not os.path.isdir(src):
        return True, "旧目录不存在，无需迁移"
    try:
        os.makedirs(target_root, exist_ok=True)
    except OSError as e:
        return False, "建目标目录失败：%s" % e
    if os.path.isdir(dst) and os.listdir(dst):
        return False, "目标 %s 已有数据，为免覆盖已中止；请先人工确认" % dst
    try:
        if os.path.isdir(dst):
            os.rmdir(dst)          # 空的 device 目录先让开
        shutil.move(src, dst)
    except OSError as e:
        return False, "迁移失败：%s" % e
    try:
        os.rmdir(os.path.dirname(src))   # 顺手清掉空的账号层目录
    except OSError:
        pass
    return True, "已把 %s 迁到 %s" % (src, dst)


def sync_storage_to_identity(force_write=False):
    """把主实例存储配置对齐到**身份目录的 account_uid**（唯一权威）。

    为什么以 identity 为准：DFS 启动时用 <identity>/account-uid.json 重算
    accountKey，配置里对不上就直接 "File service belongs to another account"
    整个文件共享/备份不可用。所以这里只做单向对齐，绝不反向改身份。

    登录账号和身份不一致时（换号登录、身份没重建），这里只报错不动配置，
    免得把 B 账号的数据写进 A 账号的目录。换号需要重建身份并重启 KCP 子服务。

    2026-12-27：SMB 密码不再落进 lyra-storage.json（那是 DFS 运行时配置，
    不该带密钥）；这里只写一个指向 users/<uid>/profile.json 的 smbProfile 路径，
    密码由 ManagedStorage 读 profile 里的 smb.password。force_write=True 用于
    用户改了密码后强制刷新文件 mtime，让运行时按新指纹重新加载。
    """
    uid_file = os.path.join(VAR_DIR, "lyra-identity", "account-uid.json")
    try:
        ident_uid = str(json.load(open(uid_file, encoding="utf-8")).get("account_uid") or "").strip()
    except (OSError, ValueError):
        return False, "读不到身份目录的 account_uid"
    if not ident_uid.isdigit():
        return False, "身份目录 account_uid 不合法"
    key = _backup_account_key(ident_uid)
    folder = _account_folder_name(ident_uid, key)
    # 多用户改造：该小米账号一旦绑定了 fnOS 用户、且管理员给它配了备份根，
    # 就走「每用户一个根、去掉账号层」的布局（DFS 根 /XiaomiStorage/backups，
    # 落盘 <备份根>/device/）。没配备份根时保持原来的账号目录布局，升级零影响。
    hit = users_map.find_by_xiaomi(key)
    root = ""
    if hit:
        try:
            import user_settings
            root = str(user_settings.backup_root(hit["uid"]) or "").rstrip("/")
        except Exception:
            root = ""
        if not root:
            root = users_map.data_root(hit["uid"])
    smb_cfg = users_map.smb(hit["uid"]) if hit else None
    path = os.path.join(VAR_DIR, "lyra-storage.json")
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return False, "缺少 lyra-storage.json，请先完成小米账号登录"
    existing_root = str(data.get("localRoot") or "").strip().rstrip("/")
    if root:
        target_root = root
    elif (existing_root and os.path.isdir(existing_root)
          and (not hit or backup_info._owned_by(existing_root, hit["uid"]))):
        # 升级兼容：已有 localRoot 仍可用就保留，不把老用户的数据切走。
        target_root = existing_root
    else:
        target_root = backup_info.user_container(hit["uid"] if hit else "")
    target_folder = "" if root else folder
    want_user = (smb_cfg or {}).get("user") or data.get("user")
    want_pass = (smb_cfg or {}).get("password") or ""
    want_profile = ""
    if hit and want_pass:
        want_profile = os.path.join(VAR_DIR, "users", str(hit["uid"]), "profile.json")
    elif data.get("smbProfile"):
        want_profile = data.get("smbProfile")
    # 共享名固定 HYPER_SHARE = XiaomiStorage（小米生态按名字接入）。
    # 段由应用按用户写在 shares/<uid>.conf，经 smb-xiaomi.conf include 进来，
    # 不写 <uid>.share.conf（那里 share_service 每次重建都会抹掉，实测 1→0）。
    # 所以绝不继承映射表里的历史值（老值是 hyper）。
    want_share = users_map.HYPER_SHARE
    if (data.get("accountKey") == key and data.get("accountFolder") == target_folder
            and data.get("localRoot") == target_root and data.get("user") == want_user
            and "password" not in data and data.get("smbProfile") == want_profile
            and data.get("share") == want_share and not force_write):
        return True, ""      # 已经对齐
    if not want_user or not (want_pass or data.get("password")):
        return False, "该账号还没有 SMB 凭据：请管理员在「用户映射」里补齐"
    try:
        os.makedirs(os.path.join(target_root, target_folder, "device") if target_folder
                    else os.path.join(target_root, "device"), exist_ok=True)
    except OSError as e:
        return False, "建备份目录失败：%s" % e
    data["accountKey"] = key
    data["accountFolder"] = target_folder
    data["localRoot"] = target_root
    data["directory"] = "backups"
    data["user"] = want_user
    # 密码只留在 users/<uid>/profile.json；运行时配置里只放路径指针。
    # 没有绑定用户的老配置（want_profile 为空）才保留内联 password 兼容。
    if want_profile:
        data.pop("password", None)
        data["smbProfile"] = want_profile
    else:
        data["password"] = want_pass or data.get("password")
    data["share"] = want_share
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as e:
        return False, "写入存储配置失败：%s" % e
    _relink_projection()
    _notify_runtime({"action": "reload-storage"})
    return True, ""


def _ensure_storage_config(uid, xuid, name=""):
    """全新安装首次登录：lyra-storage.json 缺失时按当前绑定初始化。

    2026-12-28 P0：以前登录绑定读 lyra-storage.json 的 accountKey，而该文件又只能由
    已绑定的 sync_storage_to_identity 生成，新装扫码成功却既没绑定也没配置，
    开关文件共享一直报「缺少 lyra-storage.json」。这里打破循环依赖：
    2026-12-30 P0：界面删掉「我的 SMB 凭据」面板后，新装主账号没有任何入口
    生成 SMB 凭据 → 私有 smbd 的 passdb 里没有该用户。现在先确保凭据存在
    （账号=fnOS 用户名，密码应用生成），再按 users/<uid>/profile.json 生成配置。
    """
    path = os.path.join(VAR_DIR, "lyra-storage.json")
    if not xuid:
        return True, ""
    if os.path.isfile(path):
        # 已有配置：顺手补一次 SMB 凭据（失败不阻断，启动对账还会再补）。
        try:
            _ensure_user_smb(uid, name)
        except Exception:
            pass
        return True, ""
    uid = str(uid or "")
    row = users_map.get(uid) or {}
    uname = str(name or row.get("username") or "").strip()
    sok, swhy = _ensure_user_smb(uid, uname)
    if not sok:
        return False, swhy
    try:
        import user_settings
        root = str(user_settings.backup_root(uid) or "").rstrip("/")
    except Exception:
        root = ""
    if not root:
        root = users_map.data_root(uid)
    if not root:
        # 新安装默认落在应用 share 下；系统授权目录只用于文件管理投影，不再当备份根。
        root = backup_info.user_container(uid)
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        pass
    smb_cfg = users_map.smb(uid)
    if smb_cfg and smb_cfg.get("user") and smb_cfg.get("password"):
        cfg = {
            "user": smb_cfg["user"],
            "port": 1445,
            "share": users_map.HYPER_SHARE,
            "directory": "backups",
            "localRoot": root,
            "accountKey": _backup_account_key(xuid),
            "accountFolder": "",
            "enabled": fs_share_enabled(),
            "smbProfile": os.path.join(VAR_DIR, "users", uid, "profile.json"),
        }
        try:
            paths.atomic_write_text(path, json.dumps(cfg, ensure_ascii=False, indent=2), 0o600)
        except OSError as exc:
            return False, "写入存储配置失败：%s" % exc
        return True, ""
    return False, "该用户还没有 SMB 凭据"


def _ensure_identity(xuid):
    """全新安装首次登录：补出应用私有 lyra-identity（device-hash / account-uid 等）。

    这些文件以前只在老机上从澎湃备份拷过来；新装永远缺 → 云端目录报
    「该账号缺少 identity 目录」，sync_storage_to_identity 也读不到 account_uid。

    2026-12-30 修：不再只认「文件存在」，改为校验 account-uid 绑定、device-hash
    长度与 signing-key 类型（与副账号同一套检查）；不健康时失败，不静默继续。
    """
    ident = os.path.join(VAR_DIR, "lyra-identity")
    if not str(xuid or "").isdigit():
        return False, "缺少合法的小米账号 userId"
    ok, why = _identity_core_ok(ident, xuid)
    if ok:
        return True, ""
    if os.path.isdir(ident) and not os.path.islink(ident):
        try:
            has_files = bool(os.listdir(ident))
        except OSError:
            has_files = True
        if has_files:
            return False, "identity 不完整或不属于该账号：%s" % why
    tool = os.path.join(APP_DIR, "tools", "lyra-identity-init.py")
    if not os.path.isfile(tool):
        return False, "缺少 lyra-identity-init.py"
    py = "/var/apps/python312/target/bin/python3"
    if not os.path.isfile(py):
        py = sys.executable
    env = dict(os.environ, VAR_DIR=VAR_DIR)
    try:
        r = subprocess.run([py, tool, str(xuid)], env=env, capture_output=True,
                           text=True, timeout=20)
        if r.returncode == 0:
            ok, why = _identity_core_ok(ident, xuid)
            if not ok:
                return False, "identity 校验失败：%s" % why
            return True, ""
        detail = (r.stderr or r.stdout or "").strip()
        return False, (detail.splitlines()[-1][:160] if detail else "identity 生成失败")
    except Exception as exc:
        return False, "生成 identity 失败：%s" % str(exc)[:160]


def _pid_alive(path):
    """pidfile 存活判定（含 /proc cmdline 兜底，防 PID 复用误判）。"""
    try:
        pid = int((open(path).read() or "0").strip() or 0)
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def account_subservice(key):
    """副账号轻量子服务（KCP + mDNS）是否真的在跑。"""
    d = os.path.join(VAR_DIR, "accounts", str(key or "")[:8])
    return {"kcp": _pid_alive(os.path.join(d, "kcp.pid")),
            "mdns": _pid_alive(os.path.join(d, "mdns.pid"))}


def backup_accounts_view():
    st = account_status()
    uid = str(st.get("userId") or "")
    key = _backup_account_key(uid) if uid.isdigit() else ""
    items = load_backup_accounts()
    # 账号列表只给「属于自己的」：绑到本 fnOS 用户的，或数据已经落在本用户容器里的。
    # 全局 backup-accounts.json 里带着每个账号的备份份数，不过滤会跨用户泄露。
    scope = backup_info.get_scope()
    if scope:
        try:
            owner_of = {k: v.get("uid") for k, v in users_map.account_bindings().items()}
        except Exception:
            owner_of = {}
        cont = backup_info.user_container(scope)
        keep = []
        for x in items:
            k = x.get("accountKey") or ""
            folder = str(x.get("folder") or "")
            mine = owner_of.get(k) == scope
            has_data = bool(folder) and os.path.isdir(os.path.join(cont, folder))
            if mine or has_data:
                keep.append(x)
        items = keep
    for x in items:
        x["current"] = bool(key) and x.get("accountKey") == key
        # 端口与子服务状态给 UI 用：能看到「启用同时在线的账号到底跑没跑起来」，
        # 不用 SSH 进去看 pid 文件。smbPassword/smbUser 是已废弃字段，不回显。
        x.pop("smbPassword", None)
        x.pop("smbUser", None)
        x.pop("smbEnabled", None)
        if x.get("multiEnabled"):
            x["subservice"] = account_subservice(x.get("accountKey"))
        prov = _read_provision_status(x.get("accountKey"))
        if prov:
            x["provision"] = prov
    items.sort(key=lambda x: x.get("lastAt") or "", reverse=True)
    active = storage_account_folder()
    for x in items:
        x["active"] = bool(active) and x.get("folder") == active
    if scope:
        # 本机同一时间只登录一个小米账号（单活）。如果它不属于当前 fnOS 用户，
        # 就不要把他的 userId / displayName 漏出去，只告诉前端「不是你的账号」。
        owner_uid = ""
        try:
            owner_uid = str((users_map.account_bindings().get(key) or {}).get("uid") or "")
        except Exception:
            owner_uid = ""
        foreign = bool(uid) and owner_uid != scope
        if foreign:
            uid, key = "", ""
        return {"ok": True, "loggedIn": bool(st.get("loggedIn")),
                "userId": uid, "displayName": "" if foreign else (st.get("displayName") or ""),
                "accountKey": key, "foreignAccount": foreign,
                "activeFolder": active, "container": backup_info._container_dir(),
                "accounts": items}
    return {"ok": True, "loggedIn": bool(st.get("loggedIn")), "userId": uid,
            "displayName": st.get("displayName") or "", "accountKey": key,
            "activeFolder": active, "container": HYPER_CONTAINER,
            "accounts": items}


def account_logout(scope_uid=None, admin=False):
    """退出小米账号。

    scope_uid 绑的是副账号 → 只退这一个副账号，不动主账号与其它副账号。
    其余情况（主账号、本机所有者）→ 整机登出，连带关闭副账号 SMB 共享。

    2026-12-28 修 P1#6：以前不管谁点「退出」都发一条不带 userId 的 loggedIn:false，
    HC 按老语义把主账号 + 所有副账号会话一起清掉，普通用户能把管理员踢下线。
    """
    try:
        cur = HC.call("interconnect.getAccountStatus", {}, timeout=6)
        primary = str(cur.get("userId") or "") if cur.get("loggedIn") else ""
    except Exception:
        primary = ""
    target = _user_account_uid(scope_uid)
    # 管理员/本机所有者保留整机登出（运维口径）；普通用户只能退自己绑的那个副账号
    if target and target != primary and not admin:
        res = HC.call("interconnect.syncAccount",
                      {"loggedIn": False, "userId": target}, timeout=10)
        try:
            shutil.rmtree(os.path.join(HC_ACCOUNT_DIR, "accounts", target),
                          ignore_errors=True)
        except Exception:
            pass
        # 只清掉这个账号名下的设备，别动别人的
        try:
            HC.devices_cache = [d for d in (HC.devices_cache or [])
                                if str(d.get("accountUid") or "") != target]
        except Exception:
            pass
        return {"ok": "_error" not in res, "error": res.get("_error", ""),
                "userId": target, "scope": "secondary"}

    res = HC.call("interconnect.syncAccount", {"loggedIn": False}, timeout=10)
    for fn in ("session.json", "lv2-cert.pem", "device-cert.pem"):
        try:
            os.remove(os.path.join(HC_ACCOUNT_DIR, fn))
        except FileNotFoundError:
            pass
        except Exception:
            pass
    HC.devices_cache = []
    try:
        sync_secondary_smb_state()      # 主账号退出 → 副账号 SMB 一并关闭
    except Exception:
        pass
    return {"ok": "_error" not in res, "error": res.get("_error", ""),
            "scope": "primary"}


# ---------- 妙播 本机声卡（ALSA）枚举 / 校验 / 配置 ----------
def _run_cmd(argv, timeout=4):
    return subprocess.run(argv, capture_output=True, text=True,
                          timeout=timeout, check=False)


def _current_audio_config():
    try:
        with open(MIXPLAY_CONFIG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        ls = cfg.get("local_speaker") if isinstance(cfg, dict) else {}
        return ls if isinstance(ls, dict) else {}
    except Exception:
        return {}


def enumerate_audio_devices():
    """只列 aplay -l 实际存在的播放设备，不再硬拼 DEV=0。"""
    devices = []
    seen = set()
    warnings = []

    def add(value, label, kind="alsa"):
        value = (value or "").strip()
        if not value or value in seen:
            return
        seen.add(value)
        devices.append({"value": value, "label": label or value, "kind": kind})

    try:
        out = _run_cmd(["aplay", "-l"], 3).stdout or ""
        for m in re.finditer(
                r"^card\s+(\d+):\s+(\S+)\s+\[([^\]]+)\],\s+device\s+(\d+):\s+([^\[]+)\[([^\]]+)\]",
                out, re.M):
            _, short, long_name, dev, dev_desc, dev_short = m.groups()
            if short in ("pcsp",):
                continue
            label = "%s — %s / %s（DEV=%s）" % (
                short, long_name.strip(), dev_short.strip(), dev)
            add("plughw:CARD=%s,DEV=%s" % (short, dev), label, "pcm")
    except Exception as e:
        warnings.append("aplay -l 不可用：%s" % e)

    # 只有 aplay -L 明确列出 default，且当前确实能打开时才保留。
    try:
        listed = _run_cmd(["aplay", "-L"], 3).stdout or ""
        if re.search(r"(?m)^default\s*$", listed):
            ok, _ = validate_audio_device("default")
            if ok:
                devices.insert(0, {"value": "default",
                                   "label": "default — ALSA 系统默认声卡",
                                   "kind": "alsa"})
                seen.add("default")
    except Exception as e:
        warnings.append("default 检测失败：%s" % e)

    local = _current_audio_config()
    current_devices = [str(x) for x in (local.get("devices") or [])
                       if str(x).strip()] or ([str(local.get("device"))] if local.get("device") else [])
    cur = current_devices[0] if current_devices else (
        devices[0]["value"] if devices else "")
    return {"ok": True, "devices": devices, "current": cur,
            "current_devices": current_devices,
            "default": cur, "warnings": warnings}


def save_miplay_name(name):
    """只改 妙播 config.json 的 local_speaker.airplay_name。"""
    n = str(name or "").strip()
    if not n or len(n) > 48 or any(c in n for c in "\r\n\t"):
        return False, "名称需为 1–48 字符且不能含换行/制表符"
    try:
        os.makedirs(MIXPLAY_CONF_DIR, exist_ok=True)
        cfg = {}
        if os.path.isfile(MIXPLAY_CONFIG):
            with open(MIXPLAY_CONFIG, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict):
                cfg = {}
        ls = cfg.get("local_speaker")
        ls = dict(ls) if isinstance(ls, dict) else {}
        ls["airplay_name"] = n
        ls.setdefault("enabled", True)
        ls.setdefault("device", "default")
        ls.setdefault("channel_mode", "stereo")
        cfg["local_speaker"] = ls
        tmp = "%s.tmp.%d" % (MIXPLAY_CONFIG, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, MIXPLAY_CONFIG)
    except Exception as e:
        err = "写入 %s 失败：%s" % (MIXPLAY_CONFIG, e)
        write_user_error(err)
        return False, err
    return True, ""


def ensure_default_mixplay_name():
    """旧配置里固定为“澎湃互联-NAS”时，迁移成 NAS 主机名。"""
    try:
        if not os.path.isfile(MIXPLAY_CONFIG):
            return
        with open(MIXPLAY_CONFIG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        ls = cfg.get("local_speaker") if isinstance(cfg, dict) else {}
        name = (ls or {}).get("airplay_name") or ""
        if not name or name == "澎湃互联-NAS":
            save_miplay_name(default_mixplay_name())
    except Exception:
        pass


def validate_audio_device(device):
    """校验 device 是 aplay -D 可识别且能打开的值（零字节写探针），返回 (ok, error)。"""
    d = str(device or "").strip()
    if not d or not AUDIO_DEVICE_RE.match(d):
        return False, "设备名不合法（必须是 default / null / hw:… / plughw:… 形式）"
    try:
        # 零字节 raw 写入：只打开设备不产生声音；--dump-hw-params 需要 WAV 头，不适合做探针。
        r = _run_cmd(["aplay", "-D", d, "-t", "raw", "-f", "cd", "/dev/null"], 6)
    except FileNotFoundError:
        return False, "系统没有 aplay，无法校验设备 %s" % d
    except subprocess.TimeoutExpired:
        return False, "探测设备 %s 超时（可能被其他程序占用）" % d
    if r.returncode != 0:
        detail = ((r.stderr or r.stdout) or "").strip()[-300:]
        return False, "aplay -D %s 打开失败：%s" % (d, detail or "无可用输出设备")
    return True, ""


def write_user_error(message):
    """把错误写到 fnOS 弹窗日志文件，绝不静默。"""
    path = os.environ.get("TRIM_TEMP_LOGFILE", "")
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("妙播 声卡配置失败：%s\n" % message)
    except Exception:
        pass


def save_audio_device(devices, enabled, local_enabled=True, validate=True,
                      skip_validate=()):
    """原子写 妙播 config.json 的 local_speaker；devices 可多选。"""
    if isinstance(devices, str):
        devices = [devices]
    clean = []
    for item in devices or []:
        d = str(item or "").strip()
        if not d or d in clean:
            continue
        if validate and d not in set(skip_validate):
            ok, err = validate_audio_device(d)
            if not ok:
                write_user_error(err)
                return False, err
        clean.append(d)
    try:
        os.makedirs(MIXPLAY_CONF_DIR, exist_ok=True)
        cfg = {}
        if os.path.isfile(MIXPLAY_CONFIG):
            with open(MIXPLAY_CONFIG, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict):
                cfg = {}
        ls = cfg.get("local_speaker")
        ls = dict(ls) if isinstance(ls, dict) else {}
        ls["devices"] = clean
        ls["device"] = clean[0] if clean else "default"
        ls["enabled"] = bool(local_enabled)
        ls.setdefault("airplay_name", default_mixplay_name())
        ls.setdefault("channel_mode", "stereo")
        cfg["local_speaker"] = ls
        tmp = "%s.tmp.%d" % (MIXPLAY_CONFIG, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, MIXPLAY_CONFIG)
    except Exception as e:
        err = "写入 %s 失败：%s" % (MIXPLAY_CONFIG, e)
        write_user_error(err)
        return False, err
    return True, ""


def stop_mixplay():
    main = cmd_main_path()
    try:
        r = subprocess.run([main, "mixplay-stop"], capture_output=True,
                           text=True, timeout=30, check=False)
    except Exception as e:
        err = "调用 %s mixplay-stop 失败：%s" % (main, e)
        write_user_error(err)
        return False, err
    if r.returncode != 0:
        err = "妙播 停用失败：%s" % (r.stderr or r.stdout or "").strip()[-200:]
        write_user_error(err)
        return False, err
    return True, ""


def _notify_runtime(payload, sock_path=None):
    """向 DFS 运行时控制套接字发一条命令；失败静默（不影响设置保存）。"""
    sock_path = sock_path or os.path.join(VAR_DIR, "runtime-control.sock")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(3)
            c.connect(sock_path)
            c.sendall((json.dumps(payload) + "\n").encode())
    except OSError:
        pass


def _sync_secondary_storage_for_user(uid, local_root=None, enabled=None):
    """把某个 fnOS 用户下已登记副账号的 lyra-storage.json 同步到最新设置。

    2026-12-30 修：以前改备份根 / 开关文件共享只改主 lyra-storage.json，
    副账号的 localRoot / enabled 永远停在供给时的旧值。
    """
    uid = str(uid or "")
    if not uid:
        return []
    try:
        owner_of = {k: str(v.get("uid") or "")
                    for k, v in users_map.account_bindings().items()}
    except Exception:
        owner_of = {}
    changed = []
    for acc in load_backup_accounts():
        key = str(acc.get("accountKey") or "")
        if not key:
            continue
        bound = owner_of.get(key, "")
        if not bound:
            try:
                bound = str((users_map.find_by_xiaomi(key) or {}).get("uid") or "")
            except Exception:
                bound = ""
        if bound != uid:
            continue
        path = os.path.join(VAR_DIR, "accounts", key[:8], "lyra-storage.json")
        try:
            cfg = json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(cfg, dict):
            continue
        new = dict(cfg)
        if local_root is not None:
            new["localRoot"] = str(local_root).rstrip("/")
            new["accountFolder"] = ""
        if enabled is not None:
            new["enabled"] = bool(enabled)
        if new == cfg:
            continue
        try:
            paths.atomic_write_text(path, json.dumps(new, ensure_ascii=False, indent=2), 0o600)
            changed.append(key)
            _notify_runtime({"action": "reload-storage"},
                            os.path.join(VAR_DIR, "accounts", key[:8], "runtime-control.sock"))
        except OSError:
            pass
    return changed


def fs_share_enabled():
    """本应用的文件共享广播是否开启（lyra-storage.json 的 enabled，缺省 True）。"""
    cfg_path = os.path.join(VAR_DIR, "lyra-storage.json")
    try:
        with open(cfg_path, encoding="utf-8") as f:
            return json.load(f).get("enabled", True) is True
    except Exception:
        return False


def _is_backup_authorized_path(path):
    """授权目录里排除备份根本身及其子孙（防止投影循环、列表误导）。

    不再连根目录的父一起排除：容器布局下 localRoot 就是备份容器本身，
    它的父往往是一整块卷（如 /vol2/1000），一起排除会把同卷下的合法授权目录
    （例如 /vol2/1000/download）整片吞掉，列表看起来像授权全丢了。
    """
    try:
        real = os.path.realpath(path)
        cfg_path = os.path.join(VAR_DIR, "lyra-storage.json")
        cfg = json.load(open(cfg_path, encoding="utf-8"))
        root = os.path.realpath(cfg.get("localRoot") or "")
    except Exception:
        return False
    if not root:
        return False
    return real == root or real.startswith(root.rstrip("/") + "/")


def read_remote_enabled():
    """设备控制开关；缺文件按关闭处理。"""
    try:
        with open(REMOTE_ENABLED_FILE, encoding="utf-8") as f:
            return bool(json.load(f).get("enabled", False))
    except Exception:
        return False


def save_remote_enabled(enabled):
    """设备控制的唯一启停入口：开=启动服务，关=停服务。

    先动服务再落盘：启动失败就不写开关文件，避免「界面开着但服务起不来」。
    """
    if enabled:
        ok, err = remote_start()
        if not ok:
            return False, err
    else:
        try:
            remote_stop()
        except Exception:
            pass
    try:
        tmp = REMOTE_ENABLED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"enabled": bool(enabled)}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, REMOTE_ENABLED_FILE)
    except Exception as e:
        return False, "写入设备控制开关失败：%s" % e
    return True, ("设备控制已开启" if enabled else "设备控制已关闭，侧边栏入口已隐藏")


def read_mcp_enabled():
    """AI 接口（MCP）开关；缺文件按关闭处理。"""
    try:
        with open(MCP_ENABLED_FILE, encoding="utf-8") as f:
            return bool(json.load(f).get("enabled", False))
    except Exception:
        return False


def save_mcp_enabled(enabled):
    """AI 接口开关：开=起监听并确保有秘钥，关=停监听（秘钥保留但端口不再接受请求）。

    和设备控制一样先动服务再落盘：起不来就不写开关文件，避免「界面开着但端口没开」。
    """
    if enabled:
        ok, err = mcp_service.start(VAR_DIR, PORT, local_token=LOCAL_CALL_TOKEN)
        if not ok:
            return False, err
    else:
        try:
            mcp_service.stop()
        except Exception:
            pass
    try:
        tmp = MCP_ENABLED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"enabled": bool(enabled)}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, MCP_ENABLED_FILE)
    except Exception as e:
        return False, "写入 AI 接口开关失败：%s" % e
    return True, ("AI 接口已开启（秘钥 = 管理员权限，别外传）" if enabled else "AI 接口已关闭")


def read_mixplay_enabled():
    """妙播广播服务开关；缺文件按开启处理（兼容老安装）。"""
    try:
        with open(MIXPLAY_ENABLED_FILE, encoding="utf-8") as f:
            return bool(json.load(f).get("enabled", True))
    except Exception:
        return True


def save_mixplay_enabled(enabled):
    try:
        tmp = MIXPLAY_ENABLED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"enabled": bool(enabled)}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, MIXPLAY_ENABLED_FILE)
    except Exception as e:
        return False, "写入妙播开关失败：%s" % e
    return True, ""


def read_fs_broadcast_enabled():
    """文件共享广播开关；它同时决定「文件管理」与「备份信息」两个侧边栏入口。"""
    try:
        with open(os.path.join(VAR_DIR, "lyra-storage.json"), encoding="utf-8") as f:
            return bool(json.load(f).get("enabled", False))
    except Exception:
        return False


def save_fs_broadcast(enabled, uid=None):
    """开关本应用的文件共享广播：关掉后 DFS 不 ready，手机文件管理器不再列出本机。"""
    cfg_path = os.path.join(VAR_DIR, "lyra-storage.json")
    if not os.path.isfile(cfg_path):
        # 老安装或扫码前先点了开关：能按当前绑定补出来就顺手补，别让人卡在死循环里
        xuid = _user_account_uid(uid) if uid else ""
        if xuid and _ensure_storage_config(uid, xuid)[0]:
            pass
        else:
            return False, "缺少 lyra-storage.json，请先完成小米账号登录"
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["enabled"] = bool(enabled)
        tmp = cfg_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, cfg_path)
    except Exception as e:
        return False, "写入存储配置失败：%s" % e
    _notify_runtime({"action": "reload-storage"})
    # 副账号的 enabled 跟着全局开关走（以前只改主配置）。
    try:
        _sync_secondary_storage_for_user(uid, enabled=bool(enabled))
    except Exception:
        pass
    return True, ("文件共享已开启：文件管理器与备份可发现本机" if enabled
                  else "文件共享已关闭：手机文件管理器与备份都不再列出本机")


def save_backup_root(new_path, uid=None):
    """把备份根目录写进 lyra-storage.json（localRoot/directory），影子目录随之迁移。"""
    new_path = (new_path or "").strip().rstrip("/")
    if not new_path.startswith("/") or not re.match(r"^/\S+$", new_path):
        return False, "备份根目录必须是绝对路径"
    if not os.path.isdir(new_path):
        return False, "备份根目录不存在或不是目录"
    try:
        probe = os.path.join(new_path, ".write-test.%d" % os.getpid())
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.unlink(probe)
    except Exception as e:
        return False, "备份根目录不可写：%s" % e
    cfg_path = os.path.join(VAR_DIR, "lyra-storage.json")
    if not os.path.isfile(cfg_path):
        xuid = _user_account_uid(uid) if uid else ""
        if xuid and _ensure_storage_config(uid, xuid)[0]:
            pass
        else:
            return False, "缺少 lyra-storage.json，请先完成小米账号登录"
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
        # 当前多用户布局：每个 fnOS 用户一个备份根，数据直接在 <根>/device。
        # 不再生成「小米账号-…」账号层，也不把账号目录写回配置。
        try:
            os.makedirs(os.path.join(new_path, "device"), exist_ok=True)
        except OSError:
            pass
        cfg["accountFolder"] = ""
        cfg["localRoot"] = new_path
        cfg["directory"] = "backups"   # 虚拟 DFS 前缀，手机侧路径不变
        tmp = cfg_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, cfg_path)
    except Exception as e:
        return False, "写入存储配置失败：%s" % e
    _relink_projection()
    _notify_runtime({"action": "reload-storage"})
    # 副账号的 localRoot 跟着所属 fnOS 用户的备份根走（以前只改主配置）。
    try:
        _sync_secondary_storage_for_user(uid, local_root=new_path)
    except Exception:
        pass
    return True, "已保存；备份根切到 %s（数据落盘 <根>/device，重启应用后 SMB 共享生效）" % new_path


# ── 多用户互传接收目录（2026-12-27）─────────────────────────────────────
# 一个 fnOS 用户绑一个小米账号；HC 按小米账号分目录落盘，Web 按 fnOS 用户读。
# 两边用同一份「fnOS 用户 → 小米账号 → 目录」的表，由 push_receive_dirs() 下发。
def receive_dir_for(uid):
    """该 fnOS 用户的互传接收目录：自己设过就用它，否则默认 share/share/<uid>。"""
    uid = str(uid or "")
    if not uid:
        return RECEIVE_DIR
    try:
        import user_settings
        val = str(user_settings.get(uid, "receiveDir", "") or "").strip()
    except Exception:
        val = ""
    if val.startswith("/"):
        return val.rstrip("/") or val
    default = backup_info.user_receive_dir(uid)
    try:
        os.makedirs(default, exist_ok=True)
    except OSError:
        pass
    return default


def _hc_account_map():
    """小米账号 userId -> accountKey（HC 侧账号列表）。"""
    out = {}
    try:
        res = HC.call("interconnect.listAccounts", {}, timeout=6)
    except Exception:
        res = {}
    for item in (res.get("accounts") or []):
        xu = str(item.get("userId") or "")
        if xu:
            out[xu] = _backup_account_key(xu)
    return out


def receive_dirs_map():
    """fnOS 用户 → 他绑的小米账号 → 接收目录（给 HC 的整表）。"""
    accounts = _hc_account_map()
    key2uid = {k: u for u, k in accounts.items() if k}
    out = {}
    for uid, row in (users_map.load_map() or {}).items():
        xi = row.get("xiaomi") if isinstance(row.get("xiaomi"), dict) else {}
        key = str(xi.get("accountKey") or "")
        if not key:
            continue
        xu = key2uid.get(key)
        if xu:
            out[xu] = receive_dir_for(uid)
    return out


def push_receive_dirs():
    """把每个 fnOS 用户的接收目录下发给 HC（失败只记日志，下次再推）。"""
    dirs = receive_dirs_map()
    if not dirs:
        return False
    try:
        res = HC.call("interconnect.setReceiveDirs", {"dirs": dirs}, timeout=8)
    except Exception:
        return False
    if res.get("_error"):
        write_user_error("接收目录表下发 HC 失败：%s" % res.get("_error"))
        return False
    return True


def _receive_dirs_sync_loop():
    """HC 重启后重新下发接收目录表（设置本身在 Web 侧，HC 只是消费者）。"""
    while True:
        try:
            push_receive_dirs()
        except Exception:
            pass
        time.sleep(300)


def _set_global_receive_dir(new_dir):
    """把全局 RECEIVE_DIR 落盘到 $VAR/env 并热更新 HC 的回落目录。

    HC 的 SessionConfig::receive_dir_for() 在 receive_dirs 表里查不到对端小米账号时
    回落到 download_dir（即这里的 fileTransferSaveDirectory）。「任何人的」模式下
    未绑定账号就落这个目录，所以它必须与管理员（1000）配置的接收目录保持一致。
    """
    global RECEIVE_DIR
    try:
        os.makedirs(VAR_DIR, exist_ok=True)
        lines = []
        if os.path.isfile(ENV_FILE):
            with open(ENV_FILE, "r", encoding="utf-8") as f:
                lines = [ln for ln in f if not ln.startswith("RECEIVE_DIR=")]
        tmp = "%s.tmp.%d" % (ENV_FILE, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines)
            f.write("RECEIVE_DIR=%s\n" % new_dir)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, ENV_FILE)
    except Exception as e:
        err = "写入 %s 失败：%s" % (ENV_FILE, e)
        write_user_error(err)
        return False, err
    RECEIVE_DIR = new_dir
    # HC 支持热更新；Web 自身继续用当前进程，不重启，避免请求被自己掐断。
    res = HC.call("interconnect.setFeatureSetting", {
        "key": "fileTransferSaveDirectory", "value": new_dir}, timeout=8)
    if res.get("_error"):
        # 热更新失败不算保存失败：env 已落盘，下次 HC 启动会按新目录初始化。
        write_user_error("接收目录已保存，但 HC 热更新失败：%s" % res.get("_error"))
    return True, ""


def _bootstrap_receive_dir():
    """启动兜底：env 缺 RECEIVE_DIR 时从管理员(1000)的 receiveDir 补全局。

    1.4.1 时代保存接收目录只写 user_settings 不写 env，升级后全局 RECEIVE_DIR 仍空，
    导致「任何人的」模式下未绑定小米账号回落到 HC 默认目录而非管理员目录。
    这里只补全局 + 落盘 env，不调 HC：HC 连接时 _connect() 会按 RECEIVE_DIR 自动下发
    fileTransferSaveDirectory，无需在此等待连接。
    """
    global RECEIVE_DIR
    if RECEIVE_DIR:
        return
    try:
        import user_settings
        admin_dir = (user_settings.get("1000", "receiveDir") or "").strip()
    except Exception:
        admin_dir = ""
    if not admin_dir:
        return
    try:
        os.makedirs(VAR_DIR, exist_ok=True)
        lines = []
        if os.path.isfile(ENV_FILE):
            with open(ENV_FILE, "r", encoding="utf-8") as f:
                lines = [ln for ln in f if not ln.startswith("RECEIVE_DIR=")]
        tmp = "%s.tmp.%d" % (ENV_FILE, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines)
            f.write("RECEIVE_DIR=%s\n" % admin_dir)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, ENV_FILE)
        RECEIVE_DIR = admin_dir
        app_log("info", "启动兜底：RECEIVE_DIR 未配置，从管理员(1000)接收目录补全局=%s" % admin_dir)
    except Exception as e:
        write_user_error("启动兜底 RECEIVE_DIR 失败：%s" % e)


def save_receive_dir(new_dir, uid=None):
    """更新接收目录并热更新 HC；不重启 Web（否则会掐断当前请求）。

    普通用户按 fnOS 用户各存一份；管理员（1000）保存时额外同步全局 RECEIVE_DIR，
    作为「任何人的」模式下未绑定小米账号的回落目录。
    """
    new_dir = (new_dir or "").strip()
    if not new_dir.startswith("/") or not re.match(r"^/\S+$", new_dir):
        return False, "接收目录必须是绝对路径"
    # 多用户（2026-12-27）：带 uid 就存到该用户自己的设置里，并整表下发给 HC。
    # 只能选自己空间里的目录（/vol<N>/<uid>/…），否则等于把别人的目录收进来。
    if uid:
        if not backup_info._owned_by(new_dir, uid):
            return False, "接收目录要在你自己的空间里（/vol<N>/%s/…）" % uid
    try:
        os.makedirs(new_dir, exist_ok=True)
        probe = os.path.join(new_dir, ".write-test.%d" % os.getpid())
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.unlink(probe)
    except Exception as e:
        err = "接收目录不可写：%s" % e
        write_user_error(err)
        return False, err
    if uid:
        try:
            import user_settings
            user_settings.put(uid, "receiveDir", new_dir.rstrip("/") or new_dir)
        except Exception as e:
            return False, "保存设置失败：%s" % e
        try:
            users_map.add_folder(uid, new_dir)
        except Exception:
            pass
        # 管理员 1000 的目录同时是未绑定账号的回落目录，必须同步给 HC。
        if str(uid) == "1000":
            ok, err = _set_global_receive_dir(new_dir)
            if not ok:
                return False, err
        push_receive_dirs()
        return True, ""
    ok, err = _set_global_receive_dir(new_dir)
    if not ok:
        return False, err
    return True, ""


def save_account_scope(allow):
    """更新 ACCOUNT_SCOPE 并热更新 HC 的账号校验；不重启 Web。

    落盘到 $VAR/env，cmd/main 启动时注入；同时通过 setFeatureSetting 让
    正在运行的 core 立即生效，不必重启应用。
    """
    global ACCOUNT_SCOPE
    scope = (allow or "").strip().lower() if isinstance(allow, str) else ""
    if scope not in ACCOUNT_SCOPE_CHOICES:
        return False, "账号范围只能是 same / all / off"
    try:
        os.makedirs(VAR_DIR, exist_ok=True)
        lines = []
        if os.path.isfile(ENV_FILE):
            with open(ENV_FILE, "r", encoding="utf-8") as f:
                lines = [ln for ln in f
                         if not ln.startswith("ACCOUNT_SCOPE=")
                         and not ln.startswith("ALLOW_DIFFERENT_ACCOUNT=")]
        tmp = "%s.tmp.%d" % (ENV_FILE, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines)
            f.write("ACCOUNT_SCOPE=%s\n" % scope)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, ENV_FILE)
    except Exception as e:
        err = "写入 %s 失败：%s" % (ENV_FILE, e)
        write_user_error(err)
        return False, err
    ACCOUNT_SCOPE = scope
    res = HC.call("interconnect.setFeatureSetting", {
        "key": "accountScope", "value": scope}, timeout=6)
    if res.get("_error"):
        # 热更新失败不算保存失败：env 已落盘，下次 core 启动按新值初始化。
        write_user_error("账号范围已保存，但 HC 热更新失败：%s" % res.get("_error"))
    return True, ""


def restart_mixplay():
    # 妙播已关闭时不拉起子服务，也不算重启失败；调用方按开关决定文案。
    if not read_mixplay_enabled():
        return True, ""
    main = cmd_main_path()
    try:
        r = subprocess.run([main, "mixplay-restart"], capture_output=True,
                           text=True, timeout=45, check=False)
    except Exception as e:
        err = "调用 %s mixplay-restart 失败：%s" % (main, e)
        write_user_error(err)
        return False, err
    if r.returncode != 0:
        err = "妙播 重启失败（%s）：%s" % (r.returncode, (r.stderr or r.stdout or "").strip()[-300:])
        write_user_error(err)
        return False, err
    return True, ""


def restart_broadcast():
    """重启文件共享侧的 mDNS 广播进程；KCP/SMB/妙播不受影响。"""
    script = os.path.join(APP_DIR, "tools", "lyra-broadcast.sh")
    if not os.path.isfile(script):
        err = "缺少广播控制脚本：%s" % script
        write_user_error(err)
        return False, err
    try:
        r = subprocess.run(["bash", script, "restart"], capture_output=True,
                           text=True, timeout=60, check=False)
    except Exception as e:
        err = "调用广播服务重启失败：%s" % e
        write_user_error(err)
        return False, err
    if r.returncode != 0:
        err = "广播服务重启失败（%s）：%s" % (
            r.returncode, (r.stderr or r.stdout or "").strip()[-300:])
        write_user_error(err)
        return False, err
    return True, ""


# ---------- 内置 妙播：内部 API 客户端 + 多输出聚合 ----------
def _mixplay_web_password():
    """读取内置 妙播 内部 Web 密码；仅用于 Bearer 鉴权，绝不回显/写日志。"""
    pw_file = os.path.join(MIXPLAY_CONF_DIR, "web_password")
    try:
        with open(pw_file, "r", encoding="utf-8") as f:
            pw = f.read().strip()
        if pw:
            return pw
    except Exception:
        pass
    # 兜底：从 config.json 读取（妙播 亦支持 web_password 字段）
    try:
        with open(MIXPLAY_CONFIG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        pw = str((cfg or {}).get("web_password", "") or "").strip()
        if pw:
            return pw
    except Exception:
        pass
    return ""


def _mixplay_internal_api(path, method="GET", payload=None, timeout=8):
    """调内置 妙播 内部 API（127.0.0.1:MIXPLAY_PORT + Bearer）。

    返回 (ok, data, error)；任何失败都结构化返回，不抛异常、不打印密码/凭证。
    """
    pw = _mixplay_web_password()
    url = "http://127.0.0.1:%d%s" % (int(MIXPLAY_PORT), path)
    headers = {"Accept": "application/json"}
    if pw:
        headers["Authorization"] = "Bearer " + pw
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        data = json.loads(raw.decode("utf-8", "replace"))
        return True, data, ""
    except urllib.error.HTTPError as e:
        # 不读/不打印响应体，避免任何潜在 credential 泄漏
        return False, None, "妙播 内部 API HTTP %d" % e.code
    except Exception as e:
        return False, None, "妙播 内部 API 不可用：%s" % e


def _load_miplay_outputs():
    try:
        with open(MIPLAY_OUTPUTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        outs = data.get("outputs") if isinstance(data, dict) else None
        if isinstance(outs, list):
            return [str(x) for x in outs if str(x)]
    except Exception:
        pass
    return []


def _save_miplay_outputs(outputs):
    """原子写 VAR_DIR/miplay_outputs.json，返回去重后的选择列表。"""
    clean = []
    for x in (outputs if isinstance(outputs, list) else []):
        s = str(x).strip()
        if s and s not in clean:
            clean.append(s)
    os.makedirs(VAR_DIR, exist_ok=True)
    tmp = "%s.tmp.%d" % (MIPLAY_OUTPUTS_FILE, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"outputs": clean}, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, MIPLAY_OUTPUTS_FILE)
    return clean


def _core_homes():
    """Read the did→home map published by the core process (non-secret)."""
    path = os.environ.get("MIKE_MIPLAY_HOMES_FILE") or os.path.join(
        VAR_DIR, "miplay_homes.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _core_miplay_outputs():
    """GET /api/miplay/outputs in core mode: local card + configured targets.

    Reads the same legacy config the core process maps at startup; nothing is
    written here.  Multi-output is unconditional in core mode (no entitlement).
    """
    local_cfg = _current_audio_config()
    local_devices = [str(x) for x in (local_cfg.get("devices") or [])
                     if str(x).strip()] or ([str(local_cfg.get("device"))] if local_cfg.get("device") else [])
    local = {
        "id": "local_speaker",
        "name": local_cfg.get("airplay_name") or default_mixplay_name(),
        "device": ", ".join(local_devices) or "未选择",
        "devices": local_devices,
        "enabled": bool(local_cfg.get("enabled", True)),
        "online": bool(local_cfg.get("enabled", True)),
    }
    result = {
        "ok": True,
        "engine": "core",
        "loggedIn": False,
        "appLoggedIn": os.path.isfile(os.path.join(HC_ACCOUNT_DIR, "session.json")),
        "local": local,
        "speakers": [],
        "selected": [],
        "multiOutputSupported": True,
        "multiOutputReason": "",
        "warning": "",
    }
    selected = _load_miplay_outputs()
    try:
        app_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if app_root not in sys.path:
            sys.path.insert(0, app_root)
        from miplay_core.config import load_config
        cfg = load_config(MIXPLAY_CONFIG)
    except Exception as exc:
        result["selected"] = selected or ["local_speaker"]
        result["warning"] = "读取 core 配置失败：%s" % exc
        return result

    targets = [t for t in cfg.targets if t.enabled and t.did]
    homes = _core_homes()
    speakers = [{
        "id": t.did,
        "did": t.did,
        "name": t.name or t.did,
        "protocol": "xiaomi",
        "online": True,
        "hardware": t.hardware or "",
        "home_id": (homes.get(t.did) or {}).get("home_id", ""),
        "home_name": (homes.get(t.did) or {}).get("home_name", ""),
        "room_name": (homes.get(t.did) or {}).get("room_name", ""),
        "selected": False,
    } for t in targets]
    result["speakers"] = speakers
    token_store = getattr(cfg, "xiaomi_token_store", "") or ""
    result["loggedIn"] = bool(
        getattr(cfg, "xiaomi_cookie", "")
        or (token_store and os.path.isfile(token_store))
    )
    if not selected:
        selected = ["local_speaker"] + [t.did for t in targets]
    sel_set = set(str(x) for x in selected)
    for s in speakers:
        s["selected"] = s["id"] in sel_set
    result["selected"] = selected
    if not result["loggedIn"]:
        result["warning"] = "小米账号未登录，未加载米家音箱"
    return result


def miplay_outputs():
    """GET /api/miplay/outputs —— 聚合内置 妙播 的账号/音箱/Pro 状态。

    未登录 / 未运行 / 无音箱 / 取数失败，一律返回 ok:true + 空 speakers + warning，不抛 500。
    """
    if miplay_engine() == "core":
        return _core_miplay_outputs()
    local_cfg = _current_audio_config()
    local = {
        "id": "local_speaker",
        "name": local_cfg.get("airplay_name") or default_mixplay_name(),
        "device": local_cfg.get("device") or "default",
        "enabled": bool(local_cfg.get("enabled", True)),
        "online": bool(local_cfg.get("enabled", True)),
    }
    result = {
        "ok": True,
        "loggedIn": False,
        "appLoggedIn": os.path.isfile(os.path.join(HC_ACCOUNT_DIR, "session.json")),
        "local": local,
        "speakers": [],
        "selected": [],
        "multiOutputSupported": False,
        "multiOutputReason": MULTI_OUTPUT_UNSUPPORTED_REASON,
        "warning": "",
    }
    selected = _load_miplay_outputs()
    result["selected"] = selected
    ok, data, err = _mixplay_internal_api("/api/setting?need_device_list=true", timeout=8)
    if not ok or not isinstance(data, dict):
        result["warning"] = err or "内置 妙播 暂不可用，未能加载米家音箱"
        return result

    xiaomi = data.get("xiaomi") if isinstance(data.get("xiaomi"), dict) else {}
    result["loggedIn"] = bool(xiaomi.get("has_credentials") or xiaomi.get("cookie"))
    if not result["loggedIn"] and result["appLoggedIn"]:
        result["warning"] = "澎湃互联已登录，但 妙播 播放引擎还未同步；请在小米账号页重新扫码一次"

    status = data.get("status") if isinstance(data.get("status"), dict) else {}
    is_pro = bool(status.get("is_pro", data.get("is_pro", False)))
    result["multiOutputSupported"] = is_pro
    result["multiOutputReason"] = "" if is_pro else MULTI_OUTPUT_UNSUPPORTED_REASON

    speakers = []
    devices = data.get("device_list")
    for d in (devices if isinstance(devices, list) else []):
        if not isinstance(d, dict):
            continue
        did = str(d.get("miotDID") or d.get("did") or d.get("deviceID") or "").strip()
        if not did:
            continue
        protocol = str(d.get("protocol") or "xiaomi").strip()
        if protocol not in ("xiaomi", "airplay", "dlna"):
            protocol = "xiaomi"
        online = d.get("online")
        speakers.append({
            "id": did,
            "did": did,
            "name": str(d.get("name") or did),
            "protocol": protocol,
            "online": True if online is None else bool(online),
            "hardware": str(d.get("hardware") or ""),
            "selected": False,
        })
    result["speakers"] = speakers

    # 首次无本地选择时，用 妙播 group.member_dids 初始化（始终含本机声卡）
    if not selected:
        group = data.get("group") if isinstance(data.get("group"), dict) else {}
        mids = group.get("member_dids") if isinstance(group.get("member_dids"), list) else []
        selected = ["local_speaker"] + [str(x) for x in mids if x]
        result["selected"] = selected
    sel_set = set(str(x) for x in selected)
    for s in result["speakers"]:
        s["selected"] = s["id"] in sel_set

    if not result["loggedIn"]:
        result["warning"] = ("澎湃互联已登录，但 妙播 播放引擎还未同步；请在小米账号页重新扫码一次"
                             if result["appLoggedIn"] else "小米账号未登录，未加载米家音箱")
    elif not speakers:
        result["warning"] = "已登录，但未发现米家音箱（可在 妙播 内刷新设备）"
    return result


def save_miplay_outputs(outputs):
    """POST /api/miplay/outputs —— 保存选择并尽量同步到 妙播 group.member_dids。"""
    try:
        clean = _save_miplay_outputs(outputs)
    except Exception as e:
        return False, [], False, "保存输出选择失败：%s" % e

    # 最小内核没有 Pro/组控接口；选择已落盘，core 的推流目标由自己的配置决定。
    if miplay_engine() == "core":
        homes = _core_homes()
        chosen = [str(x) for x in clean if str(x) != "local_speaker"]
        home_ids = {(homes.get(did) or {}).get("home_id") for did in chosen}
        home_ids.discard("")
        if len(home_ids) > 1:
            return False, clean, True, "不能跨家庭选择：请只保留同一家庭的音箱"
        return True, clean, True, ""

    warning = ""
    multi_ok = False
    ok, data, err = _mixplay_internal_api("/api/setting", timeout=6)
    if ok and isinstance(data, dict):
        status = data.get("status") if isinstance(data.get("status"), dict) else {}
        multi_ok = bool(status.get("is_pro", data.get("is_pro", False)))
        dids = [x for x in clean if x != "local_speaker"]
        if multi_ok:
            # Pro：热更新 妙播 播放组（/api/group/members 不触发重启）
            gok, _gdata, gerr = _mixplay_internal_api(
                "/api/group/members", method="POST",
                payload={"member_dids": dids}, timeout=6)
            if not gok:
                warning = "选择已保存，但同步妙播播放组失败：%s" % gerr
        else:
            warning = "选择已保存，但" + MULTI_OUTPUT_UNSUPPORTED_REASON + "，当前仅本机声卡可播放"
    else:
        warning = "选择已保存到本机，但妙播不可用，未能同步播放组：%s" % (err or "未知错误")
    return True, clean, multi_ok, warning


# 妙播 内核解释器候选：优先 fnOS 自带 python312（manifest 的 install_dep_apps 已声明），
# 不再依赖第三方发行版自带的 venv。
_MIPLAY_PYTHON_CANDIDATES = (
    "/var/apps/python312/target/bin/python3",
    "/var/apps/python312/target/bin/python3.12",
)


def _miplay_venv_python():
    """妙播 内核解释器：fnOS python312 + app/pylibs 里的开源依赖。"""
    for cand in _MIPLAY_PYTHON_CANDIDATES:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    for name in ("python3.12", "python3"):
        for base in ("/usr/bin", "/usr/local/bin"):
            cand = os.path.join(base, name)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return ""


def _miplay_env(root):
    """让 妙播 内核只用包内开源依赖（app/pylibs），并保留原 PYTHONPATH。"""
    env = dict(os.environ)
    parts = [root, os.path.join(root, "pylibs")]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(p for p in parts if p)
    return env


def _miplay_device_list():
    """向米家拉实时音箱列表（含 deviceID）。失败返回 (None, 原因)。"""
    py = _miplay_venv_python()
    if not py:
        return None, "找不到 python3.12 运行时（manifest 的 install_dep_apps 是否装好），无法向米家查询音箱"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if not os.path.isdir(os.path.join(root, "pylibs")):
        return None, "缺少 app/pylibs（开源依赖目录），无法向米家查询音箱"
    try:
        r = subprocess.run([py, "-m", "miplay_core.cli", "devices",
                            "--config", MIXPLAY_CONFIG],
                           capture_output=True, text=True, timeout=60,
                           cwd=root, env=_miplay_env(root), check=False)
    except Exception as e:
        return None, "调用 妙播 设备列表失败：%s" % e
    out = (r.stdout or "").strip()
    start = out.find("[")
    if start < 0:
        tail = (r.stderr or "").strip().splitlines()[-3:]
        return None, "米家设备列表不可用：%s" % (" / ".join(tail) or "无输出")
    try:
        data = json.loads(out[start:])
    except Exception as e:
        return None, "米家设备列表解析失败：%s" % e
    return (data if isinstance(data, list) else []), ""


def sync_miplay_targets():
    """POST /api/miplay/sync-devices —— 把米家实时音箱列表合并进 config.json 的 targets。

    只增不删：新音箱追加，已有条目刷新 device_id/name/hardware，
    use_music_api / default_audio_id / channel_mode 等本机设置原样保留。
    写盘前把 config.json 备份成 config.json.bak_<时间戳>。
    返回 (ok, 新增列表, 错误原因)。
    """
    devices, err = _miplay_device_list()
    if devices is None:
        return False, [], err

    path = MIXPLAY_CONFIG
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:
        return False, [], "读取 妙播 配置失败：%s" % e
    if not isinstance(cfg, dict):
        return False, [], "妙播 配置格式异常"

    targets = cfg.get("targets")
    targets = targets if isinstance(targets, list) else []
    by_did = {}
    for t in targets:
        if isinstance(t, dict):
            did = str(t.get("did") or t.get("id") or "").strip()
            if did:
                by_did[did] = t

    added = []
    changed = False
    for d in devices:
        if not isinstance(d, dict):
            continue
        did = str(d.get("did") or "").strip()
        if not did:
            continue
        name = str(d.get("name") or did).strip()
        device_id = str(d.get("device_id") or "").strip()
        hardware = str(d.get("hardware") or "").strip()
        cur = by_did.get(did)
        if cur is None:
            row = {
                "id": did,
                "did": did,
                "name": name,
                "airplay_name": name,
                "enabled": True,
                "device_id": device_id,
                "hardware": hardware,
                "use_music_api": False,
                "default_audio_id": "",
                "channel_mode": "stereo",
            }
            targets.append(row)
            by_did[did] = row
            added.append({"did": did, "name": name, "hardware": hardware})
            changed = True
            continue
        for key, val in (("name", name), ("airplay_name", name),
                         ("device_id", device_id), ("hardware", hardware)):
            if val and str(cur.get(key) or "") != val:
                cur[key] = val
                changed = True

    if not changed:
        return True, [], ""

    cfg["targets"] = targets
    stamp = time.strftime("%Y%m%d_%H%M%S")
    try:
        if os.path.isfile(path):
            with open(path, "rb") as src, open(path + ".bak_" + stamp, "wb") as dst:
                dst.write(src.read())
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        try:
            st = os.stat(path)
            os.chmod(tmp, st.st_mode & 0o777)
            os.chown(tmp, st.st_uid, st.st_gid)
        except Exception:
            pass
        os.replace(tmp, path)
    except Exception as e:
        return False, [], "写入 妙播 配置失败：%s" % e
    return True, added, ""


# 扫码得到的 userId/passToken，按小米 userId 各存一份（0600）。
# 妙播「米家账号」下拉用它在多个账号之间切换加载（2026-12-27）。
XIAOMI_CRED_DIR = os.path.join(VAR_DIR, "xiaomi-credentials")


def save_xiaomi_cred(cred):
    """把一次扫码得到的 userId/passToken 存下来（不打印、不写日志）。"""
    uid = str((cred or {}).get("userId") or "").strip()
    pt = str((cred or {}).get("passToken") or "").strip()
    if not uid or not pt:
        return False
    try:
        os.makedirs(XIAOMI_CRED_DIR, exist_ok=True)
        path = os.path.join(XIAOMI_CRED_DIR, uid + ".json")
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"userId": uid, "passToken": pt, "at": int(time.time())}, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def load_xiaomi_creds():
    """已保存的账号凭证清单（不含 passToken 明文）。"""
    out = []
    try:
        names = os.listdir(XIAOMI_CRED_DIR)
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(XIAOMI_CRED_DIR, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            continue
        if not isinstance(d, dict) or not d.get("userId") or not d.get("passToken"):
            continue
        out.append({"userId": str(d.get("userId")),
                    "tail": str(d.get("userId"))[-4:],
                    "at": int(d.get("at") or 0)})
    return out


def _miplay_current_account():
    """妙播 config.json 里 xiaomi.cookie 的 userId（没有返回空串）。"""
    try:
        with open(MIXPLAY_CONFIG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        cookie = str(((cfg.get("xiaomi") or {}).get("cookie")) or "")
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "userId":
                return v.strip()
    except Exception:
        pass
    return ""


def _backfill_binding_userids():
    """老绑定补上小米 userId：多用户隔离要靠它判断「这台设备归谁」。"""
    try:
        rows = users_map.view()
    except Exception:
        return 0
    fixed = 0
    for row in rows:
        uid = str(row.get("uid") or "")
        if not uid:
            continue
        try:
            prof = users_map.get(uid) or {}
            xi = prof.get("xiaomi") if isinstance(prof.get("xiaomi"), dict) else {}
            key = str(xi.get("accountKey") or "")
            if not key or xi.get("userId"):
                continue
            xuid = _account_key_userid(key)
            if not xuid:
                continue
            ok, _ = users_map.bind(uid, str(prof.get("username") or ""), key,
                                   str(xi.get("tail") or ""), user_id=xuid)
            if ok:
                fixed += 1
        except Exception:
            continue
    return fixed


def _known_xiaomi_uids():
    """所有已知的小米 userId（HC 主/副账号、备份账号目录、妙播凭证库）。"""
    out = []
    try:
        r = HC.call("interconnect.listAccounts", {}, timeout=6)
        for a in r.get("accounts") or []:
            uid = str(a.get("userId") or "").strip()
            if uid:
                out.append(uid)
    except Exception:
        pass
    for base in (os.path.join(VAR_DIR, "backup-accounts"), XIAOMI_CRED_DIR):
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for name in names:
            path = os.path.join(base, name)
            if name.endswith(".json"):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        uid = str((json.load(f) or {}).get("userId") or "").strip()
                    if uid:
                        out.append(uid)
                except Exception:
                    pass
            elif os.path.isdir(path):
                try:
                    with open(os.path.join(path, "session.json"), "r", encoding="utf-8") as f:
                        uid = str((json.load(f) or {}).get("userId") or "").strip()
                    if uid:
                        out.append(uid)
                except Exception:
                    pass
    seen, rows = set(), []
    for uid in out:
        if uid and uid not in seen:
            seen.add(uid)
            rows.append(uid)
    return rows


def _account_key_userid(account_key):
    """accountKey（sha256 派生的账号标识）→ 小米 userId，找不到返回空串。"""
    key = str(account_key or "")
    if not key:
        return ""
    for uid in _known_xiaomi_uids():
        try:
            if _backup_account_key(uid) == key:
                return uid
        except Exception:
            continue
    return ""


def _main_account_user_id():
    try:
        r = HC.call("interconnect.getAccountStatus", {}, timeout=6)
        return str(r.get("userId") or "") if r.get("loggedIn") else ""
    except Exception:
        return ""


def unbind_mi_account(account_key):
    """解绑一个小米账号（2026-12-27 用户定的口径）：

    1) 注销该账号在小米云端的本机登记（miconnect_retire）；
    2) 退出该小米账号的登录状态（主账号整机登出，副账号只登出它自己）；
    3) 解除 fnOS 账号 ↔ 小米账号 的绑定（备份数据不动）。
    """
    key = str(account_key or "")
    if not key:
        return {"ok": False, "error": "缺少小米账号标识"}
    xuid = _account_key_userid(key)
    retire = {"ok": False, "error": "没找到这个账号的云端会话"}
    try:
        retire = cloud_registration("retire", key, "")
    except Exception as exc:
        retire = {"ok": False, "error": str(exc)[:120]}
    logout = {"ok": False, "error": "没找到这个账号的小米 userId"}
    if xuid:
        try:
            if xuid == _main_account_user_id():
                logout = account_logout()
            else:
                r = HC.call("interconnect.syncAccount",
                            {"loggedIn": False, "userId": xuid}, timeout=10)
                logout = {"ok": "_error" not in r, "error": r.get("_error", "")}
        except Exception as exc:
            logout = {"ok": False, "error": str(exc)[:120]}
    uid = ""
    try:
        uid = users_map.unbind_account(key)
    except Exception as exc:
        return {"ok": False, "error": "解除绑定失败：%s" % exc}
    if not uid and not xuid:
        # 既没有绑定关系、也认不出是哪个小米账号：不要假装成功
        return {"ok": False, "error": "没找到这个小米账号的绑定关系或登录态"}
    # 顺带把妙播凭证库里这个账号也清掉（避免下拉里留一个登不上的账号）
    mp_warn = ""
    if xuid:
        try:
            os.remove(os.path.join(XIAOMI_CRED_DIR, xuid + ".json"))
        except OSError:
            pass
        # 妙播正用着这个账号：登录态一并清掉，否则解绑后它还能拿旧 cookie 继续登录
        try:
            if _miplay_current_account() == xuid:
                ok_mp, mp_warn = clear_miplay_account()
                if not ok_mp:
                    mp_warn = mp_warn or "妙播登录态没清成功"
        except Exception as exc:
            mp_warn = "清理妙播登录态失败：%s" % exc
    try:
        sync_secondary_smb_state()
    except Exception:
        pass
    warn = []
    if not retire.get("ok"):
        warn.append("云端登记没注销成功：%s" % (retire.get("error") or "未知"))
    if not logout.get("ok"):
        warn.append("登录态没退成功：%s" % (logout.get("error") or "未知"))
    if mp_warn:
        warn.append(mp_warn)
    return {"ok": True, "unbound": uid, "userId": xuid,
            "retired": bool(retire.get("ok")), "loggedOut": bool(logout.get("ok")),
            "warning": "；".join(warn),
            "note": "已解绑并退出该小米账号、注销本机在云端的登记；备份数据未删除"}


def miplay_accounts():
    """妙播可选的米家账号：扫过码的账号 + 当前正在加载的那个。

    只回账号尾号与「绑在哪个 fnOS 用户」（昵称），不回任何目录/凭据。
    """
    cur = _miplay_current_account()
    # 当前 config 里的 cookie 也存一份（切换账号后要能切回来）
    try:
        with open(MIXPLAY_CONFIG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        parts = {}
        for part in str(((cfg.get("xiaomi") or {}).get("cookie")) or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k and v:
                parts[k] = v
        if parts.get("userId") and parts.get("passToken"):
            # 只在还没存过的时候回写一次（每次 GET 都写文件没必要）
            if not os.path.isfile(os.path.join(XIAOMI_CRED_DIR, parts["userId"] + ".json")):
                save_xiaomi_cred({"userId": parts["userId"], "passToken": parts["passToken"]})
    except Exception:
        pass
    rows = []
    seen = set()
    for x in load_xiaomi_creds():
        uid = x["userId"]
        seen.add(uid)
        rows.append({"userId": uid, "tail": uid[-4:], "current": uid == cur,
                     "hasCred": True})
    if cur and cur not in seen:
        rows.append({"userId": cur, "tail": cur[-4:], "current": True, "hasCred": True})
    return {"ok": True, "current": cur, "accounts": rows}


def clear_miplay_account():
    """清掉妙播的米家登录态（解绑该账号时用，否则妙播还能拿旧 cookie 继续登录）。"""
    try:
        cfg = {}
        if os.path.isfile(MIXPLAY_CONFIG):
            with open(MIXPLAY_CONFIG, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict):
                cfg = {}
        xi = cfg.get("xiaomi")
        if not isinstance(xi, dict) or not xi.get("cookie"):
            return True, ""
        xi = dict(xi)
        xi.pop("cookie", None)
        cfg["xiaomi"] = xi
        tmp = MIXPLAY_CONFIG + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, MIXPLAY_CONFIG)
    except Exception:
        return False, "清理妙播登录态失败（配置写入）"
    ok, err = restart_mixplay()
    if not ok:
        return False, "妙播登录态已清，但重启失败：%s" % err
    return True, ""


def set_miplay_account(user_id):
    """切换妙播加载的米家账号：写 cookie → 重启 → 按该账号重建音箱列表 → 再重启。"""
    user_id = str(user_id or "").strip()
    cred = None
    for x in load_xiaomi_creds():
        if x["userId"] == user_id:
            break
    else:
        x = None
    path = os.path.join(XIAOMI_CRED_DIR, user_id + ".json") if user_id else ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        cred = {"userId": str(d.get("userId") or ""), "passToken": str(d.get("passToken") or "")}
    except Exception:
        cred = None
    if not cred or not cred["userId"] or not cred["passToken"]:
        return {"ok": False, "error": "这个小米账号还没有保存登录态：请先用它扫码登录一次"}
    try:
        with open(MIXPLAY_CONFIG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}
    cfg["xiaomi"] = dict(cfg.get("xiaomi") or {},
                         cookie="userId=%s; passToken=%s" % (cred["userId"], cred["passToken"]))
    # 音箱列表按账号重建：先清空，后面用该账号的云端设备重新填
    cfg["targets"] = []
    try:
        tmp = MIXPLAY_CONFIG + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, MIXPLAY_CONFIG)
    except Exception:
        return {"ok": False, "error": "写入妙播配置失败"}
    ok, err = restart_mixplay()
    if not ok:
        return {"ok": False, "error": "妙播重启失败：%s" % err}
    # 等妙播起来后拉该账号的音箱
    added = []
    for _ in range(6):
        time.sleep(3)
        try:
            ok2, added, err2 = sync_miplay_targets()
        except Exception as exc:
            ok2, added, err2 = False, [], str(exc)
        if ok2:
            break
    else:
        return {"ok": True, "userId": user_id, "added": added,
                "warning": "账号已切换，但音箱列表没拉到：%s" % (err2 or "未知")}
    return {"ok": True, "userId": user_id, "added": added,
            "message": "已切换米家账号，加载到 %d 台音箱" % len(added or [])}


def sync_account_to_miplay(cred):
    """把 userId/passToken 写入内置 妙播 config.json 的 xiaomi.cookie 并重启子服务。

    只写 cookie（userId=...; passToken=...），不写账号密码；凭证不打印、不写日志。
    返回 (ok, warning)。
    """
    uid = str(cred.get("userId") or "").strip()
    pt = str(cred.get("passToken") or "").strip()
    if not uid or not pt:
        return False, "缺少 userId/passToken，未同步到 妙播"
    cookie = "userId=%s; passToken=%s" % (uid, pt)
    try:
        os.makedirs(MIXPLAY_CONF_DIR, exist_ok=True)
        cfg = {}
        if os.path.isfile(MIXPLAY_CONFIG):
            with open(MIXPLAY_CONFIG, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict):
                cfg = {}
        xiaomi = cfg.get("xiaomi")
        xiaomi = dict(xiaomi) if isinstance(xiaomi, dict) else {}
        xiaomi["cookie"] = cookie
        cfg["xiaomi"] = xiaomi
        tmp = "%s.tmp.%d" % (MIXPLAY_CONFIG, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, MIXPLAY_CONFIG)
    except Exception:
        # 不回显异常内容（可能含配置片段/凭证），只给笼统提示
        return False, "写入 妙播 登录态失败，请检查配置目录权限"

    ok, err = restart_mixplay()
    if not ok:
        return False, "登录态已写入，但 妙播 重启失败：%s" % err
    return True, ""


def sync_account_to_speaker(cred):
    """把账号级 passToken 交给 mh-speaker，换出 micoapi 令牌供音箱推流使用。

    音箱（MiNA）要的是 sid=micoapi 的 serviceToken，而 passToken 是账号级的：
    同一次扫码就能派生，不用为音箱再扫一次。凭证不打印、不写日志。
    返回 (ok, warning)。
    """
    uid = str(cred.get("userId") or "").strip()
    pt = str(cred.get("passToken") or "").strip()
    if not uid or not pt:
        return False, "缺少 userId/passToken，音箱推流未就绪"
    if not os.path.isfile(SPEAKER_BIN):
        return False, "包内没有 mh-speaker，音箱推流未就绪"
    try:
        os.makedirs(SPEAKER_DIR, mode=0o700, exist_ok=True)
        path = os.path.join(SPEAKER_DIR, "pass-token.json")
        tmp = "%s.tmp.%d" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"userId": uid, "passToken": pt}, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        return False, "写入音箱登录态失败，请检查数据目录权限"

    env = dict(os.environ)
    env["MH_MUSIC_DIR"] = SPEAKER_DIR
    try:
        done = subprocess.run(
            [SPEAKER_BIN, "mint", "micoapi"],
            capture_output=True, text=True, timeout=90, env=env,
        )
    except Exception:
        return False, "换音箱令牌超时"
    if done.returncode != 0:
        # 只按错误码给提示，不回显子进程输出（避免任何凭证片段进日志）
        tail = (done.stderr or "").strip()
        if any(code in tail for code in ("70016", "70014", "87001")):
            return False, "音箱令牌未就绪：小米要求重新扫码验证"
        return False, "换音箱令牌失败（账号可能未开通小爱音箱服务）"
    return True, ""


def speaker_stream_running():
    try:
        with open(SPEAKER_PIDFILE, "r", encoding="utf-8") as f:
            pid = int(f.read().strip() or "0")
    except Exception:
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def start_speaker_stream():
    """拉起音箱推流：接收端 PCM 分发口 → live.wav → 云端下发勾选的音箱。

    服务自己不做登录；等到接收端有 PCM 进来，才按界面勾选自动下发。
    返回 (ok, warning)。
    """
    if not os.path.isfile(SPEAKER_BIN):
        return False, "包内没有 mh-speaker"
    if speaker_stream_running():
        return True, ""
    env = dict(os.environ)
    env["MH_MUSIC_DIR"] = SPEAKER_DIR
    env["MH_OUTPUTS"] = os.path.join(VAR_DIR, "miplay_outputs.json")
    # 推流只绑本机 LAN 地址（可用 MH_SPEAKER_BIND 覆盖），不监听 0.0.0.0 与公网 IPv6。
    env["MH_SPEAKER_BIND"] = os.environ.get("MH_SPEAKER_BIND") or local_ipv4() or "127.0.0.1"
    try:
        os.makedirs(SPEAKER_DIR, mode=0o700, exist_ok=True)
        log_path = os.path.join(SPEAKER_DIR, "stream.log")
        log = open(log_path, "ab", buffering=0)
        proc = subprocess.Popen(
            [SPEAKER_BIN, "serve", str(SPEAKER_STREAM_PORT),
             "--pcm", "127.0.0.1:%d" % SPEAKER_FANOUT_PORT],
            stdout=log, stderr=log, env=env, start_new_session=True,
        )
        with open(SPEAKER_PIDFILE, "w", encoding="utf-8") as f:
            f.write(str(proc.pid))
        return True, ""
    except Exception:
        return False, "音箱推流服务启动失败"


def audio_group_ready():
    user = os.environ.get("TRIM_USERNAME", "mike-hyper")
    try:
        return user in grp.getgrnam("audio").gr_mem
    except Exception:
        return False


def mixplay_receive_status(mix_pid):
    """最佳努力地把最近一次接收/播放事件摘要给 UI；不保证精确。"""
    if not mix_pid:
        return "未运行"
    # 新旧两代引擎写不同文件：最小内核写 mixplay-core.log，旧 Python 引擎写
    # mixplay.log。只读「存在且更新」的那个，否则会一直读到早已停更的旧日志，
    # UI 永远停在“等待接收”。
    var_dir = os.environ.get("VAR_DIR", "/var/apps/mike-hyper/var")
    log, log_mtime = None, -1.0
    # 新位置 $VAR/logs 优先，回落旧位置 $VAR 根目录（迁移前的文件）
    for base in (os.environ.get("MH_LOG_DIR") or os.path.join(var_dir, "logs"), var_dir):
        for name in ("mixplay-core.log", "mixplay.log"):
            path = os.path.join(base, name)
            try:
                mtime = os.stat(path).st_mtime
            except OSError:
                continue
            if mtime > log_mtime:
                log, log_mtime = path, mtime
    if log is None:
        return "运行中 · 等待接收"
    try:
        with open(log, "r", encoding="utf-8", errors="replace") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 20000))
            lines = f.read().splitlines()
    except Exception:
        return "运行中 · 等待接收"
    tail = lines[-400:]
    # 最小内核的投流会打印 PCM connected / disconnected；取最后一次出现的
    # 那一个判断当下是否在接收，比匹配文案更可靠。
    connected = disconnected = -1
    for i, line in enumerate(tail):
        if "PCM connected" in line:
            connected = i
        elif "PCM disconnected" in line:
            disconnected = i
    if connected >= 0 and connected > disconnected:
        return "正在接收/播放"
    for line in reversed(tail):
        if any(k in line for k in ("播放中", "开始播放", "接收中", "收到音频", "Session started")):
            return "正在接收/播放"
    return "运行中 · 等待接收"


def pid_of(name):
    """从 $VAR/<name>.pid 读 PID 并做 /proc cmdline 复核。"""
    var = os.environ.get("VAR_DIR", "/var/apps/mike-hyper/var")
    pf = os.path.join(var, name + ".pid")
    try:
        with open(pf) as f:
            pid = int((f.read() or "0").strip() or 0)
    except Exception:
        return 0
    if pid <= 0:
        return 0
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            cmd = f.read().replace(b"\0", b" ").decode("utf-8", "ignore")
    except Exception:
        return 0
    return pid if name in ("web",) or name.replace("-", "") in cmd.replace("-", "") else 0


def core_pid():
    """PID from $VAR/mixplay-core.pid, verified against the core CLI marker."""
    var = os.environ.get("VAR_DIR", "/var/apps/mike-hyper/var")
    pf = os.path.join(var, "mixplay-core.pid")
    try:
        with open(pf) as f:
            pid = int((f.read() or "0").strip() or 0)
    except Exception:
        return 0
    if pid <= 0:
        return 0
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            cmd = f.read().replace(b"\0", b" ").decode("utf-8", "ignore")
    except Exception:
        return 0
    return pid if "miplay_core" in cmd else 0


def miplay_engine():
    """Report the engine that is actually selected/running.

    A temporary ``MIPLAY_ENGINE=core`` switch only restarts the 妙播
    sub-service, not this long-lived web process, so the live core PID takes
    precedence over the web process' startup environment.
    """
    if core_pid() or (os.environ.get("MIPLAY_ENGINE") or "").strip().lower() == "core":
        return "core"
    return "mixplay"


def service_status():
    # HC 状态：已建立控制连接，或 socket 就绪且进程在跑（Web 后端是懒连接）
    hc_running = 1 if (HC.sock is not None or os.path.exists(HC_SOCKET)) else 0
    web_port = False
    try:
        t = socket.create_connection(("127.0.0.1", PORT), timeout=1)
        t.close()
        web_port = True
    except Exception:
        pass
    engine = miplay_engine()
    mix_pid = core_pid() if engine == "core" else pid_of("mixplay")
    mp_port = False
    try:
        check_port = 18821 if engine == "core" else int(MIXPLAY_PORT)
        t = socket.create_connection(("127.0.0.1", check_port), timeout=1)
        t.close()
        mp_port = True
    except Exception:
        pass
    return {
        "version": VERSION,
        "engine": engine,
        "uptime_s": int(time.time() - START_TIME),
        "web": {"running": 1 if web_port else 0, "port": PORT, "listen": WEB_BIND},
        "hyperconnect": {"running": hc_running, "socket": HC_SOCKET,
                         "receive_dir": receive_dir_for(backup_info.get_scope()),
                         "scope": ACCOUNT_SCOPE,
                         "error": HC.last_error},
        "mixplay": {"running": 1 if (mix_pid or mp_port) else 0,
                    "engine": engine,
                    "pid": mix_pid,
                    "port": 18821 if engine == "core" else int(MIXPLAY_PORT),
                    "bind": "127.0.0.1",
                    "receive_status": mixplay_receive_status(mix_pid),
                    "device": _current_audio_config().get("device", "default"),
                    "enabled": read_mixplay_enabled()},
        "audio": {"group_ready": audio_group_ready(), "device": _current_audio_config().get("device", "default")},
        "gateway": {"panel": "/app/mike-hyper", "socket": "app.sock"},
    }


def _mdns_process_running():
    """主 mDNS 广播进程是否在跑（只认 PID 文件 + /proc 命令行，不猜）。"""
    try:
        with open(os.path.join(VAR_DIR, "lyra-mdns.pid"), encoding="utf-8") as f:
            pid = int((f.read() or "0").strip() or 0)
        if pid <= 0:
            return False
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            cmd = f.read().replace(b"\0", b" ").decode("utf-8", "ignore")
        return "mdns_advertiser.py" in cmd
    except (OSError, ValueError):
        return False


def mdns_discovery_diagnostics():
    """从 lyra-mdns.log 汇总发现/协助广播的最近状态，供设置页只读诊断卡片。"""
    events = []
    raw = ""
    # 正常运行写 MH_LOG_DIR（默认 VAR_DIR/logs）；独立启动脚本可能落 VAR_DIR 根，两处都找。
    for log_path in (os.path.join(LOGS_DIR, "lyra-mdns.log"),
                     os.path.join(VAR_DIR, "lyra-mdns.log")):
        try:
            with open(log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 256 * 1024))
                raw = f.read().decode("utf-8", "replace")
            break
        except OSError:
            continue
    for line in raw.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("event"), str):
            events.append(obj)
    last = {}
    for ev in events:
        last[ev["event"]] = ev
    peers = {}
    recent = []
    for ev in events:
        name = ev["event"]
        if name == "assist_peer_verified":
            key = ev.get("host") or ev.get("source") or ""
            peers[key] = {
                "host": ev.get("host") or "",
                "source": ev.get("source") or "",
                "time": ev.get("time_unix") or 0,
            }
        if name in ("assist_peer_unreachable", "assist_rejected", "assist_send_failed",
                    "assist_announce_rejected", "mdns_directed_failed"):
            recent.append({k: ev.get(k) for k in
                           ("time_unix", "event", "host", "source", "target", "type", "error")
                           if ev.get(k) is not None})
    assist_targets = load_assist_targets()
    proxy = load_proxy_settings()
    return {
        "running": _mdns_process_running(),
        "log_available": bool(raw),
        "assist": {
            "enabled": load_assist_broadcast(),
            "targets": len(assist_targets),
            "peer_count": len(peers),
            "peers": list(peers.values())[-10:],
        },
        "assist_reach_port": proxy.get("assistReachPort") or 1445,
        "last_started": last.get("mdns_started"),
        "last_announced": last.get("mdns_announced"),
        "last_assist_updated": last.get("mdns_assist_updated"),
        "recent_events": recent[-10:],
    }


def camera_status_summary(uid):
    """顶部状态条用：监控是否开着、go2rtc 是否在跑、有几个镜头在录。"""
    try:
        st = camera_view(uid)
    except Exception:
        return {"enabled": False, "running": False, "recording": 0, "cameras": 0}
    cams = st.get("cameras") or []
    recording = sum(1 for c in cams for l in (c.get("lenses") or [])
                    if (l.get("status") or {}).get("recording"))
    return {
        "enabled": bool(st.get("enabled", True)),
        "running": bool((st.get("status") or {}).get("go2rtcRunning")),
        "recording": recording,
        "cameras": len(cams),
    }


def list_received(receive_dir=None):
    """列出接收目录里的文件。不传就回到全局 RECEIVE_DIR（旧行为）。"""
    out = []
    roots = [receive_dir or RECEIVE_DIR]
    seen = set()
    for root in roots:
        if not root or root in seen or not os.path.isdir(root):
            continue
        seen.add(root)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")][:]
            for fn in filenames:
                if fn.startswith("."):
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    st = os.stat(p)
                    out.append({"name": fn, "path": p, "size": st.st_size,
                                "mtime": int(st.st_mtime)})
                except Exception:
                    pass
            if len(out) >= 500:
                break
        if len(out) >= 500:
            break
    out.sort(key=lambda x: -x["mtime"])
    return out[:500]


# 互传 / 妙播暂时只对管理员开放（2026-12-26 用户拍板）。
# 原因：这两个功能跑在「本机当前登录的那一个小米账号」的会话上，不按 fnOS 用户分，
# 普通用户打开就等于看到别人账号的设备。前端已经隐藏入口，这里再兜一层接口拦截。
_ADMIN_ONLY_API_PREFIX = ("/api/devices", "/api/transfers", "/api/ping", "/api/refresh",
                          "/api/send", "/api/audio", "/api/miplay", "/api/hcsettings")

# 只读也放给所有人（2026-12-27 用户拍板）：妙播页所有用户都能看，只有管理员能改。
# 写操作（保存输出设备、改显示名、同步设备）仍不在 _POST_USER_ALLOWED 里 → 403。
_READ_ONLY_FOR_ALL = ("/api/miplay/outputs", "/api/audio/devices")


def _admin_only_api(path):
    return str(path or "").startswith(_ADMIN_ONLY_API_PREFIX)


# ── 监控存储（go2rtc 拉流）─────────────────────────────────────────────
def _camera_status_raw():
    """读录制守护写的状态快照；没有就返回空 dict（页面照常显示配置）。"""
    try:
        with open(os.path.join(VAR_DIR, "camera", "status.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _xiaomi_mac_map(account_id, region):
    """从本机 go2rtc 的小米设备列表里取 did → MAC 映射（只读本地，不连云端）。"""
    out = {}
    try:
        url = "http://127.0.0.1:1984/api/xiaomi?id=%s&region=%s" % (
            urllib.parse.quote(str(account_id)), urllib.parse.quote(str(region or "cn")))
        with urllib.request.urlopen(url, timeout=10) as r:
            data = json.load(r)
    except Exception:
        return out
    for src in (data.get("sources") or []):
        u = urllib.parse.urlparse(src.get("url") or "")
        qs = urllib.parse.parse_qs(u.query)
        did = (qs.get("did") or [""])[0]
        m = re.search(r"mac\s*[:=]\s*([0-9A-Fa-f:\-]{12,17})", str(src.get("info") or ""))
        if did and m:
            mac = camera_store.normalize_mac(m.group(1))
            if mac:
                out[did] = mac
    return out


def _camera_backfill_mac(uid, state):
    """老配置没存 mac 时补上（录像目录按设备 MAC 命名）。返回是否改动。"""
    changed = False
    cache = {}
    for cam in state.get("cameras") or []:
        if camera_store.normalize_mac(cam.get("mac")):
            continue
        did = str(cam.get("did") or "").strip()
        if not did:
            continue
        acct = str(cam.get("accountId") or "").strip()
        if acct not in cache:
            cache[acct] = _xiaomi_mac_map(acct, cam.get("region") or "cn")
        mac = cache[acct].get(did) or ""
        if mac:
            cam["mac"] = mac
            changed = True
    if changed:
        camera_store.save(uid, state)
    return changed


def camera_scope_uid():
    """监控配置的设备级归属 uid：MH_DEFAULT_UID → 现有用户里最小的 uid → 1000。

    监控配置是设备级的（所有 fnOS 账号共用一份，只有管理员能改），
    不按 fnOS 用户各存一份；这里保证落到一个真实存在的用户目录。
    """
    uid = str(os.environ.get("MH_DEFAULT_UID") or "").strip()
    if uid.isdigit():
        return uid
    try:
        names = sorted(n for n in os.listdir(os.path.join(VAR_DIR, "users")) if n.isdigit())
    except OSError:
        names = []
    return names[0] if names else "1000"


def camera_view(uid, state=None, admin=False):
    """把配置 + 实时状态合成前端要的形状（不含任何令牌）。

    canEdit 决定前端是否显示写操作：监控配置只允许管理员改，普通用户只读。
    """
    state = state or camera_store.load(uid)
    raw = _camera_status_raw()
    recs = raw.get("recorders") or {}
    streams = (raw.get("go2rtc") or {}).get("streams") or {}
    cams = []
    for cam in state.get("cameras") or []:
        lenses = []
        for lens in cam.get("lenses") or []:
            key = "%s:%s:%s" % (uid, cam.get("id"), lens.get("id"))
            stream = "u%s-%s-%s" % (uid, cam.get("id"), lens.get("id"))
            r = recs.get(key) or {}
            lenses.append(dict(lens, stream=stream, status={
                "recording": bool(r.get("running")),
                "pid": int(r.get("pid") or 0),
                "error": str(r.get("error") or ""),
                "stopped": bool(r.get("stopped")),
                "streamReady": bool((streams.get(stream) or {}).get("ready")),
                "hasSource": bool(cam.get("source") or cam.get("did")),
            }))
        cam_out = dict(cam, lenses=lenses)
        if not admin:
            # 普通用户只读：RTSP 源里可能带用户名密码，不能下发
            cam_out["source"] = ""
            cam_out["sourceMasked"] = bool(cam.get("source"))
        cams.append(cam_out)
    return {
        "storageRoot": state.get("storageRoot"),
        "enabled": bool(state.get("enabled", True)),
        "days": int(state.get("days") or camera_store.DEFAULT_DAYS),
        "quality": state.get("quality") or camera_store.DEFAULT_QUALITY,
        "dayOptions": list(camera_store.DAY_OPTIONS),
        "qualities": [{"key": k, "label": v["label"], "height": v["height"]}
                      for k, v in camera_store.QUALITIES.items()],
        "cameras": cams,
        "canEdit": bool(admin),
        "xiaomiAccounts": [{"userId": a["userId"], "tail": a["tail"]}
                           for a in load_xiaomi_creds()],
        "status": {
            "go2rtcRunning": bool((raw.get("go2rtc") or {}).get("running")),
            "updated": int(raw.get("updated") or 0),
            "disk": raw.get("disk") or {},
        },
    }


def camera_xiaomi_list(account_id="", region="cn"):
    """列出小米账号下的摄像头（走 go2rtc /api/xiaomi，它用应用已登录的令牌）。

    返回按家庭分组的设备；家庭归属来自 core 发布的 miplay_homes.json。
    """
    out = {"ok": True, "accounts": [], "homes": [], "error": ""}
    accounts = load_xiaomi_creds()
    out["accounts"] = [{"userId": a["userId"], "tail": a["tail"]} for a in accounts]
    homes = _core_homes()
    groups = {}
    for a in accounts:
        uid = a["userId"]
        if account_id and uid != account_id:
            continue
        url = "http://127.0.0.1:1984/api/xiaomi?id=%s&region=%s" % (
            urllib.parse.quote(uid), urllib.parse.quote(region or "cn"))
        try:
            with urllib.request.urlopen(url, timeout=25) as r:
                data = json.load(r)
        except Exception as exc:
            return {"ok": False, "accounts": out["accounts"], "homes": [],
                    "error": "读取小米账号设备列表失败（go2rtc 未运行或令牌过期）：%s" % exc}
        for src in (data.get("sources") or []):
            u = urllib.parse.urlparse(src.get("url") or "")
            qs = urllib.parse.parse_qs(u.query)
            did = (qs.get("did") or [""])[0]
            if not did:
                continue
            model = (qs.get("model") or [""])[0]
            # go2rtc 在 info 里带出设备 MAC（"ip: 192.168.2.13, mac: 94:F8:27:44:2E:9A"），
            # 录像目录按 MAC 命名（与小米 SMB 的 xiaomi_camera_videos/<MAC> 一致）。
            mac = ""
            _m = re.search(r"mac\s*[:=]\s*([0-9A-Fa-f:\-]{12,17})", str(src.get("info") or ""))
            if _m:
                mac = camera_store.normalize_mac(_m.group(1))
            meta = homes.get(did) or {}
            home_id = str(meta.get("home_id") or "")
            home_name = str(meta.get("home_name") or "") or "未归属家庭"
            g = groups.setdefault(home_id or ("-" + home_name), {
                "home_id": home_id, "home_name": home_name, "cameras": []})
            g["cameras"].append({
                "did": did,
                "name": str(src.get("name") or did),
                "model": model,
                "ip": u.hostname or "",
                "accountId": uid,
                "region": region or "cn",
                "home_id": home_id,
                "home_name": home_name,
                "room_name": str(meta.get("room_name") or ""),
                "mac": mac,
                "dual": False,
            })
    out["homes"] = sorted(groups.values(), key=lambda x: x["home_name"])
    return out


CAMERA_ENABLED_FILE = os.path.join(VAR_DIR, "camera", "enabled.json")


def _camera_probe_src(raw, channel=""):
    """构造探测用的视频源：小米摄像头拼 xiaomi://，手动摄像头用填的 RTSP。"""
    did = str(raw.get("did") or "").strip()
    acc = str(raw.get("accountId") or "").strip()
    ip = str(raw.get("ip") or "").strip()
    model = str(raw.get("model") or "").strip()
    if did and acc and ip and model:
        region = str(raw.get("region") or "cn").strip() or "cn"
        url = "xiaomi://%s:%s@%s?did=%s&model=%s" % (acc, region, ip, did, model)
        if channel:
            url += "&channel=%s" % channel
        return url
    return str(raw.get("source") or "").strip()


_CAMERA_PROBE_LOCK = threading.Lock()
_CAMERA_PROBE_PORTS = {"api": 1998, "rtsp": 8598, "webrtc": 18598}


def _camera_probe_tokens():
    """探测用的小米令牌（只写进临时配置，不落日志）。"""
    out = {}
    d = os.path.join(VAR_DIR, "xiaomi-credentials")
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                j = json.load(fh)
        except (OSError, ValueError):
            continue
        uid = str(j.get("userId") or "").strip()
        pt = str(j.get("passToken") or "").strip()
        if uid.isdigit() and pt:
            out[uid] = pt
    return out


def _probe_stream_tracks(src, timeout=12):
    """用独立临时 go2rtc + ffprobe 数视频轨、读轨道名；返回 (ok, error, [names])。

    不碰生产 go2rtc（它的配置由守护进程独占生成），探测完就杀进程删配置。
    """
    app_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    go2rtc = ""
    for cand in (os.path.join(APP_DIR, "bin", "go2rtc"),
                 os.path.join(os.environ.get("TRIM_APPDEST", ""), "bin", "go2rtc"),
                 os.path.join(app_root, "bin", "go2rtc")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            go2rtc = cand
            break
    if not go2rtc:
        return False, "找不到 go2rtc 可执行文件", []
    if not _CAMERA_PROBE_LOCK.acquire(timeout=30):
        return False, "已有一次识别在进行中，请稍后再试", []
    cfg_path = "/tmp/camera-probe-%d.yaml" % os.getpid()
    proc = None
    try:
        lines = [
            "log:", "  level: error",
            "api:", "  listen: \"127.0.0.1:%d\"" % _CAMERA_PROBE_PORTS["api"],
            "rtsp:", "  listen: \"127.0.0.1:%d\"" % _CAMERA_PROBE_PORTS["rtsp"],
            "webrtc:", "  listen: \"127.0.0.1:%d\"" % _CAMERA_PROBE_PORTS["webrtc"],
            "streams:", "  p0: '%s'" % str(src).replace("'", "''"),
        ]
        tokens = _camera_probe_tokens()
        if tokens:
            lines.append("xiaomi:")
            for uid in sorted(tokens):
                lines.append("  %s: '%s'" % (uid, tokens[uid].replace("'", "''")))
        with open(cfg_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.chmod(cfg_path, 0o600)
        proc = subprocess.Popen([go2rtc, "-c", cfg_path],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL)
        api = "http://127.0.0.1:%d/api/streams" % _CAMERA_PROBE_PORTS["api"]
        ready = False
        for _ in range(20):
            if proc.poll() is not None:
                break
            try:
                urllib.request.urlopen(api, timeout=1).read()
                ready = True
                break
            except Exception:
                time.sleep(0.25)
        if not ready:
            return False, "探测用 go2rtc 启动失败", []
        url = "rtsp://127.0.0.1:%d/p0" % _CAMERA_PROBE_PORTS["rtsp"]
        tracks, err = [], ""
        for attempt in range(2):
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-rtsp_transport", "tcp",
                 "-show_entries", "stream=codec_type:stream_tags=title,handler_name",
                 "-of", "json", url],
                capture_output=True, text=True, timeout=timeout)
            data = json.loads(out.stdout or "{}")
            tracks = [s for s in (data.get("streams") or []) if s.get("codec_type") == "video"]
            if tracks:
                break
            err = (out.stderr or "探测不到视频轨").strip()
            if attempt == 0:
                time.sleep(1.0)
        if not tracks:
            last = [x for x in err.splitlines() if x.strip()]
            return False, (last[-1] if last else "探测不到视频轨")[:200], []
        names = []
        for i, t in enumerate(tracks):
            tags = t.get("tags") or {}
            nm = str(tags.get("title") or tags.get("handler_name") or "").strip()[:30]
            # 轨道标签是外部输入，不能直接当目录名：不合法就按序号起名
            if not camera_store.valid_lens_name(nm):
                nm = "镜头%d" % (i + 1)
            names.append(nm)
        return True, "", names
    except subprocess.TimeoutExpired:
        return False, "探测超时（摄像头无响应）", []
    except Exception as exc:
        return False, "探测失败：%s" % exc, []
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        try:
            os.unlink(cfg_path)
        except OSError:
            pass
        _CAMERA_PROBE_LOCK.release()


def camera_probe(raw):
    """自动识别镜头数量与名称：先探默认通道，再依次探 1、2 号通道（最多 MAX_LENSES 个）。"""
    src0 = _camera_probe_src(raw)
    if not src0:
        return {"ok": False, "dual": False, "lenses": [], "error": "没有可探测的视频源"}
    ok0, err0, names0 = _probe_stream_tracks(src0)
    if not ok0 or not names0:
        return {"ok": False, "dual": False, "lenses": [], "error": err0 or "探测失败"}
    max_lenses = int(getattr(camera_store, "MAX_LENSES", 4) or 4)
    lenses = [{"name": names0[0], "channel": ""}]
    # 同一路里有多条视频轨时按轨算镜头（通道号按顺序给，后面几条没有默认通道信息）
    for i, nm in enumerate(names0[1:max_lenses], start=1):
        lenses.append({"name": nm, "channel": str(i)})
    if len(names0) == 1 and str(raw.get("did") or "").strip():
        for ch in range(1, max_lenses):
            src = _camera_probe_src(raw, channel=str(ch))
            ok, _err, names = _probe_stream_tracks(src, timeout=8)
            if not (ok and names):
                break
            lenses.append({"name": names[0], "channel": str(ch)})
    return {"ok": True, "dual": len(lenses) > 1, "lenses": lenses, "error": ""}


def read_camera_enabled():
    """监控管理功能开关；缺文件按开启处理。"""
    try:
        with open(CAMERA_ENABLED_FILE, encoding="utf-8") as f:
            return bool(json.load(f).get("enabled", True))
    except Exception:
        return True


def save_camera_enabled(enabled):
    try:
        os.makedirs(os.path.dirname(CAMERA_ENABLED_FILE), exist_ok=True)
        tmp = CAMERA_ENABLED_FILE + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"enabled": bool(enabled)}, f)
        os.replace(tmp, CAMERA_ENABLED_FILE)
        return True, "监控管理已开启" if enabled else "监控管理已关闭"
    except Exception as exc:
        return False, str(exc)



class Handler(BaseHTTPRequestHandler):
    server_version = "PengpaiConsole/1.2.0"

    def log_message(self, fmt, *args):
        pass  # 不写凭证类信息；运行日志归 cmd/main

    _QUIET_API = ("/api/status", "/api/devices", "/api/audio", "/api/received", "/api/config")

    def _gateway_user(self):
        """网关（trim_http_cgi）注入的身份头。

        只认这三个 header，不信客户端自己传的 uid（官方明确要求）。
        直连 18081 / app.sock 没有这些头 → uid 为空、admin 为假，
        写操作一律拒绝，避免本地进程绕过权限。
        2026-12-28：只有可信对端（root 网关 / 应用自身进程）才采信这些头；
        本机其它用户直连 18081 或 app.sock 一律当匿名（P1#5）。
        """
        if not _trusted_peer(self.connection) and not secrets.compare_digest(
                str(self.headers.get("X-Local-Token") or ""), LOCAL_CALL_TOKEN):
            return {"uid": "", "name": "", "admin": False,
                    "viaGateway": False, "trusted": False}
        return {
            "uid": str(self.headers.get("X-Trim-Userid") or ""),
            "name": str(self.headers.get("X-Trim-Username") or ""),
            "admin": str(self.headers.get("X-Trim-Isadmin") or "").lower() == "true",
            "viaGateway": bool(self.headers.get("X-Trim-Userid")),
            "trusted": True,
        }

    def _scope_uid(self):
        """本次请求的数据范围（fnOS uid）。

        只认网关注入的 uid；直连 18081 / app.sock 没有头时用 MH_DEFAULT_UID
        （默认 1000，本机运维通道）。**这里不判断 admin** —— 管理员也只能看
        自己的数据，这是用户明确要求的（2026-12-26）。
        """
        uid = str(self.gw.get("uid") or "")
        if uid:
            return uid
        return os.environ.get("MH_DEFAULT_UID", "1000")

    def _camera_scope_uid(self):
        """监控配置是设备级的：所有 fnOS 账号看同一份（主账号那份），只有管理员能改。"""
        return camera_scope_uid()

    def _is_owner(self):
        """管理权限（2026-12-27 口径统一）：**fnOS 管理员即可**，不再区分 uid 1000。

        用户定的规则：
          · 和系统/应用有关的（设备名、功能开关、账号范围、用户映射、账号绑定、日志、
            远程协助、妙播）→ 跟 fnOS 账号走：管理员能做，普通用户不能；
          · 和数据有关的（文件管理、备份、接收目录、SMB 凭据、删除方式…）→ 每个
            fnOS 账号各存一份，任何人只能读写自己那份（由 _scope_uid 定死）。
        本机直连（没有网关 header）沿用既有约定 —— 视作运维通道。
        """
        if not self.gw.get("viaGateway"):
            # 只有可信对端（root / 应用自身进程）才算运维通道
            return bool(self.gw.get("trusted"))
        return bool(self.gw.get("admin"))

    def _scope_container(self):
        return backup_info.user_container(self._scope_uid())

    def _scope_receive_dir(self):
        return receive_dir_for(self._scope_uid())

    def _is_admin(self):
        return bool(getattr(self, "gw", {}).get("admin"))

    def _log_api(self, obj, code):
        """每个 API 调用都记一条：状态轮询记 debug，其余记 info，出错记 error。"""
        try:
            path = (self.path or "").split("?")[0]
            if not path.startswith("/api/"):
                return
            level = "debug" if path in self._QUIET_API else "info"
            peer = (self.client_address or ("",))[0]
            src = "gw" if peer in ("127.0.0.1", "::1") else peer
            cost = ""
            started = getattr(self, "_t0", None)
            if started:
                cost = " %.0fms" % ((time.monotonic() - started) * 1000)
            note = ""
            if isinstance(obj, dict):
                if obj.get("error"):
                    note, level = " 失败: " + str(obj["error"])[:140], "error"
                elif obj.get("ok") is False:
                    note, level = " 返回 ok=false", "error"
                elif obj.get("message"):
                    note = " " + str(obj["message"])[:140]
            if level == "error":
                try:
                    import traceback as _tb
                    tail = [l.strip() for l in _tb.format_exc().strip().splitlines() if l.strip()][-3:]
                    if tail and tail[0] != "NoneType: None":
                        note += " | " + " <- ".join(tail)[:300]
                except Exception:
                    pass
            app_log(level, "api[%s] %s %s%s%s%s" % (src, self.command, path, note, cost,
                                                   "" if code == 200 else " -> %d" % code))
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._log_api(obj, code)
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _bytes(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, path):
        """按 Range 返回录像文件（浏览器 <video> 拖动进度条需要 206）。"""
        size = os.path.getsize(path)
        ctype = "video/mp4" if path.lower().endswith(".mp4") else "application/octet-stream"
        rng = str(self.headers.get("Range") or "")
        start, end, partial = 0, size - 1, False
        if rng.startswith("bytes=") and "-" in rng[6:]:
            a, b = rng[6:].split("-", 1)
            try:
                if a.strip() == "":
                    start = max(0, size - int(b)); end = size - 1
                else:
                    start = int(a)
                    end = int(b) if b.strip() else size - 1
                start = max(0, min(start, size - 1))
                end = max(start, min(end, size - 1))
                partial = True
            except (ValueError, TypeError):
                start, end, partial = 0, size - 1, False
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                remain = length
                while remain > 0:
                    chunk = fh.read(min(65536, remain))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remain -= len(chunk)
        except OSError:
            pass

    def _static(self, rel):
        safe = os.path.normpath(rel).lstrip("/")
        if safe in ("", "."):
            safe = "index.html"
        path = os.path.join(WEB_ROOT, safe)
        if not path.startswith(WEB_ROOT) or not os.path.isfile(path):
            self.send_error(404)
            return
        ctype = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".png": "image/png", ".svg": "image/svg+xml"}.get(
                     os.path.splitext(path)[1], "application/octet-stream")
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        self.wfile.write(body)

    def _remote_target(self):
        raw = urllib.parse.urlparse(self.path)
        path = raw.path
        if not (path == REMOTE_PROXY_PREFIX or path.startswith(REMOTE_PROXY_PREFIX + "/")):
            return None
        rest = path[len(REMOTE_PROXY_PREFIX):] or "/"
        if raw.query:
            rest += "?" + raw.query
        return rest

    def _remote_own_ips(self):
        """当前用户绑定的小米账号名下设备的 IP 集合（设备控制按账号过滤用）。

        HyperClix 自己用局域网发现列设备，不认识小米账号；这里用 HC 的
        listDevices（带 accountUid / addr）把「这台设备归谁」对回来。
        """
        try:
            res = HC.call("interconnect.listDevices", {}, timeout=8)
            devs = res.get("devices") if isinstance(res.get("devices"), list) else (HC.devices_cache or [])
        except Exception:
            devs = HC.devices_cache or []
        ips = set()
        for d in _visible_devices(devs or [], self._scope_uid()):
            addr = str(d.get("addr") or "")
            if not addr:
                continue
            ip = addr.rsplit(":", 1)[0] if addr.count(":") == 1 else addr
            ip = ip.strip("[]")
            if ip:
                ips.add(ip)
        return ips

    def _proxy_remote_http(self, rest):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        path_only = rest.split("?")[0]
        # 设备控制按账号隔离（2026-12-27）：只能连自己绑定的小米账号名下的设备
        if self.command == "POST" and path_only == "/api/connect":
            try:
                req = json.loads(body.decode("utf-8")) if body else {}
            except Exception:
                req = {}
            # 设备控制里必须有你绑定的小米账号的登录态：HyperClix 是拿自己账号库里
            # 「第一个账号」去连手机的，没有你的账号就会拿别人的去连（2026-12-27）
            try:
                xuid = _user_account_uid(self._scope_uid())
            except Exception:
                xuid = ""
            if not xuid:
                return self._json({"ok": False,
                                   "error": "你还没有绑定自己的小米账号，不能使用设备控制"}, 403)
            if not any(str(a).startswith(xuid + "-") for a in _remote_accounts()):
                return self._json({"ok": False,
                                   "error": "设备控制里还没有你小米账号（尾号 %s）的登录态，"
                                            "需要先用这个账号在设备控制里登录一次" % xuid[-4:]}, 403)
            if str(req.get("ip") or "") not in self._remote_own_ips():
                return self._json({"ok": False,
                                   "error": "这台设备不属于你绑定的那个小米账号"}, 403)
        headers = {}
        for key, value in self.headers.items():
            if key.lower() in {"host", "content-length", "connection", "upgrade",
                               "transfer-encoding", "keep-alive"}:
                continue
            headers[key] = value
        headers["Host"] = "127.0.0.1:%d" % REMOTE_PORT
        headers["Connection"] = "close"
        conn = http.client.HTTPConnection("127.0.0.1", REMOTE_PORT, timeout=60)
        try:
            conn.request(self.command, rest, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except Exception:
            conn.close()
            return self._json({"ok": False, "error": "设备控制服务未运行"}, 502)
        # 设备列表按账号过滤：HyperClix 的局域网发现会把附近所有手机都列出来
        if self.command == "GET" and path_only == "/api/devices" and resp.status == 200:
            try:
                arr = json.loads(data.decode("utf-8"))
            except Exception:
                arr = None
            if isinstance(arr, list):
                own = self._remote_own_ips()
                arr = [x for x in arr if str(x.get("ip") or "") in own]
                data = json.dumps(arr).encode("utf-8")
        try:
            self.send_response(resp.status, resp.reason)
            for key, value in resp.getheaders():
                if key.lower() in {"connection", "transfer-encoding", "content-length", "keep-alive"}:
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        finally:
            conn.close()

    def _remote_guard(self, path_only):
        """非管理员的设备控制：列表与连接已按账号校验，其余接口再确认一次会话归属。

        HyperClix 是整机一个服务、同一时刻只有一个选中设备；不拦的话，别人正在
        连着的时候，普通用户调其它 /control/* 接口就能看到那台手机的会话。
        """
        if self.gw.get("admin"):
            return None
        if path_only in ("/api/devices", "/api/connect"):
            return None
        xuid = _user_account_uid(self._scope_uid())
        if not xuid:
            return {"ok": False, "error": "你还没有绑定自己的小米账号，不能使用设备控制"}
        try:
            res = HC.call("interconnect.listDevices", {}, timeout=8)
            devs = res.get("devices") if isinstance(res.get("devices"), list) else []
        except Exception:
            devs = HC.devices_cache or []
        selected = [d for d in devs if isinstance(d, dict) and d.get("selected")]
        if not selected:
            return {"ok": False,
                    "error": "设备控制里还没有选中你账号的设备，请先在你自己的手机上发起连接"}
        if not any(str(d.get("accountUid") or "") == xuid for d in selected):
            return {"ok": False, "error": "当前选中的设备不属于你绑定的小米账号"}
        return None

    def _dispatch_remote(self):
        rest = self._remote_target()
        if rest is None:
            return None
        guard = self._remote_guard(rest.split("?")[0])
        if guard:
            self._json(guard, 403)
            return True
        if (self.headers.get("Upgrade") or "").strip().lower() == "websocket":
            _tunnel_websocket(self, REMOTE_PORT, rest)
            return True
        self._proxy_remote_http(rest)
        return True

    def _body_json(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n <= 0 or n > 8 * 1024 * 1024:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        self._t0 = time.monotonic()
        self.gw = self._gateway_user()
        if not self.gw.get("trusted"):
            return self._json({"ok": False, "error": "仅本机应用进程或统一网关可访问"}, 403)
        backup_info.set_scope(self._scope_uid())
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path
        # 互传 / 妙播先只给管理员（2026-12-26 用户拍板）：前端隐藏入口，后端也拦。
        # 这两个功能用的是「本机当前登录的那一个小米账号」的会话，不按 fnOS 用户分，
        # 放给普通用户等于让他看到别人账号的设备，先整块收起来。
        # 2026-12-27 多账号：绑定了自己小米账号的普通用户，也能用互传（只看自己账号的设备）
        if _admin_only_api(p) and p not in _READ_ONLY_FOR_ALL \
                and not self.gw.get("admin") \
                and not _user_account_uid(self._scope_uid()):
            return self._json({"ok": False, "adminOnly": True,
                               "error": "设备互传与妙播需要绑定你自己的小米账号（当前身份：%s）"
                                        % (self.gw.get("name") or "未识别")}, 403)
        if self._dispatch_remote():
            return
        # 敏感 GET：小米账号操作、日志正文/下载、账号绑定视图、日志与备份设置。
        # /api/logs 之前没拦，普通用户能读到 12KB 日志正文（含内部 API 调用与报错堆栈）。
        # 跨用户管理视图（小米账号绑定、用户映射）只给本机所有者，
        # 别的管理员也不该看到别人家的共享路径和备份份数。
        if p in ("/api/accounts-bind", "/api/users-map") and not self._is_owner():
            return self._json({"ok": False,
                               "error": "跨用户管理仅管理员可查看"}, 403)
        if p in ("/api/logs/download", "/api/logs", "/api/settings/logging",
                 "/api/backup/log", "/api/accounts-bind", "/api/hcsettings", MCP_API) \
                and not self._is_admin():
            if self.gw.get("viaGateway"):
                return self._json({"ok": False,
                                   "error": "仅管理员可查看日志与跨用户账号视图"}, 403)
        if p == "/api/whoami":
            # 前端用它决定显示哪些按钮；同时告诉管理员某用户还没配 SMB
            gw = self.gw
            uid = gw.get("uid") or ""
            row = users_map.get(uid) if uid else None
            # 绝不回显 smb 里的 password：只告诉前端「配好了没」
            safe = ({k: v for k, v in row.items() if k != "smb"} if row else None)
            scope_uid = self._scope_uid()
            # 互传能不能用：只看「有没有绑自己的小米账号并且在线」——管理员也不例外
            ic = bool(_user_account_uid(scope_uid))
            if ic:
                reason = ""
            elif not row:
                reason = "profile-unreadable" if uid else "no-user"
            elif not ((row.get("xiaomi") or {}).get("accountKey")):
                reason = "no-binding"
            else:
                reason = "account-offline"
            return self._json({
                "ok": True,
                "user": gw,
                "mapped": safe,
                "interconnect": ic,
                # 互传不可用时的原因，前端据此给引导（没绑定/档案读不出来/账号离线）
                "interconnectReason": reason,
                "smbReady": bool(users_map.smb(uid)) if uid else False,
                "share": users_map.hyper_share(uid) if uid else None,
                # 数据目录：用户授权进来的那个（没授权就是空），以及该 uid 的默认位置。
                # 备份设置是全局一份、不分用户，所以这里只报目录，不带任何 per-uid 设置。
                "dataRoot": users_map.data_root(uid) if uid else "",
                "defaultRoot": backup_info.user_container(uid) if uid else "",
            })
        if p == "/api/camera":
            uid = self._camera_scope_uid()
            st = camera_store.load(uid)
            _camera_backfill_mac(uid, st)
            return self._json({"ok": True, **camera_view(uid, st, admin=self._is_owner())})
        if p == "/api/camera/xiaomi":
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可加载小米账号下的摄像头"}, 403)
            q = urllib.parse.parse_qs(parsed.query)
            account_id = (q.get("account") or [""])[0]
            region = (q.get("region") or ["cn"])[0]
            return self._json(camera_xiaomi_list(account_id, region))
        if p == "/api/camera/status":
            uid = self._camera_scope_uid()
            return self._json({"ok": True, **camera_view(uid, admin=self._is_owner())["status"]})
        if p == "/api/camera/file":
            uid = self._camera_scope_uid()
            q = urllib.parse.parse_qs(parsed.query)
            cam_id = (q.get("cam") or [""])[0]
            lens_id = (q.get("lens") or [""])[0]
            rel = (q.get("rel") or [""])[0]
            state = camera_store.load(uid)
            cam = camera_store.find_camera(state, cam_id)
            if not cam:
                return self._json({"ok": False, "error": "没有这台摄像头"}, 404)
            lens = next((l for l in cam.get("lenses") or [] if l.get("id") == lens_id), None)
            if not lens:
                return self._json({"ok": False, "error": "没有这个镜头"}, 404)
            base = camera_store.camera_dir(state.get("storageRoot") or "", cam)
            base_real = os.path.realpath(base)
            full = os.path.realpath(os.path.join(base, rel))
            if not (full == base_real or full.startswith(base_real + os.sep)):
                return self._json({"ok": False, "error": "非法路径"}, 400)
            if not os.path.isfile(full):
                return self._json({"ok": False, "error": "文件不存在"}, 404)
            self._serve_file(full)
            return
        if p == "/api/camera/recordings":
            uid = self._camera_scope_uid()
            q = urllib.parse.parse_qs(parsed.query)
            cam = (q.get("cam") or [""])[0]
            day = (q.get("date") or [""])[0]
            items = camera_store.list_recordings(uid, cam, day)
            return self._json({"ok": True, "items": items})
        if p == "/api/camera/usage":
            uid = self._camera_scope_uid()
            return self._json({"ok": True, **camera_store.recording_usage(uid)})
        if p == "/api/my-smb":
            uid = str(self.gw.get("uid") or "")
            if not uid:
                return self._json({"ok": False,
                                   "error": "需要在应用入口里访问（识别不到 fnOS 账号）"}, 403)
            cfg = users_map.smb(uid) or {}
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            # 2026-12-30：SMB 账号、密码、共享根都由应用内部生成并随 DFS 连接
            # 直接下发给手机，用户不需要知道，界面也不展示 —— 这里只回状态，
            # 不回传账号名/路径/密码（前端也确实不再读这些字段）。
            out = {"ok": True, "uid": uid, "name": self.gw.get("name", ""),
                   "smbReady": bool(cfg.get("user"))}
            if (qs.get("verify") or [""])[0] in ("1", "true"):
                ok_v, reason = _probe_smb(uid)
                out["verified"] = ok_v
                out["reason"] = reason
            return self._json(out)
        if p == "/api/accounts-bind":
            # 小米账号 → fnOS 用户 的绑定视图（管理员）。数据来自 backup-accounts.json，
            # 也就是「扫过码的账号」清单；未绑定的小米账号也要列出来，好让管理员给它指定用户。
            # 2026-12-27：账号绑定 + 用户映射合成一张表 —— 只给「飞牛账号 ↔ 小米账号」
            # 的绑定关系与解绑按钮；不显示任何目录（数据根 / 授权目录 / 共享路径）。
            bind = users_map.account_bindings()
            cur_key = _storage_account_key()
            by_uid = {}
            for key, b in (bind or {}).items():
                by_uid[str(b.get("uid") or "")] = dict(b, accountKey=key)
            rows = []
            for u in users_map.view():
                uid = str(u.get("uid") or "")
                b = by_uid.get(uid) or {}
                rows.append({
                    "uid": uid,
                    "username": str(u.get("username") or ""),
                    "bound": bool(b.get("accountKey")),
                    "accountKey": str(b.get("accountKey") or ""),
                    "tail": str(b.get("tail") or str(b.get("accountKey") or "")[:8]),
                    "boundAt": str(b.get("boundAt") or ""),
                    "smbReady": bool(u.get("smbReady")),
                    "isCurrent": bool(cur_key) and str(b.get("accountKey") or "") == cur_key,
                })
            # 「列全部账号」：映射表里没有的 fnOS 账号（从没登录过）也列出来，标成未绑定
            seen_uid = {r["uid"] for r in rows}
            try:
                for u in users_map.fnos_users():
                    uid = str(u.get("uid") or "")
                    if uid and uid not in seen_uid:
                        seen_uid.add(uid)
                        rows.append({
                            "uid": uid, "username": str(u.get("username") or ""),
                            "bound": False, "accountKey": "", "tail": "",
                            "boundAt": "", "smbReady": False, "isCurrent": False,
                        })
            except Exception:
                pass
            human = _human_account_uids()
            if human is not None:
                rows = [r for r in rows if r["uid"] in human or r["bound"]]
            rows.sort(key=lambda r: int(r["uid"]) if str(r["uid"]).isdigit() else 0)
            # 所有账号（含没有绑定、没有备份数据的）：未绑定的单独列出来，管理员一眼能看到
            known = []
            seen = set()
            for x in load_backup_accounts():
                key = str(x.get("accountKey") or "")
                if key and key not in seen:
                    seen.add(key)
                    known.append({"accountKey": key, "tail": key[:8],
                                  "displayName": str(x.get("displayName") or ""),
                                  "count": int(x.get("count") or 0),
                                  "lastAt": str(x.get("lastAt") or "")})
            for uid in _known_xiaomi_uids():
                try:
                    key = _backup_account_key(uid)
                except Exception:
                    continue
                if key and key not in seen:
                    seen.add(key)
                    known.append({"accountKey": key, "tail": key[:8],
                                  "displayName": "", "count": 0, "lastAt": ""})
            for key, b in (bind or {}).items():
                if key and key not in seen:
                    seen.add(key)
                    known.append({"accountKey": key, "tail": str(b.get("tail") or key[:8]),
                                  "displayName": "", "count": 0, "lastAt": ""})
            bound_keys = {r["accountKey"] for r in rows if r["accountKey"]}
            unbound = [k for k in known if k["accountKey"] not in bound_keys]
            for k in unbound:
                k["isCurrent"] = bool(cur_key) and k["accountKey"] == cur_key
            return self._json({"ok": True, "users": rows, "unbound": unbound})
        if p == "/api/users-map":
            # 映射表只给管理员看：里面有小米账号标识
            if not self._is_admin():
                return self._json({"ok": False, "error": "仅管理员可查看用户映射"}, 403)
            # 2026-12-27：管理员只看绑定与状态，不下发别人设置的目录（数据根 / 授权目录 / 共享路径）
            me_uid = str(self._scope_uid())
            rows = []
            for row in users_map.view():
                row = dict(row)
                if str(row.get("uid") or "") != me_uid:
                    share = dict(row.get("share") or {}) if isinstance(row.get("share"), dict) else None
                    if share is not None:
                        share.pop("path", None)
                        share.pop("pathRaw", None)
                    row["share"] = share
                    row["folders"] = []
                    row["dataRoot"] = ""
                rows.append(row)
            return self._json({"ok": True, "users": rows,
                               "appUser": _app_user()})
        if p == MCP_API:
            # 只给管理员：这里会返回秘钥本身（等同管理员权限，界面上的开关也在设置页）
            info = mcp_service.key_info(VAR_DIR)
            st = mcp_service.status()
            return self._json({
                "ok": True,
                "enabled": read_mcp_enabled(),
                "running": bool(st.get("running")),
                "url": st.get("url"),
                "bind": st.get("bind"),
                "port": st.get("port"),
                "toolCount": st.get("tools"),
                "key": info.get("key") or "",
                "keyCreated": info.get("created") or 0,
            })
        if p == "/api/status":
            data = service_status()
            data["remote"] = remote_status()
            data["camera"] = camera_status_summary(camera_scope_uid())
            # 远程协助账号目录属于本机所有者：普通用户不该看到别人登录过哪些账号
            if not self._is_owner():
                data["remote"] = dict(data["remote"], accounts=[])
            return self._json(data)
        if p == "/api/diagnostics/discovery":
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可查看发现诊断"}, 403)
            return self._json({"ok": True, **mdns_discovery_diagnostics()})
        if p == "/api/devices":
            res = HC.call("interconnect.listDevices", {}, timeout=10)
            devices = res.get("devices") if isinstance(res.get("devices"), list) else HC.devices_cache
            raw = list(devices or [])
            # 多账号：只看自己绑定的那个小米账号的设备（管理员也不例外）
            devices = _visible_devices(raw, self._scope_uid())
            # 排障用：本机直连（无网关头 = 运维通道）加 ?unfiltered=1 看未过滤的原始列表，
            # 用来核对「这台设备到底被算到哪个账号名下」。
            if (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("unfiltered")
                    or [""])[0] in ("1", "true") and not self.gw.get("viaGateway"):
                return self._json({"ok": "_error" not in res, "devices": raw,
                                   "error": res.get("_error", ""), "unfiltered": True})
            return self._json({"ok": "_error" not in res, "devices": devices,
                               "error": res.get("_error", "")})
        if p == "/api/transfers":
            res = HC.call("interconnect.getFileTransferStatus", {}, timeout=6)
            return self._json({"ok": "_error" not in res,
                               "transfer": res.get("status") and res or HC.transfer_cache,
                               "error": res.get("_error", "")})
        if p == "/api/received":
            # 按 fnOS 用户隔离：每个用户只看自己接收目录里的文件
            rd = self._scope_receive_dir()
            return self._json({"ok": True, "receive_dir": rd,
                               "files": list_received(rd)})
        if p == "/api/ping":
            res = HC.call("interconnect.ping", {}, timeout=5)
            return self._json({"ok": "_error" not in res, "result": res})
        if p == "/api/audio/devices":
            return self._json(enumerate_audio_devices())
        if p == "/api/miplay/accounts":
            if not self._is_admin():
                return self._json({"ok": False, "error": "仅管理员可切换妙播加载的米家账号"}, 403)
            return self._json(miplay_accounts())
        if p == "/api/miplay/outputs":
            try:
                return self._json(miplay_outputs())
            except Exception as e:
                engine = miplay_engine()
                return self._json({"ok": True, "engine": engine,
                     "loggedIn": False, "local": {
                    "id": "local_speaker", "name": default_mixplay_name(),
                    "device": "default", "enabled": True, "online": True},
                    "speakers": [], "selected": [],
                    "multiOutputSupported": engine == "core",
                    "multiOutputReason": "" if engine == "core" else MULTI_OUTPUT_UNSUPPORTED_REASON,
                    "warning": "读取输出设备失败：%s" % e})
        if p == "/api/config":
            return self._json({"version": VERSION, "port": PORT,
                               "receive_dir": self._scope_receive_dir(),
                               "account_scope": ACCOUNT_SCOPE,
                               "default_receive_dir": backup_info.user_receive_dir(self._scope_uid()),
                               "mixplay_port": int(MIXPLAY_PORT),
                               "mixplay_bind": "127.0.0.1", "web_bind": WEB_BIND,
                               "device_name": read_device_name(),
                               "device_name_default": default_device_name(),
                               "mixplay_name": read_device_name(),
                               "remote_enabled": read_remote_enabled(),
                               "camera_enabled": read_camera_enabled(),
                               "fs_broadcast_enabled": read_fs_broadcast_enabled()})
        if p == "/api/device-name":
            return self._json({"ok": True, "name": read_device_name(),
                               "default": default_device_name()})
        if p == "/api/account/status":
            return self._json(account_status(self._scope_uid(), admin=self._is_admin()))
        if p == "/api/accounts/archived":
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可查看归档账号"}, 403)
            items = []
            for d in sorted(glob.glob(os.path.join(ACCOUNT_SESSIONS_DIR, "*", "session.json"))):
                key = os.path.basename(os.path.dirname(d))
                try:
                    sess = json.load(open(d, encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                items.append({
                    "accountKey": key,
                    "tail": key[:8],
                    "userId": str(sess.get("userId") or ""),
                    "hasServiceToken": bool(sess.get("serviceToken") and sess.get("ssecurity")),
                })
            return self._json({"ok": True, "archived": items})
        if p == "/api/accounts":
            if not self._is_admin():
                return self._json({"ok": False, "error": "仅管理员可查看多账号列表"}, 403)
            res = HC.call("interconnect.listAccounts", {}, timeout=8)
            return self._json({"ok": "_error" not in res,
                               "accounts": res.get("accounts") or [],
                               "error": res.get("_error", "")})
        if p == "/api/account/qr-image":
            sid = (urllib.parse.parse_qs(parsed.query).get("sid") or [""])[0]
            with ACCOUNT_LOCK:
                s = ACCOUNT_SESSIONS.get(sid)
                body = s.qr_bytes if s else b""
                allowed = bool(s) and _session_owner_ok(s, self.gw)
            if not body:
                return self._json({"ok": False, "error": "二维码已过期，请重新获取"}, 404)
            if not allowed:
                return self._json({"ok": False, "error": "这个二维码不是你的登录会话"}, 403)
            return self._bytes(body, "image/png")
        if p == "/api/account/qr-poll":
            sid = (urllib.parse.parse_qs(parsed.query).get("sid") or [""])[0]
            return self._json(account_poll(sid, self.gw))
        if p == "/api/hcsettings":
            res = HC.call("interconnect.getFeatureSettings", {}, timeout=6)
            return self._json({"ok": "_error" not in res, "settings": res.get("settings", {}),
                               "error": res.get("_error", "")})
        if p == "/api/remote/status":
            st = remote_status()
            accounts = list(st.get("accounts") or [])
            if not self._is_owner():
                st = dict(st, accounts=[])     # 账号目录只给管理员看
            try:
                xuid = _user_account_uid(self._scope_uid())
                st["accountReady"] = bool(xuid) and any(
                    str(a).startswith(xuid + "-") for a in accounts)
            except Exception:
                st["accountReady"] = False
            return self._json(st)
        if p == "/api/logs":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                lines = max(10, min(2000, int((qs.get("lines") or ["200"])[0])))
            except Exception:
                lines = 200
            try:
                with open(os.path.join(LOG_DIR, "app.log"), "r", encoding="utf-8", errors="replace") as f:
                    tail = f.readlines()[-lines:]
                files = sorted(n for n in os.listdir(LOG_DIR) if n.endswith(".log"))
                return self._json({"ok": True, "dir": LOG_DIR, "files": files, "text": "".join(tail)})
            except Exception as e:
                return self._json({"ok": False, "error": str(e), "dir": LOG_DIR}, 400)
        if p == "/api/logs/download":
            try:
                with open(os.path.join(LOG_DIR, "app.log"), "rb") as f:
                    data = f.read()
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 400)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", "attachment; filename=\"mike-hyper-app.log\"")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(data)
        if p == "/api/backup/accounts":
            return self._json(backup_accounts_view())
        if p == DELETE_MODE_SETTING:
            return self._json({"ok": True, "delete_mode": delete_mode(self._scope_uid()),
                               "modes": list(DELETE_MODES), "labels": DELETE_MODE_LABELS})
        if p == BROADCAST_TARGETS_SETTING:
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可查看定向发现设置"}, 403)
            return self._json({"ok": True, "targets": load_broadcast_targets(),
                               "targetedDiscovery": load_targeted_discovery(),
                               "assist": load_assist_broadcast(),
                               "assistTargets": load_assist_targets(),
                               "max": MAX_BROADCAST_TARGETS})
        if p == LYRA_PROXY_SETTING:
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可查看代理设置"}, 403)
            return self._json({"ok": True, "settings": load_proxy_settings()})
        if p == "/api/settings/logging":
            level, days = load_logging_config(self._scope_uid())
            return self._json({"ok": True, "level": level, "keep_days": days,
                               "levels": list(LOG_LEVELS), "keep_options": list(LOG_KEEP_DAYS)})
        if p == "/api/cloud-registration/status":
            qs = urllib.parse.parse_qs(parsed.query)
            key, err = _scoped_cloud_key(self._scope_uid(), (qs.get("accountKey") or [""])[0],
                                         self._is_owner())
            if err:
                return self._json({"ok": False, "error": err})
            out = cloud_registration("status", key)
            try:
                out["heartbeat"] = cloud_heartbeat_status()
            except Exception:
                pass
            return self._json(out)
        if p == "/api/cloud-registration/devices":
            qs = urllib.parse.parse_qs(parsed.query)
            key, err = _scoped_cloud_key(self._scope_uid(), (qs.get("accountKey") or [""])[0],
                                         self._is_owner())
            if err:
                return self._json({"ok": False, "error": err, "devices": []})
            return self._json(cloud_registration("list", key))
        if p == "/api/fileshare/info":
            out = {"available": False, "folders": [], "rows": [], "reason": "", "broadcast": {}}
            try:
                uid = self._scope_uid()
                out["default_root"] = backup_info.user_container(uid)
                out["data_root"] = users_map.data_root(uid)
                # 备份根（= SMB 共享根）：备份设置里设的 path，没设过回落第一个授权目录
                out["backup_root"] = backup_info._container_dir()
                # 这个备份根到底是不是用户设过的、目录在不在：
                # 没设过时别把「还没建出来的默认位置」显示成他配置过的路径。
                try:
                    _sv = backup_info.settings_view()
                except Exception:
                    _sv = {}
                out["backup_root_configured"] = bool(_sv.get("pathConfigured"))
                out["backup_root_exists"] = os.path.isdir(str(out["backup_root"] or ""))
                # 文件管理只显示属于本 fnOS 用户的目录（/vol<N>/<uid>/...），
                # 管理员也一样——不能看到别人的授权目录。
                def _mine(path):
                    p = str(path or "").rstrip("/")
                    return any(p.startswith("/%s/%s/" % (v, uid)) or p == "/%s/%s" % (v, uid)
                               for v in ("vol1", "vol2", "vol3", "vol4"))
                # 系统里真实授权给本应用的目录（应用只能读到这些）
                try:
                    shared = [f for f in trim_api.shared_folders()
                              if not _is_backup_authorized_path(f)
                              and not users_map.camera_related(f) and _mine(f)]
                except Exception:
                    shared = []
                shared_set = set(str(f).rstrip("/") for f in shared)
                # 文件管理列表 = 该用户的授权目录列表（可多个、互相独立）
                listed = []
                for path in users_map.folders(uid):
                    p2 = str(path).rstrip("/")
                    if p2 and p2 not in listed:
                        listed.append(p2)
                # 2026-12-27：不再把系统里「顺手共享过」的目录补进列表。
                # 那会让用户看到自己从没在应用里授权过的路径（用户反馈「路径串了」），
                # 现在列表只认 users_map 里该用户自己的授权记录；shared 只作为标志位。
                devdir = os.path.join(out["backup_root"], "device")
                rows = []
                excluded = []
                for p2 in listed:
                    # 2026-12-27：备份目录本身（含其上级/下级）不进软链接列表。
                    # 它就是软链接的挂载位置，加进去会自引用成环。
                    # 2026-12-27 用户反馈：这条以前以「⛓ 备份目录…」形式挂在列表末尾，
                    # 主账号有、子账号没有，看着像多出来的目录 → 直接不列（rows / excluded 都不放）。
                    if users_map.backup_related(p2, out["backup_root"]):
                        continue
                    # 监控录像目录不进文件管理列表（不给手机投影/删除录像）
                    if users_map.camera_related(p2):
                        continue
                    name = os.path.basename(p2) or p2
                    rows.append({
                        "path": p2,
                        "name": name,
                        "exists": os.path.isdir(p2),
                        "readable": os.access(p2, os.R_OK),
                        "shared": p2 in shared_set,
                        "projection": os.path.join(devdir, name),
                    })
                out["rows"] = rows
                out["excluded"] = excluded
                out["folders"] = [r["path"] for r in rows if r["exists"]]
                # 互传保存目录常驻展示：它是应用自己的接收目录，前端不允许取消授权
                out["receive_dir"] = self._scope_receive_dir()
                out["available"] = True
            except Exception as e:
                out["reason"] = str(e)
            try:
                guard = smb_guard()
                if not self._is_owner():
                    # 普通用户只看自己的共享：系统 samba 文件清单与别的 uid 不暴露
                    mine_uid = str(self._scope_uid() or "")
                    guard = dict(guard,
                                 system=[],
                                 fixed=[],
                                 shares=[s for s in (guard.get("shares") or [])
                                         if str(s) == mine_uid])
                out["smb_guard"] = guard
            except Exception as e:
                out["smb_guard"] = {"ok": False, "warnings": [str(e)]}
            try:
                out["broadcast"] = {"running": _smbd_running(), "ours": fs_share_enabled(),
                                    "name": read_device_name(),
                                    "backup_display_name": _smb_display_name()}
            except Exception:
                pass
            return self._json(out)
        if p == "/api/backup/info":
            data = backup_info.overview()
            # 全局设置里的备份根可能指向别的用户目录，只给管理员看
            if not self.gw.get("admin"):
                data["configured_path"] = ""
            return self._json(data)
        if p == "/api/backup/device":
            qs = urllib.parse.parse_qs(parsed.query)
            nm = (qs.get("name") or [""])[0]
            return self._json(backup_info.device_detail(nm, (qs.get("account") or [""])[0]))
        if p == "/api/backup/trash":
            qs = urllib.parse.parse_qs(parsed.query)
            return self._json(backup_info.list_trash((qs.get("account") or [""])[0]))
        if p == "/api/backup/log":
            q = urllib.parse.parse_qs(parsed.query)
            return self._json({"items": backup_info.list_op_log((q.get("limit") or ["50"])[0])})
        if p == "/api/backup/schedule":
            return self._json(backup_info.schedule_status())
        if p == "/api/backup/records":
            return self._json(backup_info.list_records())
        if p == "/api/backup/reception":
            return self._json(backup_reception.status(self._scope_uid()))
        if p == "/api/backup/settings":
            return self._json(backup_info.settings_view())
        if p == "/api/backup/restore-sources":
            q = urllib.parse.parse_qs(parsed.query)
            return self._json(backup_info.restore_sources((q.get("name") or [""])[0], (q.get("account") or [""])[0]))
        if p == "/api/backup/batch":
            q = urllib.parse.parse_qs(parsed.query)
            nm = (q.get("name") or [""])[0]
            bid = (q.get("id") or [""])[0]
            return self._json(backup_info.batch_detail(nm, bid, (q.get("account") or [""])[0]))
        if p.startswith("/api/"):
            return self._json({"error": "unknown api"}, 404)
        return self._static(p)

    # 普通用户也能做的写操作（互传发送、重新发现、校验）。其余一律管理员。
    # 普通用户也要能做的事：互传发送/重新发现/校验，以及填写自己的 SMB 密码
    # 小米账号登录按 fnOS 用户各自绑定（users_map.bind 保证一个系统用户
    # 只串一个小米账号），所以普通用户也要能扫码登录 / 退出自己的那份。
    _POST_USER_ALLOWED = ("/api/send", "/api/refresh", "/api/ping", "/api/backup/verify",
                          "/api/my-smb", "/api/account/qr", "/api/account/logout",
                          # 监控配置是设备级的（所有 fnOS 账号共用一份，只有管理员能改）；
                          # 这里列出来只为让非管理员拿到处理函数里的明确 403 提示，不是授权写
                          "/api/camera/storage", "/api/camera/camera",
                          "/api/camera/delete", "/api/camera/settings", "/api/camera/probe",
                          "/api/fileshare/claim", "/api/diag/client",
                          # 2026-12-26 口径：这些设置按 fnOS 用户单独存，普通用户可改自己的那份
                          "/api/fileshare/revoke", "/api/backup/settings",
                          # 定时维护「立即执行」只动自己容器
                          "/api/backup/schedule",
                          "/api/settings/delete-mode",
                          # 云端登记按小米账号隔离：绑了自己账号的用户能登记/注销自己那份
                          "/api/cloud-registration",
                          # 迁移旧备份路径：只作用于该 fnOS 用户自己的容器
                          "/api/backup/migrate",
                          # 互传接收目录：普通用户改自己那份（后端校验只能选自己空间里的目录）
                          "/api/settings/receive-dir",
                          # 设备备份数据删除：只作用于自己容器里的设备目录
                          "/api/backup/device/delete")

    # 设备级 / 全局配置的写操作不在上面的白名单里 → 只有管理员能改（2026-12-27 口径统一：
    # 「管理员」就是 fnOS 管理员，不再区分 uid 1000）。数据类操作按 _scope_uid 隔离在自己容器里。

    def do_POST(self):
        self._t0 = time.monotonic()
        self.gw = self._gateway_user()
        if not self.gw.get("trusted"):
            return self._json({"ok": False, "error": "仅本机应用进程或统一网关可访问"}, 403)
        backup_info.set_scope(self._scope_uid())
        p = urllib.parse.urlparse(self.path).path
        # 设备控制（/control/*）走反代：按账号隔离在 _proxy_remote_http 里做，
        # 所以必须排在前面的通用白名单闸之前（2026-12-27 开放给所有人时补）。
        if self._dispatch_remote():
            return
        # 互传 / 妙播先只给管理员：/api/send、/api/refresh 原来在普通用户白名单里，
        # 这里先拦，免得绕过界面直接给「别人的设备」发文件。
        # 2026-12-27 多账号：绑定了自己小米账号的普通用户，也能用互传（只看自己账号的设备）
        if _admin_only_api(p) and not self.gw.get("admin") \
                and not _user_account_uid(self._scope_uid()):
            return self._json({"ok": False, "adminOnly": True,
                               "error": "设备互传与妙播需要绑定你自己的小米账号（当前身份：%s）"
                                        % (self.gw.get("name") or "未识别")}, 403)
        # 分权：经网关来的非管理员，只放行白名单；本机直连（无网关 header）视作运维通道。
        if p not in self._POST_USER_ALLOWED and self.gw.get("viaGateway") and not self.gw.get("admin"):
            return self._json({
                "ok": False,
                "error": "仅管理员可执行此操作（当前身份：%s）" % (self.gw.get("name") or "未识别"),
            }, 403)
        if p == "/api/remote/start":
            ok, err = remote_start()
            return self._json({"ok": ok, "error": err, "remote": remote_status()},
                              200 if ok else 500)
        if p == "/api/remote/stop":
            ok, err = remote_stop()
            return self._json({"ok": ok, "error": err, "remote": remote_status()},
                              200 if ok else 500)
        if p == "/api/backup/trash":
            data = self._body_json()
            return self._json(backup_info.trash_batch(
                str(data.get("name") or ""), str(data.get("batch") or ""),
                str(data.get("account") or "")))
        if p == "/api/backup/device/delete":
            data = self._body_json()
            return self._json(backup_info.delete_device(
                str(data.get("name") or ""), str(data.get("account") or ""),
                data.get("confirm") is True))
        if p == "/api/backup/restore":
            data = self._body_json()
            return self._json(backup_info.restore_trash(
                str(data.get("name") or ""), str(data.get("trash_id") or ""),
                str(data.get("account") or "")))
        if p == "/api/backup/reception":
            return self._json(backup_reception.scan())
        if p == "/api/camera/storage":
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可修改监控配置"}, 403)
            uid = self._camera_scope_uid()
            d = self._body_json()
            root = str(d.get("root") or "").strip()
            if not camera_store.valid_root(root):
                return self._json({"ok": False,
                                   "error": "存储根目录要填绝对路径（以 / 开头），不能含 ..、空段、反斜杠、盘符或编码空字符"}, 400)
            if not os.path.isdir(root):
                # 默认根（应用 share 下的 camera/<uid>）可能还没建，保存时自动创建；
                # 用户手填的其他不存在目录仍拒绝，避免静默落到错误位置。
                if root.rstrip("/") == camera_store.default_storage_root(uid).rstrip("/"):
                    try:
                        os.makedirs(root, exist_ok=True)
                    except OSError as exc:
                        return self._json({"ok": False,
                                           "error": "无法创建默认存储根目录：%s" % exc}, 400)
                else:
                    return self._json({"ok": False, "error": "存储根目录不存在：%s" % root}, 400)
            if not os.access(root, os.W_OK):
                return self._json({"ok": False, "error": "存储根目录不可写：%s" % root}, 400)
            state = camera_store.load(uid)
            state["storageRoot"] = root
            camera_store.save(uid, state)
            exists = os.path.isdir(root)
            writable = bool(exists and os.access(root, os.W_OK))
            return self._json({"ok": True, "storageRoot": root, "exists": exists,
                               "writable": writable, **camera_view(uid, state, admin=self._is_owner())})
        if p == "/api/camera/camera":
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可修改监控配置"}, 403)
            uid = self._camera_scope_uid()
            d = self._body_json()
            raw = d.get("camera") if isinstance(d.get("camera"), dict) else d
            state = camera_store.load(uid)
            editing = str(raw.get("id") or "")
            if editing and not camera_store.find_camera(state, editing):
                editing = ""
            cam, err = camera_store.validate_camera(state, raw, editing)
            if err:
                return self._json({"ok": False, "error": err}, 400)
            idx = next((i for i, c in enumerate(state["cameras"]) if c.get("id") == cam["id"]), -1)
            if idx >= 0:
                state["cameras"][idx] = cam
            else:
                if len(state["cameras"]) >= camera_store.MAX_CAMERAS:
                    return self._json({"ok": False,
                                       "error": "最多添加 %d 台摄像头" % camera_store.MAX_CAMERAS}, 400)
                state["cameras"].append(cam)
            camera_store.save(uid, state)
            return self._json({"ok": True, "camera": cam, "added": idx < 0, **camera_view(uid, state, admin=self._is_owner())})
        if p == "/api/camera/delete":
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可修改监控配置"}, 403)
            uid = self._camera_scope_uid()
            d = self._body_json()
            cid = str(d.get("id") or "")
            state = camera_store.load(uid)
            before = len(state["cameras"])
            state["cameras"] = [c for c in state["cameras"] if c.get("id") != cid]
            if len(state["cameras"]) == before:
                return self._json({"ok": False, "error": "没有这台摄像头"}, 404)
            camera_store.save(uid, state)
            return self._json({"ok": True, **camera_view(uid, state, admin=self._is_owner())})
        if p == "/api/camera/settings":
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可修改监控配置"}, 403)
            uid = self._camera_scope_uid()
            d = self._body_json()
            state = camera_store.load(uid)
            if "days" in d:
                try:
                    days = int(d.get("days"))
                except (TypeError, ValueError):
                    days = -1
                if days not in camera_store.DAY_OPTIONS:
                    return self._json({"ok": False,
                                       "error": "循环天数只能是 1 / 3 / 5 / 7 / 30"}, 400)
                state["days"] = days
            if "quality" in d:
                q = str(d.get("quality") or "")
                if q not in camera_store.QUALITIES:
                    return self._json({"ok": False, "error": "清晰度不在支持列表里"}, 400)
                state["quality"] = q
            if "enabled" in d:
                state["enabled"] = bool(d.get("enabled"))
            camera_store.save(uid, state)
            return self._json({"ok": True, **camera_view(uid, state, admin=self._is_owner())})
        if p == "/api/camera/probe":
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可修改监控配置"}, 403)
            d = self._body_json()
            raw = d.get("camera") if isinstance(d.get("camera"), dict) else d
            if not isinstance(raw, dict):
                return self._json({"ok": False, "error": "参数格式不对"}, 400)
            return self._json(camera_probe(raw))
        if p == "/api/my-smb":
            uid = str(self.gw.get("uid") or "")
            name = str(self.gw.get("name") or "").strip()
            if not uid or not name:
                return self._json({"ok": False,
                                   "error": "需要在应用入口里访问（识别不到 fnOS 账号）"}, 403)
            d = self._body_json() or {}
            # 2026-12-30 起 SMB 凭据由应用生成并随连接下发，用户不需要知道。
            # 这个接口只做两件事：首次确保配置、改共享根目录。
            # 共享根不接受手填：必须是宿主选过并授权给本应用的目录，
            # 否则会出现「路径配了但应用没权限读写」的假成功。
            root = d.get("root")
            if root is not None:
                root = str(root or "").strip()
                if root:
                    if not root.startswith("/"):
                        return self._json({"ok": False, "error": "共享根必须是绝对路径"}, 400)
                    root = os.path.normpath(root)
                    if not os.path.isdir(root):
                        return self._json({"ok": False,
                                           "error": "目录不存在：%s（请在界面用「选择并授权目录」重新选）" % root},
                                          400)
                    try:
                        os.listdir(root)
                    except OSError as exc:
                        return self._json({
                            "ok": False,
                            "error": "目录选好了但应用读不进去（%s）：需要宿主授权给澎湃互联后再试" % exc,
                        }, 403)
            cfg = users_map.smb(uid) or {}
            if not cfg.get("user"):
                # 首次配置：账号名 = 系统用户名，密码由应用生成
                ok, err = users_map.set_smb(uid, user=name, root=root)
            else:
                ok, err = users_map.set_storage(uid, user=name, root=root)
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            # 共享段跟着走：valid users 就是这个名字
            sok, sreason = users_map.sync_share(uid)
            # 私有 smbd 的 passdb 由应用自己写（smbpasswd 命令只有 root 能用）
            _rewrite_smb_passdb()
            warn = ""
            try:
                # 密码存在 profile 里，运行时配置只是指针；强制刷新一次让运行时
                # 按新指纹重新加载 profile（否则密码改了但配置没变，运行时不重读）。
                sync_storage_to_identity(force_write=True)
            except Exception as exc:
                warn = str(exc)
            if not sok:
                warn = (warn + "；" if warn else "") + sreason
            ok_v, reason = _probe_smb(uid)      # 存完立刻真连一次，别等手机报错
            return self._json({"ok": True, "smbReady": True, "warning": warn,
                               "verified": ok_v, "reason": reason})
        if p == "/api/accounts-bind":
            # 管理员把某个小米账号绑到 / 解绑自某个 fnOS 用户。
            # 解绑必须带 confirm —— 前端弹窗里让管理员确认「备份数据已妥善处理」。
            d = self._body_json()
            key = str(d.get("accountKey") or "")
            if not key:
                return self._json({"ok": False, "error": "缺少小米账号标识"}, 400)
            if d.get("unbind"):
                if not d.get("confirm"):
                    return self._json({
                        "ok": False, "needConfirm": True,
                        "error": "解绑前需要确认备份数据已妥善处理"}, 400)
                res = unbind_mi_account(key)
                return self._json(res, 200 if res.get("ok") else 400)
            uid = str(d.get("uid") or "")
            if not uid:
                return self._json({"ok": False, "error": "缺少 fnOS 用户"}, 400)
            ok, err = users_map.bind_account(
                key, uid, str(d.get("username") or ""), key[:8],
                user_id=_account_key_userid(key))
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            # 绑的是「当前登录的那个账号」时，顺手把存储配置对齐到新用户
            # （数据根 / SMB 凭据）。不是当前账号就跳过——身份目录的 account_uid
            # 对不上时 sync 会报错，那属于正常情况，不该让绑定失败。
            warn = ""
            try:
                if key == _storage_account_key():
                    sync_storage_to_identity()
            except Exception as exc:
                warn = str(exc)
            return self._json({"ok": True, "uid": uid, "warning": warn})
        if p == "/api/users-map":
            # 非管理员在前面的白名单检查里已经被拦下；这里再兜一层
            if not self._is_admin() and self.gw.get("viaGateway"):
                return self._json({"ok": False, "error": "仅管理员可配置用户映射"}, 403)
            d = self._body_json()
            uid = str(d.get("uid") or "").strip()
            if not uid:
                return self._json({"ok": False, "error": "缺少 uid"}, 400)
            if d.get("unbind"):
                # 解绑后该用户下次登录会重新建立绑定（换小米账号的唯一出口）
                if not users_map.unbind(uid):
                    return self._json({"ok": False, "error": "该用户没有可解绑的记录"}, 400)
                users_map.sync_share(uid)
                return self._json({"ok": True, "unbound": True, "users": users_map.view()})
            ok, err = users_map.set_storage(
                uid,
                data_root=(d.get("dataRoot") or None),
                user=d.get("smbUser"),
                # 2026-12-30 起密码由应用随机生成：界面不再提交 smbPassword。
                # 这里传 None = 保留已有密码（原本没有则自动生成）。
                password=None,
                # SMB 共享根：空串=回到默认推算，不传=不改
                root=(d.get("smbRoot") if d.get("smbRoot") is not None else None),
                share=d.get("share") or users_map.HYPER_SHARE,
            )
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            moved = ""
            if d.get("migrate"):
                mok, mmsg = migrate_account_data(uid)
                moved = mmsg
                if not mok:
                    return self._json({"ok": False, "error": mmsg,
                                       "users": users_map.view()}, 400)
            # 数据根变了 → 该用户的 [XiaomiStorage] 段跟着重写（没配就删掉）
            users_map.sync_share(uid)
            # 密码/账号变了 → 私有 smbd 的 passdb 跟着重写（smbd 每次认证重读，不用重启）
            _rewrite_smb_passdb()
            # 副账号的 localRoot 跟着共享根走（以前只更新主账号）。
            try:
                _sync_secondary_storage_for_user(uid, local_root=users_map.share_path(uid))
            except Exception:
                pass
            # 配完立刻让存储配置跟上（失败只回报，不回滚映射：映射是运维配置，不该被自动撤销）
            try:
                sync_storage_to_identity()
            except Exception as exc:
                err = str(exc)
            return self._json({"ok": True, "migrated": moved, "warning": err,
                               "users": users_map.view()})
        if p == "/api/backup/migrate":
            # 旧布局（带账号层 / 老路径）迁移：只动当前 fnOS 用户自己那份数据
            uid = self._scope_uid()
            out = backup_info.migrate_legacy(uid)
            if out.get("moved"):
                try:
                    sync_storage_to_identity()      # 存储配置跟着对齐
                except Exception:
                    pass
                try:
                    users_map.sync_share(uid)       # 共享段跟着重写
                except Exception:
                    pass
            return self._json(out)
        if p == "/api/backup/settings":
            data = self._body_json()
            # 定时维护是全局一份设置：只有管理员能改（普通用户改自己那份仍放行）
            if isinstance(data, dict) and ("scheduleEnabled" in data or "scheduleTime" in data) \
                    and not self._is_owner():
                return self._json({
                    "ok": False,
                    "error": "定时维护是全局设置，只有管理员能改；执行时按用户逐个维护，各人保留份数互不影响",
                    "settings": backup_info.settings_view()}, 403)
            return self._json(backup_info.update_settings(data))
        if p == "/api/backup/restore-cross":
            d = self._body_json()
            return self._json(backup_info.restore_from_device(
                str(d.get("target") or ""), str(d.get("source") or ""),
                str(d.get("batch") or ""), str(d.get("account") or "")))
        if p == "/api/backup/cleanup":
            folders = backup_info.account_folders() or [""]
            rows = [backup_info.enforce_retention(account=f) for f in folders]
            return self._json({
                "ok": all(r.get("ok") for r in rows),
                "removed": sum(int(r.get("removed") or 0) for r in rows),
                # keep 是「保留份数」设置值：前端在 removed=0 时用它提示
                # 「当前保留 N 份」，缺这个字段会显示成 0 份（2026-12-25 复核）
                "keep": max((int(r.get("keep") or 0) for r in rows), default=0),
                "details": [d for r in rows for d in (r.get("details") or [])],
                "accounts": folders,
            })
        if p == "/api/backup/verify":
            data = self._body_json()
            return self._json(backup_info.verify_batch(
                str(data.get("name") or ""), str(data.get("batch") or ""),
                account=str(data.get("account") or "")))
        if p == "/api/backup/schedule":
            data = self._body_json()
            return self._json(backup_info.run_scheduled(force=bool(data.get("force"))))
        if p == "/api/backup/purge":
            data = self._body_json()
            return self._json(backup_info.purge_trash(
                str(data.get("name") or ""), str(data.get("trash_id") or ""),
                str(data.get("account") or "")))
        if p == "/api/send":
            data = self._body_json()
            # 只能给自己账号的设备发（管理员也不例外）
            allowed = {str(d.get("id") or "")
                       for d in _visible_devices(HC.devices_cache or [], self._scope_uid())}
            wanted = [str(x) for x in (data.get("deviceIds") or [])] + [str(data.get("deviceId") or "")]
            if any(w and w not in allowed for w in wanted):
                return self._json({"ok": False, "error": "目标设备不属于你的小米账号"}, 403)
            # 多设备：deviceIds 数组。单个 deviceId 继续支持，脚本和老调用方还在用。
            ids = []
            for x in (data.get("deviceIds") or []):
                x = str(x or "").strip()
                if x and x not in ids:
                    ids.append(x)
            single = str(data.get("deviceId", "") or "").strip()
            if single:
                ids = [single]
            paths = data.get("filePaths") or []
            if ids and isinstance(data.get("filePath"), str) and data["filePath"]:
                paths = [data["filePath"]]
            if not isinstance(paths, list) or not paths:
                return self._json({"ok": False, "error": "缺少 filePaths（至少一个文件路径）"}, 400)
            clean = []
            uid_send = self._scope_uid()
            for x in paths:
                x = str(x)
                if not os.path.isabs(x):
                    return self._json({"ok": False,
                                       "error": "文件路径必须是绝对路径（HyperConnect 进程侧可见）: %s" % x}, 400)
                # 只能发自己空间里的文件（P1#4：原来只查绝对路径，能发别人的文件）
                if not backup_info._owned_by(x, uid_send):
                    return self._json({"ok": False,
                                       "error": "只能发送你自己空间里的文件（/vol<N>/%s/…）" % uid_send}, 403)
                clean.append(x)
            if not ids:
                return self._json({"ok": False, "error": "请选择目标设备（deviceIds）"}, 400)
            # 底层 sendFileTransfer 是单播，但 share_queue 是队列，多台会依次发出去。
            # 逐台调用并收集结果：一台失败不拖垮整批。
            results = []
            for did in ids:
                try:
                    res = HC.call("interconnect.sendFileTransfer",
                                  {"deviceId": did, "filePaths": clean}, timeout=10)
                except Exception as exc:
                    results.append({"deviceId": did, "ok": False, "error": str(exc)})
                    continue
                results.append({"deviceId": did, "ok": "_error" not in res,
                                "operationId": res.get("operationId", ""),
                                "error": res.get("_error", "")})
            failed = [r for r in results if not r["ok"]]
            return self._json({
                "ok": not failed,
                "total": len(results),
                "accepted": len(results) - len(failed),
                "results": results,
                "result": results[0] if len(results) == 1 else None,
                "error": "；".join("%s：%s" % (r["deviceId"], r["error"]) for r in failed),
            })
        if p == "/api/refresh":
            res = HC.call("interconnect.refreshFileTransferDiscovery", {}, timeout=6)
            warning = res.get("_error", "")
            if warning:
                # headless 长连接可能刚好断开：强制重连后重试一次，别把重连当失败弹给用户。
                with HC.lock:
                    old = HC.sock
                    HC.sock = None
                    if old is not None:
                        try:
                            old.close()
                        except Exception:
                            pass
                if HC.ensure():
                    res = HC.call("interconnect.refreshFileTransferDiscovery", {}, timeout=6)
                    warning = res.get("_error", "")
            # 多账号：回给前端的设备列表也要按账号过滤，别把别人账号的设备带出去
            return self._json({"ok": True, "result": res, "warning": warning,
                               "devices": _visible_devices(HC.devices_cache, self._scope_uid())})
        if p == "/api/audio/device":
            data = self._body_json()
            enabled = bool(data.get("enabled", True))
            local_enabled = bool(data.get("localEnabled", True))
            devices = data.get("devices")
            if devices is None:
                device = data.get("device") or _current_audio_config().get("device") or "default"
                devices = [device]
            if not enabled:
                # 停服务不需要打开声卡；此时设备正被 core 占用，探测必然 busy。
                ok, err = save_audio_device(devices, enabled, local_enabled, validate=False)
            else:
                cur = set(enumerate_audio_devices().get("current_devices") or [])
                ok, err = save_audio_device(devices, enabled, local_enabled,
                                            skip_validate=cur)
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            ok, err = save_mixplay_enabled(enabled)
            if not ok:
                return self._json({"ok": False, "error": err}, 500)
            if enabled:
                ok, err = restart_mixplay()
                msg = "声卡已保存，妙播 子服务已重启"
            else:
                ok, err = stop_mixplay()
                msg = "妙播 接收端已停用"
            if not ok:
                return self._json({"ok": False, "error": err}, 500)
            return self._json({"ok": True, "devices": devices, "enabled": enabled,
                               "localEnabled": local_enabled, "message": msg})
        if p == "/api/miplay/account":
            data = self._body_json()
            res = set_miplay_account(str((data or {}).get("userId") or ""))
            return self._json(res, 200 if res.get("ok") else 400)
        if p == "/api/miplay/outputs":
            data = self._body_json()
            outputs = data.get("outputs") if isinstance(data, dict) else None
            ok, clean, multi_ok, warning = save_miplay_outputs(outputs)
            if not ok:
                return self._json({"ok": False, "error": warning}, 400)
            return self._json({"ok": True, "outputs": clean,
                               "multiOutputSupported": bool(multi_ok),
                               "warning": warning})
        if p == "/api/miplay/sync-devices":
            ok, added, warning = sync_miplay_targets()
            if not ok:
                return self._json({"ok": False, "error": warning}, 400)
            if added:
                if read_mixplay_enabled():
                    rok, rerr = restart_mixplay()
                    if not rok:
                        return self._json({"ok": False, "added": added,
                                           "error": "已同步音箱，但 妙播 重启失败：%s" % rerr}, 500)
                    msg = "已同步 %d 台新音箱，妙播 已重启" % len(added)
                else:
                    msg = "已同步 %d 台新音箱（妙播已关闭，未重启）" % len(added)
            else:
                msg = "已是最新，没有新音箱"
            return self._json({"ok": True, "added": added, "message": msg})
        if p == "/api/miplay/name":
            data = self._body_json()
            name = str(data.get("name") or "").strip()
            # 走统一广播名，避免妙播与文件共享出现两个不同的名字
            ok, err = save_device_name(name)
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            if read_mixplay_enabled():
                ok, err = restart_mixplay()
                if not ok:
                    return self._json({"ok": False, "error": err}, 500)
                msg = "妙播 名称已保存并重启生效"
            else:
                msg = "妙播 名称已保存（妙播已关闭，未重启）"
            return self._json({"ok": True, "name": name, "message": msg})
        if p == "/api/device-name":
            data = self._body_json()
            name = str(data.get("name") or "").strip()
            ok, err = save_device_name(name)
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            restarted = []
            ok, err = restart_broadcast()
            if not ok:
                return self._json({"ok": False, "error": err, "name": name}, 500)
            restarted.append("广播服务")
            if read_mixplay_enabled():
                ok, err = restart_mixplay()
                if not ok:
                    return self._json({"ok": False, "error": err, "name": name,
                                       "restarted": restarted}, 500)
                restarted.append("妙播")
            msg = "广播名称已保存，广播服务已重启"
            if "妙播" in restarted:
                msg += "，妙播已同步重启"
            elif not read_mixplay_enabled():
                msg += "（妙播已关闭）"
            return self._json({"ok": True, "name": name,
                               "restarted": restarted, "message": msg})
        if p == "/api/account/qr":
            try:
                sid, s = account_start(self._scope_uid())
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 500)
            return self._json({"ok": True, "sid": sid,
                               "qr_url": "/api/account/qr-image?sid=" + urllib.parse.quote(sid),
                               "login_url": s.login_url})
        if p == "/api/accounts/import":
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可导入账号"}, 403)
            data = self._body_json()
            key = str(data.get("accountKey") or "").strip()
            if not re.fullmatch(r"[0-9a-f]{16,64}", key or ""):
                return self._json({"ok": False, "error": "accountKey 不合法"}, 400)
            path = os.path.join(ACCOUNT_SESSIONS_DIR, key, "session.json")
            try:
                sess = json.load(open(path, encoding="utf-8"))
            except (OSError, ValueError):
                return self._json({"ok": False, "error": "找不到这个账号的归档会话"}, 404)
            if not sess.get("serviceToken") or not sess.get("ssecurity"):
                return self._json({"ok": False, "error": "归档会话不完整（缺 serviceToken/ssecurity）"}, 400)
            res = HC.call("interconnect.syncAccount", {
                "loggedIn": True,
                "userId": str(sess.get("userId") or ""),
                "cUserId": sess.get("cUserId") or None,
                "serviceToken": sess["serviceToken"],
                "ssecurity": sess["ssecurity"],
            }, timeout=15)
            return self._json({
                "ok": "_error" not in res,
                "error": res.get("_error", ""),
                "userId": str(sess.get("userId") or ""),
                "accountKey": key,
            })
        if p == "/api/account/logout":
            # 本机只有一个活动小米会话：只有它的归属者（或本机所有者）才能退出，
            # 免得普通用户把管理员/别人的会话踢下线。
            st = account_status(self._scope_uid())
            if not self._is_owner() and not st.get("own"):
                return self._json({
                    "ok": False,
                    "error": "本机当前登录的不是你的小米账号，不能由你退出（请让本机所有者操作）",
                }, 403)
            return self._json(account_logout(self._scope_uid(), admin=self._is_admin()))
        if p == RECEIVE_DIR_SETTING:
            data = self._body_json()
            ok, err = save_receive_dir(str(data.get("receive_dir") or ""), self._scope_uid())
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            return self._json({"ok": True, "receive_dir": str(data.get("receive_dir")).strip(),
                               "message": "接收目录已保存并热更新（旧文件不搬迁）"})
        if p == LOGGING_SETTING:
            data = self._body_json()
            ok, msg = save_logging_config(data.get("level"), data.get("keep_days"),
                                          self._scope_uid())
            if not ok:
                return self._json({"ok": False, "error": msg}, 400)
            return self._json({"ok": True, "message": msg,
                               "level": LOG_STATE["level"], "keep_days": LOG_STATE["keep_days"]})
        if p == CLOUD_REG_SETTING:
            data = self._body_json()
            action = str(data.get("action") or "")
            if action not in ("publish", "retire"):
                return self._json({"ok": False, "error": "未知动作"}, 400)
            # 带账号才动得到副账号那一份登记，不带就是主账号
            key, err = _scoped_cloud_key(self._scope_uid(), str(data.get("accountKey") or ""),
                                         self._is_owner())
            if err:
                return self._json({"ok": False, "error": err})
            res = cloud_registration(action, key, str(data.get("did") or ""))
            return self._json(res, 200 if res.get("ok") else 400)
        if p == FS_BROADCAST_SETTING:
            data = self._body_json()
            ok, msg = save_fs_broadcast(bool(data.get("enabled")), self._scope_uid())
            if not ok:
                return self._json({"ok": False, "error": msg}, 400)
            return self._json({"ok": True, "enabled": bool(data.get("enabled")), "message": msg})
        if p == REMOTE_ENABLED_SETTING:
            data = self._body_json()
            ok, msg = save_remote_enabled(bool(data.get("enabled")))
            if not ok:
                return self._json({"ok": False, "error": msg}, 400)
            return self._json({"ok": True, "enabled": bool(data.get("enabled")), "message": msg})
        if p == "/api/settings/camera-enabled":
            if not self._is_admin():
                return self._json({"ok": False, "error": "仅管理员可修改监控管理开关"}, 403)
            data = self._body_json()
            ok, msg = save_camera_enabled(bool(data.get("enabled")))
            if not ok:
                return self._json({"ok": False, "error": msg}, 400)
            return self._json({"ok": True, "enabled": bool(data.get("enabled")), "message": msg})
        if p == MCP_SETTING:
            data = self._body_json()
            ok, msg = save_mcp_enabled(bool(data.get("enabled")))
            if not ok:
                return self._json({"ok": False, "error": msg}, 400)
            return self._json({"ok": True, "enabled": bool(data.get("enabled")), "message": msg,
                               "key": mcp_service.key_info(VAR_DIR).get("key") or ""})
        if p == MCP_API:
            data = self._body_json()
            action = str(data.get("action") or "regenerate")
            if action not in ("regenerate", "set"):
                return self._json({"ok": False, "error": "action 只支持 regenerate / set"}, 400)
            try:
                if action == "set":
                    key = mcp_service.set_key(VAR_DIR, str(data.get("key") or ""))
                else:
                    key = mcp_service.regenerate_key(VAR_DIR)
            except ValueError as e:
                return self._json({"ok": False, "error": str(e)}, 400)
            return self._json({"ok": True, "key": key,
                               "message": "已生成新秘钥，旧的立即失效"})
        if p == BACKUP_ROOT_SETTING:
            data = self._body_json()
            ok, err = save_backup_root(str(data.get("path") or ""), self._scope_uid())
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            return self._json({"ok": True, "path": str(data.get("path") or "").strip(),
                               "message": err})
        if p == "/api/backup/accounts":
            data = self._body_json()
            action = str(data.get("action") or "").strip().lower()
            if action == "sync":
                cur, err = record_backup_account()
                if err:
                    return self._json({"ok": False, "error": err}, 400)
                return self._json({"ok": True, "account": cur,
                                   "message": "已登记账号 %s" % cur.get("folder")})
            if action in ("enable_multi", "disable_multi"):
                key = str(data.get("accountKey") or "").strip()
                items = load_backup_accounts()
                acc = next((x for x in items if x.get("accountKey") == key), None)
                if acc is None:
                    return self._json({"ok": False, "error": "账号不存在"}, 400)
                if not os.path.isfile(os.path.join(ACCOUNT_SESSIONS_DIR, key, "session.json")):
                    return self._json({"ok": False, "error": "该账号没有留档会话，请重新扫码登录"}, 400)
                if action == "enable_multi":
                    # 2026-12-30 P0：会话不完整 / identity 不健康时不允许启用，
                    # 否则心跳会用主证书或空身份去 publish 这个账号。
                    try:
                        sess = json.loads(open(os.path.join(
                            ACCOUNT_SESSIONS_DIR, key, "session.json"),
                            encoding="utf-8").read())
                    except (OSError, ValueError):
                        sess = None
                    if not _session_ready(sess):
                        return self._json({"ok": False,
                                           "error": "该账号会话不完整，请重新扫码登录"}, 400)
                    ident = account_identity_dir(key)
                    iok, iwhy = (_identity_health(ident, str(acc.get("uid") or ""))
                                 if ident else (False, "缺少独立 identity"))
                    if not iok:
                        return self._json({"ok": False,
                                           "error": "该账号 identity 不健康：%s" % iwhy}, 400)
                    row = users_map.find_by_xiaomi(key) or {}
                    if row.get("uid"):
                        sok, swhy = _ensure_user_smb(
                            str(row.get("uid")), str(row.get("username") or ""))
                        if not sok:
                            return self._json({"ok": False, "error": swhy}, 400)
                acc["multiEnabled"] = action == "enable_multi"
                save_backup_accounts(items)
                ensure_account_ports()          # 端口落盘，子服务/云端/UI 三处同值
                sync_secondary_smb_state()
                script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                      "tools", "lyra-accounts.sh")
                try:
                    # 启用：start 只补起没跑起来的账号；停用：只停这一个账号，
                    # 不能把其他正在同时在线的账号一起停掉。
                    argv = ["bash", script, "start"] if acc["multiEnabled"] \
                        else ["bash", script, "stop-account", key]
                    subprocess.run(argv,
                                   capture_output=True, text=True, timeout=30)
                except Exception as e:
                    return self._json({"ok": False, "error": "子服务操作失败：%s" % e}, 500)
                return self._json({"ok": True, "message": "已%s多账号同时在线：%s" % (
                    "启用" if acc["multiEnabled"] else "停用", acc.get("folder"))})
            if action == "remove":
                key = str(data.get("accountKey") or "").strip()
                all_items = load_backup_accounts()
                target = next((x for x in all_items if x.get("accountKey") == key), None)
                items = [x for x in all_items if x.get("accountKey") != key]
                save_backup_accounts(items)
                # 删记录必须连带收拾：停掉这个账号的轻量子服务，并抹掉留档会话
                # （留档会话含账号凭证；记录删了凭证还躺在盘上就是隐性泄漏）。
                note = ""
                if target and target.get("multiEnabled"):
                    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                          "tools", "lyra-accounts.sh")
                    try:
                        subprocess.run(["bash", script, "stop-account", key],
                                       capture_output=True, text=True, timeout=30)
                        note = "，已停子服务"
                    except Exception:
                        note = "，子服务停止失败"
                sess = os.path.join(ACCOUNT_SESSIONS_DIR, key)
                if os.path.isdir(sess):
                    try:
                        shutil.rmtree(sess)
                        note += "，已删留档会话"
                    except OSError:
                        note += "，留档会话删除失败"
                return self._json({"ok": True, "message": "已删除记录" + note})
            return self._json({"ok": False, "error": "未知操作"}, 400)
        if p == DELETE_MODE_SETTING:
            data = self._body_json()
            ok, msg = save_delete_mode(data.get("delete_mode"), self._scope_uid())
            if not ok:
                return self._json({"ok": False, "error": msg}, 400)
            return self._json({"ok": True, "delete_mode": delete_mode(self._scope_uid()),
                               "message": msg})
        if p == BROADCAST_TARGETS_SETTING:
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可修改定向发现"}, 403)
            data = self._body_json()
            targets = load_broadcast_targets()
            targeted = load_targeted_discovery()
            assist_targets = load_assist_targets()
            if "targets" in data:
                targets, err = normalize_broadcast_targets(data.get("targets"))
                if err:
                    return self._json({"ok": False, "error": err}, 400)
            if "assistTargets" in data:
                assist_targets, err = normalize_broadcast_targets(
                    data.get("assistTargets"), label=" NAS 对端")
                if err:
                    return self._json({"ok": False, "error": err}, 400)
            if "assist" in data and not isinstance(data.get("assist"), bool):
                return self._json({"ok": False, "error": "协助广播开关必须是布尔值"}, 400)
            if ("targetedDiscovery" in data
                    and not isinstance(data.get("targetedDiscovery"), bool)):
                return self._json({"ok": False, "error": "定向发现开关必须是布尔值"}, 400)
            try:
                if "targets" in data:
                    save_lyra_setting("broadcastTargets", targets)
                if "targetedDiscovery" in data:
                    save_lyra_setting("targetedDiscovery",
                                      bool(data.get("targetedDiscovery")))
                if "assistTargets" in data:
                    save_lyra_setting("assistTargets", assist_targets)
                if "assist" in data:
                    save_lyra_setting("assistBroadcast", bool(data.get("assist")))
            except Exception as exc:
                return self._json({"ok": False, "error": "写入设置失败：%s" % exc}, 500)
            targeted = load_targeted_discovery()
            assist = load_assist_broadcast()
            warning = ""
            if targeted and not targets:
                warning = "定向发现已开启，但还没有填写目标 IP，不会发送额外公告。"
            if assist and not assist_targets:
                msg = "协助广播已开启，但还没有填写 NAS 对端 IP，不会探测或中继。"
                warning = (warning + " " + msg) if warning else msg
            return self._json({"ok": True, "targets": targets,
                               "targetedDiscovery": targeted,
                               "assist": assist,
                               "assistTargets": assist_targets,
                               "warning": warning,
                               "message": "已保存定向发现（手机目标 %d 个，定向发现%s，NAS 对端 %d 个，协助广播%s）"
                                          % (len(targets), "已开启" if targeted else "已关闭",
                                             len(assist_targets),
                                             "已开启" if assist else "已关闭")})
        if p == LYRA_PROXY_SETTING:
            if not self._is_owner():
                return self._json({"ok": False, "error": "仅管理员可修改代理设置"}, 403)
            data = self._body_json()
            updates, err = normalize_proxy_settings(data)
            if err:
                return self._json({"ok": False, "error": err}, 400)
            try:
                save_lyra_settings(updates)
            except Exception as exc:
                return self._json({"ok": False, "error": "写入设置失败：%s" % exc}, 500)
            return self._json({"ok": True, "settings": load_proxy_settings(),
                               "message": "代理设置已保存"})
        if p == ACCOUNT_SCOPE_SETTING:
            data = self._body_json()
            ok, err = save_account_scope(str(data.get("account_scope") or ""))
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            return self._json({"ok": True, "account_scope": ACCOUNT_SCOPE,
                               "message": "账号范围已保存：" + ACCOUNT_SCOPE_LABELS.get(ACCOUNT_SCOPE, ACCOUNT_SCOPE)})
        if p == "/api/diag/client":
            # 授权/选择器失败发生在飞牛宿主那一侧，后端收不到请求，只有前端能拿到报错原文。
            # 这里把它写进 app.log（截断 + 去换行），排障时直接看日志即可。
            data = self._body_json()
            tag = str(data.get("tag") or "")[:40]
            msg = " ".join(str(data.get("msg") or "").split())[:600]
            extra = " ".join(str(data.get("extra") or "").split())[:300]
            web_diag_log("client", tag=tag, msg=_redact_text(msg), extra=_redact_text(extra),
                         uid=self.gw.get("uid") or "", user=self.gw.get("name") or "",
                         admin=bool(self.gw.get("admin")))
            app_log("warn", "客户端报错[%s] uid=%s user=%s admin=%s: %s%s"
                    % (tag, self.gw.get("uid") or "-", self.gw.get("name") or "-",
                       bool(self.gw.get("admin")), msg,
                       (" | " + extra) if extra else ""))
            return self._json({"ok": True})
        if p == "/api/fileshare/claim":
            # 用户用飞牛选择器授权完目录后回填。选择器跑在用户自己的会话里，
            # 但为防手滑选了别人的共享，这里再按 uid 校验一次，越界就地撤销。
            data = self._body_json()
            path = str(data.get("path") or "").strip()
            uid = self._scope_uid()
            if not path.startswith("/"):
                return self._json({"ok": False, "error": "路径必须是绝对路径"}, 400)
            norm = path.rstrip("/")
            if not any(norm == "/%s/%s" % (v, uid) or norm.startswith("/%s/%s/" % (v, uid))
                       for v in ("vol1", "vol2", "vol3", "vol4")):
                try:
                    trim_api.del_shared_folder(path)     # 不是自己的目录 → 立刻收回授权
                except Exception:
                    pass
                return self._json({"ok": False,
                                   "error": "只能授权自己账号目录下的文件夹（当前：/vol*/%s/）" % uid}, 403)
            # 备份目录本身不能进软链接列表：它就是软链接的挂载位置，会形成循环。
            try:
                _bkroot = str(backup_info._container_dir() or "").rstrip("/")
            except Exception:
                _bkroot = ""
            if users_map.backup_related(norm, _bkroot):
                return self._json({
                    "ok": False,
                    "error": "备份目录（%s）不能加进软链接列表：它本身就是软链接的挂载位置，加进去会形成循环" % _bkroot,
                }, 400)
            if users_map.camera_related(norm):
                return self._json({
                    "ok": False,
                    "error": "监控录像目录不能加进文件管理列表（避免手机经软链看到或删除录像）",
                }, 400)
            if not os.path.isdir(norm):
                return self._json({"ok": False, "error": "目录不存在或不可读：%s" % norm}, 400)
            # 用户级授权（宿主的 authorize-user-file）是否真的让「应用」能读写，
            # 只能当场试一次：应用是单进程、以应用账号运行，读不了就是没授到位。
            try:
                os.listdir(norm)
            except OSError as exc:
                return self._json({
                    "ok": False,
                    "error": "目录已选中，但应用读不进去（%s）。这一项需要管理员用「授权目录」"
                             "把该目录授权给澎湃互联，或者让管理员按同样属主权限建好目录。" % exc,
                }, 403)
            # 2026-12-26 口径：一次授权只是往该用户的文件管理列表里加一项，
            # 不再把它升格成全局数据根 —— 备份根只在「备份」页设定，
            # SMB 共享根跟着备份根走（没设过备份根时才回落第一个授权目录）。
            ok, err, folders = users_map.add_folder(uid, norm)
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            users_map.sync_share(uid)          # 备份根没设过时，共享段跟着第一个授权目录
            _relink_projection(uid)
            return self._json({"ok": True, "path": norm, "folders": folders,
                               "dataRoot": users_map.data_root(uid),
                               "share": users_map.hyper_share(uid)})
        if p == "/api/fileshare/revoke":
            data = self._body_json()
            path = str(data.get("path") or "").strip()
            if not path.startswith("/"):
                return self._json({"ok": False, "error": "路径必须是绝对路径"}, 400)
            # 只能取消自己目录下的授权：否则别的管理员能把 mike 的共享目录撤掉。
            uid = self._scope_uid()
            norm = path.rstrip("/")
            if not any(norm == "/%s/%s" % (v, uid) or norm.startswith("/%s/%s/" % (v, uid))
                       for v in ("vol1", "vol2", "vol3", "vol4")):
                return self._json({"ok": False,
                                   "error": "只能取消自己账号目录下的授权（当前：/vol*/%s/）" % uid}, 403)
            try:
                trim_api.del_shared_folder(path)
            except Exception as e:
                # 系统侧已经撤掉（或本来就没授）也照样把列表项删掉，别让列表卡住
                pass
            ok, err, folders = users_map.remove_folder(uid, norm)
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            users_map.sync_share(uid)
            _relink_projection(uid)
            return self._json({"ok": True, "path": path, "folders": folders})
        return self._json({"error": "unknown api"}, 404)


class GatewayProxyHandler(BaseHTTPRequestHandler):
    """把统一网关 /app/mike-hyper/* 转发到本机 127.0.0.1:18081。"""

    protocol_version = "HTTP/1.1"
    server_version = "mike-hyper-gateway"

    def log_message(self, fmt, *args):
        app_log("debug", "gateway: " + fmt % args)

    def _diag_request(self, status, started=None, **extra):
        try:
            path, query_keys, has_token = _diag_url(self.path)
            uid = str(self.headers.get("X-Trim-Userid") or "")
            user = str(self.headers.get("X-Trim-Username") or "")
            admin = str(self.headers.get("X-Trim-Isadmin") or "").lower() == "true"
            fields = {
                "method": self.command,
                "path": path,
                "query_keys": query_keys,
                "has_token": has_token,
                "uid": uid,
                "user": user,
                "admin": admin,
                "status": status,
                "ms": int((time.monotonic() - started) * 1000) if started is not None else None,
                "ua": str(self.headers.get("User-Agent") or "")[:180],
            }
            fields.update(extra)
            web_diag_log("gateway", **fields)
        except Exception:
            pass

    def _proxy(self):
        started = time.monotonic()
        # 身份头只认网关（root）注入的。本机其它用户连 app.sock 直接拒绝，不能只删头再转发：
        # 转发连接来自本进程（uid 887），18081 会把它当可信运维通道（owner + 默认 uid 1000），
        # 等于本地用户绕过权限（2026-12-28 修 P1#5）。
        if not _trusted_peer(self.connection):
            self._diag_request(403, started, error="untrusted_peer")
            body = '{"ok": false, "error": "仅统一网关可访问"}'.encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        full_path = self.path or "/"
        raw_path = full_path.split("?", 1)[0]
        prefix = "/app/mike-hyper"
        # WebSocket 不能在 http.client 里转发：升级后改走原始 socket 隧道。
        if (self.headers.get("Upgrade") or "").strip().lower() == "websocket":
            rest = full_path[len(prefix):] if full_path.startswith(prefix) else full_path
            if not rest.startswith("/"):
                rest = "/" + rest
            self._diag_request(101, started, upgrade="websocket")
            return _tunnel_websocket(self, PORT, rest)
        # 网关入口不带尾斜杠时，相对资源会被解析到 /app/style.css；301 到带斜杠路径。
        # 必须保留 query（app center 的 token 就在 query 里），否则跳转后会被判 invalid token。
        if raw_path == prefix:
            suffix = full_path[len(raw_path):]
            self._diag_request(301, started, location_path=prefix + "/",
                               location_has_token=bool(suffix))
            self.send_response(301)
            self.send_header("Location", prefix + "/" + suffix)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        path = full_path[len(prefix):] if full_path.startswith(prefix) else full_path
        if not path.startswith("/"):
            path = "/" + path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {}
        for key, value in self.headers.items():
            if key.lower() in {"host", "content-length", "connection",
                               "transfer-encoding", "upgrade", "x-local-token"}:
                continue
            headers[key] = value
        headers["Host"] = "127.0.0.1:%d" % PORT
        headers["X-Local-Token"] = LOCAL_CALL_TOKEN
        headers["Connection"] = "close"
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
        try:
            conn.request(self.command, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            self.send_response(resp.status, resp.reason)
            for key, value in resp.getheaders():
                if key.lower() in {"connection", "transfer-encoding",
                                   "content-length", "keep-alive"}:
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self._diag_request(resp.status, started, upstream_bytes=len(data))
            if self.command != "HEAD":
                self.wfile.write(data)
        except Exception as exc:
            self._diag_request(502, started, error=type(exc).__name__)
            try:
                self.send_error(502, "gateway proxy failed: %s" % type(exc).__name__)
            except Exception:
                pass
        finally:
            conn.close()

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_DELETE = _proxy
    do_PATCH = _proxy
    do_HEAD = _proxy


class GatewayUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def start_gateway_proxy():
    """在 ${TRIM_APPDEST}/app.sock 提供统一网关入口；失败不影响端口入口。"""
    appdest = os.environ.get("TRIM_APPDEST") or APP_DIR
    sock_path = os.path.join(appdest, "app.sock")
    try:
        if os.path.exists(sock_path) or os.path.islink(sock_path):
            os.unlink(sock_path)
        srv = GatewayUnixServer(sock_path, GatewayProxyHandler)
        try:
            os.chmod(sock_path, 0o660)
        except OSError:
            pass
        threading.Thread(target=srv.serve_forever, name="gateway-proxy",
                         daemon=True).start()
        print("gateway proxy listening on %s -> 127.0.0.1:%d" % (sock_path, PORT),
              flush=True)
    except Exception as exc:
        print("gateway proxy disabled: %s: %s" % (type(exc).__name__, exc),
              flush=True)


def _log_maintenance():
    while True:
        time.sleep(600)
        prune_logs()


def main():
    if not os.path.isdir(WEB_ROOT):
        print("FATAL: web root missing: %s" % WEB_ROOT, flush=True)
        return 1
    ensure_device_name()
    ensure_logs_dir()
    LOG_STATE["level"], LOG_STATE["keep_days"] = load_logging_config()
    prune_logs(force=True)
    threading.Thread(target=_log_maintenance, name="log-prune", daemon=True).start()
    # 多用户（2026-12-27）：启动后把「fnOS 用户 → 小米账号 → 接收目录」整表下发给 HC，
    # 之后每 5 分钟对账一次（HC 重启也不会丢）。
    threading.Thread(target=_receive_dirs_sync_loop, name="receive-dirs", daemon=True).start()
    # 启动兜底：env 缺 RECEIVE_DIR 时从管理员(1000)的 receiveDir 补全局（1.4.1 迁移缺口）
    try:
        _bootstrap_receive_dir()
    except Exception:
        pass
    app_log("info", "启动：日志等级=%s 保留=%d 天" % (LOG_STATE["level"], LOG_STATE["keep_days"]))
    ensure_default_mixplay_name()
    start_speaker_stream()
    start_gateway_proxy()
    try:
        _g = smb_guard()
        if _g.get("warnings"):
            print("[smb-guard] " + "; ".join(_g["warnings"]), flush=True)
    except Exception:
        pass
    # 每用户共享段对账（方案 D）：include 行 + 有数据根的用户各一份 <uid>.conf。
    # 这两步都在应用自己的 var 目录里写，不需要 root；samba 在每次连接时重读。
    try:
        _inc_ok, _inc_msg = users_map.ensure_include()
        if not _inc_ok:
            print("[smb-share] " + _inc_msg, flush=True)
        _shr = users_map.sync_all_shares()
        app_log("info", "SMB 共享段对账：生成 %s，清理 %s"
                % (",".join(_shr.get("written") or []) or "无",
                   ",".join(_shr.get("removed") or []) or "无"))
        if _shr.get("errors"):
            print("[smb-share] " + "; ".join(_shr["errors"]), flush=True)
        try:
            _created = ensure_bound_smb_credentials()
            if _created:
                app_log("info", "补生成 SMB 凭据：%s" % ",".join(_created))
        except Exception as exc:
            print("[smb-share] 补 SMB 凭据失败：%s" % exc, flush=True)
    except Exception as exc:
        print("[smb-share] 对账失败：%s" % exc, flush=True)

    try:
        # 启动时按 fnOS 用户各自重投影一次（各自的备份根 + 授权目录）
        for _row in users_map.view():
            _uid = str(_row.get("uid") or "")
            if _uid:
                backup_info.relink_projection(_uid)
    except Exception:
        pass

    def _maintenance_loop():
        while True:
            try:
                # 按 fnOS 用户逐个跑：定时维护与回收站清理都在各自的容器里
                backup_info.run_scheduled_all()
                backup_info.purge_all_users()
                backup_reception.scan()
                sync_secondary_smb_state()      # 主账号登录状态变化时校正副账号目录权限
            except Exception:
                pass
            time.sleep(120)

    threading.Thread(target=_maintenance_loop, name="backup-maintenance", daemon=True).start()
    try:
        sync_secondary_smb_state()      # 启动时按主账号登录状态校正副账号 SMB
    except Exception:
        pass
    try:
        ensure_account_ports()          # 老数据没有 kcpPort 时补齐并落盘
    except Exception:
        pass
    try:
        _backfill_binding_userids()     # 老绑定补 userId（设备归属判定要用）
    except Exception:
        pass
    try:
        # 启动自愈：存储绑定必须和身份目录的 account_uid 一致，
        # 否则 DFS 判 "File service belongs to another account"，文件服务/备份全挂。
        sync_storage_to_identity()
    except Exception:
        pass

    def _cloud_heartbeat_loop():
        time.sleep(15)                      # 等运行时与会话就绪
        while True:
            try:
                ok = cloud_heartbeat_once()
            except Exception as e:
                ok = False
                CLOUD_HEARTBEAT_STATE["fails"] = CLOUD_HEARTBEAT_STATE.get("fails", 0) + 1
                # 未捕获异常也必须落日志：这正是 12-30 静默停摆 76 分钟的成因
                _append_heartbeat_log(False, 0, "心跳异常: %s: %s"
                                      % (type(e).__name__, str(e)[:200]))
            # 连续失败退避到 5 分钟，成功回到正常间隔
            delay = CLOUD_HEARTBEAT_SEC if ok or CLOUD_HEARTBEAT_STATE.get("fails", 0) < 3 else 300
            time.sleep(delay)

    threading.Thread(target=_cloud_heartbeat_loop, name="cloud-heartbeat", daemon=True).start()
    srv = ThreadingHTTPServer((WEB_BIND, PORT), Handler)
    srv.daemon_threads = True
    print("澎湃互联 Web console listening %s:%d (receive_dir=%s)" % (WEB_BIND, PORT, RECEIVE_DIR),
          flush=True)
    # AI 接口（MCP）：开关是持久值，应用起来时自己恢复监听；关着就什么都不做
    if read_mcp_enabled():
        _mok, _merr = mcp_service.start(VAR_DIR, PORT, local_token=LOCAL_CALL_TOKEN)
        app_log("info", "AI 接口（MCP）：%s" % (
            "已监听 127.0.0.1:%d" % mcp_service.status().get("port") if _mok else _merr))
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
