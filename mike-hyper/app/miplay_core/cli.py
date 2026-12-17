"""CLI / runnable demo for the minimal MiPlay kernel.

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
    devices = list(cfg.alsa_devices) if cfg.alsa_enabled else []
    if args.alsa_device:
        devices = [args.alsa_device]
    for i, dev in enumerate(devices):
        fanout.add_sink("local%d" % i, AlsaSink(device=dev,
                                                command=cfg.alsa_command,
                                                name="local%d" % i))
    stream = StreamServer(cfg, fanout)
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

    async def push_speakers() -> None:
        """Push only after real PCM exists; retry failed speakers once."""
        url = stream.url()
        pushed = await xiaomi.fanout(url)
        LOG.info("speaker push: %s", json.dumps(pushed, ensure_ascii=False))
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

    receiver = MiPlayReceiver(cfg, on_audio_frame=on_frame)
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass
    ok = await receiver.start()
    if not ok:
        LOG.error("MiPlay receiver failed to start: %s", receiver.state()["last_error"])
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
        while not stop_event.is_set():
            await asyncio.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        await receiver.stop()
        if push_task is not None and not push_task.done():
            push_task.cancel()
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

    p = subs.add_parser("serve", help="run MiPlay receiver + local ALSA + WAV egress")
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
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
