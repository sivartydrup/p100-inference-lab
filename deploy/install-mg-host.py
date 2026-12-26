"""One-time administrator installer for the P100 lab's Scream MG profile.

Run the staged copy with sudo after deploy/prepare-mg.sh has completed as
trav. Leaves existing engines, their units, models and the running inference
processes untouched. Waits for the gateway to be idle before restarting it so
active streams are not interrupted. It does not start or stop the engine.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

HOME = Path('/home/trav')
LAB = HOME / 'p100-inference-lab'
STAGE = HOME / 'inference/scream-mg-lab-install'
CHECKOUT = HOME / 'inference/scream-mg'
DATA = HOME / 'inference/scream-mg-1m'
UNIT = HOME / '.config/systemd/user/p100-lab-scream-mg.service'
GUARD = HOME / '.config/p100-gateway/gpu-engine-idle.sh'
ENGINE = 'scream-mg'
ALIAS = 'scream-mg-muse-glimmer-1.5-30b-1m'
LABEL = 'Muse Glimmer 1.5 30B 1M (Scream MG)'
QUANT = 'Q4_K'
PORT = 8094
CONTEXT = 1048576
MAX_OUTPUT = 32768
SERVING = {'alias': ALIAS, 'quantization': QUANT, 'context': CONTEXT,
           'max_output': MAX_OUTPUT, 'reasoning': True, 'vision': True}
MODEL = 'Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf'
MODEL_SIZE = 15686273440
MMPROJ = 'mmproj-Muse-Glimmer-1.5-30B-INT4.gguf'
MMPROJ_SIZE = 1664293760
MMPROJ_SHA256 = '7b7ccaf0d05732d42c6c41add16616086cffdf426c7c55b9460db82429da2827'
TELEMETRY = Path('/var/lib/p100-inference-telemetry/requests.json')
AGENT_UNIT = Path('/etc/systemd/system/p100-lab-engine-agent.service')
GATEWAY_UNIT = HOME / '.config/systemd/user/p100-inference-gateway.service'


def run(*args, timeout=180):
    return subprocess.run([str(x) for x in args], check=True, text=True,
                          stdout=subprocess.PIPE, timeout=timeout).stdout


def user(*args, timeout=180):
    return run('runuser', '-u', 'trav', '--', 'env', 'HOME=/home/trav',
               'XDG_RUNTIME_DIR=/run/user/1000',
               'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus',
               *args, timeout=timeout)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def write(path, data, uid, gid, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def write_preserving(path, data):
    info = path.stat()
    write(path, data, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))


def eventually(check, seconds=45):
    deadline = time.monotonic() + seconds
    while True:
        try:
            return check()
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def update_context_limit(path, old, new):
    text = path.read_text()
    if new in text and old not in text:
        return text.encode()
    if text.count(old) != 1 or new in text:
        raise RuntimeError(f'Cannot safely update context limit in {path.name}')
    patched = text.replace(old, new, 1)
    compile(patched, path.name, 'exec')
    return patched.encode()


def add_engine_adapters(text):
    if f'"{ENGINE}"' in text:
        raise RuntimeError(f'adapters.py already contains {ENGINE}')
    match = re.search(r'ENGINE_IDS\s*=\s*\(', text)
    if not match:
        raise RuntimeError('ENGINE_IDS tuple not found in adapters.py')
    start = match.end() - 1
    end = text.find(')', start)
    if end < 0:
        raise RuntimeError('ENGINE_IDS tuple is unterminated')
    inner = text[start + 1:end]
    stripped = inner.rstrip()
    trailing = inner[len(stripped):]
    if stripped.endswith(','):
        new_inner = stripped + f' "{ENGINE}",'
    elif stripped:
        new_inner = stripped + f', "{ENGINE}"'
    else:
        new_inner = f'"{ENGINE}",'
    patched = text[:start + 1] + new_inner + trailing + text[end:]
    compile(patched, 'adapters.py', 'exec')
    return patched


def add_engine_literal(text):
    if f'"{ENGINE}"' in text:
        raise RuntimeError(f'main.py already contains {ENGINE}')
    match = re.search(r'EngineId\s*=\s*Literal\[', text)
    if not match:
        raise RuntimeError('EngineId Literal not found in main.py')
    start = match.end() - 1
    end = text.find(']', start)
    if end < 0:
        raise RuntimeError('EngineId Literal is unterminated')
    inner = text[start + 1:end]
    stripped = inner.rstrip()
    trailing = inner[len(stripped):]
    if stripped.endswith(','):
        new_inner = stripped + f' "{ENGINE}",'
    elif stripped:
        new_inner = stripped + f', "{ENGINE}"'
    else:
        new_inner = f'"{ENGINE}",'
    patched = text[:start + 1] + new_inner + trailing + text[end:]
    compile(patched, 'main.py', 'exec')
    return patched


def add_frontend_label(text):
    if f'"{ENGINE}"' in text:
        raise RuntimeError(f'frontend already contains {ENGINE}')
    needle = 'scream:"Scream P100",'
    if text.count(needle) != 1:
        raise RuntimeError('Unexpected deployed frontend engine map')
    return text.replace(needle, needle + f'"{ENGINE}":"{LABEL}",', 1)


def wrapper_backend(wrapper_text):
    match = re.search(r"sys\.path\.insert\(\s*0\s*,\s*'([^']+)'\s*\)", wrapper_text)
    if not match:
        raise RuntimeError('Cannot locate runtime source path in wrapper')
    return Path(match.group(1))


def systemd_execstart(unit_text):
    line = next((line.split('=', 1)[1] for line in unit_text.splitlines() if line.startswith('ExecStart=')), None)
    if line is None:
        raise RuntimeError('Unit has no ExecStart')
    return shlex.split(line.replace('%h', str(HOME)).replace('%%', '%'))


def discover_runtime():
    agent_tokens = systemd_execstart(AGENT_UNIT.read_text())
    config_index = agent_tokens.index('--config')
    agent_config = Path(agent_tokens[config_index + 1])
    agent_wrapper = next(Path(token) for token in agent_tokens[1:] if token.endswith('/agent.py'))
    agent_python = agent_tokens[0]
    agent_backend = wrapper_backend(agent_wrapper.read_text())
    gateway_tokens = systemd_execstart(GATEWAY_UNIT.read_text())
    gateway_wrapper = next(Path(token) for token in gateway_tokens[1:] if token.endswith('/gateway.py'))
    gateway_python = gateway_tokens[0]
    gateway_backend = wrapper_backend(gateway_wrapper.read_text())
    gateway_config = Path(gateway_tokens[gateway_tokens.index('--config') + 1])
    sources = []
    for backend in (agent_backend, gateway_backend):
        adapters = backend / 'lab' / 'adapters.py'
        if adapters not in sources:
            sources.append(adapters)
    context_sources = {}
    for backend, name, old, new in (
            (agent_backend, 'engine_agent.py',
             "not 512 <= profile['context'] <= 1_000_000",
             "not 512 <= profile['context'] <= 1_048_576"),
            (gateway_backend, 'inference_gateway.py',
             'context: int = Field(ge=512, le=1_000_000)',
             'context: int = Field(ge=512, le=1_048_576)')):
        path = (backend / 'lab' / name).resolve()
        existing = context_sources.get(path)
        if existing is not None and existing != (old, new):
            raise RuntimeError(f'Conflicting context update for {path}')
        context_sources[path] = (old, new)
    return {'agent_config': agent_config, 'agent_python': agent_python,
            'gateway_python': gateway_python, 'gateway_config': gateway_config,
            'sources': sources, 'agent_backend': agent_backend,
            'gateway_backend': gateway_backend, 'context_sources': context_sources}


def image_overlay(compose_files, image):
    matches = [Path(name) for name in compose_files if Path(name).read_text().count(image) == 1]
    if not matches:
        raise RuntimeError('Cannot locate the running image in the active Compose files')
    overlay = matches[-1]
    if overlay.parent != LAB or not overlay.name.startswith('compose.'):
        raise RuntimeError('Unexpected active Compose overlay path')
    return overlay


def container_api(container, path):
    probe = f'''import json,os,urllib.request
key=open(os.environ['LAB_API_TOKEN_FILE']).read().strip()
r=urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8000{path}',headers={{'Authorization':'Bearer '+key}}),timeout=8)
print(json.dumps(json.load(r)))
'''
    return json.loads(run('docker', 'exec', container, 'python', '-c', probe, timeout=30))


def gateway_models(routes):
    key = Path(routes['key_file']).read_text().strip()
    request = Request('http://192.168.0.188:8090/v1/models', headers={'Authorization': 'Bearer ' + key})
    with urlopen(request, timeout=10) as response:
        return {row['id']: row for row in json.load(response)['data']}


def gateway_load():
    try:
        connections = [line for line in run('ss', '-Htn', 'state', 'established', 'sport', '=', ':8090').splitlines() if line.strip()]
    except subprocess.CalledProcessError:
        connections = None
    try:
        telemetry = json.loads(TELEMETRY.read_text())
        active = int(telemetry.get('active_count') or 0)
    except (OSError, ValueError, TypeError):
        active = None
    return connections, active


def wait_gateway_idle(seconds):
    deadline = time.monotonic() + seconds
    last = 0.0
    while True:
        connections, active = gateway_load()
        if connections == [] and active == 0:
            return
        now = time.monotonic()
        if now >= deadline:
            raise RuntimeError('Gateway is still serving or holding an established connection; '
                               'no changes were made. Rerun when inference is idle or pass a larger --idle-timeout.')
        if now - last >= 20:
            print(f'Waiting for gateway to be idle (connections={len(connections) if connections is not None else "unknown"}, '
                  f'active={active if active is not None else "unknown"})...', flush=True)
            last = now
        time.sleep(2)


def engine_rows(container):
    rows = container_api(container, '/api/engines')['items']
    return {row['id']: row for row in rows}


def stable_engine(row):
    return {key: row.get(key) for key in ('id', 'unit', 'configured_model', 'serving_profile',
                                          'controls_available', 'boot_enabled', 'boot_state')}


def unit_state(unit):
    out = user('systemctl', '--user', 'show', unit, '-p', 'ActiveState', '-p', 'MainPID')
    return dict(line.split('=', 1) for line in out.splitlines() if '=' in line)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--idle-timeout', type=int, default=1800,
                        help='Seconds to wait for the gateway to have no active requests or connections')
    args = parser.parse_args()
    if os.geteuid() != 0:
        sys.exit('Run this installer with sudo python3.')
    if args.idle_timeout < 0:
        sys.exit('--idle-timeout must not be negative')
    with (LAB / '.deployment.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        # ---- validate host preparation (trav-owned, no side effects)
        profile = json.loads((DATA / 'profile.json').read_text())
        key = (DATA / 'inference-key').read_text().strip()
        assert set(profile) == {'family', 'model_name', 'alias', 'port', 'api_key', 'context',
                                'max_output', 'exe', 'tok', 'run', 'python', 'model', 'mmproj', 'args'}
        assert profile['family'] == 'mg' and profile['model_name'] == ALIAS and profile['alias'] == ALIAS
        assert profile['port'] == PORT and profile['api_key'] == key and len(key) >= 32
        assert profile['context'] == CONTEXT and profile['max_output'] == MAX_OUTPUT
        model = Path(profile['model'])
        assert model == DATA / 'models' / MODEL and model.is_file()
        assert model.stat().st_size == MODEL_SIZE
        mmproj = Path(profile['mmproj'])
        assert mmproj == DATA / 'models' / MMPROJ and mmproj.is_file()
        assert mmproj.stat().st_size == MMPROJ_SIZE
        assert sha256_file(mmproj) == MMPROJ_SHA256
        assert profile['args'] == ['--model', str(model), '--alias', ALIAS, '--host', '127.0.0.1',
                                   '--port', str(PORT), '-c', str(CONTEXT),
                                   '--mmproj', str(mmproj)]
        assert Path(profile['exe']) == CHECKOUT / 'engine-mg' / 'mg' and Path(profile['exe']).is_file()
        assert Path(profile['tok']) == CHECKOUT / 'engine-mg' / 'serve' / 'm5n_tok' and Path(profile['tok']).is_file()
        assert Path(profile['run']) == CHECKOUT / 'engine-mg' / 'serve' / 'run_server.sh' and Path(profile['run']).is_file()
        assert Path(profile['python']) == DATA / 'venv' / 'bin' / 'python' and Path(profile['python']).is_file()
        assert DATA.stat().st_uid == 1000 and stat.S_IMODE(DATA.stat().st_mode) & 0o077 == 0
        key_info = (DATA / 'inference-key').stat()
        assert key_info.st_uid == 1000 and stat.S_IMODE(key_info.st_mode) == 0o600
        serving = json.loads((STAGE / 'mg-1m.profile.json').read_text())
        assert serving == SERVING
        unit_bytes = (STAGE / 'p100-lab-scream-mg.service').read_bytes()
        unit_existed = UNIT.exists()
        if unit_existed:
            assert UNIT.is_file() and not UNIT.is_symlink() and UNIT.read_bytes() == unit_bytes
            assert stat.S_IMODE(UNIT.stat().st_mode) & 0o022 == 0, \
                'Existing unit file is group/world writable; chmod 644 it first'
        assert unit_bytes.count(b'--model %h/inference/scream-mg-1m/models/' + MODEL.encode()) == 1
        assert unit_bytes.count(b'--mmproj %h/inference/scream-mg-1m/models/' + MMPROJ.encode()) == 1

        runtime = discover_runtime()
        agent_config_path = runtime['agent_config']
        routes_path = runtime['gateway_config']
        agent_config = json.loads(agent_config_path.read_text())
        routes = json.loads(routes_path.read_text())
        assert ENGINE not in agent_config
        expected_upstream = {'url': f'http://127.0.0.1:{PORT}', 'key_file': str(DATA / 'inference-key')}
        expected_model = {'engine': ENGINE, 'name': LABEL,
                          **{k: serving[k] for k in ('context', 'max_output', 'reasoning', 'vision')}}
        if ENGINE in routes['upstreams']:
            assert routes['upstreams'][ENGINE] == expected_upstream
        if ALIAS in routes['models']:
            assert routes['models'][ALIAS] == expected_model
        assert Path(routes['key_file']).is_file()
        engine_active = unit_state(UNIT.name).get('ActiveState') == 'active'
        with socket.socket() as probe:
            probe.settimeout(1)
            in_use = probe.connect_ex(('127.0.0.1', PORT)) == 0
        assert in_use == engine_active, f'Port {PORT} use does not match the engine service state'

        names = run('docker', 'ps', '--filter', 'label=com.docker.compose.service=lab',
                    '--format', '{{.Names}}').split()
        if not names:
            raise RuntimeError('Running lab container not found')
        assert len(names) == 1, 'Multiple lab containers found'
        container = names[0]
        before = json.loads(run('docker', 'inspect', container))[0]
        assert before['State']['Running']
        image = before['Config']['Image']
        app_user = before['Config']['User']
        assert app_user and app_user not in ('0', 'root', '0:0')
        compose_files = before['Config']['Labels']['com.docker.compose.project.config_files'].split(',')
        assert all(Path(name).is_file() for name in compose_files)
        overlay = image_overlay(compose_files, image)
        compose = ['docker', 'compose', '-p', 'p100-inference-lab']
        for path in compose_files:
            compose.extend(['-f', path])
        resolved = json.loads(run(*compose, 'config', '--format', 'json'))['services']['lab']
        assert resolved['image'] == image, 'Active Compose configuration differs from the running image'

        old_api = container_api(container, '/api/engines')
        old_engines = {row['id']: row for row in old_api['items']}
        assert ENGINE not in old_engines
        unavailable = sorted(row['id'] for row in old_engines.values()
                             if row.get('unit') and not row.get('controls_available'))
        assert not unavailable, f'Engine agent baseline is unavailable for {unavailable}; retry later'
        old_gateway = gateway_models(routes)
        old_other_gateway = {alias: row for alias, row in old_gateway.items() if alias != ALIAS}
        old_units = {row['unit']: unit_state(row['unit']) for row in old_engines.values() if row.get('unit')}
        old_gpu_pids = sorted(line.strip() for line in run('nvidia-smi', '--query-compute-apps=pid',
                                                           '--format=csv,noheader').splitlines() if line.strip())
        fan_pid = run('systemctl', 'show', 'p100-lab-fans.service', '-p', 'MainPID', '--value').strip()
        power_before = run('nvidia-smi', '--query-gpu=uuid,power.limit,enforced.power.limit,persistence_mode',
                           '--format=csv,noheader')
        others = {name: json.loads(run('docker', 'inspect', name))[0]['State']['StartedAt']
                  for name in run('docker', 'ps', '--format', '{{.Names}}').splitlines() if name != container}
        docker_started = run('systemctl', 'show', 'docker.service', '-p', 'ActiveEnterTimestampMonotonic', '--value')

        # ---- build the patched dashboard image off-line; no live state changed yet
        release = Path(tempfile.mkdtemp(prefix='p100-lab-mg-', dir='/opt'))
        release.chmod(0o755)
        backup = release / 'backup'
        backup.mkdir(mode=0o700)
        (release / 'old-engines.json').write_text(json.dumps(old_api, indent=2) + '\n')
        build = release / 'build'
        (build / 'lab').mkdir(parents=True)
        for name, patch in (('adapters.py', add_engine_adapters), ('main.py', add_engine_literal)):
            run('docker', 'cp', f'{container}:/app/lab/{name}', build / 'lab' / name)
            path = build / 'lab' / name
            patched = patch(path.read_text())
            path.write_text(patched)
            path.chmod(0o644)
        run('docker', 'cp', f'{container}:/app/static', build / 'static')
        index_path = build / 'static' / 'index.html'
        index_html = index_path.read_text()
        match = re.search(r'(/assets/(index-[A-Za-z0-9_-]+\.js))', index_html)
        if not match:
            raise RuntimeError('Deployed index.html has no expected JavaScript bundle')
        old_asset_url, old_asset_name = match.group(1), match.group(2)
        old_js = build / 'static' / 'assets' / old_asset_name
        js_text = add_frontend_label(old_js.read_text())
        new_asset_name = 'index-' + sha256(js_text.encode())[:8] + '.js'
        (build / 'static' / 'assets' / new_asset_name).write_text(js_text)
        (build / 'static' / 'assets' / new_asset_name).chmod(0o644)
        assert index_html.count(old_asset_url) == 1
        index_path.write_text(index_html.replace(old_asset_url, '/assets/' + new_asset_name, 1))
        index_path.chmod(0o644)
        css = re.search(r'/assets/(index-[A-Za-z0-9_-]+\.css)', index_html)
        assert css and (build / 'static' / 'assets' / css.group(1)).is_file()
        (build / 'Dockerfile').write_text(
            f'FROM {image}\nUSER 0\nCOPY lab/ /app/lab/\nCOPY static/ /app/static/\n'
            f'RUN chmod -R a+rX /app\nUSER {app_user}\n')
        revision = sha256((build / 'lab/adapters.py').read_bytes() + (build / 'lab/main.py').read_bytes() +
                          (build / 'static/assets' / new_asset_name).read_bytes() + unit_bytes)
        new_image = f'p100-inference-lab:mg-{revision[:12]}'
        run('docker', 'build', '-t', new_image, build, timeout=300)
        run('docker', 'run', '--rm', '--network', 'none', '-w', '/app', '--entrypoint', 'python', new_image, '-c',
            "from lab.adapters import ENGINE_IDS, MANAGED_UNITS; import lab.main; "
            f"assert '{ENGINE}' in ENGINE_IDS and MANAGED_UNITS['{ENGINE}'] == '{UNIT.name}'",
            timeout=60)

        # ---- wait for gateway idle before touching any live configuration or restarting anything
        wait_gateway_idle(args.idle_timeout)

        # ---- snapshot every live file that may change
        snapshot_paths = [*runtime['sources'], *runtime['context_sources'], agent_config_path,
                          routes_path, GUARD, overlay, LAB / 'DEPLOYED_REVISION']
        if unit_existed:
            snapshot_paths.append(UNIT)
        snapshot = {}
        for path in snapshot_paths:
            assert path.exists() and not path.is_symlink(), f'Expected regular file {path}'
            info = path.stat()
            snapshot[path] = (path.read_bytes(), info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
        for index, path in enumerate(snapshot_paths):
            content, _, _, _ = snapshot[path]
            (backup / f'{index}-{path.name}').write_bytes(content)
            (backup / f'{index}-{path.name}').chmod(0o600)
        (backup / 'old-compose-files.json').write_text(json.dumps(compose_files, indent=2) + '\n')

        new_config = json.loads(agent_config_path.read_text())
        new_config[ENGINE] = {
            'unit_file': str(UNIT), 'unit_sha256': sha256(unit_bytes),
            'endpoint': f'http://127.0.0.1:{PORT}', 'upstream_token_file': str(DATA / 'inference-key'),
            'model_label': LABEL, 'serving_profile': serving,
        }
        new_routes = json.loads(routes_path.read_text())
        new_routes['upstreams'][ENGINE] = expected_upstream
        new_routes['models'][ALIAS] = expected_model
        overlay_config = json.loads(overlay.read_text())
        assert overlay_config['services']['lab']['image'] == image
        overlay_config['services']['lab']['image'] = new_image
        new_overlay = (json.dumps(overlay_config, indent=2) + '\n').encode()
        new_agent = (json.dumps(new_config, indent=2) + '\n').encode()
        new_routes_bytes = (json.dumps(new_routes, indent=2) + '\n').encode()
        guard_text = snapshot[GUARD][0].decode()
        assert guard_text.count('for peer in ') == 1
        peer_line = guard_text.split('for peer in ', 1)[1].split(';', 1)[0].split()
        new_guard = (guard_text if UNIT.name in peer_line
                     else guard_text.replace('for peer in ', f'for peer in {UNIT.name} ', 1)).encode()

        changed = []
        created_unit = False
        agent_restarted = False
        gateway_restarted = False
        switched = False
        try:
            for path in runtime['sources']:
                patched = add_engine_adapters(snapshot[path][0].decode())
                write_preserving(path, patched.encode())
                changed.append(path)
            for path, (old, new) in runtime['context_sources'].items():
                patched = update_context_limit(path, old, new)
                if patched != snapshot[path][0]:
                    write_preserving(path, patched)
                    changed.append(path)
            if not unit_existed:
                write(UNIT, unit_bytes, 1000, 1000, 0o644)
                created_unit = True
            user('systemctl', '--user', 'daemon-reload')
            if new_guard != snapshot[GUARD][0]:
                write_preserving(GUARD, new_guard)
                changed.append(GUARD)
            write_preserving(agent_config_path, new_agent); changed.append(agent_config_path)
            write_preserving(routes_path, new_routes_bytes); changed.append(routes_path)
            write_preserving(overlay, new_overlay); changed.append(overlay)

            # ---- validate the staged agent and gateway configuration with their own runtimes
            validator = (
                "import json,sys\n"
                f"sys.path.insert(0,{str(runtime['agent_backend'])!r})\n"
                "from lab.engine_agent import Controller\n"
                f"cfg=json.load(open({str(agent_config_path)!r}))\n"
                "c=Controller(cfg)\n"
                f"p=c.peers['{ENGINE}']\n"
                f"assert p.unit=={UNIT.name!r}\n"
                f"assert p.profile==json.loads({json.dumps(serving)!r})\n"
                "print('agent config ok')\n"
            )
            run(runtime['agent_python'], '-I', '-c', validator, timeout=60)
            gateway_validator = (
                "import sys\n"
                f"sys.path.insert(0,{str(runtime['gateway_backend'])!r})\n"
                "from lab.inference_gateway import Configuration, create_app\n"
                f"cfg=Configuration.model_validate_json(open({str(routes_path)!r},'rb').read())\n"
                "create_app(cfg)\n"
                "print('gateway config ok')\n"
            )
            run(runtime['gateway_python'], '-I', '-c', gateway_validator, timeout=60)
            run(*compose, 'config', '--quiet', timeout=60)

            # ---- recheck idle immediately before the gateway restart
            if args.idle_timeout:
                connections, active = gateway_load()
                if not (connections == [] and active == 0):
                    wait_gateway_idle(args.idle_timeout)
            gateway_restarted = True
            user('systemctl', '--user', 'restart', 'p100-inference-gateway.service')
            agent_restarted = True
            run('systemctl', 'restart', 'p100-lab-engine-agent.service')
            eventually(lambda: run('systemctl', 'is-active', 'p100-lab-engine-agent.service').strip() == 'active'
                       and Path('/run/p100-lab-engine-agent/agent.sock').exists(), seconds=120)
            switched = True
            run(*compose, 'up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                '--wait', '--wait-timeout', '90', 'lab', timeout=150)

            # ---- verify dashboard, gateway, routing and that nothing running was disturbed
            def check_dashboard():
                rows = engine_rows(container)
                (release / 'new-engines.json').write_text(json.dumps(rows, indent=2) + '\n')
                assert set(rows) == set(old_engines) | {ENGINE}
                differences = {}
                for engine_id, row in old_engines.items():
                    before_row, after_row = stable_engine(row), stable_engine(rows[engine_id])
                    if before_row != after_row:
                        differences[engine_id] = {'old': before_row, 'new': after_row}
                if differences:
                    raise RuntimeError('Existing engine rows changed: ' +
                                       json.dumps(differences, sort_keys=True)[:4000])
                added = rows[ENGINE]
                assert added['unit'] == UNIT.name and added['controls_available'] is True
                assert added['serving_profile'] == serving and added['configured_model'] == LABEL
                assert added['state'] in ('inactive', 'failed', 'active', 'activating')
                if engine_active:
                    assert added['ready'] is True and added['model'] == ALIAS, added
                else:
                    assert added['state'] in ('inactive', 'failed') and added['ready'] is False, added
                assert container_api(container, '/api/engines')['controls_enabled'] == old_api['controls_enabled']
                index_now = urlopen('http://192.168.0.188:3000/', timeout=10).read().decode()
                assert f'/assets/{new_asset_name}' in index_now
                assert urlopen('http://192.168.0.188:3000/assets/' + new_asset_name, timeout=10).status == 200
                return rows
            new_rows = eventually(check_dashboard, seconds=180)

            def check_gateway():
                rows = gateway_models(new_routes)
                assert set(rows) == set(old_other_gateway) | {ALIAS}
                for alias, row in old_other_gateway.items():
                    assert rows[alias] == row, f'Existing gateway model {alias} changed'
                assert rows[ALIAS]['max_model_len'] == CONTEXT
                assert rows[ALIAS]['limits']['max_output_tokens'] == MAX_OUTPUT
                assert rows[ALIAS]['available'] == engine_active, rows[ALIAS]
                return rows
            models = eventually(check_gateway)
            key = Path(routes['key_file']).read_text().strip()
            with urlopen(Request('http://192.168.0.188:8090/v1/models',
                                 headers={'Authorization': 'Bearer ' + key}), timeout=10) as response:
                json.load(response)

            assert {unit: unit_state(unit) for unit in old_units} == old_units, 'Existing engine unit state/PID changed'
            new_gpu_pids = sorted(line.strip() for line in run('nvidia-smi', '--query-compute-apps=pid',
                                                               '--format=csv,noheader').splitlines() if line.strip())
            assert new_gpu_pids == old_gpu_pids, 'Running GPU processes changed'
            assert run('systemctl', 'show', 'p100-lab-fans.service', '-p', 'MainPID', '--value').strip() == fan_pid
            assert run('nvidia-smi', '--query-gpu=uuid,power.limit,enforced.power.limit,persistence_mode',
                       '--format=csv,noheader') == power_before
            assert {name: json.loads(run('docker', 'inspect', name))[0]['State']['StartedAt']
                    for name in run('docker', 'ps', '--format', '{{.Names}}').splitlines() if name != container} == others
            assert run('systemctl', 'show', 'docker.service', '-p', 'ActiveEnterTimestampMonotonic',
                       '--value') == docker_started
            assert run('systemctl', 'is-active', 'p100-lab-engine-agent.service').strip() == 'active'
            assert user('systemctl', '--user', 'is-active', 'p100-inference-gateway.service').strip() == 'active'

            write_preserving(LAB / 'DEPLOYED_REVISION', (revision + '\n').encode())
            print(f'Installed {LABEL} as {ENGINE}; available in Engine services and Model library.', flush=True)
            print(f'Gateway model ID: {ALIAS}; dashboard API verified; existing engines and running processes unchanged.', flush=True)
            print(f'Backup: {backup}', flush=True)
        except BaseException as error:
            diagnostic = f'{type(error).__name__}: {error}\n'
            if isinstance(error, subprocess.CalledProcessError):
                diagnostic += (error.stdout or '') + '\n' + (error.stderr or '') + '\n'
            (backup / 'failure.txt').write_text(diagnostic)
            print('Installation failed; restoring previous configuration.', flush=True)
            try:
                if created_unit:
                    UNIT.unlink(missing_ok=True)
                for path in changed:
                    content, uid, gid, mode = snapshot[path]
                    write(path, content, uid, gid, mode)
                if created_unit or changed:
                    user('systemctl', '--user', 'daemon-reload')
                if agent_restarted:
                    run('systemctl', 'restart', 'p100-lab-engine-agent.service')
                if gateway_restarted:
                    user('systemctl', '--user', 'restart', 'p100-inference-gateway.service')
                if switched:
                    run(*compose, 'up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                        '--wait', '--wait-timeout', '90', 'lab', timeout=150)
                print('Previous configuration restored; the engine was not started or stopped.', flush=True)
                print(f'Diagnostics and backup: {release}', flush=True)
            except Exception as rollback_error:
                (backup / 'rollback-failure.txt').write_text(f'{type(rollback_error).__name__}: {rollback_error}\n')
                print(f'Rollback requires inspection. Backup: {release}', flush=True)
            raise
        finally:
            try:
                (backup / 'result.json').write_text(json.dumps({
                    'engine': ENGINE, 'alias': ALIAS, 'revision': revision, 'image': new_image,
                    'backup': str(backup)}, indent=2) + '\n')
            except OSError:
                pass


if __name__ == '__main__':
    main()
