#!/usr/bin/env python3
"""Deploy model auto-load into a trav-owned gateway release (no sudo needed)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

HOME = Path('/home/trav')
BASE_SOURCE = Path('/opt/p100-lab-two-agent-0ce839176d/source/backend')
STAGED = HOME / 'inference/model-autoload-stage/backend/lab'
VENV = HOME / 'inference/p100-gateway/venv/bin/python'
ROUTES = HOME / '.config/p100-gateway/routes.json'
UNIT = HOME / '.config/systemd/user/p100-inference-gateway.service'
STATUS_DIR = HOME / '.config/p100-gateway'
TELEMETRY = Path('/var/lib/p100-inference-telemetry/requests.json')

UNITS = {
    'scream': 'p100-lab-scream.service',
    'scream-512k': 'p100-lab-scream-512k.service',
    'scream-q4e': 'p100-lab-scream-q4e.service',
    'everflow': 'p100-lab-everflow.service',
    'scream-m5n': 'p100-lab-scream-m5n.service',
    'scream-mg': 'p100-lab-scream-mg.service',
    'scream-ds41': 'p100-lab-scream-ds41.service',
}

FLASH = '/home/trav/inference/models/scream-flash-next-iq3_s'
PATHS = {
    'scream-flash-next-iq3-s': [
        FLASH + '/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf',
        FLASH + '/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf',
        FLASH + '/mmproj-Qwen3.8-Flash-Next-BF16.gguf',
    ],
    'scream-flash-next-iq3-s-512k': [
        FLASH + '/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf',
        FLASH + '/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf',
        FLASH + '/mmproj-Qwen3.8-Flash-Next-BF16.gguf',
    ],
    'scream-q4e-qwen4-35b-a3b-768k': [
        '/home/trav/inference/scream-q4e-768k/models/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf',
        '/home/trav/inference/scream-q4e-768k/models/Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf',
        '/home/trav/inference/scream-q4e-768k/models/mmproj-F16.gguf',
    ],
    'scream-m5n-nemochonk-nano-95b-a7b-256k': [
        '/home/trav/inference/scream-m5n-256k/models/NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00001-of-00002.gguf',
        '/home/trav/inference/scream-m5n-256k/models/NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00002-of-00002.gguf',
        '/home/trav/inference/scream-m5n-256k/models/mmproj-F16.gguf',
    ],
    'scream-mg-muse-glimmer-1.5-30b-1m': [
        '/home/trav/inference/scream-mg-1m/models/Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf',
    ],
    'scream-ds41-deepseek-v4.1-flash-512k': [
        '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00001-of-00005.gguf',
        '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00002-of-00005.gguf',
        '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00003-of-00005.gguf',
        '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00004-of-00005.gguf',
        '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00005-of-00005.gguf',
        '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-Engram-IQ4_NL.gguf',
        '/home/trav/inference/scream-ds41-64k/models/dspark.gguf',
    ],
}

RULES = {
    'scream-flash-next-iq3-s': {'min_free_ram_gb': 96, 'min_free_disk_gb': 5, 'load_timeout_seconds': 600},
    'scream-flash-next-iq3-s-512k': {'min_free_ram_gb': 96, 'min_free_disk_gb': 5, 'load_timeout_seconds': 600},
    'scream-q4e-qwen4-35b-a3b-768k': {'min_free_ram_gb': 64, 'min_free_disk_gb': 40, 'load_timeout_seconds': 600},
    'scream-m5n-nemochonk-nano-95b-a7b-256k': {'min_free_ram_gb': 56, 'min_free_disk_gb': 5, 'load_timeout_seconds': 300},
    'scream-mg-muse-glimmer-1.5-30b-1m': {'min_free_ram_gb': 16, 'min_free_disk_gb': 5, 'load_timeout_seconds': 180},
    'scream-ds41-deepseek-v4.1-flash-512k': {'min_free_ram_gb': 116, 'min_free_disk_gb': 10, 'load_timeout_seconds': 900},
}


def env():
    value = os.environ.copy()
    value['XDG_RUNTIME_DIR'] = '/run/user/1000'
    value['DBUS_SESSION_BUS_ADDRESS'] = 'unix:path=/run/user/1000/bus'
    return value


def run(args, *, check=True, timeout=120):
    result = subprocess.run(args, text=True, capture_output=True, env=env(), timeout=timeout, check=False)
    if check and result.returncode != 0:
        raise RuntimeError(f'{args!r} failed ({result.returncode}): {(result.stderr or result.stdout).strip()}')
    return result


def systemctl(*args, timeout=120, check=True):
    return run(['/usr/bin/systemctl', '--user', *args], timeout=timeout, check=check)


def write_file(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def gateway_get(path, key):
    request = Request('http://192.168.0.188:8090' + path,
                      headers={'Authorization': 'Bearer ' + key})
    with urlopen(request, timeout=5) as response:
        return json.load(response)


def wait_gateway(key, expected_enabled=True):
    deadline = time.monotonic() + 25
    last = None
    while time.monotonic() < deadline:
        try:
            if systemctl('is-active', 'p100-inference-gateway.service', check=False).stdout.strip() != 'active':
                raise RuntimeError('gateway service is not active')
            models = gateway_get('/v1/models', key)
            lifecycle = gateway_get('/api/model-lifecycle', key)
            if not isinstance(models.get('data'), list) or len(models['data']) < 1:
                raise RuntimeError('gateway returned no models')
            if lifecycle.get('enabled') is not expected_enabled:
                raise RuntimeError('gateway lifecycle enabled flag mismatch')
            return models, lifecycle
        except Exception as error:
            last = error
            time.sleep(0.5)
    raise RuntimeError(f'gateway did not become healthy: {last}')


def main():
    backup = Path(tempfile.mkdtemp(prefix='model-autoload-user-', dir=HOME / 'p100-inference-lab'))
    backup.chmod(0o700)
    routes_bytes = ROUTES.read_bytes()
    unit_bytes = UNIT.read_bytes()
    (backup / 'routes.json').write_bytes(routes_bytes)
    (backup / 'p100-inference-gateway.service').write_bytes(unit_bytes)
    routes = json.loads(routes_bytes)
    if set(routes.get('models', {})) - set(RULES):
        raise RuntimeError('Gateway has a model without a preflight rule')

    telemetry = json.loads(TELEMETRY.read_text())
    if telemetry.get('active_count', 0) != 0:
        raise RuntimeError('Active inference requests exist; refusing to restart gateway.')

    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    release = HOME / 'inference' / f'p100-gateway-autoload-{stamp}'
    release.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(BASE_SOURCE, release / 'source/backend',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    for name in ('model_lifecycle.py', 'inference_gateway.py'):
        shutil.copyfile(STAGED / name, release / 'source/backend/lab' / name)
    wrapper = release / 'gateway.py'
    wrapper.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent / 'source' / 'backend'))\n"
        "from lab.inference_gateway import main\n"
        "if __name__ == '__main__':\n"
        "    main()\n"
    )
    wrapper.chmod(0o644)

    for alias, paths in PATHS.items():
        for value in paths:
            if not Path(value).is_file() or not os.access(value, os.R_OK):
                raise RuntimeError(f'Model path is unavailable: {value}')
    for unit in UNITS.values():
        result = systemctl('show', unit, '--property=LoadState', '--value', check=False)
        if result.returncode != 0 or result.stdout.strip() != 'loaded':
            raise RuntimeError(f'User unit is not loaded: {unit}: {result.stderr.strip()}')

    lifecycle = {
        'enabled': True,
        'controller': 'systemd_user',
        'status_file': str(STATUS_DIR / 'model-lifecycle.json'),
        'wait_timeout_seconds': 900,
        'load_timeout_seconds': 900,
        'stop_timeout_seconds': 60,
        'idle_grace_seconds': 3,
        'switch_cooldown_seconds': 30,
        'failure_cooldown_seconds': 60,
        'max_waiters': 4,
        'meminfo_path': '/proc/meminfo',
        'disk_path': '/',
        'models': {alias: {**RULES[alias], 'required_paths': PATHS[alias]} for alias in routes['models']},
    }
    routes['lifecycle'] = lifecycle
    candidate = ROUTES.parent / '.routes.autoload-candidate.json'
    write_file(candidate, (json.dumps(routes, indent=2) + '\n').encode())

    validation = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(release / 'source/backend')!r})
from lab.inference_gateway import Configuration, create_app
config = Configuration.model_validate_json(Path({str(candidate)!r}).read_text())
create_app(config, telemetry_file=Path({str(TELEMETRY)!r}))
print('validated', config.lifecycle.controller, len(config.models))
"""
    run([str(VENV), '-c', validation], timeout=60)

    old_path = '/opt/p100-lab-two-agent-0ce839176d/gateway.py'
    unit_text = unit_bytes.decode()
    if unit_text.count(old_path) != 1:
        raise RuntimeError('Gateway unit ExecStart wrapper was not found exactly once')
    new_unit_text = unit_text.replace(old_path, str(wrapper))
    candidate.replace(ROUTES)
    os.chmod(ROUTES, 0o600)
    write_file(UNIT, new_unit_text.encode(), mode=0o644)
    try:
        systemctl('daemon-reload', timeout=30)
        systemctl('restart', 'p100-inference-gateway.service', timeout=30)
        key_file = Path(routes['key_file'])
        key = key_file.read_text().strip()
        models, status = wait_gateway(key)
        print('release:', release)
        print('backup:', backup)
        print('units_status:', systemctl('is-active', 'p100-lab-scream-m5n.service', check=False).stdout.strip())
        print('models:', len(models['data']), 'enabled:', status.get('enabled'), 'phase:', status.get('phase'))
        print('loaded:', [row['id'] for row in models['data'] if row.get('loaded')])
        print('lifecycle:', json.dumps(status, sort_keys=True))
    except BaseException:
        ROUTES.write_bytes(routes_bytes)
        os.chmod(ROUTES, 0o600)
        UNIT.write_bytes(unit_bytes)
        systemctl('daemon-reload', check=False, timeout=30)
        systemctl('restart', 'p100-inference-gateway.service', check=False, timeout=30)
        raise
    candidate.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
