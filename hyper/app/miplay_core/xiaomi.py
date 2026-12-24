"""Minimal XiaoAi speaker control built directly on installed ``miservice``.

Only three operations are implemented: discover devices, tell a speaker to
play the local WAV stream URL, and change/read its volume.  No group logic,
no entitlement checks, no cloud reimplementation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

from .config import DEFAULT_AUDIO_ID

log = logging.getLogger("miplay_core.xiaomi")

# 米家云端 2026-12 起对旧 UA 返回 -127 client withdraw；新版 iOS UA 可正常
# 调 /homeroom/gethome。只影响云端 HTTP 请求，不改设备协议。
MODERN_UA = ("MiHome/11.3.203 (com.xiaomi.mihome; build:11.3.203.1; "
             "iOS 26.3.1) Alamofire/6.0.103 MICO/iOSApp/appStore/11.3.203")


def parse_cookie(cookie: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for part in (cookie or "").split(";"):
        if "=" in part:
            key, value = part.strip().split("=", 1)
            if key:
                result[key] = value.strip()
    return result


def audio_id_for(target: Any) -> str:
    """给每台音箱一个**独立**的 audio_id。

    小米妙播按 audio_id 归组：多台共用同一个 audio_id（旧代码固定用
    DEFAULT_AUDIO_ID）时，云端会把它们合成一个播放组，只有先开播的那台
    真正出声，其余设备 player_get_status 显示"播放中"、position 也在走，
    但不出声。实测家庭屏Mini 出声、智能音箱无声，就是这个原因。
    这里按 did 派生一个稳定的 19 位数字，保证同一台设备每次一致、不同设备互不相同。
    """
    aid = str(getattr(target, "audio_id", "") or "").strip()
    if aid and aid != DEFAULT_AUDIO_ID:
        return aid
    did = "".join(ch for ch in str(getattr(target, "did", "")) if ch.isdigit()) or "0"
    return ("15" + did.zfill(17))[:19]


def selected_dids(cfg: Any) -> set[str] | None:
    """Return the UI-selected target set, or None when no selection file exists."""
    path = (os.environ.get("MIKE_MIPLAY_OUTPUTS_FILE")
            or getattr(cfg, "outputs_file", "") or "")
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("outputs") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            return None
        return {str(x) for x in raw if str(x) and str(x) != "local_speaker"}
    except Exception:
        return None


def local_output_enabled(cfg: Any) -> bool:
    """本机声卡输出是否被勾选（没有选择文件时按"勾选"处理）。

    妙播解出来的 PCM 会同时走本机 aplay 和音箱 HTTP 流两条路，两者延迟不同，
    同时开就是"同一段音频差几百毫秒叠在一起"——听起来是回声、忽大忽小。
    所以本地输出必须跟勾选一致。
    """
    path = (os.environ.get("MIKE_MIPLAY_OUTPUTS_FILE")
            or getattr(cfg, "outputs_file", "") or "")
    if not path or not os.path.isfile(path):
        return True
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("outputs") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            return True
        return any(str(x) == "local_speaker" for x in raw)
    except Exception:
        return True


class XiaomiController:
    """Thin async wrapper around ``MiAccount`` + ``MiNAService``."""

    def __init__(self, cfg: Any):
        self.cfg = cfg
        self._session: Any | None = None
        self._account: Any | None = None
        self._mina: Any | None = None
        self._login_lock = asyncio.Lock()
        self._homes: dict[str, dict[str, str]] | None = None

    def _target(self, did: str) -> Any | None:
        did = str(did or "")
        for target in self.cfg.targets:
            if str(target.did) == did:
                return target
        return None

    async def ensure_login(self) -> None:
        if self._mina is not None:
            return
        async with self._login_lock:
            if self._mina is not None:
                return
            try:
                import aiohttp
                from miservice import MiAccount, MiNAService
                import miservice.miaccount as _miaccount
                import miservice.miioservice as _miioservice
            except ImportError as exc:
                raise RuntimeError(
                    "miservice/aiohttp not importable; run with the app venv python"
                ) from exc
            _miaccount.UA_MIIO = MODERN_UA
            _miioservice.UA_MIIO = MODERN_UA
            store_path = self.cfg.xiaomi_token_store
            if store_path:
                Path(store_path).parent.mkdir(parents=True, exist_ok=True)
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            )
            account = MiAccount(
                self._session,
                self.cfg.xiaomi_username or "",
                self.cfg.xiaomi_password or "",
                token_store=store_path,
            )
            token: dict[str, Any] = {}
            try:
                cached = await account.token_store.load_token()
                if isinstance(cached, dict):
                    token.update(cached)
            except Exception as exc:
                log.debug("token cache read: %s", type(exc).__name__)
            cookie = parse_cookie(self.cfg.xiaomi_cookie)
            for key in ("userId", "passToken"):
                if cookie.get(key):
                    token[key] = cookie[key]
            token["deviceId"] = self.cfg.xiaomi_device_id or token.get("deviceId", "")
            account.token = token
            has_service = isinstance(token.get("micoapi"), (list, tuple)) \
                and len(token.get("micoapi")) == 2
            if not (token.get("userId") and has_service):
                # 扫码登录只会写入 userId+passToken（没有账号密码、也没有 service
                # token）。miservice 的 _serviceLogin 会带这两个 cookie 直接换
                # serviceToken，所以这里必须放行；旧代码直接抛 "not logged in"，
                # 结果扫码成功后音箱推送和音量仍然全部失败。
                has_cookie_login = bool(
                    token.get("userId") and token.get("passToken"))
                if not has_cookie_login and not (
                        self.cfg.xiaomi_username and self.cfg.xiaomi_password):
                    raise RuntimeError(
                        "Xiaomi account not logged in: provide a cookie/token store "
                        "or username+password"
                    )
                if not await account.login("micoapi"):
                    raise RuntimeError(
                        "Xiaomi login failed: %s"
                        % (getattr(account, "_login_error", "") or "unknown")
                    )
            self._account = account
            self._mina = MiNAService(account)
            log.info("Xiaomi cloud session ready (%d targets)",
                     len([t for t in self.cfg.targets if t.enabled]))

    async def homes(self) -> dict[str, dict[str, str]]:
        """Return did -> {home_id, home_name, room_name}; cached per process."""
        if self._homes is not None:
            return self._homes
        await self.ensure_login()
        try:
            from miservice import MiIOService
            raw = await MiIOService(self._account).home_list()
            mapping: dict[str, dict[str, str]] = {}
            for home in raw or []:
                home_id = str(home.get("id") or "")
                home_name = str(home.get("name") or "")
                for room in home.get("rooms") or []:
                    room_name = str(room.get("name") or "")
                    for did in room.get("dids") or []:
                        did = str(did)
                        if did:
                            mapping[did] = {
                                "home_id": home_id,
                                "home_name": home_name,
                                "room_name": room_name,
                            }
            self._homes = mapping
            self._write_homes(mapping)
            log.info("Xiaomi homes loaded: %d homes, %d devices",
                     len({v["home_id"] for v in mapping.values()}), len(mapping))
        except Exception as exc:
            log.warning("Xiaomi home list unavailable: %s", type(exc).__name__)
            self._homes = {}
        return self._homes

    def _write_homes(self, mapping: dict[str, dict[str, str]]) -> None:
        """Publish a non-secret did→home map for the web console."""
        path = os.environ.get("MIKE_MIPLAY_HOMES_FILE", "")
        if not path:
            return
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(mapping, f, ensure_ascii=False, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception as exc:
            log.warning("write homes map failed: %s", type(exc).__name__)

    async def list_devices(self) -> list[dict[str, str]]:
        await self.ensure_login()
        devices = await self._mina.device_list()
        homes = await self.homes()
        result: list[dict[str, str]] = []
        for item in devices or []:
            did = str(item.get("miotDID") or "")
            meta = homes.get(did, {})
            result.append({
                "did": did,
                "device_id": str(item.get("deviceID") or ""),
                "name": str(item.get("name") or ""),
                "hardware": str(item.get("hardware") or ""),
                "home_id": meta.get("home_id", ""),
                "home_name": meta.get("home_name", ""),
                "room_name": meta.get("room_name", ""),
            })
        return [item for item in result if item["did"]]

    async def play_url(self, did: str, url: str | None = None) -> bool:
        await self.ensure_login()
        target = self._target(did)
        if target is None:
            log.warning("target did=%s not configured", did)
            return False
        device_id = target.device_id
        if not device_id:
            log.warning("target did=%s has no deviceID; refresh device list", did)
            return False
        stream = url or self.cfg.stream_url(did)
        if "/stream/live.wav" in stream:
            stream = stream.replace("/stream/live.wav",
                                    f"/stream/{did}/live.wav", 1)
        # 一律走 player_play_music 并带**本机独立**的 audio_id。
        # 共用 audio_id 时云端会把多台合成一个播放组：只有先开播的那台出声，
        # 其余设备 status/position 都在走但没声音。详见 audio_id_for()。
        aid = audio_id_for(target)
        ok = False
        try:
            ok = await self._mina.play_by_music_url(
                device_id, stream, audio_id=aid
            )
        except Exception as exc:
            log.warning("speaker %s music-url push failed: %s",
                        target.name or did, exc)
        if not ok:
            ok = await self._mina.play_by_url(device_id, stream)
        log.info("speaker %s play_url -> %s (audio_id=%s): %s",
                 target.name or did, "/stream/…/live.wav", aid, bool(ok))
        return bool(ok)

    async def set_volume(self, did: str, percent: int) -> bool:
        await self.ensure_login()
        target = self._target(did)
        device_id = target.device_id if target else str(did)
        percent = max(0, min(100, int(percent)))
        ok = await self._mina.player_set_volume(device_id, percent)
        if target is not None:
            target.volume = percent
        return bool(ok)

    async def get_volume(self, did: str) -> int:
        await self.ensure_login()
        target = self._target(did)
        device_id = target.device_id if target else str(did)
        status = await self._mina.player_get_status(device_id) or {}
        try:
            return int(status.get("volume", 0))
        except (TypeError, ValueError):
            return 0

    async def stop(self, did: str) -> bool:
        await self.ensure_login()
        target = self._target(did)
        device_id = target.device_id if target else str(did)
        return bool(await self._mina.player_stop(device_id))

    async def stop_if_ours(self, did: str) -> bool:
        """只在音箱还在放「我们推的那条流」时停它。

        判据是 audio_id —— 我们给每台音箱派生的独立 audio_id 就写在
        play_song_detail 里。用户自己在放小爱音乐时 audio_id 不同，不会误停。
        用于压制停播后音箱反复重连 WAV 流、一直显示"播放中"的问题。
        """
        await self.ensure_login()
        target = self._target(did)
        if target is None or not target.device_id:
            return False
        aid = audio_id_for(target)
        try:
            status = await self._mina.player_get_status(target.device_id) or {}
        except Exception as exc:
            log.debug("speaker %s status check failed: %s", did, exc)
            return False
        detail = status.get("play_song_detail") or {}
        if str(detail.get("audio_id") or "") != aid:
            return False
        try:
            # 停的时候带上 play 用的 audio_id：云端是按 audio_id 认会话的，
            # 只发 action=stop 时有些音箱会把状态留在「播放中」
            # （表现为 stray stop 反复返回成功、但状态一直不落）。
            stopped = await self._mina.ubus_request(
                target.device_id, 'player_play_operation', 'mediaplayer',
                {'action': 'stop', 'media': 'app_ios', 'audio_id': aid})
            if not stopped:
                stopped = bool(await self._mina.player_stop(target.device_id))
            return stopped
        except Exception as exc:
            log.debug("speaker %s stray stop failed: %s", did, exc)
            return False

    async def fanout(self, url: str | None = None) -> dict[str, bool]:
        """Push the same stream to every enabled configured speaker."""
        selected = selected_dids(self.cfg)
        targets = [t for t in self.cfg.targets
                   if t.enabled and t.did and (selected is None or t.did in selected)]
        if not targets:
            return {}
        # Legacy configs may only carry miotDID (group.member_dids). Fill the
        # deviceID from the already-loaded cloud device list before playing.
        missing = [t for t in targets if not t.device_id]
        if missing:
            try:
                devices = await self.list_devices()
                by_did = {
                    d["did"]: d["device_id"]
                    for d in devices if d.get("did") and d.get("device_id")
                }
                for target in missing:
                    resolved = by_did.get(str(target.did))
                    if resolved:
                        target.device_id = resolved
            except Exception as exc:
                log.warning("deviceID refresh failed: %s", type(exc).__name__)
        results = await asyncio.gather(
            *(self.play_url(t.did, url) for t in targets),
            return_exceptions=True,
        )
        return {
            t.did: (r is True) for t, r in zip(targets, results)
        }

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
        self._mina = None
        self._account = None
