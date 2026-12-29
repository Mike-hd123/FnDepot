"""One original DFS Channel's ephemeral UDP/KCP data listener.

Construct only after the owning control Channel authenticates the phone and
accepts its PeerPort request. No mesh header is added here. Events are fixed
categories and never contain exception text, wire bytes, keys or RPC data.
The caller drives poll() with monotonic unsigned millisecond timestamps.
"""
from collections import deque
import ipaddress
import socket

from channel_data_socket import DataSocketError, DataSocketServer
from kcp_wire import CONV, PUSH, KcpError, KcpSession, decode_segments, timediff, u32
from diagnostic_fault import fault_detail
import runtime_paths


class DfsDataEndpoint:
    BOOTSTRAP_TIMEOUT_MS = 15000
    IDLE_TIMEOUT_MS = 90000
    MAX_DATAGRAM_BYTES = 65507
    MAX_DATAGRAMS_PER_POLL = 64
    MAX_MESSAGES_PER_POLL = 64
    MAX_PACKETS_PER_POLL = 64
    MAX_QUEUED_PACKETS = 256
    MAX_HANDLER_REPLIES = 8
    MAX_HANDLER_REPLY_BYTES = 128 * 1024
    MAX_QUEUED_DATAGRAMS = 256
    MAX_QUEUED_BYTES = 256 * 1024

    def __init__(self, host, peer_ip, server_channel_id, trans_key, packet_handler,
                 user_security_key=b"", *, owner_alive=None, port=0, port_count=1, proxy_ip=None):
        local_ip = ipaddress.ip_address(host)
        remote_ip = ipaddress.ip_address(peer_ip)
        proxy_ip = ipaddress.ip_address(proxy_ip) if proxy_ip else None
        if local_ip.version != remote_ip.version:
            raise ValueError("Data endpoint address families must match")
        if not callable(packet_handler):
            raise TypeError("Data endpoint packet handler must be callable")
        if owner_alive is not None and not callable(owner_alive):
            raise TypeError("Data endpoint owner check must be callable")
        data_codec = DataSocketServer(server_channel_id, trans_key, mtu=0,
                                      user_security_key=user_security_key)
        transport = KcpSession(
            conv=CONV, mtu=1400, send_window=32, receive_window=128,
            max_message_bytes=65535, max_pending_bytes=self.MAX_QUEUED_BYTES,
            max_receive_bytes=self.MAX_QUEUED_BYTES, max_pending_segments=256,
            max_fragments=64, max_segments_per_datagram=64,
            max_datagram_bytes=self.MAX_DATAGRAM_BYTES,
        )
        family = socket.AF_INET if local_ip.version == 4 else socket.AF_INET6
        udp = None
        candidates = range(port, port + port_count) if port else (0,)
        for candidate in candidates:
            sock = socket.socket(family, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.MAX_QUEUED_BYTES)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, self.MAX_QUEUED_BYTES)
                sock.bind((str(local_ip), candidate))
                sock.setblocking(False)
                udp = sock
                break
            except OSError:
                sock.close()
        if udp is None:
            if not port:
                raise OSError("Unable to bind DFS data endpoint")
            # 端口段全被占用时退回临时端口，避免整个 DFS 通道失败。
            udp = socket.socket(family, socket.SOCK_DGRAM)
            try:
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.MAX_QUEUED_BYTES)
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, self.MAX_QUEUED_BYTES)
                udp.bind((str(local_ip), 0))
                udp.setblocking(False)
            except BaseException:
                udp.close()
                raise
        self.socket = udp
        self.port = udp.getsockname()[1]
        self.closed = False
        self.failure = None
        self._peer_ip = remote_ip
        self._proxy_ip = proxy_ip
        self._peer_address = None
        self._codec = data_codec
        self._kcp = transport
        self._packet_handler = packet_handler
        self.poll_replies = None
        self.on_close = None
        self._owner_alive = owner_alive
        self._started_at = None
        self._last_poll = None
        self._last_activity = None
        self._wire_queue = deque()
        self._wire_bytes = 0
        self._packet_queue = deque()
        self._packet_bytes = 0

    @property
    def state(self):
        if self.closed:
            return "CLOSED"
        if self._peer_address is None:
            return "WAIT_PEER"
        return self._codec.state

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.on_close:
            self.on_close()
        self.poll_replies = self.on_close = None
        self.socket.close()
        self._wire_queue.clear()
        self._wire_bytes = 0
        self._packet_queue.clear()
        self._packet_bytes = 0
        self._peer_address = None
        # Release references to the transfer key and handler closure (which may
        # own in-memory SMB credentials). No claim of Python memory erasure.
        self._codec = None
        self._kcp = None
        self._packet_handler = None
        self._owner_alive = None

    def _stop(self, events, category):
        events.append(category)
        self.close()

    def _queue_datagrams(self, datagrams, events):
        count = len(datagrams)
        total = sum(len(data) for data in datagrams)
        if (len(self._wire_queue) + count > self.MAX_QUEUED_DATAGRAMS or
                self._wire_bytes + total > self.MAX_QUEUED_BYTES):
            self._stop(events, "data_send_queue_limit")
            return
        self._wire_queue.extend(datagrams)
        self._wire_bytes += total

    def _flush(self, events):
        while self._wire_queue and not self.closed:
            data = self._wire_queue[0]
            try:
                sent = self.socket.sendto(data, self._peer_address)
            except BlockingIOError:
                break
            except OSError as error:
                self.failure = fault_detail(error)
                self._stop(events, "data_udp_send_error")
                break
            if sent != len(data):
                self._stop(events, "data_udp_send_error")
                break
            self._wire_queue.popleft()
            self._wire_bytes -= sent

    def _handle_packet(self, packet, events):
        try:
            replies = self._packet_handler(packet)
        except Exception as error:
            self.failure = fault_detail(error)
            # 事件通道不带 detail，排障靠这份日志
            try:
                import os as _os, time as _time, traceback as _tb
                path = str(runtime_paths.log_file('MH_DFS_ERROR_LOG', 'mh-dfs-error.log'))
                with open(path, 'a', encoding='utf-8') as f:
                    f.write('%s %s: %s\n%s\n' % (_time.strftime('%F %T'),
                            type(error).__name__, error, _tb.format_exc(limit=6)))
            except OSError:
                pass
            self._stop(events, "data_packet_handler_error")
            return
        self._send_replies(replies, events)

    def _send_replies(self, replies, events):
        if not isinstance(replies, (list, tuple)) or len(replies) > self.MAX_HANDLER_REPLIES:
            self._stop(events, "data_packet_reply_limit")
            return
        if (any(not isinstance(reply, bytes) for reply in replies) or
                sum(len(reply) for reply in replies) > self.MAX_HANDLER_REPLY_BYTES):
            self._stop(events, "data_packet_reply_limit")
            return
        try:
            encoded = [self._codec.send(reply) for reply in replies]
            for wire in encoded:
                self._kcp.send(wire)
        except (KcpError, DataSocketError) as error:
            self.failure = fault_detail(error)
            self._stop(events, "data_packet_reply_limit")
            return
        events.append("data_application_packet_processed")

    def _drain_messages(self, events, remaining):
        consumed = 0
        for _ in range(remaining):
            message = self._kcp.recv()
            if message is None:
                break
            consumed += 1
            previous = self._codec.state
            result = self._codec.feed(message)
            for wire in result.outbound:
                self._kcp.send(wire)
            if previous != self._codec.state:
                events.append("data_socket_negotiated")
            total = sum(len(packet) for packet in result.packets)
            if (len(self._packet_queue) + len(result.packets) > self.MAX_QUEUED_PACKETS or
                    self._packet_bytes + total > self.MAX_QUEUED_BYTES):
                self._stop(events, "data_receive_queue_limit")
                return consumed
            self._packet_queue.extend(result.packets)
            self._packet_bytes += total
        return consumed

    def _drain_packets(self, events):
        for _ in range(self.MAX_PACKETS_PER_POLL):
            if not self._packet_queue:
                break
            packet = self._packet_queue.popleft()
            self._packet_bytes -= len(packet)
            self._handle_packet(packet, events)
            if self.closed:
                break

    def poll(self, now_ms):
        """Process bounded available I/O and return unique safe event categories.

        No blocking waits or logging occur. An empty list means no new event.
        Retransmissions/ACKs continue even when no incoming UDP datagram exists.
        """
        if self.closed:
            return []
        if type(now_ms) is not int or now_ms < 0:
            raise ValueError("Expected nonnegative monotonic milliseconds")
        now = u32(now_ms)
        events = []
        messages_remaining = self.MAX_MESSAGES_PER_POLL
        if self._started_at is None:
            self._started_at = self._last_activity = now
        elif self._last_poll is not None and timediff(now, self._last_poll) < 0:
            self._stop(events, "data_clock_error")
            return events
        self._last_poll = now
        owned = self._owner_alive is not None
        if owned and not self._owner_alive():
            self._stop(events, "data_owner_closed")
            return events
        if (self._codec.state != "ESTABLISHED" and
                timediff(now, self._started_at) >= self.BOOTSTRAP_TIMEOUT_MS):
            self._stop(events, "data_bootstrap_timeout")
            return events
        # SMB bulk data uses another socket. A negotiated metadata endpoint
        # must survive quiet periods while its authenticated parent channel is
        # alive, so it can answer the phone's final filesystem queries. The
        # parent releases this endpoint on disconnect or heartbeat expiry.
        if not owned and timediff(now, self._last_activity) >= self.IDLE_TIMEOUT_MS:
            self._stop(events, "data_idle_timeout")
            return events
        if self._peer_address is not None:
            self._flush(events)
        if self.closed:
            return list(dict.fromkeys(events))
        for _ in range(self.MAX_DATAGRAMS_PER_POLL):
            try:
                data, address = self.socket.recvfrom(self.MAX_DATAGRAM_BYTES + 1)
            except BlockingIOError:
                break
            except OSError as error:
                self.failure = fault_detail(error)
                self._stop(events, "data_udp_receive_error")
                break
            try:
                remote_ip = ipaddress.ip_address(address[0])
            except ValueError:
                events.append("data_peer_ip_rejected")
                continue
            if remote_ip != self._peer_ip and remote_ip != self._proxy_ip:
                events.append("data_peer_ip_rejected")
                continue
            if self._peer_address is not None and address != self._peer_address:
                events.append("data_peer_endpoint_rejected")
                continue
            if self._peer_address is None:
                try:
                    segments = decode_segments(data, conv=CONV,
                        max_datagram_bytes=self.MAX_DATAGRAM_BYTES, max_segments=64)
                    if len(data) < 25 or segments[0].cmd != PUSH or segments[0].sn != 0:
                        events.append("data_first_packet_rejected")
                        continue
                    self._kcp.input(data, now)
                except KcpError:
                    events.append("data_first_packet_rejected")
                    continue
                self._peer_address = address
                events.append("data_peer_started")
            else:
                try:
                    self._kcp.input(data, now)
                except KcpError as error:
                    self.failure = fault_detail(error)
                    self._stop(events, "data_protocol_error")
                    break
            self._last_activity = now
            try:
                messages_remaining -= self._drain_messages(events, messages_remaining)
            except (KcpError, DataSocketError) as error:
                self.failure = fault_detail(error)
                self._stop(events, "data_protocol_error")
            if self.closed:
                break
        if not self.closed and self._peer_address is not None:
            try:
                self._drain_messages(events, messages_remaining)
                if not self.closed:
                    self._drain_packets(events)
                if not self.closed and self.poll_replies and self._codec.state == 'ESTABLISHED':
                    replies = self.poll_replies()
                    if replies:
                        self._send_replies(replies, events)
                if not self.closed:
                    self._queue_datagrams(self._kcp.update(now), events)
                    if not self.closed:
                        self._flush(events)
            except (KcpError, DataSocketError) as error:
                self.failure = fault_detail(error)
                self._stop(events, "data_protocol_error")
        return list(dict.fromkeys(events))
