"""Official Xiaomi QR authorization followed by one read-only DM directory request.

Credentials remain in process memory. Nothing writes or deletes cloud devices.
"""
from pathlib import Path
import argparse
import hashlib
import json
import math
import re
import sys
import time
import uuid
from urllib.parse import urlsplit
import requests
from identity_protocol import API_ORIGIN, DIRECTORY_URI, encode_request, decode_response, directory_payload
from native_frames import net_service_summary

ROOT = Path(__file__).resolve().parent
sys.stdout.reconfigure(encoding="utf-8")


class QRAuthorizationExpired(RuntimeError):
    pass


def official_url(value):
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or not any(parts.hostname == h or parts.hostname.endswith("." + h) for h in ("xiaomi.com", "mi.com")):
        raise RuntimeError("Unexpected authorization endpoint")
    return value


def parse_json(text):
    return json.loads(text.removeprefix("&&&START&&&"))


def safe_request(session, method, url, *, cancelled=None, **kwargs):
    # Check every redirect before sending cookies to its host.
    for _ in range(8):
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Authorization cancelled")
        response = session.request(method, official_url(url), allow_redirects=False, **kwargs)
        if cancelled is not None and cancelled.is_set():
            response.close()
            raise InterruptedError("Authorization cancelled")
        if response.status_code in {301, 302, 303, 307, 308}:
            from urllib.parse import urljoin
            url = urljoin(url, response.headers["Location"])
            method = "GET"
            kwargs = {k:v for k,v in kwargs.items() if k not in {"data", "json", "params"}}
            continue
        response.raise_for_status()
        return response
    raise RuntimeError("Too many authorization redirects")


def request_qr(session, url, *, cancelled=None, **kwargs):
    """Retry a transient failure before the user has been shown a QR code."""
    for attempt in range(2):
        try:
            return safe_request(session, "GET", url, timeout=20, cancelled=cancelled, **kwargs)
        except requests.exceptions.SSLError:
            raise
        except (requests.ConnectionError, requests.Timeout):
            if attempt:
                raise
        except requests.HTTPError as error:
            if attempt or error.response is None or error.response.status_code not in {502, 503, 504}:
                raise
        if cancelled is None:
            time.sleep(0.5)
        elif cancelled.wait(0.5):
            raise InterruptedError("Authorization cancelled")


def tree_shape(value, depth=0):
    if depth >= 8:
        return "depth-limit"
    if isinstance(value, dict):
        return {str(k): tree_shape(v, depth+1) for k,v in value.items()}
    if isinstance(value, list):
        return {"kind":"list", "length":len(value), "sample_shapes":[tree_shape(v, depth+1) for v in value[:3]]}
    if isinstance(value, str):
        if value.startswith("{") or value.startswith("["):
            try:
                return {"kind":"json-string", "shape":tree_shape(json.loads(value), depth+1)}
            except ValueError:
                pass
        return "string"
    return type(value).__name__


def device_summaries(value, result=None):
    result = [] if result is None else result
    if isinstance(value, str) and value[:1] in {"{", "["}:
        try:
            value = json.loads(value)
        except ValueError:
            return result
    if isinstance(value, dict):
        if isinstance(value.get("did"), str) and "type" in value:
            extra = value.get("ext", {})
            summary = {"did_sha256_prefix":hashlib.sha256(value["did"].encode()).hexdigest()[:12],
                       "type":value["type"], "ext_keys": sorted(extra) if isinstance(extra, dict) else [],
                       "ext_value_types":{k:type(v).__name__ for k,v in extra.items()} if isinstance(extra, dict) else {}}
            if isinstance(extra,dict) and isinstance(extra.get("net_service"),str):
                try:
                    summary["net_service"]=net_service_summary(extra["net_service"])
                except (ValueError,UnicodeDecodeError):
                    summary["net_service"]={"decode_failed":True}
            result.append(summary)
        for item in value.values():
            device_summaries(item, result)
    elif isinstance(value, list):
        for item in value:
            device_summaries(item, result)
    return result


