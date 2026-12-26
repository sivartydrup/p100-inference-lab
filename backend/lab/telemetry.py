"""Read-only samples. Mock values never represent measured performance."""
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil

from .adapters import gpu_metrics
from .fans import fan_metrics


_disk_previous = {}
_power_previous = {}
_cpu_previous = {}


def _finite(value):
    try:
        return math.isfinite(value)
    except TypeError:
        return False


def _number(value):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if _finite(parsed) else None


def _proc_root():
    return Path(os.getenv("LAB_PROCFS", "/proc"))


def _cpu_details(proc_root):
    model = None
    threads = 0
    physical = set()
    physical_id = core_id = None
    frequencies = []

    def remember_core():
        if physical_id is not None and core_id is not None:
            physical.add((physical_id, core_id))

    try:
        with (proc_root / "cpuinfo").open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                text = line.strip()
                if text.startswith("model name") and model is None:
                    model = text.partition(":")[2].strip() or None
                elif text.startswith("processor"):
                    remember_core()
                    physical_id = core_id = None
                    threads += 1
                elif text.startswith("physical id"):
                    physical_id = text.partition(":")[2].strip() or None
                elif text.startswith("core id"):
                    core_id = text.partition(":")[2].strip() or None
                elif text.startswith("cpu MHz"):
                    value = _number(line.partition(":")[2].strip())
                    if value is not None and value > 0:
                        frequencies.append(value)
            remember_core()
    except OSError:
        pass
    threads = threads or psutil.cpu_count(logical=True)
    load = [None, None, None]
    try:
        parts = (proc_root / "loadavg").read_text(encoding="ascii").split()
        load = [_number(parts[index]) for index in range(min(3, len(parts)))]
    except (OSError, ValueError):
        pass
    return {
        "model": model,
        "cores": len(physical) if physical else threads,
        "threads": threads,
        "freq_mhz": round(sum(frequencies) / len(frequencies), 1) if frequencies else None,
        "load_avg": load,
    }


def _cpu_usage(proc_root):
    try:
        line = (proc_root / "stat").read_text(encoding="ascii", errors="replace").splitlines()[0]
        if not line.startswith("cpu "):
            return None
        values = [int(part) for part in line.split()[1:]]
        if len(values) < 4:
            return None
        total = sum(values)
        idle = values[3] + (values[4] if len(values) > 4 else 0)
    except (OSError, ValueError, IndexError):
        return None
    now = time.monotonic()
    previous = _cpu_previous.get("cpu")
    _cpu_previous["cpu"] = (now, total, idle)
    if previous is None:
        return None
    elapsed = now - previous[0]
    delta_total = total - previous[1]
    delta_idle = idle - previous[2]
    if elapsed <= 0 or delta_total <= 0:
        return None
    percent = 100.0 * (delta_total - delta_idle) / delta_total
    if not math.isfinite(percent) or not 0 <= percent <= 100:
        return None
    return round(percent, 1)


def _temperature_sensors(root=Path("/sys/class/hwmon")):
    cpu_temps = []
    nvme_temps = []
    try:
        controllers = sorted(root.glob("hwmon*"), key=lambda path: path.name)[:32]
    except OSError:
        controllers = []
    for directory in controllers:
        try:
            name = (directory / "name").read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            continue
        temps = []
        for path in sorted(directory.glob("temp*_input"))[:64]:
            try:
                raw = _number(path.read_text(encoding="ascii").strip())
            except (OSError, UnicodeError):
                continue
            if raw is None:
                continue
            value = raw / 1000.0 if raw > 200 else raw
            if -40 <= value <= 150:
                temps.append(value)
        if name == "coretemp":
            cpu_temps.extend(temps)
        elif name == "nvme":
            nvme_temps.extend(temps)
    return {
        "cpu_temp_c": round(max(cpu_temps), 1) if cpu_temps else None,
        "nvme_temp_c": round(max(nvme_temps), 1) if nvme_temps else None,
    }


