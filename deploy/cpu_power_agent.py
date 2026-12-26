#!/usr/bin/env python3
"""Sample host Intel RAPL package energy and publish a small JSON snapshot."""
import argparse
import json
import math
import os
from pathlib import Path
import tempfile
import time

RAPL = Path('/sys/class/powercap/intel-rapl:0')


def read_int(path):
    try:
        value = int(path.read_text(encoding='ascii').strip())
    except (OSError, ValueError):
        return None
    return value if value >= 0 else None


def write_snapshot(path, payload):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     prefix='.cpu-power-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(payload, stream, separators=(',', ':'))
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    max_energy = read_int(RAPL / 'max_energy_range_uj')
    previous_time = None
    previous_energy = None
    while True:
        now = time.monotonic()
        energy = read_int(RAPL / 'energy_uj')
        watts = None
        if energy is not None:
            if previous_energy is not None and previous_time is not None:
                elapsed = now - previous_time
                delta = energy - previous_energy
                if delta < 0 and max_energy:
                    delta += max_energy
                if elapsed > 0 and delta >= 0:
                    observed = delta / 1_000_000.0 / elapsed
                    if math.isfinite(observed) and 0 <= observed <= 2000:
                        watts = round(observed, 1)
            previous_time = now
            previous_energy = energy
        payload = {
            'available': energy is not None,
            'source': 'intel-rapl:0',
            'package_w': watts,
            'sampled_at': time.time(),
        }
        try:
            write_snapshot(args.output, payload)
        except OSError:
            pass
        time.sleep(1.0)


if __name__ == '__main__':
    main()
