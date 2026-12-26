import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

if os.name != 'posix':
    pytest.skip('Host agent is Ubuntu-only', allow_module_level=True)

from lab.engine_agent import AgentController, Controller, Server, serving_profile, socket_path
from lab.engine_bridge import exchange, EngineUnavailable

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='Host agent is Ubuntu-only')


def entry(tmp_path, engine='scream-m5n', **overrides):
    unit = tmp_path / f'p100-lab-{engine}.service'
    unit.write_text('[Service]\nExecStart=/fixed/existing-engine\n')
    unit.chmod(0o644)
    for name, content in [('upstream', 'u' * 48), ('ipc', 'i' * 48)]:
        path = tmp_path / name
        path.write_text(content)
        path.chmod(0o600)
    config = {'unit_file': str(unit), 'unit_sha256': hashlib.sha256(unit.read_bytes()).hexdigest(),
              'endpoint': 'http://192.168.0.188:8093', 'upstream_token_file': str(tmp_path / 'upstream'),
              'model_label': 'M5N'}
    config.update(overrides)
    return config


@pytest.fixture
def controller(tmp_path):
    return Controller(entry(tmp_path), engine='scream-m5n', ipc_key='i' * 48)


def agent_controller(tmp_path, *engines):
    return AgentController({'ipc_token_file': str(tmp_path / 'ipc'),
                            'engines': {engine: entry(tmp_path, engine) for engine in engines}})


def properties(controller, **overrides):
    values = {'FragmentPath': str(controller.unit_file), 'DropInPaths': '', 'ActiveState': 'inactive',
              'UnitFileState': 'enabled', 'NeedDaemonReload': 'no', 'Job': ''}
    values.update(overrides)
    return '\n'.join(k + '=' + v for k, v in values.items())


@pytest.mark.parametrize('operation,argv', [('start', ['--no-block', 'start']), ('stop', ['--no-block', 'stop'])])
def test_only_fixed_unit_commands(controller, operation, argv):
    with patch.object(controller, 'run', side_effect=[properties(controller), '']) as run, \
            patch.object(controller, 'start_preflight'):
        assert controller.perform(operation)['accepted'] is True
        assert run.call_args.args == (argv,)


def test_boot_actions_and_unknown_operations_are_refused(controller):
    for operation in ('enable_boot', 'disable_boot', 'restart'):
        with pytest.raises(ValueError):
            controller.perform(operation)
    with patch.object(controller, 'run', return_value=properties(controller, DropInPaths='/changed.conf')) as run:
        with pytest.raises(RuntimeError):
            controller.perform('stop')
        assert run.call_count == 1
    controller.unit_file.write_text('changed')
    with patch.object(controller, 'run', return_value=properties(controller)) as run:
        with pytest.raises(RuntimeError):
            controller.perform('stop')
        assert run.call_count == 1


