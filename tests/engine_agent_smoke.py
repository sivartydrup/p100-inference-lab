"""Disposable HTTP-to-Unix-agent acceptance. Engine actions are synthetic."""
import json
import os
import secrets
import subprocess
import time
import urllib.error
import urllib.request
import uuid

FIXTURE = r'''
import os
from pathlib import Path
from lab.engine_agent import Server
from lab.adapters import ENGINE_IDS, MANAGED_UNITS
p = Path('/data')
for name, variable in [('ipc', 'IPC'), ('control', 'CONTROL')]:
    (p / name).write_text(os.environ[variable])
    (p / name).chmod(0o600)
class Peer:
    def __init__(self, engine):
        self.engine, self.unit, self.state = engine, MANAGED_UNITS[engine], 'inactive'
    def perform(self, operation):
        if operation == 'status':
            active = self.state == 'active'
            return {'id': self.engine, 'unit': self.unit, 'state': self.state,
                    'ready': active, 'model': 'synthetic-smoke-model' if active else None,
                    'configured_model': 'Synthetic smoke profile', 'controls_available': True,
                    'note': 'Synthetic host-agent fixture',
                    'serving_profile': {'alias': 'synthetic-' + self.engine, 'quantization': 'Q6_K',
                                        'context': 32768, 'max_output': 4096,
                                        'reasoning': True, 'vision': False}}
        if operation not in ('start', 'stop'):
            raise ValueError()
        self.state = 'active' if operation == 'start' else 'inactive'
        return {'accepted': True, 'operation': operation, 'unit': self.unit}
class Fixture:
    ipc_key = os.environ['IPC']
    peers = {engine: Peer(engine) for engine in ENGINE_IDS}
with Server(p / 'agent.sock', Fixture()) as server:
    server.serve_forever()
'''


def main():
    name = 'p100-engine-smoke-' + uuid.uuid4().hex[:10]
    agent, volume = name + '-agent', name + '-ipc'
    image = os.getenv('LAB_TEST_IMAGE', 'p100-lab:phase1')
    read, control, ipc = [secrets.token_urlsafe(48) for _ in range(3)]
    env = {**os.environ, 'LAB_API_TOKEN': read, 'CONTROL': control, 'IPC': ipc}

    def docker(*args):
        return subprocess.check_output(['docker', *args], text=True, env=env).strip()

    try:
        docker('run', '-d', '--name', agent, '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges:true',
               '--network', 'none', '--no-healthcheck', '--tmpfs', '/tmp', '-v', volume + ':/data',
               '-e', 'IPC', '-e', 'CONTROL', '--entrypoint', 'python', image, '-c', FIXTURE)
        for _ in range(60):
            if subprocess.run(['docker', 'exec', agent, 'test', '-S', '/data/agent.sock'], capture_output=True).returncode == 0:
                break
            time.sleep(.2)
        else:
            raise RuntimeError('Fixture socket not ready')
        docker('run', '-d', '--name', name, '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges:true',
               '--tmpfs', '/tmp', '--tmpfs', '/data:uid=10001,gid=10001,mode=0700', '-v', volume + ':/engine-agent:ro',
               '-p', '127.0.0.1::8000', '-e', 'LAB_API_TOKEN', '-e', 'LAB_TELEMETRY=mock',
               '-e', 'LAB_ENGINE_AGENT_SOCKET=/engine-agent/agent.sock',
               '-e', 'LAB_ENGINE_AGENT_TOKEN_FILE=/engine-agent/ipc',
               '-e', 'LAB_ENGINE_CONTROL_TOKEN_FILE=/engine-agent/control', '-e', 'LAB_ENABLE_ENGINE_CONTROL=true', image)
        port = docker('port', name, '8000/tcp').rsplit(':', 1)[1]
        base = 'http://127.0.0.1:' + port
        for _ in range(60):
            try:
                urllib.request.urlopen(base + '/healthz', timeout=2).close()
                break
            except OSError:
                time.sleep(.2)

        def request(path, body=None, admin=False, authenticated=True):
            headers = {'Authorization': 'Bearer ' + read} if authenticated else {}
            if admin:
                headers['X-Lab-Engine-Token'] = control
            if body is not None:
                headers['Content-Type'] = 'application/json'
            req = urllib.request.Request(base + path, headers=headers,
                                         data=json.dumps(body).encode() if body is not None else None)
            try:
                response = urllib.request.urlopen(req, timeout=10)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                return response.status, json.load(response)

        assert request('/api/engines', authenticated=False)[0] == 401
        status, data = request('/api/engines')
        assert status == 200 and data['controls_enabled'] is True
        items = {row['id']: row for row in data['items']}
        target = 'scream-m5n'
        assert set(items) == {'scream', 'scream-512k', 'scream-q4e', 'everflow',
                              'scream-m5n', 'scream-mg', 'scream-ds41'}
        assert items[target]['state'] == 'inactive' and items[target]['ready'] is False
        assert items[target]['controls_available'] is True
        assert items[target]['serving_profile']['alias'] == 'synthetic-' + target
        assert request('/api/models')[1]['presets'] == []
        control_path = '/api/engines/' + target + '/control'
        assert request(control_path, {'action': 'start'})[0] == 403
        assert request(control_path, {'action': 'start', 'unit': 'sshd'}, admin=True)[0] == 422
        assert request(control_path, {'action': 'enable_boot'}, admin=True)[0] == 403
        assert request(control_path, {'action': 'start'}, admin=True)[0] == 200
        active = next(row for row in request('/api/engines')[1]['items'] if row['id'] == target)
        assert active['state'] == 'active' and active['ready'] is True and active['model'] == 'synthetic-smoke-model'
        assert request(control_path, {'action': 'stop'}, admin=True)[0] == 200
        stopped = next(row for row in request('/api/engines')[1]['items'] if row['id'] == target)
        assert stopped['state'] == 'inactive' and stopped['ready'] is False and stopped['model'] is None
        other = next(row for row in request('/api/engines')[1]['items'] if row['id'] == 'scream-ds41')
        assert other['state'] == 'inactive'
        assert request('/api/engines/scream-ds41/control', {'action': 'start'}, admin=True)[0] == 200
        assert request('/api/engines/unknown/control', {'action': 'start'}, admin=True)[0] == 422
        print('Engine agent acceptance passed: HTTP/Unix transport, dual authorization, multi-engine status, start and stop.')
    finally:
        for container in (name, agent):
            subprocess.run(['docker', 'rm', '-f', container], capture_output=True)
        subprocess.run(['docker', 'volume', 'rm', volume], capture_output=True)


if __name__ == '__main__':
    main()
