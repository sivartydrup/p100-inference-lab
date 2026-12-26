import sqlite3
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from lab.adapters import ENGINE_IDS, MANAGED_UNITS
from lab.engine_bridge import EngineUnavailable
from lab.main import create_app

READ = 'r' * 48
IPC = 'i' * 48
CONTROL = 'c' * 48
AUTH = {'Authorization': 'Bearer ' + READ}
ADMIN = {**AUTH, 'X-Lab-Engine-Token': CONTROL}
ENGINE = 'scream-m5n'
UNIT = MANAGED_UNITS[ENGINE]


def settings(tmp_path, **overrides):
    return {'token': READ, 'db': tmp_path / 'lab.db', 'telemetry': 'mock',
            'engine_socket': '/engine-agent/agent.sock', 'engine_ipc_token': IPC,
            'engine_control_token': CONTROL, 'engine_controls': True, **overrides}


def status_for(engine, **overrides):
    row = {'id': engine, 'unit': MANAGED_UNITS[engine], 'state': 'active',
           'ready': True, 'controls_available': True}
    row.update(overrides)
    return row


@pytest.mark.parametrize('action', ['start', 'stop'])
def test_control_requires_both_credentials_and_audits(tmp_path, action):
    with TestClient(create_app(settings(tmp_path))) as client, patch(
            'lab.main.engine_exchange', return_value={'accepted': True, 'operation': action, 'unit': UNIT}) as agent:
        assert client.post(f'/api/engines/{ENGINE}/control', json={'action': action}).status_code == 401
        assert client.post(f'/api/engines/{ENGINE}/control', headers=AUTH, json={'action': action}).status_code == 403
        agent.assert_not_called()
        assert client.post(f'/api/engines/{ENGINE}/control', headers=ADMIN, json={'action': action}).status_code == 200
        agent.assert_called_once_with('/engine-agent/agent.sock', IPC, action, engine=ENGINE)
    with sqlite3.connect(tmp_path / 'lab.db') as connection:
        assert connection.execute('SELECT engine,action,outcome FROM audit').fetchall() == [
            (ENGINE, action, 'accepted')]


@pytest.mark.parametrize('action', ['enable_boot', 'disable_boot'])
def test_boot_actions_are_refused_without_dispatching(tmp_path, action):
    with TestClient(create_app(settings(tmp_path))) as client, patch('lab.main.engine_exchange') as agent:
        assert client.post(f'/api/engines/{ENGINE}/control', headers=ADMIN,
                           json={'action': action}).status_code == 403
        agent.assert_not_called()
    with sqlite3.connect(tmp_path / 'lab.db') as connection:
        assert connection.execute('SELECT engine,action,outcome FROM audit').fetchall() == []


@pytest.mark.parametrize('body', [{'action': 'restart'}, {'action': 'start', 'unit': 'sshd.service'},
                                  {'action': 'start', 'command': 'id'}, {'action': 'download'}])
def test_arbitrary_control_is_rejected(tmp_path, body):
    with TestClient(create_app(settings(tmp_path))) as client, patch('lab.main.engine_exchange') as agent:
        assert client.post(f'/api/engines/{ENGINE}/control', headers=ADMIN, json=body).status_code == 422
        agent.assert_not_called()


def test_control_is_disabled_by_default_and_unknown_outcome_is_audited(tmp_path):
    with TestClient(create_app(settings(tmp_path, engine_controls=False))) as client, \
            patch('lab.main.engine_exchange') as agent:
        assert client.post(f'/api/engines/{ENGINE}/control', headers=ADMIN,
                           json={'action': 'stop'}).status_code == 403
        agent.assert_not_called()
    with TestClient(create_app(settings(tmp_path))) as client, \
            patch('lab.main.engine_exchange', side_effect=EngineUnavailable) as agent:
        response = client.post(f'/api/engines/{ENGINE}/control', headers=ADMIN, json={'action': 'start'})
        assert response.status_code == 503 and 'unknown' in response.json()['detail']
        agent.assert_called_once_with('/engine-agent/agent.sock', IPC, 'start', engine=ENGINE)
    with sqlite3.connect(tmp_path / 'lab.db') as connection:
        assert connection.execute('SELECT engine,action,outcome FROM audit').fetchall() == [
            (ENGINE, 'start', 'unknown_or_refused')]


