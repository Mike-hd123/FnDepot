"""Retire this installation's verified cloud storage on logout or uninstall."""
import argparse
import json
from pathlib import Path
import shutil
import sys

from cloud_devices import DELETE_URI
from identity_protocol import DIRECTORY_URI, directory_payload
from persistent_authorization import (CACHE_NAME, SavedAuthorizationInvalid, forget_authorization,
                                      load_authorization, validate_or_refresh)
from qr_directory_probe import signed_call
from ui_bridge import preflight, verify_account


class RetirementLoginRequired(RuntimeError):
    pass


RETIRED_IDENTITY = '.retired-identity'


def never_enrolled(root):
    # Account binding is persisted before requesting cloud certificates. A
    # partially enrolled or damaged identity must not be mistaken for a new one.
    identity = root / 'identity'
    if root.is_symlink() or identity.is_symlink():
        raise RuntimeError('identity_unavailable')
    evidence = [root / CACHE_NAME, *(identity / name for name in (
        'account-uid.json', 'mijia-cert2.pem', 'mijia-cert3.pem'))]
    return not any(path.exists() or path.is_symlink() for path in evidence)


def installation_present(owned, credentials):
    status, result = signed_call(*credentials, DIRECTORY_URI,
                                  directory_payload(owned['did'], 1000))
    if status != 200 or not isinstance(result, dict) or result.get('code') != 0:
        raise RuntimeError('directory_failed')
    data = result.get('result')
    rows = data.get('devices') if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) >= 1000:
        raise RuntimeError('directory_incomplete')
    seen = set()
    present = False
    for row in rows:
        try:
            info = json.loads(row['deviceInfo'])
            did, kind = info['did'], info['type']
        except (KeyError, TypeError, ValueError):
            raise RuntimeError('directory_incomplete') from None
        if (not isinstance(did, str) or not 1 <= len(did) <= 128 or
                not did.isascii() or any(ord(c) < 33 for c in did) or
                type(kind) is not int or did in seen):
            raise RuntimeError('directory_incomplete')
        seen.add(did)
        if did == owned['did']:
            if kind != 20:
                raise RuntimeError('device_type_mismatch')
            present = True
    return present


def retire(root):
    root = Path(root)
    if not root.is_absolute() or root.resolve() != root:
        raise RuntimeError('identity_unavailable')
    if never_enrolled(root):
        return 'not_registered'
    # Never accept a DID, account or device name from wizard/HTTP input, and do
    # not bypass the check that this installation's receiver has stopped.
    owned = preflight(root)
    try:
        credentials = load_authorization(root, owned)
    except SavedAuthorizationInvalid:
        raise RetirementLoginRequired('login_required') from None
    if credentials is None:
        raise RetirementLoginRequired('login_required')
    session = credentials[0]
    try:
        verify_account(owned, credentials[1].get('userId'))
        try:
            credentials = validate_or_refresh(owned, credentials)
        except SavedAuthorizationInvalid:
            raise RetirementLoginRequired('login_required') from None
        verify_account(owned, credentials[1].get('userId'))
        if not installation_present(owned, credentials):
            return 'already_absent'
        payload = {'bizCode': 1, 'deviceType': 20,
                   'did': owned['did'], 'originDid': owned['did']}
        status, result = signed_call(*credentials, DELETE_URI, payload)
        if status != 200 or not isinstance(result, dict) or result.get('code') != 0:
            raise RuntimeError('deletion_failed')
        if installation_present(owned, credentials):
            raise RuntimeError('deletion_unconfirmed')
        return 'removed'
    finally:
        session.close()


def finish_local_logout(root):
    root = Path(root)
    retired = root / RETIRED_IDENTITY
    if not retired.exists() and not retired.is_symlink():
        return False
    identity = root / 'identity'
    if (root.resolve() != root or retired.is_symlink() or not retired.is_dir() or
            identity.exists() or identity.is_symlink()):
        raise RuntimeError('identity_unavailable')
    forget_authorization(root)
    shutil.rmtree(retired)
    return True


def logout(root):
    root = Path(root)
    if finish_local_logout(root):
        return
    result = retire(root)
    if result != 'not_registered':
        # Mark cloud retirement as confirmed before clearing the encrypted cache.
        # If interrupted, the next worker can finish just the local cleanup.
        (root / 'identity').rename(root / RETIRED_IDENTITY)
        finish_local_logout(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--uninstall', action='store_true', required=True)
    args = parser.parse_args()
    try:
        print(json.dumps({'cloudDevice': retire(args.root)}))
        return 0
    except Exception:
        # API/requests exceptions can contain credentials or signed URLs.
        print(json.dumps({'error': '智能存储设备移除未完成，请重新登录后重试。'}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    sys.exit(main())
