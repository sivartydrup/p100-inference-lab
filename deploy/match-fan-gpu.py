#!/usr/bin/env python3
"""Match the controlled fan channels to P100 GPUs by thermal response.

The operator runs this explicitly with sudo on the Ubuntu host after the
reviewed fan topology is installed. It never writes sysfs directly: fan modes
go through the existing root broker IPC, and the CPU fan is only read.

The lab's idle motherboard Auto curve runs the fans too fast to reach the test
temperature with the available CUDA power, so the default baseline is a low
reviewed Manual duty (PWM 65). --baseline-mode auto keeps the original all-Auto
variation for systems where that produces enough thermal contrast.

Procedure, repeated for every GPU:
  1. Put every controlled fan in the baseline state (Manual PWM 65 by default).
  2. Run a bounded CUDA workload on one GPU until it reaches the target
     temperature.
  3. Stop the workload and measure cooling for a fixed window with all fans
     in the baseline state, or with one fan at Full.
  4. Run every fan at Full and compare its cooling gain against the baseline.

The winning one-to-one assignment is written to a JSON report. With --apply
(the default) the mapping is also written into the installed curves.json and
the broker is restarted so Custom mode follows the correct GPU; otherwise the
fans are returned to Auto. The script aborts below the broker's 75 C cutoff and
tries to leave all controlled fans at Full after any failure.
"""
import argparse
import ctypes
import datetime
import itertools
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time

DEFAULT_SOCKET = '/run/p100-lab-fans/agent.sock'
DEFAULT_TOKEN = '/opt/p100-lab-fans-b0cd3d01c1/ipc-token'
DEFAULT_CURVES = '/opt/p100-lab-fans-curve-20261126/curves.json'
DEFAULT_INSTALL = '/opt/p100-lab-fans-curve-20261126'
DEFAULT_SERVICE = 'p100-lab-fans.service'
CPU_HWMON_ROOT = Path('/sys/devices/platform/it87.2656/hwmon')
REPORT_DIR = Path('/var/tmp')
REPORT_LATEST = REPORT_DIR / 'fan-gpu-match-latest.json'
CUDA_SOURCE = r'''
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <cuda_runtime.h>

__global__ void burn(const float4* __restrict__ in, float4* __restrict__ out,
                     size_t count, float seed, int loops) {
    size_t stride = (size_t)gridDim.x * blockDim.x;
    size_t index = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    float fa = seed + threadIdx.x * 1e-4f;
    float fb = seed * 0.5f + blockIdx.x * 1e-3f;
    double da = fa + 0.1;
    double db = fb + 0.2;
    float4 acc = make_float4(0.0f, 0.0f, 0.0f, 0.0f);
    const float fc = 1.000001f, fd = 0.999999f;
    const double dc = 1.000001, dd = 0.999999;
    for (int i = 0; i < loops; ++i) {
        if ((i & 15) == 0) {
            size_t pos = (index + (size_t)(i >> 4) * stride) % count;
            float4 value = in[pos];
            acc.x += value.x;
            acc.y += value.y;
            acc.z += value.z;
            acc.w += value.w;
        }
        fa = fmaf(fa, fc, fb);
        fb = fmaf(fb, fd, fa);
        da = fma(da, dc, db);
        db = fma(db, dd, da);
        fa = fmaf(fa, fd, 0.0001f);
        fb = fmaf(fb, fc, 0.0002f);
        da = fma(da, dd, 0.0001);
        db = fma(db, dc, 0.0002);
    }
    if (fa == 12345.678f || da == 12345.678) {
        out[index] = make_float4(acc.x + fa, acc.y + fb, acc.z + (float)da, acc.w + (float)db);
    }
}

static double seconds(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

int main(int argc, char** argv) {
    double limit = argc > 1 ? atof(argv[1]) : 60.0;
    size_t count = (size_t)8 * 1024 * 1024;
    float4* in = nullptr;
    float4* out = nullptr;
    if (cudaMalloc(&in, count * sizeof(float4)) != cudaSuccess ||
        cudaMalloc(&out, count * sizeof(float4)) != cudaSuccess) {
        printf("cudaMalloc failed\n");
        return 1;
    }
    cudaMemset(in, 1, count * sizeof(float4));
    double start = seconds();
    while (seconds() - start < limit) {
        burn<<<448, 256>>>(in, out, count, 0.1f, 10000);
        cudaError_t error = cudaGetLastError();
        if (error != cudaSuccess) {
            printf("kernel error: %s\n", cudaGetErrorString(error));
            return 2;
        }
    }
    cudaError_t error = cudaDeviceSynchronize();
    if (error != cudaSuccess) {
        printf("sync error: %s\n", cudaGetErrorString(error));
        return 3;
    }
    cudaFree(in);
    cudaFree(out);
    return 0;
}
'''


