"""Observed Xiaomi JSON-RPC message layer, independent of the unresolved Lyra transport.

Source: com.milink.service APK c6a5cee2e4cc623548aad5bdf541d4c5577ba3d393487a89a27e5702a7e9da6d.
This module opens no socket and establishes no trust or native channel. A caller must
provide an authenticated Continuity channel before sending these bytes to a phone.
"""
from dataclasses import dataclass, field
import json
import re
from typing import Any

PACKAGE = "com.milink.service"
SERVICE = "DistributedFile"
SERVICE_HANDLE = "distributedfile"
CALLBACK_HANDLE = "serverstatuslistener"
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
METHOD = re.compile(r"([_a-zA-Z][_a-zA-Z0-9]*@?-?\d*)\.([_a-zA-Z][_a-zA-Z0-9]*)\Z")
OMIT = object()


class WireError(ValueError):
    pass


@dataclass(frozen=True)
class ServiceRef:
    package_name: str
    name: str
    handle_name: str

    def to_wire(self):
        if not all(isinstance(v, str) and v for v in (self.package_name, self.name, self.handle_name)):
            raise WireError("Service identity fields must be nonempty strings")
        return {"packageName": self.package_name, "name": self.name, "handleName": self.handle_name}

    @classmethod
    def status_callback(cls, identity: int):
        # Java Object.hashCode() is signed int, including negative values.
        if type(identity) is not int or not -(2**31) <= identity < 2**31:
            raise WireError("Callback identity must fit a signed Java int")
        return cls(PACKAGE, SERVICE, CALLBACK_HANDLE + "@" + str(identity))

    @classmethod
    def from_status_callback(cls, value):
        if not isinstance(value, dict) or value.get("packageName") != PACKAGE or value.get("name") != SERVICE:
            raise WireError("Unexpected callback service")
        handle = value.get("handleName")
        if not isinstance(handle, str) or not re.fullmatch(r"serverstatuslistener@-?\d+", handle):
            raise WireError("Unexpected callback handle")
        identity = int(handle.split("@", 1)[1])
        return cls.status_callback(identity)


def _value(value):
    if isinstance(value, ServiceRef):
        return value.to_wire()
    if isinstance(value, (SambaUserInfo, PathInfo)):
        return value.to_wire()
    if isinstance(value, (list, tuple)):
        return [_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _value(v) for k, v in value.items()}
    return value


def request(method: str, arguments=None, *, request_id=OMIT):
    if not isinstance(method, str) or not METHOD.fullmatch(method):
        raise WireError("Malformed handle.method")
    result = {"jsonrpc": "2.0"}
    if request_id is not OMIT:
        if type(request_id) is not int or not -(2**31) <= request_id < 2**31:
            raise WireError("Request id must fit Java int")
        result["id"] = request_id
    result["method"] = method
    # Null argument array means omitted params. A one-object/list/null argument
    # remains unwrapped; a one-primitive argument is wrapped, as JsonRpcInvoker.
    if arguments is not None:
        if not isinstance(arguments, (list, tuple)):
            raise WireError("Arguments must be a positional sequence")
        values = [_value(v) for v in arguments]
        if len(values) == 1 and isinstance(values[0], (dict, list, type(None))):
            result["params"] = values[0]
        else:
            result["params"] = values
    return result


def success(request_id=OMIT, value=None):
    result = {"jsonrpc": "2.0"}
    if request_id is not OMIT:
        result["id"] = request_id
    result["result"] = _value(value)
    return result


def error(code, message=None, data=None, *, request_id=OMIT):
    result = {"jsonrpc": "2.0"}
    if request_id is not OMIT:
        result["id"] = request_id
    body = {"code": code}
    if message is not None:
        body["message"] = message
    if isinstance(data, str):
        body["data"] = data
    result["error"] = body
    return result


def encode(message):
    data = json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(data) > MAX_MESSAGE_BYTES:
        raise WireError("Message exceeds local implementation bound")
    return data


def decode(data):
    if not isinstance(data, bytes) or len(data) > MAX_MESSAGE_BYTES:
        raise WireError("Expected bounded packet bytes")
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise WireError("Invalid JSON packet") from exc
    if not isinstance(obj, dict) or obj.get("jsonrpc") != "2.0":
        raise WireError("Expected JSON-RPC 2.0 object")
    if "method" in obj:
        if not isinstance(obj["method"], str) or not METHOD.fullmatch(obj["method"]):
            raise WireError("Malformed handle.method")
    elif "result" not in obj and "error" not in obj:
        raise WireError("Expected request or response")
    return obj


@dataclass(frozen=True)
class SambaUserInfo:
    user_name: str
    password: str = field(repr=False)
    port: int = 445
    samba_root: str | None = None
    samba_root_list: tuple[str, ...] | None = None
    upload_path: str | None = None

    def to_wire(self):
        if not isinstance(self.user_name, str) or not isinstance(self.password, str) or not 1 <= self.port <= 65535:
            raise WireError("Invalid SMB identity or port")
        # Default Gson uses exact Java field names: it does NOT remove the m prefix.
        result = {"mUserName": self.user_name, "mPassword": self.password, "mPort": self.port}
        if self.samba_root is not None:
            result["mSambaRoot"] = self.samba_root
        if self.samba_root_list is not None:
            result["mSambaRootList"] = list(self.samba_root_list)
        if self.upload_path is not None:
            result["mUploadPath"] = self.upload_path
        return result


@dataclass(frozen=True)
class PathInfo:
    kind: int
    disk_name: str
    absolute_path: str
    total_size: int
    available_size: int
    show_path_info: bool = True
    sub_paths: tuple = ()

    def to_wire(self):
        if self.total_size < 0 or self.available_size < 0:
            raise WireError("Negative storage size")
        return {"mType": self.kind, "mDiskName": self.disk_name, "mAbsolutePath": self.absolute_path,
                "mTotalSize": self.total_size, "mAvailableSize": self.available_size,
                "mShowPathInfo": self.show_path_info, "mSubPaths": [_value(p) for p in self.sub_paths]}


def init_request(local_device_id, callback_identity, *, request_id):
    return request("distributedfile.init", [local_device_id, ServiceRef.status_callback(callback_identity)], request_id=request_id)


def init_callback(callback, server_device_id, status_code, smb, *, request_id):
    if not isinstance(callback, ServiceRef):
        callback = ServiceRef.from_status_callback(callback)
    return request(callback.handle_name + ".onInitResult", [server_device_id, status_code, smb], request_id=request_id)


def transport_extra_data(service_version: str, user_data=None):
    if not isinstance(service_version, str):
        raise WireError("Service version must be a string")
    result = {"serviceVersion": service_version}
    if user_data is not None:
        if not isinstance(user_data, str):
            raise WireError("userData must be string")
        result["userData"] = user_data
    return result