def test_control_blocked_during_model_switch(tmp_path, monkeypatch):
    telemetry = tmp_path / 'requests.json'
    monkeypatch.setenv('LAB_INFERENCE_TELEMETRY_FILE', str(telemetry))
    (tmp_path / 'model-lifecycle.json').write_text('{"switching": true, "phase": "loading"}')
    with TestClient(create_app(settings(tmp_path))) as client, patch('lab.main.engine_exchange') as agent:
        response = client.post(f'/api/engines/{ENGINE}/control', headers=ADMIN,
                               json={'action': 'stop'})
        assert response.status_code == 409
        assert 'model switch' in response.json()['detail'].lower()
        agent.assert_not_called()
    with sqlite3.connect(tmp_path / 'lab.db') as connection:
        assert connection.execute('SELECT COUNT(*) FROM audit').fetchone()[0] == 0


def test_engine_agent_status_and_unavailable_state(tmp_path):
    status = status_for(ENGINE, model='nemochonk-95b')

    def exchange(path, token, operation, *args, engine=None, timeout=8.0):
        if operation == 'status' and engine == ENGINE:
            return dict(status)
        raise EngineUnavailable()

    with TestClient(create_app(settings(tmp_path))) as client, \
            patch('lab.main.engine_exchange', side_effect=exchange):
        result = client.get('/api/engines', headers=AUTH).json()
        assert result['controls_enabled'] is True
        matched = next(item for item in result['items'] if item['id'] == ENGINE)
        assert matched['model'] == 'nemochonk-95b' and matched['ready'] is True
        assert matched['controls_available'] is True
    with TestClient(create_app(settings(tmp_path))) as client, \
            patch('lab.main.engine_exchange', side_effect=EngineUnavailable):
        result = client.get('/api/engines', headers=AUTH).json()
        item = next(row for row in result['items'] if row['id'] == ENGINE)
        assert item['state'] == 'unavailable' and item['model'] is None
        assert item['controls_available'] is False
        response = client.post(f'/api/engines/{ENGINE}/control', headers=ADMIN, json={'action': 'stop'})
        assert response.status_code == 503 and 'unknown' in response.json()['detail']


@pytest.mark.parametrize('target', ENGINE_IDS)
def test_deployed_engines_dispatch_only_authenticated_start_and_stop(tmp_path, target):
    status = status_for(target)

    def exchange(path, token, operation, *args, engine=None, timeout=8.0):
        assert path == '/engine-agent/agent.sock' and token == IPC
        if engine != target:
            raise EngineUnavailable()
        if operation == 'status':
            return dict(status)
        return {'accepted': True, 'operation': operation, 'unit': status['unit']}

    with TestClient(create_app(settings(tmp_path))) as client, \
            patch('lab.main.engine_exchange', side_effect=exchange) as agent:
        route = f'/api/engines/{target}/control'
        assert client.post(route, headers=AUTH, json={'action': 'stop'}).status_code == 403
        assert client.post(route, headers=ADMIN, json={'action': 'enable_boot'}).status_code == 403
        agent.assert_not_called()
        response = client.get('/api/engines', headers=AUTH)
        assert next(item for item in response.json()['items'] if item['id'] == target) == status
        agent.reset_mock()
        for action in ('start', 'stop'):
            assert client.post(route, headers=ADMIN, json={'action': action}).status_code == 200
            agent.assert_called_with('/engine-agent/agent.sock', IPC, action, engine=target)
    with sqlite3.connect(tmp_path / 'lab.db') as connection:
        assert connection.execute('SELECT engine,action,outcome FROM audit').fetchall() == [
            (target, 'start', 'accepted'), (target, 'stop', 'accepted')]


@pytest.mark.parametrize('overrides', [{'engine_control_token': READ}, {'engine_control_token': IPC},
                                       {'engine_ipc_token': READ}, {'engine_ipc_token': ''}, {'engine_control_token': ''}])
def test_invalid_control_boundaries_prevent_startup(tmp_path, overrides):
    with pytest.raises(RuntimeError):
        with TestClient(create_app(settings(tmp_path, **overrides))):
            pass
