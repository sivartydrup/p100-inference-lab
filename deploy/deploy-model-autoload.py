#!/usr/bin/env python3
"""Stage and deploy on-demand model loading to the P100 gateway (root required).

This script restarts only p100-inference-gateway.service. It does not start,
stop or switch any inference engine.
"""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

HOME = Path('/home/trav')
AGENT_DIR = Path('/opt/p100-lab-two-agent-0ce839176d')
SOURCE_LAB = AGENT_DIR / 'source/backend/lab'
ROUTES = HOME / '.config/p100-gateway/routes.json'
API_TOKEN = HOME / '.config/p100-gateway/api-token'
CONTROL_TOKEN = HOME / '.config/p100-gateway/engine-control-token'
SOURCE_API_TOKEN = HOME / 'p100-inference-lab/secrets/api_token.txt'
SOURCE_CONTROL_TOKEN = Path('/etc/p100-lab-engine-6fe1a34e4d2b/control-token')
STAGE = HOME / 'inference/model-autoload-deploy'
VENV = HOME / 'inference/p100-gateway/venv/bin/python'
RUNTIME_BUS = 'unix:path=/run/user/1000/bus'

FLASH = '/home/trav/inference/models/scream-flash-next-iq3_s'
FLASH_PATHS = [
    FLASH + '/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf',
    FLASH + '/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf',
    FLASH + '/mmproj-Qwen3.8-Flash-Next-BF16.gguf',
]
Q4E_PATHS = [
    '/home/trav/inference/scream-q4e-768k/models/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf',
    '/home/trav/inference/scream-q4e-768k/models/Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf',
    '/home/trav/inference/scream-q4e-768k/models/mmproj-F16.gguf',
]
M5N_PATHS = [
    '/home/trav/inference/scream-m5n-256k/models/NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00001-of-00002.gguf',
    '/home/trav/inference/scream-m5n-256k/models/NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00002-of-00002.gguf',
    '/home/trav/inference/scream-m5n-256k/models/mmproj-F16.gguf',
]
MG_PATHS = ['/home/trav/inference/scream-mg-1m/models/Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf']
DS41_PATHS = [
    '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00001-of-00005.gguf',
    '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00002-of-00005.gguf',
    '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00003-of-00005.gguf',
    '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00004-of-00005.gguf',
    '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-GSQ-RCO-IQ1_M-00005-of-00005.gguf',
    '/home/trav/inference/scream-ds41-64k/models/DeepSeek-V4.1-Flash-1214-Engram-IQ4_NL.gguf',
    '/home/trav/inference/scream-ds41-64k/models/dspark.gguf',
]

RULES = {
    'scream-flash-next-iq3-s': {
        'min_free_ram_gb': 96, 'min_free_disk_gb': 5,
        'load_timeout_seconds': 600, 'required_paths': FLASH_PATHS,
    },
    'scream-flash-next-iq3-s-512k': {
        'min_free_ram_gb': 96, 'min_free_disk_gb': 5,
        'load_timeout_seconds': 600, 'required_paths': FLASH_PATHS,
    },
    'scream-q4e-qwen4-35b-a3b-768k': {
        'min_free_ram_gb': 64, 'min_free_disk_gb': 40,
        'load_timeout_seconds': 600, 'required_paths': Q4E_PATHS,
    },
    'scream-m5n-nemochonk-nano-95b-a7b-256k': {
        'min_free_ram_gb': 56, 'min_free_disk_gb': 5,
        'load_timeout_seconds': 300, 'required_paths': M5N_PATHS,
    },
    'scream-mg-muse-glimmer-1.5-30b-1m': {
        'min_free_ram_gb': 16, 'min_free_disk_gb': 5,
        'load_timeout_seconds': 180, 'required_paths': MG_PATHS,
    },
    'scream-ds41-deepseek-v4.1-flash-512k': {
        'min_free_ram_gb': 116, 'min_free_disk_gb': 10,
        'load_timeout_seconds': 900, 'required_paths': DS41_PATHS,
    },
}