def log(message, **fields):
    row = {'time': time.time(), **fields}
    print(message + (' ' + json.dumps(row, sort_keys=True) if fields else ''), flush=True)


def gpu_rows():
    result = subprocess.run(
        ['/usr/bin/nvidia-smi', '--query-gpu=index,uuid,name,temperature.gpu,utilization.gpu,'
         'power.draw,compute_cap', '--format=csv,noheader,nounits'],
        capture_output=True, text=True, timeout=6, check=False,
        env={'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C'})
    if result.returncode:
        raise RuntimeError(f'nvidia-smi failed: {(result.stderr or result.stdout).strip()}')
    rows = []
    for line in result.stdout.splitlines():
        fields = [part.strip() for part in line.split(',')]
        if len(fields) != 7:
            raise RuntimeError(f'Unexpected nvidia-smi row: {line!r}')
        index, uuid, name, temperature, utilization, power, compute_cap = fields
        value = float(temperature)
        if not math.isfinite(value):
            raise RuntimeError(f'Invalid GPU temperature for {uuid}')
        rows.append({'index': int(index), 'uuid': uuid, 'name': name,
                     'temperature_c': value, 'utilization_percent': float(utilization),
                     'power_w': float(power), 'compute_cap': compute_cap})
    if not rows:
        raise RuntimeError('No GPUs reported')
    if len({row['uuid'] for row in rows}) != len(rows):
        raise RuntimeError('Duplicate GPU UUID')
    return rows


def gpu_by_uuid(rows, uuid):
    for row in rows:
        if row['uuid'] == uuid:
            return row
    raise RuntimeError(f'GPU disappeared: {uuid}')


def busy_compute_apps():
    result = subprocess.run(
        ['/usr/bin/nvidia-smi', '--query-compute-apps=pid,process_name,used_memory',
         '--format=csv,noheader,nounits'],
        capture_output=True, text=True, timeout=6, check=False,
        env={'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C'})
    if result.returncode:
        raise RuntimeError(f'nvidia-smi compute-apps query failed: {(result.stderr or result.stdout).strip()}')
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def check_no_compute_apps():
    apps = busy_compute_apps()
    if apps:
        raise RuntimeError('GPU compute processes are already running: ' + '; '.join(apps[:4]))


def cpu_fan_snapshot():
    controllers = sorted(CPU_HWMON_ROOT.glob('hwmon[0-9]*'))
    if len(controllers) != 1:
        return {'available': False, 'reason': f'expected one it87.2656 hwmon, found {len(controllers)}'}
    directory = controllers[0]
    result = {'available': True, 'path': str(directory)}
    for name in ('pwm1_enable', 'pwm1', 'fan1_input'):
        try:
            text = (directory / name).read_text(encoding='ascii').strip()
            result[name] = int(text)
        except (OSError, ValueError):
            result[name] = None
    return result


def read_curves(path):
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise RuntimeError('Curve file is not an object')
    return raw


def compile_burner(directory, compute_cap):
    source = directory / 'fan_gpu_burn.cu'
    binary = directory / 'fan_gpu_burn'
    source.write_text(CUDA_SOURCE)
    arch = 'sm_' + compute_cap.replace('.', '') if compute_cap and compute_cap[0].isdigit() else 'sm_60'
    nvcc = shutil.which('nvcc') or '/usr/local/cuda/bin/nvcc'
    if not Path(nvcc).is_file():
        raise RuntimeError('nvcc is required to build the bounded CUDA workload')
    result = subprocess.run(
        [nvcc, '-O3', '-arch=' + arch, '-Wno-deprecated-gpu-targets', str(source), '-o', str(binary)],
        capture_output=True, text=True, timeout=120, check=False)
    if result.returncode:
        raise RuntimeError(f'CUDA workload build failed: {(result.stderr or result.stdout).strip()[-500:]}')
    return binary


def child_setup():
    try:
        libc = ctypes.CDLL('libc.so.6', use_errno=True)
        libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG: stop load if this process dies.
    except Exception:
        pass


