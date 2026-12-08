import hashlib
import json
import os
from pathlib import Path
import socket
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

if os.name != 'posix':
    pytest.skip('Host agent is Ubuntu-only', allow_module_level=True)

from lab.engine_agent import Controller, Server, UNIT, socket_path
from lab.engine_bridge import exchange, EngineUnavailable
from lab.managed_models import ManagedModels, STATE_FILE

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='Host agent is Ubuntu-only')


@pytest.fixture
def controller(tmp_path):
    unit = tmp_path / UNIT
    unit.write_text('[Service]\nExecStart=/fixed/existing-engine\n')
    unit.chmod(0o644)
    for name, content in [('upstream', 'u' * 48), ('ipc', 'i' * 48)]:
        (tmp_path / name).write_text(content)
        (tmp_path / name).chmod(0o600)
    return Controller({'unit_file': str(unit), 'unit_sha256': hashlib.sha256(unit.read_bytes()).hexdigest(),
                       'endpoint': 'http://192.168.0.188:8080', 'upstream_token_file': str(tmp_path / 'upstream'),
                       'ipc_token_file': str(tmp_path / 'ipc'), 'model_label': 'Qwen3.8 27B Q6_K'})


def properties(controller, **overrides):
    values = {'FragmentPath': str(controller.unit_file), 'DropInPaths': '', 'ActiveState': 'inactive', 'UnitFileState': 'enabled'}
    values.update(overrides)
    return '\n'.join(k + '=' + v for k, v in values.items())


@pytest.mark.parametrize('operation,argv', [('start', ['--no-block', 'start']), ('stop', ['--no-block', 'stop']),
                                          ('enable_boot', ['enable']), ('disable_boot', ['disable'])])
def test_only_fixed_unit_commands(controller, operation, argv):
    with patch.object(controller, 'run', side_effect=[properties(controller), '']) as run, patch.object(controller, 'start_preflight'):
        assert controller.perform(operation)['accepted'] is True
        assert run.call_args.args == (argv,)


