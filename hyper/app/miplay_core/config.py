"""Configuration for the minimal 妙播 kernel.

All values can come from one JSON file, and every frequently changed value
has an environment override.  Secret values are read but never logged.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

# 妙播的 AAC-LC 固定 48 kHz（参考实现见非 48k 直接报错，不做重采样）。
# 这里若写 44100，音箱拿到的 WAV 头与真实采样率不符，音高/速度都会错。
DEFAULT_SAMPLE_RATE = 48000
DEFAULT_CHANNELS = 2
DEFAULT_SAMPLE_WIDTH = 2  # signed 16-bit little endian
DEFAULT_AUDIO_ID = "1582971365183456177"


def frame_bytes(sample_width: int = DEFAULT_SAMPLE_WIDTH,
                channels: int = DEFAULT_CHANNELS) -> int:
    return sample_width * channels


def is_legacy_config(raw: Any) -> bool:
    """True for the existing mixplay ``config.json`` consumed by ``mixplay.cli``.

    The legacy file is identified by ``local_speaker`` / ``group`` sections;
    a core-native config never writes those keys.
    """
    return isinstance(raw, dict) and ("local_speaker" in raw or "group" in raw)


def legacy_device_id(conf_dir: str | os.PathLike[str]) -> str:
    """Reuse the legacy ``.device_id`` so the Xiaomi cloud session stays valid."""
    try:
        return (Path(conf_dir) / ".device_id").read_text(
            encoding="utf-8").strip()
    except Exception:
        return ""


def targets_from_legacy(raw: Any) -> list[dict[str, Any]]:
    """Derive speaker targets from the legacy config, never hardcode an ID.

    Accepted sources, in priority order:
      1. ``targets`` (legacy ``TargetConfig`` rows: did / device_id / name …)
      2. ``xiaomi.devices`` or top-level ``device_list`` (cloud device list)
      3. ``group.member_dids`` (did only; deviceID resolved from cloud at push time)
    """
    raw = raw if isinstance(raw, dict) else {}
    candidates: list[Any] = []
    for key in ("targets", "device_list"):
        value = raw.get(key)
        if isinstance(value, list):
            candidates.extend(value)
    xiaomi = raw.get("xiaomi")
    if isinstance(xiaomi, dict) and isinstance(xiaomi.get("devices"), list):
        candidates.extend(xiaomi["devices"])
    group = raw.get("group")
    if isinstance(group, dict) and isinstance(group.get("member_dids"), list):
        candidates.extend(
            {"did": did} for did in group["member_dids"] if str(did).strip()
        )

    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in candidates:
        if not isinstance(item, dict):
            continue
        did = str(item.get("did") or item.get("miotDID") or "").strip()
        if not did or did == "local_speaker" or did in seen:
            continue
        seen.add(did)
        targets.append({
            "did": did,
            "device_id": str(item.get("device_id") or item.get("deviceID")
                             or "").strip(),
            "name": str(item.get("name") or did).strip(),
            "hardware": str(item.get("hardware") or "").strip(),
            "use_music_api": bool(item.get("use_music_api", False)),
            # 旧引擎的 target.enabled 受 Pro/组控影响，常被写成 false；
            # 最小内核没有组控，旧 target 一律视为可用，是否播放由 UI 勾选决定。
            "enabled": True,
        })
    return targets


def map_legacy_config(raw: Any, path: str | os.PathLike[str] | None = None) -> dict:
    """Map legacy mixplay config.json fields onto core ``Config`` fields.

    Only field names are translated — no secret value is copied into a new
    file or logged.  The token store stays in the legacy config directory
    (that is where the running mixplay service already keeps ``.mi.token``).
    """
    raw = raw if isinstance(raw, dict) else {}
    conf_dir = (os.path.dirname(os.path.abspath(os.fspath(path)))
                if path else os.getcwd())
    local = raw.get("local_speaker")
    local = local if isinstance(local, dict) else {}
    xiaomi = raw.get("xiaomi")
    xiaomi = xiaomi if isinstance(xiaomi, dict) else {}
    return {
        "device_name": str(local.get("airplay_name")
                           or raw.get("device_name") or "").strip(),
        "alsa_device": str(local.get("device") or "default").strip(),
        "alsa_devices": [str(x) for x in (local.get("devices") or [])
                         if str(x).strip()] or
                        ([str(local.get("device"))] if local.get("device") else []),
        "alsa_enabled": bool(local.get("enabled", True)),
        "xiaomi_token_store": os.path.join(conf_dir, ".mi.token"),
        "xiaomi_cookie": str(xiaomi.get("cookie") or ""),
        "xiaomi_device_id": legacy_device_id(conf_dir),
        "targets": targets_from_legacy(raw),
    }


@dataclass
class TargetConfig:
    """One XiaoAi speaker. ``did`` is miotDID, ``device_id`` is deviceID."""

    did: str = ""
    device_id: str = ""
    name: str = ""
    volume: int = 30
    enabled: bool = True
    hardware: str = ""
    use_music_api: bool = False
    audio_id: str = DEFAULT_AUDIO_ID

    @classmethod
    def from_dict(cls, raw: Any) -> "TargetConfig":
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            return cls()
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in raw.items() if k in known})


@dataclass
class Config:
    # 妙播 discovery / receiver
    host: str = "0.0.0.0"
    device_name: str = "妙播 Receiver"
    interface_name: str = ""
    bridge_bin: str = ""
    pcm_host: str = "127.0.0.1"
    pcm_port: int = 0  # 0 = ephemeral, passed to the bridge
    pcm_chunk_bytes: int = 4096
    # PCM 分发口：接收端把 PCM 再广播一份给订阅者（音箱推流），0 = 系统分配
    pcm_fanout_port: int = 39005
    control_port: int = 8899  # informational: the bridge binds this port
    identity_dir: str = ""
    # 自研桥接（bin/miplay-rust-bridge）在 receive 模式额外需要的两个入参：
    # device_data_dir 内含 device.json + device-cert.pem，session_file 是
    # account::Session（含 serviceToken）。两者都由 HyperConnect 侧维护，直接复用。
    device_data_dir: str = ""
    session_file: str = ""
    # 自研桥接的 Lyra 会话时长（秒）。桥接到期会以 rc=0 正常退出，
    # 默认 300 秒会让设备 5 分钟后从手机列表里消失，这里拉到 24 小时。
    session_seconds: int = 86400
    # 桥接意外退出后的重启间隔（秒），由 receiver 的看门狗使用。
    restart_backoff_seconds: float = 3.0

    # PCM format (miplay-bridge emits 44.1k / 16-bit / stereo)
    sample_rate: int = DEFAULT_SAMPLE_RATE
    channels: int = DEFAULT_CHANNELS
    sample_width: int = DEFAULT_SAMPLE_WIDTH
    # 环太短时，音箱哪怕只卡一下（TCP 背压、它自己缓冲满），游标就会被覆盖区
    # 甩到后面去，直接丢一段音频 —— 听感就是断续。给到 5 秒余量。
    ring_seconds: float = 5.0

    # Local sound card
    alsa_device: str = "default"
    alsa_devices: list[str] = field(default_factory=list)
    alsa_enabled: bool = True
    alsa_command: str = "aplay"

    # HTTP WAV egress for XiaoAi speakers
    # 空 = 自动取本机 LAN 地址；显式配置才覆盖。默认不再监听 0.0.0.0（上架合规）。
    stream_bind_host: str = ""
    stream_bind_port: int = 18821
    stream_advertise_host: str = ""
    stream_advertise_port: int = 0

    # Xiaomi cloud (lazy import; no need for local-only demo)
    xiaomi_cookie: str = ""
    xiaomi_username: str = ""
    xiaomi_password: str = ""
    xiaomi_token_store: str = ""
    xiaomi_device_id: str = ""
    targets: list[TargetConfig] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.sample_rate = max(8000, int(self.sample_rate))
        self.channels = max(1, int(self.channels))
        self.sample_width = max(1, int(self.sample_width))
        self.pcm_port = max(0, int(self.pcm_port))
        self.pcm_chunk_bytes = max(512, int(self.pcm_chunk_bytes))
        self.pcm_fanout_port = max(0, int(self.pcm_fanout_port))
        self.ring_seconds = max(0.1, float(self.ring_seconds))
        self.stream_bind_port = max(0, int(self.stream_bind_port))
        self.session_seconds = max(60, min(86400, int(self.session_seconds)))
        self.restart_backoff_seconds = max(1.0, float(self.restart_backoff_seconds))
        self.alsa_devices = [str(x).strip() for x in (self.alsa_devices or [])
                             if str(x).strip()]
        if not self.alsa_devices and self.alsa_enabled:
            self.alsa_devices = [self.alsa_device or "default"]
        self.targets = [TargetConfig.from_dict(t) for t in (self.targets or [])]

    @property
    def bytes_per_frame(self) -> int:
        return frame_bytes(self.sample_width, self.channels)

    @property
    def ring_capacity_bytes(self) -> int:
        return int(self.sample_rate * self.bytes_per_frame * self.ring_seconds)

    @property
    def identity_path(self) -> str:
        base = self.identity_dir or os.environ.get("MIKE_MIPLAY_CONF_DIR") \
            or str(Path.home() / ".miplay_core")
        return str(Path(base) / "miplay_identity.json")

    def stream_url(self, did: str = "") -> str:
        host = self.stream_advertise_host or self.host
        host = "127.0.0.1" if host in ("0.0.0.0", "") else host
        port = self.stream_advertise_port or self.stream_bind_port
        suffix = f"/stream/{did}/live.wav" if did else "/stream/live.wav"
        return f"http://{host}:{port}{suffix}"

    @classmethod
    def from_dict(cls, raw: Any) -> "Config":
        if not isinstance(raw, dict):
            return cls()
        known = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in raw.items() if k in known}
        return cls(**kwargs)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def safe_summary(self) -> dict[str, Any]:
        """Non-secret snapshot suitable for logs and the console API."""
        return {
            "device_name": self.device_name,
            "host": self.host,
            "pcm_port": self.pcm_port,
            "control_port": self.control_port,
            "format": f"{self.sample_rate}Hz/{self.channels}ch/{self.sample_width * 8}bit",
            "ring_seconds": self.ring_seconds,
            "alsa_device": self.alsa_device,
            "alsa_devices": self.alsa_devices,
            "alsa_enabled": self.alsa_enabled,
            "stream_url": self.stream_url(),
            "target_count": len([t for t in self.targets if t.enabled]),
            "xiaomi_configured": bool(self.xiaomi_cookie or self.xiaomi_username),
        }


_ENV_MAP = {
    "MIKE_MIPLAY_HOST": ("host", str),
    "MIKE_MIPLAY_NAME": ("device_name", str),
    "MIKE_MIPLAY_INTERFACE": ("interface_name", str),
    "MIKE_MIPLAY_BRIDGE_BIN": ("bridge_bin", str),
    "MIKE_MIPLAY_PCM_PORT": ("pcm_port", int),
    "MIKE_MIPLAY_PCM_FANOUT_PORT": ("pcm_fanout_port", int),
    "MIKE_MIPLAY_CONF_DIR": ("identity_dir", str),
    "MIKE_MIPLAY_ALSA_DEVICE": ("alsa_device", str),
    "MIKE_MIPLAY_STREAM_PORT": ("stream_bind_port", int),
    "MIKE_MIPLAY_STREAM_BIND_HOST": ("stream_bind_host", str),
    "MIKE_MIPLAY_ADVERTISE_HOST": ("stream_advertise_host", str),
    "MIKE_MIPLAY_XIAOMI_COOKIE": ("xiaomi_cookie", str),
    "MIKE_MIPLAY_TOKEN_STORE": ("xiaomi_token_store", str),
    "MIKE_DEVICE_DATA_DIR": ("device_data_dir", str),
    "MIKE_DEVICE_SESSION": ("session_file", str),
}


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    """Load JSON config, then apply environment overrides."""
    p = path or os.environ.get("MIKE_MIPLAY_CONFIG")
    raw: dict[str, Any] = {}
    if p:
        with open(p, "r", encoding="utf-8") as fh:
            raw = json.load(fh) or {}
    if is_legacy_config(raw):
        # Existing mixplay.cli config.json: translate field names in memory.
        # The source file is never rewritten by the core.
        raw = map_legacy_config(raw, p)
    cfg = Config.from_dict(raw)
    for env_key, (field_name, caster) in _ENV_MAP.items():
        value = os.environ.get(env_key)
        if value is not None and value != "":
            setattr(cfg, field_name, caster(value))
    if not cfg.xiaomi_token_store:
        base = cfg.identity_dir or os.environ.get("MIKE_MIPLAY_CONF_DIR") \
            or str(Path.home() / ".miplay_core")
        cfg.xiaomi_token_store = str(Path(base) / ".mi.token")
    if not cfg.xiaomi_device_id:
        cfg.xiaomi_device_id = uuid.uuid4().hex.upper()
    return cfg
