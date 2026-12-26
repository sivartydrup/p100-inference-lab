import asyncio
import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

if os.name != 'posix':
    pytest.skip('The inference gateway runs on the Linux host', allow_module_level=True)

from lab.inference_gateway import Configuration, create_app
from lab.model_lifecycle import LifecycleConfig, LifecycleError, ModelLifecycle


def write_secret(path, value):
    path.write_text(value)
    path.chmod(0o600)
    return path


def make_config(tmp_path, *, lifecycle=True, **overrides):
    values = {
        'gateway': 'g' * 64,
        'm5n': 'u' * 64,
        'mg': 'v' * 64,
        'dashboard_api': 'a' * 64,
        'engine_control': 'c' * 64,
    }
    paths = {name: write_secret(tmp_path / name, value) for name, value in values.items()}
    meminfo = tmp_path / 'meminfo'
    meminfo.write_text('MemTotal: 132000000 kB\nMemAvailable: 130000000 kB\n')
    status = tmp_path / 'model-lifecycle.json'
    config = {
        'key_file': str(paths['gateway']),
        'upstreams': {
            'scream-m5n': {'url': 'http://127.0.0.1:18093', 'key_file': str(paths['m5n'])},
            'scream-mg': {'url': 'http://127.0.0.1:18094', 'key_file': str(paths['mg'])},
        },
        'models': {
            'm5n-alias': {'engine': 'scream-m5n', 'name': 'M5N Test', 'context': 262144, 'max_output': 4096},
            'mg-alias': {'engine': 'scream-mg', 'name': 'MG Test', 'context': 1048576, 'max_output': 4096},
        },
    }
    if lifecycle:
        config['lifecycle'] = {
            'enabled': True,
            'dashboard_url': 'http://127.0.0.1:3000',
            'api_token_file': str(paths['dashboard_api']),
            'control_token_file': str(paths['engine_control']),
            'status_file': str(status),
            'wait_timeout_seconds': 3,
            'load_timeout_seconds': 3,
            'stop_timeout_seconds': 2,
            'idle_grace_seconds': 0,
            'switch_cooldown_seconds': 0,
            'failure_cooldown_seconds': 0,
            'max_waiters': 2,
            'meminfo_path': str(meminfo),
            'disk_path': str(tmp_path),
            'models': {
                'm5n-alias': {'min_free_ram_gb': 0, 'min_free_disk_gb': 0},
                'mg-alias': {'min_free_ram_gb': 0, 'min_free_disk_gb': 0},
            },
        }
        config['lifecycle'].update(overrides)
    return Configuration.model_validate(config), paths


class GatewayMock:
    def __init__(self):
        self.loaded = {'scream-m5n': 'm5n-alias', 'scream-mg': None}
        self.busy = {'scream-m5n': False, 'scream-mg': False}
        self.controls = True
        self.fail_start = False
        self.ready_after_start = True
        self.calls = []
        self.chat_requests = []

    def handler(self, keys):
        def handle(request):
            url = request.url
            port = url.port
            if port == 3000:
                assert request.headers.get('authorization') == 'Bearer ' + keys['dashboard_api']
                if request.method == 'GET' and url.path == '/api/engines':
                    return httpx.Response(200, json={
                        'items': [{'id': engine, 'controls_available': self.controls}
                                  for engine in ('scream-m5n', 'scream-mg')],
                        'controls_enabled': self.controls,
                    })
                if request.method == 'POST' and url.path.startswith('/api/engines/'):
                    engine = url.path.split('/')[3]
                    action = json.loads(request.content)['action']
                    assert request.headers.get('x-lab-engine-token') == keys['engine_control']
                    self.calls.append((engine, action))
                    if action == 'stop':
                        self.loaded[engine] = None
                    elif action == 'start':
                        if self.fail_start:
                            return httpx.Response(503, json={'detail': 'refused'})
                        alias = 'm5n-alias' if engine == 'scream-m5n' else 'mg-alias'
                        if self.ready_after_start:
                            self.loaded[engine] = alias
                    return httpx.Response(200, json={'accepted': True, 'operation': action,
                                                     'unit': 'p100-lab-' + engine + '.service'})
                return httpx.Response(404)
            engine = 'scream-m5n' if port == 18093 else 'scream-mg'
            key = keys['m5n'] if engine == 'scream-m5n' else keys['mg']
            assert request.headers.get('authorization') == 'Bearer ' + key
            if url.path == '/v1/models':
                alias = self.loaded[engine]
                return httpx.Response(200, json={'data': [{'id': alias}] if alias else []})
            if url.path == '/health':
                alias = self.loaded[engine]
                return httpx.Response(200 if alias else 503,
                                      json={'status': 'ok'} if alias else {'status': 'loading', 'loaded': False})
            if url.path == '/slots':
                return httpx.Response(200, json=[{'id': 0, 'is_processing': self.busy[engine]}])
            if url.path == '/v1/chat/completions':
                self.chat_requests.append((engine, json.loads(request.content)))
                return httpx.Response(200, content=b'data: [DONE]\n\n',
                                      headers={'Content-Type': 'text/event-stream'})
            return httpx.Response(404)
        return handle


