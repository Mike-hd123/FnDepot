"""Lifecycle wrapper around the external Rust ``miplay-bridge`` binary.

This module does not implement 妙播 discovery, pairing or encryption: it
launches the native adapter, supplies a stable receiver identity, accepts raw
PCM on a local TCP socket, and forwards JSON events parsed from stdout.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("miplay_core.receiver")


def _random_hex(length: int) -> str:
    return secrets.token_hex((length + 1) // 2)[:length]


def _uuid_like() -> str:
    parts = [_random_hex(n) for n in (8, 4, 4, 4, 12)]
    return "-".join(parts)


def load_or_create_identity(path: str | os.PathLike[str]) -> dict[str, str]:
    """Keep discovery IDs stable across restarts (phone routes stay valid)."""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        identity = {
            "idm_instance_id": str(data.get("idm_instance_id", "")).strip(),
            "lyra_instance_id": str(data.get("lyra_instance_id", "")).strip().upper(),
            "media_device_id": str(data.get("media_device_id", "")).strip(),
        }
        if all(identity.values()):
            return identity
    except Exception:
        pass
    identity = {
        "idm_instance_id": _uuid_like(),
        "lyra_instance_id": _random_hex(8).upper(),
        "media_device_id": _uuid_like(),
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(identity, indent=2), encoding="utf-8")
    tmp.replace(p)
    return identity


def find_bridge_binary(explicit: str = "") -> str | None:
    """Resolve the native adapter without ever rebuilding it."""
    candidates: list[str] = []
    for value in (explicit, os.environ.get("MIKE_MIPLAY_BRIDGE_BIN"),
                  os.environ.get("MIXPLAY_MIPLAY_BRIDGE_BIN")):
        if value:
            candidates.append(value)
    project_root = Path(__file__).resolve().parents[2]
    # 桥接随本包分发（自研实现，源码在 src/continuity-runtime-linux）。
    # 不再从第三方发行版的 venv 里取桥接二进制。
    for name in ("miplay-rust-bridge", "miplay-native"):
        candidates.append(str(project_root / "bin" / name))
    for name in ("miplay-rust-bridge", "miplay-native"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def default_alsa_device() -> str:
    """挑一块"能出声"的本机声卡：优先模拟输出，跳过 HDMI 与 pcsp。

    /proc/asound/pcm 的行格式：`02-00: ALC897 Analog : ALC897 Analog : playback 1`。
    """
    try:
        with open("/proc/asound/pcm", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "playback" not in line:
                    continue
                head = line.split(":", 1)[0].strip()          # 02-00
                name = line.split(":", 1)[1].strip().lower()
                if "hdmi" in name or "pcsp" in name or "speaker" in name:
                    continue
                card, dev = head.split("-", 1)
                return f"plughw:{int(card)},{int(dev)}"
    except OSError:
        pass
    return ""


def resolve_alsa_device(configured: str) -> str:
    """显式配置优先；留空时自动挑一块模拟声卡。"""
    dev = (configured or "").strip()
    return dev or default_alsa_device()


# 诊断事件：控制通道握手/认证、WFD 协商、媒体通道这些"看不到就猜"的环节，
# 统一按 INFO 打到应用日志里，排查时不用再临时加日志重跑。
_DIAG_EVENTS = {
    "serve_peer", "serve_key", "serve_frame", "serve_reply", "serve_auth",
    "serve_auth_error", "serve_secure_channel", "serve_conn_error",
    "wfd_open", "wfd_error", "wfd_open_bad_addr", "wfd_start", "wfd_eof",
    "wfd_setup", "wfd_playing", "wfd_reply", "wfd_video_latency", "timer_endpoint", "timer_sync", "timer_bind_error", "timer_endpoint_bad",
    "media_listening", "wfd_interleaved", "media_raw_rtp", "media_sink", "media_first_bytes",
    "wfd_response", "wfd_play", "media_connected", "media_eof", "media_error",
    "media_done", "media_rtsp", "media_stats", "media_decode_error", "volume",
    "media_decoder_error", "alsa_start", "alsa_error", "media_connect_failed",
    "media_channel_open", "media_channel_closed", "stream_started",
    "stream_stopped", "advertise_error", "wfd_teardown", "wfd_time_offset",
    "wfd_keepalive", "advertise_query", "advertise_announce",
    "advertise_listening", "media_connect_error", "serve_notify",
}

# 高频噪声事件：只写 DEBUG。mDNS 探测/协议帧是「手机每秒都在问」的常态，
# 按 INFO 记会把 mixplay-core.log 一天涨到几十 MB，排障时反而把真正的错误冲掉。
_QUIET_EVENTS = {"advertise_query", "serve_frame", "serve_reply"}

# 重试风暴事件：投屏失败时手机每几百毫秒重试一次，同一条错误一秒能刷十几行。
# 按名字限流（默认 30 秒一条，附带被压掉的条数），保留可诊断性又不淹日志。
_THROTTLE_EVENTS = {"media_connect_failed", "alsa_start", "alsa_error",
                    "serve_conn_error", "advertise_error"}
_THROTTLE_SEC = 30.0


def _diag_brief(event: dict) -> str:
    keep = ("cid", "sealed", "count", "len", "stage", "handled", "url", "error",
            "addr", "note", "peer", "from", "service", "image_port", "multi_port",
            "session", "rtp_packets", "ts_bytes", "pcm_bytes", "adts_bytes",
            "method", "cseq", "body", "transport", "local", "pcm_addr", "pcm_connected", "pcm_addr_set",
            "offset_us", "v6", "v6_note", "round", "bytes", "playing", "inner_len", "outer", "tries", "reason", "latency_ms", "bitrate", "rtp", "by", "label", "value")
    parts = []
    for key in keep:
        if key in event and event[key] not in (None, "", []):
            parts.append("%s=%s" % (key, event[key]))
    inner_hex = event.get("inner_hex")
    if inner_hex:
        parts.append("hex=%s" % str(inner_hex)[:96])
    inner = event.get("inner_text")
    if inner:
        parts.append("inner=%r" % str(inner)[:120])
    return " ".join(parts)


def _record_dir() -> str:
    var = os.environ.get("VAR_DIR") or "/var/apps/mike-hyper/var"
    return os.environ.get("MIKE_MIPLAY_RECORD_DIR") or os.path.join(var, "miplay-record")


def _open_recording():
    """把收到的 PCM 落盘：48k 立体声 s16le 裸流，方便事后确认到底收了多久。

    默认**关闭**：投屏音频是用户内容，默认落盘既不隐私也不省盘（单次投屏几百 MB）。
    需要排障时在 var/env 里设 MIKE_MIPLAY_RECORD=1 打开；只保留最近 3 个文件。
    """
    if os.environ.get("MIKE_MIPLAY_RECORD", "0") not in ("1", "true", "on", "yes"):
        return None
    try:
        d = _record_dir()
        os.makedirs(d, exist_ok=True)
        for name in sorted(os.listdir(d))[:-2]:
            try:
                os.unlink(os.path.join(d, name))
            except OSError:
                pass
        path = os.path.join(d, "rec-%s.pcm" % time.strftime("%Y%m%d-%H%M%S"))
        return path, open(path, "wb", buffering=0)
    except Exception as exc:
        log.warning("录制失败: %s", exc)
        return None


class MiPlayReceiver:
    """Start/stop the bridge and stream its PCM into ``on_audio_frame``."""

    def __init__(self, cfg: Any,
                 on_audio_frame: Callable[[bytes], None] | None = None,
                 on_event: Callable[[dict[str, Any]], None] | None = None):
        self.cfg = cfg
        self.on_audio_frame = on_audio_frame
        self.on_event = on_event
        self.bin_path = find_bridge_binary(getattr(cfg, "bridge_bin", ""))
        self._proc: asyncio.subprocess.Process | None = None
        self._pcm_server: asyncio.AbstractServer | None = None
        self._pcm_port = 0
        # 分发口：把收到的 PCM 再广播给订阅者（音箱推流用）
        self._fanout_server: asyncio.AbstractServer | None = None
        self._fanout_port = 0
        self._fanout_writers: set[asyncio.StreamWriter] = set()
        self._tasks: list[asyncio.Task] = []
        self._running = False
        self._connected = False
        self._bytes = 0
        self._frames = 0
        self._last_error = ""
        self._last_frame_at = 0.0
        self._in_push = False
        # 诊断日志限流：name -> [上次打印时间, 被压掉的条数]
        self._throttle: dict[str, list] = {}
        self.last_event: dict[str, Any] = {}
        self.playback_state = "idle"
        self._restarts = 0
        self._restart_task: asyncio.Task | None = None

    @property
    def is_running(self) -> bool:
        return self._running

    async def start(self) -> bool:
        if self._running:
            return True
        self._running = True
        return await self._spawn()

    async def _spawn(self) -> bool:
        """拉起桥接进程。首次 start() 与看门狗重启都会走这里。"""
        if not self.bin_path:
            self._last_error = "miplay-bridge binary not found"
            log.error("%s (set bridge_bin or MIKE_MIPLAY_BRIDGE_BIN)", self._last_error)
            return False
        try:
            identity = load_or_create_identity(self.cfg.identity_path)
            # PCM 服务只在首次创建，重启桥接时复用同一端口，避免下游断连。
            if self._pcm_server is None:
                self._pcm_server = await asyncio.start_server(
                    self._handle_pcm_client, self.cfg.pcm_host, self.cfg.pcm_port
                )
                self._pcm_port = self._pcm_server.sockets[0].getsockname()[1]
            if self._fanout_server is None:
                self._fanout_server = await asyncio.start_server(
                    self._handle_fanout_client, self.cfg.pcm_host, self.cfg.pcm_fanout_port
                )
                self._fanout_port = self._fanout_server.sockets[0].getsockname()[1]
                log.info("PCM 分发口 %s:%s（音箱推流订阅）",
                         self.cfg.pcm_host, self._fanout_port)
            cmd = [
                self.bin_path,
                # 必须带 --serve：只有 serve 模式才会应答手机的明文握手（cmd 54/41）
                # 与 cmd 2/3 加密认证；不带就是只观察不应答，手机连上后列表里消失。
                "--serve",
                "--name", self.cfg.device_name,
                "--expected-ip", self.cfg.host,
                "--pcm-port", str(self._pcm_port),
                "--pcm-host", self.cfg.pcm_host,
                "--idm-instance-id", identity["idm_instance_id"],
                "--lyra-instance-id", identity["lyra_instance_id"],
                "--media-device-id", identity["media_device_id"],
            ]
            if getattr(self.cfg, "interface_name", ""):
                cmd += ["--interface-name", self.cfg.interface_name]
            # 本机声卡输出：妙播解出来的 PCM 直接灌给 aplay，省掉下游播放器。
            from .xiaomi import local_output_enabled

            alsa = ""
            if local_output_enabled(self.cfg):
                alsa = resolve_alsa_device(
                    str(getattr(self.cfg, "alsa_device", "") or os.environ.get("MIPLAY_ALSA_DEVICE", ""))
                )
            if alsa:
                cmd += ["--alsa-device", alsa]
                log.info("alsa output: %s", alsa)
            else:
                log.warning("no playback sound card found; audio will not be audible")
            # 自研桥接在 receive 模式必须拿到设备身份目录与账号 session，
            # 否则会立刻以 rc=1 退出（"--data-dir is required in receive mode"）。
            data_dir = str(getattr(self.cfg, "device_data_dir", "") or "").strip()
            session_file = str(getattr(self.cfg, "session_file", "") or "").strip()
            if data_dir:
                cmd += ["--data-dir", data_dir]
            if session_file:
                cmd += ["--session", session_file]
            # 桥接的 Lyra 会话到期会以 rc=0 正常退出；默认 300s 会让设备
            # 5 分钟后从手机列表消失，必须显式拉长。
            cmd += ["--session-seconds", str(int(getattr(self.cfg, "session_seconds", 86400)))]
            if not data_dir or not session_file:
                log.warning(
                    "bridge identity incomplete (data_dir=%r session=%r); "
                    "set MIKE_DEVICE_DATA_DIR / MIKE_DEVICE_SESSION or the bridge will exit",
                    data_dir, session_file)
            log.info("starting miplay-bridge on pcm %s:%d (name=%s)",
                     self.cfg.pcm_host, self._pcm_port, self.cfg.device_name)
            self._last_error = ""
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
                start_new_session=(sys.platform != "win32"),
            )
            self._tasks = [
                asyncio.create_task(self._read_stdout()),
                asyncio.create_task(self._read_stderr()),
            ]
            return True
        except Exception as exc:
            self._last_error = f"start failed: {type(exc).__name__}: {exc}"
            log.error("%s", self._last_error)
            await self.stop()
            return False

    async def _handle_pcm_client(self, reader: asyncio.StreamReader,
                                 writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        log.info("miplay-bridge PCM connected from %s", peer)
        self._connected = True
        rec = _open_recording()
        if rec:
            log.info("录制收到的 PCM → %s", rec[0])
        try:
            while self._running:
                try:
                    chunk = await asyncio.wait_for(
                        reader.read(self.cfg.pcm_chunk_bytes), timeout=0.5)
                except asyncio.TimeoutError:
                    # PCM 断档：手机妙播推流是突发的（几百毫秒到几秒空档）。
                    # 最近 5 秒内有 PCM 说明投送还在，补静音保持流连续，
                    # 避免 mh-speaker idle 超时提前 EOF，导致家庭屏读到 EOF
                    # 退出播放、反复重连（断联）。投送真正结束后 5 秒不再补，
                    # mh-speaker 自然 EOF，家庭屏退出播放态。
                    if self._connected and (time.monotonic() - self._last_frame_at) < 5.0:
                        self._broadcast(self._silence_chunk())
                    continue
                if not chunk:
                    break
                self._bytes += len(chunk)
                self._frames += 1
                self._last_frame_at = time.monotonic()
                if rec:
                    try:
                        rec[1].write(chunk)
                    except Exception:
                        pass
                if self.on_audio_frame:
                    self.on_audio_frame(chunk)
                self._broadcast(chunk)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        except Exception as exc:
            self._last_error = f"pcm stream: {exc}"
            log.warning("PCM stream error: %s", exc)
        finally:
            self._connected = False
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=0.1)
            except Exception:
                pass
            log.info("miplay-bridge PCM disconnected from %s", peer)

    def _silence_chunk(self) -> bytes:
        """投送中 PCM 断档时补静音：让下游 mh-speaker 持续收到数据，
        避免其 idle 超时提前 EOF，导致家庭屏读到 EOF 退出播放、反复重连。"""
        n = int(self.cfg.sample_rate * self.cfg.bytes_per_frame * 0.5)
        return b"\x00" * max(1024, n)

    def _broadcast(self, chunk: bytes) -> None:
        """把 PCM 广播给所有订阅者；写失败的直接踢掉，不影响主流。"""
        for writer in list(self._fanout_writers):
            try:
                writer.write(chunk)
            except Exception:
                peer = writer.get_extra_info("peername")
                log.warning("fanout discard %s (writers left %d, bytes=%d)",
                            peer, len(self._fanout_writers) - 1, len(chunk))
                self._fanout_writers.discard(writer)

    async def _handle_fanout_client(self, reader: asyncio.StreamReader,
                                    writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        self._fanout_writers.add(writer)
        log.info("PCM 分发订阅接入 %s（当前 %d）", peer, len(self._fanout_writers))
        try:
            while self._running and await reader.read(1024):
                pass
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self._fanout_writers.discard(writer)
            try:
                writer.close()
            except Exception:
                pass


    async def _read_stdout(self) -> None:
        if not self._proc or not self._proc.stdout:
            return
        while self._running:
            try:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                event = json.loads(line.decode("utf-8", "ignore").strip() or "{}")
                if not event:
                    continue
                self.last_event = event
                name = str(event.get("event") or event.get("type") or "")
                if name in ("stream_started", "playback_state"):
                    self.playback_state = (
                        "playing" if name == "stream_started" or event.get("playing")
                        else "paused"
                    )
                elif name in ("stream_stopped", "media_channel_closed"):
                    self.playback_state = "stopped"
                elif name == "error":
                    self._last_error = str(event.get("message") or "bridge error")
                    log.error("miplay-bridge: %s", self._last_error)
                elif name == "bridge_ready":
                    log.info("miplay-bridge ready: %s", event.get("name", self.cfg.device_name))
                elif name in _DIAG_EVENTS:
                    if name in ("media_connected", "media_rtsp", "media_raw_rtp",
                                "media_sink", "media_first_bytes"):
                        self._in_push = True
                    elif name in ("media_done", "media_eof", "media_error"):
                        self._in_push = False
                    self._log_diag(name, event)
                if self.on_event:
                    self.on_event(event)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.debug("bridge stdout ignored: %s", exc)
        if self._running:
            rc = getattr(self._proc, "returncode", None)
            self._last_error = f"bridge exited (rc={rc})"
            log.warning("%s — scheduling restart (control port %s)", self._last_error,
                        getattr(self.cfg, "control_port", 8899))
            if not self._restart_task or self._restart_task.done():
                self._restart_task = asyncio.create_task(self._watchdog())

    async def _watchdog(self) -> None:
        """桥接退出后自动重启。

        自研桥接的 Lyra 会话到期（--session-seconds）、网卡切换等都会让它
        以 rc=0 正常退出；不重启的话设备会从手机列表里静默消失。
        """
        backoff = float(getattr(self.cfg, "restart_backoff_seconds", 3.0))
        while self._running:
            await asyncio.sleep(backoff)
            if not self._running:
                return
            if self._proc is not None and self._proc.returncode is None:
                return
            self._restarts += 1
            log.info("restarting miplay-bridge (attempt %d)", self._restarts)
            try:
                if await self._spawn():
                    return
            except Exception as exc:
                log.warning("bridge restart failed: %s: %s", type(exc).__name__, exc)

    async def _read_stderr(self) -> None:
        if not self._proc or not self._proc.stderr:
            return
        while self._running:
            line = await self._proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", "ignore").strip()
            if text:
                log.debug("miplay-bridge stderr: %s", text[:300])

    def _log_diag(self, name: str, event: dict) -> None:
        """按事件热度决定日志等级与限流（见 _QUIET_EVENTS / _THROTTLE_EVENTS）。"""
        brief = _diag_brief(event)
        if name in _QUIET_EVENTS:
            log.debug("bridge %s %s", name, brief)
            return
        if name not in _THROTTLE_EVENTS:
            log.info("bridge %s %s", name, brief)
            return
        now = time.monotonic()
        state = self._throttle.setdefault(name, [0.0, 0])
        if now - state[0] < _THROTTLE_SEC:
            state[1] += 1
            return
        dropped, state[0], state[1] = state[1], now, 0
        log.info("bridge %s %s%s", name, brief,
                 (" (抑制重复 %d 次)" % dropped) if dropped else "")

    async def _send_command(self, payload: dict[str, Any]) -> bool:
        if not self._proc or not self._proc.stdin or self._proc.returncode is not None:
            return False
        try:
            self._proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()
            return True
        except Exception as exc:
            log.warning("bridge command failed: %s", type(exc).__name__)
            return False

    async def control(self, action: str, position_ms: int | None = None) -> bool:
        payload: dict[str, Any] = {"command": action}
        if position_ms is not None:
            payload["position_ms"] = position_ms
        return await self._send_command(payload)

    async def set_volume(self, percent: int) -> bool:
        return await self._send_command(
            {"command": "set_volume", "percent": max(0, min(100, int(percent)))}
        )

    async def stop(self) -> None:
        was_running = self._running
        self._running = False
        if self._restart_task and not self._restart_task.done():
            self._restart_task.cancel()
        self._restart_task = None
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        if self._proc:
            try:
                if self._proc.stdin and not self._proc.stdin.is_closing():
                    self._proc.stdin.write(b'{"command": "shutdown"}\n')
                    await asyncio.wait_for(self._proc.stdin.drain(), timeout=0.3)
                    await asyncio.wait_for(self._proc.wait(), timeout=0.8)
            except Exception:
                pass
            if self._proc.returncode is None:
                try:
                    self._proc.terminate()
                    await asyncio.wait_for(self._proc.wait(), timeout=1.5)
                except Exception:
                    try:
                        self._proc.kill()
                        await asyncio.wait_for(self._proc.wait(), timeout=1.0)
                    except Exception:
                        pass
            self._proc = None
        if self._pcm_server:
            try:
                self._pcm_server.close()
                await self._pcm_server.wait_closed()
            except Exception:
                pass
            self._pcm_server = None
        if self._fanout_server is not None:
            for writer in list(self._fanout_writers):
                try:
                    writer.close()
                except Exception:
                    pass
            self._fanout_writers.clear()
            try:
                self._fanout_server.close()
                await self._fanout_server.wait_closed()
            except Exception:
                pass
            self._fanout_server = None
        self.playback_state = "idle"
        if was_running:
            log.info("miplay-bridge stopped")

    def state(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "bridge_bin": self.bin_path or "",
            "pcm_port": self._pcm_port,
            "pcm_connected": self._connected,
            "playback_state": self.playback_state,
            "bytes_received": self._bytes,
            "frames_received": self._frames,
            "last_frame_age_ms": int((time.monotonic() - self._last_frame_at) * 1000)
            if self._last_frame_at else None,
            "last_error": self._last_error or None,
            "last_event": self.last_event.get("event") or self.last_event.get("type") or "",
        }