def run(*args, timeout=120):
    return subprocess.run([str(arg) for arg in args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout).stdout


def as_trav(*args, timeout=120):
    return run('/usr/sbin/runuser', '-u', 'trav', '--', 'env',
               'XDG_RUNTIME_DIR=/run/user/1000', 'DBUS_SESSION_BUS_ADDRESS=' + RUNTIME_BUS,
               *args, timeout=timeout).strip()


def write_preserving(path, data, uid=0, gid=0, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def wait_gateway():
    routes = json.loads(ROUTES.read_text())
    key = Path(routes['key_file']).read_text().strip()
    deadline = time.monotonic() + 20
    last = None
    while time.monotonic() < deadline:
        try:
            models = Request('http://192.168.0.188:8090/v1/models',
                             headers={'Authorization': 'Bearer ' + key})
            with urlopen(models, timeout=5) as response:
                data = json.load(response)
            if not isinstance(data, dict) or not isinstance(data.get('data'), list):
                raise ValueError('invalid /v1/models response')
            lifecycle = Request('http://192.168.0.188:8090/api/model-lifecycle',
                                headers={'Authorization': 'Bearer ' + key})
            with urlopen(lifecycle, timeout=5) as response:
                status = json.load(response)
            if status.get('enabled') is not True:
                raise ValueError('lifecycle is not enabled in gateway status')
            return len(data['data']), status
        except Exception as error:
            last = str(error)
        time.sleep(0.5)
    raise RuntimeError(f'Gateway did not return valid model/lifecycle responses: {last!r}')


def validate_config(candidate):
    code = (
        'import sys; sys.path.insert(0, "/opt/p100-lab-two-agent-0ce839176d/source/backend"); '
        'from pathlib import Path; '
        'from lab.inference_gateway import Configuration, create_app; '
        'config = Configuration.model_validate_json(Path(sys.argv[1]).read_text()); '
        'create_app(config); print("config ok")'
    )
    run(VENV, '-c', code, candidate, timeout=60)


def main():
    if os.geteuid() != 0:
        sys.exit('Run with sudo python3.')
    for name in ('inference_gateway.py', 'model_lifecycle.py'):
        if not (STAGE / name).is_file():
            raise RuntimeError(f'Missing staged file: {STAGE / name}')
    if not SOURCE_API_TOKEN.is_file() or not SOURCE_CONTROL_TOKEN.is_file():
        raise RuntimeError('Missing dashboard API token or engine control token source')
    for paths in (FLASH_PATHS, Q4E_PATHS, M5N_PATHS, MG_PATHS, DS41_PATHS):
        for path in paths:
            if not Path(path).is_file():
                raise RuntimeError(f'Required model file is missing: {path}')

    routes_original = ROUTES.read_bytes()
    routes = json.loads(routes_original)
    missing_rules = set(routes.get('models', {})) - set(RULES)
    if missing_rules:
        raise RuntimeError(f'Gateway has models without preflight rules: {sorted(missing_rules)}')
    lifecycle = {
        'enabled': True,
        'dashboard_url': 'http://192.168.0.188:3000',
        'api_token_file': str(API_TOKEN),
        'control_token_file': str(CONTROL_TOKEN),
        'status_file': '/var/lib/p100-inference-telemetry/model-lifecycle.json',
        'wait_timeout_seconds': 900,
        'load_timeout_seconds': 900,
        'stop_timeout_seconds': 60,
        'idle_grace_seconds': 3,
        'switch_cooldown_seconds': 30,
        'failure_cooldown_seconds': 60,
        'max_waiters': 4,
        'meminfo_path': '/proc/meminfo',
        'disk_path': '/',
        'models': {alias: RULES[alias] for alias in routes['models']},
    }
    routes['lifecycle'] = lifecycle
    candidate = ROUTES.parent / '.routes.autoload-candidate'
    candidate.write_text(json.dumps(routes, indent=2) + '\n')
    os.chown(candidate, 1000, 1000)
    os.chmod(candidate, 0o600)

    release = Path(tempfile.mkdtemp(prefix='p100-lab-model-autoload-', dir='/opt'))
    release.chmod(0o755)
    backup = release / 'backup'
    backup.mkdir(mode=0o700)
    saved = {}
    changed_source = False
    changed_tokens = False
    changed_routes = False
    tokens_original = {}
    for path in (API_TOKEN, CONTROL_TOKEN):
        if path.is_file():
            info = path.stat()
            tokens_original[path] = (path.read_bytes(), info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
            (backup / path.name).write_bytes(tokens_original[path][0])
    (backup / 'routes.json').write_bytes(routes_original)
    for name in ('inference_gateway.py', 'model_lifecycle.py'):
        target = SOURCE_LAB / name
        if target.is_file():
            info = target.stat()
            saved[name] = (target.read_bytes(), info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
            (backup / name).write_bytes(saved[name][0])
    try:
        for name in ('inference_gateway.py', 'model_lifecycle.py'):
            write_preserving(SOURCE_LAB / name, (STAGE / name).read_bytes(), uid=0, gid=0, mode=0o644)
        changed_source = True
        write_preserving(API_TOKEN, SOURCE_API_TOKEN.read_bytes(), uid=1000, gid=1000, mode=0o600)
        write_preserving(CONTROL_TOKEN, SOURCE_CONTROL_TOKEN.read_bytes(), uid=1000, gid=1000, mode=0o600)
        changed_tokens = True
        validate_config(candidate)
        run(VENV, '-m', 'py_compile', SOURCE_LAB / 'inference_gateway.py',
            SOURCE_LAB / 'model_lifecycle.py', timeout=60)
        write_preserving(ROUTES, candidate.read_bytes(), uid=1000, gid=1000, mode=0o600)
        changed_routes = True
        candidate.unlink(missing_ok=True)
        as_trav('/usr/bin/systemctl', '--user', 'restart', 'p100-inference-gateway.service')
        time.sleep(2)
        active = as_trav('/usr/bin/systemctl', '--user', 'is-active', 'p100-inference-gateway.service')
        if active != 'active':
            raise RuntimeError(f'Gateway service is {active!r}')
        model_count, status = wait_gateway()
        print(f'Auto-load deployed; gateway active; {model_count} models; phase={status.get("phase")}.', flush=True)
        print('No engine was loaded or switched by this deployment.', flush=True)
        print('Lifecycle status:', json.dumps(status, sort_keys=True), flush=True)
        print('Backup:', backup, flush=True)
    except BaseException as error:
        candidate.unlink(missing_ok=True)
        print(f'Deployment failed: {type(error).__name__}: {error}', flush=True)
        if changed_source:
            for name in ('inference_gateway.py', 'model_lifecycle.py'):
                target = SOURCE_LAB / name
                if name in saved:
                    data, uid, gid, mode = saved[name]
                    write_preserving(target, data, uid, gid, mode)
                else:
                    target.unlink(missing_ok=True)
        if changed_tokens:
            for path in (API_TOKEN, CONTROL_TOKEN):
                if path in tokens_original:
                    data, uid, gid, mode = tokens_original[path]
                    write_preserving(path, data, uid, gid, mode)
                else:
                    path.unlink(missing_ok=True)
        if changed_routes:
            write_preserving(ROUTES, routes_original, uid=1000, gid=1000, mode=0o600)
        if changed_source or changed_tokens or changed_routes:
            try:
                as_trav('/usr/bin/systemctl', '--user', 'restart', 'p100-inference-gateway.service')
            except Exception as rollback_error:
                print(f'Gateway rollback restart failed: {rollback_error}', flush=True)
        raise


if __name__ == '__main__':
    main()
