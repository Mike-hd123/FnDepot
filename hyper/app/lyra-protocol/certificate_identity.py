"""Create a new owned identity's P-256 CSR using the observed Lyra subject contract.

This produces a request. It neither issues a certificate nor creates device trust.
"""
import base64
import hashlib
import warnings
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def subject_parts(account_id, device_id):
    if not isinstance(account_id,str) or not account_id:
        raise ValueError("An authorized account ID is required")
    if not isinstance(device_id,bytes) or len(device_id)!=32:
        raise ValueError("The original contract requires the owned identity's 32-byte device hash")
    # The native Base64 true/false alphabet flag must match the selected runtime.
    did_encoded=base64.urlsafe_b64encode(device_id).decode().rstrip("=")
    account_hash=base64.urlsafe_b64encode(hashlib.sha256((did_encoded+account_id).encode()).digest()).decode().rstrip("=")
    return account_hash,did_encoded


def create_csr(account_id,device_id,device_type,private_key=None):
    if type(device_type) is not int or not 0<device_type<=0xffffffff:
        raise ValueError("Expected nonzero uint32 device type")
    key=ec.generate_private_key(ec.SECP256R1()) if private_key is None else private_key
    if not isinstance(key,ec.EllipticCurvePrivateKey) or not isinstance(key.curve,ec.SECP256R1):
        raise ValueError("Observed CSR contract requires P-256")
    account_hash,did_encoded=subject_parts(account_id,device_id)
    common_name=f"lyra.{account_hash}.{did_encoded}.{device_type}"
    # BouncyCastle's original builder permits this long CN; retain its DER form.
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore",category=UserWarning,message="Attribute's length must be.*")
        try:
            attribute=x509.NameAttribute(NameOID.COMMON_NAME,common_name,_validate=False)
        except TypeError:
            # Older cryptography versions do not expose _validate and allow this CN.
            attribute=x509.NameAttribute(NameOID.COMMON_NAME,common_name)
    subject=x509.Name([attribute])
    csr=x509.CertificateSigningRequestBuilder().subject_name(subject).sign(key,hashes.SHA256())
    return key,csr.public_bytes(serialization.Encoding.PEM).decode()


def cert_request(device_id,device_type,csr):
    if not isinstance(device_id,str) or not device_id or not csr.startswith("-----BEGIN CERTIFICATE REQUEST-----"):
        raise ValueError("Malformed CSR request")
    return {"did":device_id,"deviceType":device_type,"csr":csr}
