"""A new NAS-owned identity for the native interoperability lab; no copied phone keys."""
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import uuid
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from certificate_identity import create_csr
import runtime_paths


def load_identity(root):
    root=Path(root)
    if root.is_symlink():raise ValueError("Identity directory must not be a symlink")
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if root.stat().st_uid!=os.geteuid():raise ValueError("Identity directory owner mismatch")
    os.chmod(root,0o700)
    did_path=root/"device-hash.bin"
    key_path=root/"signing-key.pem"
    for path in (did_path,key_path):
        if path.is_symlink():raise ValueError("Identity file must not be a symlink")
    if not did_path.exists() and not key_path.exists():
        device_hash=hashlib.sha256(secrets.token_bytes(32)).digest()
        private_key=ec.generate_private_key(ec.SECP256R1())
        for path,content in ((did_path,device_hash),(key_path,private_key.private_bytes(
            serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))):
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,"wb") as output:
                output.write(content);output.flush();os.fsync(output.fileno())
    if not did_path.is_file() or not key_path.is_file():raise ValueError("Incomplete identity; refusing automatic replacement")
    device_hash=did_path.read_bytes()
    if len(device_hash)!=32:raise ValueError("Invalid stored device hash")
    key=serialization.load_pem_private_key(key_path.read_bytes(),password=None)
    if not isinstance(key,ec.EllipticCurvePrivateKey) or not isinstance(key.curve,ec.SECP256R1):raise ValueError("Unexpected key type")
    for path in (did_path,key_path):os.chmod(path,0o600)
    return device_hash,key


def public_identity(root):
    device_hash,key=load_identity(root)
    public=key.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
    state_path=Path(root)/"admission-state.json"
    if state_path.is_symlink():raise ValueError("Admission state must not be a symlink")
    state=json.loads(state_path.read_text()) if state_path.exists() else {}
    unique_path=Path(root)/"uni-did.txt"
    if unique_path.is_symlink():raise ValueError("Unique identity must not be a symlink")
    if not unique_path.exists():
        fd=os.open(unique_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"w") as output:
            output.write(str(uuid.uuid4()));output.flush();os.fsync(output.fileno())
    unique=unique_path.read_text().strip()
    if str(uuid.UUID(unique))!=unique:raise ValueError("Invalid owned unique identity")
    os.chmod(unique_path,0o600)
    version_path=Path(root)/"discovery-version.json"
    if version_path.is_symlink():raise ValueError("Discovery version must not be a symlink")
    if not version_path.exists():
        fd=os.open(version_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"w") as output:json.dump({"state_version":1},output)
    version=json.loads(version_path.read_text())["state_version"]
    if type(version) is not int or not 1<=version<=0xffffffff:raise ValueError("Invalid discovery state version")
    os.chmod(version_path,0o600)
    return {"did":base64.urlsafe_b64encode(device_hash).decode().rstrip("="),"device_type":20,
        "uni_did":unique,
        "state_version":version,
        "public_key_sha256":hashlib.sha256(public).hexdigest(),"generated_on_nas":True,
        "key_permissions":"0600","cloud_registered":bool(state.get("cloud_registered",False)),
        "certificate_issued":bool(state.get("certificate_issued",False))}


def csr_for_account(root,account_uid):
    device_hash,key=load_identity(root)
    if not isinstance(account_uid,str) or not account_uid.isascii() or not account_uid.isdigit():
        raise ValueError("Expected the authorized original numeric Xiaomi UID")
    binding=Path(root)/"account-uid.json"
    if binding.is_symlink():raise ValueError("Account binding must not be a symlink")
    if binding.exists():
        if json.loads(binding.read_text()).get("account_uid")!=account_uid:
            raise ValueError("Owned identity already bound to another account")
    else:
        fd=os.open(binding,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"w") as output:
            json.dump({"account_uid":account_uid},output)
            output.flush();os.fsync(output.fileno())
    os.chmod(binding,0o600)
    _,csr=create_csr(account_uid,device_hash,20,key)
    return {**public_identity(root),"csr":csr}


if __name__=="__main__":
    import sys
    request=json.loads(sys.stdin.readline())
    root=runtime_paths.identity_dir()
    result=csr_for_account(root,request["account_uid"]) if request["action"]=="csr" else public_identity(root)
    print(json.dumps(result))
