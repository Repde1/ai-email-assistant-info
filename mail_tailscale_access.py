#!/usr/bin/env python3
"""Opt-in HTTPS access for the existing loopback dashboard via Tailscale Serve.
Run --configure-identity or --configure as your ordinary desktop user; no network sharing is enabled by this script.
"""
from __future__ import annotations
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / 'dashboard_tailscale.json'
DASHBOARD = ROOT / 'mail_dashboard_v5.py'
DASHBOARD_HTTPS_PORT = 8444
LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'


def validate_hostname(value):
    if not isinstance(value, str):
        raise ValueError('Missing Tailscale DNS name.')
    value = value.lower().removesuffix('.')
    if len(value) > 253 or not re.fullmatch(rf'{LABEL}\.{LABEL}\.ts\.net', value, re.ASCII):
        raise ValueError('Expected the exact device-name.tailnet-name.ts.net DNS name.')
    return value


def validate_login(value):
    # Accept a single exact ASCII login, not an allow-all wildcard or a display name.
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+@%-]{0,253}', value, re.ASCII):
        raise ValueError('Missing or unsupported Tailscale account login.')
    return value


def load_access(path=None):
    path = Path(CONFIG if path is None else path)
    if not path.exists():
        return None, None
    try:
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError('Insecure Tailscale configuration file.')
        with path.open(encoding='utf-8') as stream:
            data = json.loads(stream.read(4097))
        if not isinstance(data, dict) or set(data) not in ({'hostname'}, {'hostname', 'login'}):
            raise ValueError('Invalid Tailscale configuration.')
        return validate_hostname(data['hostname']), validate_login(data['login']) if 'login' in data else None
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError('Invalid or insecure dashboard Tailscale configuration. Refusing to start.') from exc


def load_hostname(path=None):
    return load_access(path)[0]


def dashboard_authority(hostname):
    """The exact HTTPS host and port used by Serve and mobile notification links."""
    return f'{validate_hostname(hostname)}:{DASHBOARD_HTTPS_PORT}'


def load_endpoint(path=None):
    hostname, login = load_access(path)
    return (dashboard_authority(hostname) if hostname else None), login


