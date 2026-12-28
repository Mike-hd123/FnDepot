#!/usr/bin/env python3
"""SMB 专用端口（1445）→ 系统 smbd（445）的本机 TCP 转发。

小米智能存储固定用 1445 端口连 NAS 的 SMB；而全新安装的 fnOS 系统 smbd 默认只在
445（`smb ports = 445 1445` 那行只有管理员手工加过）。应用是低权用户改不了
/etc/samba，于是用本机转发保证 1445 一定可用：0.0.0.0:1445 → 127.0.0.1:445。

SMB 会话本身不感知转发，系统 samba 的按用户共享隔离（%Y）照常生效。
用法：smb-port-fwd.py [--listen 1445] [--target 445]
"""
import argparse
import os
import socket
import threading


def pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client, target):
    try:
        upstream = socket.create_connection(target, timeout=5)
    except OSError:
        try:
            client.close()
        except OSError:
            pass
        return
    threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
    pipe(upstream, client)
    for sock in (client, upstream):
        try:
            sock.close()
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", type=int, default=1445)
    ap.add_argument("--target", type=int, default=445)
    ap.add_argument("--bind", default="0.0.0.0")
    args = ap.parse_args()
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((args.bind, args.listen))
    except OSError as exc:
        print("bind %s:%d 失败：%s" % (args.bind, args.listen, exc), flush=True)
        return 1
    srv.listen(64)
    print("SMB 端口转发 %s:%d -> 127.0.0.1:%d" % (args.bind, args.listen, args.target), flush=True)
    while True:
        try:
            client, _ = srv.accept()
        except OSError:
            continue
        threading.Thread(target=handle, args=(client, ("127.0.0.1", args.target)), daemon=True).start()


if __name__ == "__main__":
    raise SystemExit(main())