def test_gateway_loads_idle_model_and_keeps_loaded_model_untouched(tmp_path):
    config, paths = make_config(tmp_path)
    mock = GatewayMock()
    keys = {name: paths[name].read_text() for name in paths}
    telemetry = tmp_path / 'telemetry.jsonl'
    payload = {'model': 'mg-alias', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True}
    with TestClient(create_app(config, transport=httpx.MockTransport(mock.handler(keys)),
                               telemetry_file=telemetry)) as client:
        auth = {'Authorization': 'Bearer ' + keys['gateway']}
        response = client.post('/v1/chat/completions', headers=auth, json=payload)
        assert response.status_code == 200
        assert response.text == 'data: [DONE]\n\n'
        assert mock.calls == [('scream-m5n', 'stop'), ('scream-mg', 'start')]
        assert mock.chat_requests == [('scream-mg', payload)]
        models = client.get('/v1/models', headers=auth).json()
        rows = {row['id']: row for row in models['data']}
        assert rows['m5n-alias']['available'] is False
        assert rows['mg-alias']['available'] is True
        assert rows['mg-alias']['loaded'] is True
        assert models['lifecycle']['phase'] == 'idle'
        status = client.get('/api/model-lifecycle', headers=auth).json()
        assert status['switching'] is False
        assert status['last_error'] is None
        assert status['last_success_engine'] == 'scream-mg'
        assert json.loads((tmp_path / 'model-lifecycle.json').read_text())['phase'] == 'idle'


def test_gateway_refuses_switch_while_current_engine_busy(tmp_path):
    config, paths = make_config(tmp_path)
    mock = GatewayMock()
    mock.busy['scream-m5n'] = True
    keys = {name: paths[name].read_text() for name in paths}
    with TestClient(create_app(config, transport=httpx.MockTransport(mock.handler(keys)))) as client:
        response = client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + keys['gateway']},
                               json={'model': 'mg-alias', 'messages': []})
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'model_busy'
        assert response.headers.get('retry-after') == '10'
        assert mock.calls == []
        assert mock.loaded['scream-m5n'] == 'm5n-alias'


def test_gateway_refuses_switch_when_slot_status_unknown(tmp_path):
    config, paths = make_config(tmp_path)
    mock = GatewayMock()
    keys = {name: paths[name].read_text() for name in paths}

    def broken(request):
        if request.url.port == 18093 and request.url.path == '/slots':
            return httpx.Response(500)
        return mock.handler(keys)(request)

    with TestClient(create_app(config, transport=httpx.MockTransport(broken))) as client:
        response = client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + keys['gateway']},
                               json={'model': 'mg-alias', 'messages': []})
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'model_busy'
        assert 'could not be verified' in response.json()['error']['message']
        assert mock.calls == []