def is_tailnet_ip(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        addr = ipaddress.ip_address(value)
        return addr in ipaddress.ip_network('100.64.0.0/10') or addr in ipaddress.ip_network('fd7a:115c:a1e0::/48')
    except ValueError:
        return False


def one(headers, key):
    values = headers.get_all(key, [])
    return values[0] if len(values) == 1 else ('' if not values else None)


def denied(reason):
    # Fixed reason codes only: no headers, email contents, URLs or credentials.
    print('Dashboard access denied: ' + reason, file=sys.stderr, flush=True)
    return False


def allowed(handler, *, post=False):
    """Require a dashboard password or explicitly configured Serve identity.
    Trust the local host and Tailscale Serve, never a public or LAN proxy.
    The existing password check (if configured) and CSRF checks run afterwards.
    """
    headers = handler.headers
    if handler.client_address[0] != '127.0.0.1':
        return denied('non-loopback peer')
    host = one(headers, 'Host')
    origin = one(headers, 'Origin')
    site = one(headers, 'Sec-Fetch-Site')
    proxy_host = one(headers, 'X-Forwarded-Host')
    proto = one(headers, 'X-Forwarded-Proto')
    if None in (host, origin, site, proxy_host, proto) or not host:
        return denied('missing host or duplicate request headers')
    # Deny public Funnel, even if someone mistakenly reconfigures the Serve port.
    if headers.get_all('Tailscale-Funnel-Request', []):
        return denied('Funnel request')
    port = handler.server.server_address[1]
    if host in (f'127.0.0.1:{port}', f'localhost:{port}'):
        # Local requests must not be reverse-proxied under a local Host.
        if proxy_host or proto or headers.get_all('Forwarded', []):
            return denied('proxied local host')
        if site == 'cross-site':
            return denied('cross-site local request')
        expected = {'http://' + host}
    else:
        hostname = getattr(handler.server, 'tailscale_hostname', None)
        login = getattr(handler.server, 'tailscale_login', None)
        if not hostname or not (login or getattr(handler.server, 'password_config', None)):
            return denied('remote access not configured')
        # Accept only the exact configured HTTPS hostname (not any .ts.net name).
        authorities = (hostname,) if ':' in hostname else (hostname, hostname + ':443')
        if host not in authorities or proxy_host != host or proto != 'https':
            return denied('HTTPS host or forwarded headers mismatch')
        if login:
            # Serve removes incoming identity headers and supplies the authenticated
            # user. Missing, duplicate, wrong-user and Funnel requests fail closed.
            if one(headers, 'Tailscale-User-Login') != login or not is_tailnet_ip(one(headers, 'X-Forwarded-For')):
                return denied('Tailscale identity or forwarded address mismatch')
        # A notification click can be a cross-site top-level navigation. Permit
        # only the read-only landing page, not frames, fetches, or mutations.
        if site == 'cross-site' and not (
                not post and getattr(handler, 'command', None) == 'GET'
                and getattr(handler, 'path', None) == '/'
                and one(headers, 'Sec-Fetch-Mode') == 'navigate'
                and one(headers, 'Sec-Fetch-Dest') == 'document'):
            return denied('cross-site request is not a dashboard navigation')
        expected = {'https://' + authority for authority in authorities}
    if post and origin not in expected:
        # Some same-origin browsers omit/serialize Origin as null due to referrer policy.
        # The existing unpredictable CSRF token is still required for every POST.
        if origin not in ('', 'null') or site != 'same-origin':
            return denied('POST origin mismatch')
    return True


POST_OLD = '''        port=self.server.server_address[1]
        host=self.headers.get('Host','')
        origin=self.headers.get('Origin','')
        if (host not in (f'127.0.0.1:{port}',f'localhost:{port}')
                or self.headers.get('Sec-Fetch-Site')=='cross-site'
                or (origin != 'http://'+host and not (origin in ('','null') and self.headers.get('Sec-Fetch-Site')=='same-origin'))):
            self.send_error(403); return'''
GET_OLD = '''        host = self.headers.get('Host', '')
        port = self.server.server_address[1]
        if host not in (f'127.0.0.1:{port}', f'localhost:{port}') or self.headers.get('Sec-Fetch-Site') == 'cross-site':
            self.send_error(403)
            return'''
REPLACEMENTS = (
    ('import mail_dashboard_auth as auth\n', 'import mail_dashboard_auth as auth\nimport mail_tailscale_access as tailscale_access\n'),
    (POST_OLD, '        if not tailscale_access.allowed(self, post=True):\n            self.send_error(403); return'),
    (GET_OLD, '        if not tailscale_access.allowed(self):\n            self.send_error(403); return'),
    ('    try: password_config=auth.load_password()\n', '    try:\n        password_config=auth.load_password()\n        tailscale_hostname,tailscale_login=tailscale_access.load_endpoint()\n'),
    ('            server.password_config=password_config\n', '''            server.password_config=password_config
            server.tailscale_hostname=tailscale_hostname
            server.tailscale_login=tailscale_login
            if tailscale_hostname:
                print('Tailscale HTTPS: '+('https://'+tailscale_hostname+'/' if password_config or tailscale_login else 'blocked until authentication is configured'),flush=True)
'''),
)


OLD_PATCHED_START = '        tailscale_hostname=tailscale_access.load_hostname()\n'
PREVIOUS_PATCHED_START = '        tailscale_hostname,tailscale_login=tailscale_access.load_access()\n'
NEW_PATCHED_START = '        tailscale_hostname,tailscale_login=tailscale_access.load_endpoint()\n'
OLD_PATCHED_SERVER = """            server.tailscale_hostname=tailscale_hostname
            if tailscale_hostname:
                print('Tailscale HTTPS: '+('https://'+tailscale_hostname+'/' if password_config else 'blocked until a password is configured'),flush=True)
"""
NEW_PATCHED_SERVER = REPLACEMENTS[-1][1].split('            server.password_config=password_config\n',1)[1]


def patched_source(source):
    # Upgrade the recognized earlier Tailscale patch, if it is present.
    for old, new in ((OLD_PATCHED_START,NEW_PATCHED_START),(PREVIOUS_PATCHED_START,NEW_PATCHED_START),(OLD_PATCHED_SERVER,NEW_PATCHED_SERVER)):
        if old in source:
            if source.count(old) != 1 or new in source:
                raise ValueError('Ambiguous existing Tailscale patch.')
            source = source.replace(old,new,1)
    # Fail closed on unrecognized source instead of replacing an entire dashboard,
    # which would overwrite features added in other versions.
    for old, new in REPLACEMENTS:
        if new in source:
            if source.count(new) != 1:
                raise ValueError('Duplicate dashboard patch. No changes made.')
            continue
        if source.count(old) != 1:
            raise ValueError('Unrecognized dashboard version. No changes made.')
        source = source.replace(old, new, 1)
    source = source.replace("if password_config else 'disabled; localhost only'),flush=True)",
                            "if password_config else ('disabled; Tailscale account authentication enabled' if tailscale_login else 'disabled; localhost only')),flush=True)")
    compile(source, str(DASHBOARD), 'exec')
    return source


def connection_settings(data, identity=False):
    if not isinstance(data, dict) or data.get('BackendState') != 'Running':
        raise ValueError('Tailscale is not connected. Run sudo tailscale up first.')
    node = data.get('Self') or {}
    hostname = validate_hostname(node.get('DNSName'))
    settings = {'hostname': hostname}
    if identity:
        if node.get('Tags'):
            raise ValueError('This PC is tagged, so no personal owner login can be inferred.')
        user = (data.get('User') or {}).get(str(node.get('UserID')), {})
        settings['login'] = validate_login(user.get('LoginName'))
    return settings


def configure(identity=False):
    import mail_dashboard_auth as auth
    from mail_reliability import atomic_write, write_json
    password = auth.load_password()
    if password is None and not identity:
        raise ValueError('Set a dashboard password or explicitly use --configure-identity.')
    if DASHBOARD.is_symlink() or not DASHBOARD.is_file():
        raise ValueError('Dashboard file missing or symlinked.')
    old = DASHBOARD.read_text(encoding='utf-8')
    new = patched_source(old)
    # Query the running local Tailscale client; never take a hostname from email.
    process = subprocess.run(['tailscale', 'status', '--json'], capture_output=True, text=True, timeout=20)
    if process.returncode:
        # Do not dump raw status JSON or other potentially private data.
        diagnostic = ' '.join(process.stderr.split())[:350]
        raise ValueError(f'tailscale status --json exited {process.returncode}. {diagnostic} Run tailscale status to diagnose.')
    settings = connection_settings(json.loads(process.stdout), identity=identity)
    hostname = settings['hostname']
    if new != old:
        backup = DASHBOARD.with_name(DASHBOARD.name + '.before-tailscale.bak')
        if not backup.exists():
            with backup.open('x', encoding='utf-8') as stream:
                stream.write(old)
        atomic_write(DASHBOARD, lambda stream: stream.write(new))
    write_json(CONFIG, settings)
    if identity:
        print('Allowed Tailscale account: ' + settings['login'])
        if password is not None:
            print('A dashboard password is still enabled. Remove it separately if desired.')
    print('Dashboard configured for https://' + dashboard_authority(hostname) + '/')
    print('Restart the dashboard, then configure Tailscale Serve. No port was opened by this script.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--configure', action='store_true')
    group.add_argument('--configure-identity', action='store_true', help='Use the PC owner identity for private access.')
    group.add_argument('--disable', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    if os.geteuid() == 0:
        raise ValueError('Run as your normal user, not sudo.')
    if args.disable:
        CONFIG.unlink(missing_ok=True)
        print('Remote dashboard access disabled on next dashboard restart. Also turn off its Tailscale Serve route.')
    else:
        configure(identity=args.configure_identity)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print('Tailscale setup failed: ' + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__), file=sys.stderr)
        raise SystemExit(1)
