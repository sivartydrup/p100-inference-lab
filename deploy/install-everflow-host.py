"""One-time administrator installer for the Everflow music-generation profile.

Run with sudo after the generation service has been moved onto the
p100-lab-everflow.service systemd user unit. Leaves existing engines, their
units, models, gateway routes and running inference processes untouched.
Installs the profile into the running dashboard and host agent, never starts
or stops an engine, and verifies the new Engine services row.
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
from urllib.request import urlopen

HOME = Path('/home/trav')
LAB = HOME / 'p100-inference-lab'
STAGE = HOME / 'inference/everflow-install'
EVERFLOW = HOME / 'everflow-generator'
TOKEN = EVERFLOW / 'gen-token'
UNIT = HOME / '.config/systemd/user/p100-lab-everflow.service'
GUARD = HOME / '.config/p100-gateway/gpu-engine-idle.sh'
ENGINE = 'everflow'
UNIT_NAME = 'p100-lab-everflow.service'
LABEL = 'Everflow Music Generator (ACE-Step)'
MODEL_LABEL = 'Everflow ACE-Step 3.5B (2x P100)'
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


def add_engine_adapters(text):
    if '"everflow"' in text:
        raise RuntimeError('adapters.py already contains everflow')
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
        new_inner = stripped + ' "everflow",'
    elif stripped:
        new_inner = stripped + ', "everflow"'
    else:
        new_inner = '"everflow",'
    patched = text[:start + 1] + new_inner + trailing + text[end:]
    compile(patched, 'adapters.py', 'exec')
    return patched


def add_engine_literal(text):
    if '"everflow"' in text:
        raise RuntimeError('main.py already contains everflow')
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
        new_inner = stripped + ' "everflow",'
    elif stripped:
        new_inner = stripped + ', "everflow"'
    else:
        new_inner = '"everflow",'
    patched = text[:start + 1] + new_inner + trailing + text[end:]
    compile(patched, 'main.py', 'exec')
    return patched


def add_frontend_label(text):
    needle = 'scream:"Scream P100",'
    entry = f'"everflow":"{LABEL}",'
    if entry in text:
        raise RuntimeError('frontend bundle already contains everflow')
    if text.count(needle) != 1:
        raise RuntimeError('Unexpected deployed frontend engine map')
    return text.replace(needle, needle + entry, 1)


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
    gateway_backend = wrapper_backend(gateway_wrapper.read_text())
    sources = []
    for backend in (agent_backend, gateway_backend):
        adapters = backend / 'lab' / 'adapters.py'
        if adapters not in sources:
            sources.append(adapters)
    return {'agent_config': agent_config, 'agent_python': agent_python,
            'sources': sources, 'agent_backend': agent_backend}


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


def engine_rows(container):
    rows = container_api(container, '/api/engines')['items']
    return {row['id']: row for row in rows}


def stable_engine(row):
    return {key: row.get(key) for key in ('id', 'unit', 'configured_model', 'serving_profile',
                                          'controls_available', 'boot_enabled', 'boot_state')}


def unit_state(unit):
    out = user('systemctl', '--user', 'show', unit, '-p', 'ActiveState', '-p', 'MainPID')
    return dict(line.split('=', 1) for line in out.splitlines() if '=' in line)


def validate_service():
    app = (EVERFLOW / 'app' / 'main.py').read_text()
    if '/v1/models' not in app or 'GEN_TOKEN_FILE' not in app:
        raise RuntimeError('Everflow service is missing /v1/models or GEN_TOKEN_FILE support')
    for relative in ('.venv/bin/uvicorn', 'models/ace-step/ace_step_transformer/config.json'):
        if not (EVERFLOW / relative).exists():
            raise RuntimeError(f'Everflow prerequisite missing: {relative}')
    info = TOKEN.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 1000
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise RuntimeError('Everflow token file must be trav-owned mode 600')
    with TOKEN.open() as stream:
        value = stream.read(513)
    if len(value) > 512 or not 32 <= len(value) <= 512 or any(c in value for c in '\r\n'):
        raise RuntimeError('Invalid Everflow token file')
    unit_bytes = (STAGE / UNIT_NAME).read_bytes()
    for needle in (
        b'ExecStart=/home/trav/everflow-generator/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8080',
        b'Environment=GEN_TOKEN_FILE=/home/trav/everflow-generator/gen-token',
        b'gpu-engine-idle.sh',
    ):
        if needle not in unit_bytes:
            raise RuntimeError('Unexpected staged Everflow unit file')
    return unit_bytes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    if os.geteuid() != 0:
        sys.exit('Run this installer with sudo python3.')
    with (LAB / '.deployment.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        # ---- validate host preparation (trav-owned, no side effects)
        unit_bytes = validate_service()
        runtime = discover_runtime()
        agent_config_path = runtime['agent_config']
        agent_config = json.loads(agent_config_path.read_text())
        if ENGINE in agent_config:
            raise RuntimeError('everflow is already configured in the host agent')
        if not UNIT.exists() and not UNIT.is_symlink():
            raise RuntimeError('Everflow systemd user unit is not installed')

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
        if ENGINE in old_engines:
            raise RuntimeError('everflow is already registered in the dashboard')
        unavailable = sorted(row['id'] for row in old_engines.values()
                             if row.get('unit') and not row.get('controls_available'))
        if unavailable:
            raise RuntimeError(f'Engine agent baseline is unavailable for {unavailable}; retry later')
        old_units = {row['unit']: unit_state(row['unit']) for row in old_engines.values() if row.get('unit')}
        old_gpu_pids = sorted(line.strip() for line in run('nvidia-smi', '--query-compute-apps=pid',
                                                           '--format=csv,noheader').splitlines() if line.strip())

        # ---- build the patched dashboard image off-line; no live state changed yet
        release = Path(tempfile.mkdtemp(prefix='p100-lab-everflow-', dir='/opt'))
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
        new_asset = build / 'static' / 'assets' / new_asset_name
        new_asset.write_text(js_text)
        new_asset.chmod(0o644)
        assert index_html.count(old_asset_url) == 1
        index_path.write_text(index_html.replace(old_asset_url, '/assets/' + new_asset_name, 1))
        index_path.chmod(0o644)
        css = re.search(r'/assets/(index-[A-Za-z0-9_-]+\.css)', index_html)
        assert css and (build / 'static' / 'assets' / css.group(1)).is_file()
        (build / 'Dockerfile').write_text(
            f'FROM {image}\nUSER 0\nCOPY lab/ /app/lab/\nCOPY static/ /app/static/\n'
            f'RUN chmod -R a+rX /app\nUSER {app_user}\n')
        revision = sha256((build / 'lab/adapters.py').read_bytes() + (build / 'lab/main.py').read_bytes() +
                          new_asset.read_bytes() + unit_bytes)
        new_image = f'p100-inference-lab:everflow-{revision[:12]}'
        run('docker', 'build', '-t', new_image, build, timeout=300)
        run('docker', 'run', '--rm', '--network', 'none', '-w', '/app', '--entrypoint', 'python', new_image, '-c',
            "from lab.adapters import ENGINE_IDS, MANAGED_UNITS; import lab.main; "
            "assert 'everflow' in ENGINE_IDS and MANAGED_UNITS['everflow'] == 'p100-lab-everflow.service'",
            timeout=60)

        # ---- snapshot every live file that may change
        snapshot_paths = [*runtime['sources'], agent_config_path, GUARD, overlay, LAB / 'DEPLOYED_REVISION', UNIT]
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
            'endpoint': 'http://127.0.0.1:8080', 'upstream_token_file': str(TOKEN),
            'model_label': MODEL_LABEL,
        }
        overlay_config = json.loads(overlay.read_text())
        assert overlay_config['services']['lab']['image'] == image
        overlay_config['services']['lab']['image'] = new_image
        new_overlay = (json.dumps(overlay_config, indent=2) + '\n').encode()
        new_agent = (json.dumps(new_config, indent=2) + '\n').encode()
        guard_text = snapshot[GUARD][0].decode()
        new_guard = guard_text
        if UNIT_NAME not in guard_text:
            assert guard_text.count('for peer in ') == 1
            new_guard = guard_text.replace('for peer in ', f'for peer in {UNIT_NAME} ', 1)
        unit_changed = snapshot[UNIT][0] != unit_bytes or snapshot[UNIT][1:] != (1000, 1000, 0o644)

        changed = []
        agent_restarted = False
        switched = False
        try:
            for path in runtime['sources']:
                patched = add_engine_adapters(snapshot[path][0].decode())
                write_preserving(path, patched.encode())
                changed.append(path)
            if unit_changed:
                write(UNIT, unit_bytes, 1000, 1000, 0o644)
            if unit_changed:
                user('systemctl', '--user', 'daemon-reload')
            if new_guard.encode() != snapshot[GUARD][0]:
                write_preserving(GUARD, new_guard.encode())
                changed.append(GUARD)
            write_preserving(agent_config_path, new_agent)
            changed.append(agent_config_path)
            write_preserving(overlay, new_overlay)
            changed.append(overlay)

            validator = (
                "import json,sys\n"
                f"sys.path.insert(0,{str(runtime['agent_backend'])!r})\n"
                "from lab.engine_agent import Controller\n"
                f"cfg=json.load(open({str(agent_config_path)!r}))\n"
                "c=Controller(cfg)\n"
                "p=c.peers['everflow']\n"
                "assert p.unit=='p100-lab-everflow.service'\n"
                "assert p.profile is None\n"
                "print('agent config ok')\n"
            )
            run(runtime['agent_python'], '-I', '-c', validator, timeout=60)
            run(*compose, 'config', '--quiet', timeout=60)

            agent_restarted = True
            run('systemctl', 'restart', 'p100-lab-engine-agent.service')
            eventually(lambda: run('systemctl', 'is-active', 'p100-lab-engine-agent.service').strip() == 'active'
                       and Path('/run/p100-lab-engine-agent/agent.sock').exists(), seconds=120)
            switched = True
            run(*compose, 'up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                '--wait', '--wait-timeout', '90', 'lab', timeout=150)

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
                assert added['configured_model'] == MODEL_LABEL
                assert added['state'] in ('active', 'inactive', 'failed', 'activating', 'deactivating', 'unavailable')
                if unit_state(UNIT_NAME).get('ActiveState') == 'active':
                    assert added['ready'] is True and added.get('model') == 'everflow-ace-step', added
                else:
                    assert added['state'] in ('inactive', 'failed') and added['ready'] is False
                assert container_api(container, '/api/engines')['controls_enabled'] == old_api['controls_enabled']
                index_now = urlopen('http://192.168.0.188:3000/', timeout=10).read().decode()
                assert f'/assets/{new_asset_name}' in index_now
                assert urlopen('http://192.168.0.188:3000/assets/' + new_asset_name, timeout=10).status == 200
                return rows
            eventually(check_dashboard, seconds=120)

            assert {unit: unit_state(unit) for unit in old_units} == old_units, 'Existing engine unit state/PID changed'
            new_gpu_pids = sorted(line.strip() for line in run('nvidia-smi', '--query-compute-apps=pid',
                                                               '--format=csv,noheader').splitlines() if line.strip())
            assert new_gpu_pids == old_gpu_pids, 'Running GPU processes changed'
            assert run('systemctl', 'is-active', 'p100-lab-engine-agent.service').strip() == 'active'

            write_preserving(LAB / 'DEPLOYED_REVISION', (revision + '\n').encode())
            state = 'running' if unit_state(UNIT_NAME).get('ActiveState') == 'active' else 'stopped'
            print(f'Installed {LABEL} as {ENGINE} ({UNIT_NAME}); service left {state}.', flush=True)
            print(f'Dashboard Engine services now shows {ENGINE}; no other engine or gateway route was changed.', flush=True)
            print(f'Backup: {backup}', flush=True)
        except BaseException as error:
            diagnostic = f'{type(error).__name__}: {error}\n'
            if isinstance(error, subprocess.CalledProcessError):
                diagnostic += (error.stdout or '') + '\n' + (error.stderr or '') + '\n'
            (backup / 'failure.txt').write_text(diagnostic)
            print('Installation failed; restoring previous configuration.', flush=True)
            try:
                for path in changed:
                    content, uid, gid, mode = snapshot[path]
                    write(path, content, uid, gid, mode)
                if unit_changed:
                    content, uid, gid, mode = snapshot[UNIT]
                    write(UNIT, content, uid, gid, mode)
                    user('systemctl', '--user', 'daemon-reload')
                if agent_restarted:
                    run('systemctl', 'restart', 'p100-lab-engine-agent.service')
                if switched:
                    run(*compose, 'up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                        '--wait', '--wait-timeout', '90', 'lab', timeout=150)
                print('Previous configuration restored; no inference engine was started or stopped.', flush=True)
                print(f'Diagnostics and backup: {release}', flush=True)
            except Exception as rollback_error:
                (backup / 'rollback-failure.txt').write_text(f'{type(rollback_error).__name__}: {rollback_error}\n')
                print(f'Rollback requires inspection. Backup: {release}', flush=True)
            raise
        finally:
            try:
                (backup / 'result.json').write_text(json.dumps({
                    'engine': ENGINE, 'label': LABEL, 'revision': revision, 'image': new_image,
                    'backup': str(backup)}, indent=2) + '\n')
            except OSError:
                pass


if __name__ == '__main__':
    main()