def start_burner(binary, gpu_uuid, max_seconds):
    environment = dict(os.environ)
    environment['CUDA_VISIBLE_DEVICES'] = gpu_uuid
    environment['CUDA_DEVICE_ORDER'] = 'PCI_BUS_ID'
    return subprocess.Popen([str(binary), str(max_seconds)], env=environment,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            preexec_fn=child_setup)


def stop_burner(process):
    if process is None:
        return
    try:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    finally:
        for stream in (process.stdout, process.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass


class Broker:
    def __init__(self, path, token):
        self.path, self.token = str(path), token

    def exchange(self, operation, change=None):
        body = {'token': self.token, 'operation': operation}
        if change is not None:
            body['change'] = change
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(6)
                connection.connect(self.path)
                connection.sendall(json.dumps(body).encode() + b'\n')
                with connection.makefile('rb') as stream:
                    raw = stream.readline(8193)
            if len(raw) > 8192 or not raw.endswith(b'\n'):
                raise ValueError('Invalid fan broker reply')
            reply = json.loads(raw)
        except (OSError, ValueError) as error:
            raise RuntimeError(f'Fan broker IPC failed: {error}') from None
        if reply.get('ok') is True and isinstance(reply.get('result'), dict):
            return reply['result']
        if reply.get('conflict') is True:
            raise _Conflict('Fan broker busy or state changed')
        raise RuntimeError('Fan broker refused the request')

    def status(self, attempts=40):
        last = None
        for _ in range(attempts):
            try:
                return self.exchange('status')
            except _Conflict as error:
                last = error
                time.sleep(0.15)
        raise RuntimeError(f'Fan broker status unavailable: {last}')

    def healthy_status(self):
        status = self.status()
        if not status.get('available') or status.get('safety_override'):
            raise RuntimeError('Fan broker is in safety override or unavailable')
        return status

    def set(self, channel, **fields):
        last = None
        for _ in range(40):
            status = self.healthy_status()
            change = {'channel': channel, 'version': status['version'], 'confirmed': True, **fields}
            try:
                result = self.exchange('set', change)
            except _Conflict as error:
                last = error
                time.sleep(0.2)
                continue
            return result
        raise RuntimeError(f'Fan change on {channel} did not apply: {last}')

    def all_auto(self, channels):
        status = self.healthy_status()
        for channel in channels:
            if status['channels'][channel]['mode'] != 2:
                status = self.set(channel, mode='auto')
        return status

    def set_baseline(self, channels, mode, pwm):
        status = self.healthy_status()
        for channel in channels:
            reading = status['channels'][channel]
            if mode == 'auto':
                if reading['mode'] != 2:
                    status = self.set(channel, mode='auto')
            else:
                if reading['mode'] != 1 or reading.get('custom'):
                    status = self.set(channel, mode='manual')
                    reading = status['channels'][channel]
                if reading['pwm'] != pwm:
                    status = self.set(channel, pwm=pwm)
        return status

    def safe_full(self, channels):
        for _ in range(30):
            try:
                status = self.status()
                for channel in channels:
                    if status['channels'].get(channel, {}).get('mode') != 0:
                        change = {'channel': channel, 'mode': 'full',
                                  'version': status['version'], 'confirmed': True}
                        status = self.exchange('set', change)
                return True
            except _Conflict:
                time.sleep(0.15)
            except Exception:
                time.sleep(0.15)
        return False


class _Conflict(RuntimeError):
    pass


def validate_curves(path, install, channels):
    install = str(Path(install).resolve())
    code = (
        'import sys\n'
        f'sys.path.insert(0, {install!r})\n'
        'from pathlib import Path\n'
        'from lab.fan_curve import load_curves\n'
        f'load_curves(Path({str(path)!r}), {tuple(channels)!r})\n'
    )
    result = subprocess.run(['/usr/bin/python3', '-I', '-c', code],
                            capture_output=True, text=True, timeout=20, check=False)
    if result.returncode:
        raise RuntimeError(f'Curve file validation failed: {(result.stderr or result.stdout).strip()[-400:]}')


def restart_service(service):
    subprocess.run(['/usr/bin/systemctl', 'restart', service], check=True, timeout=25)
    subprocess.run(['/usr/bin/systemctl', 'is-active', '--quiet', service], check=True, timeout=5)


def wait_custom(broker, channels, seconds=30):
    deadline = time.monotonic() + seconds
    last = None
    while time.monotonic() < deadline:
        try:
            status = broker.status()
            last = status
            rows = status.get('channels', {})
            if (status.get('available') and not status.get('safety_override') and
                    all(rows.get(ch, {}).get('custom') and rows[ch].get('mode') == 1 and
                        rows[ch].get('rpm', 0) > 0 for ch in channels)):
                return status
        except RuntimeError as error:
            last = str(error)
        time.sleep(1)
    raise RuntimeError(f'Broker did not confirm Custom mode on every channel: {last}')


def write_json_atomic(path, value, mode=0o644):
    path = Path(path)
    temporary = path.with_name('.' + path.name + '.' + secrets.token_hex(4))
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, sort_keys=True, default=str)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def apply_curves(curves_path, install, service, broker, channels, mapping):
    curves_path = Path(curves_path)
    original = curves_path.read_bytes()
    raw = json.loads(original)
    if set(raw) != set(channels):
        raise RuntimeError(f'Curve file channels {sorted(raw)} do not match broker channels {sorted(channels)}')
    before = {channel: raw[channel].get('gpu_uuid') for channel in channels}
    backup_dir = Path(tempfile.mkdtemp(prefix='p100-fan-map-', dir='/var/backups'))
    backup = backup_dir / 'curves.json'
    backup.write_bytes(original)
    os.chmod(backup, 0o600)
    info = curves_path.stat()
    for channel, gpu in mapping.items():
        raw[channel]['gpu_uuid'] = gpu
    candidate = curves_path.with_name('.curves.json.fan-map')
    try:
        with candidate.open('w', encoding='utf-8') as stream:
            json.dump(raw, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(candidate, info.st_uid, info.st_gid)
        os.chmod(candidate, stat.S_IMODE(info.st_mode))
        validate_curves(candidate, install, channels)
        os.replace(candidate, curves_path)
        restart_service(service)
        wait_custom(broker, channels)
        return {'backup': str(backup_dir), 'before': before, 'after': dict(mapping)}
    except Exception:
        candidate.unlink(missing_ok=True)
        temporary = curves_path.with_name('.curves.json.fan-map-restore')
        temporary.write_bytes(original)
        os.chown(temporary, info.st_uid, info.st_gid)
        os.chmod(temporary, stat.S_IMODE(info.st_mode))
        os.replace(temporary, curves_path)
        try:
            restart_service(service)
        except Exception:
            pass
        raise


def solve_assignment(channels, gpus, gains):
    if len(channels) != len(gpus):
        raise RuntimeError(f'Need one fan per GPU for matching: {len(channels)} fans, {len(gpus)} GPUs')
    if not channels:
        raise RuntimeError('No controlled fan channels')
    if len(channels) > 8:
        raise RuntimeError('Too many fans for exhaustive one-to-one matching')
    scored = []
    for permutation in itertools.permutations(range(len(gpus))):
        total = sum(gains[channel][gpus[index]] for channel, index in zip(channels, permutation))
        scored.append((total, permutation))
    scored.sort(key=lambda item: item[0], reverse=True)
    best_total, best = scored[0]
    second_total = scored[1][0] if len(scored) > 1 else None
    mapping = {channel: gpus[best[index]] for index, channel in enumerate(channels)}
    rows = {}
    for index, gpu in enumerate(gpus):
        assigned = [channel for channel, target in mapping.items() if target == gpu][0]
        alternatives = sorted(gains[channel][gpu] for channel in channels if channel != assigned)
        best_other = alternatives[-1] if alternatives else None
        rows[gpu] = {'assigned': assigned, 'assigned_gain_c': gains[assigned][gpu],
                     'best_other_gain_c': best_other,
                     'row_margin_c': None if best_other is None else gains[assigned][gpu] - best_other}
    return {
        'mapping': mapping,
        'best_total_gain_c': best_total,
        'second_total_gain_c': second_total,
        'assignment_margin_c': None if second_total is None else best_total - second_total,
        'rows': rows,
    }


def read_temp(rows, uuid, abort):
    reading = gpu_by_uuid(rows, uuid)
    value = reading['temperature_c']
    if not math.isfinite(value) or value >= abort:
        raise RuntimeError(f'GPU {uuid} reached safety cutoff at {value}C')
    return value


def measure_trial(broker, binary, gpu, fan, args, channels):
    broker.set_baseline(channels, args.baseline_mode, args.baseline_pwm)
    status = broker.healthy_status()
    if fan:
        reading = status['channels'][fan]
        if args.baseline_mode == 'auto':
            if reading['mode'] != 2:
                raise RuntimeError(f'{fan} did not return to Auto before trial')
        elif reading['mode'] != 1 or reading['pwm'] != args.baseline_pwm or reading.get('custom'):
            raise RuntimeError(f'{fan} did not return to the Manual baseline before trial')
    if any(status['channels'][channel]['rpm'] <= 0 for channel in channels):
        raise RuntimeError('A controlled fan has no positive RPM in the baseline state')
    # Let the target GPU cool to the same starting band before every trial.
    deadline = time.monotonic() + args.cool_timeout
    while True:
        rows = gpu_rows()
        for item in rows:
            read_temp(rows, item['uuid'], args.abort_c)
        temperature = gpu_by_uuid(rows, gpu)['temperature_c']
        if temperature <= args.cool_to_c:
            break
        if time.monotonic() > deadline:
            raise RuntimeError(f'GPU {gpu} did not cool to {args.cool_to_c}C before trial')
        time.sleep(0.5)

    check_no_compute_apps()
    status = broker.healthy_status()
    baseline_rpm = status['channels'][fan]['rpm'] if fan else None
    process = start_burner(binary, gpu, args.heat_timeout + 30)
    try:
        deadline = time.monotonic() + args.heat_timeout
        while True:
            rows = gpu_rows()
            for item in rows:
                read_temp(rows, item['uuid'], args.abort_c)
            if gpu_by_uuid(rows, gpu)['temperature_c'] >= args.target_c:
                break
            if process.poll() is not None:
                stderr = process.stderr.read().strip() if process.stderr else ''
                raise RuntimeError(f'CUDA workload exited early ({process.returncode}): {stderr[-200:]}')
            if time.monotonic() > deadline:
                raise RuntimeError(f'GPU {gpu} did not reach {args.target_c}C within {args.heat_timeout:g}s')
            status = broker.healthy_status()
            time.sleep(0.5)
    finally:
        stop_burner(process)

    rows = gpu_rows()
    for item in rows:
        read_temp(rows, item['uuid'], args.abort_c)
    start_c = gpu_by_uuid(rows, gpu)['temperature_c']
    if fan:
        broker.set(fan, mode='full')
        status = broker.healthy_status()
        if status['channels'][fan]['mode'] != 0:
            raise RuntimeError(f'{fan} did not enter Full mode for the trial')
    started = time.monotonic()
    samples = []
    full_rpm = None
    while True:
        elapsed = time.monotonic() - started
        rows = gpu_rows()
        for item in rows:
            read_temp(rows, item['uuid'], args.abort_c)
        temperature = gpu_by_uuid(rows, gpu)['temperature_c']
        samples.append([round(elapsed, 2), temperature])
        if fan and elapsed >= args.pulse_seconds - 1.5 and full_rpm is None:
            status = broker.healthy_status()
            full_rpm = status['channels'][fan]['rpm']
        if elapsed >= args.pulse_seconds:
            break
        time.sleep(min(0.5, max(0.05, args.pulse_seconds - elapsed)))
    status = broker.healthy_status()
    if fan:
        if full_rpm is None:
            full_rpm = status['channels'][fan]['rpm']
        broker.set_baseline([fan], args.baseline_mode, args.baseline_pwm)
    tail = [temperature for elapsed, temperature in samples if elapsed >= args.pulse_seconds - 4]
    if not tail:
        tail = [samples[-1][1]]
    end_c = sum(tail) / len(tail)
    return {
        'gpu': gpu, 'fan': fan or 'baseline', 'start_c': start_c, 'end_c': round(end_c, 3),
        'drop_c': round(start_c - end_c, 3), 'pulse_s': args.pulse_seconds,
        'fan_rpm_baseline': baseline_rpm, 'fan_rpm_full': full_rpm, 'samples': samples,
    }


def apply_from_report(args):
    if os.geteuid():
        raise SystemExit('Run with sudo: the broker IPC token and curve file are root-owned')
    report_path = args.apply_report.resolve()
    report = json.loads(report_path.read_text())
    if report.get('confident') is not True:
        raise SystemExit('Refusing to apply an unconfident matching report')
    mapping = (report.get('assignment') or {}).get('mapping')
    if not isinstance(mapping, dict) or not mapping:
        raise SystemExit('Report has no fan-to-GPU mapping')
    token = args.token_file.read_text().strip()
    if not 32 <= len(token) <= 128:
        raise SystemExit('Invalid firmware IPC token file')
    broker = Broker(args.socket, token)
    status = broker.healthy_status()
    channels = list(status['channels'])
    curves = read_curves(args.curves)
    if set(mapping) != set(channels) or set(curves) != set(channels):
        raise SystemExit(f'Mapping channels {sorted(mapping)} do not match broker/curves channels {sorted(channels)}')
    gpu_uuids = {row['uuid'] for row in gpu_rows()}
    if set(mapping.values()) != gpu_uuids:
        raise SystemExit('Report mapping GPUs do not match the current GPU inventory')
    cpu_before = cpu_fan_snapshot()
    applied = apply_curves(args.curves, args.install, args.service, broker, channels, mapping)
    cpu_after = cpu_fan_snapshot()
    if (cpu_before.get('available') and cpu_after.get('available') and
            cpu_before.get('pwm1_enable') != cpu_after.get('pwm1_enable')):
        raise SystemExit('CPU fan enable mode changed while applying the report')
    report.update({'applied': True, 'applied_from_report': str(report_path),
                   'curves_after': applied['after'], 'curves_backup': applied['backup'],
                   'cpu_fan_before': cpu_before, 'cpu_fan_after': cpu_after,
                   'finished_at': datetime.datetime.now(datetime.timezone.utc).isoformat()})
    write_json_atomic(report_path, report)
    if report_path != REPORT_LATEST:
        write_json_atomic(REPORT_LATEST, report)
    print('Applied mapping from report:')
    for channel in channels:
        print(f'  {channel} -> {mapping[channel]}')
    print(f'Curves backup: {applied["backup"]}')
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--socket', type=Path, default=Path(DEFAULT_SOCKET))
    parser.add_argument('--token-file', type=Path, default=Path(DEFAULT_TOKEN))
    parser.add_argument('--curves', type=Path, default=Path(DEFAULT_CURVES))
    parser.add_argument('--install', type=Path, default=Path(DEFAULT_INSTALL))
    parser.add_argument('--service', default=DEFAULT_SERVICE)
    parser.add_argument('--baseline-mode', choices=('manual', 'auto'), default='manual',
                        help='Low-noise baseline between trials: Manual PWM (default) or Auto')
    parser.add_argument('--baseline-pwm', type=int, default=65,
                        help='Manual baseline duty from 1 to 254 (default 65)')
    parser.add_argument('--target-c', type=float, default=55.0)
    parser.add_argument('--abort-c', type=float, default=68.0)
    parser.add_argument('--cool-to-c', type=float, default=49.0)
    parser.add_argument('--pulse-seconds', type=float, default=20.0)
    parser.add_argument('--heat-timeout', type=float, default=150.0)
    parser.add_argument('--cool-timeout', type=float, default=180.0)
    parser.add_argument('--start-max-c', type=float, default=45.0)
    parser.add_argument('--idle-wait', type=float, default=90.0)
    parser.add_argument('--min-gain-c', type=float, default=0.8)
    parser.add_argument('--min-margin-c', type=float, default=0.5)
    parser.add_argument('--no-baseline', action='store_true')
    parser.add_argument('--probe-auto', action='store_true',
                        help='Set all controlled fans to Auto, print RPM/status and exit without heating')
    parser.add_argument('--no-apply', dest='apply', action='store_false',
                        help='Only report the mapping; leave fans in Auto and do not edit curves.json')
    parser.add_argument('--apply-report', type=Path,
                        help='Apply the confident mapping from an earlier JSON report without re-running the thermal trials')
    parser.set_defaults(apply=True)
    args = parser.parse_args()
    if args.target_c >= args.abort_c or args.cool_to_c >= args.target_c:
        parser.error('temperature order must be cool-to < target < abort')
    if args.abort_c >= 75:
        parser.error('abort temperature must stay below the broker 75C cutoff')
    if not 1 <= args.baseline_pwm <= 254:
        parser.error('baseline PWM must be between 1 and 254')
    if os.geteuid():
        raise SystemExit('Run with sudo: the broker IPC token and curve file are root-owned')
    if args.apply_report is not None:
        return apply_from_report(args)

    started_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    if args.probe_auto:
        token = args.token_file.read_text().strip()
        broker = Broker(args.socket, token)
        initial = broker.healthy_status()
        channels = list(initial['channels'])
        broker.all_auto(channels)
        time.sleep(3)
        status = broker.healthy_status()
        probe = {'timestamp': started_at, 'channels': status['channels'], 'gpus': gpu_rows()}
        write_json_atomic(REPORT_DIR / 'fan-gpu-match-auto-latest.json', probe)
        print(json.dumps(probe, indent=2, sort_keys=True, default=str))
        return 0
    report = {'started_at': started_at, 'host': socket.gethostname(), 'args': vars(args),
              'baseline_mode': args.baseline_mode, 'baseline_pwm': args.baseline_pwm,
              'complete': False, 'applied': False}
    broker = None
    binary = None
    workdir = None
    channels = []
    gpus = []
    failed = False
    applied = False
    try:
        token = args.token_file.read_text().strip()
        if not 32 <= len(token) <= 128:
            raise RuntimeError('Invalid firmware IPC token file')
        broker = Broker(args.socket, token)
        initial = broker.healthy_status()
        channels = list(initial['channels'])
        if not channels:
            raise RuntimeError('Broker exposes no controlled channels')
        for channel in channels:
            if initial['channels'][channel]['rpm'] <= 0:
                raise RuntimeError(f'{channel} has no positive RPM; fix wiring or broker state before matching')
        gpus = [row['uuid'] for row in gpu_rows()]
        if len(channels) != len(gpus):
            raise RuntimeError(f'Expected one fan per GPU, found {len(channels)} fans and {len(gpus)} GPUs')
        curves = read_curves(args.curves)
        if set(curves) != set(channels):
            raise RuntimeError(f'Curve channels {sorted(curves)} do not match broker channels {sorted(channels)}')
        report['fans'] = {channel: {
            'controller': initial['channels'][channel].get('controller'),
            'device': initial['channels'][channel].get('device'),
            'hardware_channel': initial['channels'][channel].get('hardware_channel'),
        } for channel in channels}
        report['curves_before'] = {channel: curves[channel].get('gpu_uuid') for channel in channels}
        report['gpus_before'] = gpu_rows()
        report['cpu_fan_before'] = cpu_fan_snapshot()
        log('Starting fan/GPU matching', channels=channels, gpus=gpus,
            baseline_mode=args.baseline_mode, baseline_pwm=args.baseline_pwm,
            target_c=args.target_c, abort_c=args.abort_c)

        broker.set_baseline(channels, args.baseline_mode, args.baseline_pwm)
        time.sleep(3)
        report['baseline_status_before'] = broker.healthy_status()['channels']
        log('Baseline fan readings', mode=args.baseline_mode, pwm=args.baseline_pwm,
            channels={channel: report['baseline_status_before'][channel]['rpm'] for channel in channels})
        deadline = time.monotonic() + args.idle_wait
        while True:
            rows = gpu_rows()
            if max(row['temperature_c'] for row in rows) <= args.start_max_c:
                break
            if time.monotonic() > deadline:
                raise RuntimeError(f'GPUs did not cool below {args.start_max_c}C before matching')
            time.sleep(1)
        check_no_compute_apps()

        workdir = Path(tempfile.mkdtemp(prefix='fan-gpu-match-', dir='/var/tmp'))
        os.chmod(workdir, 0o700)
        binary = compile_burner(workdir, rows[0].get('compute_cap'))
        log('Compiled bounded CUDA workload', binary=str(binary))

        trials = []
        baseline = {gpu: None for gpu in gpus}
        drops = {channel: {gpu: None for gpu in gpus} for channel in channels}
        baseline_label = 'Auto' if args.baseline_mode == 'auto' else f'Manual PWM {args.baseline_pwm}'
        for gpu_index, gpu in enumerate(gpus):
            row = gpu_by_uuid(rows, gpu)
            log('Testing GPU', index=gpu_index, uuid=gpu, name=row['name'])
            if not args.no_baseline:
                log(f'  baseline (all fans {baseline_label})', gpu=gpu)
                trial = measure_trial(broker, binary, gpu, None, args, channels)
                trial['kind'] = 'baseline'
                trials.append(trial)
                baseline[gpu] = trial['drop_c']
                log('  baseline measured', gpu=gpu, drop_c=trial['drop_c'], start_c=trial['start_c'], end_c=trial['end_c'])
            order = channels[gpu_index % len(channels):] + channels[:gpu_index % len(channels)]
            for channel in order:
                log('  fan trial', gpu=gpu, fan=channel)
                trial = measure_trial(broker, binary, gpu, channel, args, channels)
                trial['kind'] = 'fan'
                trials.append(trial)
                drops[channel][gpu] = trial['drop_c']
                log('  fan measured', gpu=gpu, fan=channel, drop_c=trial['drop_c'],
                    start_c=trial['start_c'], end_c=trial['end_c'],
                    rpm_baseline=trial['fan_rpm_baseline'], rpm_full=trial['fan_rpm_full'])
        report['trials'] = trials
        if not args.no_baseline and any(baseline[gpu] is None for gpu in gpus):
            raise RuntimeError('Missing baseline measurement')
        if args.no_baseline:
            # No direct passive baseline: subtract the lowest fan drop per GPU so
            # at least one assignment remains distinguishable from noise.
            baseline = {gpu: min(drops[channel][gpu] for channel in channels) for gpu in gpus}
        gains = {channel: {gpu: round(drops[channel][gpu] - baseline[gpu], 3) for gpu in gpus}
                 for channel in channels}
        result = solve_assignment(channels, gpus, gains)
        report['baseline_drop_c'] = baseline
        report['fan_drop_c'] = drops
        report['gains_c'] = gains
        report['assignment'] = result
        assigned_gains = [result['rows'][gpu]['assigned_gain_c'] for gpu in gpus]
        margins = [result['rows'][gpu]['row_margin_c'] for gpu in gpus]
        confident = (min(assigned_gains) >= args.min_gain_c and
                     all(margin is None or margin >= args.min_margin_c for margin in margins) and
                     (result['assignment_margin_c'] is None or result['assignment_margin_c'] > 0))
        report['confident'] = confident
        log('Calculated assignment', mapping=result['mapping'], gains=gains,
            margins={gpu: result['rows'][gpu]['row_margin_c'] for gpu in gpus}, confident=confident)
        if args.apply and confident:
            log('Applying curve mapping')
            applied_report = apply_curves(args.curves, args.install, args.service,
                                          broker, channels, result['mapping'])
            report['curves_after'] = applied_report['after']
            report['curves_backup'] = applied_report['backup']
            report['applied'] = True
            applied = True
            report['cpu_fan_after'] = cpu_fan_snapshot()
            if (report['cpu_fan_before'].get('available') and report['cpu_fan_after'].get('available') and
                    report['cpu_fan_before'].get('pwm1_enable') != report['cpu_fan_after'].get('pwm1_enable')):
                raise RuntimeError('CPU fan enable mode changed during matching')
        elif args.apply:
            log('Mapping not confident enough to apply; leaving curves.json unchanged')
        else:
            log('Mapping complete; --no-apply requested, curves.json unchanged')
        report['complete'] = True
    except BaseException as error:
        failed = True
        report['error'] = f'{type(error).__name__}: {error}'
        if isinstance(error, KeyboardInterrupt):
            print('Interrupted; stopping load and restoring a safe fan state.', file=sys.stderr)
        else:
            print(f'ERROR: {error}', file=sys.stderr)
    finally:
        if broker is not None and channels:
            try:
                if failed:
                    if not broker.safe_full(channels):
                        report['cleanup_error'] = 'Could not confirm Full mode on all controlled fans'
                elif not applied:
                    broker.all_auto(channels)
            except Exception as cleanup_error:
                report['cleanup_error'] = str(cleanup_error) + '; trying Full'
                try:
                    broker.safe_full(channels)
                except Exception:
                    pass
        if workdir is not None:
            shutil.rmtree(workdir, ignore_errors=True)
        report['finished_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        report_path = REPORT_DIR / f'fan-gpu-match-{stamp}.json'
        try:
            write_json_atomic(report_path, report)
            write_json_atomic(REPORT_LATEST, report)
            print(f'Report: {report_path}', flush=True)
        except OSError as error:
            print(f'Could not write report: {error}', file=sys.stderr)
    if failed:
        return 1
    assignment = report['assignment']
    print('Fan -> GPU mapping:')
    for channel in channels:
        gpu = assignment['mapping'][channel]
        rows = report['gains_c'][channel]
        hw = report['fans'][channel]
        print(f"  {channel} ({hw.get('controller')} {hw.get('device')} {hw.get('hardware_channel')}) -> {gpu}"
              f"  gains={rows}")
    if report.get('applied'):
        print(f"Curves updated; backup: {report.get('curves_backup')}")
    elif report.get('confident') is False:
        print('Confidence thresholds were not met; curves.json was not changed.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
