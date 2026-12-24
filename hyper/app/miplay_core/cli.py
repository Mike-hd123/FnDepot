"""CLI / runnable demo for the minimal 妙播 kernel.

Run from the project root with ``PYTHONPATH=app python3 -m miplay_core.cli ...``
or directly with ``python3 app/miplay_core/cli.py ...``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import signal
import struct
import sys
import threading
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miplay_core import __version__
from miplay_core.config import load_config
from miplay_core.fanout import RingBuffer, build_fanout
from miplay_core.receiver import MiPlayReceiver, find_bridge_binary
from miplay_core.sinks import AlsaSink, FileSink, MockSink
from miplay_core.stream import StreamServer

LOG = logging.getLogger("miplay_core")


def _tone_chunk(cfg, counter: int) -> bytes:
    """Synthesize 16-bit stereo PCM so the demo works without a phone."""
    frames = max(1, cfg.pcm_chunk_bytes // cfg.bytes_per_frame)
    step = 2 * math.pi * 440 / cfg.sample_rate
    data = bytearray()
    for i in range(frames):
        value = int(6000 * math.sin(step * (counter * frames + i)))
        data.extend(struct.pack("<hh", value, value))
    return bytes(data)


def cmd_selftest(_args: argparse.Namespace) -> int:
    """No device required: prove slow consumers cannot block the producer."""
    ring = RingBuffer(64)
    cursor = ring.written_bytes
    payload = b"p" * 16
    start = time.monotonic()
    for _ in range(100):
        ring.write(payload)
    elapsed = time.monotonic() - start
    result = ring.read(cursor, timeout=0.1)
    assert result is not None and len(result[0]) == 64
    assert elapsed < 0.2, f"producer blocked {elapsed:.3f}s"
    assert ring.dropped_bytes >= 1600 - 64

    fanout = build_fanout(load_config())
    fast, slow = MockSink("fast"), MockSink("slow", write_delay=0.01)
    fanout.add_sink("fast", fast)
    fanout.add_sink("slow", slow)
    try:
        for _ in range(50):
            fanout.publish(payload * 256)
            time.sleep(0.002)
        deadline = time.monotonic() + 3
        while fast.bytes < 50 * len(payload) * 256 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert fast.bytes == 50 * len(payload) * 256
        assert slow.bytes <= fast.bytes
        report = {
            "result": "PASS",
            "producer_100_writes_sec": round(elapsed, 4),
            "ring_dropped_bytes": ring.dropped_bytes,
            "fast_bytes": fast.bytes,
            "slow_bytes": slow.bytes,
            "fanout": fanout.stats(),
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        fanout.close()
    return 0


def cmd_mock(args: argparse.Namespace) -> int:
    """Multi-sink synthetic PCM demo; optional local ALSA output."""
    cfg = load_config(args.config)
    fanout = build_fanout(cfg)
    sinks = [MockSink(f"mock-{i}") for i in range(args.sinks)]
    for sink in sinks:
        fanout.add_sink(sink.name, sink)
    if args.alsa:
        fanout.add_sink("local", AlsaSink(device=args.alsa, command=cfg.alsa_command))
    file_sink = None
    if args.record:
        file_sink = FileSink(args.record)
        fanout.add_sink("file", file_sink)
    print("mock demo: press Ctrl-C to stop", flush=True)
    counter = 0
    end = time.monotonic() + args.seconds
    try:
        while time.monotonic() < end:
            fanout.publish(_tone_chunk(cfg, counter))
            counter += 1
            time.sleep(cfg.pcm_chunk_bytes /
                       (cfg.sample_rate * cfg.bytes_per_frame))
    except KeyboardInterrupt:
        pass
    finally:
        stats = fanout.stats()
        fanout.close()
    print(json.dumps({"chunks": counter, "stats": stats},
                     ensure_ascii=False, indent=2))
    return 0


async def _serve_async(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.alsa_device:
        cfg.alsa_device = args.alsa_device
    if args.name:
        cfg.device_name = args.name
    fanout = build_fanout(cfg)
    # 本机声卡输出必须跟界面上的勾选一致：本地和音箱同时放，等于把同一段
    # 音频差几百毫秒叠在一起，听感就是回声、忽大忽小、"像在互相追"。
    from .xiaomi import local_output_enabled
    local_on = cfg.alsa_enabled and local_output_enabled(cfg)
    devices = list(cfg.alsa_devices) if local_on else []
    if args.alsa_device and local_on:
        devices = [args.alsa_device]
    for i, dev in enumerate(devices):
        fanout.add_sink("local%d" % i, AlsaSink(device=dev,
                                                command=cfg.alsa_command,
                                                name="local%d" % i))
    # PCM 断流 2 秒就关掉音箱的 HTTP 流，让它读到 EOF 退出播放态；
    # 4 秒还没恢复就下发 player_stop 兜底（原来 30 秒太长，音箱会一直"在播放"）。
    # 手机推流本身是突发的：PCM 供给会有几百毫秒到一两秒的空档。
    # 阈值给到 12 秒，避免正常播放中被判成"断流"而把音箱停掉。
    STREAM_IDLE_CLOSE_SECONDS = 12.0
    stream = StreamServer(cfg, fanout, idle_timeout=STREAM_IDLE_CLOSE_SECONDS)
    stream.start()
    xiaomi = None
    if args.xiaomi:
        from miplay_core.xiaomi import XiaomiController
        xiaomi = XiaomiController(cfg)
        # Warm the did→home cache in the background so the console can group
        # speakers by family even before the first phone frame arrives.
        asyncio.create_task(xiaomi.list_devices())

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    first_frame = asyncio.Event()
    push_task: asyncio.Task | None = None
    # 当前由本进程推给音箱的 did 集合；只有这里的 did 才会被本进程停掉，
    # 不碰用户在别处播放的音箱。
    pushed_dids: set[str] = set()
    IDLE_STOP_SECONDS = 4.0

    # 手机端拖音量时，miplay-bridge 会从 stdout 吐
    # {"event":"volume","percent":N}；不接这个事件，手机会话的音量命令在本端
    # 就被静默丢弃（音箱硬件音量不会变）。这里去抖后调云端 player_set_volume。
    volume_task: asyncio.Task | None = None
    pending_volume: int | None = None
    VOLUME_DEBOUNCE_SECONDS = 0.12

    async def flush_volume() -> None:
        nonlocal pending_volume
        try:
            await asyncio.sleep(VOLUME_DEBOUNCE_SECONDS)
            while pending_volume is not None and pushed_dids:
                vol = pending_volume
                pending_volume = None
                for did in list(pushed_dids):
                    try:
                        ok = await xiaomi.set_volume(did, vol)
                        LOG.info("speaker %s volume -> %d%%: %s", did, vol, ok)
                    except Exception as exc:
                        LOG.warning("speaker %s volume failed: %s", did, exc)
                if pending_volume is not None:
                    await asyncio.sleep(VOLUME_DEBOUNCE_SECONDS)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            LOG.warning("volume flush error: %s", exc)

    def on_event(event: dict) -> None:
        nonlocal volume_task, pending_volume
        name = str(event.get("event") or event.get("type") or "")
        # 手机端「停止投送」：桥会吐 media_done / media_eof / wfd_teardown。
        # 立刻收掉音箱流，音箱读到 EOF 才退出「播放中」，不必等 12 秒 idle。
        if name in ("media_done", "media_eof", "wfd_teardown"):
            stream.abort_all()
            return
        if name != "volume" or xiaomi is None or not pushed_dids:
            return
        raw = event.get("percent")
        if raw is None:
            raw = event.get("volume")
        try:
            vol = max(0, min(100, int(raw)))
        except (TypeError, ValueError):
            return
        pending_volume = vol
        if volume_task is None or volume_task.done():
            volume_task = loop.create_task(flush_volume())

    async def stop_speakers(dids: list[str], reason: str) -> None:
        for did in dids:
            try:
                ok = await xiaomi.stop(did)
                LOG.info("speaker %s stop (%s): %s", did, reason, ok)
            except Exception as exc:
                LOG.warning("speaker %s stop failed (%s): %s", did, reason, exc)
            pushed_dids.discard(did)

    async def push_speakers() -> None:
        """Push only after real PCM exists; retry failed speakers once."""
        url = stream.url()
        pushed = await xiaomi.fanout(url)
        LOG.info("speaker push: %s", json.dumps(pushed, ensure_ascii=False))
        for did, ok in pushed.items():
            if ok:
                pushed_dids.add(str(did))
        # Only retry targets that fanout actually attempted; unselected
        # speakers in another home must never be touched.
        failed = [did for did, ok in pushed.items() if not ok]
        if not failed:
            return
        LOG.warning("speaker push retrying once: %s", failed)
        await asyncio.sleep(1.0)
        for did in failed:
            try:
                ok = await xiaomi.play_url(did, url)
                LOG.info("speaker %s retry: %s", did, ok)
                if ok:
                    pushed_dids.add(str(did))
            except Exception as exc:
                LOG.error("speaker %s retry failed: %s", did, exc)

    async def push_after_first_frame() -> None:
        # The first PCM frame has already entered the ring; give the WAV
        # server one tick so a speaker that connects immediately gets audio.
        await asyncio.sleep(0.1)
        try:
            await push_speakers()
        except Exception as exc:
            LOG.error("speaker push failed: %s", exc)

    def on_frame(data: bytes) -> None:
        nonlocal push_task
        fanout.publish(data)
        if xiaomi is not None and not first_frame.is_set():
            first_frame.set()
            push_task = loop.create_task(push_after_first_frame())

    async def speaker_guard() -> None:
        """取消勾选或断流 30 秒后停掉我们推过的音箱。

        音箱的 play_url 会话一旦建立，断流后它会反复重连我们的 WAV 流
        （实测每 4.5 秒一次、持续数小时），用户暂停会被重连拉回播放态。
        所以必须由推流方在不再需要时显式 player_stop，而不是等手机端暂停。
        """
        from miplay_core.xiaomi import selected_dids
        last_stray = 0.0
        stray_tries: dict[str, int] = {}
        stray_backoff: dict[str, float] = {}
        while not stop_event.is_set():
            await asyncio.sleep(1.0)
            selected = selected_dids(cfg)
            age = receiver.state().get("last_frame_age_ms")
            # 1 秒太紧：RTP 是突发的，正常播放里也会出现 >1s 的空档，
            # 那样会反复 stop → 再 push，表现就是"一会儿有一会儿没"。
            live = age is not None and age < 5000
            # 同步给 stream：停止投送后让活跃流 EOF、重连给空流，音箱静默退出播放。
            stream.set_live(live)
            if not pushed_dids:
                first_frame.clear()
                # 停播后音箱会自己反复重连我们的 WAV 流（实测每 2~4.5 秒一次，
                # 可持续数小时），只 player_stop 一次压不住。空闲时定期复核：
                # 谁还在放我们推过的 audio_id，就再停一次。
                if xiaomi is not None and not live:
                    stray = (list(selected) if selected is not None
                             else [t.did for t in cfg.targets if t.enabled and t.did])
                    now = time.monotonic()
                    # 20 秒一轮就够：音箱重连是每 2~4.5 秒一次，停得太勤只会
                    # 把小米云 API 打满，还会和正在进行的推流抢控制权。
                    if stray and now - last_stray >= 20.0:
                        last_stray = now
                        for did in stray:
                            # 小米云偶尔会卡住"播放中"且 stop 无效，别无限重试：
                            # 连试 6 次压不下去就退避 10 分钟再来一轮。
                            if (stray_tries.get(did, 0) >= 6
                                    and now - stray_backoff.get(did, 0.0) < 600.0):
                                continue
                            try:
                                if await xiaomi.stop_if_ours(did):
                                    LOG.info("speaker %s stray stop (no pcm)", did)
                                    # 停掉之后音箱还会自己重连我们的流，所以「成功」
                                    # 也要计数：连续 6 轮都压不住就退避 10 分钟。
                                    stray_tries[did] = stray_tries.get(did, 0) + 1
                                    if stray_tries[did] >= 6:
                                        stray_backoff[did] = now
                                    continue
                            except Exception as exc:
                                LOG.warning("speaker %s stray stop failed: %s", did, exc)
                            stray_tries[did] = stray_tries.get(did, 0) + 1
                            if stray_tries[did] >= 6:
                                stray_backoff[did] = now
                continue
            if selected is not None:
                gone = [d for d in list(pushed_dids) if d not in selected]
                if gone:
                    await stop_speakers(gone, "deselected")
                # 播放中才勾选的音箱：补推一次，让"勾选"和"正在推流"状态一致；
                # 没在推流时绝不推，否则音箱会空转进"播放中"。
                if xiaomi is not None and live:
                    missing = [d for d in selected if d not in pushed_dids]
                    for did in missing:
                        try:
                            ok = await xiaomi.play_url(did)
                            LOG.info("speaker %s late push: %s", did, ok)
                            if ok:
                                pushed_dids.add(str(did))
                        except Exception as exc:
                            LOG.warning("speaker %s late push failed: %s", did, exc)
            if not pushed_dids:
                first_frame.clear()
                continue
            if not live:
                await stop_speakers(list(pushed_dids), "stream idle")
                first_frame.clear()

    receiver = MiPlayReceiver(cfg, on_audio_frame=on_frame, on_event=on_event)
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass
    ok = await receiver.start()
    if not ok:
        LOG.error("妙播 receiver failed to start: %s", receiver.state()["last_error"])
        stream.stop()
        fanout.close()
        return 1
    print(json.dumps({
        "receiver": receiver.state(),
        "stream_url": stream.url(),
        "sinks": list(fanout.stats()["sinks"]),
        "xiaomi_push": "after-first-frame" if xiaomi else "disabled",
    }, ensure_ascii=False, indent=2), flush=True)
    try:
        guard_task = asyncio.create_task(speaker_guard())
        while not stop_event.is_set():
            await asyncio.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            guard_task.cancel()
        except Exception:
            pass
        await receiver.stop()
        if push_task is not None and not push_task.done():
            push_task.cancel()
        if xiaomi is not None and pushed_dids:
            try:
                await asyncio.wait_for(
                    stop_speakers(list(pushed_dids), "shutdown"),
                    timeout=5.0,
                )
            except Exception as exc:
                LOG.warning("speaker stop on shutdown failed: %s", exc)
        stream.stop()
        fanout.close()
        if xiaomi is not None:
            await xiaomi.close()
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    return asyncio.run(_serve_async(args))


def cmd_devices(args: argparse.Namespace) -> int:
    async def run():
        from miplay_core.xiaomi import XiaomiController
        ctrl = XiaomiController(load_config(args.config))
        try:
            print(json.dumps(await ctrl.list_devices(), ensure_ascii=False, indent=2))
        finally:
            await ctrl.close()
    return asyncio.run(run())


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    print(json.dumps({
        "version": __version__,
        "config": cfg.safe_summary(),
        "bridge_bin": find_bridge_binary(cfg.bridge_bin) or "",
    }, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="miplay_core", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    subs = parser.add_subparsers(dest="command", required=True)

    p = subs.add_parser("selftest", help="no-device ring/fanout self check")
    p.set_defaults(func=cmd_selftest)

    p = subs.add_parser("mock", help="synthetic PCM to N mock sinks (+optional ALSA)")
    p.add_argument("--config")
    p.add_argument("--sinks", type=int, default=3)
    p.add_argument("--seconds", type=float, default=5)
    p.add_argument("--alsa", metavar="DEVICE", help="also play locally, e.g. default")
    p.add_argument("--record", metavar="RAW_FILE", help="also dump raw PCM to a file")
    p.set_defaults(func=cmd_mock)

    p = subs.add_parser("serve", help="run 妙播 receiver + local ALSA + WAV egress")
    p.add_argument("--config")
    p.add_argument("--alsa-device")
    p.add_argument("--name", help="override broadcast name")
    p.add_argument("--xiaomi", action="store_true",
                   help="push the WAV URL to configured speakers after the first PCM frame")
    p.set_defaults(func=cmd_serve)

    p = subs.add_parser("devices", help="list XiaoAi speakers via miservice")
    p.add_argument("--config")
    p.set_defaults(func=cmd_devices)

    p = subs.add_parser("status", help="print non-secret config snapshot")
    p.add_argument("--config")
    p.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    # 排障用：MIKE_MIPLAY_VERBOSE=1 让常驻进程也输出 DEBUG（含 bridge stderr 原文），
    # 不改 main 启动参数即可在 var/env 里临时打开；MIXPLAY_VERBOSE_DISCOVERY 一并透传。
    logging.basicConfig(
        level=logging.DEBUG if (
            args.verbose
            or (os.environ.get("MIKE_MIPLAY_VERBOSE") or "").strip().lower()
            in ("1", "true", "yes")
        ) else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