def _disk_io(proc_root):
    stats = {}
    try:
        lines = (proc_root / "diskstats").read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        parts = line.split()
        if len(parts) < 14:
            continue
        name = parts[2]
        if not re.fullmatch(r"(?:nvme\d+n\d+|sd[a-z]+|vd[a-z]+|hd[a-z]+|xvd[a-z]+)", name):
            continue
        try:
            stats[name] = (int(parts[5]), int(parts[9]))
        except ValueError:
            continue
    device = next((name for name in sorted(stats) if name.startswith("nvme")), None)
    if device is None and stats:
        device = sorted(stats)[0]
    read_rate = 0.0
    write_rate = 0.0
    if device is not None:
        sectors_read, sectors_written = stats[device]
        now = time.monotonic()
        previous = _disk_previous.get(device)
        _disk_previous[device] = (now, sectors_read, sectors_written)
        if previous is not None:
            elapsed = now - previous[0]
            if elapsed > 0:
                read_delta = sectors_read - previous[1]
                write_delta = sectors_written - previous[2]
                if read_delta >= 0:
                    read_rate = read_delta * 512 / elapsed
                if write_delta >= 0:
                    write_rate = write_delta * 512 / elapsed
    return {
        "device": device,
        "read_bytes_per_sec": round(read_rate, 1) if device else None,
        "write_bytes_per_sec": round(write_rate, 1) if device else None,
    }


def _cpu_package_power_file():
    path = Path(os.getenv("LAB_CPU_POWER_FILE", "/inference-telemetry/cpu_power.json"))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("available") is False:
        return None
    sampled_at = data.get("sampled_at")
    watts = data.get("package_w")
    if (isinstance(sampled_at, bool) or not isinstance(sampled_at, (int, float))
            or not math.isfinite(sampled_at)):
        return None
    age = time.time() - float(sampled_at)
    if age < -2 or age > 10:
        return None
    if (isinstance(watts, bool) or not isinstance(watts, (int, float))
            or not math.isfinite(watts) or not 0 <= watts <= 2000):
        return None
    return round(float(watts), 1)


def _cpu_package_power():
    path = Path("/sys/class/powercap/intel-rapl:0/energy_uj")
    try:
        energy = int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return _cpu_package_power_file()
    now = time.monotonic()
    previous = _power_previous.get("rapl")
    _power_previous["rapl"] = (now, energy)
    if previous is None:
        return _cpu_package_power_file()
    elapsed = now - previous[0]
    delta = energy - previous[1]
    if elapsed <= 0 or delta < 0:
        return None
    watts = delta / 1_000_000.0 / elapsed
    if not 0 <= watts <= 2000:
        return None
    return round(watts, 1)


def _safe_usage(path):
    try:
        return psutil.disk_usage(str(Path(path).resolve()))
    except OSError:
        return None