def test_gateway_preflight_failure_does_not_stop_current_engine(tmp_path):
    config, paths = make_config(tmp_path)
    mock = GatewayMock()
    mock.controls = False
    keys = {name: paths[name].read_text() for name in paths}
    with TestClient(create_app(config, transport=httpx.MockTransport(mock.handler(keys)))) as client:
        response = client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + keys['gateway']},
                               json={'model': 'mg-alias', 'messages': []})
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'model_preflight_failed'
        assert mock.calls == []
        assert mock.loaded['scream-m5n'] == 'm5n-alias'


def test_gateway_start_failure_reports_load_failed_and_cools_down(tmp_path):
    config, paths = make_config(tmp_path, failure_cooldown_seconds=60)
    mock = GatewayMock()
    mock.fail_start = True
    keys = {name: paths[name].read_text() for name in paths}
    with TestClient(create_app(config, transport=httpx.MockTransport(mock.handler(keys)))) as client:
        response = client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + keys['gateway']},
                               json={'model': 'mg-alias', 'messages': []})
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'model_load_failed'
        assert mock.calls[0] == ('scream-m5n', 'stop')
        assert mock.calls[1][0] == 'scream-mg' and mock.calls[1][1] == 'start'
        calls_before = list(mock.calls)
        second = client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + keys['gateway']},
                             json={'model': 'mg-alias', 'messages': []})
        assert second.status_code == 503
        assert second.json()['error']['code'] == 'model_load_failed'
        assert int(second.headers['retry-after']) > 0
        assert mock.calls == calls_before


def test_lifecycle_disabled_preserves_offline_error(tmp_path):
    config, paths = make_config(tmp_path, lifecycle=False)
    mock = GatewayMock()
    keys = {name: paths[name].read_text() for name in paths}
    with TestClient(create_app(config, transport=httpx.MockTransport(mock.handler(keys)))) as client:
        response = client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + keys['gateway']},
                               json={'model': 'mg-alias', 'messages': []})
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'model_unavailable'
        assert mock.calls == []


class FakeResponse:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data if data is not None else {}
        self.text = json.dumps(self._data)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError('error', request=httpx.Request('GET', 'http://x'),
                                        response=httpx.Response(self.status_code))

    def json(self):
        return self._data


class FakeDashboardClient:
    def __init__(self, events):
        self.events = events
        self.loaded = {'scream-m5n': 'm5n-alias', 'scream-mg': None}
        self.health_ready = {'scream-m5n': True, 'scream-mg': True}
        self.controls = []
        self.gate = asyncio.Event()
        self.started = asyncio.Event()
        self.block_start = False

    async def get(self, url, headers=None, timeout=None):
        if url.endswith('/v1/models'):
            engine = 'scream-m5n' if ':18093' in url else 'scream-mg'
            alias = self.loaded[engine]
            return FakeResponse(200, {'data': [{'id': alias}] if alias else []})
        if url.endswith('/health'):
            engine = 'scream-m5n' if ':18093' in url else 'scream-mg'
            ready = self.loaded[engine] is not None and self.health_ready[engine]
            return FakeResponse(200 if ready else 503,
                                {'status': 'ok'} if ready else {'status': 'loading', 'loaded': False})
        if url.endswith('/slots'):
            return FakeResponse(200, [{'id': 0, 'is_processing': False}])
        if url.endswith('/api/engines'):
            return FakeResponse(200, {'controls_enabled': True,
                                      'items': [{'id': e, 'controls_available': True}
                                                for e in ('scream-m5n', 'scream-mg')]})
        raise AssertionError(url)

    async def post(self, url, headers=None, json=None, timeout=None):
        engine = url.split('/')[5]
        action = json['action']
        self.controls.append((engine, action))
        if action == 'start' and self.block_start:
            self.started.set()
            await self.gate.wait()
        if action == 'stop':
            self.loaded[engine] = None
        elif action == 'start':
            self.loaded[engine] = 'm5n-alias' if engine == 'scream-m5n' else 'mg-alias'
        return FakeResponse(200, {'accepted': True, 'operation': action})


