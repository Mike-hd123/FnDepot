"""Device-bound encrypted Xiaomi session storage and verified restart recovery.

No credential is returned to the management HTTP API or written to diagnostics.
"""
import base64
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import tempfile
import time

from cryptography.fernet import Fernet, InvalidToken
import requests

from identity_protocol import DIRECTORY_URI, directory_payload
from qr_directory_probe import official_url, parse_json, safe_request, signed_call

CACHE_NAME = 'account-session.enc'
LOGIN_DEVICE_NAME = 'login-device-id'


class SavedAuthorizationInvalid(RuntimeError):
    pass


def _private_read(path, maximum):
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > maximum or
                (os.name != 'nt' and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))):
            raise SavedAuthorizationInvalid('Invalid private session file')
        return source.read(maximum + 1)


def _cipher(root):
    key = _private_read(Path(root) / 'identity/signing-key.pem', 16384)
    if not key:
        raise SavedAuthorizationInvalid('Missing installation key')
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b'guicang/account-session/v1\0' + key).digest()))


def forget_authorization(root):
    target = Path(root) / CACHE_NAME
    if target.is_symlink():
        raise SavedAuthorizationInvalid('Invalid session location')
    target.unlink(missing_ok=True)


def login_device_id(root, owned, session=None):
    """Keep the browser identity independently of login/logout credentials.

    Adopt the existing saved browser cookie on first migration when available;
    otherwise derive a repeatable, installation-specific ID from this NAS DID.
    """
    root=Path(root)
    if root.is_symlink():
        raise SavedAuthorizationInvalid('Invalid login identity location')
    target=root/LOGIN_DEVICE_NAME
    if target.exists() or target.is_symlink():
        value=_private_read(target,256).decode('ascii').strip()
        if not re.fullmatch(r'[A-Za-z0-9_-]{8,128}',value):
            raise SavedAuthorizationInvalid('Invalid login device identifier')
        return value
    value=None
    if session is not None:
        value=next((c.value for c in session.cookies if c.name=='deviceId' and
                    re.fullmatch(r'[A-Za-z0-9_-]{8,128}',c.value)),None)
    if value is None:
        value=hashlib.sha256(('guicang/login-device/v1\0'+owned['did']).encode()).hexdigest()[:16]
    # Publish a fully written file without replacing a concurrent winner.
    fd,name=tempfile.mkstemp(prefix='.login-device-',dir=root)
    try:
        with os.fdopen(fd,'w',encoding='ascii') as output:
            os.chmod(name,0o600)
            output.write(value);output.flush();os.fsync(output.fileno())
        try:
            os.link(name,target)
        except FileExistsError:
            return login_device_id(root,owned)
    finally:
        Path(name).unlink(missing_ok=True)
    return value