def sample(mode: str, disk_path: Path):
    if mode == "mock":
        return {
            "mode": "mock", "scope": "Simulated Windows development host",
            "cpu_percent": 12.5,
            "cpu": {
                "model": "Simulated CPU", "cores": 8, "threads": 8, "freq_mhz": 3200.0,
                "temp_c": 45.0, "load_avg": [0.25, 0.35, 0.45],
            },
            "memory": {
                "total": 64 * 2**30, "used": 16 * 2**30, "available": 48 * 2**30,
                "percent": 25, "cached": 8 * 2**30, "buffers": 1 * 2**30,
                "shared": 1 * 2**30, "swap_total": 8 * 2**30, "swap_used": 0,
                "swap_percent": 0,
            },
            "disk": {
                "total": 1000 * 2**30, "used": 320 * 2**30, "percent": 32,
                "device": "mock-nvme", "read_bytes_per_sec": 1.5e6,
                "write_bytes_per_sec": 0.8e6, "temperature_c": 41.0,
            },
            "power": {"gpu_w": 45.0, "cpu_package_w": 35.0, "total_w": 80.0},
            "fans": {"available": True, "source": "mock", "controls_enabled": False,
                     "partial": False, "truncated": False,
                     "message": "Simulated fan readings; not measured hardware data.",
                     "devices": [{"id": "mock:fan1", "controller": "Simulated controller",
                                  "device": "mock", "channel": "fan1", "rpm": 4200},
                                 {"id": "mock:fan2", "controller": "Simulated controller",
                                  "device": "mock", "channel": "fan2", "rpm": 4250}]},
            "gpus": {"available": True, "message": "Simulated GPU; not a benchmark",
                     "devices": [{"index": "0", "name": "Tesla P100 (MOCK)",
                                  "memory_total_mib": 16384, "memory_used_mib": 2048,
                                  "temperature_c": 38, "power_w": 45,
                                  "utilization_percent": 10, "pcie_gen": 3,
                                  "pcie_width": 16, "clock_sm_mhz": 405,
                                  "clock_memory_mhz": 715, "ecc_mode": "Enabled",
                                  "ecc_corrected_volatile": 0, "ecc_uncorrected_volatile": 0,
                                  "ecc_corrected_aggregate": 0, "ecc_uncorrected_aggregate": 0,
                                  "retired_pages_sbe": 0, "retired_pages_dbe": 0,
                                  "retired_pages_pending": False, "power_limit_w": 200.0,
                                  "throttle_reasons": [], "fan_speed_percent": None}]},
            "sampled_at": datetime.now(timezone.utc).isoformat(),
        }
    # Linux Compose mounts host proc read-only. No host PID namespace is needed.
    psutil.PROCFS_PATH = os.getenv("LAB_PROCFS", "/proc")
    proc_root = _proc_root()
    memory = psutil.virtual_memory()
    try:
        swap = psutil.swap_memory()
    except OSError:
        class Swap:
            total = 0
            used = 0
            percent = 0.0
        swap = Swap()
    usage = _safe_usage(disk_path)
    disk_io = _disk_io(proc_root)
    sensors = _temperature_sensors()
    gpus = gpu_metrics()
    gpu_powers = [device["power_w"] for device in gpus.get("devices", [])
                  if _finite(device.get("power_w"))]
    gpu_power = round(sum(gpu_powers), 1) if gpu_powers else None
    cpu_power = _cpu_package_power()
    total_power = (round(gpu_power + cpu_power, 1)
                   if gpu_power is not None and cpu_power is not None else None)
    cpu = _cpu_details(proc_root)
    cpu_percent = _cpu_usage(proc_root)
    if cpu_percent is None:
        cpu_percent = psutil.cpu_percent(interval=0.1)
    cpu["percent"] = cpu_percent
    cpu["temp_c"] = sensors["cpu_temp_c"]
    disk = {
        "total": usage.total if usage else None,
        "used": usage.used if usage else None,
        "percent": usage.percent if usage else None,
        "device": disk_io["device"],
        "read_bytes_per_sec": disk_io["read_bytes_per_sec"],
        "write_bytes_per_sec": disk_io["write_bytes_per_sec"],
        "temperature_c": sensors["nvme_temp_c"],
    }
    return {
        "mode": "live", "scope": "Host CPU/RAM/disk/GPU telemetry",
        "cpu_percent": cpu["percent"],
        "cpu": cpu,
        "memory": {
            "total": memory.total, "used": memory.used, "available": memory.available,
            "percent": memory.percent,
            "cached": getattr(memory, "cached", None),
            "buffers": getattr(memory, "buffers", None),
            "shared": getattr(memory, "shared", None),
            "swap_total": swap.total, "swap_used": swap.used,
            "swap_percent": swap.percent,
        },
        "disk": disk,
        "gpus": gpus,
        "fans": fan_metrics(),
        "power": {
            "gpu_w": gpu_power,
            "cpu_package_w": cpu_power,
            "total_w": total_power,
        },
        "sampled_at": datetime.now(timezone.utc).isoformat(),
    }
