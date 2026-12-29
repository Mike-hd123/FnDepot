"""Offline Lyra mDNS AppData codec recovered from the phone's native producer.

No sockets, private keys, account-file reads or advertisements. Callers supply
their own validated device digest and SHA256(original Xiaomi UID) digest.
See native-progress/mdns_advertising_contract.md for source addresses and limits.
"""
from dataclasses import dataclass
import struct

SERVICE_TYPE = "_lyra-mdns._udp.local."
SRV_PORT = 5353
NETWORKING_SERVICE_ID = 0x041F0323
NETWORKING_BITMAP = 0x20
NETWORKING_TYPE = 0x23
MAX_APP_DATA = 1024
# Raw ConnectionMediumType bits and their native compact mDNS positions.
_CONNECTION_BITS = ((0x2, 0x01), (0x20, 0x02), (0x80, 0x04),
                    (0x1, 0x08), (0x1000, 0x10), (0x40000, 0x20))
_MAIN_LAN_LINK_TYPES = frozenset((0x40, 0x80, 0x100, 0x200, 0x2000,
                                 0x4000, 0x8000, 0x100000))


def _uint(value, bits, name):
    if type(value) is not int or not 0 <= value < 1 << bits:
        raise ValueError(name + " outside unsigned range")
    return value


def _digest(value, name):
    if not isinstance(value, bytes) or len(value) != 32:
        raise ValueError(name + " must be the actual 32-byte digest")
    return value


def instance_name(device_digest):
    return _digest(device_digest, "device_digest")[:4].hex().upper()


def host_name(device_digest):
    return instance_name(device_digest) + ".local."


def translate_connection_medium(connection_medium_types):
    """Compact native ConnectionMediumType bits, not interface/link types.

    In particular WIFI_LAN is 0x80 here. A real WIFI_LAN_1 link is 0x100;
    normalize that separately with connection_medium_from_link_medium().
    Unlike the native producer, reject unsupported bits instead of losing them.
    """
    _uint(connection_medium_types, 32, "connection_medium_types")
    supported = sum(raw for raw, _ in _CONNECTION_BITS)
    if connection_medium_types & ~supported:
        raise ValueError("Unsupported connection type; normalize interface/link media first")
    return sum(wire for raw, wire in _CONNECTION_BITS if connection_medium_types & raw)


def connection_medium_from_link_medium(link_medium):
    """Normalize one actual link medium using native MediumType.getMainMediumType.

    LAN interfaces (primary/secondary Wi-Fi, Ethernet and the other source-listed
    LAN interfaces) use generic WIFI_LAN connection capability 0x80 -> wire0x04.
    This does not replace TXT MediumType, which retains the actual link type.
    """
    _uint(link_medium, 32, "link_medium")
    if not link_medium or link_medium & (link_medium - 1):
        raise ValueError("Expected one actual link medium")
    connection_type = 0x80 if link_medium in _MAIN_LAN_LINK_TYPES else link_medium
    return translate_connection_medium(connection_type)


def wifi_capability_flags(*, enabled, connected):
    """Native head capability bits 0/1 from actual primary-Wi-Fi state only."""
    if type(enabled) is not bool or type(connected) is not bool:
        raise ValueError("Expected actual boolean Wi-Fi states")
    return int(enabled) | (int(connected) << 1)


def tlv(kind, value):
    _uint(kind, 8, "TLV type")
    if not isinstance(value, bytes) or len(value) > 255:
        raise ValueError("TLV value must contain at most 255 bytes")
    return bytes((kind, len(value))) + value


def common(device_digest, account_digest, *, device_type=20, flags=0,
           group_id=0, no_group_id=0, short_id=None):
    """Common 7-byte header plus optional account/group identifiers.

    Account/group presence bits are owned by this encoder. Other flags must
    describe the caller's actual configuration; no phone capabilities are copied.
    Native GenerateAccount omits a zero identifier, including account hash 0000.

    short_id overrides the advertised 4-byte device label. A second Xiaomi
    account on the same physical device shares the device digest, so the
    default label would collide with the primary account's instance and the
    phone's mDNS cache would keep only one of them. Callers pass a distinct
    label matching their own instance name to keep both visible.
    """
    device_digest = _digest(device_digest, "device_digest")
    account_digest = _digest(account_digest, "account_digest")
    _uint(device_type, 8, "device_type")
    _uint(flags, 16, "flags")
    if flags & 7:
        raise ValueError("Account presence bits are encoder-owned")
    _uint(group_id, 16, "group_id")
    _uint(no_group_id, 24, "no_group_id")
    if short_id is not None:
        if not isinstance(short_id, bytes) or len(short_id) != 4:
            raise ValueError("short_id must be exactly 4 bytes")
        device_label = short_id
    else:
        device_label = device_digest[:4]
    suffix = bytearray()
    account_id = int.from_bytes(account_digest[:2], "big")
    for bit, value, length in ((1, account_id, 2), (2, group_id, 2), (4, no_group_id, 3)):
        if value:
            flags |= bit
            suffix.extend(value.to_bytes(length, "big"))
    return struct.pack(">HB", flags, device_type) + device_label + bytes(suffix)