def save_authorization(root, owned, session, authorized, user, token):
    root = Path(root)
    if root.is_symlink() or str(authorized.get('userId')) != owned['account']:
        raise SavedAuthorizationInvalid('Session does not match installation')
    login_device_id(root,owned,session)
    cookies = []
    for cookie in session.cookies:
        domain = cookie.domain.lstrip('.')
        if not domain:
            continue
        official_url('https://' + domain + '/')
        cookies.append({'name': cookie.name, 'value': cookie.value, 'domain': cookie.domain,
                        'path': cookie.path, 'secure': cookie.secure, 'expires': cookie.expires})
    payload = {'version': 1, 'did': owned['did'], 'account': owned['account'],
               'savedAt': int(time.time()), 'user': user, 'token': token,
               'authorized': {k: authorized[k] for k in ('userId', 'cUserId', 'ssecurity', 'passToken') if k in authorized},
               'cookies': cookies, 'userAgent': session.headers.get('User-Agent', '')}
    encrypted = _cipher(root).encrypt(json.dumps(payload, separators=(',', ':')).encode())
    if len(encrypted) > 256 * 1024:
        raise SavedAuthorizationInvalid('Session is too large')
    target = root / CACHE_NAME
    if target.is_symlink():
        raise SavedAuthorizationInvalid('Invalid session location')
    fd, name = tempfile.mkstemp(prefix='.account-session-', dir=root)
    try:
        with os.fdopen(fd, 'wb') as output:
            os.chmod(name, 0o600)
            output.write(encrypted)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def load_authorization(root, owned):
    target = Path(root) / CACHE_NAME
    if not target.exists() and not target.is_symlink():
        return None
    session = None
    try:
        payload = json.loads(_cipher(root).decrypt(_private_read(target, 256 * 1024)))
        authorized = payload['authorized']
        if (payload.get('version') != 1 or payload['did'] != owned['did'] or
                payload['account'] != owned['account'] or str(authorized['userId']) != owned['account'] or
                not all(isinstance(v, str) and v for v in (authorized['ssecurity'], payload['user'], payload['token']))):
            raise SavedAuthorizationInvalid('Saved session does not match installation')
        session = requests.Session()
        session.headers['User-Agent'] = payload['userAgent']
        for cookie in payload['cookies']:
            official_url('https://' + cookie['domain'].lstrip('.') + '/')
            session.cookies.set_cookie(requests.cookies.create_cookie(**cookie))
        login_device_id(root,owned,session)
        return session, authorized, payload['user'], payload['token']
    except (InvalidToken, ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        if session is not None:
            session.close()
        raise SavedAuthorizationInvalid('Saved authorization unavailable') from None


def check_authorization(owned, session, authorized, user, token):
    http, response = signed_call(session, authorized, user, token,
                                 DIRECTORY_URI, directory_payload(owned['did']))
    return http == 200 and response.get('code') == 0


def refresh_authorization(owned, session, authorized, user, token):
    """Reuse Xiaomi account cookies/passToken for the same miconnect service."""
    # QR responses may return passToken as a field rather than a persisted cookie.
    if authorized.get('passToken'):
        session.cookies.set('passToken', authorized['passToken'], domain='account.xiaomi.com', path='/', secure=True)
        session.cookies.set('userId', str(authorized['userId']), domain='account.xiaomi.com', path='/', secure=True)
    response = safe_request(session, 'GET', 'https://account.xiaomi.com/pass/serviceLogin',
                            params={'sid': 'miconnect', '_json': 'true'}, timeout=20)
    login = parse_json(response.text)
    if login.get('code') != 0 or not login.get('ssecurity') or not login.get('location'):
        raise SavedAuthorizationInvalid('Xiaomi authorization requires login')
    if str(login.get('userId')) != owned['account']:
        raise SavedAuthorizationInvalid('Refreshed account differs from installation')
    # Discard the old service credential before following the fresh service login.
    for cookie in list(session.cookies):
        if cookie.name == 'serviceToken':
            session.cookies.clear(cookie.domain, cookie.path, cookie.name)
    safe_request(session, 'GET', login['location'], timeout=20)
    token = next((c.value for c in session.cookies if c.name == 'serviceToken'), None)
    user = login.get('cUserId') or next((c.value for c in session.cookies if c.name == 'cUserId'), None)
    if not token or not user:
        raise SavedAuthorizationInvalid('Service login did not issue credentials')
    login.setdefault('passToken', authorized.get('passToken'))
    return session, login, user, token


def validate_or_refresh(owned, credentials):
    session, authorized, user, token = credentials
    try:
        if check_authorization(owned, *credentials):
            return credentials
    except requests.HTTPError as error:
        if error.response is None or error.response.status_code not in (401, 403):
            raise
    except (ValueError, KeyError):
        # An expired service credential can return an unencrypted login response.
        pass
    refreshed = refresh_authorization(owned, *credentials)
    if not check_authorization(owned, *refreshed):
        raise RuntimeError('Service validation failed')
    return refreshed
