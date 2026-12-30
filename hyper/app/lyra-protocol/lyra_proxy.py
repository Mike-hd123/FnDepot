#!/usr/bin/env python3
"""Same-subnet relay for peer NAS's Lyra KCP, DFS data and SMB ports.

The Xiaomi client only connects to devices it considers on its local link.
This relay lets MePro advertise a peer NAS under MePro's LAN address while
forwarding the peer's real KCP, DFS data and SMB traffic to the peer NAS.
Each UDP client gets its own upstream socket, so multiple clients and fixed
KCP conv values do not collide.

Multi-peer (2026-12-30): a single process can now relay several peers at once
by writing the upstream host into each port pair:

    --udp 49521@192.168.2.2:49520 --udp 49541@192.168.6.2:49520
    --tcp 1446@192.168.2.2:1445   --tcp 1447@192.168.6.2:1445

The bare LISTEN:TARGET form keeps working and falls back to --target-host, so
existing one-peer setups need no change.
"""
import argparse
import selectors
import socket
import threading
import time


def log(message):
    print("[%s] %s" % (time.strftime("%F %T"), message), flush=True)


def udp_forwarder(listen_host, listen_port, target_host, target_port, bind_host=None):
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((listen_host, listen_port))
    listener.setblocking(False)
    selector = selectors.DefaultSelector()
    selector.register(listener, selectors.EVENT_READ, None)
    clients = {}
    upstreams = {}
    target = (target_host, target_port)
    log("udp listening %s:%d -> %s:%d" % (listen_host, listen_port, target_host, target_port))
    while True:
        try:
            events = selector.select(timeout=5)
        except OSError:
            continue
        for key, _ in events:
            sock = key.fileobj
            if sock is listener:
                try:
                    data, address = listener.recvfrom(65535)
                except OSError:
                    continue
                upstream = clients.get(address)
                if upstream is None:
                    upstream = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    upstream.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    if bind_host:
                        upstream.bind((bind_host, 0))
                    upstream.setblocking(False)
                    clients[address] = upstream
                    upstreams[upstream] = address
                    selector.register(upstream, selectors.EVENT_READ, None)
                try:
                    upstream.sendto(data, target)
                except OSError as exc:
                    log("udp send failed: %s" % exc)
            else:
                try:
                    data, _ = sock.recvfrom(65535)
                except OSError:
                    continue
                client = upstreams.get(sock)
                if client is None:
                    continue
                try:
                    listener.sendto(data, client)
                except OSError:
                    pass


def relay_tcp(client, target):
    upstream = None
    try:
        upstream = socket.create_connection(target, timeout=5)
        client.settimeout(None)
        upstream.settimeout(None)

        def pump(source, destination):
            try:
                while True:
                    data = source.recv(65536)
                    if not data:
                        break
                    destination.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    destination.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        threads = [
            threading.Thread(target=pump, args=(client, upstream), daemon=True),
            threading.Thread(target=pump, args=(upstream, client), daemon=True),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    except OSError:
        pass
    finally:
        for item in (client, upstream):
            if item is not None:
                try:
                    item.close()
                except OSError:
                    pass


def tcp_forwarder(listen_host, listen_port, target_host, target_port):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((listen_host, listen_port))
    server.listen(64)
    log("tcp listening %s:%d -> %s:%d" % (listen_host, listen_port, target_host, target_port))
    while True:
        try:
            client, _ = server.accept()
        except OSError:
            continue
        threading.Thread(target=relay_tcp,
                         args=(client, (target_host, target_port)), daemon=True).start()


def split_host(text):
    """'49521@192.168.2.2' -> (49521, '192.168.2.2'); '49521' -> (49521, None)."""
    if "@" in text:
        head, host = text.split("@", 1)
        host = host.strip()
    else:
        head, host = text, None
    return int(head), (host or None)


def parse_port_pair(text):
    try:
        listen_text, target = text.rsplit(":", 1)
        listen, host = split_host(listen_text)
        target = int(target)
    except (ValueError, AttributeError):
        raise argparse.ArgumentTypeError("expected LISTEN[@HOST]:TARGET")
    if not (1 <= listen <= 65535 and 1 <= target <= 65535):
        raise argparse.ArgumentTypeError("port out of range")
    return listen, host, target


def parse_port_range(text):
    try:
        start_text, count = text.rsplit(":", 1)
        start, host = split_host(start_text)
        count = int(count)
    except (ValueError, AttributeError):
        raise argparse.ArgumentTypeError("expected START[@HOST]:COUNT")
    if not (1 <= start <= 65535 and 1 <= count <= 256 and start + count - 1 <= 65535):
        raise argparse.ArgumentTypeError("range out of bounds")
    return start, count, host


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen-host", required=True)
    parser.add_argument("--target-host",
                        help="default upstream host; may be omitted when every "
                             "port pair carries its own @HOST")
    parser.add_argument("--bind-host", help="source address for upstream sockets")
    parser.add_argument("--udp", action="append", type=parse_port_pair, default=[],
                        metavar="LISTEN[@HOST]:TARGET")
    parser.add_argument("--udp-range", action="append", type=parse_port_range, default=[],
                        metavar="START[@HOST]:COUNT",
                        help="forward the same port range on listen and target hosts")
    parser.add_argument("--tcp", action="append", type=parse_port_pair, default=[],
                        metavar="LISTEN[@HOST]:TARGET")
    args = parser.parse_args()
    if not args.udp and not args.udp_range and not args.tcp:
        parser.error("at least one --udp or --tcp pair is required")

    # 每台 peer 的目标主机：pair 自带的 @HOST 优先，否则用 --target-host。
    def upstream_host(pair_host):
        host = pair_host or args.target_host
        if not host:
            parser.error("--target-host is required unless every --udp/--tcp/"
                         "--udp-range carries its own @HOST")
        return host

    threads = []
    for start, count, pair_host in args.udp_range:
        host = upstream_host(pair_host)
        for port in range(start, start + count):
            threads.append(threading.Thread(
                target=udp_forwarder,
                args=(args.listen_host, port, host, port, args.bind_host),
                daemon=True))
    for listen, pair_host, target in args.udp:
        threads.append(threading.Thread(
            target=udp_forwarder,
            args=(args.listen_host, listen, upstream_host(pair_host), target,
                  args.bind_host),
            daemon=True))
    for listen, pair_host, target in args.tcp:
        threads.append(threading.Thread(
            target=tcp_forwarder,
            args=(args.listen_host, listen, upstream_host(pair_host), target),
            daemon=True))
    for thread in threads:
        thread.start()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
