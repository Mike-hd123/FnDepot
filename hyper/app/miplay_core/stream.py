"""Tiny chunked HTTP WAV egress for XiaoAi speakers.

Each GET registers its own fanout subscription, so a slow/paused speaker only
accumulates ring drops and never stalls the 妙播 producer or other sinks.
"""

from __future__ import annotations

import logging
import re
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .fanout import Fanout, Subscription

log = logging.getLogger("miplay_core.stream")


def wav_header(sample_rate: int = 44100, channels: int = 2,
               sample_width: int = 2) -> bytes:
    frame = channels * sample_width
    fmt = struct.pack("<HHIIHH", 1, channels, sample_rate,
                      sample_rate * frame, frame, sample_width * 8)
    size = 0x7FFFFF00
    return (b"RIFF" + struct.pack("<I", size + 16 + 8 + 12) + b"WAVE"
            + b"fmt " + struct.pack("<I", 16) + fmt
            + b"data" + struct.pack("<I", size))


class StreamServer:
    """Serves ``/stream/live.wav`` and ``/stream/<did>/live.wav``."""

    def __init__(self, cfg: Any, fanout: Fanout, idle_timeout: float = 2.0):
        self.cfg = cfg
        self.fanout = fanout
        # PCM 断流超过 idle_timeout 就主动关掉这条 HTTP 流：音箱读到 EOF 才会
        # 退出"播放中"状态。否则连接一直挂着但没数据，音箱会永远显示在播放。
        self.idle_timeout = float(idle_timeout)
        # 每个音箱连接都回退这么多音频再开始播：两台音箱因此对齐到同一时间轴。
        frame = int(cfg.channels) * int(cfg.sample_width)
        self._prefill_bytes = int(cfg.sample_rate) * frame * 300 // 1000
        self._subs: set[Subscription] = set()
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.clients = 0

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                log.debug("stream http: " + fmt, *args)

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path != "/stream/live.wav" and not re.fullmatch(
                        r"/stream/[^/]+/live.wav", path):
                    self.send_error(404)
                    return
                outer._serve(self)

            def do_HEAD(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.end_headers()

        self._httpd = ThreadingHTTPServer(
            (self.cfg.stream_bind_host, self.cfg.stream_bind_port), Handler
        )
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name="miplay-wav-stream", daemon=True)
        self._thread.start()
        log.info("WAV stream listening on %s:%d",
                 self.cfg.stream_bind_host, self._httpd.server_address[1])

    @property
    def bound_port(self) -> int:
        return self._httpd.server_address[1] if self._httpd else 0

    def url(self, did: str = "") -> str:
        """Advertised URL, using the real port when bind port is ephemeral."""
        host = self.cfg.stream_advertise_host or self.cfg.host
        host = "127.0.0.1" if host in ("0.0.0.0", "") else host
        port = (self.cfg.stream_advertise_port or self.bound_port
                or self.cfg.stream_bind_port)
        suffix = f"/stream/{did}/live.wav" if did else "/stream/live.wav"
        return f"http://{host}:{port}{suffix}"

    def _serve(self, handler: BaseHTTPRequestHandler) -> None:
        log.info("stream GET %s from %s", handler.path,
                 handler.client_address[0] if handler.client_address else "?")
        sub = self.fanout.subscribe(
            f"http:{handler.client_address[0]}:{id(handler)}",
            prefill_bytes=self._prefill_bytes,
        )
        # 先等到第一块 PCM 再回 200。断流期间（用户已经停止投送）直接 404：
        # 音箱拿到失败会退出播放，而"能打开、立刻 EOF"的流会让它一直停在
        # “播放中”并每 2~4.5 秒重连一次，界面看起来像没停。
        # 推流刚开始、或手机侧刚重连时，PCM 可能要等一会儿才来。
        # 只等 0.4 秒就回 404 会让音箱直接退出播放，这里放宽到 3 秒。
        first = sub.read(3.0)
        if first is None:
            sub.close()
            log.info("stream GET %s refused: no pcm", handler.path)
            handler.send_error(404)
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "audio/wav")
        handler.send_header("Cache-Control", "no-cache, no-store")
        handler.send_header("Connection", "close")
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.end_headers()
        with self._lock:
            self._subs.add(sub)
            self.clients += 1
        try:
            # 裸 WAV 流：先写标准 RIFF/WAVE 头，随后直接写 PCM 字节。
            # 不用 Transfer-Encoding: chunked —— 嵌入式播放器（小米音箱）
            # 对 chunked + 裸头发混合格式解析失败（"有反应但没声音"）。
            # Connection: close 让对端读到 EOF；WAV 头的超长 data 字段表示流式未知长度。
            handler.wfile.write(wav_header(
                self.cfg.sample_rate, self.cfg.channels, self.cfg.sample_width
            ))
            handler.wfile.write(first)
            handler.wfile.flush()
            last_data = time.monotonic()
            while True:
                chunk = sub.read(0.5)
                if chunk is None:
                    idle = time.monotonic() - last_data
                    if idle > self.idle_timeout:
                        log.info("stream idle %.1fs, closing client %s",
                                 self.idle_timeout,
                                 handler.client_address[0] if handler.client_address else "?")
                        break
                    # 空档里补静音，而不是干等：音箱拿到的是连续数据流，
                    # 不会因为几百毫秒没数据就重开连接（重开会导致音量/进度重置）。
                    frame = self.cfg.channels * self.cfg.sample_width
                    handler.wfile.write(
                        b"\x00" * (self.cfg.sample_rate * frame // 20)
                    )
                    handler.wfile.flush()
                    continue
                last_data = time.monotonic()
                handler.wfile.write(chunk)
                handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log.debug("stream client dropped: %s", type(exc).__name__)
        finally:
            sub.close()
            with self._lock:
                self._subs.discard(sub)
                self.clients = max(0, self.clients - 1)

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        with self._lock:
            subs = list(self._subs)
            self._subs.clear()
        for sub in subs:
            sub.close()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None
