"""Small projection of a certificate-bound device-sync frame."""
import base64
import unicodedata

from native_frames import parse_wire


def device_metadata(wire, expected_did):
    if not expected_did:
        return {}
    try:
        digest = base64.urlsafe_b64decode(expected_did + '=' * (-len(expected_did) % 4))
        if len(digest) != 32:
            return {}
        fields = {}
        for field in parse_wire(wire, max_bytes=49152, max_fields=256):
            if field.number in {3, 20, 24, 34}:
                if field.number in fields or field.wire_type != 2:
                    return {}
                fields[field.number] = field.value
        if fields.get(3) != digest.hex().upper().encode('ascii'):
            return {}
        result = {}
        for number, name in ((24, 'model'), (20, 'marketName'), (34, 'osVersion')):
            raw = fields.get(number, b'')
            if len(raw) > 256:
                continue
            text = raw.decode('utf-8').strip()
            if not text or len(text) > 128 or any(unicodedata.category(c).startswith('C') for c in text):
                continue
            result[name] = text
        return result
    except (ValueError, UnicodeDecodeError, TypeError):
        return {}
