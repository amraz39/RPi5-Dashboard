#!/bin/bash
# Run manually on the Pi: sudo bash install-recovery.sh <Pi-IP>
set -eu
if [ "$(id -u)" != 0 ] || [ -z "${SUDO_USER:-}" ] || [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
    echo 'Usage: sudo bash install-recovery.sh <Pi-IP> [DNS-name]' >&2; exit 1
fi
ip_address=$1
san="IP:$ip_address"
if [ "$#" -eq 2 ]; then
    if [[ ! "$2" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]]; then echo 'Invalid DNS name' >&2; exit 1; fi
    san="$san,DNS:$2"
fi
if [[ ! "$ip_address" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
    echo 'Supply the local Pi IPv4 address.' >&2; exit 1
fi
if ! ip -o -4 addr show | awk '{print $4}' | cut -d/ -f1 | grep -Fxq "$ip_address"; then
    echo 'That IP address is not assigned to this Pi. Check with hostname -I.' >&2; exit 1
fi
for cmd in openssl python3 systemctl; do command -v "$cmd" >/dev/null || { echo "$cmd is missing" >&2; exit 1; }; done
test -r recovery_service.py || { echo 'Run from the folder containing recovery_service.py' >&2; exit 1; }
secret_dir=/etc/rpi-dashboard-recovery
client_dir=$(getent passwd "$SUDO_USER" | cut -d: -f6)/rpi-recovery-client
if [ -e "$secret_dir" ] || [ -e /etc/rpi-dashboard-recovery.env ] || [ -e /etc/systemd/system/rpi-dashboard-recovery.service ] || [ -e /opt/rpi-dashboard/recovery_service.py ] || [ -e "$client_dir" ]; then
    echo 'Recovery files already exist; refusing to overwrite them.' >&2; exit 1
fi
umask 077
install -d -m 700 "$secret_dir"
install -d -m 755 /opt/rpi-dashboard
cd "$secret_dir"
openssl req -x509 -newkey rsa:3072 -nodes -days 3650 -keyout ca.key -out ca.crt -subj '/CN=RPi Recovery CA' >/dev/null 2>&1
openssl req -newkey rsa:3072 -nodes -keyout server.key -out server.csr -subj '/CN=RPi recovery server' >/dev/null 2>&1
printf 'subjectAltName=%s\nextendedKeyUsage=serverAuth\n' "$san" > server.ext
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out server.crt -days 825 -sha256 -extfile server.ext >/dev/null 2>&1
openssl req -newkey rsa:3072 -nodes -keyout client.key -out client.csr -subj '/CN=RPi dashboard client' >/dev/null 2>&1
printf 'extendedKeyUsage=clientAuth\n' > client.ext
openssl x509 -req -in client.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out client.crt -days 825 -sha256 -extfile client.ext >/dev/null 2>&1
install -m 755 "$OLDPWD/recovery_service.py" /opt/rpi-dashboard/recovery_service.py
cat > /etc/rpi-dashboard-recovery.env <<EOF
RECOVERY_BIND=$ip_address
RECOVERY_PORT=8767
RECOVERY_CERT=$secret_dir/server.crt
RECOVERY_KEY=$secret_dir/server.key
RECOVERY_CLIENT_CA=$secret_dir/ca.crt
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
install -d -o "$SUDO_USER" -m 700 "$client_dir"
for file in ca.crt client.crt client.key; do install -o "$SUDO_USER" -m 600 "$secret_dir/$file" "$client_dir/$file"; done
systemctl daemon-reload
systemctl enable --now rpi-dashboard-recovery
systemctl is-active --quiet rpi-dashboard-recovery
echo "Recovery service started. Client files are in $client_dir"
