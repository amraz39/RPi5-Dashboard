############################################################################################################
# Runs on RPi5
#
# v2.8
############################################################################################################
#
# Metrics Exporter
# Exposes system metrics via HTTP
# on RPi5 run:
# python3 -u metrics_exporter.py
#
############################################################################################################
#
# PERFORMANCE NOTE
# ────────────────
# docker stats --no-stream blocks for ~2s waiting for a CPU measurement interval.
# Instead, this version runs `docker stats` in STREAMING mode in a background
# thread, continuously updating a per-container cache. The /metrics endpoint
# reads from that cache instantly — no subprocess wait per request.
#
############################################################################################################

from flask import Flask, jsonify
import psutil
import subprocess
import threading
import time
import json
import re
import logging
import glob
import os
import select
import socket
import shutil

VERSION = "2.9.1"
SAMPLE_INTERVAL = 3
SSD_INTERVAL = 60
DOCKER_STATE_INTERVAL = 6
DOCKER_STATS_MAX_AGE = 15
COMMAND_TIMEOUT = 2
logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

app = Flask(__name__)

net_prev  = psutil.net_io_counters()
disk_prev = psutil.disk_io_counters()
t_prev    = time.monotonic()


# ── Docker stats cache ────────────────────────────────────────────────────────
#
# _docker_cache      : dict keyed by container name -> latest stats
# _docker_cache_lock : protects cache from concurrent read/write
#
# Updated continuously by _docker_stream_worker() daemon thread.
# /metrics reads instantly from cache — no subprocess wait.

_docker_cache      = {}   # { name: {...container dict...} }
_docker_cache_lock = threading.Lock()
_docker_updated = {}
_docker_running = False

# Strip ANSI escape codes
_ANSI_RE = re.compile(r'\x1b\[[0-9;]*[mABCDEFGHJKSTfhilmnprsu]')


def _stream_lines(proc):
    """Read bytes without blocking forever; restart a silent stream when needed."""
    pending = b""
    last_data = time.monotonic()
    while True:
        ready, _, _ = select.select([proc.stdout], [], [], 3)
        if ready:
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                return
            last_data = time.monotonic()
            pending += chunk
            if len(pending) > 1024 * 1024:
                raise RuntimeError("Docker stream line too large")
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                yield line.decode("utf-8", errors="replace")
        elif proc.poll() is not None:
            return
        elif _docker_running and time.monotonic() - last_data > DOCKER_STATS_MAX_AGE:
            raise TimeoutError("Docker stats stream stalled")


def _docker_stream_worker():
    """
    Runs docker stats in streaming mode.
    Each parsed line updates the per-container cache entry immediately.
    No block-boundary detection needed — every line is self-contained.
    """

    cmd = [
        "docker", "stats", "--no-trunc",
        "--format",
        '{"name":"{{.Name}}","cpu":"{{.CPUPerc}}",'
        '"mem_usage":"{{.MemUsage}}","mem_perc":"{{.MemPerc}}",'
        '"net_io":"{{.NetIO}}","block_io":"{{.BlockIO}}"}'
    ]

    while True:
        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL
            )

            for raw_line in _stream_lines(proc):
                # Strip ANSI codes and whitespace
                line = _ANSI_RE.sub("", raw_line).strip()

                if not line or not line.startswith("{"):
                    continue

                try:
                    c = json.loads(line)

                    name = c.get("name", "").strip()

                    # Filter out docker stats artifacts:
                    #   "--"  -- transitional/partial entry emitted between refresh cycles
                    #   ""    -- empty name, invalid entry
                    if not name or name == "--":
                        continue

                    # Filter out zero-value ghost entries (all metrics are 0B/0).
                    # These appear when a container is in a transitional state
                    # and docker stats emits a placeholder row with no real data.
                    raw_mem = c.get("mem_usage", "").strip()
                    raw_cpu = c.get("cpu", "").strip()
                    if raw_mem in ("0B / 0B", "0B") and raw_cpu in ("0%", "0.00%"):
                        continue

                    c["cpu"]      = float(raw_cpu.replace("%", "").strip() or 0)
                    c["mem_perc"] = float(c["mem_perc"].replace("%", "").strip() or 0)

                    parts          = c["mem_usage"].split("/")
                    c["mem_used"]  = parts[0].strip() if parts else "?"
                    c["mem_limit"] = parts[1].strip() if len(parts) > 1 else "?"
                    del c["mem_usage"]

                    c["status"] = "running"

                    with _docker_cache_lock:
                        _docker_cache[name] = c
                        _docker_updated[name] = time.monotonic()

                except Exception as ex:
                    print("Docker stream parse error:", ex, repr(line))

            proc.wait()

        except Exception as e:
            print("Docker stream worker error:", e)
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                if proc.stdout:
                    proc.stdout.close()
        time.sleep(3)