def head_extension(*, advertisement_index=0, capability_flags=0,
                   connection_medium=None, compatibility_flags=3):
    """Encode native type 0; connection_medium is the already translated byte.

    Defaults claim none of the optional Wi-Fi/Bluetooth capabilities. Native
    compatibility flags are 3 without LE-socket support, 7 when it is enabled.
    """
    _uint(advertisement_index, 8, "advertisement_index")
    _uint(capability_flags, 8, "capability_flags")
    if compatibility_flags not in (3, 7):
        raise ValueError("Unrecovered compatibility flags")
    value = bytearray((0x18 | (connection_medium is not None),))
    if connection_medium is not None:
        value.append(_uint(connection_medium, 8, "connection_medium"))
    value.extend((capability_flags, advertisement_index, compatibility_flags))
    return tlv(0, bytes(value))


def connect_info(kcp_port):
    _uint(kcp_port, 16, "kcp_port")
    if not kcp_port:
        raise ValueError("KCP endpoint must be listening on a nonzero port")
    return tlv(10, b"\x01" + struct.pack(">H", kcp_port))


def networking_app_data(device_digest, account_digest, *, kcp_port,
                        state_version, device_type=20, flags=0,
                        advertisement_index=0, capability_flags=0,
                        connection_medium=None, compatibility_flags=3,
                        device_short_id=None):
    """One owned networking service: common/account, head, connect, bitmap, data.

    state_version is the actual local networking state version. Native mDNS
    classifies the first service TLV as normal data and a second occurrence as
    extended data. Emit the empty normal placeholder before the LE16 extended
    version. Common/account identifiers and the KCP port remain big-endian.
    """
    _uint(state_version, 16, "state_version")
    output = common(device_digest, account_digest, device_type=device_type, flags=flags,
                    short_id=device_short_id)
    output += head_extension(advertisement_index=advertisement_index,
                             capability_flags=capability_flags,
                             connection_medium=connection_medium,
                             compatibility_flags=compatibility_flags)
    output += connect_info(kcp_port)
    output += tlv(1, bytes((NETWORKING_BITMAP,)))
    # NetworkingWorker passes empty normal data and the version as extended
    # data. GenerateServiceData emits both occurrences, even with normal len0.
    output += tlv(NETWORKING_TYPE, b"")
    output += tlv(NETWORKING_TYPE, struct.pack("<H", state_version))
    return output


@dataclass(frozen=True)
class Advertisement:
    flags: int
    device_type: int
    device_short_id: bytes
    account_id: int | None
    group_id: int | None
    no_group_id: int | None
    fields: tuple[tuple[int, bytes], ...]


def parse_app_data(data):
    """Bounded structural decoder preserving unknown/duplicate ordered TLVs."""
    if not isinstance(data, bytes) or not 7 <= len(data) <= MAX_APP_DATA:
        raise ValueError("AppData size outside native bounds")
    flags, device_type = struct.unpack_from(">HB", data)
    offset = 7
    identifiers = []
    for bit, length in ((1, 2), (2, 2), (4, 3)):
        value = None
        if flags & bit:
            if offset + length > len(data):
                raise ValueError("Truncated account/group identifier")
            value = int.from_bytes(data[offset:offset + length], "big")
            offset += length
        identifiers.append(value)
    fields = []
    while offset < len(data):
        if offset + 2 > len(data):
            raise ValueError("Truncated TLV header")
        kind, size = data[offset:offset + 2]
        offset += 2
        if offset + size > len(data):
            raise ValueError("Truncated TLV value")
        fields.append((kind, data[offset:offset + size]))
        offset += size
    return Advertisement(flags, device_type, data[3:7], *identifiers, tuple(fields))
