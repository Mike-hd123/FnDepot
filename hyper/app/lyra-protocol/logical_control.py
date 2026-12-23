"""Bounded native logical request/auth6 bridge to AccountPairServer.

Recovered normal path uses mesh data_type 2 for control including auth6.
Request private_data is application data; it is never passed to AccountPair.
Only AuthHandshakeFrame.data is the raw inner HandshakeFrame.
Only configured service names are accepted after certificate authentication.
Configured DFS services support the native encrypted response ACK when the
peer requests confirmation. A successful logical response is encrypted;
business payloads remain with their handler and wait for that ACK.
"""
from netbus_frames import (decode_message,encode_message,logical_inner,wrap_logical,
                          UnsupportedFrame,TransDataType)
from itertools import count

_auth_key_indices=count(1)
REJECT_SERVICE = object()


class LogicalControlServer:
    def __init__(self,make_account_pair,peer_did,peer_type,*,local_net_id=1,
                 logical_connection_id=1,allowed_services=('00150323',),
                 accept_service=None,cipher_factory=None,expected_quick_service=None,
                 peer_confirm_services=(),quick_auth_extension_required=True):
        if not callable(make_account_pair):raise ValueError('Expected auth factory')
        if type(local_net_id) is not int or not 1<=local_net_id<=255:raise ValueError('Expected own local net id')
        if type(logical_connection_id) is not int or not 1<=logical_connection_id<=0xffffffff:raise ValueError('Expected own logical id')
        self.factory=make_account_pair
        self.peer={'did':peer_did,'type':peer_type}
        self.local_net_id=local_net_id
        self.logical_connection_id=logical_connection_id
        self.peer_net_id=None
        self.peer_logical_connection_id=None
        self.request=None
        self.auth=None
        self.auth_result=None
        self.state='await_request_or_auth'
        self.trusted=False
        self.allowed_services=frozenset(allowed_services)
        self.accept_service=accept_service
        self.cipher_factory=cipher_factory
        self.cipher=None
        self.service_accepted=False
        self.expected_quick_service=expected_quick_service
        self.quick_auth_extension_required=quick_auth_extension_required
        self.peer_auth_key_index=None
        self.local_auth_key_index=None
        self.peer_confirm_services=frozenset(peer_confirm_services)

    def _check_header(self,header):
        source=header.get('local_id',0)
        destination=header.get('remote_id',0)
        if not 1<=source<=255:raise UnsupportedFrame('Invalid peer logical net id')
        if destination not in {0,self.local_net_id}:raise UnsupportedFrame('Wrong logical net destination')
        if self.peer_net_id is not None and source!=self.peer_net_id:
            raise UnsupportedFrame('Multiple peer logical streams require separate session')
        self.peer_net_id=source
        peer_id=header.get('logical_connection_id',0)
        if self.peer_logical_connection_id is not None and peer_id!=self.peer_logical_connection_id:
            raise UnsupportedFrame('Peer logical connection id changed')
        self.peer_logical_connection_id=peer_id

    def _emit(self,inner,*,encrypted=False):
        if not encrypted:
            wire=wrap_logical(inner,local_id=self.local_net_id,remote_id=self.peer_net_id,
                logical_connection_id=self.logical_connection_id)
        else:
            if self.cipher is None:raise UnsupportedFrame('Connection cipher unavailable')
            inner_wire=self.cipher.encrypt(encode_message('LogiConnInnerFrame',inner))
            wire=encode_message('MiConnectFrame',{'v0':{'logical':[{'local_id':self.local_net_id,
                'remote_id':self.peer_net_id,'logical_connection_id':self.logical_connection_id,
                'encrypted':True,'inner_wire':inner_wire}]}})
        return (int(TransDataType.LOGICAL),wire)

    def _accept_pending(self):
        if not self.trusted or self.request is None:return []
        service=self.request.get('service_name','')
        if service not in self.allowed_services:
            self.state='unsupported_service'
            raise UnsupportedFrame('Service is not configured on this endpoint')
        needs_confirm=self.request.get('peer_confirm',False)
        if needs_confirm and service not in self.peer_confirm_services:
            self.state='confirmation_required'
            raise UnsupportedFrame('Peer requires a separate confirmation workflow')
        private_data=b''
        if self.accept_service is not None:
            private_data=self.accept_service(self.request,self.auth_result)
        if private_data is REJECT_SERVICE:
            # Answer the rejected stream, preserving any final auth message
            # and the independent logical connections on the same transport.
            self.state = 'closed'
            self.service_accepted = False
            return [self._emit({'frame_type': 2, 'response': {'status': 1}}, encrypted=True)]
        if not isinstance(private_data,bytes):raise ValueError('Service callback must return bytes or raise')
        # Native response field3 is SupportNoSecurity (0x9bb254). This runtime
        # implements encrypted application payloads, so advertise that optional
        # plaintext mode as unsupported. It does not control confirmation/ACK.
        reply=self._emit({'frame_type':2,'response':{'status':0,'private_data':private_data,
                         'unknown_3':False}},encrypted=True)
        # Native ResponseRemoteConfirm directly reaches Connected when
        # IsPeerConfirm()==false; it does not require an invented ack.
        self.service_accepted=not needs_confirm
        self.state='await_peer_confirm' if needs_confirm else 'connected'
        return [reply]

    def resume_cached(self,header,selection):
        self._check_header(header)
        entry=selection.entry
        self.auth_result=entry.result
        self.peer_auth_key_index=entry.peer_index
        self.local_auth_key_index=entry.local_index
        from connection_cipher import ConnectionCipher
        self.cipher=ConnectionCipher(entry.result.session_key)
        self.trusted=True
        self.state='authenticated_wait_service'
        responses=[self._emit({'frame_type':5,'sync_info_wire':selection.response_sync})]
        if selection.request is not None:
            responses.extend(self.receive_frame({**header,'encrypted':True},selection.request))
        return responses

    def receive_frame(self,header,inner):
        self._check_header(header)
        kind=inner.get('frame_type')
        if 'upgrade_wire' in inner:raise UnsupportedFrame('Medium upgrade not implemented')
        if kind==4:
            # Native IsNeedEncryptFrame uses mask0x8e: only1/2/3/7.
            # Disconnect4 remains plaintext even with an established key.
            self.state='closed'
            self.service_accepted=False
            self.trusted=False
            self.cipher=None
            self.auth=None
            self.auth_result=None
            return []
        if kind==3:
            # ResponseRemoteConfirm @9bc624 accepts ACK3 only in this state,
            # checks status0, then enters Connected. ACK3 is encrypted.
            if not self.trusted or not header.get('encrypted',False) or self.state!='await_peer_confirm':
                raise UnsupportedFrame('Unexpected or unprotected logical response ACK')
            if inner['response_ack'].get('status',0)!=0:
                self.state='closed'
                self.service_accepted=False
                return []
            self.service_accepted=True
            self.state='connected'
            return []
        if kind==1:
            if self.request is not None:raise UnsupportedFrame('Repeated logical request')
            if self.trusted and not header.get('encrypted',False):
                raise UnsupportedFrame('Authenticated logical request must be encrypted')
            self.request=dict(inner['request'])
            if self.expected_quick_service is not None and self.request.get('service_name')!=self.expected_quick_service:
                raise UnsupportedFrame('Quick authenticated service does not match sync info')
            self.state='authenticated_wait_service' if self.trusted else 'await_auth'
            return self._accept_pending()
        if kind!=6:raise UnsupportedFrame('Logical control state/frame not implemented')
        wrapper=inner['auth_handshake']
        peer_index=wrapper.get('key_index',0)
        # This inner index identifies each side's newly generated auth key;
        # cached-key selection is the separate outer SYNC_INFO field3.
        if self.peer_auth_key_index is None:self.peer_auth_key_index=peer_index
        elif peer_index!=self.peer_auth_key_index:
            # 对端重试/重连时会重新生成 auth key 并换 index（澎湃备份的 cached_keys
            # 就是按 (did,type,key_index) 分条缓存，说明换 index 是正常行为）。
            # 这里按新 index 重新握手，而不是判成协议错误——否则手机会被一直拒绝。
            self.peer_auth_key_index=peer_index
            self.auth=None
            self.auth_result=None
            self.trusted=False
        data=wrapper.get('data',b'')
        if not data:raise UnsupportedFrame('Missing raw HandshakeFrame')
        if self.auth is None:
            self.auth=self.factory(self.peer['did'],self.peer['type'])
            self.local_auth_key_index=(next(_auth_key_indices)-1)%0xffffffff+1
        if self.trusted:raise UnsupportedFrame('Auth message after completed account pairing')
        try:
            response=self.auth.handle(data)
        except Exception:
            self.state='auth_failed'
            raise
        if not isinstance(response,bytes) or not response:
            raise ValueError('AccountPair handler must return raw HandshakeFrame bytes')
        message=self._emit({'frame_type':6,'auth_handshake':{'key_index':self.local_auth_key_index,'data':response}})
        if self.auth.state=='COMPLETE':
            result=self.auth.result
            if result is None or not isinstance(result.session_key,bytes) or len(result.session_key)!=32:
                raise ValueError('Completed AccountPair missing verified session result')
            self.auth_result=result
            self.trusted=True
            self.state='authenticated_wait_service'
            if self.cipher_factory is None:
                from connection_cipher import ConnectionCipher
                self.cipher=ConnectionCipher(result.session_key)
            else:self.cipher=self.cipher_factory(result.session_key)
            if self.expected_quick_service is not None and self.quick_auth_extension_required:
                # Fresh quick-connect SavePrivateData carries the request
                # inner frame in ClientFinished's authenticated extension.
                extension=getattr(result,'peer_extension',b'')
                protected=decode_message('LogiConnInnerFrame',extension)
                if set(protected)!={'frame_type','request'} or protected.get('frame_type')!=1:
                    raise UnsupportedFrame('Quick auth extension is not a protected request')
                request=protected['request']
                if request.get('service_name')!=self.expected_quick_service:
                    raise UnsupportedFrame('Quick authenticated service does not match sync info')
                if self.request is not None and self.request!=request:
                    raise UnsupportedFrame('Quick authenticated request changed')
                self.request=dict(request)
        else:self.state='auth_in_progress'
        return [message]+self._accept_pending()

    def receive(self,data_type,payload):
        if data_type!=TransDataType.LOGICAL:
            raise UnsupportedFrame('Normal logical/auth6 path requires transport data_type 2')
        frame=decode_message('MiConnectFrame',payload)
        v0=frame.get('v0',{})
        if 'physical' in v0:raise UnsupportedFrame('Physical message on logical transport')
        frames=v0.get('logical',[])
        if not frames:raise UnsupportedFrame('No logical control entry')
        output=[]
        for header in frames:
            if header.get('encrypted',False):
                if not self.trusted or self.cipher is None:raise UnsupportedFrame('Encrypted control before authenticated key')
                inner=decode_message('LogiConnInnerFrame',self.cipher.decrypt(header.get('inner_wire',b'')))
                if inner.get('frame_type') not in {1,2,3,7}:raise UnsupportedFrame('Unexpected encrypted control type')
            else:inner=logical_inner(header)
            output.extend(self.receive_frame(header,inner))
        return output
