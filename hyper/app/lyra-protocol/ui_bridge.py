"""NAS-local authorization and discovery. The UI supplies no NAS credentials."""
import argparse
import base64
import contextlib
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

import requests
from diagnostic_fault import fault_detail, forward_faults, FaultWindow
from discovery_version import advance_discovery_version
from storage_trace import forward_traces
from identity_protocol import native_device_info
from network_addresses import read_lan_bindings, usable_unicast_ipv4
from native_frames import encode_trusted_device, owned_nas_directory_frame
from qr_directory_probe import authorize, QRAuthorizationExpired, signed_call
from storage_brand import STORAGE_NAME, STORAGE_MODEL, STORAGE_VERSION, storage_name
from persistent_authorization import (load_authorization, save_authorization,
    forget_authorization, validate_or_refresh, SavedAuthorizationInvalid, login_device_id)
import runtime_paths

SESSION_SECONDS = 7 * 24 * 60 * 60
UPDATE_URI = '/appgateway/miot/miconnect_server/MiconnectService/dm/lyra/updateDevice'


class BridgeError(Exception):
    def __init__(self, code, *, status=None):
        self.code = code
        self.status = status
        super().__init__(code)


def emit(event, **values):
    print(json.dumps({'event': event, **values}, ensure_ascii=False), flush=True)


def qr_ready_proxy(callback):
    stream = sys.stdout
    def ready(*args):
        with contextlib.redirect_stdout(stream):
            callback(*args)
    return ready


def read_json(path):
    path = Path(path)
    if path.is_symlink():
        raise BridgeError('runtime_unavailable')
    return json.loads(path.read_text(encoding='utf-8'))


def preflight(root, allow_running=False):
    """Read an existing installation; never create or replace its identity."""
    root = Path(root)
    identity = root / 'identity'
    names = ('device-hash.bin', 'signing-key.pem', 'account-uid.json', 'uni-did.txt',
             'discovery-version.json', 'mijia-cert2.pem', 'mijia-cert3.pem')
    if root.is_symlink() or identity.is_symlink() or not all(
            (identity / name).is_file() and not (identity / name).is_symlink() for name in names):
        raise BridgeError('identity_missing')
    if not sys.platform.startswith('linux'):
        raise BridgeError('runtime_unavailable')
    digest = (identity / 'device-hash.bin').read_bytes()
    if len(digest) != 32:
        raise BridgeError('identity_missing')
    # Match certificate, signing key and account before requesting a QR.
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from account_pair_server import certificate_identity
    from certificate_identity import subject_parts
    key = serialization.load_pem_private_key((identity / 'signing-key.pem').read_bytes(), password=None)
    certificate = x509.load_pem_x509_certificate((identity / 'mijia-cert3.pem').read_bytes())
    did = base64.urlsafe_b64encode(digest).decode().rstrip('=')
    account = read_json(identity / 'account-uid.json')['account_uid']
    claimed = certificate_identity(certificate)
    if (claimed.did != did or claimed.uid_hash != subject_parts(account, digest)[0] or
            claimed.device_type != 20 or
            certificate.public_key().public_numbers() != key.public_key().public_numbers()):
        raise BridgeError('identity_missing')
    # A live PID must also belong to this installation, not a recycled process.
    ready_path = root / 'runtime-ready.json'
    if ready_path.is_file() and not allow_running:
        ready = read_json(ready_path)
        process = Path('/proc') / str(ready.get('pid', 0)) / 'cmdline'
        if process.is_file():
            command = process.read_bytes().split(b'\0')
            if os.fsencode(identity) in command and any(arg.endswith(b'/native_udp_server.py') for arg in command):
                raise BridgeError('service_busy')
    return {'did': did, 'digest': digest, 'account': account,
            'unique': (identity / 'uni-did.txt').read_text().strip()}


