"""Native same-account group proof using this NAS's issued certificate and key.

Recovered BuildCertCred @0xd094bc and GetExchangeGroupInfo @0xbe8fac.
The peer verifies the certificate, the nonce signature, and its account binding.
Call only after the connection's AccountPair verification has completed.
"""
import secrets
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from account_pair_server import certificate_identity, public_point
from native_frames import encode_field


def make_account_group(private_key, certificate):
    if (not isinstance(private_key, ec.EllipticCurvePrivateKey) or
            not isinstance(private_key.curve, ec.SECP256R1)):
        raise ValueError('Group proof requires a P-256 private key')
    if (certificate_identity(certificate).device_type != 20 or
            public_point(certificate.public_key()) != public_point(private_key)):
        raise ValueError('Group proof requires this NAS certificate and matching key')
    nonce = secrets.token_bytes(32)
    signature = private_key.sign(nonce, ec.ECDSA(hashes.SHA256()))
    cert_frame = (encode_field(1, nonce, 'bytes') +
                  encode_field(2, certificate.public_bytes(serialization.Encoding.DER), 'bytes') +
                  encode_field(3, signature, 'bytes'))
    # CredFeature.type=3 (certificate), cert oneof=4.
    feature = encode_field(1, 3, 'uint32') + encode_field(4, cert_frame, 'message')
    # TrustedGroupInfo.type mask=1 (same account), account feature=3.
    return encode_field(1, 1, 'uint32') + encode_field(3, feature, 'bytes')
