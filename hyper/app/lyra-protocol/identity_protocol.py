"""Wire encoding recovered from the phone's actual DM client, for owned-device integration."""
import base64
import hashlib
import json
import secrets
import string
import struct
import time
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

API_ORIGIN = "https://idm.api.io.mi.com"
DIRECTORY_URI = "/appgateway/miot/miconnect_server/MiconnectService/dm/lyra/pullDeviceInfo"


def b64(value):
    return base64.b64encode(value).decode("ascii")


def encode_request(signing_uri, payload, security, *, now_seconds=None, random8=None, iv=None, hash_marker=None):
    """Do not log returned session_key, cookies, forms or plaintext device data."""
    minute = int((time.time() if now_seconds is None else now_seconds) // 60)
    nonce = (secrets.token_bytes(8) if random8 is None else random8) + struct.pack(">I", minute)
    if len(nonce) != 12:
        raise ValueError("Nonce prefix must be 8 bytes")
    session_key = hashlib.sha256(base64.b64decode(security, validate=True) + nonce).digest()
    iv = secrets.token_bytes(12) if iv is None else iv
    if len(iv) != 12:
        raise ValueError("AES-GCM IV must be 12 bytes")
    marker = hash_marker or "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
    if len(marker) != 10 or not marker.isalnum() or not marker.isascii():
        raise ValueError("Marker must be 10 ASCII alphanumeric characters")
    plaintext = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    encrypted = b64(iv + AESGCM(session_key).encrypt(iv, plaintext, None))
    signing_text = f"POST&{signing_uri}&data={encrypted}&rc4_hash__={marker}&{b64(session_key)}"
    form = {"_nonce": b64(nonce), "signature": b64(hashlib.sha256(signing_text.encode()).digest()),
            "rc4_hash__": marker, "data": encrypted}
    return form, session_key


def decode_response(body, key):
    raw = base64.b64decode(body)
    if len(raw) < 28:
        raise ValueError("Encrypted response is truncated")
    return AESGCM(key).decrypt(raw[:12], raw[12:], None)


def directory_payload(local_did, limit=100):
    if not isinstance(local_did, str) or not local_did or len(local_did) > 128:
        raise ValueError("Invalid local DID")
    if not 1 <= limit <= 1000:
        raise ValueError("Invalid directory limit")
    return {"bizCode": 1, "did": local_did, "maxNum": limit, "pullType": "DEFAULT"}


def native_device_info(did, device_type, extra):
    """Native DeviceInfo schema; not proof of server admission for NAS type 20."""
    if not isinstance(did, str) or not did:
        raise ValueError("did must be a nonempty string")
    if type(device_type) is not int or not 0 <= device_type <= 0xffffffff:
        raise ValueError("type must be uint32")
    if not isinstance(extra, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in extra.items()):
        raise ValueError("ext must be an object with string values")
    return {"did": did, "type": device_type, "ext": extra}
