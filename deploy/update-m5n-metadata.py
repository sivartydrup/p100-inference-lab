#!/usr/bin/env python3
"""Administrator metadata updater for the existing 1M Scream M5N profile.

Run the staged copy with sudo while the M5N engine may stay active. Updates
only the sealed host agent's M5N entry (model label, pinned unit digest and
serving profile) and rebuilds the dashboard image with the 1M static label.
Restarts only the engine agent and dashboard container. Does not change the
engine profile, start/stop the M5N engine or restart the gateway.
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
CHECKOUT = HOME / 'inference/scream-m5n'
DATA = HOME / 'inference/scream-m5n-256k'
UNIT = HOME / '.config/systemd/user/p100-lab-scream-m5n.service'
AGENT_UNIT = Path('/etc/systemd/system/p100-lab-engine-agent.service')
GATEWAY_UNIT_NAME = 'p100-inference-gateway.service'
ENGINE = 'scream-m5n'
ALIAS = 'scream-m5n-nemochonk-nano-95b-a7b-1m'
OLD_LABEL = 'Mistral 5 Nano 95B A7B 256K (Scream M5N)'
LABEL = 'Mistral 5 Nano 95B A7B 1M (Scream M5N)'
QUANT = 'UD-Q8_K_XL'
PORT = 8093
OLD_CONTEXT = 262144
CONTEXT = 1048576
MAX_OUTPUT = 32768
OLD_UI_TOKEN = '"scream-m5n":"Scream M5N 256K"'
NEW_UI_TOKEN = '"scream-m5n":"Scream M5N 1M"'
SERVING = {'alias': ALIAS, 'quantization': QUANT, 'context': CONTEXT,
           'max_output': MAX_OUTPUT, 'reasoning': True, 'vision': True}
MODEL_SHARDS = ('NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00001-of-00002.gguf',
                'NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00002-of-00002.gguf')
MODEL_SIZES = (49963182176, 8061577568)
MMPROJ = 'mmproj-F16.gguf'
MMPROJ_SIZE = 3339516384
DASHBOARD_URL = 'http://192.168.0.188:3000'
AGENT_SOCKET = Path('/run/p100-lab-engine-agent/agent.sock')
TELEMETRY_LIFECYCLE = Path('/var/lib/p100-inference-telemetry/model-lifecycle.json')
IMAGE_PATTERN = re.compile(r'((?:"image"|image)\s*:\s*"?p100-inference-lab:)[A-Za-z0-9._-]+')


def run(*args, timeout=180, cwd=None):
    return subprocess.run([str(x) for x in args], check=True, text=True,
                          stdout=subprocess.PIPE, cwd=cwd, timeout=timeout).stdout


def user(*args, timeout=180):
    return run('runuser', '-u', 'trav', '--', 'env', 'HOME=/home/trav',
               'XDG_RUNTIME_DIR=/run/user/1000',
               'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus',
               *args, timeout=timeout)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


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


def eventually(check, seconds=120, label='condition'):
    deadline = time.monotonic() + seconds
    last = None
    while True:
        try:
            return check()
        except Exception as error:
            last = error
            if time.monotonic() >= deadline:
                raise RuntimeError(f'Timed out waiting for {label}: {last}') from None
            time.sleep(1)


def wrapper_backend(wrapper_text):
    match = re.search(r"sys\.path\.insert\(\s*0\s*,\s*'([^']+)'\s*\)", wrapper_text)
    if not match:
        raise RuntimeError('Cannot locate runtime source path in agent wrapper')
    return Path(match.group(1))


def systemd_execstart(unit_text):
    line = next((line.split('=', 1)[1] for line in unit_text.splitlines() if line.startswith('ExecStart=')), None)
    if line is None:
        raise RuntimeError('Agent unit has no ExecStart')
    return shlex.split(line.replace('%h', str(HOME)).replace('%%', '%'))


def discover_agent_runtime():
    agent_tokens = systemd_execstart(AGENT_UNIT.read_text())
    config_index = agent_tokens.index('--config')
    agent_config = Path(agent_tokens[config_index + 1])
    agent_wrapper = next(Path(token) for token in agent_tokens[1:] if token.endswith('/agent.py'))
    agent_python = agent_tokens[0]
    agent_backend = wrapper_backend(agent_wrapper.read_text())
    info = agent_config.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022):
        raise RuntimeError('Agent configuration must be root-owned and not writable by the engine account')
    return {'agent_config': agent_config, 'agent_python': agent_python,
            'agent_backend': agent_backend}


def container_api(container, path):
    probe = f'''import json,os,urllib.request
key=open(os.environ['LAB_API_TOKEN_FILE']).read().strip()
r=urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8000{path}',headers={{'Authorization':'Bearer '+key}}),timeout=8)
print(json.dumps(json.load(r)))
'''
    return json.loads(run('docker', 'exec', container, 'python', '-c', probe, timeout=30))


def lab_container():
    names = [name for name in run('docker', 'ps', '--filter', 'label=com.docker.compose.service=lab',
                                  '--format', '{{.Names}}').split() if name]
    if len(names) != 1:
        raise RuntimeError(f'Expected one running lab container, found {names}')
    return names[0]


def inspect(container):
    rows = json.loads(run('docker', 'inspect', container))
    if len(rows) != 1:
        raise RuntimeError(f'Unexpected inspect result for {container}')
    return rows[0]


def http_get(path, timeout=10):
    with urlopen(DASHBOARD_URL + path, timeout=timeout) as response:
        return response.read()


def unit_state(unit):
    out = user('systemctl', '--user', 'show', unit, '-p', 'ActiveState', '-p', 'MainPID')
    return dict(line.split('=', 1) for line in out.splitlines() if '=' in line)


def stable_engine(row):
    return {key: row.get(key) for key in ('id', 'unit', 'configured_model', 'serving_profile',
                                          'controls_available', 'boot_enabled', 'boot_state')}


def agent_status(agent_config_path):
    config = json.loads(Path(agent_config_path).read_text())
    token = Path(config['ipc_token_file']).read_text().strip()
    request = json.dumps({'token': token, 'operation': 'status', 'engine': ENGINE}).encode() + b'\n'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(8)
        connection.connect(str(AGENT_SOCKET))
        connection.sendall(request)
        with connection.makefile('rb') as stream:
            raw = stream.readline(32769)
    if len(raw) > 32768 or not raw.endswith(b'\n'):
        raise RuntimeError('Invalid agent reply')
    reply = json.loads(raw)
    if reply.get('ok') is not True or not isinstance(reply.get('result'), dict):
        raise RuntimeError('Agent refused status request')
    return reply['result']


def validate_agent_config(agent_config_path, runtime, serving):
    validator = (
        "import json,sys\n"
        f"sys.path.insert(0, {str(runtime['agent_backend'])!r})\n"
        "from lab.engine_agent import AgentController\n"
        f"cfg=json.load(open({str(agent_config_path)!r}))\n"
        "c=AgentController(cfg)\n"
        f"p=c.peers[{ENGINE!r}]\n"
        f"assert p.unit == {UNIT.name!r}\n"
        f"assert p.model_label == {LABEL!r}\n"
        f"assert p.profile == {serving!r}\n"
        "assert all(peer.trusted_unit() for peer in c.peers.values())\n"
        "print('agent config ok')\n"
    )
    run(runtime['agent_python'], '-I', '-c', validator, timeout=60)


def unit_digest(unit):
    path = Path(unit)
    if path.parent != HOME / '.config/systemd/user':
        raise RuntimeError(f'Unexpected engine unit path: {path}')
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
        raise RuntimeError(f'Engine unit is not a private regular file: {path}')
    return sha256(path.read_bytes())


def peer_pins_trusted(agent_config):
    engines = agent_config.get('engines')
    if not isinstance(engines, dict) or not engines:
        return False
    for entry in engines.values():
        if not isinstance(entry, dict) or not isinstance(entry.get('unit_file'), str):
            return False
        try:
            if unit_digest(entry['unit_file']) != entry.get('unit_sha256'):
                return False
        except (OSError, RuntimeError):
            return False
    return True


def reconcile_pins(agent_config):
    repinned = {}
    for name, entry in agent_config['engines'].items():
        if not isinstance(entry, dict) or not isinstance(entry.get('unit_file'), str):
            raise RuntimeError(f'Unexpected engine entry for {name}')
        current = unit_digest(entry['unit_file'])
        if entry.get('unit_sha256') != current:
            repinned[name] = entry.get('unit_sha256')
            entry['unit_sha256'] = current
    return repinned


def validate_profile():
    profile_path = DATA / 'profile.json'
    profile = json.loads(profile_path.read_text())
    key = (DATA / 'inference-key').read_text().strip()
    assert profile['family'] == 'm5n' and profile['model_name'] == ALIAS and profile['alias'] == ALIAS
    assert profile['port'] == PORT and profile['api_key'] == key and len(key) >= 32
    assert profile['context'] == CONTEXT and profile['max_output'] == MAX_OUTPUT
    model = Path(profile['model'])
    assert model == DATA / 'models' / MODEL_SHARDS[0] and model.is_file()
    assert model.stat().st_size == MODEL_SIZES[0]
    shard2 = model.with_name(MODEL_SHARDS[1])
    assert shard2.is_file() and shard2.stat().st_size == MODEL_SIZES[1]
    mmproj = Path(profile['mmproj'])
    assert mmproj == DATA / 'models' / MMPROJ and mmproj.is_file() and mmproj.stat().st_size == MMPROJ_SIZE
    assert profile['args'] == ['--model', str(model), '--alias', ALIAS, '--host', '127.0.0.1',
                               '--port', str(PORT), '-c', str(CONTEXT), '--mmproj', str(mmproj)]
    assert Path(profile['exe']) == CHECKOUT / 'engine-m5n' / 'm5n' and Path(profile['exe']).is_file()
    assert Path(profile['tok']) == CHECKOUT / 'engine-m5n' / 'serve' / 'm5n_tok' and Path(profile['tok']).is_file()
    assert Path(profile['vis']) == CHECKOUT / 'engine-m5n' / 'serve' / 'm5n_vis' and Path(profile['vis']).is_file()
    assert Path(profile['run']) == CHECKOUT / 'engine-m5n' / 'serve' / 'run_server.sh' and Path(profile['run']).is_file()
    assert Path(profile['python']) == DATA / 'venv' / 'bin' / 'python' and Path(profile['python']).is_file()
    assert profile['vision'] == {'exe': str(CHECKOUT / 'engine-m5n' / 'serve' / 'm5n_vis'),
                                 'mmproj': str(mmproj), 'model': str(model)}
    assert DATA.stat().st_uid == 1000 and stat.S_IMODE(DATA.stat().st_mode) & 0o077 == 0
    key_info = (DATA / 'inference-key').stat()
    assert key_info.st_uid == 1000 and stat.S_IMODE(key_info.st_mode) == 0o600
    unit_info = UNIT.lstat()
    assert stat.S_ISREG(unit_info.st_mode) and unit_info.st_uid == 1000 and not (unit_info.st_mode & 0o022)
    unit_bytes = UNIT.read_bytes()
    unit_text = unit_bytes.decode()
    assert 'Description=Scream P100 Mistral 5 Nano 95B A7B 1M inference' in unit_text
    assert f'--alias {ALIAS} ' in unit_text and f'--port {PORT} ' in unit_text
    assert f' -c {CONTEXT} ' in unit_text and '--model %h/inference/scream-m5n-256k/models/' in unit_text
    assert unit_text.count('--model ') == 1 and unit_text.count(' -c ') == 1
    return serving_from_profile(profile), unit_bytes


def serving_from_profile(profile):
    serving = {'alias': profile['alias'], 'quantization': QUANT, 'context': profile['context'],
               'max_output': profile['max_output'], 'reasoning': True, 'vision': True}
    assert serving == SERVING
    return serving


def check_lifecycle_idle():
    if not TELEMETRY_LIFECYCLE.exists():
        return
    try:
        lifecycle = json.loads(TELEMETRY_LIFECYCLE.read_text())
    except (OSError, ValueError):
        return
    if isinstance(lifecycle, dict) and lifecycle.get('switching') is True:
        raise RuntimeError('Model switch is in progress; retry after it finishes')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    args = parser.parse_args()
    if os.geteuid() != 0:
        sys.exit('Run this updater with sudo python3.')
    with (LAB / '.deployment.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_lifecycle_idle()

        serving, unit_bytes = validate_profile()
        unit_digest = sha256(unit_bytes)
        runtime = discover_agent_runtime()
        agent_config_path = runtime['agent_config']
        old_agent_bytes = agent_config_path.read_bytes()
        old_agent = json.loads(old_agent_bytes)
        if not isinstance(old_agent, dict) or set(old_agent) != {'ipc_token_file', 'engines'}:
            raise RuntimeError('Unexpected sealed agent configuration shape')
        engines = old_agent['engines']
        if not isinstance(engines, dict) or ENGINE not in engines:
            raise RuntimeError('Scream M5N is not configured in the sealed agent')
        old_entry = dict(engines[ENGINE])
        allowed = {'unit_file', 'unit_sha256', 'endpoint', 'upstream_token_file',
                   'model_label', 'serving_profile'}
        if not set(old_entry) <= allowed:
            raise RuntimeError('Unexpected sealed agent M5N entry fields')
        if (old_entry.get('unit_file') != str(UNIT)
                or old_entry.get('endpoint') != f'http://127.0.0.1:{PORT}'
                or old_entry.get('upstream_token_file') != str(DATA / 'inference-key')):
            raise RuntimeError('Sealed agent M5N paths differ from the expected profile')
        old_serving = old_entry.get('serving_profile')
        if (not isinstance(old_serving, dict) or old_serving.get('alias') != ALIAS
                or old_serving.get('quantization') != QUANT or old_serving.get('max_output') != MAX_OUTPUT
                or old_serving.get('reasoning') is not True or old_serving.get('vision') is not True
                or old_serving.get('context') not in (OLD_CONTEXT, CONTEXT)):
            raise RuntimeError('Unexpected sealed agent M5N serving profile')
        if old_entry.get('model_label') not in (OLD_LABEL, LABEL):
            raise RuntimeError('Unexpected sealed agent M5N model label')

        old_all_trusted = peer_pins_trusted(old_agent)
        repinned = {}
        if old_entry.get('unit_sha256') != unit_digest:
            repinned[ENGINE] = old_entry.get('unit_sha256')
        new_agent = json.loads(json.dumps(old_agent))
        new_entry = dict(old_entry)
        new_entry['unit_sha256'] = unit_digest
        new_entry['model_label'] = LABEL
        new_entry['serving_profile'] = serving
        new_agent['engines'][ENGINE] = new_entry
        repinned.update(reconcile_pins(new_agent))
        if repinned:
            print('Re-pinning changed unit digests: ' + ', '.join(sorted(repinned)), flush=True)
        new_agent_bytes = (json.dumps(new_agent, indent=2) + '\n').encode()
        agent_changed = new_agent_bytes != old_agent_bytes

        container = lab_container()
        before = inspect(container)
        if not before.get('State', {}).get('Running'):
            raise RuntimeError('Lab container is not running')
        image = before['Config']['Image']
        app_user = before['Config']['User']
        if not app_user or app_user in ('0', 'root', '0:0'):
            raise RuntimeError('Lab container must run as a non-root user')
        labels = before['Config'].get('Labels') or {}
        project = labels.get('com.docker.compose.project') or 'p100-inference-lab'
        service = labels.get('com.docker.compose.service') or 'lab'
        workdir = labels.get('com.docker.compose.project.working_dir') or str(LAB)
        compose_label = labels.get('com.docker.compose.project.config_files')
        compose_files = [Path(item.strip()) for item in (compose_label or '').split(',') if item.strip()]
        if not compose_files or not all(path.is_file() and not path.is_symlink() for path in compose_files):
            raise RuntimeError(f'Active Compose files are unavailable: {compose_files}')
        compose = ['docker', 'compose', '-p', project]
        for path in compose_files:
            compose += ['-f', str(path)]
        resolved = json.loads(run(*compose, 'config', '--format', 'json', cwd=workdir))['services'][service]
        if resolved.get('image') != image:
            raise RuntimeError('Running dashboard image differs from the active Compose configuration')

        old_api = container_api(container, '/api/engines')
        old_rows = {row['id']: row for row in old_api['items']}
        if ENGINE not in old_rows:
            raise RuntimeError('Scream M5N is missing from the dashboard engine list')
        old_m5n = old_rows[ENGINE]
        old_engine_state = unit_state(UNIT.name)
        old_gateway_state = unit_state(GATEWAY_UNIT_NAME)
        old_other_unit_states = {row['unit']: unit_state(row['unit']) for row in old_rows.values()
                                 if row.get('unit') and row['id'] != ENGINE}
        old_gpu_pids = sorted(line.strip() for line in run('nvidia-smi', '--query-compute-apps=pid',
                                                           '--format=csv,noheader').splitlines() if line.strip())
        old_fan_pid = run('systemctl', 'show', 'p100-lab-fans.service', '-p', 'MainPID', '--value').strip()
        old_power = run('nvidia-smi', '--query-gpu=uuid,power.limit,enforced.power.limit,persistence_mode',
                        '--format=csv,noheader')
        old_other_containers = {name: inspect(name)['State']['StartedAt']
                                for name in run('docker', 'ps', '--format', '{{.Names}}').splitlines()
                                if name and name != container}
        old_docker_started = run('systemctl', 'show', 'docker.service',
                                 '-p', 'ActiveEnterTimestampMonotonic', '--value')

        release = Path(tempfile.mkdtemp(prefix='p100-lab-m5n1m-', dir='/opt'))
        release.chmod(0o755)
        backup = release / 'backup'
        backup.mkdir(mode=0o700)
        (release / 'old-engines.json').write_text(json.dumps(old_api, indent=2) + '\n')
        (backup / 'old-compose-files.json').write_text(json.dumps([str(p) for p in compose_files], indent=2) + '\n')

        build = release / 'build'
        build.mkdir()
        run('docker', 'cp', f'{container}:/app/static', build / 'static')
        index_path = build / 'static' / 'index.html'
        index_html = index_path.read_text()
        match = re.search(r'(/assets/(index-[A-Za-z0-9_-]+\.js))', index_html)
        if not match:
            raise RuntimeError('Deployed index.html has no expected JavaScript bundle')
        old_asset_url, old_asset_name = match.group(1), match.group(2)
        old_js_path = build / 'static' / 'assets' / old_asset_name
        old_js_text = old_js_path.read_text()
        old_count, new_count = old_js_text.count(OLD_UI_TOKEN), old_js_text.count(NEW_UI_TOKEN)
        if old_count == 1 and new_count == 0:
            static_update_needed = True
            new_js_text = old_js_text.replace(OLD_UI_TOKEN, NEW_UI_TOKEN, 1)
            new_asset_name = 'index-' + sha256(new_js_text.encode())[:8] + '.js'
            (build / 'static' / 'assets' / new_asset_name).write_text(new_js_text)
            (build / 'static' / 'assets' / new_asset_name).chmod(0o644)
            index_path.write_text(index_html.replace(old_asset_url, '/assets/' + new_asset_name, 1))
            index_path.chmod(0o644)
        elif old_count == 0 and new_count == 1:
            static_update_needed = False
            new_js_text = old_js_text
            new_asset_name = old_asset_name
        else:
            raise RuntimeError(f'Unexpected deployed M5N frontend labels (old={old_count}, new={new_count})')
        css = re.search(r'/assets/(index-[A-Za-z0-9_-]+\.css)', index_html)
        if not css or not (build / 'static' / 'assets' / css.group(1)).is_file():
            raise RuntimeError('Deployed dashboard stylesheet is missing')
        revision = sha256(new_js_text.encode() + unit_bytes + json.dumps(serving, sort_keys=True).encode()
                          + new_agent_bytes)
        if static_update_needed:
            (build / 'Dockerfile').write_text(
                f'FROM {image}\nUSER 0\nCOPY static/ /app/static/\nRUN chmod -R a+rX /app\nUSER {app_user}\n')
            new_image = f'p100-inference-lab:m5n1m-{revision[:12]}'
            run('docker', 'build', '-t', new_image, build, timeout=300)
            probe = (
                "import lab.main\n"
                "html=open('/app/static/index.html').read()\n"
                f"assert '/assets/{new_asset_name}' in html\n"
                f"js=open('/app/static/assets/{new_asset_name}').read()\n"
                f"assert {NEW_UI_TOKEN!r} in js and {OLD_UI_TOKEN!r} not in js\n"
                "print('image ok')\n"
            )
            run('docker', 'run', '--rm', '--network', 'none', '-w', '/app', '--entrypoint', 'python',
                new_image, '-c', probe, timeout=60)
        else:
            new_image = image

        candidate = release / 'candidate-agent-config.json'
        write(candidate, new_agent_bytes, 0, 0, 0o600)
        validate_agent_config(candidate, runtime, serving)

        status_now = None
        try:
            status_now = agent_status(agent_config_path)
        except Exception:
            pass
        agent_status_ok = (isinstance(status_now, dict)
                           and status_now.get('configured_model') == LABEL
                           and status_now.get('serving_profile') == serving
                           and status_now.get('unit') == UNIT.name
                           and status_now.get('controls_available') is True)
        agent_restart_needed = agent_changed or not agent_status_ok

        snapshot_paths = [agent_config_path, *compose_files, LAB / 'DEPLOYED_REVISION']
        snapshot = {}
        for path in snapshot_paths:
            if not path.exists() or path.is_symlink():
                raise RuntimeError(f'Expected regular file {path}')
            info = path.stat()
            snapshot[path] = (path.read_bytes(), info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
            (backup / f'{len(snapshot) - 1}-{path.name}').write_bytes(snapshot[path][0])
            (backup / f'{len(snapshot) - 1}-{path.name}').chmod(0o600)

        new_compose = {}
        if static_update_needed:
            new_tag = new_image.split(':', 1)[1]
            for path in compose_files:
                text = snapshot[path][0].decode('utf-8')
                replaced = IMAGE_PATTERN.sub(lambda m: m.group(1) + new_tag, text)
                if replaced != text:
                    new_compose[path] = replaced.encode('utf-8')
            if not new_compose:
                raise RuntimeError('No dashboard image reference was found in the active Compose files')

        if not agent_changed and not agent_restart_needed and not static_update_needed:
            row = old_m5n
            if row.get('configured_model') != LABEL or row.get('serving_profile') != serving:
                raise RuntimeError('Dashboard metadata is stale even though configuration files are current')
            html = http_get('/').decode('utf-8', errors='replace')
            if f'/assets/{new_asset_name}' not in html:
                raise RuntimeError('Dashboard does not serve the expected M5N bundle')
            print(f'{LABEL} is already configured in the agent and dashboard; no changes made.', flush=True)
            (backup / 'result.json').write_text(json.dumps({
                'engine': ENGINE, 'alias': ALIAS, 'label': LABEL, 'context': CONTEXT,
                'revision': revision, 'image': new_image, 'backup': str(backup),
                'changed': False}, indent=2) + '\n')
            return

        changed_paths = []
        agent_restarted = False
        dashboard_touched = False
        revision_path = LAB / 'DEPLOYED_REVISION'
        desired_revision = (revision + '\n').encode()
        try:
            if agent_changed:
                write_preserving(agent_config_path, new_agent_bytes)
                changed_paths.append(agent_config_path)
            if agent_restart_needed:
                agent_restarted = True
                run('systemctl', 'restart', 'p100-lab-engine-agent.service', timeout=60)
                eventually(lambda: run('systemctl', 'is-active', 'p100-lab-engine-agent.service').strip() == 'active'
                           and AGENT_SOCKET.exists(), seconds=120, label='engine agent restart')

            def check_agent_result():
                status = agent_status(agent_config_path)
                assert status.get('configured_model') == LABEL
                assert status.get('serving_profile') == serving
                assert status.get('unit') == UNIT.name
                assert status.get('controls_available') is True
                return status
            eventually(check_agent_result, seconds=60, label='updated engine agent status')

            if static_update_needed:
                for path, data in new_compose.items():
                    write_preserving(path, data)
                    changed_paths.append(path)
                run(*compose, 'config', '--quiet', cwd=workdir, timeout=60)
                resolved = json.loads(run(*compose, 'config', '--format', 'json', cwd=workdir))['services'][service]
                if resolved.get('image') != new_image:
                    raise RuntimeError('Resolved Compose image did not change to the new dashboard image')
                dashboard_touched = True
                run(*compose, 'up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                    '--wait', '--wait-timeout', '90', service, cwd=workdir, timeout=150)

            def check_dashboard():
                current = lab_container()
                current_info = inspect(current)
                if not current_info.get('State', {}).get('Running'):
                    raise RuntimeError('Dashboard container is not running')
                if static_update_needed and current_info['Config']['Image'] != new_image:
                    raise RuntimeError('Dashboard container still uses the old image')
                api = container_api(current, '/api/engines')
                rows = {row['id']: row for row in api.get('items', [])}
                if set(rows) != set(old_rows):
                    raise RuntimeError('Dashboard engine list changed')
                if api.get('controls_enabled') != old_api.get('controls_enabled'):
                    raise RuntimeError('Dashboard controls flag changed')
                for engine_id, old_row in old_rows.items():
                    if engine_id == ENGINE:
                        continue
                    row = rows[engine_id]
                    if row.get('state') == 'unavailable' or old_row.get('state') == 'unavailable':
                        # The agent's shared status lock can briefly report an
                        # engine unavailable while another request is in flight.
                        continue
                    for key in ('unit', 'configured_model', 'serving_profile', 'boot_enabled', 'boot_state'):
                        if row.get(key) != old_row.get(key):
                            raise RuntimeError(f'Existing engine {engine_id} {key} changed')
                    if old_row.get('controls_available') is True and row.get('controls_available') is not True:
                        raise RuntimeError(f'Existing engine {engine_id} lost controls availability')
                row = rows[ENGINE]
                if row.get('unit') != UNIT.name or row.get('configured_model') != LABEL:
                    raise RuntimeError('Dashboard does not show the updated M5N label')
                if row.get('serving_profile') != serving:
                    raise RuntimeError('Dashboard does not show the updated M5N serving profile')
                expected_controls = bool(old_api.get('controls_enabled'))
                if row.get('controls_available') is not expected_controls:
                    raise RuntimeError('Dashboard controls availability did not follow the pinned unit digest')
                if old_engine_state.get('ActiveState') == 'active':
                    if row.get('ready') is not True or row.get('model') != ALIAS:
                        raise RuntimeError('M5N is not ready after the metadata update')
                    if (row.get('runtime') or {}).get('context') != CONTEXT:
                        raise RuntimeError('M5N runtime context is not 1M')
                html = http_get('/').decode('utf-8', errors='replace')
                if f'/assets/{new_asset_name}' not in html:
                    raise RuntimeError('Dashboard index does not reference the updated M5N bundle')
                js = http_get('/assets/' + new_asset_name).decode('utf-8', errors='replace')
                if NEW_UI_TOKEN not in js or OLD_UI_TOKEN in js:
                    raise RuntimeError('Dashboard static bundle does not contain the 1M label')
                return row
            eventually(check_dashboard, seconds=120, label='updated dashboard metadata')

            if unit_state(UNIT.name) != old_engine_state:
                raise RuntimeError('M5N unit state or PID changed during metadata update')
            if unit_state(GATEWAY_UNIT_NAME) != old_gateway_state:
                raise RuntimeError('Gateway unit state or PID changed during metadata update')
            for unit, state in old_other_unit_states.items():
                if unit_state(unit) != state:
                    raise RuntimeError(f'Managed engine unit {unit} changed during metadata update')
            if sorted(line.strip() for line in run('nvidia-smi', '--query-compute-apps=pid',
                                                   '--format=csv,noheader').splitlines() if line.strip()) != old_gpu_pids:
                raise RuntimeError('GPU process list changed during metadata update')
            if run('systemctl', 'show', 'p100-lab-fans.service', '-p', 'MainPID', '--value').strip() != old_fan_pid:
                raise RuntimeError('Fan service changed during metadata update')
            if run('nvidia-smi', '--query-gpu=uuid,power.limit,enforced.power.limit,persistence_mode',
                   '--format=csv,noheader') != old_power:
                raise RuntimeError('GPU power policy changed during metadata update')
            current_others = {name: inspect(name)['State']['StartedAt']
                              for name in run('docker', 'ps', '--format', '{{.Names}}').splitlines()
                              if name and name != lab_container()}
            if current_others != old_other_containers:
                raise RuntimeError('Another container changed during metadata update')
            if run('systemctl', 'show', 'docker.service', '-p', 'ActiveEnterTimestampMonotonic',
                   '--value') != old_docker_started:
                raise RuntimeError('Docker service changed during metadata update')
            if run('systemctl', 'is-active', 'p100-lab-engine-agent.service').strip() != 'active':
                raise RuntimeError('Engine agent is not active after metadata update')
            if user('systemctl', '--user', 'is-active', GATEWAY_UNIT_NAME).strip() != 'active':
                raise RuntimeError('Gateway is not active after metadata update')

            if snapshot[revision_path][0] != desired_revision:
                write_preserving(revision_path, desired_revision)
                changed_paths.append(revision_path)
            print(f'Updated {LABEL} metadata; dashboard image: {new_image}.', flush=True)
            print(f'M5N engine state/PID preserved; gateway PID preserved; backup: {backup}', flush=True)
        except BaseException as error:
            diagnostic = f'{type(error).__name__}: {error}\n'
            if isinstance(error, subprocess.CalledProcessError):
                diagnostic += (error.stdout or '') + '\n' + (error.stderr or '') + '\n'
            (backup / 'failure.txt').write_text(diagnostic)
            print('Update failed; restoring previous configuration.', flush=True)
            keep_agent_config = (agent_config_path in changed_paths and not old_all_trusted)
            try:
                for path in dict.fromkeys(changed_paths):
                    if keep_agent_config and path == agent_config_path:
                        continue
                    content, uid, gid, mode = snapshot[path]
                    write(path, content, uid, gid, mode)
                def check_rollback_agent():
                    if run('systemctl', 'is-active', 'p100-lab-engine-agent.service').strip() != 'active':
                        raise RuntimeError('agent is not active')
                    if not AGENT_SOCKET.exists():
                        raise RuntimeError('agent socket is missing')
                    return agent_status(agent_config_path)
                if keep_agent_config:
                    run('systemctl', 'restart', 'p100-lab-engine-agent.service', timeout=60)
                    eventually(check_rollback_agent, seconds=120, label='engine agent recovery restart')
                    print('Previous agent configuration cannot pass pinned-unit verification; '
                          'kept the updated agent configuration so the agent remains available.', flush=True)
                elif agent_restarted or agent_config_path in changed_paths:
                    run('systemctl', 'restart', 'p100-lab-engine-agent.service', timeout=60)
                    eventually(check_rollback_agent, seconds=120, label='engine agent rollback restart')
                if dashboard_touched:
                    run(*compose, 'up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                        '--wait', '--wait-timeout', '90', service, cwd=workdir, timeout=150)
                    eventually(lambda: json.loads(http_get('/healthz')).get('status') == 'ok',
                               seconds=90, label='dashboard rollback health')
                print(f'Previous configuration restored; backup: {release}', flush=True)
            except Exception as rollback_error:
                (backup / 'rollback-failure.txt').write_text(f'{type(rollback_error).__name__}: {rollback_error}\n')
                print(f'Rollback requires inspection. Backup: {release}', flush=True)
            raise
        finally:
            try:
                (backup / 'result.json').write_text(json.dumps({
                    'engine': ENGINE, 'alias': ALIAS, 'label': LABEL, 'context': CONTEXT,
                    'revision': revision, 'image': new_image, 'backup': str(backup),
                    'repinned': repinned, 'old_all_trusted': old_all_trusted}, indent=2) + '\n')
            except OSError:
                pass


if __name__ == '__main__':
    main()
