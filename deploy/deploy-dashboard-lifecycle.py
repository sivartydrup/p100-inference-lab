#!/usr/bin/env python3
"""Deploy dashboard switching/loading display (root required for Docker)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

STAGE = Path('/home/trav/inference/dashboard-lifecycle-stage')
HOME = Path('/home/trav')
COMPOSE_DIR = HOME / 'p100-inference-lab'
ROUTES = HOME / '.config/p100-gateway/routes.json'
GATEWAY_UNIT = HOME / '.config/systemd/user/p100-inference-gateway.service'
MODEL_LIFECYCLE_STAGE = HOME / 'inference/model-autoload-stage/backend/lab/model_lifecycle.py'
TELEMETRY_DIR = Path('/var/lib/p100-inference-telemetry')
API_TOKEN_FILE = HOME / 'p100-inference-lab/secrets/api_token.txt'
DASHBOARD_URL = 'http://192.168.0.188:3000'
DASHBOARD_KEY = 'http://192.168.0.188:8090'
KNOWN_COMPOSE = [
    COMPOSE_DIR / 'compose.base.yaml',
    COMPOSE_DIR / 'compose.base.gpu.yaml',
    COMPOSE_DIR / 'compose.production.yaml',
    COMPOSE_DIR / 'compose.two-agent-0ce839176d.yaml',
    COMPOSE_DIR / 'compose.fan-controls.production.yaml',
]
STATUS_FILE = TELEMETRY_DIR / 'model-lifecycle.json'


def run(args, *, check=True, timeout=300, cwd=None, env=None):
    result = subprocess.run([str(arg) for arg in args], text=True, capture_output=True,
                            timeout=timeout, cwd=cwd, env=env, check=False)
    if check and result.returncode != 0:
        raise RuntimeError(f'{args!r} failed ({result.returncode}): {(result.stderr or result.stdout).strip()}')
    return result


def user_systemctl(*args, timeout=60):
    env = os.environ.copy()
    env['XDG_RUNTIME_DIR'] = '/run/user/1000'
    env['DBUS_SESSION_BUS_ADDRESS'] = 'unix:path=/run/user/1000/bus'
    return run(['/usr/sbin/runuser', '-u', 'trav', '--', '/usr/bin/env',
                'XDG_RUNTIME_DIR=/run/user/1000',
                'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus',
                '/usr/bin/systemctl', '--user', *args], timeout=timeout, env=env)


def write_preserving(path, data):
    info = path.stat()
    temporary = path.with_name('.' + path.name + '.dashboard-deploy')
    with temporary.open('wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.chown(temporary, info.st_uid, info.st_gid)
    os.chmod(temporary, info.st_mode & 0o7777)
    temporary.replace(path)


def http_json(url, token=None, timeout=5):
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    request = Request(url, headers=headers)
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def wait_dashboard(expect_lifecycle=True):
    deadline = time.monotonic() + 45
    last = None
    token = API_TOKEN_FILE.read_text().strip()
    while time.monotonic() < deadline:
        try:
            health = http_json(DASHBOARD_URL + '/healthz')
            if health.get('status') != 'ok':
                raise RuntimeError('healthz not ok')
            engines = http_json(DASHBOARD_URL + '/api/engines', token)
            if not isinstance(engines.get('items'), list):
                raise RuntimeError('invalid /api/engines response')
            if expect_lifecycle and 'lifecycle' not in engines:
                raise RuntimeError('dashboard response has no lifecycle field')
            with urlopen(DASHBOARD_URL + '/', timeout=5) as response:
                html = response.read().decode('utf-8', errors='replace')
            asset = re.search(r'/assets/[^"\']+\.js', html)
            if asset:
                with urlopen(DASHBOARD_URL + asset.group(0), timeout=5) as response:
                    if response.status != 200:
                        raise RuntimeError('asset request failed')
            return engines
        except Exception as error:
            last = error
            time.sleep(0.5)
    raise RuntimeError(f'dashboard did not become healthy: {last}')


def compose_command(files, project, service):
    command = ['docker', 'compose', '-p', project]
    for path in files:
        command += ['-f', str(path)]
    command += ['up', '-d', '--no-deps', service]
    return command


def main():
    if os.geteuid() != 0:
        sys.exit('Run with sudo python3.')
    if not (STAGE / 'backend/main.py').is_file() or not (STAGE / 'static/index.html').is_file():
        raise RuntimeError('Dashboard staging files are missing')

    ids = [line.strip() for line in run(['docker', 'ps', '--filter', 'publish=3000', '--format', '{{.ID}}']).stdout.splitlines() if line.strip()]
    if len(ids) != 1:
        raise RuntimeError(f'Expected one dashboard container on port 3000, found {ids}')
    container = ids[0]
    info = json.loads(run(['docker', 'inspect', container]).stdout)[0]
    labels = info.get('Config', {}).get('Labels') or {}
    image_id = info['Image']
    tags = json.loads(run(['docker', 'image', 'inspect', '--format', '{{json .RepoTags}}', image_id]).stdout.strip() or '[]') or []
    base_ref = tags[0] if tags else image_id
    config_label = labels.get('com.docker.compose.project.config_files')
    files = [Path(item.strip()) for item in config_label.split(',') if item.strip()] if config_label else [p for p in KNOWN_COMPOSE if p.exists()]
    if not files or not all(path.is_file() for path in files):
        raise RuntimeError(f'Compose files could not be resolved: {files}')
    project = labels.get('com.docker.compose.project') or 'p100-inference-lab'
    service = labels.get('com.docker.compose.service') or 'lab'
    workdir = labels.get('com.docker.compose.project.working_dir') or str(COMPOSE_DIR)

    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    release = Path(tempfile.mkdtemp(prefix='p100-lab-dashboard-', dir='/opt'))
    release.chmod(0o755)
    backup = release / 'backup'
    backup.mkdir(mode=0o700)
    (backup / 'container.json').write_text(json.dumps({
        'container': container, 'image_id': image_id, 'image_ref': base_ref,
        'compose_files': [str(p) for p in files], 'project': project, 'service': service,
        'working_dir': workdir,
    }, indent=2))
    saved_files = {}
    for path in files:
        saved_files[path] = path.read_bytes()
        (backup / path.name).write_bytes(saved_files[path])

    build = release / 'build'
    (build / 'lab').mkdir(parents=True)
    shutil.copyfile(STAGE / 'backend/main.py', build / 'lab/main.py')
    shutil.copytree(STAGE / 'static', build / 'static')
    (build / 'Dockerfile').write_text(
        f'FROM {base_ref}\n'
        'USER 0\n'
        'RUN rm -rf /app/static\n'
        'COPY lab/main.py /app/lab/main.py\n'
        'COPY static/ /app/static/\n'
        'RUN rm -rf /app/lab/__pycache__ && chmod -R a+rX /app\n'
        'USER 10001:10001\n'
    )
    new_tag = f'p100-inference-lab:dashboard-lifecycle-{stamp}'
    run(['docker', 'build', '--tag', new_tag, str(build)], timeout=300)
    run(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python', new_tag,
         '-c', 'from lab.main import read_lifecycle_snapshot; assert read_lifecycle_snapshot("/nonexistent") is None; print("image ok")'],
        timeout=60)

    changed = False
    try:
        image_pattern = re.compile(r'((?:"image"|image)\s*:\s*"?p100-inference-lab:)[A-Za-z0-9._-]+')
        suffix = new_tag.split(':', 1)[1]
        for path in files:
            text = saved_files[path].decode('utf-8')
            replacement = image_pattern.sub(lambda match: match.group(1) + suffix, text)
            if replacement != text:
                write_preserving(path, replacement.encode('utf-8'))
                changed = True
        if not changed:
            raise RuntimeError('No dashboard image references were found to update')
        run(compose_command(files, project, service), cwd=workdir, timeout=180)
        engines = wait_dashboard()
        print(f'dashboard image: {new_tag}', flush=True)
        print(f'dashboard backup: {backup}', flush=True)
        print(f'lifecycle in dashboard response: {"lifecycle" in engines}', flush=True)
    except BaseException:
        if changed:
            for path, data in saved_files.items():
                write_preserving(path, data)
            try:
                run(compose_command(files, project, service), cwd=workdir, timeout=180)
            except Exception as rollback_error:
                print(f'dashboard rollback failed: {rollback_error}', flush=True)
        raise

    # Apply the lifecycle status publication change to the running gateway.
    unit_text = GATEWAY_UNIT.read_text()
    match = re.search(r'ExecStart=.*\s(/[^\s]+)/gateway\.py\s', unit_text)
    if match is None:
        raise RuntimeError('Gateway ExecStart wrapper path was not found')
    gateway_release = Path(match.group(1))
    source_target = gateway_release / 'source/backend/lab/model_lifecycle.py'
    if source_target.is_file() and MODEL_LIFECYCLE_STAGE.is_file():
        write_preserving(source_target, MODEL_LIFECYCLE_STAGE.read_bytes())
    routes = json.loads(ROUTES.read_bytes())
    if routes.get('lifecycle', {}).get('status_file') != str(STATUS_FILE):
        backup_routes = backup / 'gateway-routes.json'
        backup_routes.write_bytes(ROUTES.read_bytes())
        routes.setdefault('lifecycle', {})['status_file'] = str(STATUS_FILE)
        write_preserving(ROUTES, (json.dumps(routes, indent=2) + '\n').encode())
    telemetry = json.loads((TELEMETRY_DIR / 'requests.json').read_text())
    if telemetry.get('active_count', 0) == 0:
        user_systemctl('restart', 'p100-inference-gateway.service', timeout=30)
        time.sleep(2)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if STATUS_FILE.is_file():
                break
            time.sleep(0.5)
        engines = wait_dashboard()
        print(f'gateway lifecycle status file: {STATUS_FILE.exists()}', flush=True)
    else:
        print('gateway restart skipped: active inference request present; status path will apply on next restart', flush=True)
    print('lifecycle snapshot:', json.dumps(engines.get('lifecycle'), sort_keys=True), flush=True)


if __name__ == '__main__':
    main()
