"""Original Lyra AccountPair inner handshake, with the NAS in the server role.

Recovered wire/crypto sources: native-progress/recovered_account_pair.proto and
focus-05c3e407eb/302095e8d2/8fdaa680cc/3a1ec12b0d/83837ad8c9.json.
This module has no network listener and does not implement the Netbus envelope.
Real NAS private keys must be loaded by the NAS process; local tests use fresh
synthetic keys and certificates only. Never log credential frames or auth results.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import secrets
import warnings

from cryptography import x509
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.x509.oid import NameOID

from native_frames import encode_field, parse_wire


SESSION_SALT = bytes.fromhex("329bfc53393655d75ab08398ca9191effaa337f2e0beb573b1f9a3d015576480")
TICKET_SALT = bytes.fromhex("7a83e2dc8e9a9337c78ec135fc399dc3705696e3949e4977ddb2d167feb00811")
MAX_FRAME_BYTES = 128 * 1024
# The public MiJia cert2 acquired through the official lv2Cert response has no
# BasicConstraints. Only this exact DER fingerprint receives that exception;
# it must still have a verified signature path to a caller-selected public root.
PINNED_MIJIA_CERT2_SHA256 = frozenset({
    "a880a6b728b87fee49a4006d5d3e8d7f85bf61d6acea147088712ff8babf7c7e",
})


class HandshakeError(ValueError):
    """A categorical error, deliberately excluding secrets and certificate subjects."""


def uint(number, value):
    return encode_field(number, value, "uint32")


def blob(number, value):
    return encode_field(number, value, "bytes")


def fields(data):
    result = {}
    for item in parse_wire(data, max_bytes=MAX_FRAME_BYTES, max_fields=256):
        result.setdefault(item.number, []).append(item)
    return result


def one(values, number, kind, *, default=None):
    selected = values.get(number, [])
    if not selected:
        if default is not None:
            return default
        raise HandshakeError("missing_field")
    if len(selected) != 1 or selected[0].wire_type != kind:
        raise HandshakeError("ambiguous_or_wrong_wire_type")
    return selected[0].value


def open_account_frame(data, expected_phase, expected_payload):
    top = fields(data)
    if one(top, 1, 0) != 2 or one(top, 2, 0) != 4:
        raise HandshakeError("unsupported_handshake_type")
    if any(top.get(number) for number in (3, 4, 5, 7, 8)):
        raise HandshakeError("conflicting_handshake_oneof")
    account = fields(one(top, 6, 2))
    if one(account, 1, 0) != expected_phase:
        raise HandshakeError("unexpected_phase")
    if any(account.get(number) for number in (2, 3, 4, 5) if number != expected_payload):
        raise HandshakeError("conflicting_account_oneof")
    return fields(one(account, expected_payload, 2))


def wrap_account_frame(phase, number, data):
    return uint(1, 2) + uint(2, 4) + blob(6, uint(1, phase) + blob(number, data))


def public_point(key):
    if isinstance(key, ec.EllipticCurvePrivateKey):
        key = key.public_key()
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def encrypt(key, plaintext):
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, None)


def decrypt(key, ciphertext):
    if not 28 <= len(ciphertext) <= MAX_FRAME_BYTES:
        raise HandshakeError("invalid_ciphertext_length")
    try:
        return AESGCM(key).decrypt(ciphertext[:12], ciphertext[12:], None)
    except InvalidTag as error:
        raise HandshakeError("ciphertext_authentication_failed") from error


def derive_key(secret, salt, client_random, server_random):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt,
                info=client_random + server_random).derive(secret)


def b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def decode_id(value):
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (ValueError, TypeError) as error:
        raise HandshakeError("invalid_identity_encoding") from error
    if len(raw) != 32 or b64url(raw) != value:
        raise HandshakeError("invalid_identity_encoding")
    return raw


@dataclass(frozen=True)
class CertIdentity:
    did: str
    uid_hash: str
    device_type: int
    ability: int


def certificate_identity(cert):
    attributes = _subject(cert).get_attributes_for_oid(NameOID.COMMON_NAME)
    if len(attributes) != 1:
        raise HandshakeError("invalid_certificate_identity")
    parts = attributes[0].value.split(".")
    if len(parts) not in (4, 5) or parts[0] != "lyra":
        raise HandshakeError("invalid_certificate_identity")
    if not parts[3].isascii() or not parts[3].isdecimal():
        raise HandshakeError("invalid_certificate_type")
    ability_text = parts[4] if len(parts) == 5 else "0"
    if not ability_text.isascii() or not ability_text.isdecimal():
        raise HandshakeError("invalid_certificate_ability")
    device_type, ability = int(parts[3]), int(ability_text)
    if not 0 < device_type <= 0xffffffff or not 0 <= ability <= 0xffffffff:
        raise HandshakeError("invalid_certificate_type_or_ability")
    decode_id(parts[1]); decode_id(parts[2])
    return CertIdentity(parts[2], parts[1], device_type, ability)


def _subject(cert):
    # Original Lyra CNs intentionally exceed X.520's customary 64-character
    # limit. Keep unrelated cryptography warnings visible.
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Attribute's length must be.*", category=UserWarning)
        return cert.subject


def _valid_now(cert, moment):
    if hasattr(cert, "not_valid_before_utc"):
        before, after = cert.not_valid_before_utc, cert.not_valid_after_utc
    else:
        # fnOS's distribution cryptography 3.4.x only exposes naive UTC dates.
        before = cert.not_valid_before.replace(tzinfo=timezone.utc)
        after = cert.not_valid_after.replace(tzinfo=timezone.utc)
    if not before <= moment <= after:
        raise HandshakeError("certificate_expired_or_not_yet_valid")


def signature_verifies(cert, issuer):
    """Official chain signatures are ECDSA/SHA256; supports cryptography 3.4.x."""
    if cert.signature_algorithm_oid.dotted_string != "1.2.840.10045.4.3.2":
        return False
    key = issuer.public_key()
    if not isinstance(key, ec.EllipticCurvePublicKey):
        return False
    try:
        key.verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False


def _ca(cert, allowlisted_intermediate_sha256=()):
    try:
        if not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            return False
    except x509.ExtensionNotFound:
        if cert.fingerprint(hashes.SHA256()).hex() not in allowlisted_intermediate_sha256:
            return False
    try:
        return cert.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
    except x509.ExtensionNotFound:
        return True


@dataclass(frozen=True)
class PublicAnchor:
    """The pinned, self-verified Go root; check time and depth on every chain."""
    subject_der: bytes
    key: ec.EllipticCurvePublicKey
    not_valid_before_utc: datetime
    not_valid_after_utc: datetime
    max_path_len: int

    def public_key(self):
        return self.key

    def certifies(self, cert, moment, depth):
        if self.max_path_len >= 0 and depth > self.max_path_len:
            return False
        if cert.issuer.public_bytes() != self.subject_der or not signature_verifies(cert, self):
            return False
        _valid_now(self, moment)
        return True


def public_root():
    # All application launches, including local development, use the same
    # Go-verified trust anchor. Never reparse the original DER in Python.
    # Prefer an injected PENGPAI_PUBLIC_ROOT; otherwise fall back to the
    # bundled global MiJia Root anchor shipped next to this module.
    env = os.environ.get('PENGPAI_PUBLIC_ROOT')
    if env:
        data = json.loads(env)
    else:
        _anchor_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'mijia_trust_anchor.json')
        if not os.path.exists(_anchor_path):
            raise HandshakeError('missing_trusted_root')
        with open(_anchor_path, 'r', encoding='utf-8') as _f:
            data = json.load(_f)
    key = serialization.load_der_public_key(base64.b64decode(data['publicKey'], validate=True))
    if not isinstance(key, ec.EllipticCurvePublicKey):
        raise HandshakeError('invalid_trusted_root')
    return PublicAnchor(base64.b64decode(data['subject'], validate=True), key,
                        datetime.fromtimestamp(data['notBefore'], timezone.utc),
                        datetime.fromtimestamp(data['notAfter'], timezone.utc), data['maxPathLen'])


def verify_chain(leaf, intermediates, trusted_roots, moment,
                 allowlisted_intermediate_sha256=PINNED_MIJIA_CERT2_SHA256):
    """Verify a short exact chain ending at a caller-selected public root."""
    anchors = [item for item in trusted_roots if isinstance(item, PublicAnchor)]
    roots = [item for item in trusted_roots if not isinstance(item, PublicAnchor)]
    candidates = list(intermediates) + roots
    trusted = {item.fingerprint(hashes.SHA256()) for item in roots}
    if not trusted and not anchors:
        raise HandshakeError("missing_trusted_root")

    def walk(cert, seen, ca_below=0):
        _valid_now(cert, moment)
        fingerprint = cert.fingerprint(hashes.SHA256())
        if fingerprint in seen or len(seen) >= 8:
            return False
        if fingerprint in trusted:
            return _ca(cert) and _subject(cert) == cert.issuer and signature_verifies(cert, cert)
        if any(anchor.certifies(cert, moment, ca_below) for anchor in anchors):
            return True
        for issuer in candidates:
            if cert.issuer == _subject(issuer) and _ca(issuer, allowlisted_intermediate_sha256) and signature_verifies(cert, issuer):
                try:
                    limit = issuer.extensions.get_extension_for_class(x509.BasicConstraints).value.path_length
                except x509.ExtensionNotFound:
                    limit = None
                if limit is not None and ca_below > limit:
                    continue
                if walk(issuer, seen | {fingerprint}, ca_below + 1):
                    return True
        return False

    try:
        if leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            raise HandshakeError("leaf_certificate_is_ca")
    except x509.ExtensionNotFound:
        pass
    if not walk(leaf, set()):
        raise HandshakeError("untrusted_certificate_chain")


@dataclass(frozen=True, repr=False)
class AuthResult:
    session_key: bytes
    ticket_key: bytes | None
    peer_identity: CertIdentity
    peer_extension: bytes
    peer_public_key: object = None


class AccountPairServer:
    """One fresh, same-account session, accepting two inner handshake messages.

    `account_id` is the original userId, kept only in the NAS process. Certificate
    DID binding uses the peer cert's DID + that account ID, exactly as the native
    VerifyAccount path. Set expected_peer_did/type from the outer connection when
    available so a phone session cannot be substituted by another account device.
    """

    def __init__(self, private_key, certificate, intermediates, trusted_roots,
                 account_id, *, expected_peer_did=None, expected_peer_type=1,
                 expected_peer_short_id=None,
                 extension=b"", moment=None,
                 allowlisted_intermediate_sha256=PINNED_MIJIA_CERT2_SHA256):
        if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(private_key.curve, ec.SECP256R1):
            raise HandshakeError("own_key_must_be_p256")
        if not isinstance(account_id, str) or not account_id:
            raise HandshakeError("missing_original_account_id")
        if not isinstance(extension, bytes) or len(extension) > 32 * 1024:
            raise HandshakeError("invalid_extension")
        self._moment = moment or datetime.now(timezone.utc)
        self._intermediates = tuple(intermediates)
        self._roots = tuple(trusted_roots)
        self._allowlisted_intermediates = frozenset(allowlisted_intermediate_sha256)
        verify_chain(certificate, self._intermediates, self._roots, self._moment,
                     self._allowlisted_intermediates)
        if public_point(certificate.public_key()) != public_point(private_key):
            raise HandshakeError("own_certificate_key_mismatch")
        own = certificate_identity(certificate)
        if own.device_type != 20:
            raise HandshakeError("own_certificate_must_be_nas")
        if own.ability & 1:
            raise HandshakeError("iot_certificate_proof_not_implemented")
        if not hmac.compare_digest(own.uid_hash, b64url(hashlib.sha256((own.did + account_id).encode()).digest())):
            raise HandshakeError("own_certificate_account_mismatch")
        if expected_peer_did is not None:
            decode_id(expected_peer_did)
        if expected_peer_short_id is not None and (
                not isinstance(expected_peer_short_id, bytes) or len(expected_peer_short_id) != 8
                or any(value not in b"0123456789ABCDEF" for value in expected_peer_short_id)):
            raise HandshakeError("invalid_expected_peer_short_id")
        self._account_id = account_id
        self._private_key = private_key
        self._cert_der = certificate.public_bytes(serialization.Encoding.DER)
        self._expected_peer_did = expected_peer_did
        self._expected_peer_short_id = expected_peer_short_id
        self._expected_peer_type = expected_peer_type
        self._extension = extension
        self.state = "NEW"
        self._unsupported_auth_reported = False
        self._result = None
        self._ephemeral = None
        self._secret = None

    def handle(self, data):
        try:
            if self.state == "NEW":
                # The phone may first try a stored-public-key auth method.
                # This endpoint supports full certificate AccountPair only.
                # Native HandshakeBase sends an alert when a method is absent;
                # the client can then advance its own handshake chain.
                top = fields(data)
                if (one(top, 1, 0) == 4 and one(top, 2, 0) == 5 and
                        set(top) == {1, 2, 7} and not self._unsupported_auth_reported):
                    one(top, 7, 2)
                    self._unsupported_auth_reported = True
                    return (uint(1, 4) + uint(2, 1) +
                            blob(3, uint(1, 2) + blob(2, b'unsupported auth; certificate AccountPair required')))
                return self._client_notify(data)
            if self.state == "WAIT_CLIENT_FINISHED":
                return self._client_finished(data)
            raise HandshakeError("unexpected_session_state")
        except (HandshakeError, InvalidSignature, ValueError, TypeError) as error:
            self.state = "FAILED"
            self._secret = None
            self._ephemeral = None
            self._result = None
            if isinstance(error, HandshakeError):
                raise
            raise HandshakeError("invalid_handshake_material") from error

    def _client_notify(self, data):
        message = open_account_frame(data, 1, 2)
        supported = fields(one(message, 1, 2))
        if one(supported, 1, 0, default=0) != 1:
            raise HandshakeError("unsupported_version")
        self._client_random = one(supported, 2, 2)
        if len(self._client_random) != 32:
            raise HandshakeError("invalid_random_length")
        if one(supported, 3, 0, default=0) & 0x10 == 0 or one(supported, 4, 0, default=0) & 8 == 0:
            raise HandshakeError("unsupported_protocol_or_cipher")
        public_keys = []
        for candidate in supported.get(5, []):
            if candidate.wire_type != 2:
                raise HandshakeError("invalid_public_key_wire_type")
            public_key = fields(candidate.value)
            if one(public_key, 1, 0, default=0) == 1:
                public_keys.append(one(public_key, 2, 2))
        if len(public_keys) != 1 or len(public_keys[0]) != 65 or public_keys[0][0] != 4:
            raise HandshakeError("missing_or_ambiguous_p256_public_key")
        self._client_public = public_keys[0]
        peer_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), self._client_public)
        self._ephemeral = ec.generate_private_key(ec.SECP256R1())
        self._server_public = public_point(self._ephemeral)
        self._server_random = secrets.token_bytes(32)
        self._secret = self._ephemeral.exchange(ec.ECDH(), peer_key)
        capacity = fields(one(message, 2, 2, default=b""))
        ext = fields(one(message, 3, 2, default=b""))
        self._peer_ticket_capability = bool(one(capacity, 1, 0, default=0))
        self._peer_ticket_request = bool(one(ext, 1, 0, default=0))
        signature = self._private_key.sign(self._server_public + self._client_public, ec.ECDSA(hashes.SHA256()))
        credentials = blob(1, self._cert_der) + blob(2, signature)
        selected = (uint(1, 1) + blob(2, self._server_random) + uint(3, 0x10) + uint(4, 8)
                    + blob(5, uint(1, 1) + blob(2, self._server_public)))
        response = (blob(1, selected) + blob(2, encrypt(self._secret, credentials))
                    + blob(3, uint(1, 1)) + blob(4, uint(1, 1)))
        self.state = "WAIT_CLIENT_FINISHED"
        return wrap_account_frame(2, 3, response)

    def _client_finished(self, data):
        message = open_account_frame(data, 3, 4)
        credentials = fields(decrypt(self._secret, one(message, 1, 2)))
        certificate = x509.load_der_x509_certificate(one(credentials, 1, 2))
        verify_chain(certificate, self._intermediates, self._roots, self._moment,
                     self._allowlisted_intermediates)
        identity = certificate_identity(certificate)
        if identity.ability & 1:
            raise HandshakeError("iot_certificate_proof_not_implemented")
        if self._expected_peer_type is not None and identity.device_type != self._expected_peer_type:
            raise HandshakeError("peer_device_type_mismatch")
        if self._expected_peer_did is not None and not hmac.compare_digest(identity.did, self._expected_peer_did):
            raise HandshakeError("peer_device_id_mismatch")
        if self._expected_peer_short_id is not None:
            short_id = decode_id(identity.did)[:4].hex().upper().encode("ascii")
            if not hmac.compare_digest(short_id, self._expected_peer_short_id):
                raise HandshakeError("peer_short_device_id_mismatch")
        expected_uid = b64url(hashlib.sha256((identity.did + self._account_id).encode()).digest())
        if not hmac.compare_digest(identity.uid_hash, expected_uid):
            raise HandshakeError("peer_not_same_account")
        peer_key = certificate.public_key()
        if not isinstance(peer_key, ec.EllipticCurvePublicKey) or not isinstance(peer_key.curve, ec.SECP256R1):
            raise HandshakeError("peer_signing_key_must_be_p256")
        try:
            peer_key.verify(one(credentials, 2, 2), self._client_public + self._server_public,
                            ec.ECDSA(hashes.SHA256()))
        except InvalidSignature as error:
            raise HandshakeError("peer_signature_invalid") from error
        session_key = derive_key(self._secret, SESSION_SALT, self._client_random, self._server_random)
        ticket_key = (derive_key(self._secret, TICKET_SALT, self._client_random, self._server_random)
                      if self._peer_ticket_capability else None)
        encrypted_extension = one(message, 2, 2, default=b"")
        extension = decrypt(session_key, encrypted_extension) if encrypted_extension else b""
        proof = encrypt(session_key, self._secret + self._server_public)
        response = blob(1, proof)
        if self._extension:
            response += blob(2, encrypt(session_key, self._extension))
        self._result = AuthResult(session_key, ticket_key, identity, extension, peer_key)
        self._secret = None
        self._ephemeral = None
        self.state = "COMPLETE"
        return wrap_account_frame(4, 5, response)

    @property
    def result(self):
        if self.state != "COMPLETE" or self._result is None:
            raise HandshakeError("handshake_not_complete")
        return self._result