def local_address():
    """Determine the NAS interface; no phone address is needed for multicast."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(('8.8.8.8', 53))  # Route lookup; sends no datagram.
            address = probe.getsockname()[0]
        parsed = ipaddress.IPv4Address(address)
        if usable_unicast_ipv4(parsed):
            return address
    except OSError:
        pass
    raise BridgeError('network_unavailable')


def network_hosts(configured=None):
    if configured is None:
        return [local_address()]
    result = []
    for value in configured.split(','):
        try:
            address = ipaddress.IPv4Address(value.strip())
        except ipaddress.AddressValueError:
            continue
        if usable_unicast_ipv4(address) and str(address) not in result:
            result.append(str(address))
    if not result:
        raise BridgeError('network_unavailable')
    return result


def verify_account(owned, uid):
    if not isinstance(uid, (str, int)) or isinstance(uid, bool) or str(uid) != owned['account']:
        raise BridgeError('account_mismatch')


def bump_discovery_version(root):
    try:
        return advance_discovery_version(root)
    except (OSError, ValueError, KeyError):
        raise BridgeError('identity_missing') from None


def start_process(root, name, arguments):
    command = [sys.executable, '-B', '-u', '-X', 'utf8']
    if sys.flags.isolated:
        command.extend(['-IS', str(Path(__file__).resolve().with_name('runtime_entry.py'))])
    return subprocess.Popen([*command, str(Path(__file__).resolve().with_name(name)), *arguments],
        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_listener(root, process, cancelled):
    for _ in range(50):
        if cancelled.wait(.1):
            raise InterruptedError()
        status = process.poll()
        if status is not None:
            emit('diagnostic_error', code='listener_exit', detail={'exit': status})
            raise BridgeError('certificate_failed' if status == 78 else 'listener_failed')
        target = Path(root) / 'runtime-ready.json'
        if target.is_file() and read_json(target).get('pid') == process.pid:
            return
    raise BridgeError('listener_failed')


def publish(root, owned, host, session, authorized, user, token, *, listener=None, timeout=20, settings_file=None, kcp_port=49520):
    name = storage_name(settings_file)
    if listener is None:
        frame = owned_nas_directory_frame(owned['did'], name=name)
        services = False
    else:
        from networking_sync import service_frame
        ready = read_json(Path(root) / 'runtime-ready.json')
        services = ready.get('pid') == listener.pid and ready.get('dfs_ready') is True
        frame = encode_trusted_device({'device_name': name, 'device_type': 20,
            'device_id': owned['digest'].hex().upper().encode(),
            'device_id_short': owned['digest'][:4].hex().upper().encode(),
            'model_name': STORAGE_MODEL, 'os_version': STORAGE_VERSION,
            'medium_types': 128, 'kcp_port': kcp_port, 'ip': host, 'uni_did': owned['unique'],
            'state_version': read_json(Path(root) / 'identity/discovery-version.json')['state_version'],
            'mtu': 16383, 'business_services': [service_frame('DistributedFile', 'com.milink.service')] if services else []})
    inner = native_device_info(owned['did'], 20, {'net_service': base64.b64encode(frame).decode()})
    payload = {'bizCode': 1, 'did': owned['did'], 'originDid': owned['did'], 'deviceType': 20,
        'deviceInfo': json.dumps(inner, ensure_ascii=False, separators=(',', ':')), 'pushPolicy': 0}
    http, response = signed_call(session, authorized, user, token, UPDATE_URI, payload, timeout=timeout)
    if http != 200 or response.get('code') != 0:
        raise BridgeError('publication_failed')
    return services


def live_status(root, listener, discovery):
    discoveries = discovery if isinstance(discovery, (list, tuple)) else [discovery]
    if listener.poll() is not None or not any(process.poll() is None for process in discoveries):
        raise BridgeError('service_stopped')
    status = listener_status(root, listener)
    phone = {key: status[key] for key in ('state', 'authenticated', 'devices')} if status else {
        'state': 'waiting', 'authenticated': False, 'devices': []}
    if status.get('computerIds'):
        phone['computerIds'] = status['computerIds']
    return phone


def listener_status(root, listener):
    target = Path(root) / 'connection-status.json'
    status = read_json(target) if target.is_file() else {}
    if status.get('pid') == listener.pid and 0 <= time.time() - status.get('updatedAt', 0) < 6:
        return status
    return {}


def sync_discoveries(root, discoveries, bindings, settings_file, kcp_port=49520, faults=None):
    retired = []
    for address, (index, process) in list(discoveries.items()):
        status = process.poll()
        if bindings.get(address) == index and status is not None and faults is not None:
            faults.add('discovery_exit', {'exit': status})
        if bindings.get(address) != index or status is not None:
            retired.append(process)
            del discoveries[address]
    stop_processes(*retired)
    for address, index in bindings.items():
        if address in discoveries:
            continue
        arguments = ['--host', address, '--kcp-port', str(kcp_port), '--identity', str(Path(root) / 'identity'), '--duration', '0']
        if index:
            arguments.extend(['--interface-index', str(index)])
        if settings_file:
            arguments.extend(['--settings-file', str(settings_file)])
        try:
            discoveries[address] = (index, start_process(root, 'mdns_advertiser.py', arguments))
        except OSError as error:
            if faults is not None:
                faults.add("discovery_start", fault_detail(error))
            continue


def publication_host(available, preferred):
    if preferred in available:
        return preferred
    if len(available) > 1:
        try:
            routed = local_address()
            if routed in available:
                return routed
        except BridgeError:
            pass
    return next(iter(available), '')


def stop_processes(*processes):
    """Ask every owned service to stop before waiting on any one of them."""
    active = [process for process in processes if process is not None and process.poll() is None]
    failed = False
    for process in active:
        try:
            process.terminate()
        except OSError:
            failed = True
    deadline = time.monotonic() + 2
    killed = []
    for process in active:
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                killed.append(process)
            except OSError:
                failed = True
        except OSError:
            failed = True
    for process in killed:
        try:
            process.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            failed = True
    return failed


def main(root, storage_config=None, resume_only=False, settings_file=None, hosts=None,
         network_file=None, preferred_host=None, logout_only=False, account_storage=False, account_profiles=False, kcp_port=49520):
    request = json.loads(sys.stdin.readline())
    if request != {}:
        raise BridgeError('invalid_request')
    if logout_only:
        unbind_account(root)
        emit('closed')
        return
    cancelled = threading.Event()
    logout = threading.Event()
    storage_scope_ready = threading.Event()
    candidate_reply = threading.Event()
    candidate_accepted = False
    if threading.current_thread() is threading.main_thread():
        import signal
        signal.signal(signal.SIGTERM, lambda *_: cancelled.set())
    def commands():
        nonlocal candidate_accepted
        for line in sys.stdin:
            try:
                action = json.loads(line).get('action')
                if action == 'stop':
                    logout.set()
                    break
                if action == 'shutdown':
                    break
                if action == 'storage-scope-ready':
                    storage_scope_ready.set()
                if action in ('account-candidate-ready', 'account-candidate-rejected'):
                    candidate_accepted = action == 'account-candidate-ready'
                    candidate_reply.set()
            except (ValueError, AttributeError):
                continue
        cancelled.set()
    threading.Thread(target=commands, daemon=True).start()
    listener = session = None
    discoveries = {}
    publication_attempted = False
    try:
        from retire_installation import finish_local_logout
        finish_local_logout(root)
        try:
            owned = preflight(root)
        except BridgeError as error:
            if error.code != 'identity_missing' or os.environ.get('GUICANG_FPK_INSTALLATION') != '1':
                raise
            from installation_identity import initial_identity
            owned = initial_identity(root)
        addresses = (network_hosts(hosts) if hosts else []) if network_file else network_hosts(hosts)
        bindings = dict.fromkeys(addresses, 0)
        current = read_lan_bindings(network_file) if network_file else None
        if current is not None:
            bindings = current
        host = publication_host(bindings, preferred_host) if network_file else addresses[0]
        emit('connecting', name=storage_name(settings_file), host=host)
        if cancelled.is_set():
            return
        with tempfile.TemporaryDirectory(prefix='guicang-auth-') as folder:
            callback = qr_ready_proxy(lambda png, seconds: emit('qr',
                image=base64.b64encode(png).decode(), expiresAt=int(time.time() + seconds)))
            confirmed = qr_ready_proxy(lambda: emit('authorizing', phase='signing_in'))
            try:
                credentials = load_authorization(root, owned) if owned['account'] else None
                if credentials is not None:
                    session = credentials[0]
                    credentials = validate_or_refresh(owned, credentials)
            except requests.exceptions.SSLError:
                raise BridgeError('authorization_tls') from None
            except SavedAuthorizationInvalid:
                forget_authorization(root)
                if session is not None:
                    session.close()
                session = None
                credentials = None
            if credentials is None:
                if resume_only:
                    emit('login_required')
                    return
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        credentials = authorize(Path(folder), on_qr=callback, cancelled=cancelled,
                                                device_id=login_device_id(root,owned), on_confirmed=confirmed)
                except requests.exceptions.SSLError:
                    raise BridgeError('authorization_tls') from None
                except (requests.ConnectionError, requests.Timeout):
                    raise BridgeError('authorization_network') from None
                except requests.HTTPError as error:
                    # Only the HTTP status belongs in diagnostics, never the response or URL.
                    status = getattr(error.response, 'status_code', None)
                    raise BridgeError('authorization_service', status=status) from None
            session, authorized, user, token = credentials
            if owned['account'] is None:
                if account_profiles:
                    from managed_storage import storage_account_key
                    candidate_uid = str(authorized.get('userId', ''))
                    emit('account_candidate', accountKey=storage_account_key(candidate_uid),
                         idLastFour=candidate_uid[-4:] if len(candidate_uid) > 4 else '')
                    deadline = time.monotonic() + 10
                    while not candidate_reply.wait(.1):
                        if cancelled.is_set():
                            return
                        if time.monotonic() >= deadline:
                            raise BridgeError('account_storage_failed')
                    if not candidate_accepted:
                        raise BridgeError('account_already_saved')
                    if cancelled.is_set():
                        return
                emit('authorizing', phase='registering')
                from installation_identity import enroll
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        enroll(root, credentials)
                except InterruptedError:
                    raise
                except requests.exceptions.SSLError:
                    raise BridgeError('registration_tls') from None
                except (requests.ConnectionError, requests.Timeout):
                    raise BridgeError('registration_network') from None
                except Exception:
                    raise BridgeError('registration_failed') from None
                owned = preflight(root)
            verify_account(owned, authorized.get('userId'))
            uid = owned['account']
            id_last_four = uid[-4:] if len(uid) > 4 and uid.isascii() and uid.isdecimal() else ''
            if cancelled.is_set():
                return
            save_authorization(root, owned, session, authorized, user, token)
            if account_storage:
                from managed_storage import storage_account_key
                account_key = storage_account_key(owned['account'])
                emit('storage_scope', accountKey=account_key, idLastFour=id_last_four)
                storage_deadline = time.monotonic() + 45
                while not storage_scope_ready.wait(.1):
                    if cancelled.is_set():
                        return
                    if time.monotonic() >= storage_deadline:
                        raise BridgeError('account_storage_failed')
                if cancelled.is_set():
                    return
            emit('authorized', expiresAt=int(time.time()) + SESSION_SECONDS, idLastFour=id_last_four)
            bump_discovery_version(root)
            arguments = ['--host', host, '--port', str(kcp_port), '--identity', str(Path(root) / 'identity'),
                         '--events', str(Path(root) / 'events.jsonl'), '--duration', '0',
                         '--listen-hosts', ','.join(addresses)]
            if storage_config:
                arguments.extend(['--storage-config', str(storage_config)])
            if account_storage:
                arguments.append('--account-storage')
            if settings_file:
                arguments.extend(['--settings-file', str(settings_file)])
            if network_file:
                arguments.extend(['--network-file', str(network_file)])
            listener = start_process(root, 'native_udp_server.py', arguments)
            wait_listener(root, listener, cancelled)
            announced_bindings = None
            announced_name = storage_name(settings_file)
            announced_host = None
            worker_seq = local_seq = trace_seq = 0
            faults = FaultWindow()
            last_discovery = last_diagnostics = last_publish_failure = None
            published = attempted = None
            next_publish = 0
            deadline = time.monotonic() + SESSION_SECONDS
            next_check = time.monotonic() + 30 * 60
            while not cancelled.is_set():
                if time.monotonic() >= deadline:
                    emit('expired')
                    break
                exit_code = listener.poll()
                status = listener_status(root, listener)
                trace_seq = forward_traces(status, trace_seq, emit)
                worker_seq = forward_faults(status, worker_seq, emit)
                if exit_code is not None:
                    emit('diagnostic_error', code='listener_exit', detail={'exit': exit_code})
                    raise BridgeError('service_stopped')
                diagnostics = status.get('diagnostics', {})
                if diagnostics and diagnostics != last_diagnostics:
                    emit('connection_diagnostics', counters=diagnostics)
                    last_diagnostics = diagnostics
                if network_file:
                    current = read_lan_bindings(network_file)
                    if current is not None:
                        bindings = current
                    bound = status.get('hosts', [])
                    wanted = {address: index for address, index in bindings.items() if address in bound}
                else:
                    wanted = bindings
                name = storage_name(settings_file)
                if name != announced_name or announced_bindings is not None and wanted != announced_bindings:
                    bump_discovery_version(root)
                sync_discoveries(root, discoveries, wanted, settings_file, kcp_port, faults)
                local_seq = forward_faults({"faults": faults.snapshot()}, local_seq, emit)
                if announced_bindings is None and not network_file and cancelled.wait(.3):
                    return
                announced_bindings, announced_name = wanted, name
                available = {address: process for address, (_, process) in discoveries.items() if process.poll() is None}
                discovery = (len(bindings), len(wanted), len(available))
                if discovery != last_discovery:
                    emit('discovery_status', interfaces=discovery[0], listeners=discovery[1], advertisers=discovery[2])
                    last_discovery = discovery
                if not available and not network_file:
                    raise BridgeError('service_stopped' if published else 'discovery_failed')
                if preferred_host not in bindings:
                    preferred_host = None
                host = publication_host(available, preferred_host) if network_file else next(iter(available))
                if network_file and host != announced_host:
                    emit('network', host=host)
                    announced_host = host
                # Keep local discovery active if the new uplink cannot reach the account service yet.
                if host:
                    ready_path = Path(root) / 'runtime-ready.json'
                    ready = read_json(ready_path) if ready_path.is_file() else {}
                    services = ready.get('pid') == listener.pid and ready.get('dfs_ready') is True
                    # A directory reload advances the same version phones see over mDNS,
                    # even when the host, name and file-service availability stay the same.
                    version = read_json(Path(root) / 'identity/discovery-version.json')['state_version']
                    desired = (host, name, services, tuple(wanted.items()), version)
                    if desired != attempted:
                        next_publish = 0
                    if (desired != published or last_publish_failure is not None) and time.monotonic() >= next_publish:
                        attempted = desired
                        publication_attempted = True
                        try:
                            announced_services = publish(root, owned, host, session, authorized, user, token,
                                listener=listener, timeout=3, settings_file=settings_file, kcp_port=kcp_port)
                            published = (host, name, announced_services, tuple(wanted.items()), version)
                            last_publish_failure = None
                            emit('published', name=name, dfsReady=announced_services)
                        except Exception as error:
                            # A timeout may have changed the remote record. Re-publish even
                            # if the network or storage later reverts to the previous state.
                            code = ('tls' if isinstance(error, requests.exceptions.SSLError) else
                                    'network' if isinstance(error, requests.exceptions.RequestException) else
                                    'publication_failed')
                            if (desired, code) != last_publish_failure:
                                emit('publication_retry', code=code, detail=fault_detail(error))
                                last_publish_failure = (desired, code)
                            if not network_file and published is None:
                                raise
                            next_publish = time.monotonic() + 10
                    try:
                        phone = live_status(root, listener, list(available.values()))
                        computer_ids = phone.pop('computerIds', [])
                        emit('status', phone=phone, computerIds=computer_ids)
                    except BridgeError:
                        if not network_file or listener.poll() is not None:
                            raise
                else:
                    published = attempted = None
                    last_publish_failure = None
                if host and time.monotonic() >= next_check:
                    try:
                        session, authorized, user, token = validate_or_refresh(owned, (session, authorized, user, token))
                        save_authorization(root, owned, session, authorized, user, token)
                        deadline = time.monotonic() + SESSION_SECONDS
                        emit('authorized', expiresAt=int(time.time()) + SESSION_SECONDS, idLastFour=id_last_four)
                        next_check = time.monotonic() + 30 * 60
                    except SavedAuthorizationInvalid:
                        forget_authorization(root)
                        emit('expired')
                        break
                    except Exception as error:
                        emit("diagnostic_error", code="refresh_authorization", detail=fault_detail(error))
                        # A temporary outage must not erase reusable credentials.
                        next_check = time.monotonic() + 60
                cancelled.wait(2)
    except InterruptedError:
        pass
    except Exception:
        if not logout.is_set():
            raise
    finally:
        cleanup_failed = stop_processes(*(process for _, process in discoveries.values()), listener)
        if logout.is_set():
            if cleanup_failed:
                emit('error', code='logout_failed')
            else:
                unbind_account(root)
        elif publication_attempted and session is not None:
            try:
                publish(root, owned, host, session, authorized, user, token, timeout=3, settings_file=settings_file)
            except Exception:
                cleanup_failed = True
        if session is not None:
            session.cookies.clear()
            session.close()
        if cleanup_failed and not logout.is_set():
            emit('error', code='cleanup_failed')
        emit('closed')


def unbind_account(root):
    from retire_installation import RetirementLoginRequired, logout
    try:
        logout(root)
    except RetirementLoginRequired:
        emit('error', code='logout_login_required')
    except Exception as error:
        emit('error', code='logout_failed', detail=fault_detail(error))
    else:
        emit('unbound')


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=runtime_paths.var_dir() / 'lyra-bridge')
    parser.add_argument('--storage-config', type=Path)
    parser.add_argument('--resume-only', action='store_true')
    parser.add_argument('--logout', action='store_true')
    parser.add_argument('--account-storage', action='store_true')
    parser.add_argument('--account-profiles', action='store_true')
    parser.add_argument('--kcp-port', type=int, default=49520)
    parser.add_argument('--settings-file', type=Path)
    parser.add_argument('--hosts', help='Local interface IPv4 addresses enumerated by the console')
    parser.add_argument('--network-file', type=Path, help='Live local LAN bindings from the console')
    parser.add_argument('--preferred-host', help='Prefer this NAS address while its link is active')
    args = parser.parse_args()
    try:
        main(args.root, args.storage_config, args.resume_only, args.settings_file, args.hosts,
             args.network_file, args.preferred_host, args.logout, args.account_storage, args.account_profiles, args.kcp_port)
    except Exception as error:
        code = error.code if isinstance(error, BridgeError) else (
            'qr_expired' if isinstance(error, QRAuthorizationExpired) else
            'network_error' if isinstance(error, (OSError, TimeoutError)) else 'connection_failed')
        status = error.status if isinstance(error, BridgeError) else None
        emit('error', code=code, detail=fault_detail(error), **({'status': status} if isinstance(status, int) and 400 <= status <= 599 else {}))
        sys.exit(1)
