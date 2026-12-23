"""Create an installation identity locally; enroll it after official QR consent."""
import base64
import os
from pathlib import Path
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import NameOID
from certificate_identity import cert_request
from lab_identity import public_identity, csr_for_account
from qr_directory_probe import signed_call


def initial_identity(root):
    identity = Path(root) / 'identity'
    public = public_identity(identity)
    return {'did': public['did'], 'digest': (identity/'device-hash.bin').read_bytes(),
            'unique': public['uni_did'], 'account': None}


def enroll(root, credentials):
    session, authorized, user, token = credentials
    identity = Path(root) / 'identity'
    owned = csr_for_account(identity, str(authorized['userId']))
    for name, uri, payload in [
        ('mijia-cert2.pem', '/appgateway/miot/miconnect_server/MiconnectService/common/lv2Cert', {}),
        ('mijia-cert3.pem', '/appgateway/miot/miconnect_server/MiconnectService/common/lyra/getCert',
         cert_request(owned['did'],20,owned['csr']))]:
        status, response = signed_call(session, authorized, user, token, uri, payload)
        pem = response.get('result',{}).get('cert')
        if status != 200 or response.get('code') != 0 or not isinstance(pem,str):
            raise RuntimeError('Certificate enrollment failed')
        certificate = x509.load_pem_x509_certificate(pem.encode())
        if name == 'mijia-cert3.pem':
            csr = x509.load_pem_x509_csr(owned['csr'].encode())
            actual = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value.split('.')[:4]
            expected = csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value.split('.')[:4]
            if certificate.public_key().public_numbers() != csr.public_key().public_numbers() or actual != expected:
                raise RuntimeError('Certificate identity mismatch')
        target = identity/name
        if target.is_symlink(): raise RuntimeError('Invalid certificate location')
        fd = os.open(target,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
        with os.fdopen(fd,'w') as stream:
            stream.write(pem); stream.flush(); os.fsync(stream.fileno())
