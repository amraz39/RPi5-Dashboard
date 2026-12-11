# Raspberry Pi system dashboard

A desktop dashboard for monitoring Raspberry Pi systems. A Python exporter on each Pi samples system information and serves it over HTTP; the PySide6 desktop app displays the latest snapshot. An optional, separate recovery service provides an authenticated emergency reboot.

## Features

- CPU usage and temperature, memory, filesystem space, storage and network throughput, uptime, fan and Wi-Fi readings where available.
- Docker container states and resource use when Docker is available and the exporter user has access.
- Diagnostic indicators for sample freshness, CPU temperature, memory, filesystem space and mode, NVMe controller and SMART, outbound connectivity, SSH service, power/throttling, Docker and recovery. Hover over each for the meaning of its status.
- Local JSON diagnostic reports. Reports can include addresses and container names; keep them private.
- Multiple dashboard addresses and optional certificate-authenticated recovery for multiple Pis, including Pis that use the same IP address on different networks.

Green means the **specific check** succeeded; it is not proof that the entire device is healthy. An unavailable or stale check is unknown. The internet probe tests one outbound TCP destination, and an active SSH service does not guarantee a successful login.

## Components

| File | Purpose |
|---|---|
| `rpi5_dashboard.py` | Desktop UI |
| `metrics_exporter.py` | Pi metrics exporter |
| `metrics_exporter.service.example` | Example systemd unit; edit before use |
| `recovery_service.py` | Optional, independent recovery service |
| `recovery_setup.py`, `recovery_identity.py` | Provisioning and device identification |
| `install-recovery.sh` | Optional manual installer |
| `RECOVERY_SETUP.md` | Recovery setup, security and portability |
| `config.json.SAMPLE` | Sample dashboard configuration |

## Install the metrics exporter

On Raspberry Pi OS, copy `metrics_exporter.py` to a directory owned by the account that will run it. Install Flask, psutil and Gunicorn using the Python package management method appropriate for your OS. For example, in a virtual environment:

```bash
python3 -m venv ~/rpi-dashboard/.venv
~/rpi-dashboard/.venv/bin/pip install flask psutil gunicorn
```

For startup under systemd, copy `metrics_exporter.service.example` to `/etc/systemd/system/metrics_exporter.service`, edit the user, working directory and Gunicorn path, then run:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now metrics_exporter
sudo systemctl status metrics_exporter --no-pager
```

Test from the Pi with `curl http://127.0.0.1:8765/metrics`. The exporter uses one Gunicorn worker and multiple threads; additional workers would create separate samplers. The first request can return 503 until sampling completes. The exporter reports `sampled_at` so clients can distinguish old snapshots from fresh data.

**Network exposure:** `/metrics` does not provide authentication by itself and can disclose system and container details. Restrict it to a trusted network or VPN, or put it behind an appropriately authenticated TLS proxy. Do not expose it directly to the public internet.

SMART reads use an existing `smartctl` installation when available. They first try direct device access and then `sudo -n` if it is already permitted; the exporter does not install packages or change sudo rules. A missing tool or permission produces an unknown status. Docker diagnostics likewise require access to Docker.

## Install the desktop app

Create a Python 3.10+ virtual environment and install PySide6 and requests:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install PySide6 requests
Copy-Item config.json.SAMPLE config.json
```

Edit `config.json` for your Pi addresses, then run from the project directory:

```powershell
.\.venv\Scripts\python.exe rpi5_dashboard.py
```

`config.json` and private recovery credentials are local files and must not be committed. The program resolves the configuration and relative credential paths from its working directory, so launch it from the directory containing `config.json`.

## Build a Windows executable

With the virtual environment prepared, run from the project directory:

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller --onefile --windowed `
  --add-data "recovery_service.py;." --distpath "." rpi5_dashboard.py
```

The EXE is placed beside `config.json`. Close it before rebuilding. To add a custom local icon, append `--icon=path-to-icon.ico`. A PyInstaller build should include `recovery_service.py`; otherwise automatic recovery setup cannot find the service source.

## Optional emergency recovery

Read [RECOVERY_SETUP.md](RECOVERY_SETUP.md) before enabling recovery. The recovery service runs separately from SSH and the exporter, and authenticates both the dashboard and the Pi using a dedicated per-device CA. The desktop identifies the Pi by the fingerprint of that CA, then asks for confirmation before a reboot. Per-device CA pinning replaces DNS hostname matching so a device can be reached through different addresses; the TLS certificate chain must still verify against that device's dedicated CA. Never share a CA between Pis.

The reboot is **immediate**, without a normal shutdown, and may lose data or damage a filesystem. The service must be set up and tested while the Pi is accessible. Its success is not guaranteed if the service, network, RAM or kernel is unresponsive. A green health indicator verifies only an authenticated response, not that a reboot will work.

## Troubleshooting

- **Metrics unavailable:** check `systemctl status metrics_exporter` and the address and port in `config.json`.
- **A reading is unknown:** the exporter may lack the relevant hardware interface, program or permissions; an unknown result is not a healthy result.
- **Recovery not verified:** check the Pi's recovery service, network route, client credentials and the device CA. The diagnostic indicator contains the latest error.
- **EXE build cannot find recovery service:** rebuild with the `--add-data` option shown above.

## License

MIT. See [LICENSE](LICENSE).
