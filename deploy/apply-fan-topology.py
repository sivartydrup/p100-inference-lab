#!/usr/bin/env python3
"""Install the reviewed fan topology and matching tool on the Ubuntu host.

The current PWM wiring exposes three GPU fans on IT8620 it87.2624 fan2 and
IT8792 it87.2656 fan2/fan3. The IT8792 fan1 CPU fan stays read-only and is
labelled CPU by telemetry; the unpopulated IT8620 fan1 is no longer controlled.

Installs only the reviewed broker code, curve file and match tool under
/opt/p100-lab-fans-curve-20261126, then restarts the existing fan service and
verifies Custom mode, mounts and the untouched CPU fan. Run through sudo after
reviewing the staged files.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.request import Request, urlopen

INSTALL = Path('/opt/p100-lab-fans-curve-20261126')
DROPIN = Path('/etc/systemd/system/p100-lab-fans.service.d/50-custom-curves.conf')
UNIT = Path('/etc/systemd/system/p100-lab-fans.service')
SERVICE = 'p100-lab-fans.service'
VIEWER = Path('/home/trav/p100-inference-lab/secrets/api_token.txt')
URL = 'http://192.168.0.188:3000/api/fan-controls'
CHANNELS = ('fan1', 'fan2', 'fan3')
EXPECTED_SPECS = {
    'fan1': ('it87.2656', 'it8792', 'fan3'),
    'fan2': ('it87.2624', 'it8620', 'fan2'),
    'fan3': ('it87.2656', 'it8792', 'fan2'),
}
GPUS = {
    'GPU-72a2ed21-0710-1c2a-380c-1e95908cbbb1',
    'GPU-78f1deb3-caee-af0c-cd4a-b2f986801bac',
    'GPU-437a35e2-5f03-3599-9e38-e131b8ba11ad',
}
DEVICES = ('/sys/devices/platform/it87.2624', '/sys/devices/platform/it87.2656')
CPU_HWMON_ROOT = Path('/sys/devices/platform/it87.2656/hwmon')


def run(args, *, timeout=30):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f'{args!r} failed ({result.returncode}): {(result.stderr or result.stdout).strip()}')
    return result.stdout.strip()


def write_file(path, data, mode=0o644):
    temporary = path.with_name('.' + path.name + '.fan-topology')
    with temporary.open('wb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.chown(temporary, 0, 0)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def current_gpu_temperatures():
    output = run(['/usr/bin/nvidia-smi', '--query-gpu=uuid,name,temperature.gpu',
                  '--format=csv,noheader,nounits'], timeout=5)
    rows = [line.split(',') for line in output.splitlines()]
    if len(rows) != 3 or any(len(row) != 3 for row in rows):
        raise RuntimeError('Expected three P100 GPUs before applying the fan topology')
    uuids = {row[0].strip() for row in rows}
    if uuids != GPUS:
        raise RuntimeError(f'GPU UUIDs changed: {sorted(uuids)}')
    temperatures = []
    for uuid, name, temperature in rows:
        if name.strip() != 'Tesla P100-PCIE-16GB':
            raise RuntimeError(f'Unexpected GPU model for {uuid.strip()}: {name.strip()}')
        value = float(temperature)
        if not 0 <= value < 70:
            raise RuntimeError(f'GPU {uuid.strip()} is at {value}C; apply only below 70C')
        temperatures.append(value)
    return temperatures


def cpu_snapshot():
    controllers = sorted(CPU_HWMON_ROOT.glob('hwmon[0-9]*'))
    if len(controllers) != 1:
        raise RuntimeError('Expected one IT8792 hwmon directory for the CPU fan check')
    directory = controllers[0]
    result = {}
    for name in ('pwm1_enable', 'pwm1', 'fan1_input'):
        text = (directory / name).read_text(encoding='ascii').strip()
        if not text.isdigit():
            raise RuntimeError(f'Invalid CPU fan reading {name}')
        result[name] = int(text)
    return result


def expected_dropin(text):
    starts = [line for line in text.splitlines() if line.startswith('ExecStart=') and '--curve-file' in line]
    if len(starts) != 1 or '--token-file' not in starts[0]:
        raise RuntimeError('Deploy first installed the reviewed custom-curve drop-in')
    return text


def check_mounts():
    pid = run(['/usr/bin/systemctl', 'show', SERVICE, '-p', 'MainPID', '--value'])
    if not pid.isdigit() or int(pid) <= 0:
        raise RuntimeError('Fan broker has no running main process')
    mountinfo = Path(f'/proc/{pid}/mountinfo').read_text().splitlines()
    mounts = {}
    for line in mountinfo:
        fields = line.split()
        mounts.setdefault(fields[4], []).append(fields[5].split(','))
    for device in DEVICES:
        if not any('rw' in options for options in mounts.get(device, [])):
            raise RuntimeError(f'{device} is not writable in the broker mount namespace')
    if not any('ro' in options for options in mounts.get('/sys', [])):
        raise RuntimeError('/sys is not read-only in the broker mount namespace')


def check_dashboard():
    authorization = 'Bearer ' + VIEWER.read_text().strip()
    request = Request(URL, headers={'Authorization': authorization})
    last = None
    for _ in range(45):
        try:
            with urlopen(request, timeout=3) as response:
                status = json.load(response)
            last = status
            fans = status.get('channels', {})
            specs_ok = all(
                fans.get(channel, {}).get('controller') == EXPECTED_SPECS[channel][1] and
                fans.get(channel, {}).get('device') == EXPECTED_SPECS[channel][0] and
                fans.get(channel, {}).get('hardware_channel') == EXPECTED_SPECS[channel][2]
                for channel in CHANNELS
            )
            if (status.get('available') and not status.get('safety_override') and specs_ok and all(
                fans.get(channel, {}).get('custom') and fans[channel].get('mode') == 1 and
                fans[channel].get('rpm', 0) > 0
                for channel in CHANNELS
            )):
                return status
        except OSError as error:
            last = str(error)
        time.sleep(1)
    raise RuntimeError(f'The dashboard did not confirm the new topology in Custom mode: {last}')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--source', type=Path, default=Path(__file__).resolve().parents[1],
                        help='Repository or stage root containing backend/lab, outputs and deploy')
    args = parser.parse_args()
    if os.geteuid():
        raise SystemExit('Run through sudo to update the host fan broker')
    source = args.source.resolve()
    fan_agent = (source / 'backend/lab/fan_agent.py').read_bytes()
    fan_curve = (source / 'backend/lab/fan_curve.py').read_bytes()
    curves = (source / 'outputs/scream-p100/fan-curve-2026-11-26/curves.json').read_bytes()
    match_tool = (source / 'deploy/match-fan-gpu.py').read_bytes()
    for name, data in [('fan_agent.py', fan_agent), ('fan_curve.py', fan_curve),
                       ('match-fan-gpu.py', match_tool)]:
        compile(data, name, 'exec')
    entries = json.loads(curves)
    if set(entries) != set(CHANNELS):
        raise RuntimeError('Curve configuration must define fan1, fan2 and fan3')
    if {entry.get('gpu_uuid') for entry in entries.values()} != GPUS or len(entries) != len(GPUS):
        raise RuntimeError('Curve configuration must map each fan to a distinct current P100 UUID')
    if not DROPIN.is_file():
        raise RuntimeError('Expected the existing custom-curve drop-in')
    expected_dropin(DROPIN.read_text())
    temperatures = current_gpu_temperatures()
    cpu_before = cpu_snapshot()
    if cpu_before['pwm1_enable'] != 2:
        raise RuntimeError('The IT8792 fan1 CPU fan is not in automatic mode; review before changing the broker')
    print('GPU temperatures before change:', temperatures)
    print('CPU fan before change:', cpu_before)

    payload = {
        INSTALL / 'lab/fan_agent.py': (fan_agent, 0o644),
        INSTALL / 'lab/fan_curve.py': (fan_curve, 0o644),
        INSTALL / 'curves.json': (curves, 0o644),
        INSTALL / 'match-fan-gpu.py': (match_tool, 0o644),
    }
    backup = Path(tempfile.mkdtemp(prefix='p100-fan-topology-', dir='/var/backups'))
    originals = {}
    for path in payload:
        if path.exists():
            info = path.stat()
            originals[path] = (path.read_bytes(), info.st_mode & 0o7777, info.st_uid, info.st_gid)
    (backup / 'manifest.json').write_text(json.dumps({
        'files': {str(path): {'mode': mode, 'uid': uid, 'gid': gid}
                  for path, (_, mode, uid, gid) in originals.items()},
        'gpu_temperatures_c': temperatures,
        'cpu_fan_before': cpu_before,
    }, indent=2) + '\n')
    for path, (data, _, _, _) in originals.items():
        (backup / path.name).write_bytes(data)

    try:
        for path, (data, mode) in payload.items():
            write_file(path, data, mode)
        check_code = (
            'import sys\n'
            f'sys.path.insert(0, {str(INSTALL)!r})\n'
            'from lab.fan_agent import CHANNELS, CHANNEL_SPECS\n'
            f'expected = {EXPECTED_SPECS!r}\n'
            'assert tuple(CHANNELS) == ("fan1", "fan2", "fan3"), CHANNELS\n'
            'assert CHANNEL_SPECS == expected, CHANNEL_SPECS\n'
            'from pathlib import Path\n'
            'from lab.fan_curve import load_curves\n'
            f'load_curves(Path({str(INSTALL / "curves.json")!r}), CHANNELS)\n'
        )
        run(['/usr/bin/python3', '-I', '-c', check_code])
        run(['/usr/bin/systemctl', 'restart', SERVICE], timeout=25)
        run(['/usr/bin/systemctl', 'is-active', '--quiet', SERVICE], timeout=5)
        check_mounts()
        status = check_dashboard()
        cpu_after = cpu_snapshot()
        if cpu_after['pwm1_enable'] != cpu_before['pwm1_enable']:
            raise RuntimeError('CPU fan enable mode changed after broker restart')
        print('CPU fan after change:', cpu_after)
        print('Controlled channels:', json.dumps(status['channels'], sort_keys=True))
    except BaseException:
        for path, (data, mode, uid, gid) in originals.items():
            temporary = path.with_name('.' + path.name + '.fan-topology-restore')
            temporary.write_bytes(data)
            os.chown(temporary, uid, gid)
            os.chmod(temporary, mode)
            os.replace(temporary, path)
        for path in payload:
            if path not in originals:
                path.unlink(missing_ok=True)
        run(['/usr/bin/systemctl', 'daemon-reload'])
        run(['/usr/bin/systemctl', 'restart', SERVICE], timeout=25)
        raise
    print('Installed fan topology: fan1=IT8792 fan3, fan2=IT8620 fan2, fan3=IT8792 fan2. '
          'IT8792 fan1 (CPU) and IT8620 fan1 remain unmanaged.')
    print(f'Run the matching tool with: sudo /usr/bin/python3 {INSTALL / "match-fan-gpu.py"}')


if __name__ == '__main__':
    main()