def _start_docker_stream():
    t = threading.Thread(target=_docker_stream_worker, daemon=True)
    t.start()
    print("Docker stats stream started")


def docker_container_states():
    """
    Returns the CURRENT Docker state for every container.

    docker stats is intentionally used only for live resource statistics.
    It is NOT authoritative for container existence/state because the stats
    stream can stop reporting a container while its last cached entry remains.

    Returns:
        dict: {container_name: docker_state}
              docker_state is normally one of:
              running, exited, created, paused, restarting, dead
        None: if the Docker query itself fails.
    """
    try:
        out = subprocess.check_output(
            [
                "docker", "ps", "-a",
                "--format", "{{.Names}}\t{{.State}}"
            ],
            text=True,
            timeout=COMMAND_TIMEOUT
        )

        states = {}
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue

            parts = line.split("\t", 1)
            if len(parts) != 2:
                continue

            name, state = parts
            name = name.strip()
            state = state.strip().lower()

            if name:
                states[name] = state

        return states

    except Exception as e:
        print("Docker state query error:", e)
        return None


def stopped_containers(states=None):
    """
    Returns containers that currently exist but are not running.

    The Docker state query is authoritative. This prevents a stale entry
    left in _docker_cache by docker stats from being reported as running.
    """
    if states is None:
        states = docker_container_states()

    if states is None:
        return []

    stopped = []

    for name, state in states.items():
        if state == "running":
            continue

        stopped.append({
            "name":      name,
            "cpu":       0,
            "mem_perc":  0,
            "mem_used":  "—",
            "mem_limit": "—",
            "status":    "stopped",
            "net_io":    "—",
            "block_io":  "—"
        })

    return stopped


# ── Helpers ───────────────────────────────────────────────────────────────────

def cpu_temp():
    # A kernel sensor can still respond when the vcgencmd executable cannot run.
    try:
        with open('/sys/class/thermal/thermal_zone0/temp') as sensor:
            value = float(sensor.read().strip()) / 1000.0
        if -40 <= value <= 150:
            return round(value, 1)
    except (OSError, ValueError):
        pass
    try:
        out = subprocess.check_output(["vcgencmd", "measure_temp"], timeout=COMMAND_TIMEOUT).decode()
        return float(out.split("=")[1].replace("'C\n", ""))
    except:
        return None


def hwmon_value(sensor, value):
    """Read a kernel hardware monitor without elevated privileges."""
    for path in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            with open(os.path.join(path, "name")) as f:
                if f.read().strip() != sensor:
                    continue
            with open(os.path.join(path, value)) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            continue
    return None


def ssd_temp():
    value = hwmon_value("nvme", "temp1_input")
    return round(value / 1000, 1) if value is not None else None


def cpu_freq():
    """Current CPU frequency in MHz."""
    try:
        freq = psutil.cpu_freq()
        return round(freq.current) if freq else None
    except:
        return None


