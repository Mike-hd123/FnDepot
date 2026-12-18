"""Run with: python3 -m unittest discover -s app/miplay_core/tests -v"""

import time
import unittest

from miplay_core.fanout import Fanout, RingBuffer
from miplay_core.sinks import MockSink


class RingBufferTest(unittest.TestCase):
    def test_write_read_basic(self):
        ring = RingBuffer(16)
        cursor = ring.written_bytes
        result = ring.read(cursor, timeout=0.01)
        self.assertIsNone(result)
        ring.write(b"abcdef")
        result = ring.read(cursor, timeout=0.1)
        self.assertEqual(result, (b"abcdef", cursor + 6))

    def test_slow_consumer_drops_without_blocking_producer(self):
        ring = RingBuffer(64)
        cursor = ring.written_bytes
        start = time.monotonic()
        for i in range(100):  # 1600 bytes into a 64-byte ring
            ring.write(bytes([i % 256]) * 16)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 0.2, "producer blocked on an unread ring")
        result = ring.read(cursor, timeout=0.1)
        self.assertIsNotNone(result)
        data, new_cursor = result
        self.assertEqual(len(data), 64)
        self.assertGreaterEqual(ring.dropped_bytes, 1600 - 64)
        self.assertEqual(new_cursor, ring.written_bytes)

    def test_two_cursors_are_independent(self):
        ring = RingBuffer(1024)
        fast = ring.written_bytes
        slow = ring.written_bytes
        ring.write(b"A" * 100)
        first, fast = ring.read(fast, timeout=0.1)
        self.assertEqual(first, b"A" * 100)
        ring.write(b"B" * 100)
        second, fast = ring.read(fast, timeout=0.1)
        self.assertEqual(second, b"B" * 100)
        all_data, slow = ring.read(slow, timeout=0.1)
        self.assertEqual(all_data, b"A" * 100 + b"B" * 100)


class FanoutTest(unittest.TestCase):
    def test_slow_sink_never_blocks_fast_sink(self):
        fanout = Fanout(capacity_bytes=64 * 1024, read_timeout=0.05,
                        max_chunk_bytes=4096)
        fast = MockSink("fast")
        slow = MockSink("slow", write_delay=0.02)
        fanout.add_sink("fast", fast)
        fanout.add_sink("slow", slow)
        chunk = b"\x01\x00" * 1024  # 4096 bytes of stereo s16le
        try:
            for _ in range(20):
                fanout.publish(chunk)
                time.sleep(0.005)
            deadline = time.monotonic() + 4
            while fast.bytes < len(chunk) * 20 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(fast.bytes, len(chunk) * 20,
                             "fast sink did not receive every frame")
            self.assertLess(slow.bytes, fast.bytes,
                            "slow sink should lag behind the fast one")
            stats = fanout.stats()
            self.assertEqual(stats["sinks"]["fast"]["errors"], 0)
            self.assertEqual(stats["sinks"]["slow"]["errors"], 0)
        finally:
            fanout.close()

    def test_bad_sink_does_not_stop_others(self):
        class BrokenSink(MockSink):
            def write_pcm(self, data):
                raise IOError("device gone")

        fanout = Fanout(capacity_bytes=8192, read_timeout=0.05)
        good = MockSink("good")
        fanout.add_sink("good", good)
        fanout.add_sink("broken", BrokenSink("broken"))
        try:
            for _ in range(10):
                fanout.publish(b"x" * 256)
                time.sleep(0.01)
            deadline = time.monotonic() + 2
            while good.bytes < 2560 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(good.bytes, 2560)
            self.assertGreater(fanout.stats()["sinks"]["broken"]["errors"], 0)
        finally:
            fanout.close()


class WaveHeaderTest(unittest.TestCase):
    def test_header_fields(self):
        from miplay_core.stream import wav_header

        header = wav_header()
        self.assertEqual(len(header), 44)
        self.assertEqual(header[:4], b"RIFF")
        self.assertEqual(header[8:12], b"WAVE")
        self.assertEqual(struct_unpack_short(header, 22), 2)  # channels
        self.assertEqual(struct_unpack_int(header, 24), 44100)


def struct_unpack_short(data, offset):
    import struct
    return struct.unpack_from("<H", data, offset)[0]


def struct_unpack_int(data, offset):
    import struct
    return struct.unpack_from("<I", data, offset)[0]


if __name__ == "__main__":
    unittest.main()
