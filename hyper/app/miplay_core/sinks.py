"""Sinks: local ALSA card, file, and mock consumers for self-tests."""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from typing import BinaryIO

from .fanout import Sink

log = logging.getLogger("miplay_core.sinks")


class MockSink(Sink):
    """Counts bytes without touching any device; usable as a 'speaker' sink."""

    def __init__(self, name: str = "mock", write_delay: float = 0.0):
        self.name = name
        self.write_delay = write_delay
        self.bytes = 0
        self.chunks = 0
        self.last_chunk = b""
        self._lock = threading.Lock()

    def write_pcm(self, data: bytes) -> None:
        with self._lock:
            self.bytes += len(data)
            self.chunks += 1
            self.last_chunk = data[:64]
        if self.write_delay:
            time.sleep(self.write_delay)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"bytes": self.bytes, "chunks": self.chunks}


class FileSink(Sink):
    """Raw PCM dump; play back with ``aplay -t raw -f cd <file>``."""

    def __init__(self, path: str, name: str = "file"):
        self.path = path
        self.name = name
        self._fh: BinaryIO | None = None

    def start(self) -> None:
        self._fh = open(self.path, "wb", buffering=0)

    def write_pcm(self, data: bytes) -> None:
        if self._fh is None:
            raise RuntimeError("FileSink not started")
        self._fh.write(data)

    def stop(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


class AlsaSink(Sink):
    """One local ALSA output via ``aplay -t raw -f S16_LE -c 2 -r 48000``.

    妙播 AAC-LC 固定 48 kHz（见 config.py），必须显式声明采样率：
    ``-f cd`` 是 44.1 kHz，拿它播 48k 数据音调会偏低，且 aplay 消耗
    速率低于生产速率，管道积压持续增长——每播放 1 分钟本机输出落后
    约 5.3 秒，越播越偏。
    The blocking pipe lives in its own fanout pump thread, so a stalled sound
    card cannot block other sinks.
    """

    def __init__(self, device: str = "default", command: str = "aplay",
                 name: str = "local", probe: bool = True,
                 sample_rate: int = 48000):
        self.device = device or "default"
        self.command = command or "aplay"
        self.name = name
        self.probe = probe
        self.sample_rate = max(8000, int(sample_rate))
        self._proc: subprocess.Popen | None = None
        self._disabled = False

    def start(self) -> None:
        if self.probe:
            # Zero-byte probe: opens the device and exits without playing.
            probe = subprocess.run(
                [self.command, "-D", self.device, "-t", "raw", "-f", "S16_LE",
                 "-c", "2", "-r", str(self.sample_rate), "/dev/null"],
                capture_output=True, timeout=5, check=False,
            )
            if probe.returncode != 0:
                detail = (probe.stderr or probe.stdout or b"").decode(
                    "utf-8", "replace").strip().splitlines()
                # 声卡不可用不应拖垮整个接收器：音箱/文件出口仍要继续工作。
                log.warning(
                    "ALSA device %r unavailable (%s); local sink disabled",
                    self.device, detail[-1] if detail else "aplay probe failed",
                )
                self._disabled = True
                return
        self._proc = subprocess.Popen(
            [self.command, "-D", self.device, "-q", "-t", "raw", "-f", "S16_LE",
             "-c", "2", "-r", str(self.sample_rate), "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log.info("ALSA sink started on %s (pid=%s)", self.device, self._proc.pid)

    def write_pcm(self, data: bytes) -> None:
        if self._disabled:
            return
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("AlsaSink not started")
        self._proc.stdin.write(data)
        self._proc.stdin.flush()

    def stop(self) -> None:
        if self._proc is None:
            return
        proc, self._proc = self._proc, None
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception as exc:
            log.debug("closing aplay stdin: %s", exc)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
