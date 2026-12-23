"""Isolated entry for the installed protocol and its children, never the data dir."""
from pathlib import Path
import runpy
import sys


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.utf8_mode):
        raise SystemExit('Protocol isolation required')
    source = Path(__file__).resolve().parent
    runtime = Path(sys.executable).resolve().parents[1]
    if Path(sys.prefix).resolve() != runtime:
        raise SystemExit('Unexpected interpreter prefix')
    sys.path.extend([str(source), str(runtime / 'lib/python3.12/site-packages')])
    sys.argv.pop(0)
    if sys.argv[0] == '--check':
        import ui_bridge, native_udp_server, mdns_advertiser, cloud_devices, installation_identity
        import dfs_runtime, retire_installation
        from account_pair_server import public_root
        public_root()
        # Exercise the same HTTPS trust store used for QR login, offline.
        import requests, ssl
        ssl.create_default_context(cafile=requests.certs.where())
        return
    script = Path(sys.argv[0])
    if script.parent != source or script.name not in {
            'ui_bridge.py', 'native_udp_server.py', 'mdns_advertiser.py', 'cloud_devices.py'}:
        raise SystemExit('Invalid protocol entry')
    runpy.run_path(str(script), run_name='__main__')


if __name__ == '__main__':
    main()
