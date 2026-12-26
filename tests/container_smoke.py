"""Local container acceptance test; never connects to the Ubuntu server."""
import json
import os
import secrets
import subprocess
import time
import urllib.error
import urllib.request
import uuid


def main():
    name = "p100-smoke-" + uuid.uuid4().hex[:10]
    volume = name + "-data"
    image = os.getenv("LAB_TEST_IMAGE", "p100-lab:phase1")
    token = secrets.token_urlsafe(48)
    env = {**os.environ, "LAB_API_TOKEN": token}

    def docker(*args):
        return subprocess.check_output(["docker", *args], env=env, text=True).strip()

    def start():
        docker("run", "-d", "--name", name, "--read-only", "--cap-drop=ALL",
               "--security-opt=no-new-privileges:true", "--tmpfs", "/tmp",
               "-p", "127.0.0.1::8000", "-e", "LAB_API_TOKEN", "-e", "LAB_TELEMETRY=mock",
               "-v", volume + ":/data", image)
        port = docker("port", name, "8000/tcp").rsplit(":", 1)[1]
        url = "http://127.0.0.1:" + port
        for _ in range(80):
            try:
                urllib.request.urlopen(url + "/healthz", timeout=2).close()
                return url
            except (OSError, urllib.error.URLError):
                time.sleep(0.25)
        raise RuntimeError("Container did not become ready")

    def request(path, body=None, authenticated=True):
        headers = {"Authorization": "Bearer " + token} if authenticated else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url + path, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            response = urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            content = response.read()
            return response.status, response.headers, content

    try:
        url = start()
        status, headers, body = request("/", authenticated=False)
        assert status == 200 and b"<html" in body
        assert headers["X-Frame-Options"] == "DENY"
        for path in ("system", "system/stream", "inference/stream", "engines", "models", "fan-controls"):
            assert request("/api/" + path, authenticated=False)[0] == 401
        for path in ("benchmarks", "benchmark-presets", "benchmark-jobs", "native-benchmarks", "model-presets"):
            assert request("/api/" + path, authenticated=False)[0] == 404
        system = json.loads(request("/api/system")[2])
        assert system["mode"] == "mock" and system["controls_enabled"] is False
        fans = system["fans"]
        assert fans["source"] == "mock" and fans["controls_enabled"] is False
        assert fans["devices"][0]["rpm"] == 4200
        engine_rows = json.loads(request("/api/engines")[2])
        assert engine_rows["controls_enabled"] is False
        assert [row["id"] for row in engine_rows["items"]] == [
            "scream", "scream-512k", "scream-q4e", "everflow", "scream-m5n", "scream-mg", "scream-ds41"]
        models = json.loads(request("/api/models")[2])
        assert models["items"] == [] and models["presets"] == []
        assert json.loads(request("/api/fan-controls")[2]) == {
            "enabled": False, "available": False, "channels": {}}
        assert request("/api/engines/scream-m5n/control", {"action": "start"})[0] == 403
        # Real HTTP streaming through the production image, not a buffered test client.
        stream_request = urllib.request.Request(url + '/api/system/stream',
                                               headers={'Authorization': 'Bearer ' + token})

        def next_sample(response):
            for _ in range(30):
                line = response.readline()
                assert line, 'Stream ended before a sample'
                if line.startswith(b'data: '):
                    value = json.loads(line[6:])
                    assert value['telemetry_stream'] is True
                    assert value['sample_age_ms'] < 3000
                    assert value['controls_enabled'] is False
                    assert value['fans']['source'] == 'mock'
                    assert value['fans']['controls_enabled'] is False
                    return value
            raise AssertionError('Stream did not deliver telemetry')

        with urllib.request.urlopen(stream_request, timeout=10) as first, \
                urllib.request.urlopen(stream_request, timeout=10) as second:
            assert first.headers['Content-Type'].startswith('text/event-stream')
            assert first.headers['Cache-Control'] == 'no-store'
            assert first.headers['X-Accel-Buffering'] == 'no'
            a, b = next_sample(first), next_sample(second)
            assert a['sample_sequence'] == b['sample_sequence']
            c, d = next_sample(first), next_sample(second)
            assert c['sample_sequence'] == d['sample_sequence'] > a['sample_sequence']
            assert c['sampled_at'] == d['sampled_at']
        assert docker("exec", name, "id", "-u") == "10001"
        info = json.loads(docker("inspect", name))[0]
        assert info["Config"]["User"] == "10001:10001"
        assert info["HostConfig"]["ReadonlyRootfs"] is True
        assert any(option.startswith("no-new-privileges") for option in (info["HostConfig"]["SecurityOpt"] or []))
        print("Container smoke passed: static dashboard, authenticated API, mock telemetry stream, removed feature routes absent, non-root read-only container.")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        subprocess.run(["docker", "volume", "rm", volume], capture_output=True)


if __name__ == "__main__":
    main()
