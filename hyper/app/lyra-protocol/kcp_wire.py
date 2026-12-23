"""Bounded KCP message transport, with no sockets, threads, clock or key access.

The caller supplies unsigned millisecond timestamps and transports the datagrams
returned by update(). Wire interoperability with the Xiaomi native service remains
unverified. This implements message mode, ACK/UNA, RTT-based retransmission, limited
fast retransmission and zero-window probes; it does not reproduce KCP congestion
control, streaming mode or native transport/session authentication.

Reference: skywind3000/kcp b1a7a2101dcbb96017681a500d6b82bbe5a88766.
Upstream copyright (c) 2017 Lin Wei; MIT license retained in kcp-reference/LICENSE.
"""
from collections import OrderedDict, deque
from dataclasses import dataclass
import struct

CONV = 0x12345678
PUSH, ACK, WASK, WINS = 81, 82, 83, 84
HEADER = struct.Struct("<IBBHIIII")
OVERHEAD = HEADER.size
UINT32_MASK = 0xFFFFFFFF


class KcpError(Exception):
    pass


class KcpProtocolError(KcpError, ValueError):
    pass


class KcpResourceError(KcpError, BufferError):
    pass


class KcpDeadLink(KcpError):
    pass


def u32(value):
    return value & UINT32_MASK


def timediff(later, earlier):
    """Signed modular distance; timestamp/sequence gaps must remain below 2**31."""
    return ((later - earlier + 0x80000000) & UINT32_MASK) - 0x80000000


def _byte_buffer(value, label):
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError(label + " must be bytes-like")
    if isinstance(value, memoryview) and (value.itemsize != 1 or value.ndim != 1 or not value.c_contiguous):
        raise TypeError(label + " must be a contiguous one-dimensional byte buffer")
    return value


@dataclass(frozen=True)
class Segment:
    conv: int = CONV
    cmd: int = PUSH
    frg: int = 0
    wnd: int = 128
    ts: int = 0
    sn: int = 0
    una: int = 0
    data: bytes = b""

    def encode(self):
        if self.cmd not in (PUSH, ACK, WASK, WINS):
            raise KcpProtocolError("Unknown KCP command")
        if not 0 <= self.frg <= 255 or not 0 <= self.wnd <= 65535:
            raise KcpProtocolError("KCP header field out of range")
        if self.cmd != PUSH and (self.data or self.frg):
            raise KcpProtocolError("Control segments must have no payload or fragments")
        data = _byte_buffer(self.data, "Segment payload")
        if len(data) > 65483:
            raise KcpProtocolError("Segment payload does not fit one UDP datagram")
        data = bytes(data)
        return HEADER.pack(u32(self.conv), self.cmd, self.frg, self.wnd, u32(self.ts),
                           u32(self.sn), u32(self.una), len(data)) + data


def decode_segments(datagram, *, conv=CONV, max_datagram_bytes=65507,
                    max_segment_bytes=65483, max_segments=256):
    """Validate the whole datagram before returning any segment.

    Unlike the upstream permissive trailing-byte behavior, partial headers and
    truncated/oversized payloads are rejected, with no partial session mutation.
    """
    _byte_buffer(datagram, "KCP datagram")
    if len(datagram) < OVERHEAD or len(datagram) > max_datagram_bytes:
        raise KcpProtocolError("KCP datagram length outside configured bounds")
    data = memoryview(datagram)
    result, offset = [], 0
    while offset < len(data):
        if len(data) - offset < OVERHEAD:
            raise KcpProtocolError("Truncated KCP header")
        fields = HEADER.unpack_from(data, offset)
        wire_conv, cmd, frg, wnd, ts, sn, una, length = fields
        if conv is not None and wire_conv != u32(conv):
            raise KcpProtocolError("Unexpected KCP conversation")
        if cmd not in (PUSH, ACK, WASK, WINS):
            raise KcpProtocolError("Unknown KCP command")
        if length > max_segment_bytes or length > len(data) - offset - OVERHEAD:
            raise KcpProtocolError("KCP payload length outside configured bounds")
        if cmd != PUSH and (length or frg):
            raise KcpProtocolError("Control segments must have no payload or fragments")
        if len(result) >= max_segments:
            raise KcpProtocolError("Too many segments in one KCP datagram")
        offset += OVERHEAD
        result.append(Segment(wire_conv, cmd, frg, wnd, ts, sn, una, bytes(data[offset:offset + length])))
        offset += length
    return result


