#!/usr/bin/env python3
"""备份信息页本地预览：真实 backup_info 逻辑 + 假备份树，起一个只读 Web 服务。

用法：
    python3 tools/preview_backup_page.py                # 默认 http://127.0.0.1:18098/#backup（mock 数据）
    python3 tools/preview_backup_page.py --real          # 用真机备份目录（需有读取权限）
    python3 tools/preview_backup_page.py --port 18097 --mock-root /tmp/bkp

mock 树结构（与真机一致）：
    <root>/<账号>/backups/guicang-devices/<型号--12位ID>/
        .AppBackup/<20261222_090000>/<包名>/*        → 应用数据
        .AllBackup/<20261222_090000>/<分类>/*        → 数据目录（images/download/DCIM…）
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(os.path.dirname(HERE), "app", "server")
WEB = os.path.join(SERVER, "web")
sys.path.insert(0, SERVER)

import backup_info  # noqa: E402

CT = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
      ".css": "text/css; charset=utf-8", ".png": "image/png", ".svg": "image/svg+xml",
      ".json": "application/json; charset=utf-8"}

MOCK_APP_JSON = {
    "roots": ["{root}/小米账号-3853-mock/backups/guicang-devices"],
    "settings": {"retention": 3, "scheduleEnabled": True, "scheduleTime": "03:15"},
    "receiverEnabled": True, "receiverPaused": False,
    "devices": [
        {"id": "abc123def456", "name": "MePro", "model": "Xiaomi 14",
         "marketName": "Xiaomi 14", "online": True, "lastSeen": 1766400000},
        {"id": "99887766aabb", "name": "Redmi-Note", "model": "Redmi Note 12",
         "marketName": "Redmi Note 12", "online": False, "lastSeen": 1766200000},
        {"id": "cafebabe0011", "name": "Mi11", "model": "Mi 11",
         "marketName": "Mi 11", "online": False, "lastSeen": 1765000000},
    ],
    "records": [],
}


def build_mock(root: str) -> str:
    """生成一台有备份的设备 + 一台未备份的链接设备，返回 application.json 路径。"""
    acc = os.path.join(root, "小米账号-3853-mock")
    dev = os.path.join(acc, "backups", "guicang-devices", "MePro--abc123def456")
    files = {
        ".AppBackup/20261220_031500/com.tencent.mm/files/msg.db": 120_000,
        ".AppBackup/20261220_031500/com.android.chrome/cache/cache.bin": 60_000,
        ".AllBackup/20261220_031500/images/IMG_0001.jpg": 300_000,
        ".AllBackup/20261220_031500/download/doc.zip": 40_000,
        ".AllBackup/20261221_031500/images/IMG_0002.jpg": 180_000,
    }
    for rel, size in files.items():
        p = os.path.join(dev, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(b"\0" * size)
    # 未备份的链接设备：目录不存在，只在 application.json 的 devices 里
    state = os.path.join(root, "state")
    os.makedirs(state, exist_ok=True)
    app_json = os.path.join(state, "application.json")
    cfg = json.loads(json.dumps(MOCK_APP_JSON))
    cfg["roots"] = [r.replace("{root}", root) for r in cfg["roots"]]
    with open(app_json, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    return app_json


def make_handler():
    class H(BaseHTTPRequestHandler):
        def _json(self, obj, code=200):
            b = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            p, q = u.path, urllib.parse.parse_qs(u.query)
            try:
                if p == "/api/backup/info":
                    return self._json(backup_info.overview())
                if p == "/api/backup/device":
                    return self._json(backup_info.device_detail((q.get("name") or [""])[0]))
                if p == "/api/backup/batch":
                    return self._json(backup_info.batch_detail(
                        (q.get("name") or [""])[0], (q.get("id") or [""])[0]))
                if p.startswith("/api/"):
                    return self._json({"error": "预览服务未实现该接口", "path": p})
                f = os.path.join(WEB, "index.html" if p in ("/", "") else p.lstrip("/"))
                if not os.path.isfile(f):
                    self.send_response(404)
                    self.end_headers()
                    return
                data = open(f, "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", CT.get(os.path.splitext(f)[1], "application/octet-stream"))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as exc:  # 预览期把异常直接吐给页面，方便定位
                self._json({"error": "%s: %s" % (type(exc).__name__, exc)}, 500)

        def log_message(self, *a):
            pass

    return H


def main():
    ap = argparse.ArgumentParser(description="备份信息页本地预览（mock 数据，只读）")
    ap.add_argument("--port", type=int, default=18098)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--mock-root", default="", help="mock 备份树位置（默认临时目录）")
    ap.add_argument("--real", action="store_true", help="用真机备份目录，不生成 mock")
    args = ap.parse_args()

    tmp = ""
    if not args.real:
        tmp = args.mock_root or tempfile.mkdtemp(prefix="bkp-preview-")
        os.makedirs(tmp, exist_ok=True)
        backup_info.APP_JSON = build_mock(tmp)
        backup_info.FALLBACK_ROOTS = [tmp]
        print("mock 备份树: %s" % tmp)

    url = "http://%s:%d/#backup" % (args.bind, args.port)
    print("备份信息页预览: %s  (Ctrl-C 退出)" % url, flush=True)
    try:
        ThreadingHTTPServer((args.bind, args.port), make_handler()).serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if tmp and not args.mock_root:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
