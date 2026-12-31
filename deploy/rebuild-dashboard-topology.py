#!/usr/bin/env python3
"""Rebuild the host dashboard image with the reviewed fan topology and recreate lab.

Builds a small overlay image from the running dashboard image, replacing only the
fan-control backend files and the freshly built frontend static bundle. Preserves
all existing compose overlays, secrets, mounts, engine configuration and data.

Run through sudo on the Ubuntu host after the broker topology has been applied
with apply-fan-topology.py and after reviewing the staged files.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.request import Request, urlopen

LAB = Path('/home/trav/p100-inference-lab')
TOKEN = LAB / 'secrets/api_token.txt'
BASE = 'http://192.168.0.188:3000'
LAB_SOURCES = ('fan_control.py', 'fans.py')


def run(args, *, cwd=None, timeout=300):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, capture_output=True,
                            text=True, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f'{args!r} failed ({result.returncode}): {(result.stderr or result.stdout).strip()}')
    return result.stdout.strip()


def http(url, token=None, timeout=5):
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    with urlopen(Request(url, headers=headers), timeout=timeout) as response:
        return response.read().decode('utf-8', errors='replace')


def wait_health():
    deadline = time.monotonic() + 60
    last = None
    while time.monotonic() < deadline:
        try:
            data = json.loads(http(BASE + '/healthz'))
            if data.get('status') == 'ok':
                return
            last = data
        except Exception as error:
            last = error
        time.sleep(1)
    raise RuntimeError(f'Dashboard did not become healthy: {last}')


def compose_files_for(container, overlay):
    info = json.loads(run(['docker', 'inspect', container]))[0]
    labels = info['Config']['Labels']
    files = [Path(name) for name in labels['com.docker.compose.project.config_files'].split(',')]
    if not all(path.is_file() for path in files):
        raise RuntimeError('Active compose files are missing')
    files = [path for path in files if path != overlay]
    files.append(overlay)
    return info, labels, files


def compose_command(project, files, *args):
    command = ['docker', 'compose', '-p', project]
    for path in files:
        command += ['-f', path]
    return [*command, *args]


def verify_live(expected_asset):
    token = TOKEN.read_text().strip()
    deadline = time.monotonic() + 30
    last = None
    while True:
        try:
            controls = json.loads(http(BASE + '/api/fan-controls', token))
            channels = controls.get('channels', {})
            if not controls.get('enabled') or not controls.get('available') or not {'fan1', 'fan2', 'fan3'} <= set(channels):
                raise RuntimeError('API did not expose the reviewed three fan control channels')
            system = json.loads(http(BASE + '/api/system', token))
            devices = system.get('fans', {}).get('devices', [])
            def find(controller, device, channel):
                return next((item for item in devices if item.get('controller') == controller and
                             item.get('device') == device and item.get('channel') == channel), None)
            cpu = find('it8792', 'it87.2656', 'fan1')
            if not cpu or cpu.get('role') != 'cpu' or 'pwm' in cpu or 'pwm_enable' in cpu:
                raise RuntimeError('Telemetry did not label IT8792 fan1 as the read-only CPU fan')
            for controller, device, channel in [
                ('it8620', 'it87.2624', 'fan2'),
                ('it8792', 'it87.2656', 'fan2'),
                ('it8792', 'it87.2656', 'fan3'),
            ]:
                item = find(controller, device, channel)
                if not item or 'pwm' not in item or 'pwm_enable' not in item:
                    raise RuntimeError(f'Telemetry did not expose pwm/pwm_enable for {controller} {channel}')
            old = find('it8620', 'it87.2624', 'fan1')
            if old and ('pwm' in old or 'pwm_enable' in old):
                raise RuntimeError('Telemetry still exposes controls for the unpopulated IT8620 fan1')
            break
        except Exception as error:
            last = error
            if time.monotonic() > deadline:
                raise RuntimeError(f'Dashboard live fan verification failed: {last}') from error
            time.sleep(1)
    html = http(BASE + '/')
    match = re.search(r'/assets/(index-[A-Za-z0-9_-]+\.js)', html)
    if not match or match.group(1) != expected_asset:
        raise RuntimeError('Dashboard is not serving the rebuilt JavaScript bundle')
    bundle = http(BASE + match.group(0))
    if not all(marker in bundle for marker in ('it87.2656', 'fan3', 'CPU fan')):
        raise RuntimeError('Served dashboard bundle lacks the reviewed fan topology UI')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--context', type=Path, default=Path(__file__).resolve().parents[1] / 'dashboard-build',
                        help='Directory containing lab/ and static/ staged dashboard files')
    args = parser.parse_args()
    if os.geteuid():
        raise SystemExit('Run through sudo to rebuild and recreate the host dashboard')
    if not args.context.is_dir():
        raise SystemExit(f'Staged dashboard context not found: {args.context}')

    context = args.context.resolve()
    for name in LAB_SOURCES:
        if not (context / 'lab' / name).is_file():
            raise SystemExit(f'Missing staged backend file: lab/{name}')
    index = (context / 'static/index.html').read_text()
    asset = re.search(r'/assets/(index-[A-Za-z0-9_-]+\.js)', index)
    if not asset or not (context / 'static/assets' / asset.group(1)).is_file():
        raise SystemExit('Staged static bundle is incomplete')
    asset_name = asset.group(1)
    digest_parts = [(context / 'lab' / name).read_bytes() for name in LAB_SOURCES]
    digest_parts.append(index.encode())
    digest_parts.append((context / 'static/assets' / asset_name).read_bytes())
    digest = hashlib.sha256(b''.join(digest_parts)).hexdigest()[:12]
    new_image = f'p100-inference-lab:fan-topology-{digest}'

    names = run(['docker', 'ps', '--filter', 'label=com.docker.compose.service=lab',
                 '--format', '{{.Names}}']).split()
    if len(names) != 1:
        raise RuntimeError(f'Expected one running lab container, found {names}')
    container = names[0]
    before = json.loads(run(['docker', 'inspect', container]))[0]
    old_image = before['Config']['Image']
    app_user = before['Config'].get('User') or '10001:10001'
    if app_user in ('0', 'root', '0:0'):
        raise RuntimeError('Refusing to build a dashboard image that runs as root')
    labels = before['Config']['Labels']
    project = labels['com.docker.compose.project']
    service = labels['com.docker.compose.service']
    overlay = LAB / f'compose.fan-topology-dashboard-{digest}.yaml'

    release = Path(tempfile.mkdtemp(prefix='p100-dashboard-topology-', dir='/opt'))
    release.chmod(0o755)
    build = release / 'build'
    (build / 'lab').mkdir(parents=True)
    shutil.copytree(context / 'static', build / 'static')
    for name in LAB_SOURCES:
        shutil.copy2(context / 'lab' / name, build / 'lab' / name)
        (build / 'lab' / name).chmod(0o644)
    for path in build.rglob('*'):
        path.chmod(0o755 if path.is_dir() else 0o644)
    dockerfile = (
        f'FROM {old_image}\n'
        'USER 0\n'
        'RUN rm -rf /app/static\n'
        'COPY lab/ /app/lab/\n'
        'COPY static/ /app/static/\n'
        'RUN chmod -R a+rX /app\n'
        f'USER {app_user}\n'
    )
    (build / 'Dockerfile').write_text(dockerfile)
    run(['docker', 'build', '-t', new_image, build], timeout=300)

    check = f'''from lab.fan_control import Change
from pathlib import Path
import re
import lab.fans
assert lab.fans.CPU_FAN == ('it8792', 'it87.2656', 'fan1')
assert lab.fans.CONTROLLED_FANS == {{('it8620', 'it87.2624', 'fan2'), ('it8792', 'it87.2656', 'fan2'), ('it8792', 'it87.2656', 'fan3')}}
for channel in ('fan1', 'fan2', 'fan3'):
    c = Change(channel=channel, mode='auto', version='a'*32+':0', confirmed=True)
    assert c.channel == channel
html = Path('/app/static/index.html').read_text()
m = re.search(r'/assets/(index-[A-Za-z0-9_-]+\\.js)', html)
assert m and m.group(1) == {asset_name!r}, html
js = (Path('/app/static/assets') / m.group(1)).read_text()
assert all(marker in js for marker in ('it87.2656', 'fan3', 'CPU fan'))
print('image validation passed')'''
    run(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python',
         new_image, '-c', check], timeout=60)

    overlay_text = json.dumps({
        'services': {service: {
            'image': new_image,
            'labels': {'p100.lab.fan-topology-dashboard': digest},
        }},
    }, indent=2) + '\n'
    original = overlay.read_bytes() if overlay.exists() else None
    info, labels, files = compose_files_for(container, overlay)
    try:
        overlay.write_text(overlay_text)
        overlay.chmod(0o644)
        run(compose_command(project, files, 'config', '--quiet'), cwd=LAB, timeout=60)
        run(compose_command(project, files, 'up', '-d', '--no-deps', '--force-recreate', service),
            cwd=LAB, timeout=180)
        wait_health()
        current = run(compose_command(project, files, 'ps', '-q', service), cwd=LAB, timeout=30).splitlines()
        if len(current) != 1:
            raise RuntimeError(f'Expected one recreated container, found {current}')
        after = json.loads(run(['docker', 'inspect', current[0]]))[0]
        if after['Config']['Image'] != new_image:
            raise RuntimeError('Recreated container does not use the rebuilt image')
        verify_live(asset_name)
    except BaseException:
        if original is None:
            overlay.unlink(missing_ok=True)
        else:
            overlay.write_bytes(original)
        try:
            old_files = [path for path in labels['com.docker.compose.project.config_files'].split(',')]
            run(compose_command(project, old_files, 'up', '-d', '--no-deps', '--force-recreate', service),
                cwd=LAB, timeout=180)
            wait_health()
        finally:
            raise
    print(f'Rebuilt and deployed dashboard image {new_image}; reviewed fan topology is live.')


if __name__ == '__main__':
    main()
