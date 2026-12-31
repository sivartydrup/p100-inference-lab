"""Optional root broker for the reviewed IT8620/IT8792 fan channels on the X99 board.

No engine actions, shell, driver loading or writable paths from requests.
IT8620 fan2 and IT8792 fan2/fan3 are the GPU cooling channels; the CPU fan on
IT8792 fan1 and the unpopulated IT8620 fan1 are not in the allowlist.
"""
import argparse
from contextlib import contextmanager
import errno
import hmac
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import stat
import subprocess
import threading
import time
import uuid

from .fan_curve import load_curves

if os.name == 'posix':
    import fcntl

DEVICE = Path('/sys/devices/platform/it87.2624')
MODES = {'full': 0, 'manual': 1, 'auto': 2}
# channel -> (device, controller, hardware channel)
# fan1 is the GPU fan currently wired to IT8792 fan3. The former IT8620 fan1
# header is unpopulated; IT8792 fan1 remains the read-only CPU fan.
CHANNEL_SPECS = {
    'fan1': ('it87.2656', 'it8792', 'fan3'),
    'fan2': ('it87.2624', 'it8620', 'fan2'),
    'fan3': ('it87.2656', 'it8792', 'fan2'),
}
CHANNELS = tuple(CHANNEL_SPECS)
CONTROLLERS = (('it87.2624', 'it8620'), ('it87.2656', 'it8792'))
RECOVERY_C = 71
RECOVERY_SAMPLES = 3


class Conflict(ValueError):
    pass


