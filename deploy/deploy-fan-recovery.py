"""Install automatic fan safety recovery into the running lab broker."""

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
from urllib.request import Request, urlopen


AGENT = Path('/opt/p100-lab-fans-curve-20261126/lab/fan_agent.py')
BASE_SHA = 'daa25d56b8649f7508373040624ebe48f4780eef7e74ce27782b6a22212cab36'
SERVICE = 'p100-lab-fans.service'
VIEWER = Path('/home/trav/p100-inference-lab/secrets/api_token.txt')
URL = 'http://192.168.0.188:3000/api/fan-controls'


def write_agent(content):
    with tempfile.NamedTemporaryFile(dir=AGENT.parent, delete=False) as file:
        candidate = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fchmod(file.fileno(), 0o644)
            os.fsync(file.fileno())
            os.replace(candidate, AGENT)
        finally:
            candidate.unlink(missing_ok=True)


def check():
    authorization = 'Bearer ' + VIEWER.read_text().strip()
    request = Request(URL, headers={'Authorization': authorization})
    for _ in range(12):
        try:
            with urlopen(request, timeout=3) as response:
                status = json.load(response)
            fans = status.get('channels', {})
            if status.get('available') and not status.get('safety_override') and all(
                fans.get(fan, {}).get('custom') and fans[fan]['mode'] == 1
                for fan in ('fan1', 'fan2')
            ):
                return
        except OSError:
            pass
        time.sleep(1)
    raise RuntimeError('The dashboard did not confirm Custom mode on both fans')


def restart():
    subprocess.run(['/usr/bin/systemctl', 'restart', SERVICE], check=True, timeout=25)
    subprocess.run(['/usr/bin/systemctl', 'is-active', '--quiet', SERVICE], check=True, timeout=5)


def main():
    if os.geteuid():
        raise SystemExit('Run through sudo to update the host fan broker')
    candidate = Path(__file__).with_name('fan_agent.py').read_bytes()
    compile(candidate, str(AGENT), 'exec')
    original = AGENT.read_bytes()
    if candidate == original:
        check()
        print('Fan safety recovery is already installed and both curves are active.')
        return
    if hashlib.sha256(original).hexdigest() != BASE_SHA:
        raise RuntimeError('The running fan broker differs from the reviewed base file')
    backup = Path(tempfile.mkdtemp(prefix='p100-fan-recovery-', dir='/var/backups'))
    (backup / AGENT.name).write_bytes(original)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        write_agent(candidate)
        restart()
        check()
    except BaseException:
        write_agent(original)
        restart()
        raise
    print('Installed automatic fan safety recovery. Both dashboard fan cards report Custom.')


if __name__ == '__main__':
    main()
