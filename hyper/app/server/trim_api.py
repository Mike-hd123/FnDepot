"""飞牛开放 API 客户端（trim.file.sharedAccess scope）。

照搬云微（mike-woc）的做法：走 unix socket + Bearer token 调 fnOS 开放 API，
用于列出/删除本应用的共享授权目录。

鉴权三件套（缺一即 403/401）：
  1. 进程运行用户在 TrimApiUsers 组（cmd/install_callback 幂等补组）
  2. Authorization: Bearer ${TRIM_API_TOKEN}（appcenter 启动时注入 env，每次现读）
  3. 包 config/resource 声明 "api-scope": trim.file.sharedAccess

token 只在内存用，不落盘、不写日志、不返回前端。
"""

from __future__ import annotations

import json
import os
import socket

SOCKET_PATH = os.environ.get("TRIM_OPEN_API_SOCKET", "/var/run/trim_open_gateway_apiscope.socket")
APP_NAME = os.environ.get("TRIM_APPNAME", "mike-hyper")


def _token():
    return (os.environ.get("TRIM_API_TOKEN") or "").strip()


def available():
    """面板进程当前是否具备调用条件。"""
    return bool(_token()) and os.path.exists(SOCKET_PATH)


def call(req, data=None, timeout=10):
    """调一次开放 API。返回 dict：{code, msg, data}；环境不满足抛 RuntimeError。"""
    token = _token()
    if not token:
        raise RuntimeError("TRIM_API_TOKEN 未注入（需以 fnOS 应用中心方式启动，且包已声明 api-scope）")
    if not os.path.exists(SOCKET_PATH):
        raise RuntimeError("开放 API socket 不存在：%s" % SOCKET_PATH)
    body = json.dumps({
        "reqId": str(os.getpid()),
        "req": req,
        "appName": APP_NAME,
        "data": data or {},
    }).encode()
    payload = (
        b"POST /api/v1/trimapp HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        b"Authorization: Bearer " + token.encode() + b"\r\n"
        b"Connection: close\r\n\r\n" + body
    )
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(SOCKET_PATH)
        s.sendall(payload)
        chunks = []
        while True:
            part = s.recv(65536)
            if not part:
                break
            chunks.append(part)
    finally:
        s.close()
    raw = b"".join(chunks)
    # 拆 HTTP 响应头
    head, _, rest = raw.partition(b"\r\n\r\n")
    if not rest:
        raise RuntimeError("开放 API 响应为空")
    try:
        return json.loads(rest.decode("utf-8", "replace"))
    except Exception as exc:
        raise RuntimeError("开放 API 响应解析失败：%s" % exc)


def shared_folders():
    """本应用已获授权的共享目录绝对路径列表。"""
    resp = call("trim.file.getSharedAccessibleFolders")
    if resp.get("code") != 0:
        raise RuntimeError("getSharedAccessibleFolders 失败：code=%s %s"
                           % (resp.get("code"), resp.get("msg") or ""))
    paths = (resp.get("data") or {}).get("paths")
    return paths if isinstance(paths, list) else []


def del_shared_folder(path):
    """取消某个共享目录对本应用的授权。"""
    resp = call("trim.file.delSharedAccessibleFolder", {"path": path})
    if resp.get("code") != 0:
        raise RuntimeError("delSharedAccessibleFolder 失败：code=%s %s"
                           % (resp.get("code"), resp.get("msg") or ""))
    return True