def per_core_cpu():
    """List of per-core CPU usage percentages."""
    try:
        return psutil.cpu_percent(percpu=True)
    except:
        return []


def throttle_flags():
    """
    Returns a dict of Raspberry Pi throttle/undervoltage flags.
    Bit meanings from vcgencmd get_throttled:
      0  - under-voltage detected
      1  - arm frequency capped
      2  - currently throttled
      3  - soft temperature limit active
      16 - under-voltage has occurred
      17 - arm frequency capping has occurred
      18 - throttling has occurred
      19 - soft temperature limit has occurred
    """
    try:
        out = subprocess.check_output(["vcgencmd", "get_throttled"], timeout=COMMAND_TIMEOUT).decode()
        val = int(out.strip().split("=")[1], 16)
        return {
            "raw":                 hex(val),
            "under_voltage_now":   bool(val & (1 << 0)),
            "freq_capped_now":     bool(val & (1 << 1)),
            "throttled_now":       bool(val & (1 << 2)),
            "soft_temp_limit_now": bool(val & (1 << 3)),
            "under_voltage_ever":  bool(val & (1 << 16)),
            "freq_capped_ever":    bool(val & (1 << 17)),
            "throttled_ever":      bool(val & (1 << 18)),
            "soft_temp_limit_ever":bool(val & (1 << 19)),
        }
    except Exception as e:
        print("Throttle error:", e)
        return {}


def wifi_signal():
    """
    Reads WiFi signal strength and link quality from /proc/net/wireless.

    /proc/net/wireless columns (after the two header lines):
      iface | status | link | level | noise | ...
      link  — link quality count (0–70 on most drivers)
      level — signal level in dBm (negative value, e.g. -36)
      noise — noise floor in dBm (-256 means not available on this driver)

    Returns a dict with:
      interface  — e.g. "wlan0"
      rssi_dbm   — signal level in dBm  (e.g. -36)
      quality    — 0–100 % derived from link quality count (link/70 * 100)
      noise_dbm  — noise floor in dBm (None if driver reports -256 sentinel)
    or None if no wireless interface is found.
    """
    try:
        with open("/proc/net/wireless") as f:
            lines = f.readlines()

        # First two lines are headers; data starts at line index 2
        for line in lines[2:]:
            parts = line.split()
            if not parts:
                continue

            iface = parts[0].rstrip(":")

            # link quality — raw count (0–70 typical); clamp to 100 %
            link_raw = float(parts[2].rstrip("."))
            quality  = min(100, int(link_raw / 70.0 * 100))

            # signal level in dBm — already negative on this driver
            level_raw = float(parts[3].rstrip("."))
            rssi_dbm  = int(level_raw) if level_raw < 0 else int(level_raw) - 256

            # noise floor — -256 is a driver sentinel meaning "not available"
            noise_raw = float(parts[4].rstrip("."))
            noise_dbm = None if noise_raw == -256 else (
                int(noise_raw) if noise_raw < 0 else int(noise_raw) - 256
            )

            return {
                "interface": iface,
                "rssi_dbm":  rssi_dbm,
                "quality":   quality,
                "noise_dbm": noise_dbm,
            }

    except Exception as e:
        print("WiFi signal error:", e)

    return None


def format_uptime(seconds):
    seconds = int(seconds)
    days    = seconds // 86400
    hours   = (seconds % 86400) // 3600
    minutes = (seconds % 3600) // 60
    return {"days": days, "hours": hours, "minutes": minutes, "total_seconds": seconds}


# ── Route ─────────────────────────────────────────────────────────────────────

# Sampling is independent of HTTP requests.
_snapshot = None
_snapshot_lock = threading.Lock()
_ssd_value = None
_ssd_lock = threading.Lock()
_diagnostics_lock = threading.Lock()
_diagnostics = {}


