"""Original user-payload routing headers for transport data types 4 and 5.

Recovered SendPayloadByLogiConnId @0x995794 and receive lambda @0x99fb94.
Type 4: destination_net_id:u8 || encrypted payload.
Type 5: destination_net_id:u8 || encrypted:u8 || payload.
Payload encryption uses connection_cipher.ConnectionCipher and covers the whole
application payload, including a networking module byte, before routing headers.
These bytes are not MiConnectFrame / LogiConnInnerFrame protobuf messages.
"""
from dataclasses import dataclass

from connection_cipher import MAX_CONNECTION_BYTES


@dataclass(frozen=True, repr=False)
class LogicalPayload:
    destination_id: int
    encrypted: bool
    payload: bytes


def _destination(value):
    if type(value) is not int or not 1 <= value <= 255:
        raise ValueError("Invalid destination logical net ID")


def pack_payload(data_type, destination_id, payload, *, cipher, encrypted=True):
    """Build a transport payload; destination is the peer's local logical ID."""
    _destination(destination_id)
    if data_type not in (4, 5):
        raise ValueError("Unsupported user-payload transport type")
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_CONNECTION_BYTES:
        raise ValueError("Invalid user-payload length")
    if type(encrypted) is not bool or (data_type == 4 and not encrypted):
        raise ValueError("Transport type 4 requires an encrypted payload")
    body = cipher.encrypt(payload) if encrypted else payload
    header = bytes((destination_id,)) if data_type == 4 else bytes((destination_id, int(encrypted)))
    return header + body


def unpack_payload(data_type, wire, *, cipher, expected_destination_id,
                   allow_unencrypted=False):
    """Check local routing, decrypt, and return the original application bytes."""
    _destination(expected_destination_id)
    if data_type not in (4, 5):
        raise ValueError("Unsupported user-payload transport type")
    header_length = 1 if data_type == 4 else 2
    if not isinstance(wire, bytes) or not header_length < len(wire) <= MAX_CONNECTION_BYTES + 30:
        raise ValueError("Invalid user-payload envelope")
    if wire[0] != expected_destination_id:
        raise ValueError("Wrong user-payload logical destination")
    encrypted = True
    if data_type == 5:
        if wire[1] not in (0, 1):
            raise ValueError("Unsupported user-payload flags")
        encrypted = bool(wire[1])
    if not encrypted and not allow_unencrypted:
        raise ValueError("Unencrypted user payload was not negotiated")
    body = wire[header_length:]
    payload = cipher.decrypt(body) if encrypted else body
    return LogicalPayload(wire[0], encrypted, payload)