@dataclass
class _Outgoing:
    data: bytes
    frg: int
    sn: int = 0
    ts: int = 0
    resend_at: int = 0
    rto: int = 200
    transmissions: int = 0
    fast_ack: int = 0


class KcpSession:
    """Single-owner, bounded message session. Call send/input/update/recv serially.

    send() is atomic on a queue-limit error. input() validates framing before any
    mutation. Receive capacity exhaustion drops new PUSH without acknowledging it,
    so the sender can retry after the application drains recv(). No I/O occurs.
    """
    def __init__(self, conv=CONV, *, mtu=1400, send_window=32, receive_window=128,
                 max_message_bytes=4 * 1024 * 1024, max_pending_bytes=4 * 1024 * 1024,
                 max_receive_bytes=4 * 1024 * 1024, max_pending_segments=2048,
                 max_fragments=None, max_datagram_bytes=65507, max_segment_bytes=65483,
                 max_segments_per_datagram=256, interval_ms=20, min_rto_ms=100,
                 initial_rto_ms=200, max_rto_ms=60000, max_transmissions=20,
                 fast_resend=2, probe_initial_ms=5000, probe_limit_ms=120000,
                 initial_send_sn=0, initial_receive_sn=0):
        if not 50 <= mtu <= 65507:
            raise ValueError("MTU must be between 50 and 65507")
        if not 1 <= send_window <= 4096 or not 1 <= receive_window <= 4096:
            raise ValueError("Windows must be between 1 and 4096 segments")
        if not 1 <= min_rto_ms <= initial_rto_ms <= max_rto_ms < 0x80000000:
            raise ValueError("Invalid retransmission timer bounds")
        if not 1 <= interval_ms < 0x80000000 or not 1 <= probe_initial_ms <= probe_limit_ms < 0x80000000:
            raise ValueError("Invalid timer bounds")
        if max_transmissions < 1 or fast_resend < 0:
            raise ValueError("Invalid retransmission limits")
        if min(max_message_bytes, max_pending_bytes, max_receive_bytes, max_pending_segments,
               max_segments_per_datagram, max_datagram_bytes, max_segment_bytes) < 1:
            raise ValueError("Resource limits must be positive")
        if max_datagram_bytes > 65507 or max_datagram_bytes < OVERHEAD:
            raise ValueError("Receive datagram bound must fit UDP")
        max_fragments = min(127, receive_window) if max_fragments is None else max_fragments
        if not 1 <= max_fragments <= min(255, receive_window):
            raise ValueError("A message's fragment count must fit the receive window")
        self.conv, self.mtu, self.mss = u32(conv), mtu, mtu - OVERHEAD
        self.send_window, self.receive_window = send_window, receive_window
        self.max_message_bytes, self.max_pending_bytes = max_message_bytes, max_pending_bytes
        self.max_receive_bytes, self.max_pending_segments = max_receive_bytes, max_pending_segments
        self.max_fragments = max_fragments
        self.max_datagram_bytes, self.max_segment_bytes = max_datagram_bytes, max_segment_bytes
        self.max_segments_per_datagram = max_segments_per_datagram
        self.interval_ms, self.min_rto_ms, self.max_rto_ms = interval_ms, min_rto_ms, max_rto_ms
        self.rx_rto, self.rx_srtt, self.rx_rttvar = initial_rto_ms, 0, 0
        self.max_transmissions, self.fast_resend = max_transmissions, fast_resend
        self.probe_initial_ms, self.probe_limit_ms = probe_initial_ms, probe_limit_ms
        self.snd_una = self.snd_nxt = u32(initial_send_sn)
        self.rcv_nxt = u32(initial_receive_sn)
        self.remote_window = 128
        self._send_queue = deque()
        self._send_buffer = OrderedDict()
        self._receive_buffer = {}
        self._receive_queue = deque()
        self._acks = OrderedDict()
        self._pending_bytes = self._receive_bytes = 0
        self._probe_wait = 0
        self._probe_at = None
        self._tell_window = False
        self._failed_reason = None
        self._stats = {key: 0 for key in ("input_datagrams", "input_segments", "output_datagrams",
            "pushes_sent", "retransmissions", "fast_retransmissions", "acks_received", "acks_sent",
            "duplicate_pushes", "out_of_window_pushes", "capacity_dropped_pushes", "messages_received")}

    def _live(self):
        if self._failed_reason is not None:
            raise KcpDeadLink(self._failed_reason)

    def send(self, message):
        """Queue one complete message or raise without adding partial fragments."""
        self._live()
        _byte_buffer(message, "KCP message")
        size = len(message)
        count = max(1, (size + self.mss - 1) // self.mss)
        if size > self.max_message_bytes or count > self.max_fragments:
            raise KcpResourceError("Message exceeds configured byte or fragment bound")
        if self._pending_bytes + size > self.max_pending_bytes or self.pending_segments + count > self.max_pending_segments:
            raise KcpResourceError("KCP send queue is full")
        data = bytes(message)
        self._send_queue.extend(_Outgoing(data[i * self.mss:(i + 1) * self.mss], count - i - 1)
                                for i in range(count))
        self._pending_bytes += size
        return count

    @property
    def pending_segments(self):
        return len(self._send_queue) + len(self._send_buffer)

    def _shrink_send_base(self):
        self.snd_una = next(iter(self._send_buffer)) if self._send_buffer else self.snd_nxt

    def _remove_sent(self, sn):
        segment = self._send_buffer.pop(sn, None)
        if segment is not None:
            self._pending_bytes -= len(segment.data)
        return segment

    def _parse_una(self, una):
        if timediff(una, self.snd_una) <= 0:
            return
        for sn in list(self._send_buffer):
            if timediff(sn, una) < 0:
                self._remove_sent(sn)
            else:
                break
        self._shrink_send_base()

    def _update_rtt(self, rtt):
        if not 0 <= rtt <= self.max_rto_ms:
            return
        if self.rx_srtt == 0:
            self.rx_srtt, self.rx_rttvar = rtt, max(1, rtt // 2)
        else:
            delta = abs(rtt - self.rx_srtt)
            self.rx_rttvar = (3 * self.rx_rttvar + delta) // 4
            self.rx_srtt = max(1, (7 * self.rx_srtt + rtt) // 8)
        self.rx_rto = min(self.max_rto_ms, max(self.min_rto_ms,
            self.rx_srtt + max(self.interval_ms, 4 * self.rx_rttvar)))

    def _move_receive_buffer(self):
        while len(self._receive_queue) < self.receive_window and self.rcv_nxt in self._receive_buffer:
            self._receive_queue.append(self._receive_buffer.pop(self.rcv_nxt))
            self.rcv_nxt = u32(self.rcv_nxt + 1)

    def _ack(self, sn, ts):
        self._acks[sn] = ts
        self._acks.move_to_end(sn)
        while len(self._acks) > self.receive_window * 2:
            self._acks.popitem(last=False)

    def input(self, datagram, now_ms):
        """Consume one datagram; update() returns any resulting ACK/probe traffic."""
        self._live()
        now = u32(now_ms)
        segments = decode_segments(datagram, conv=self.conv, max_datagram_bytes=self.max_datagram_bytes,
            max_segment_bytes=self.max_segment_bytes, max_segments=self.max_segments_per_datagram)
        for segment in segments:
            if segment.cmd == PUSH and segment.frg >= self.max_fragments:
                raise KcpProtocolError("Incoming message exceeds configured fragment bound")
            if timediff(segment.una, self.snd_nxt) > 0:
                raise KcpProtocolError("Peer UNA acknowledges unsent sequence numbers")
        self._stats["input_datagrams"] += 1
        self._stats["input_segments"] += len(segments)
        new_acks = []
        for segment in segments:
            self.remote_window = segment.wnd
            sent = self._send_buffer.get(segment.sn) if segment.cmd == ACK else None
            if sent is not None:
                self._update_rtt(timediff(now, segment.ts))
                new_acks.append((segment.sn, segment.ts))
            self._parse_una(segment.una)
            if segment.cmd == ACK:
                self._stats["acks_received"] += 1
                self._remove_sent(segment.sn)
                self._shrink_send_base()
            elif segment.cmd == PUSH:
                distance = timediff(segment.sn, self.rcv_nxt)
                if distance < -self.receive_window or distance >= self.receive_window:
                    self._stats["out_of_window_pushes"] += 1
                    continue
                if distance < 0 or segment.sn in self._receive_buffer:
                    self._stats["duplicate_pushes"] += 1
                    self._ack(segment.sn, segment.ts)
                    continue
                if self._receive_bytes + len(segment.data) > self.max_receive_bytes:
                    self._stats["capacity_dropped_pushes"] += 1
                    continue
                self._receive_buffer[segment.sn] = segment
                self._receive_bytes += len(segment.data)
                self._ack(segment.sn, segment.ts)
                self._move_receive_buffer()
            elif segment.cmd == WASK:
                self._tell_window = True
            # WINS carries its advertised receive window in the common header.
        if new_acks and self.fast_resend:
            highest_sn, highest_ts = new_acks[0]
            for sn, ts in new_acks[1:]:
                if timediff(sn, highest_sn) > 0:
                    highest_sn, highest_ts = sn, ts
            for sn, sent in self._send_buffer.items():
                if timediff(highest_sn, sn) > 0 and timediff(highest_ts, sent.ts) >= 0:
                    sent.fast_ack += 1
        return len(segments)

    def recv(self):
        """Return the next whole message, or None; empty messages return b''."""
        self._live()
        if not self._receive_queue:
            return None
        count = self._receive_queue[0].frg + 1
        prefix = list(self._receive_queue)[:count]
        total = 0
        for i, segment in enumerate(prefix):
            if segment.frg != count - i - 1:
                self._failed_reason = "Invalid KCP fragment sequence"
                raise KcpProtocolError(self._failed_reason)
            total += len(segment.data)
        if total > self.max_message_bytes:
            self._failed_reason = "Incoming KCP message exceeds byte bound"
            raise KcpProtocolError(self._failed_reason)
        if len(prefix) < count:
            return None
        was_full = len(self._receive_queue) >= self.receive_window
        message = b"".join(self._receive_queue.popleft().data for _ in range(count))
        self._receive_bytes -= total
        self._move_receive_buffer()
        if was_full and len(self._receive_queue) < self.receive_window:
            self._tell_window = True
        self._stats["messages_received"] += 1
        return message

    def _wire_segment(self, cmd, *, now=0, sn=0, frg=0, data=b""):
        return Segment(self.conv, cmd, frg, self.receive_window - len(self._receive_queue),
                       now, sn, self.rcv_nxt, data)

    def update(self, now_ms):
        """Flush current work into bounded MTU datagrams; never sends them itself.

        Calling more frequently than interval_ms is supported; only unsent or due
        data is emitted. ACK and window responses are ready on the next call.
        """
        self._live()
        now = u32(now_ms)
        output = []
        for sn, ts in self._acks.items():
            output.append(self._wire_segment(ACK, now=ts, sn=sn))
        self._stats["acks_sent"] += len(self._acks)
        self._acks.clear()
        if self.remote_window == 0:
            if self._probe_at is None:
                self._probe_wait = self.probe_initial_ms
                self._probe_at = u32(now + self._probe_wait)
            elif timediff(now, self._probe_at) >= 0:
                output.append(self._wire_segment(WASK))
                self._probe_wait = min(self.probe_limit_ms, self._probe_wait + max(1, self._probe_wait // 2))
                self._probe_at = u32(now + self._probe_wait)
        else:
            self._probe_wait, self._probe_at = 0, None
        if self._tell_window:
            output.append(self._wire_segment(WINS))
            self._tell_window = False
        window = min(self.send_window, self.remote_window)
        while self._send_queue and timediff(self.snd_nxt, self.snd_una) < window:
            sent = self._send_queue.popleft()
            sent.sn, sent.rto = self.snd_nxt, self.rx_rto
            self._send_buffer[sent.sn] = sent
            self.snd_nxt = u32(self.snd_nxt + 1)
        for sent in self._send_buffer.values():
            due_timeout = sent.transmissions > 0 and timediff(now, sent.resend_at) >= 0
            due_fast = self.fast_resend > 0 and sent.fast_ack >= self.fast_resend
            if sent.transmissions and not due_timeout and not due_fast:
                continue
            if sent.transmissions >= self.max_transmissions:
                self._failed_reason = "KCP retransmission limit reached"
                raise KcpDeadLink(self._failed_reason)
            if sent.transmissions:
                self._stats["retransmissions"] += 1
                if due_timeout:
                    sent.rto = min(self.max_rto_ms, max(sent.rto, self.rx_rto) * 2)
                elif due_fast:
                    self._stats["fast_retransmissions"] += 1
            sent.transmissions += 1
            sent.fast_ack, sent.ts = 0, now
            sent.resend_at = u32(now + sent.rto)
            output.append(self._wire_segment(PUSH, now=now, sn=sent.sn, frg=sent.frg, data=sent.data))
            self._stats["pushes_sent"] += 1
        datagrams, packet = [], bytearray()
        for segment in output:
            encoded = segment.encode()
            if len(packet) + len(encoded) > self.mtu:
                datagrams.append(bytes(packet))
                packet.clear()
            packet.extend(encoded)
        if packet:
            datagrams.append(bytes(packet))
        self._stats["output_datagrams"] += len(datagrams)
        return datagrams

    def check(self, now_ms):
        """Return an absolute uint32 millisecond time for the next useful update."""
        self._live()
        now = u32(now_ms)
        if self._acks or self._tell_window or (self._send_queue and timediff(self.snd_nxt, self.snd_una) < min(self.send_window, self.remote_window)):
            return now
        delay = self.interval_ms
        for sent in self._send_buffer.values():
            if not sent.transmissions or (self.fast_resend and sent.fast_ack >= self.fast_resend):
                return now
            delay = min(delay, max(0, timediff(sent.resend_at, now)))
        if self.remote_window == 0 and self._probe_at is not None:
            delay = min(delay, max(0, timediff(self._probe_at, now)))
        return u32(now + delay)

    def snapshot(self):
        return {"conv": self.conv, "mtu": self.mtu, "mss": self.mss,
                "send_next": self.snd_nxt, "send_unacknowledged": self.snd_una, "receive_next": self.rcv_nxt,
                "remote_window": self.remote_window, "advertised_window": self.receive_window - len(self._receive_queue),
                "send_queued_segments": len(self._send_queue), "send_inflight_segments": len(self._send_buffer),
                "pending_send_bytes": self._pending_bytes, "receive_queued_segments": len(self._receive_queue),
                "receive_buffered_segments": len(self._receive_buffer), "receive_bytes": self._receive_bytes,
                "pending_acks": len(self._acks), "rto_ms": self.rx_rto,
                "failed": self._failed_reason is not None, "failure_reason": self._failed_reason,
                "native_interoperability_verified": False, "stats": dict(self._stats)}