def authorize(output, on_qr=None, cancelled=None, device_id=None, on_confirmed=None):
    output.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    session.headers.update({"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"})
    if device_id is not None:
        if not isinstance(device_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}',device_id):
            raise ValueError('Invalid login device identifier')
        # The account recognizes this browser by its deviceId cookie. Reuse the
        # installation identifier instead of asking Xiaomi to assign a new one.
        for domain in ('.xiaomi.com','.mi.com'):
            session.cookies.set('deviceId',device_id,domain=domain,path='/',secure=True)
    login = parse_json(request_qr(session, "https://account.xiaomi.com/pass/serviceLogin",
                      params={"sid":"miconnect","_json":"true"}, cancelled=cancelled).text)
    params = {"sid":"miconnect","_json":"true",**{k:login[k] for k in ("_sign","callback","qs") if k in login}}
    qr = parse_json(request_qr(session, "https://account.xiaomi.com/longPolling/loginUrl", params=params, cancelled=cancelled).text)
    if qr.get("code") != 0:
        raise RuntimeError("Official QR session creation failed")
    try:
        valid_for = float(qr['timeout'])
        if not math.isfinite(valid_for) or valid_for <= 0:
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("Official QR response did not provide a valid expiry")
    # The QR already exists when metadata arrives. Image download time must
    # count against its original lifetime rather than extending that lifetime.
    deadline = time.monotonic() + valid_for
    picture = request_qr(session, qr["qr"], cancelled=cancelled)
    if not picture.content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("Official QR response is not PNG")
    qr_path = output / "xiaomi-authorize-qr.png"
    qr_path.write_bytes(picture.content)
    status_path = output / "status.json"
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise QRAuthorizationExpired("Official QR authorization expired")
    status_path.write_text(json.dumps({"state":"WAITING_USER_SCAN","sid":"miconnect","expires_seconds":remaining}),encoding="utf-8")
    print("QR_READY " + str(qr_path), flush=True)
    if on_qr:
        on_qr(picture.content, remaining)
    authorized = None
    while time.monotonic() < deadline:
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("Authorization cancelled")
        try:
            # A managed app must be able to stop without waiting for the
            # original 45-second long poll. Read timeouts simply poll again.
            response = safe_request(session,"GET",qr["lp"],
                timeout=(5,3) if cancelled is not None else (10,45),cancelled=cancelled)
            payload = parse_json(response.text)
        except requests.ReadTimeout:
            continue
        if payload.get("code") == 0 and payload.get("ssecurity"):
            authorized = payload
            break
        # Only status codes are logged; no credentials, URLs or server payload.
        if payload.get("code") not in {0,70016,87001,70008}:
            print("QR_STATUS " + str(payload.get("code")),flush=True)
        if cancelled is not None:
            if cancelled.wait(1):
                raise InterruptedError("Authorization cancelled")
        else:
            time.sleep(1)
    if authorized is None:
        status_path.write_text(json.dumps({"state":"EXPIRED"}),encoding="utf-8")
        print("QR_EXPIRED",flush=True)
        raise QRAuthorizationExpired("Official QR authorization expired")
    # QR approval and completion of the service login are separate steps. Tell
    # the management UI before STS redirects/certificate enrollment can take time.
    if on_confirmed:
        on_confirmed()
    safe_request(session,"GET",authorized["location"],timeout=20,cancelled=cancelled)
    token = next((c.value for c in session.cookies if c.name == "serviceToken"), None)
    user = authorized.get("cUserId") or next((c.value for c in session.cookies if c.name=="cUserId"),None)
    if not token or not user:
        raise RuntimeError("Authorized session did not provide the required miconnect credentials")
    return session, authorized, user, token


def signed_call(session, authorized, user, token, uri, payload, *, timeout=20):
    form, key = encode_request(uri, payload, authorized["ssecurity"])
    response = safe_request(session,"POST",API_ORIGIN + "/app" + uri, data=form, headers={
        "Cookie":"cUserId="+user+";serviceToken="+token, "SHA-ALGORITHM":"HASH-SHA256",
        "MIOT-ENCRYPT-ALGORITHM":"ENCRYPT-AES", "X-Trace-Id":uuid.uuid4().hex},timeout=timeout)
    return response.status_code,json.loads(decode_response(response.text,key))


def read_directory(output, session, authorized, user, token):
    # A fresh local query ID is used; this request cannot register a device.
    status,directory=signed_call(session,authorized,user,token,DIRECTORY_URI,directory_payload("storage-probe-" + uuid.uuid4().hex))
    record = {"state":"DIRECTORY_RETURNED", "http_status":status, "code":directory.get("code"),
              "shape":tree_shape(directory), "devices":device_summaries(directory),
              "registered_device":False, "credentials_persisted":False, "method":"one read-only pullDeviceInfo"}
    (output / "directory-summary.json").write_text(json.dumps(record,ensure_ascii=False,indent=2),encoding="utf-8")
    (output/"status.json").write_text(json.dumps({"state":record["state"],"code":record["code"]}),encoding="utf-8")
    print("DIRECTORY_RETURNED code="+str(record["code"])+" observed_devices="+str(len(record["devices"])),flush=True)
    return directory


def probe(output):
    read_directory(output,*authorize(output))
    return 0


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=ROOT/"auth-session")
    args=parser.parse_args()
    try:
        sys.exit(probe(args.output))
    except (requests.RequestException,ValueError,KeyError,RuntimeError) as error:
        # requests errors can contain URLs with auth tickets: only print error category.
        args.output.mkdir(parents=True,exist_ok=True)
        (args.output/"status.json").write_text(json.dumps({"state":"FAILED","category":type(error).__name__}),encoding="utf-8")
        print("AUTH_OR_DIRECTORY_FAILED category="+type(error).__name__,flush=True)
        sys.exit(1)
