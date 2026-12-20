"""Minimal PCM fanout: one producer, many independent consumers.

The ring buffer overwrites its oldest bytes when full.  A consumer whose
cursor falls behind simply skips the overwritten range; it can therefore
never slow down the producer or another consumer.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

log = logging.getLogger("miplay_core.fanout")


class RingBuffer:
    """Byte-oriented circular buffer with absolute-offset cursors."""

    def __init__(self, capacity_bytes: int):
        if capacity_bytes < 16:
            raise ValueError("ring capacity too small")
        self.capacity = int(capacity_bytes)
        self._buf = bytearray(self.capacity)
        self._start = 0       # absolute offset of oldest valid byte
        self._written = 0     # absolute offset after newest byte
        self._dropped = 0
        self._cond = threading.Condition()

    @property
    def written_bytes(self) -> int:
        with self._cond:
            return self._written

    @property
    def dropped_bytes(self) -> int:
        with self._cond:
            return self._dropped

    def write(self, data: bytes) -> None:
        if not data:
            return
        data = bytes(data)
        n = len(data)
        with self._cond:
            if n >= self.capacity:
                data = data[-self.capacity:]
                n = self.capacity
            new_start = max(self._start, self._written + n - self.capacity)
            self._dropped += new_start - self._start
            self._start = new_start
            pos = self._written % self.capacity
            first = min(n, self.capacity - pos)
            self._buf[pos:pos + first] = data[:first]
            if first < n:
                self._buf[:n - first] = data[first:]
            self._written += n
            self._cond.notify_all()

    def read(self, cursor: int, max_bytes: int = 16384,
             timeout: float = 0.5) -> tuple[bytes, int] | None:
        """Read at most ``max_bytes`` from ``cursor``; None on timeout.

        Returns the data and the caller's new cursor.  A caller that fell
        behind is advanced to the oldest still-buffered byte.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while cursor >= self._written:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)
            if cursor < self._start:
                cursor = self._start
            n = min(max(0, int(max_bytes)), self._written - cursor)
            if not n:
                return None
            pos = cursor % self.capacity
            first = min(n, self.capacity - pos)
            out = bytes(self._buf[pos:pos + first])
            if first < n:
                out += bytes(self._buf[:n - first])
            cursor += n
            return out, cursor

    def stats(self) -> dict[str, int]:
        with self._cond:
            return {
                "capacity_bytes": self.capacity,
                "buffered_bytes": self._written - self._start,
                "written_bytes": self._written,
                "dropped_bytes": self._dropped,
            }


class Subscription:
    """Per-consumer cursor over a shared :class:`RingBuffer`."""

    def __init__(self, name: str, ring: RingBuffer, max_bytes: int = 16384,
                 prefill_bytes: int = 0):
        self.name = name
        self._ring = ring
        # 从「当前写入位置 - prefill」开始，而不是从最新字节开始：
        # 两台音箱是各自独立拉 HTTP 的，连接时间差几百毫秒，若都从"此刻"开始
        # 它们播放的音频就相差同样多，听起来是回声、忽大忽小、像在互相追。
        # 统一回溯固定一段，两者就落在同一条时间轴上（还顺带是个抖动缓冲）。
        oldest = max(0, ring.written_bytes - ring.capacity)
        self._cursor = max(ring.written_bytes - max(0, int(prefill_bytes)), oldest)
        self._max_bytes = max_bytes
        self._delivered = 0
        self._skipped = 0
        self._closed = threading.Event()

    def read(self, timeout: float = 0.5) -> bytes | None:
        if self._closed.is_set():
            return None
        result = self._ring.read(self._cursor, self._max_bytes, timeout)
        if result is None:
            return None
        data, new_cursor = result
        self._skipped += new_cursor - self._cursor - len(data)
        self._cursor = new_cursor
        self._delivered += len(data)
        return data

    def close(self) -> None:
        self._closed.set()

    def stats(self) -> dict[str, int]:
        return {
            "delivered_bytes": self._delivered,
            "skipped_bytes": self._skipped,
            "closed": int(self._closed.is_set()),
        }


class Sink:
    """Minimal sink contract: start, write_pcm, stop (all synchronous)."""

    name = "sink"

    def start(self) -> None:  # pragma: no cover - default no-op
        pass

    def write_pcm(self, data: bytes) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def stop(self) -> None:  # pragma: no cover - default no-op
        pass


class _Pump:
    def __init__(self, fanout: "Fanout", name: str, sub: Subscription,
                 sink: Sink, timeout: float):
        self.fanout = fanout
        self.name = name
        self.sub = sub
        self.sink = sink
        self.timeout = timeout
        self.errors = 0
        self.last_error = ""
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"fanout-{name}",
                                        daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, wait: float = 1.0) -> None:
        self._stop.set()
        self.sub.close()
        self._thread.join(wait)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                chunk = self.sub.read(self.timeout)
                if chunk is None:
                    continue
                self.sink.write_pcm(chunk)
            except Exception as exc:  # one bad sink must not kill the others
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"[:200]
                log.warning("fanout sink %s error: %s", self.name, self.last_error)
                time.sleep(0.05)

    def stats(self) -> dict[str, object]:
        return {"errors": self.errors, "last_error": self.last_error,
                **self.sub.stats()}


class Fanout:
    """One PCM producer (``publish``) feeding any number of sinks."""

    def __init__(self, capacity_bytes: int, read_timeout: float = 0.5,
                 max_chunk_bytes: int = 16384):
        self.ring = RingBuffer(capacity_bytes)
        self.read_timeout = read_timeout
        self.max_chunk_bytes = max_chunk_bytes
        self._pumps: dict[str, _Pump] = {}
        self._lock = threading.RLock()

    def publish(self, data: bytes) -> None:
        self.ring.write(data)

    def subscribe(self, name: str, prefill_bytes: int = 0) -> Subscription:
        return Subscription(name, self.ring, self.max_chunk_bytes, prefill_bytes)

    def add_sink(self, name: str, sink: Sink) -> None:
        """Start a sink.  Raises if it cannot be opened (e.g. bad ALSA card)."""
        if not name or not isinstance(sink, Sink):
            raise ValueError("name and Sink instance required")
        sink.start()
        sub = self.subscribe(name)
        pump = _Pump(self, name, sub, sink, self.read_timeout)
        with self._lock:
            old = self._pumps.pop(name, None)
            self._pumps[name] = pump
        if old:
            old.stop()
        pump.start()

    def remove_sink(self, name: str) -> bool:
        with self._lock:
            pump = self._pumps.pop(name, None)
        if not pump:
            return False
        pump.stop()
        try:
            pump.sink.stop()
        except Exception as exc:
            log.warning("stopping sink %s failed: %s", name, exc)
        return True

    def stats(self) -> dict[str, object]:
        with self._lock:
            pumps = {name: pump.stats() for name, pump in self._pumps.items()}
        return {"ring": self.ring.stats(), "sinks": pumps}

    def close(self) -> None:
        with self._lock:
            pumps = list(self._pumps.values())
            self._pumps.clear()
        for pump in pumps:
            pump.stop()
            try:
                pump.sink.stop()
            except Exception as exc:
                log.warning("stopping sink %s failed: %s", pump.name, exc)


def build_fanout(cfg: Any) -> Fanout:
    """Factory from a :class:`miplay_core.config.Config`-like object."""
    return Fanout(
        capacity_bytes=cfg.ring_capacity_bytes,
        read_timeout=0.5,
        max_chunk_bytes=max(cfg.pcm_chunk_bytes, 4096),
    )
