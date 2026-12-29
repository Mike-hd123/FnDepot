"""Decode recovered quick-connect SYNC_INFO on physical or logical transport.

This is a single MiConnectFrame/logical SYNC_INFO envelope, not concatenated
frames. Its field8 is an AuthHandshake LogiConnInnerFrame on the fresh-key
branch. A cached branch requires the caller's verified-key resolver, including
credential verification. This module performs no I/O and never grants trust.
"""
from native_frames import parse_wire
from netbus_frames import decode_message


class QuickConnectError(ValueError):
    """Fixed categories only; no private_data, credential or service values."""


# ConnectionUtils::ToStr @0xa2c008 maps 0x10 to "same account";
# ConnectionAuth::AuthType2TrustLevel @0xc1e74c maps AccountPair/AuthType4
# to that same value. Native logs format this number in hexadecimal.
SAME_ACCOUNT_TRUST_LEVEL = 0x10


# Native LogiConnSyncInfoFrame::_InternalSerialize @0xa34f20.
# Field7's wire type is established; its semantics remain unassigned.
SYNC_INFO_SCHEMA = {
    1: ("timeout_ms", 0),
    2: ("trust_level", 0),
    3: ("device_key_index", 0),
    4: ("service_name", 2),
    5: ("uid_feature_wire", 2),
    6: ("encrypted_credential", 2),
    7: ("unknown_7", 0),
    8: ("cached_inner_wire", 2),
    9: ("capacity_wire", 2),
}


def quick_connect_shape(inner, *, allowed_services):
    """Public enums/lengths only; never return credential or UID bytes."""
    sync = _fields(inner['sync_info_wire'], SYNC_INFO_SCHEMA)
    service = sync.get(4, b'').decode('utf-8')
    return {'service': service if service in allowed_services else 'unconfigured',
            'trust_level': sync.get(2, 0), 'device_key_index': sync.get(3, 0),
            'credential_length': len(sync.get(6, b'')),
            'cached_inner_length': len(sync.get(8, b''))}


def _fields(data, schema, max_fields=16):
    values = {}
    for field in parse_wire(data, max_bytes=65531, max_fields=max_fields):
        if field.number not in schema or field.number in values:
            raise QuickConnectError("quick_connect_unknown_or_duplicate_field")
        name, kind = schema[field.number]
        if field.wire_type != kind or (kind == 0 and field.value > 0xffffffff):
            raise QuickConnectError("quick_connect_invalid_field_type")
        values[field.number] = field.value
    return values


