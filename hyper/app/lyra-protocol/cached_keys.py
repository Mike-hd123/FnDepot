"""Bounded RAM-only reuse of completed same-account AccountPair sessions.

Native D2DKeyManager::Get selects GetTheirIndex (peer auth6 index), not our
index. ResponseIdle @9c1300 decrypts TrustedGroupInfo, checks the account UID
feature and saved-key credential, and returns its own encrypted credential in
SYNC_INFO. No wire hint creates a trusted identity here.
"""
from dataclasses import dataclass, field
import hashlib
import hmac
import secrets
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from connection_cipher import ConnectionCipher, ConnectionCipherError
from native_frames import encode_field
from netbus_frames import decode_message
from quick_connect import QuickConnectError, _fields


def uint(n,v):return encode_field(n,v,'uint32')
def blob(n,v):return encode_field(n,v,'bytes')


def uid_feature(account_id):
    # AccountModule::GetUidFeature @82ba30 reads GetUidHash @82cf40:
    # SHA256(random || SHA256(original UID)), both digests are raw bytes.
    nonce=secrets.token_bytes(8)
    return blob(1,nonce)+blob(2,hashlib.sha256(nonce+hashlib.sha256(account_id.encode()).digest()).digest())


def public_key_group(private_key):
    nonce=secrets.token_bytes(32)
    signature=private_key.sign(nonce,ec.ECDSA(hashes.SHA256()))
    feature=uint(1,2)+blob(3,blob(1,nonce)+blob(2,signature))
    return uint(1,1)+blob(3,feature)


@dataclass(repr=False)
class CachedKey:
    result: object
    peer_index: int
    local_index: int
    expires: float
    seen: set = field(default_factory=set)


@dataclass(repr=False)
class CachedSelection:
    entry: CachedKey
    response_sync: bytes
    request: object


class VerifiedKeyCache:
    def __init__(self,account_id,make_own_group,*,ttl=900,maximum=32,clock=time.monotonic):
        self.account_id=account_id
        self.make_own_group=make_own_group
        self.ttl=ttl;self.maximum=maximum;self.clock=clock;self.entries={}

    def fresh_sync(self):
        """Request full AccountPair; this response grants no trusted state."""
        return uint(1,10000)+uint(2,0x10)+blob(5,uid_feature(self.account_id))+blob(9,uint(1,1))

    def _prune(self):
        now=self.clock()
        self.entries={k:v for k,v in self.entries.items() if v.expires>now}

    def remember(self,control):
        result=control.auth_result
        if not control.trusted or result is None or getattr(result,'peer_public_key',None) is None:return
        if not control.peer_auth_key_index or not control.local_auth_key_index:return
        self._prune()
        identity=result.peer_identity
        key=(identity.did,identity.device_type,control.peer_auth_key_index)
        if key in self.entries:return
        if len(self.entries)>=self.maximum:
            del self.entries[min(self.entries,key=lambda k:self.entries[k].expires)]
        self.entries[key]=CachedKey(result,control.peer_auth_key_index,control.local_auth_key_index,self.clock()+self.ttl)

    def resolve(self,sync,peer_short_id,peer_type):
        self._prune()
        # 0x28 is the observed requested trust. It never substitutes for the
        # verified same-account binding retained from the completed handshake.
        if sync.get(2,0) not in (0x10,0x28):raise QuickConnectError('cached_trust_unsupported')
        uid=_fields(sync.get(5,b''),{1:('random',2),2:('hash',2)},2)
        if not 1<=len(uid.get(1,b''))<=64 or not hmac.compare_digest(
                uid.get(2,b''),hashlib.sha256(uid.get(1,b'')+hashlib.sha256(self.account_id.encode()).digest()).digest()):
            raise QuickConnectError('cached_account_feature_invalid')
        matches=[]
        for (did,kind,index),entry in self.entries.items():
            from account_pair_server import decode_id
            if (kind==peer_type and index==sync.get(3,0) and
                    decode_id(did)[:4].hex().upper().encode()==peer_short_id):matches.append(entry)
        if len(matches)!=1:raise QuickConnectError('cached_verified_key_unavailable')
        entry=matches[0];cipher=ConnectionCipher(entry.result.session_key)
        try:
            group=_fields(cipher.decrypt(sync.get(6,b'')),{1:('types',0),2:('other',2),3:('account',2),4:('shared',2)})
            if group.get(1)!=1 or set(group)!={1,3}:raise QuickConnectError('cached_group_not_same_account')
            feature=_fields(group[3],{1:('type',0),3:('public_key',2)})
            if feature.get(1)!=2 or set(feature)!={1,3}:raise QuickConnectError('cached_credential_type_unsupported')
            proof=_fields(feature[3],{1:('nonce',2),2:('signature',2)},2)
            if len(proof.get(1,b''))!=32 or not 64<=len(proof.get(2,b''))<=80:
                raise QuickConnectError('cached_credential_shape_invalid')
            entry.result.peer_public_key.verify(proof[2],proof[1],ec.ECDSA(hashes.SHA256()))
            request=None
            if sync.get(8,b''):
                request=decode_message('LogiConnInnerFrame',cipher.decrypt(sync[8]))
                if set(request)!={'frame_type','request'} or request['frame_type']!=1:
                    raise QuickConnectError('cached_expected_protected_request')
                if request['request'].get('service_name','').encode()!=sync[4]:
                    raise QuickConnectError('cached_protected_service_mismatch')
        except (ConnectionCipherError,InvalidSignature):
            raise QuickConnectError('cached_credential_authentication_failed') from None
        replay=hashlib.sha256(sync[6]).digest()
        if replay in entry.seen:raise QuickConnectError('cached_credential_replayed')
        if len(entry.seen)>=256:raise QuickConnectError('cached_key_use_limit')
        entry.seen.add(replay)
        response=(uint(1,10000)+uint(2,0x10)+uint(3,entry.local_index)+
                  blob(5,uid_feature(self.account_id))+blob(6,cipher.encrypt(self.make_own_group()))+
                  blob(9,uint(1,1)))
        return CachedSelection(entry,response,request)