def fake_config(tmp_path, **overrides):
    config, paths = make_config(tmp_path)
    lifecycle_data = config.lifecycle.model_dump()
    lifecycle_data.update(overrides)
    return LifecycleConfig.model_validate(lifecycle_data), paths


def make_lifecycle(tmp_path, client=None, **overrides):
    cfg, paths = fake_config(tmp_path, **overrides)
    keys = {name: paths[name].read_text() for name in paths}
    client = client or FakeDashboardClient(None)
    lifecycle = ModelLifecycle(
        cfg,
        models={alias: (model.engine, model.name) for alias, model in {
            'm5n-alias': type('M', (), {'engine': 'scream-m5n', 'name': 'M5N'})(),
            'mg-alias': type('M', (), {'engine': 'scream-mg', 'name': 'MG'})(),
        }.items()},
        upstreams={'scream-m5n': ('http://127.0.0.1:18093', keys['m5n']),
                   'scream-mg': ('http://127.0.0.1:18094', keys['mg'])},
        client=client,
        telemetry=None,
        api_token=keys['dashboard_api'],
        control_token=keys['engine_control'],
    )
    return lifecycle, client


def test_single_flight_waiters_and_switching_rejection(tmp_path):
    async def scenario():
        client = FakeDashboardClient(None)
        client.block_start = True
        lifecycle, _ = make_lifecycle(tmp_path, client=client, max_waiters=2)
        first = asyncio.create_task(lifecycle.admit('mg-alias', 'scream-mg'))
        await asyncio.wait_for(client.started.wait(), 2)
        second = asyncio.create_task(lifecycle.admit('mg-alias', 'scream-mg'))
        await asyncio.sleep(0)
        third = await lifecycle.admit('mg-alias', 'scream-mg')
        assert third.error.code == 'model_loading'
        other = await lifecycle.admit('m5n-alias', 'scream-m5n')
        assert other.error.code == 'model_switching'
        assert client.controls == [('scream-m5n', 'stop'), ('scream-mg', 'start')]
        client.gate.set()
        results = await asyncio.gather(first, second)
        assert all(result.error is None for result in results)
        assert client.controls == [('scream-m5n', 'stop'), ('scream-mg', 'start')]
        assert lifecycle.status()['last_success_engine'] == 'scream-mg'
        await lifecycle.close()

    asyncio.run(scenario())


