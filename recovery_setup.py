"""One-time recovery provisioning over an already trusted SSH connection."""
import base64
import os
import re
import subprocess
import sys
import ssl
import hashlib
import requests
import recovery_identity
from pathlib import Path


def store_credentials(files, device_id):
    """Store a verified device's credentials in a portable, access-restricted folder."""
    private = Path('recovery_credentials') / 'devices' / device_id
    private.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        identity = subprocess.run(['whoami'], capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(['icacls', str(private), '/inheritance:r', '/grant:r', identity + ':(OI)(CI)F', '*S-1-5-18:(OI)(CI)F'],
                       capture_output=True, text=True, check=True)
    for name, contents in files.items():
        path = private / name
        if path.exists() and path.read_bytes() != contents and path.stat().st_size:
            raise RuntimeError(f'A different {name} already exists for device {device_id[:12]}; refusing to overwrite it')
        path.write_bytes(contents)
    try:
        ssl.create_default_context(cafile=str(private / 'ca.crt')).load_cert_chain(str(private / 'client.crt'), str(private / 'client.key'))
    except (OSError, ssl.SSLError) as exc:
        raise RuntimeError('The certificate authority, client certificate or key is invalid') from exc
    return {'server_ca': (private / 'ca.crt').as_posix(), 'client_cert': (private / 'client.crt').as_posix(),
            'client_key': (private / 'client.key').as_posix()}


def make_portable(profile):
    names = {'ca.crt': 'server_ca', 'client.crt': 'client_cert', 'client.key': 'client_key'}
    files = {name: Path(profile[field]).read_bytes() for name, field in names.items()}
    actual_id = hashlib.sha256(ssl.PEM_cert_to_DER_cert(files['ca.crt'].decode('ascii'))).hexdigest()
    if actual_id != profile['device_id']:
        raise ValueError('Certificate authority does not match the device ID')
    return dict(profile, **store_credentials(files, actual_id))


def provision(host, user, existing_profiles=None, ssh_alias=None):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.\-]*', host):
        raise ValueError('Host must be a DNS name or IPv4 address')
    if not re.fullmatch(r'[a-z_][a-z0-9_-]*\$?', user):
        raise ValueError('Invalid SSH username')
    ssh_host = ssh_alias or host
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.\-]*', ssh_host):
        raise ValueError('SSH target must be an IPv4 address, DNS name or SSH alias')
    target = user + '@' + ssh_host
    ssh = ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
           '-o', 'ConnectTimeout=8', target]
    # Read a bundled service source, not a downloaded script.
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).parent))
    service_path = base / 'recovery_service.py'
    # Older frozen builds may not bundle the service; use the file beside the EXE.
    if not service_path.is_file() and getattr(sys, 'frozen', False):
        service_path = Path(sys.executable).resolve().parent / 'recovery_service.py'
    if not service_path.is_file():
        raise FileNotFoundError('recovery_service.py is missing: rebuild with --add-data "recovery_service.py;." or place it beside the EXE')
    service_source = service_path.read_bytes()
    payload = base64.b64encode(service_source).decode('ascii')
    server_san = ('IP:' if re.fullmatch(r'[0-9.]+', host) else 'DNS:') + host
    script = r'''set -eu
dir=/etc/rpi-dashboard-recovery
if [ -e "$dir" ] || [ -e /etc/rpi-dashboard-recovery.env ] || [ -e /etc/systemd/system/rpi-dashboard-recovery.service ] || [ -e /opt/rpi-dashboard/recovery_service.py ]; then
  if [ -s "$dir/ca.crt" ] && [ -s "$dir/client.crt" ] && [ -s "$dir/client.key" ] && [ -e /etc/rpi-dashboard-recovery.env ] && systemctl is-active --quiet rpi-dashboard-recovery; then
    echo 'Existing active recovery service found; reusing credentials.'; exit 0
  fi
  echo 'Partial or inactive recovery installation found; refusing to overwrite it.' >&2; exit 1
fi
install -d -m 700 "$dir"
install -d -m 755 /opt/rpi-dashboard
cd "$dir"
umask 077
openssl req -x509 -newkey rsa:3072 -nodes -days 3650 -keyout ca.key -out ca.crt -subj '/CN=RPi Recovery CA' >/dev/null 2>&1
openssl req -newkey rsa:3072 -nodes -keyout server.key -out server.csr -subj '/CN=RPi recovery server' >/dev/null 2>&1
printf 'subjectAltName=%s\nextendedKeyUsage=serverAuth\n' '__SAN__' > server.ext
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out server.crt -days 825 -sha256 -extfile server.ext >/dev/null 2>&1
openssl req -newkey rsa:3072 -nodes -keyout client.key -out client.csr -subj '/CN=RPi dashboard client' >/dev/null 2>&1
printf 'extendedKeyUsage=clientAuth\n' > client.ext
openssl x509 -req -in client.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out client.crt -days 825 -sha256 -extfile client.ext >/dev/null 2>&1
printf '%s' '__PAYLOAD__' | base64 -d > /opt/rpi-dashboard/recovery_service.py
chmod 755 /opt/rpi-dashboard/recovery_service.py
bind=$(ip route get 1.1.1.1 | sed -n 's/.* src \([^ ]*\).*/\1/p' | head -n 1)
if [ -z "$bind" ]; then echo 'Could not find local bind address' >&2; exit 1; fi
cat > /etc/rpi-dashboard-recovery.env <<EOF
RECOVERY_BIND=$bind
RECOVERY_PORT=8767
RECOVERY_CERT=$dir/server.crt
RECOVERY_KEY=$dir/server.key
RECOVERY_CLIENT_CA=$dir/ca.crt
EOF
chmod 600 /etc/rpi-dashboard-recovery.env
cat > /etc/systemd/system/rpi-dashboard-recovery.service <<'EOF'
[Unit]
Description=RPi dashboard authenticated emergency recovery
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=root
EnvironmentFile=/etc/rpi-dashboard-recovery.env
ExecStart=/usr/bin/python3 /opt/rpi-dashboard/recovery_service.py
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
CapabilityBoundingSet=CAP_SYS_BOOT
AmbientCapabilities=CAP_SYS_BOOT
ProtectHome=true
PrivateTmp=true
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now rpi-dashboard-recovery
systemctl is-active --quiet rpi-dashboard-recovery
'''.replace('__SAN__', server_san).replace('__PAYLOAD__', payload)
    completed = subprocess.run(ssh + ['sudo', '-n', 'bash', '-s'], input=script.encode('utf-8'),
                               capture_output=True, timeout=90)
    if completed.returncode:
        raise RuntimeError('Setup failed over SSH: ' + completed.stderr.decode('utf-8', errors='replace').strip()[-600:])
    # Read all credentials through the trusted SSH connection before writing anything.
    files = {}
    for name in ('ca.crt', 'client.crt', 'client.key'):
        result = subprocess.run(ssh + ['sudo', '-n', 'cat', '/etc/rpi-dashboard-recovery/' + name],
                                capture_output=True, timeout=15, check=True)
        if not result.stdout.strip():
            raise RuntimeError(f'The Pi returned an empty {name}; setup cannot continue')
        files[name] = result.stdout
    try:
        ca_pem = files['ca.crt'].decode('ascii')
        ssl.create_default_context(cadata=ca_pem)
        device_id = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca_pem)).hexdigest()
    except (UnicodeError, ValueError, ssl.SSLError) as exc:
        raise RuntimeError('The Pi returned an invalid CA certificate; setup cannot continue') from exc

    # Reuse an existing credential set only when it exactly matches this Pi's files.
    for profile in existing_profiles or []:
        try:
            if profile.get('device_id') != device_id:
                continue
            names = {'ca.crt': 'server_ca', 'client.crt': 'client_cert', 'client.key': 'client_key'}
            if all(Path(profile[field]).read_bytes() == files[name] for name, field in names.items()):
                response = recovery_identity.verified_request('GET', f'https://{host}:8767/health', profile, timeout=8)
                if response.status_code != 204:
                    raise ValueError(f'Unexpected health status {response.status_code}')
                # Existing project-local sets can be reused without duplicating them.
                expected = (Path.cwd() / 'recovery_credentials' / 'devices' / device_id).resolve()
                if Path(profile['server_ca']).resolve().parent == expected:
                    return dict(profile, url=f'https://{host}:8767/reboot', device_id=device_id)
        except (KeyError, OSError, requests.RequestException, ValueError):
            continue

    paths = store_credentials(files, device_id)
    try:
        response = recovery_identity.verified_request('GET', f'https://{host}:8767/health', paths, timeout=8)
        if response.status_code != 204:
            raise ValueError(f'Unexpected health status {response.status_code}')
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError('Credentials were copied, but the authenticated recovery check failed. Check the route, port and certificate address: ' + str(exc)) from exc
    return dict(paths, url=f'https://{host}:8767/reboot', device_id=device_id)
