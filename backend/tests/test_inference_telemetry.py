import json
import time

from fastapi.testclient import TestClient

from lab.inference_telemetry import RequestTelemetry, ResponseObserver, publish
from lab.main import create_app


def test_request_snapshot_reaches_dashboard_and_expires(tmp_path):
    collector = RequestTelemetry()
    request = collector.begin('kmic', 'model')
    observer = ResponseObserver(request, streaming=True)
    observer.feed(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\r\n\r\n')
    assert request.summary.status == 'awaiting_output'
    observer.feed(b'data: {"choices":[{"delta":{"content":"pri')
    observer.feed(b'vate"}}]}\r\n\r\n')
    file = tmp_path / 'requests.json'
    publish(file, collector.snapshot())
    token = 'token' * 8
    with TestClient(create_app({'token': token, 'db': tmp_path / 'lab.sqlite',
                                'inference_telemetry_file': file})) as client:
        assert client.get('/api/engines').status_code == 401
        headers = {'Authorization': 'Bearer ' + token}
        live = client.get('/api/engines', headers=headers).json()['requests']
        assert live['active_count'] == 1
        assert live['active'][0]['status'] == 'responding'
        assert live['active'][0]['prompt_tokens'] is None
        assert 'private' not in file.read_text()

        observer.feed(b'data: {"timings":{"prompt_n":7,"predicted_n":2,"prompt_per_second":0}}\n')
        collector.finish(request, 'interrupted')
        collector.finish(request, 'completed')
        ended = json.loads(collector.snapshot())
        assert ended['active_count'] == 0
        assert ended['recent'][0]['status'] == 'interrupted'
        assert ended['recent'][0]['prompt_tokens'] == 7 and ended['recent'][0]['prefill_tokens_per_second'] == 0

        ended['sampled_at'] = time.time() - 30
        publish(file, json.dumps(ended))
        assert client.get('/api/engines', headers=headers).json()['requests'] == {'state': 'unavailable'}
