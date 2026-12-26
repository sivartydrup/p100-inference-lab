"""Local native Ubuntu adapters. No SSH client or shell interpretation."""
import csv
import io
import subprocess
from pathlib import Path

ENGINE_IDS = ("scream", "scream-512k", "scream-q4e", "everflow", "scream-m5n", "scream-mg", "scream-ds41")
MANAGED_UNITS = {engine: f"p100-lab-{engine}.service" for engine in ENGINE_IDS}


def run(argv: list[str], timeout: int = 5):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


class NativeAdapter:
    def __init__(self, engine_id: str):
        if engine_id not in ENGINE_IDS:
            raise ValueError("Unknown engine")
        self.id = engine_id
        self.unit = MANAGED_UNITS[engine_id]

    def status(self):
        try:
            result = run(["systemctl", "--user", "is-active", self.unit])
            state = result.stdout.strip()
            if state not in {"active", "inactive", "failed", "activating", "deactivating"}:
                state = "unavailable"
        except (OSError, subprocess.TimeoutExpired):
            state = "unavailable"
        return {"id": self.id, "unit": self.unit, "state": state,
                "note": "Service state only; inference readiness is not probed."}



GPU_FIELDS = ("index", "name", "memory.total", "memory.used", "temperature.gpu",
              "power.draw", "utilization.gpu")
GPU_EXTRA_FIELDS = (
    "index", "pcie.link.gen.current", "pcie.link.width.current",
    "clocks.current.sm", "clocks.current.memory",
    "ecc.mode.current",
    "ecc.errors.corrected.volatile.total", "ecc.errors.uncorrected.volatile.total",
    "ecc.errors.corrected.aggregate.total", "ecc.errors.uncorrected.aggregate.total",
    "retired_pages.sbe", "retired_pages.dbe", "retired_pages.pending",
    "power.limit",
    "clocks_throttle_reasons.gpu_idle",
    "clocks_throttle_reasons.sw_power_cap",
    "clocks_throttle_reasons.hw_thermal_slowdown",
    "clocks_throttle_reasons.sw_thermal_slowdown",
    "clocks_throttle_reasons.hw_slowdown",
    "clocks_throttle_reasons.hw_power_brake_slowdown",
    "fan.speed",
)
THROTTLE_FIELDS = (
    ("SW power cap", 15),
    ("HW thermal slowdown", 16),
    ("SW thermal slowdown", 17),
    ("HW slowdown", 18),
    ("HW power brake slowdown", 19),
)


def _number(value):
    try:
        return float(value.strip())
    except (TypeError, ValueError):
        return None


def _integer_or_none(value):
    parsed = _number(value)
    return int(parsed) if parsed is not None and parsed.is_integer() else None


def _boolean_or_none(value):
    text = value.strip().lower() if isinstance(value, str) else ""
    if text in {"yes", "true", "active", "1"}:
        return True
    if text in {"no", "false", "not active", "0"}:
        return False
    return None


def _default_gpu_extra():
    return {
        "pcie_gen": None, "pcie_width": None,
        "clock_sm_mhz": None, "clock_memory_mhz": None,
        "ecc_mode": None,
        "ecc_corrected_volatile": None, "ecc_uncorrected_volatile": None,
        "ecc_corrected_aggregate": None, "ecc_uncorrected_aggregate": None,
        "retired_pages_sbe": None, "retired_pages_dbe": None,
        "retired_pages_pending": None,
        "power_limit_w": None,
        "throttle_reasons": [],
        "fan_speed_percent": None,
    }


def gpu_metrics():
    try:
        result = run(["nvidia-smi", "--query-gpu=" + ",".join(GPU_FIELDS),
                      "--format=csv,noheader,nounits"], timeout=2)
        if result.returncode:
            return {"available": False, "devices": [], "message": "NVIDIA telemetry unavailable"}
        devices = []
        for row in csv.reader(io.StringIO(result.stdout)):
            row = [cell.strip() for cell in row]
            if len(row) == len(GPU_FIELDS):
                devices.append(dict(zip(
                    ("index", "name", "memory_total_mib", "memory_used_mib", "temperature_c",
                     "power_w", "utilization_percent"),
                    [row[0], row[1], *map(_number, row[2:])])))
        extras = {}
        try:
            extra = run(["nvidia-smi", "--query-gpu=" + ",".join(GPU_EXTRA_FIELDS),
                         "--format=csv,noheader,nounits"], timeout=2)
            if extra.returncode == 0:
                for row in csv.reader(io.StringIO(extra.stdout)):
                    row = [cell.strip() for cell in row]
                    if len(row) == len(GPU_EXTRA_FIELDS):
                        ecc_mode = row[5] if row[5] not in {"[N/A]", "N/A", ""} else None
                        extras[row[0]] = {
                            "pcie_gen": _integer_or_none(row[1]),
                            "pcie_width": _integer_or_none(row[2]),
                            "clock_sm_mhz": _integer_or_none(row[3]),
                            "clock_memory_mhz": _integer_or_none(row[4]),
                            "ecc_mode": ecc_mode,
                            "ecc_corrected_volatile": _integer_or_none(row[6]),
                            "ecc_uncorrected_volatile": _integer_or_none(row[7]),
                            "ecc_corrected_aggregate": _integer_or_none(row[8]),
                            "ecc_uncorrected_aggregate": _integer_or_none(row[9]),
                            "retired_pages_sbe": _integer_or_none(row[10]),
                            "retired_pages_dbe": _integer_or_none(row[11]),
                            "retired_pages_pending": _boolean_or_none(row[12]),
                            "power_limit_w": _number(row[13]),
                            "throttle_reasons": [
                                label for label, index in THROTTLE_FIELDS
                                if _boolean_or_none(row[index]) is True
                            ],
                            "fan_speed_percent": _number(row[20]),
                        }
        except (OSError, subprocess.TimeoutExpired):
            pass
        for device in devices:
            device.update(extras.get(device["index"], _default_gpu_extra()))
        return {"available": True, "devices": devices, "message": None}
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False, "devices": [], "message": "nvidia-smi not installed or timed out"}


def inventory(roots: list[str], limit: int = 1000):
    """Bounded walk; never follow symlinks or return absolute host paths."""
    import os
    items, warnings = [], []
    visited = 0
    for root_index, configured in enumerate(roots):
        root = Path(configured)
        if not root.is_absolute() or root.is_symlink() or not root.is_dir():
            warnings.append(f"Model root {root_index + 1} is unavailable")
            continue
        for directory, dirs, names in os.walk(root, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not (Path(directory) / d).is_symlink())
            visited += 1
            if visited > 5000:
                return {"items": items, "warnings": warnings + ["Directory scan limit reached"], "truncated": True}
            for name in sorted(names):
                p = Path(directory) / name
                if p.suffix.lower() not in {".gguf", ".safetensors"} or p.is_symlink():
                    continue
                try:
                    stat = p.stat()
                    items.append({"root": root_index + 1, "name": p.relative_to(root).as_posix(), "bytes": stat.st_size})
                except OSError:
                    warnings.append("A model file could not be read")
                if len(items) >= limit:
                    return {"items": items, "warnings": warnings, "truncated": True}
    return {"items": items, "warnings": warnings, "truncated": False}