class Hardware:
    def __init__(self, device=DEVICE, dmi=Path('/sys/class/dmi/id')):
        self.device, self.dmi = device, dmi
        self.devices = {name: device.with_name(name) for name, _ in CONTROLLERS}

    def directory(self, device_name):
        if ((self.dmi / 'board_name').read_text().strip() != 'X99-SLI-CF' or
                (self.dmi / 'board_vendor').read_text().strip() != 'Gigabyte Technology Co., Ltd.'):
            raise ValueError('Unapproved motherboard')
        controller = dict(CONTROLLERS)[device_name]
        device = self.devices[device_name]
        entries = list((device / 'hwmon').glob('hwmon[0-9]*'))
        if len(entries) != 1:
            raise ValueError(f'Expected one {controller} monitor')
        directory = entries[0].resolve(strict=True)
        if directory.parent != device.resolve(strict=True) / 'hwmon' or (directory / 'name').read_text().strip() != controller:
            raise ValueError('Controller identity changed')
        return directory

    def path(self, channel, attribute):
        if channel not in CHANNEL_SPECS or attribute not in ('enable', 'duty', 'rpm'):
            raise ValueError('Unapproved fan attribute')
        device_name, _, hardware_channel = CHANNEL_SPECS[channel]
        number = hardware_channel[-1]
        name = {'enable': f'pwm{number}_enable', 'duty': f'pwm{number}', 'rpm': f'fan{number}_input'}[attribute]
        return self.directory(device_name) / name

    def read(self, channel, attribute):
        path = self.path(channel, attribute)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'r', encoding='ascii') as stream:
            value = stream.read(16).strip()
        if not re.fullmatch(r'[0-9]+', value):
            raise ValueError('Invalid fan reading')
        result = int(value)
        maximum = {'enable': 2, 'duty': 255, 'rpm': 1_000_000}[attribute]
        if not 0 <= result <= maximum:
            raise ValueError('Fan reading out of range')
        return result

    def write(self, channel, attribute, value):
        if attribute not in ('enable', 'duty') or type(value) is not int or not 0 <= value <= (2 if attribute == 'enable' else 255):
            raise ValueError('Unapproved fan write')
        fd = os.open(self.path(channel, attribute), os.O_WRONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            stream.write(str(value) + '\n')

    def snapshot(self):
        return {channel: {'mode': self.read(channel, 'enable'), 'pwm': self.read(channel, 'duty'),
                          'rpm': self.read(channel, 'rpm')} for channel in CHANNELS}

    def full(self):
        errors = []
        for channel in CHANNELS:
            try:
                if self.read(channel, 'enable') != 0:
                    self.write(channel, 'enable', 0)
                if self.read(channel, 'enable') != 0:
                    raise ValueError('Full-speed verification failed')
            except (OSError, ValueError): errors.append(channel)
        if errors:
            raise RuntimeError('Cannot confirm full-speed fallback')


def gpu_temperatures(identities=None):
    fields = 'uuid,name,temperature.gpu' if identities is not None else 'name,temperature.gpu'
    result = subprocess.run(['/usr/bin/nvidia-smi', '--query-gpu=' + fields,
                             '--format=csv,noheader,nounits'], capture_output=True, text=True, timeout=3,
                            env={'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C'})
    if result.returncode or len(result.stdout) > 1024:
        raise ValueError('GPU monitoring unavailable')
    rows = [line.split(',') for line in result.stdout.splitlines()]
    expected = len(CHANNELS)
    if identities is not None:
        if len(rows) != expected or any(len(row) != 3 for row in rows):
            raise ValueError('Expected all mapped P100 GPUs')
        by_uuid = {row[0].strip(): row[1:] for row in rows}
        if len(by_uuid) != expected or set(by_uuid) != set(identities.values()):
            raise ValueError('GPU identities changed')
        rows = [by_uuid[identities[channel]] for channel in CHANNELS]
    if len(rows) != expected or any(len(row) != 2 or row[0].strip() != 'Tesla P100-PCIE-16GB' for row in rows):
        raise ValueError('Expected all P100 GPUs')
    values = [float(row[1]) for row in rows]
    if any(not math.isfinite(value) or not 0 <= value < 75 for value in values):
        raise ValueError('75C cutoff or invalid GPU temperature')
    return values


class Controller:
    def __init__(self, hardware, temperatures=gpu_temperatures, curves=None):
        self.hardware, self.temperatures = hardware, temperatures
        self.lock = threading.Lock()
        self.epoch, self.revision = uuid.uuid4().hex, 0
        self.healthy, self.fault = False, None
        self.stalls = dict.fromkeys(CHANNELS, 0)
        self.curves = curves or {}
        self.custom = set()
        self.boot_pending = bool(self.curves)
        self.lower_after = dict.fromkeys(CHANNELS, 0.0)
        self.settings = {}
        self.recovery_samples = 0

    @property
    def version(self):
        return f'{self.epoch}:{self.revision}'

    def remember(self, readings):
        self.settings = {
            channel: ('custom' if channel in self.custom else reading['mode'], reading['pwm'])
            for channel, reading in readings.items()
        }

    def fallback(self, error):
        if self.fault is None:
            print(f'Fan safety override: {error}', flush=True)
            self.revision += 1
        self.healthy = False
        self.recovery_samples = 0
        self.custom.clear()
        self.fault = 'Full-speed safety override. Previous settings resume after healthy readings.'
        self.hardware.full()

    def recover(self, temperatures, readings, periodic):
        if max(temperatures) > RECOVERY_C or any(row['rpm'] <= 0 for row in readings.values()):
            self.recovery_samples = 0
            return
        if not periodic:
            return
        self.recovery_samples += 1
        if self.recovery_samples < RECOVERY_SAMPLES:
            return
        for channel in CHANNELS:
            default = 'custom' if self.boot_pending else MODES['full']
            mode, duty = self.settings.get(channel, (default, 255))
            if mode == 'custom':
                self.start_custom(channel)
                continue
            self.hardware.write(channel, 'enable', mode)
            if mode == MODES['manual']:
                self.set_duty(channel, duty)
            if self.hardware.read(channel, 'enable') != mode:
                raise ValueError('Restored mode readback mismatch')
        self.remember(self.hardware.snapshot())
        self.boot_pending = False
        self.recovery_samples = 0
        self.stalls = dict.fromkeys(CHANNELS, 0)
        self.healthy, self.fault = True, None
        self.revision += 1
        print('Fan safety override cleared; previous settings restored.', flush=True)

    def guard(self, periodic=True):
        try:
            if self.fault:
                self.hardware.full()
            temperatures = self.temperatures()
            readings = self.hardware.snapshot()
            if self.fault:
                self.recover(temperatures, readings, periodic)
                return
            for channel, reading in readings.items():
                self.stalls[channel] = self.stalls[channel] + 1 if reading['mode'] == 1 and reading['pwm'] > 0 and reading['rpm'] == 0 else 0
                if self.stalls[channel] >= 3:
                    raise ValueError('Manual fan rotation lost')
            if self.boot_pending:
                for channel in CHANNELS:
                    self.start_custom(channel)
                self.boot_pending = False
            else:
                for channel, temp in zip(CHANNELS, temperatures, strict=True):
                    if channel in self.custom:
                        self.follow_curve(channel, readings[channel], temp)
            self.remember(readings)
            self.healthy = True
        except Exception as error:
            self.fallback(error)

    def status(self):
        readings = self.hardware.snapshot()
        for channel, reading in readings.items():
            device, controller, hardware_channel = CHANNEL_SPECS[channel]
            reading.update(controller=controller, device=device, hardware_channel=hardware_channel)
        if self.curves:
            for channel in CHANNELS:
                readings[channel]['custom'] = channel in self.custom
        return {'available': self.healthy, 'version': self.version, 'safety_override': self.fault,
                'cutoff_c': 75, 'controllers': [{'controller': controller, 'device': device}
                                                 for device, controller in CONTROLLERS],
                'custom_available': bool(self.curves), 'channels': readings}

    def set_duty(self, channel, duty):
        self.hardware.write(channel, 'duty', duty)
        if self.hardware.read(channel, 'duty') != duty:
            raise ValueError('Output readback mismatch')

    def start_custom(self, channel):
        if self.hardware.read(channel, 'enable') != 1:
            self.hardware.write(channel, 'enable', 1)
        self.set_duty(channel, 255)
        if self.hardware.read(channel, 'enable') != 1:
            raise ValueError('Custom mode requires manual PWM')
        self.lower_after[channel] = 0.0
        self.custom.add(channel)

    def follow_curve(self, channel, reading, temp):
        if reading['mode'] != 1:
            raise ValueError('Custom mode lost manual PWM')
        now = time.monotonic()
        current = reading['pwm']
        desired = self.curves[channel].duty(temp)
        if desired >= current:
            self.lower_after[channel] = now + 4
        elif now < self.lower_after[channel]:
            return
        else:
            desired = max(desired, current - 12)
        if desired != current:
            self.set_duty(channel, desired)

    def perform(self, operation, change=None):
        if not self.lock.acquire(blocking=False):
            raise Conflict('Fan controller busy; refresh status')
        try:
            if operation == 'status':
                return self.status()
            if operation != 'set' or not isinstance(change, dict):
                raise ValueError('Operation not permitted')
            if set(change) not in ({'channel', 'mode', 'version', 'confirmed'}, {'channel', 'pwm', 'version', 'confirmed'}):
                raise ValueError('Unexpected control fields')
            channel = change['channel']
            if channel not in CHANNELS or change['confirmed'] is not True:
                raise ValueError('Unapproved channel or unconfirmed change')
            if change['version'] != self.version:
                raise Conflict('Control state changed; refresh status')
            mode = change.get('mode')
            if 'mode' in change and (not isinstance(mode, str) or
                                     (mode not in MODES and not (mode == 'custom' and channel in self.curves))):
                raise ValueError('Unapproved mode')
            if 'pwm' in change and (type(change['pwm']) is not int or not 0 <= change['pwm'] <= 255):
                raise ValueError('Output must be an integer from 0 to 255')
            self.guard(periodic=False)
            if not self.healthy and change.get('mode') != 'full':
                raise Conflict('Safety fallback active; refresh status')
            if 'pwm' in change and (channel in self.custom or self.hardware.read(channel, 'enable') != 1):
                raise Conflict('Output editing requires Manual mode')
            try:
                if mode == 'custom':
                    self.start_custom(channel)
                elif 'mode' in change:
                    # Full bypasses the duty register; preserve maximum output on
                    # entry to Manual rather than using a stale stored low duty.
                    current = (255 if self.hardware.read(channel, 'enable') == 0
                               else self.hardware.read(channel, 'duty')) if change['mode'] == 'manual' else None
                    self.hardware.write(channel, 'enable', MODES[change['mode']])
                    if change['mode'] == 'manual':
                        self.set_duty(channel, current)
                    if self.hardware.read(channel, 'enable') != MODES[change['mode']]:
                        raise ValueError('Mode readback mismatch')
                    self.custom.discard(channel)
                else:
                    self.set_duty(channel, change['pwm'])
            except Exception as error:
                self.fallback(error)
                raise
            self.revision += 1
            try:
                status = self.status()
                if self.healthy:
                    self.remember(status['channels'])
                else:
                    self.settings[channel] = (MODES['full'], 255)
                return status
            except Exception as error:
                self.fallback(error)
                raise
        finally:
            self.lock.release()


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(3)
        try:
            raw = self.rfile.readline(2049)
            if len(raw) > 2048 or not raw.endswith(b'\n'):
                raise ValueError('Invalid request')
            request = json.loads(raw)
            operation = request.get('operation')
            fields = {'token', 'operation'} | ({'change'} if operation == 'set' else set())
            if set(request) != fields or not isinstance(request['token'], str) or not hmac.compare_digest(request['token'].encode(), self.server.key.encode()):
                raise ValueError('Invalid authentication or fields')
            result = self.server.controller.perform(operation, request.get('change'))
            reply = {'ok': True, 'result': result}
        except Conflict:
            reply = {'ok': False, 'conflict': True}
        except Exception:
            reply = {'ok': False}
        self.wfile.write(json.dumps(reply, allow_nan=False).encode() + b'\n')


class Server(socketserver.ThreadingMixIn, getattr(socketserver, 'UnixStreamServer', socketserver.TCPServer)):
    daemon_threads = False
    def __init__(self, path, controller, key):
        if os.name != 'posix': raise RuntimeError('Unix sockets are required')
        self.controller, self.key = controller, key
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(str(path), Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try: super().process_request(request, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try: super().process_request_thread(request, address)
        finally: self.slots.release()


def notify(message):
    address = os.getenv('NOTIFY_SOCKET')
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as connection:
            connection.connect('\0' + address[1:] if address.startswith('@') else address)
            connection.sendall(message.encode())


@contextmanager
def socket_path(path):
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise ValueError('Expected private service-owned runtime directory')
    descriptor = os.open(path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'a') as lock:
        if os.fstat(lock.fileno()).st_uid != os.getuid():
            raise ValueError('Unexpected lock owner')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError('Unexpected socket path')
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(.5)
                try: probe.connect(str(path))
                except OSError as error:
                    if error.errno != errno.ECONNREFUSED: raise
                else: raise RuntimeError('Fan broker already running')
            path.unlink()
        try: yield
        finally:
            if path.exists() and stat.S_ISSOCK(path.lstat().st_mode) and path.lstat().st_uid == os.getuid(): path.unlink()


def main():
    if os.name != 'posix':
        raise SystemExit('The fan broker is Ubuntu-only')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--token-file', type=Path)
    parser.add_argument('--curve-file', type=Path)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--failsafe', action='store_true')
    actions.add_argument('--restore-auto', action='store_true', help='Operator rollback only, after stopping the broker')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit('Install this isolated host service as root')
    hardware = Hardware()
    if args.failsafe:
        hardware.full()
        return
    if args.restore_auto:
        if max(gpu_temperatures()) >= 60:
            raise ValueError('Restore Auto only with all GPUs below 60C')
        try:
            for channel in CHANNELS:
                hardware.write(channel, 'enable', 2)
                if hardware.read(channel, 'enable') != 2: raise ValueError('Automatic mode not confirmed')
        except Exception:
            hardware.full()
            raise
        return
    if args.token_file is None:
        raise SystemExit('An IPC token file is required')
    info = args.token_file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o027:
        raise SystemExit('Expected a sealed non-public IPC secret')
    key = args.token_file.read_text().strip()
    if not 32 <= len(key) <= 128 or not key.isascii() or not key.isprintable():
        raise SystemExit('Invalid IPC secret')
    if args.curve_file is None:
        controller = Controller(hardware)
    else:
        identities, curves = load_curves(args.curve_file, CHANNELS)
        controller = Controller(hardware, lambda: gpu_temperatures(identities), curves)
    if any(item['mode'] == 1 for item in hardware.snapshot().values()):
        hardware.full()  # No orphaned manual outputs across broker restarts.
    controller.guard()
    path = Path('/run/p100-lab-fans/agent.sock')
    with socket_path(path):
        with Server(path, controller, key) as server:
            os.chmod(path, 0o660)
            os.chown(path, 0, 10001)
            stopped = threading.Event()
            def stop(*_): stopped.set()
            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            notify('READY=1')
            try:
                while not stopped.wait(2):
                    with controller.lock: controller.guard()
                    notify('WATCHDOG=1')
            finally:
                server.shutdown()
                server.server_close()
                with controller.lock: hardware.full()


if __name__ == '__main__':
    main()