def _diagnostic_worker():
    """Independent, bounded probes; no writes to the storage being inspected."""
    global _diagnostics
    while True:
        results = {'sampled_at': time.time()}
        try:
            results['system'] = {'kernel_release': os.uname().release, 'process_count': len(psutil.pids())}
        except (OSError, AttributeError):
            results['system'] = {}
        try:
            readonly = bool(os.statvfs('/').f_flag & os.ST_RDONLY)
            results['filesystem'] = {'state': 'error' if readonly else 'ok',
                                     'detail': 'Root filesystem is ' + ('read-only' if readonly else 'read-write') + '; not a disk integrity check'}
        except (OSError, AttributeError):
            results['filesystem'] = {'state': 'unknown', 'detail': 'Root filesystem mount state unavailable'}
        try:
            with socket.create_connection(('1.1.1.1', 443), timeout=2):
                results['internet'] = {'state': 'ok', 'detail': 'TCP to 1.1.1.1:443 succeeded'}
        except OSError as exc:
            results['internet'] = {'state': 'warning', 'detail': 'TCP to 1.1.1.1:443 failed: ' + type(exc).__name__}
        try:
            proc = subprocess.run(['systemctl', 'is-active', 'ssh'], capture_output=True, text=True, timeout=2)
            service = proc.stdout.strip() or 'unknown'
            results['ssh'] = {'state': 'ok' if service == 'active' else 'warning',
                              'detail': 'SSH service: ' + service + '; this does not test login'}
        except (OSError, subprocess.SubprocessError):
            results['ssh'] = {'state': 'unknown', 'detail': 'SSH service state unavailable'}
        devices = sorted(glob.glob('/sys/class/nvme/nvme[0-9]*'))
        if not devices:
            results['nvme'] = {'state': 'unknown', 'detail': 'No NVMe controller found'}
        else:
            states = []
            for path in devices:
                try:
                    with open(os.path.join(path, 'state')) as stream:
                        states.append(stream.read().strip())
                except OSError:
                    states.append('unknown')
            state = 'ok' if all(v == 'live' for v in states) else ('warning' if 'unknown' in states else 'error')
            results['nvme'] = {'state': state, 'detail': 'Controller state: ' + ', '.join(states)}
            # SMART usually requires smartctl and additional permissions. Unknown is not healthy.
            smart = {'state': 'unknown', 'detail': 'SMART unavailable; smartctl may be missing or access denied'}
            device = '/dev/' + os.path.basename(devices[0])
            smartctl = shutil.which('smartctl') or next((p for p in ('/usr/sbin/smartctl', '/sbin/smartctl') if os.path.isfile(p)), None)
            if smartctl:
                # Try direct access first, then non-interactive sudo if already configured.
                for command in ([smartctl, '-j', '-H', device], ['sudo', '-n', smartctl, '-j', '-H', device]):
                    try:
                        proc = subprocess.run(command, capture_output=True, text=True, timeout=3)
                        report = json.loads(proc.stdout)
                        passed = report.get('smart_status', {}).get('passed')
                        if isinstance(passed, bool):
                            smart = {'state': 'ok' if passed else 'error', 'detail': 'SMART overall health ' + ('passed' if passed else 'failed')}
                            break
                    except (OSError, subprocess.SubprocessError, ValueError):
                        pass
            results['smart'] = smart
        with _diagnostics_lock:
            _diagnostics = results
        time.sleep(30)


def _ssd_worker():
    global _ssd_value
    while True:
        value = ssd_temp()
        with _ssd_lock:
            _ssd_value = value
        time.sleep(SSD_INTERVAL)