def test_client_disconnect_does_not_cancel_switch(tmp_path):
    async def scenario():
        client = FakeDashboardClient(None)
        client.block_start = True
        lifecycle, _ = make_lifecycle(tmp_path, client=client)
        first = asyncio.create_task(lifecycle.admit('mg-alias', 'scream-mg'))
        await asyncio.wait_for(client.started.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert lifecycle._switch is not None
        task = lifecycle._switch.task
        client.gate.set()
        await task
        assert lifecycle._switch is None
        admitted = await lifecycle.admit('mg-alias', 'scream-mg')
        assert admitted.error is None
        assert client.controls == [('scream-m5n', 'stop'), ('scream-mg', 'start')]
        await lifecycle.close()

    asyncio.run(scenario())


def test_load_timeout_stops_target_and_sets_failure_cooldown(tmp_path):
    async def scenario():
        client = FakeDashboardClient(None)

        class NeverReady(FakeDashboardClient):
            async def post(self, url, headers=None, json=None, timeout=None):
                engine = url.split('/')[5]
                action = json['action']
                self.controls.append((engine, action))
                if action == 'stop':
                    self.loaded[engine] = None
                return FakeResponse(200, {'accepted': True, 'operation': action})
        client = NeverReady(None)
        lifecycle, _ = make_lifecycle(tmp_path, client=client,
                                      load_timeout_seconds=1,
                                      failure_cooldown_seconds=60,
                                      rollback_on_failure=False)
        admitted = await lifecycle.admit('mg-alias', 'scream-mg')
        assert admitted.error.code == 'model_load_failed'
        assert client.controls == [('scream-m5n', 'stop'), ('scream-mg', 'start'),
                                   ('scream-mg', 'stop')]
        second = await lifecycle.admit('mg-alias', 'scream-mg')
        assert second.error.code == 'model_load_failed'
        assert second.error.retry_after > 0
        await lifecycle.close()

    asyncio.run(scenario())


def test_missing_required_path_and_low_ram_do_not_stop_current(tmp_path):
    missing = tmp_path / 'missing-model.gguf'
    models = {
        'm5n-alias': {'min_free_ram_gb': 0, 'min_free_disk_gb': 0},
        'mg-alias': {'min_free_ram_gb': 0, 'min_free_disk_gb': 0,
                     'required_paths': [str(missing)]},
    }
    config, paths = make_config(tmp_path, models=models)
    mock = GatewayMock()
    keys = {name: paths[name].read_text() for name in paths}
    with TestClient(create_app(config, transport=httpx.MockTransport(mock.handler(keys)))) as client:
        response = client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + keys['gateway']},
                               json={'model': 'mg-alias', 'messages': []})
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'model_preflight_failed'
        assert mock.calls == []
        assert mock.loaded['scream-m5n'] == 'm5n-alias'

    models = {
        'm5n-alias': {'min_free_ram_gb': 60, 'min_free_disk_gb': 0},
        'mg-alias': {'min_free_ram_gb': 116, 'min_free_disk_gb': 0},
    }
    config, paths = make_config(tmp_path, models=models)
    (tmp_path / 'meminfo').write_text(
        'MemTotal: 132000000 kB\nMemAvailable: 1000000 kB\n')
    mock = GatewayMock()
    keys = {name: paths[name].read_text() for name in paths}
    with TestClient(create_app(config, transport=httpx.MockTransport(mock.handler(keys)))) as client:
        response = client.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + keys['gateway']},
                               json={'model': 'mg-alias', 'messages': []})
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'model_preflight_failed'
        assert mock.calls == []
        assert mock.loaded['scream-m5n'] == 'm5n-alias'


def test_health_not_ready_waits_and_already_loaded_alias_reports_loading(tmp_path):
    async def scenario():
        client = FakeDashboardClient(None)
        client.health_ready['scream-m5n'] = False
        lifecycle, _ = make_lifecycle(tmp_path, client=client)
        admitted = await lifecycle.admit('m5n-alias', 'scream-m5n')
        assert admitted.error.code == 'model_loading'
        assert client.controls == []
        client.health_ready['scream-m5n'] = True
        client.health_ready['scream-mg'] = False
        task = asyncio.create_task(lifecycle.admit('mg-alias', 'scream-mg'))
        await asyncio.sleep(0.2)
        assert not task.done()
        assert lifecycle.status()['phase'] == 'loading'
        client.health_ready['scream-mg'] = True
        admitted = await asyncio.wait_for(task, 3)
        assert admitted.error is None
        await lifecycle.close()

    asyncio.run(scenario())


def test_recent_completion_grace_blocks_switch(tmp_path):
    async def scenario():
        class Row:
            engine = 'scream-m5n'
            started_at = 0.0
            duration_ms = 0.0

        class Telemetry:
            recent = []
            def active_count_for(self, engine):
                return 0

        telemetry = Telemetry()
        import time
        row = Row()
        row.started_at = time.time() - 0.2
        row.duration_ms = 100
        telemetry.recent = [row]
        client = FakeDashboardClient(None)
        lifecycle, _ = make_lifecycle(tmp_path, client=client, idle_grace_seconds=10)
        lifecycle.telemetry = telemetry
        admitted = await lifecycle.admit('mg-alias', 'scream-mg')
        assert admitted.error.code == 'model_busy'
        assert client.controls == []

    asyncio.run(scenario())


