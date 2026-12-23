"""Recovered SDK data socket framing, above MPT/KCP and below NPacket.

The caller supplies an already authenticated Channel's actual server channel ID
and its distinct 32-byte trans_key. This module opens no sockets and does not
parse RPC, access phone data, or establish account trust.

Source: com.milink.service libmicontinuity_sdk.so d22a5441...dbd28.
CLIENT_INFO / SERVER_INFO: 0x143680 / 0x152fd4, TLV: 0x15b92c.
SocketPacket encoding: 0x14a208; GCM: 0x145a30 / 0x156b70.
Feed these wire bytes directly to KCP; do not add another mesh header.
"""
from dataclasses import dataclass
import secrets
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


TLV_HEADER = struct.Struct(">HHI")
MAX_PACKET_BYTES = 65535
MAX_PLAINTEXT_BYTES = MAX_PACKET_BYTES - 32
ENCRYPTED_HEADER = b"\x81\x04"


class DataSocketError(ValueError):
    """Categorical failures, without plaintext, ciphertext or key material."""


def _integer(value, maximum, category):
    if type(value) is not int or not 0 <= value <= maximum:
        raise DataSocketError(category)
    return value


def _channel_id(value):
    return _integer(value, 0x7fffffff, "invalid_channel_id")


def _key(value):
    if not isinstance(value, bytes) or len(value) != 32:
        raise DataSocketError("trans_key_must_be_32_bytes")
    return value


def _tlv(node_type, tag, payload):
    return TLV_HEADER.pack(node_type, tag, len(payload)) + payload


def _read_tlv(data, offset=0):
    if len(data) - offset < TLV_HEADER.size:
        raise DataSocketError("truncated_tlv_header")
    node_type, tag, size = TLV_HEADER.unpack_from(data, offset)
    start = offset + TLV_HEADER.size
    end = start + size
    if end > len(data):
        raise DataSocketError("truncated_tlv_payload")
    return node_type, tag, data[start:end], end


def _negotiation(kind, values):
    children = b"".join(_tlv(3, tag, struct.pack(">I", value))
                        for tag, value in enumerate(values))
    group = _tlv(0x100, kind, children)
    return _tlv(0x101, 0xffff, struct.pack(">H", kind) + group)


@dataclass(frozen=True)
class Negotiation:
    kind: int
    channel_id: int
    mtu: int
    version: int | None = None


def encode_client_info(server_channel_id, *, version=1, mtu=0xff00):
    """Original phone's first KCP application message, before encryption."""
    _channel_id(server_channel_id)
    _integer(mtu, 0xffff, "invalid_mtu")
    if version != 1 or type(version) is not int:
        raise DataSocketError("unsupported_negotiation_version")
    return _negotiation(0, (server_channel_id, version, mtu))


def encode_server_info(server_channel_id, *, mtu=0):
    """MTU zero selects the observed branch without fragment support."""
    _channel_id(server_channel_id)
    _integer(mtu, 0xff00, "invalid_mtu")
    return _negotiation(4, (server_channel_id, mtu))


def decode_negotiation(data):
    if not isinstance(data, bytes) or len(data) > MAX_PACKET_BYTES:
        raise DataSocketError("invalid_negotiation_bytes")
    node_type, tag, payload, end = _read_tlv(data)
    if (node_type, tag) != (0x101, 0xffff) or end != len(data) or len(payload) < 2:
        raise DataSocketError("invalid_negotiation_root")
    kind = struct.unpack_from(">H", payload)[0]
    if kind not in (0, 4):
        raise DataSocketError("unsupported_negotiation_kind")
    group_type, group_tag, children, group_end = _read_tlv(payload, 2)
    if (group_type, group_tag) != (0x100, kind) or group_end != len(payload):
        raise DataSocketError("invalid_negotiation_group")
    count = 3 if kind == 0 else 2
    values = {}
    offset = 0
    while offset < len(children):
        child_type, child_tag, value, offset = _read_tlv(children, offset)
        if child_type != 3 or child_tag >= count or child_tag in values or len(value) != 4:
            raise DataSocketError("invalid_negotiation_field")
        values[child_tag] = struct.unpack(">I", value)[0]
    if set(values) != set(range(count)):
        raise DataSocketError("missing_negotiation_field")
    _channel_id(values[0])
    if kind == 0:
        if values[1] != 1:
            raise DataSocketError("unsupported_negotiation_version")
        _integer(values[2], 0xffff, "invalid_mtu")
        return Negotiation(kind, values[0], values[2], values[1])
    _integer(values[1], 0xffff, "invalid_mtu")
    return Negotiation(kind, values[0], values[1])