def test_subprocess_uses_no_shell_and_fixed_user_manager(controller):
    with patch('lab.engine_agent.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='')) as run:
        controller.run(['--no-block', 'stop'])
    call = run.call_args
    assert call.args[0] == ['/usr/bin/systemctl', '--user', '--no-block', 'stop', UNIT]
    assert call.kwargs.get('shell', False) is False
    assert set(call.kwargs['env']) == {'PATH', 'LANG', 'LC_ALL', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS'}


def test_unknown_operations_modified_unit_and_dropins_refused(controller):
    with pytest.raises(ValueError):
        controller.perform('restart')
    with patch.object(controller, 'run', return_value=properties(controller, DropInPaths='/changed.conf')) as run:
        with pytest.raises(RuntimeError):
            controller.perform('stop')
        assert run.call_count == 1
    controller.unit_file.write_text('changed')
    with patch.object(controller, 'run', return_value=properties(controller)) as run:
        with pytest.raises(RuntimeError):
            controller.perform('enable_boot')
        assert run.call_count == 1


def test_live_model_is_reported_only_when_ready(controller):
    details = {'default_generation_settings': {'n_ctx': 8192, 'params': {'temperature': 0.5,
                                                                        'api_key': 'never-returned'}},
               'total_slots': 1, 'model_path': '/private/model.gguf'}
    with (patch.object(controller, 'run', return_value=properties(controller, ActiveState='active')),
          patch.object(controller, 'upstream',
                       side_effect=[{'status': 'ok'}, {'data': [{'id': '/private/model.gguf'}]}, details])):
        status = controller.perform('status')
    assert status['ready'] and status['model'] == 'model.gguf' and status['boot_enabled']
    assert status['runtime'] == {'context': 8192, 'temperature': 0.5, 'total_slots': 1}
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


def test_strata_refuses_to_start_while_kmic_is_running_or_queued(controller, tmp_path):
    unit = tmp_path / 'p100-lab-strata.service'
    unit.write_text('[Service]\nExecStart=/fixed/strata\n')
    unit.chmod(0o644)
    strata = Controller({'unit_file': str(unit), 'unit_sha256': hashlib.sha256(unit.read_bytes()).hexdigest(),
                         'endpoint': 'http://127.0.0.1:8081', 'upstream_token_file': str(tmp_path / 'upstream'),
                         'ipc_token_file': str(tmp_path / 'ipc'), 'model_label': 'Flash-Next'}, engine='strata')
    strata.peers = {'kmic': controller}
    idle = properties(strata, NeedDaemonReload='no', Job='')
    with (patch.object(strata, 'run', return_value=idle) as run,
          patch.object(controller, 'properties') as peer,
          patch.object(strata, 'start_preflight') as preflight):
        for state, job in [('active', '0'), ('inactive', '41'), ('deactivating', '0')]:
            peer.return_value = {'ActiveState': state, 'NeedDaemonReload': 'no', 'Job': job}
            with pytest.raises(RuntimeError, match='Stop the other'):
                strata.perform('start')
        preflight.assert_not_called()
        peer.return_value = {'ActiveState': 'inactive', 'NeedDaemonReload': 'no', 'Job': '0'}
        assert strata.perform('start')['unit'] == unit.name
        preflight.assert_called_once()
        assert run.call_args.args == (['--no-block', 'start'],)
        with pytest.raises(ValueError):
            strata.perform('enable_boot')


def test_real_unix_transport_authentication_and_fixed_schema(controller):
    import tempfile
    with tempfile.TemporaryDirectory(prefix='engine-agent-') as directory:
        path = Path(directory) / 'agent.sock'
        with patch.object(controller, 'perform', return_value={'state': 'active'}) as perform:
            with Server(path, controller) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    assert exchange(path, 'i' * 48, 'status')['state'] == 'active'
                    with pytest.raises(EngineUnavailable):
                        exchange(path, 'incorrect', 'stop')
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                        connection.connect(str(path))
                        connection.sendall(json.dumps({'token': 'i'*48, 'operation': 'stop', 'unit': 'sshd'}).encode()+b'\n')
                        assert b'"ok": false' in connection.recv(4096)
                    perform.assert_called_once_with('status')
                finally:
                    server.shutdown()
                    thread.join(3)


def test_socket_restart_handles_only_owned_stale_socket():
    import tempfile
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


def test_managed_selection_stages_only_when_stopped_and_start_rechecks_file(controller, tmp_path):
    approved = tmp_path / 'approved.gguf'
    approved.write_bytes(b'GGUF')
    settings = {'context': 262144, 'batch': 2048, 'ubatch': 2048}
    controller.models = ManagedModels({
        'engine_version': 'fixture', 'gpu': 'P100', 'models': [{
            'id': 'fixture', 'name': 'Fixture', 'quantization': 'Q6_K', 'bytes': 4, 'sha256': 'a' * 64,
            'path': str(approved), 'alias': 'fixture-model', 'limits': settings, 'initial': settings,
        }],
    }, tmp_path / 'selection.env')
    controller.unit_file.write_text(f'[Service]\nEnvironmentFile={STATE_FILE}\nExecStart=/fixed/server\n')
    controller.digest = hashlib.sha256(controller.unit_file.read_bytes()).hexdigest()
    body = {'model_id': 'fixture', 'settings': settings, 'confirmed': True}
    idle = properties(controller, NeedDaemonReload='no', Job='')
    for overrides in ({'ActiveState': 'active'}, {'Job': '42'}, {'NeedDaemonReload': 'yes'}):
        values = {'NeedDaemonReload': 'no', 'Job': '', **overrides}
        with patch.object(controller, 'run', return_value=properties(controller, **values)):
            with pytest.raises((ValueError, RuntimeError)):
                controller.perform('stage_selection', body)
    assert not controller.models.path.exists()
    with patch.object(controller, 'run', return_value=idle) as run, patch.object(controller, 'start_preflight') as preflight:
        acknowledged = controller.perform('stage_selection', body)
        assert run.call_count == 1
        assert acknowledged['configured_selection'] == controller.models.read()
        original = controller.models.path.read_bytes()
        for invalid in ({**body, 'confirmed': 1}, {**body, 'model_id': '/etc/passwd'},
                        {**body, 'settings': {**settings, 'context': 262145}}):
            with pytest.raises(ValueError):
                controller.perform('stage_selection', invalid)
        assert controller.models.path.read_bytes() == original
        assert controller.models.path.stat().st_mode & 0o777 == 0o600
        status = controller.perform('status')
        assert status['can_stage'] and status['configured_model'] == 'Fixture'
        assert status['catalog'][0]['available'] and str(approved) not in json.dumps(status)
        assert status['boot_enabled'] and not status['ready']
        assert controller.perform('start')['accepted'] and run.call_args.args == (['--no-block', 'start'],)
        preflight.assert_called_once()
        controller.models.path.write_text(original.decode() + 'LAB_CONTEXT=99999\n')
        with pytest.raises(ValueError):
            controller.perform('start')
        controller.models.path.write_bytes(original)
        approved.unlink()
        with pytest.raises(ValueError):
            controller.perform('start')
        preflight.assert_called_once()


def test_flash_catalog_refuses_old_native_unit_even_with_matching_digest(controller, tmp_path):
    from test_kmic_profiles import fixture_catalog
    controller.models = ManagedModels(fixture_catalog(tmp_path), tmp_path / 'selection.env')
    controller.unit_file.write_text(f'[Service]\nEnvironmentFile={STATE_FILE}\nExecStart=/old/native-server\n')
    controller.digest = hashlib.sha256(controller.unit_file.read_bytes()).hexdigest()
    assert not controller.trusted_unit()
    with patch.object(controller, 'run', return_value=properties(controller, NeedDaemonReload='no', Job='')):
        with pytest.raises(RuntimeError):
            controller.perform('stage_selection', {'model_id': next(iter(controller.models.entries)),
                                                  'settings': {'context': 32768, 'batch': 1024, 'ubatch': 512},
                                                  'confirmed': True})