def _collect_metrics(states):
    global net_prev, disk_prev, t_prev
    now = time.monotonic()
    dt = max(now - t_prev, 0.001)
    net = psutil.net_io_counters()
    disk = psutil.disk_io_counters()

    def rate(current, previous, field):
        if current is None or previous is None:
            return None
        return round(max(0, getattr(current, field) - getattr(previous, field)) / dt / 1024 / 1024, 2)

    rx, tx = rate(net, net_prev, "bytes_recv"), rate(net, net_prev, "bytes_sent")
    rd, wr = rate(disk, disk_prev, "read_bytes"), rate(disk, disk_prev, "write_bytes")
    net_prev, disk_prev, t_prev = net, disk, now
    containers, stale = [], []
    with _docker_cache_lock:
        if states is not None:
            for name in list(_docker_cache):
                if states.get(name) != "running":
                    _docker_cache.pop(name, None)
                    _docker_updated.pop(name, None)
            for name, state in states.items():
                if state == "running":
                    entry = _docker_cache.get(name)
                    if entry and now - _docker_updated.get(name, 0) <= DOCKER_STATS_MAX_AGE:
                        containers.append(entry.copy())
                    else:
                        stale.append(name)
                        containers.append({"name": name, "status": "running", "cpu": 0,
                                           "mem_perc": 0, "mem_used": "\u2014", "mem_limit": "\u2014",
                                           "net_io": "\u2014", "block_io": "\u2014"})
            containers.extend(stopped_containers(states))
    with _ssd_lock:
        ssd = _ssd_value
    with _diagnostics_lock:
        diagnostics = dict(_diagnostics)
    memory = psutil.virtual_memory()
    disk_usage = psutil.disk_usage("/")
    swap = psutil.swap_memory()
    try:
        load = list(os.getloadavg())
    except (AttributeError, OSError):
        load = None
    return {
        "system_extra": {"ram_available_bytes": memory.available, "swap_percent": swap.percent,
                         "disk_free_bytes": disk_usage.free, "load_average": load,
                         "fan_rpm": hwmon_value("pwmfan", "fan1_input")},
        "cpu": psutil.cpu_percent(), "cpu_temp": cpu_temp(), "cpu_freq_mhz": cpu_freq(),
        "cpu_cores": per_core_cpu(), "ram": memory.percent,
        "ssd_temp": ssd, "disk_used": disk_usage.percent,
        "disk_read": rd, "disk_write": wr, "net_rx": rx, "net_tx": tx,
        "uptime": format_uptime(time.time() - psutil.boot_time()),
        "throttle": throttle_flags(), "wifi": wifi_signal(), "docker": containers,
        "diagnostics": diagnostics,
        "exporter": {"version": VERSION, "sampled_at": time.time(),
                     "docker_state_available": states is not None, "docker_stats_stale": stale},
    }


def _sampler_worker():
    global _snapshot, _docker_running
    states = None
    next_docker = 0
    psutil.cpu_percent()
    psutil.cpu_percent(percpu=True)
    while True:
        start = time.monotonic()
        try:
            if start >= next_docker:
                states = docker_container_states()
                _docker_running = bool(states and any(state == "running" for state in states.values()))
                next_docker = time.monotonic() + DOCKER_STATE_INTERVAL
            result = _collect_metrics(states)
            with _snapshot_lock:
                _snapshot = result
        except Exception:
            log.exception("Metrics sampling failed")
        time.sleep(max(0.1, SAMPLE_INTERVAL - (time.monotonic() - start)))


@app.route("/metrics")
def metrics():
    with _snapshot_lock:
        snapshot = _snapshot
    if snapshot is None:
        return jsonify({"error": "Metrics are not ready"}), 503
    return jsonify(snapshot)


def start_background_workers():
    _start_docker_stream()
    threading.Thread(target=_diagnostic_worker, daemon=True, name="diagnostic-sampler").start()
    threading.Thread(target=_ssd_worker, daemon=True, name="ssd-sampler").start()
    threading.Thread(target=_sampler_worker, daemon=True, name="metrics-sampler").start()


if os.environ.get("METRICS_EXPORTER_WSGI") == "1":
    start_background_workers()

if __name__ == "__main__":
    start_background_workers()
    app.run(host="0.0.0.0", port=8765, use_reloader=False)