def test_subprocess_uses_no_shell_and_fixed_user_manager(controller):
    with patch('lab.engine_agent.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='')) as run:
        controller.run(['--no-block', 'stop'])
    call = run.call_args
    assert call.args[0] == ['/usr/bin/systemctl', '--user', '--no-block', 'stop', controller.unit]
    assert call.kwargs.get('shell', False) is False
    assert set(call.kwargs['env']) == {'PATH', 'LANG', 'LC_ALL', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS'}


def test_controller_validates_config_and_secrets(tmp_path):
    for engine in ('kmic', 'unknown'):
        with pytest.raises(ValueError):
            Controller(entry(tmp_path, engine), engine=engine, ipc_key='i' * 48)
    with pytest.raises(ValueError):
        Controller(entry(tmp_path), engine='scream-m5n', ipc_key='u' * 48)
    public = tmp_path / 'public-secret'
    public.write_text('u' * 48)
    public.chmod(0o644)
    with pytest.raises(ValueError):
        Controller(entry(tmp_path, upstream_token_file=str(public)), engine='scream-m5n', ipc_key='i' * 48)
    with pytest.raises(ValueError):
        Controller(entry(tmp_path, endpoint='http://8.8.8.8:8093'), engine='scream-m5n', ipc_key='i' * 48)


def test_serving_profile_allows_full_million_token_context():
    profile = {'alias': 'scream-mg-muse-glimmer-1.5-30b-1m', 'quantization': 'Q4_K',
               'context': 1_048_576, 'max_output': 32768, 'reasoning': True, 'vision': False}
    assert serving_profile(profile) is profile
    for change in ({'context': 1_048_577}, {'context': 511}, {'max_output': 1_048_576},
                   {'vision': 1}, {'alias': '../model'}, {'quantization': 'Q4.K'}, {'extra': True}):
        with pytest.raises(ValueError):
            serving_profile({**profile, **change})


def test_live_model_is_reported_only_when_ready(controller):
    details = {'default_generation_settings': {'n_ctx': 8192, 'params': {'temperature': 0.5,
                                                                        'api_key': 'never-returned'}},
               'total_slots': 1, 'model_path': '/private/model.gguf'}
    with (patch.object(controller, 'run', return_value=properties(controller, ActiveState='active')),
          patch.object(controller, 'upstream',
                       side_effect=[{'data': [{'id': '/private/model.gguf'}]}, details])):
        status = controller.perform('status')
    assert status['id'] == 'scream-m5n' and status['unit'] == 'p100-lab-scream-m5n.service'
    assert status['ready'] and status['model'] == 'model.gguf' and status['state'] == 'active'
    assert status['runtime'] == {'context': 8192, 'temperature': 0.5, 'total_slots': 1}
    assert 'api_key' not in json.dumps(status)
    with (patch.object(controller, 'run', return_value=properties(controller, ActiveState='active')),
          patch.object(controller, 'upstream',
                       return_value={'data': [{'id': 'model.gguf', 'status': {'value': 'unloaded'}}]})):
        status = controller.perform('status')
    assert not status['ready'] and status['model'] is None
    with (patch.object(controller, 'run', return_value=properties(controller, ActiveState='active')),
          patch.object(controller, 'upstream', side_effect=OSError)):
        status = controller.perform('status')
    assert not status['ready'] and status['model'] is None


@pytest.mark.parametrize('data,allowed', [('16000,0,40\n16000,0,41', True), ('100,0,40\n16000,0,40', False),
                                        ('16000,99,40\n16000,0,40', False), ('nan,0,40\n16000,0,40', False),
                                        ('16000,0,75\n16000,0,40', False), ('bad', False)])
def test_start_preflight(controller, data, allowed):
    with patch('lab.engine_agent.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=data)):
        if allowed:
            controller.start_preflight()
        else:
            with pytest.raises((ValueError, RuntimeError)):
                controller.start_preflight()


def test_busy_actions_refuse_instead_of_queue(controller):
    controller.lock.acquire()
    try:
        with pytest.raises(RuntimeError):
            controller.perform('stop')
    finally:
        controller.lock.release()


def test_engine_refuses_to_start_while_peer_is_running_or_queued(tmp_path):
    agent = agent_controller(tmp_path, 'scream-m5n', 'scream-ds41')
    m5n = agent.peers['scream-m5n']
    ds41 = agent.peers['scream-ds41']
    with patch.object(ds41, 'run', return_value=properties(ds41)) as run, \
            patch.object(m5n, 'properties') as peer, patch.object(ds41, 'start_preflight') as preflight:
        for state, job in [('active', '0'), ('inactive', '41'), ('deactivating', '0')]:
            peer.return_value = {'ActiveState': state, 'NeedDaemonReload': 'no', 'Job': job}
            with pytest.raises(RuntimeError, match='Stop the other'):
                ds41.perform('start')
        preflight.assert_not_called()
        peer.return_value = {'ActiveState': 'inactive', 'NeedDaemonReload': 'no', 'Job': '0'}
        assert ds41.perform('start')['unit'] == ds41.unit
        preflight.assert_called_once()
        assert run.call_args.args == (['--no-block', 'start'],)


def test_agent_controller_validates_catalog(tmp_path):
    with pytest.raises(ValueError):
        AgentController({'ipc_token_file': 'relative/ipc', 'engines': {'scream-m5n': entry(tmp_path)}})
    with pytest.raises(ValueError):
        AgentController({'ipc_token_file': str(tmp_path / 'ipc'), 'engines': {}})
    for engine in ('kmic', 'unknown'):
        with pytest.raises(ValueError):
            AgentController({'ipc_token_file': str(tmp_path / 'ipc'),
                             'engines': {engine: entry(tmp_path, engine)}})
    engines = {'scream-m5n': entry(tmp_path)}
    (tmp_path / 'ipc').chmod(0o644)
    with pytest.raises(ValueError):
        AgentController({'ipc_token_file': str(tmp_path / 'ipc'), 'engines': engines})


def test_real_unix_transport_authentication_and_fixed_schema(tmp_path):
    agent = agent_controller(tmp_path, 'scream-m5n')
    peer = agent.peers['scream-m5n']
    with tempfile.TemporaryDirectory(prefix='engine-agent-') as directory:
        path = Path(directory) / 'agent.sock'
        with patch.object(peer, 'perform', return_value={'state': 'active'}) as perform:
            with Server(path, agent) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    assert exchange(path, 'i' * 48, 'status', engine='scream-m5n')['state'] == 'active'
                    with pytest.raises(EngineUnavailable):
                        exchange(path, 'incorrect', 'stop', engine='scream-m5n')
                    with pytest.raises(EngineUnavailable):
                        exchange(path, 'i' * 48, 'stop', engine='scream-ds41')
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                        connection.connect(str(path))
                        connection.sendall(json.dumps({'token': 'i' * 48, 'operation': 'stop', 'unit': 'sshd'}).encode() + b'\n')
                        assert b'"ok": false' in connection.recv(4096)
                    perform.assert_called_once_with('status')
                finally:
                    server.shutdown()
                    thread.join(3)


def test_socket_restart_handles_only_owned_stale_socket():
    with tempfile.TemporaryDirectory(prefix='engine-restart-') as directory:
        path = Path(directory) / 'agent.sock'
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(path))
        stale.close()
        with socket_path(path):
            assert not path.exists()
            with pytest.raises(BlockingIOError):
                with socket_path(path):
                    pass
        path.write_text('not a socket')
        with pytest.raises(RuntimeError):
            with socket_path(path):
                pass
        assert path.read_text() == 'not a socket'