def encrypt_packet(trans_key, plaintext, *, nonce=None):
    _key(trans_key)
    if not isinstance(plaintext, bytes) or not 0 < len(plaintext) <= MAX_PLAINTEXT_BYTES:
        raise DataSocketError("invalid_data_packet_length")
    if nonce is None:
        nonce = secrets.token_bytes(12)
    if not isinstance(nonce, bytes) or len(nonce) != 12:
        raise DataSocketError("nonce_must_be_12_bytes")
    total = len(plaintext) + 32
    return ENCRYPTED_HEADER + struct.pack(">H", total) + nonce + AESGCM(trans_key).encrypt(nonce, plaintext, None)


def decrypt_packet(trans_key, wire):
    _key(trans_key)
    if not isinstance(wire, bytes) or not 32 < len(wire) <= MAX_PACKET_BYTES:
        raise DataSocketError("invalid_encrypted_packet_length")
    if wire[:2] != ENCRYPTED_HEADER or struct.unpack_from(">H", wire, 2)[0] != len(wire):
        raise DataSocketError("invalid_encrypted_packet_header")
    try:
        return AESGCM(trans_key).decrypt(wire[4:16], wire[16:], None)
    except InvalidTag as error:
        raise DataSocketError("data_packet_authentication_failed") from error


@dataclass(frozen=True)
class ReceiveResult:
    outbound: tuple[bytes, ...] = ()
    packets: tuple[bytes, ...] = ()


class DataSocketServer:
    """One Channel's bootstrap and encrypted stream, independent of KCP/socket I/O.

    Returned packets are complete decrypted SDK NPacket frames. They still need
    their own TLV/message parser before application JSON can be handled.
    """

    def __init__(self, server_channel_id, trans_key, *, mtu=0, user_security_key=b""):
        self.server_channel_id = _channel_id(server_channel_id)
        self._trans_key = _key(trans_key)
        self.mtu = _integer(mtu, 0xff00, "invalid_mtu")
        if not isinstance(user_security_key, bytes):
            raise TypeError("Expected opaque user security key bytes")
        # Retained for the owner of higher-level Channel features. The recovered
        # CLIENT_INFO/SERVER_INFO format contains no field for this separate key.
        self.user_security_key = user_security_key
        self.client_mtu = None
        self.state = "WAIT_CLIENT_INFO"
        self._buffer = bytearray()

    def feed(self, data):
        if self.state == "FAILED":
            raise DataSocketError("data_socket_failed")
        if not isinstance(data, bytes):
            raise TypeError("Expected KCP payload bytes")
        if len(self._buffer) + len(data) > 4 * MAX_PACKET_BYTES:
            self.state = "FAILED"
            self._buffer.clear()
            raise DataSocketError("data_socket_buffer_limit")
        self._buffer.extend(data)
        outbound, packets = [], []
        try:
            while self._buffer:
                if self.state == "WAIT_CLIENT_INFO":
                    if len(self._buffer) < 8:
                        break
                    node_type, tag, size = TLV_HEADER.unpack_from(self._buffer)
                    if (node_type, tag) != (0x101, 0xffff) or size > MAX_PACKET_BYTES - 8:
                        raise DataSocketError("invalid_bootstrap_header")
                    total = size + 8
                else:
                    if len(self._buffer) < 4:
                        break
                    if self._buffer[:2] != ENCRYPTED_HEADER:
                        raise DataSocketError("expected_encrypted_data_packet")
                    total = struct.unpack_from(">H", self._buffer, 2)[0]
                    if total <= 32:
                        raise DataSocketError("invalid_encrypted_packet_length")
                if len(self._buffer) < total:
                    break
                wire = bytes(self._buffer[:total])
                del self._buffer[:total]
                if self.state == "WAIT_CLIENT_INFO":
                    info = decode_negotiation(wire)
                    if info.kind != 0 or info.channel_id != self.server_channel_id:
                        raise DataSocketError("unexpected_client_channel")
                    self.client_mtu = info.mtu
                    outbound.append(encode_server_info(self.server_channel_id, mtu=self.mtu))
                    self.state = "ESTABLISHED"
                else:
                    packets.append(decrypt_packet(self._trans_key, wire))
        except DataSocketError:
            self.state = "FAILED"
            self._buffer.clear()
            raise
        return ReceiveResult(tuple(outbound), tuple(packets))

    def send(self, packet):
        if self.state != "ESTABLISHED":
            raise DataSocketError("data_socket_not_established")
        return encrypt_packet(self._trans_key, packet)