def decode_quick_connect(private_data, *, allowed_services=("00150323",),cached_resolver=None):
    """Return (safe outer header, None, optional auth6 inner, metadata).

    The fresh same-account branch requires a plaintext outer
    logical frame, SyncInfo.device_key_index=0, trust_level=0x10, field6 empty,
    field8=auth6. AuthHandshake.key_index identifies this newly generated peer
    key; its nonzero value does not select the cached-auth branch.
    Metadata's opaque UID feature bytes do not prove account ownership.
    A caller must still complete AccountPair before accepting any service.
    Cached metadata instead contains a verified selection returned by the
    caller's resolver. It is private process state and must never be logged.
    """
    try:
        if not isinstance(private_data, bytes) or not 0 < len(private_data) <= 65531:
            raise QuickConnectError("quick_connect_invalid_length")
        frame = decode_message("MiConnectFrame", private_data)
        v0 = frame.get("v0", {})
        entries = v0.get("logical", [])
        if "physical" in v0 or len(entries) != 1:
            raise QuickConnectError("quick_connect_requires_one_logical_stream")
        header = entries[0]
        if header.get("encrypted", False):
            raise QuickConnectError("quick_connect_cached_encryption_unsupported")
        if not 1 <= header.get("local_id", 0) <= 255 or header.get("remote_id", 0) != 0:
            raise QuickConnectError("quick_connect_invalid_logical_address")
        if not 1 <= header.get("logical_connection_id", 0) <= 0xffffffff:
            raise QuickConnectError("quick_connect_invalid_logical_id")
        inner = decode_message("LogiConnInnerFrame", header.get("inner_wire", b""))
        if inner.get("frame_type") != 5 or set(inner) != {"frame_type", "sync_info_wire"}:
            raise QuickConnectError("quick_connect_expected_sync_info")
        sync = _fields(inner["sync_info_wire"], SYNC_INFO_SCHEMA)
        service = sync.get(4, b"").decode("utf-8")
        if not service or service not in frozenset(allowed_services):
            raise QuickConnectError("quick_connect_service_not_configured")
        cached=bool(sync.get(3,0) or sync.get(6,b''))
        if not cached and sync.get(2, 0) != SAME_ACCOUNT_TRUST_LEVEL:
            raise QuickConnectError("quick_connect_requires_same_account")
        if cached:
            if cached_resolver is None:raise QuickConnectError('quick_connect_cached_key_unsupported')
            if not sync.get(3,0) or not sync.get(6,b''):raise QuickConnectError('quick_connect_cached_key_incomplete')
            safe_header={'local_id':header['local_id'],'remote_id':0,
                         'logical_connection_id':header['logical_connection_id'],'encrypted':False}
            try:
                selected=cached_resolver(sync)
            except QuickConnectError as error:
                # 缓存凭据的账号特征对不上时同样回落到完整握手：手机换了账号、
                # 或本机副账号与主账号共用 device-hash 导致缓存混淆时，直接拒绝
                # 会让手机永远连不上。这里只要求重新认证，不授予任何信任。
                if str(error) not in ('cached_verified_key_unavailable',
                                      'cached_account_feature_invalid'):raise
                # Native ResponseIdle @9c1330 -> @9c1684 -> @9c1bc0
                # replies with SYNC_INFO/key_index=0, then awaits normal
                # request/auth6. The encrypted cached request is discarded.
                return safe_header,None,None,{'service_name':service,'reauth_required':True}
            return safe_header,None,None,{'service_name':service,'cached_selection':selected}
        embedded = sync.get(8, b"")
        if not embedded:
            raise QuickConnectError("quick_connect_missing_auth_frame")
        auth = decode_message("LogiConnInnerFrame", embedded)
        if auth.get("frame_type") != 6 or set(auth) != {"frame_type", "auth_handshake"}:
            raise QuickConnectError("quick_connect_expected_fresh_auth6")
        wrapper = auth["auth_handshake"]
        if not wrapper.get("data", b""):
            raise QuickConnectError("quick_connect_empty_auth_payload")
        # UidFeatureInfo has two opaque bytes fields; neither is trusted here.
        uid_feature = _fields(sync.get(5, b""), {1: ("opaque_1", 2), 2: ("opaque_2", 2)}, 2)
        capacity = _fields(sync.get(9, b""), {1: ("support_p2p_tri_errcode", 0)}, 1)
        if capacity.get(1, 0) not in (0, 1):
            raise QuickConnectError("quick_connect_invalid_capacity_boolean")
        safe_header = {"local_id": header["local_id"], "remote_id": 0,
                       "logical_connection_id": header["logical_connection_id"], "encrypted": False}
        metadata = {"timeout_ms": sync.get(1, 0), "trust_level": SAME_ACCOUNT_TRUST_LEVEL,
                    "device_key_index": 0,
                    "peer_key_index": wrapper.get("key_index", 0),
                    "service_name": service, "unknown_7": sync.get(7, 0),
                    "uid_feature_fields": uid_feature,
                    "support_p2p_tri_errcode": bool(capacity.get(1, 0)),
                    "request_deferred": True}
        return safe_header, None, auth, metadata
    except QuickConnectError:
        raise
    except (ValueError, TypeError, KeyError):
        raise QuickConnectError("quick_connect_malformed_frame") from None