def test_failed_start_rolls_back_old_engine(tmp_path):
    async def scenario():
        class FailTargetStart(FakeDashboardClient):
            async def post(self, url, headers=None, json=None, timeout=None):
                engine = url.split('/')[5]
                action = json['action']
                self.controls.append((engine, action))
                if action == 'start' and engine == 'scream-mg':
                    return FakeResponse(503, {'detail': 'refused'})
                if action == 'stop':
                    self.loaded[engine] = None
                elif action == 'start':
                    self.loaded[engine] = 'm5n-alias' if engine == 'scream-m5n' else 'mg-alias'
                return FakeResponse(200, {'accepted': True, 'operation': action})

        client = FailTargetStart(None)
        lifecycle, _ = make_lifecycle(
            tmp_path, client=client, start_retry_timeout_seconds=1,
            failure_cooldown_seconds=60, rollback_on_failure=True)
        admitted = await lifecycle.admit('mg-alias', 'scream-mg')
        assert admitted.error.code == 'model_load_failed'
        assert 'restored' in admitted.error.message.lower()
        assert client.loaded['scream-m5n'] == 'm5n-alias'
        assert client.controls[0] == ('scream-m5n', 'stop')
        assert client.controls[-1] == ('scream-m5n', 'start')
        await lifecycle.close()

    asyncio.run(scenario())


def test_status_file_updates_waiters_and_elapsed(tmp_path):
    async def scenario():
        client = FakeDashboardClient(None)
        client.block_start = True
        lifecycle, _ = make_lifecycle(
            tmp_path, client=client, max_waiters=3, switch_cooldown_seconds=30)
        await lifecycle.start()
        first = asyncio.create_task(lifecycle.admit('mg-alias', 'scream-mg'))
        await asyncio.wait_for(client.started.wait(), 2)
        second = asyncio.create_task(lifecycle.admit('mg-alias', 'scream-mg'))
        await asyncio.sleep(0.2)
        snapshot = json.loads((tmp_path / 'model-lifecycle.json').read_text())
        assert snapshot['switching'] is True
        assert snapshot['waiters'] == 2
        await asyncio.sleep(1.2)
        snapshot = json.loads((tmp_path / 'model-lifecycle.json').read_text())
        assert snapshot['elapsed_seconds'] >= 1
        client.gate.set()
        results = await asyncio.gather(first, second)
        assert all(result.error is None for result in results)
        snapshot = json.loads((tmp_path / 'model-lifecycle.json').read_text())
        assert snapshot['phase'] == 'idle'
        assert snapshot['waiters'] == 0
        assert snapshot['cooldown_seconds'] > 0
        await lifecycle.close()

    asyncio.run(scenario())


def test_startup_restores_history_and_reconciles_loaded_engine(tmp_path):
    async def scenario():
        config, _ = fake_config(tmp_path)
        config.status_file.write_text(json.dumps({
            'last_success_engine': 'scream-mg',
            'last_outcome': {
                'code': 'ok', 'message': 'Loaded mg-alias',
                'target_model': 'mg-alias', 'finished_at': 1.0,
            },
        }))
        lifecycle, _ = make_lifecycle(tmp_path)
        assert lifecycle.status()['last_success_engine'] == 'scream-mg'
        assert lifecycle.status()['last_outcome']['code'] == 'ok'
        await lifecycle.reconcile()
        assert lifecycle.status()['last_success_engine'] == 'scream-m5n'
        assert lifecycle.status()['last_outcome']['target_model'] == 'm5n-alias'
        assert lifecycle.status()['phase'] == 'idle'
        await lifecycle.close()

    asyncio.run(scenario())


def test_cooldown_error_is_per_target(tmp_path):
    import time

    async def scenario():
        lifecycle, _ = make_lifecycle(tmp_path, failure_cooldown_seconds=60)
        lifecycle._cooldown_until = time.monotonic() + 60
        lifecycle._last_error = LifecycleError(503, 'model_load_failed', 'mg failed')
        lifecycle._last_error_alias = 'mg-alias'
        same = lifecycle._cooldown_error('mg-alias')
        other = lifecycle._cooldown_error('m5n-alias')
        assert same.code == 'model_load_failed'
        assert other.code == 'model_switch_cooldown'
        await lifecycle.close()

    asyncio.run(scenario())
