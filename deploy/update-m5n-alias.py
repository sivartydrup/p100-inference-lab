#!/usr/bin/env python3
"""Administrator alias updater for the 1M Scream M5N gateway model.

Renames the legacy gateway model ID
`scream-m5n-nemochonk-nano-95b-a7b-256k` to
`scream-m5n-nemochonk-nano-95b-a7b-1m` in the engine profile, user unit,
sealed host agent entry and gateway routes, then restarts the M5N engine,
engine agent and gateway. Writes backups and result.json under
/opt/p100-lab-m5n-alias-* and restores the prior configuration on failure.
"""
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request

HOME = Path('/home/trav')
LAB = HOME / 'p100-inference-lab'
DATA = HOME / 'inference/scream-m5n-256k'
PROFILE = DATA / 'profile.json'
UNIT = HOME / '.config/systemd/user/p100-lab-scream-m5n.service'
ROUTES = HOME / '.config/p100-gateway/routes.json'
GATEWAY_UNIT = HOME / '.config/systemd/user/p100-inference-gateway.service'
AGENT_UNIT = Path('/etc/systemd/system/p100-lab-engine-agent.service')
AGENT_UNIT_NAME = 'p100-lab-engine-agent.service'
GATEWAY_UNIT_NAME = 'p100-inference-gateway.service'
ENGINE = 'scream-m5n'
OLD_ALIAS = 'scream-m5n-nemochonk-nano-95b-a7b-256k'
ALIAS = 'scream-m5n-nemochonk-nano-95b-a7b-1m'
LABEL = 'Mistral 5 Nano 95B A7B 1M (Scream M5N)'
QUANT = 'UD-Q8_K_XL'
PORT = 8093
CONTEXT = 1048576
MAX_OUTPUT = 32768
MODEL_SHARDS = ('NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00001-of-00002.gguf',
                'NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00002-of-00002.gguf')
MODEL_SIZES = (49963182176, 8061577568)
MMPROJ = 'mmproj-F16.gguf'
MMPROJ_SIZE = 3339516384
DASHBOARD_URL = 'http://192.168.0.188:3000'
GATEWAY_URL = 'http://192.168.0.188:8090'
API_TOKEN = LAB / 'secrets' / 'api_token.txt'
AGENT_SOCKET = Path('/run/p100-lab-engine-agent/agent.sock')
LIFECYCLE_STATUS = Path('/var/lib/p100-inference-telemetry/model-lifecycle.json')
TELEMETRY = Path('/var/lib/p100-inference-telemetry/requests.json')


def run(*args, timeout=180, cwd=None, check=True):
    return subprocess.run([str(arg) for arg in args], check=check, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          cwd=cwd, timeout=timeout).stdout


def user(*args, timeout=180):
    return run('runuser', '-u', 'trav', '--', 'env', 'HOME=/home/trav',
               'XDG_RUNTIME_DIR=/run/user/1000',
               'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus',
               *args, timeout=timeout)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def write(path, data, uid, gid, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_preserving(path, data):
    info = path.stat()
    write(path, data, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))


def eventually(check, seconds=120, label='condition'):
    deadline = time.monotonic() + seconds
    last = None
    while True:
        try:
            return check()
        except Exception as error:
            last = error
            if time.monotonic() >= deadline:
                raise RuntimeError(f'Timed out waiting for {label}: {last}') from None
            time.sleep(0.5)


def systemd_execstart(unit_text):
    line = next((line.split('=', 1)[1] for line in unit_text.splitlines()
                 if line.startswith('ExecStart=')), None)
    if line is None:
        raise RuntimeError('Unit has no ExecStart')
    return shlex.split(line.replace('%h', str(HOME)).replace('%%', '%'))


def wrapper_backend(wrapper_text):
    match = re.search(r"sys\.path\.insert\(\s*0\s*,\s*'([^']+)'\s*\)", wrapper_text)
    if not match:
        raise RuntimeError('Cannot locate runtime source path in agent wrapper')
    return Path(match.group(1))


def discover_agent_runtime():
    tokens = systemd_execstart(AGENT_UNIT.read_text())
    config_index = tokens.index('--config')
    agent_config = Path(tokens[config_index + 1])
    agent_python = tokens[0]
    agent_wrapper = next(Path(token) for token in tokens[1:] if token.endswith('/agent.py'))
    agent_backend = wrapper_backend(agent_wrapper.read_text())
    info = agent_config.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022):
        raise RuntimeError('Agent configuration must be root-owned and not writable by the engine account')
    return {'agent_config': agent_config, 'agent_python': agent_python,
            'agent_backend': agent_backend}


def discover_gateway_runtime():
    tokens = systemd_execstart(GATEWAY_UNIT.read_text())
    config_index = tokens.index('--config')
    python = tokens[0]
    launcher = next((Path(token) for token in tokens[1:config_index] if token.endswith('.py')), None)
    backend = None
    if launcher is not None:
        candidate = launcher.parent / 'source' / 'backend'
        if (candidate / 'lab' / 'inference_gateway.py').is_file():
            backend = candidate
        else:
            text = launcher.read_text()
            if 'Path(__file__).resolve().parent' in text:
                candidate = launcher.parent
                if (candidate / 'lab' / 'inference_gateway.py').is_file():
                    backend = candidate
    if backend is None:
        raise RuntimeError('Cannot locate gateway source path from the user unit')
    return {'python': python, 'backend': backend}


def user_unit_state(unit):
    out = user('systemctl', '--user', 'show', unit, '-p', 'ActiveState', '-p', 'MainPID')
    return dict(line.split('=', 1) for line in out.splitlines() if '=' in line)


def system_unit_active(unit):
    return run('systemctl', 'is-active', unit, timeout=30).strip() == 'active'


def http_json(url, token=None, timeout=10):
    headers = {'Authorization': 'Bearer ' + token, 'Accept-Encoding': 'identity'} if token else {}
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def route_key():
    return Path(json.loads(ROUTES.read_text())['key_file']).read_text().strip()


def gateway_json(path):
    return http_json(GATEWAY_URL + path, route_key())


def dashboard_json(path):
    return http_json(DASHBOARD_URL + path, API_TOKEN.read_text().strip())


def serving_profile(alias):
    return {'alias': alias, 'quantization': QUANT, 'context': CONTEXT,
            'max_output': MAX_OUTPUT, 'reasoning': True, 'vision': True}


def check_engine_models(alias):
    key = (DATA / 'inference-key').read_text().strip()
    payload = http_json(f'http://127.0.0.1:{PORT}/v1/models', key)
    rows = payload.get('data', [])
    ids = [row.get('id') for row in rows]
    if ids != [alias]:
        raise RuntimeError(f'Upstream reports unexpected model IDs: {ids}')
    row = rows[0]
    status = row.get('status')
    if isinstance(status, dict) and status.get('value') == 'unloaded':
        raise RuntimeError('Engine is still loading')
    meta = row.get('meta') or {}
    if meta.get('n_ctx') != CONTEXT:
        raise RuntimeError(f'Upstream reports unexpected context: {meta.get("n_ctx")!r}')


def wait_engine_ready(alias, seconds=180):
    eventually(lambda: check_engine_models(alias), seconds=seconds,
               label=f'engine ready with {alias}')


def engine_guard(unit_name):
    return subprocess.run(
        ['runuser', '-u', 'trav', '--', 'env', 'HOME=/home/trav',
         'XDG_RUNTIME_DIR=/run/user/1000',
         'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus',
         '/bin/sh', str(HOME / '.config/p100-gateway/gpu-engine-idle.sh'), unit_name],
        check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)


def wait_engine_guard(unit_name, seconds=120):
    deadline = time.monotonic() + seconds
    last = ''
    while True:
        result = engine_guard(unit_name)
        if result.returncode == 0:
            return
        last = (result.stderr or result.stdout).strip()
        if time.monotonic() >= deadline:
            raise RuntimeError(f'Engine start preflight is not ready: {last}')
        time.sleep(1)


def restart_engine(unit_name):
    state = user_unit_state(unit_name).get('ActiveState')
    if state not in ('inactive', 'failed'):
        user('systemctl', '--user', 'stop', unit_name, timeout=90)
    eventually(lambda: user_unit_state(unit_name).get('ActiveState') in ('inactive', 'failed'),
               seconds=30, label='M5N engine stop')
    run('runuser', '-u', 'trav', '--', 'env', 'HOME=/home/trav',
        'XDG_RUNTIME_DIR=/run/user/1000',
        'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus',
        'systemctl', '--user', 'reset-failed', unit_name, timeout=30, check=False)
    wait_engine_guard(unit_name)
    user('systemctl', '--user', 'start', unit_name, timeout=60)
    eventually(lambda: user_unit_state(unit_name).get('ActiveState') == 'active',
               seconds=30, label='M5N engine start')


def check_lifecycle_idle():
    try:
        lifecycle = json.loads(LIFECYCLE_STATUS.read_text())
    except (OSError, ValueError):
        lifecycle = None
    if isinstance(lifecycle, dict) and lifecycle.get('switching') is True:
        raise RuntimeError('Model switch is in progress; retry after it finishes')
    try:
        telemetry = json.loads(TELEMETRY.read_text())
    except (OSError, ValueError):
        telemetry = None
    if isinstance(telemetry, dict) and telemetry.get('active_count', 0) != 0:
        raise RuntimeError('Active inference requests exist; retry after they finish')


def validate_profile():
    profile_info = PROFILE.lstat()
    data_info = DATA.lstat()
    if (not stat.S_ISREG(profile_info.st_mode) or profile_info.st_uid != 1000
            or stat.S_IMODE(profile_info.st_mode) & 0o077):
        raise RuntimeError('M5N profile must be a private trav-owned regular file')
    if data_info.st_uid != 1000 or stat.S_IMODE(data_info.st_mode) & 0o077:
        raise RuntimeError('M5N profile directory must be private and trav-owned')
    profile = json.loads(PROFILE.read_text())
    alias = profile.get('alias')
    if alias not in (OLD_ALIAS, ALIAS):
        raise RuntimeError('Unexpected M5N profile alias')
    if profile.get('family') != 'm5n' or profile.get('model_name') != alias:
        raise RuntimeError('Unexpected M5N profile identity')
    key = (DATA / 'inference-key').read_text().strip()
    if (profile.get('port') != PORT or profile.get('api_key') != key or len(key) < 32
            or profile.get('context') != CONTEXT or profile.get('max_output') != MAX_OUTPUT):
        raise RuntimeError('Unexpected M5N profile settings')
    model = Path(profile['model'])
    if model != DATA / 'models' / MODEL_SHARDS[0] or not model.is_file() or model.stat().st_size != MODEL_SIZES[0]:
        raise RuntimeError('Unexpected M5N model shard')
    shard2 = model.with_name(MODEL_SHARDS[1])
    if not shard2.is_file() or shard2.stat().st_size != MODEL_SIZES[1]:
        raise RuntimeError('Unexpected M5N second model shard')
    mmproj = Path(profile['mmproj'])
    if mmproj != DATA / 'models' / MMPROJ or not mmproj.is_file() or mmproj.stat().st_size != MMPROJ_SIZE:
        raise RuntimeError('Unexpected M5N projector')
    if profile.get('args') != ['--model', str(model), '--alias', alias, '--host', '127.0.0.1',
                               '--port', str(PORT), '-c', str(CONTEXT), '--mmproj', str(mmproj)]:
        raise RuntimeError('Unexpected M5N profile arguments')
    if (Path(profile['exe']) != HOME / 'inference/scream-m5n/engine-m5n/m5n' or not Path(profile['exe']).is_file()
            or Path(profile['tok']) != HOME / 'inference/scream-m5n/engine-m5n/serve/m5n_tok'
            or not Path(profile['tok']).is_file()
            or Path(profile['vis']) != HOME / 'inference/scream-m5n/engine-m5n/serve/m5n_vis'
            or not Path(profile['vis']).is_file()
            or Path(profile['run']) != HOME / 'inference/scream-m5n/engine-m5n/serve/run_server.sh'
            or not Path(profile['run']).is_file()
            or Path(profile['python']) != DATA / 'venv' / 'bin' / 'python'
            or not Path(profile['python']).is_file()):
        raise RuntimeError('Unexpected M5N runtime paths')
    if profile.get('vision') != {'exe': str(HOME / 'inference/scream-m5n/engine-m5n/serve/m5n_vis'),
                                 'mmproj': str(mmproj), 'model': str(model)}:
        raise RuntimeError('Unexpected M5N vision profile')
    updated = copy.deepcopy(profile)
    updated['alias'] = ALIAS
    updated['model_name'] = ALIAS
    arguments = list(updated['args'])
    arguments[arguments.index('--alias') + 1] = ALIAS
    updated['args'] = arguments
    return alias, (json.dumps(updated, indent=2) + '\n').encode()


def validate_unit(old_bytes, alias):
    info = UNIT.lstat()
    if (UNIT.parent != HOME / '.config/systemd/user' or not stat.S_ISREG(info.st_mode)
            or info.st_uid != 1000 or info.st_mode & 0o022):
        raise RuntimeError('M5N unit must be a private trav-owned regular file')
    text = old_bytes.decode()
    if ('Description=Scream P100 Mistral 5 Nano 95B A7B 1M inference' not in text
            or f'--alias {alias} ' not in text or text.count(alias) != 1
            or text.count('--alias ') != 1 or text.count('--model ') != 1
            or f' -c {CONTEXT} ' not in text or f'--port {PORT} ' not in text
            or '--model %h/inference/scream-m5n-256k/models/' + MODEL_SHARDS[0] not in text):
        raise RuntimeError('Unexpected M5N user unit contents')
    new_text = text.replace(f'--alias {alias} ', f'--alias {ALIAS} ', 1)
    return new_text.encode()


def validate_routes(old_bytes, alias):
    info = ROUTES.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 1000
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise RuntimeError('Gateway routes must be a private trav-owned regular file')
    routes = json.loads(old_bytes)
    if not isinstance(routes.get('models'), dict) or not isinstance(routes.get('lifecycle'), dict):
        raise RuntimeError('Unexpected gateway routes shape')
    other = ALIAS if alias == OLD_ALIAS else OLD_ALIAS
    if alias not in routes['models'] or other in routes['models']:
        raise RuntimeError('Gateway route does not contain exactly the expected M5N model ID')
    if routes['models'][alias] != {'engine': ENGINE, 'name': LABEL, 'context': CONTEXT,
                                   'max_output': MAX_OUTPUT, 'reasoning': True, 'vision': True}:
        raise RuntimeError('Unexpected M5N gateway model entry')
    lifecycle_models = routes['lifecycle'].get('models')
    if lifecycle_models is not None:
        if not isinstance(lifecycle_models, dict) or other in lifecycle_models:
            raise RuntimeError('Unexpected gateway lifecycle model keys')
        if set(lifecycle_models) - set(routes['models']):
            raise RuntimeError('Gateway lifecycle references unknown models')
    updated = copy.deepcopy(routes)
    updated['models'] = rename_key(routes['models'], alias, ALIAS)
    if lifecycle_models is not None and alias in lifecycle_models:
        updated['lifecycle']['models'] = rename_key(lifecycle_models, alias, ALIAS)
    if set(updated['lifecycle'].get('models', {})) - set(updated['models']):
        raise RuntimeError('Gateway lifecycle references unknown models')
    return (json.dumps(updated, indent=2) + '\n').encode()


def rename_key(mapping, old, new):
    result = {}
    for key, value in mapping.items():
        target = new if key == old else key
        if target in result:
            raise RuntimeError(f'Duplicate model key after rename: {target}')
        result[target] = value
    return result


def validate_agent_config(candidate, runtime, serving, unit_digest):
    validator = (
        "import json,sys\n"
        f"sys.path.insert(0, {str(runtime['agent_backend'])!r})\n"
        "from lab.engine_agent import AgentController\n"
        f"cfg=json.load(open({str(candidate)!r}))\n"
        "c=AgentController(cfg)\n"
        f"p=c.peers[{ENGINE!r}]\n"
        f"assert p.unit == {UNIT.name!r}\n"
        f"assert p.model_label == {LABEL!r}\n"
        f"assert p.profile == {serving!r}\n"
        f"assert p.digest == {unit_digest!r}\n"
        "print('agent config ok')\n"
    )
    run(runtime['agent_python'], '-I', '-c', validator, timeout=60)


def validate_gateway_config(candidate, runtime):
    validator = (
        "import sys\n"
        f"sys.path.insert(0, {str(runtime['backend'])!r})\n"
        "from pathlib import Path\n"
        "from lab.inference_gateway import Configuration, create_app\n"
        f"config = Configuration.model_validate_json(Path({str(candidate)!r}).read_text())\n"
        "create_app(config)\n"
        "print('gateway config ok')\n"
    )
    run(runtime['python'], '-I', '-c', validator, timeout=60)


def agent_status(agent_config_path):
    config = json.loads(Path(agent_config_path).read_text())
    token = Path(config['ipc_token_file']).read_text().strip()
    request = json.dumps({'token': token, 'operation': 'status', 'engine': ENGINE}).encode() + b'\n'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(8)
        connection.connect(str(AGENT_SOCKET))
        connection.sendall(request)
        with connection.makefile('rb') as stream:
            raw = stream.readline(32769)
    if len(raw) > 32768 or not raw.endswith(b'\n'):
        raise RuntimeError('Invalid agent reply')
    reply = json.loads(raw)
    if reply.get('ok') is not True or not isinstance(reply.get('result'), dict):
        raise RuntimeError('Agent refused status request')
    return reply['result']


def validate_agent(old_bytes, runtime, alias, old_unit_bytes, new_unit_bytes):
    agent = json.loads(old_bytes)
    if not isinstance(agent, dict) or set(agent) != {'ipc_token_file', 'engines'}:
        raise RuntimeError('Unexpected sealed agent configuration shape')
    engines = agent.get('engines')
    if not isinstance(engines, dict) or ENGINE not in engines:
        raise RuntimeError('Scream M5N is not configured in the sealed agent')
    entry = engines[ENGINE]
    expected_fields = {'unit_file', 'unit_sha256', 'endpoint', 'upstream_token_file',
                       'model_label', 'serving_profile'}
    if not isinstance(entry, dict) or not set(entry) <= expected_fields or 'serving_profile' not in entry:
        raise RuntimeError('Unexpected sealed agent M5N entry fields')
    if (entry.get('unit_file') != str(UNIT) or entry.get('endpoint') != f'http://127.0.0.1:{PORT}'
            or entry.get('upstream_token_file') != str(DATA / 'inference-key')
            or entry.get('model_label') != LABEL or entry.get('serving_profile') != serving_profile(alias)
            or entry.get('unit_sha256') != sha256(old_unit_bytes)):
        raise RuntimeError('Sealed agent M5N entry does not match the expected 1M profile')
    updated = copy.deepcopy(agent)
    updated['engines'][ENGINE]['unit_sha256'] = sha256(new_unit_bytes)
    updated['engines'][ENGINE]['serving_profile'] = serving_profile(ALIAS)
    return (json.dumps(updated, indent=2) + '\n').encode()


def verify_live(engine_active, agent_config_path, old_gateway_models, old_dashboard_rows):
    expected_serving = serving_profile(ALIAS)
    before_other_rows = {key: row for key, row in old_dashboard_rows.items() if key != ENGINE}
    before_other_models = {key: row for key, row in old_gateway_models.items()
                           if key not in (OLD_ALIAS, ALIAS)}

    if engine_active:
        eventually(lambda: check_engine_models(ALIAS), seconds=180,
                   label='renamed M5N engine')

    def check_gateway():
        payload = gateway_json('/v1/models')
        rows = {row['id']: row for row in payload.get('data', [])}
        if OLD_ALIAS in rows:
            raise RuntimeError('Gateway still lists the legacy M5N model ID')
        row = rows.get(ALIAS)
        if row is None:
            raise RuntimeError('Gateway does not list the renamed M5N model ID')
        if (row.get('name') != LABEL or row.get('engine') != ENGINE
                or row.get('max_model_len') != CONTEXT
                or (row.get('limits') or {}).get('max_output_tokens') != MAX_OUTPUT
                or row.get('reasoning') is not True
                or row.get('available') is not engine_active
                or bool(row.get('loaded')) is not engine_active
                or row.get('loading') is True):
            raise RuntimeError(f'Gateway M5N model metadata is stale: {row}')
        others = {key: value for key, value in rows.items() if key not in (OLD_ALIAS, ALIAS)}
        if set(others) != set(before_other_models):
            raise RuntimeError('Gateway model list changed beyond the M5N rename')
        for key, old_row in before_other_models.items():
            for field in ('name', 'engine', 'max_model_len', 'limits', 'reasoning',
                          'architecture', 'supported_endpoint_types'):
                if others[key].get(field) != old_row.get(field):
                    raise RuntimeError(f'Gateway model {key} changed field {field}')
        lifecycle = gateway_json('/api/model-lifecycle')
        if lifecycle.get('enabled') is not True or lifecycle.get('switching') is not False:
            raise RuntimeError('Gateway lifecycle is not idle after the rename')
        if engine_active and (lifecycle.get('last_outcome') or {}).get('target_model') != ALIAS:
            raise RuntimeError('Gateway lifecycle did not recognize the renamed model')
        return payload

    eventually(check_gateway, seconds=100, label='renamed gateway model')

    def check_agent():
        status = agent_status(agent_config_path)
        if (status.get('configured_model') != LABEL or status.get('serving_profile') != expected_serving
                or status.get('unit') != UNIT.name or status.get('controls_available') is not True):
            raise RuntimeError('Engine agent does not show the renamed M5N profile')
        if engine_active:
            if status.get('ready') is not True or status.get('model') != ALIAS:
                raise RuntimeError('Engine agent does not show M5N ready under the new ID')
        elif status.get('ready') is not False:
            raise RuntimeError('Engine agent unexpectedly reports M5N ready while stopped')

    eventually(check_agent, seconds=120, label='engine agent M5N status')

    def check_dashboard():
        payload = dashboard_json('/api/engines')
        rows = {row['id']: row for row in payload.get('items', [])}
        if set(rows) != set(old_dashboard_rows):
            raise RuntimeError('Dashboard engine list changed')
        row = rows.get(ENGINE)
        if row is None or row.get('unit') != UNIT.name or row.get('configured_model') != LABEL:
            raise RuntimeError('Dashboard does not show the updated M5N metadata')
        if row.get('serving_profile') != expected_serving or row.get('controls_available') is not True:
            raise RuntimeError('Dashboard does not show the renamed M5N profile')
        if engine_active:
            if (row.get('state') != 'active' or row.get('ready') is not True
                    or row.get('model') != ALIAS
                    or (row.get('runtime') or {}).get('context') != CONTEXT):
                raise RuntimeError('Dashboard does not show M5N ready with 1M context')
        elif row.get('ready') is not False:
            raise RuntimeError('Dashboard unexpectedly reports M5N ready while stopped')
        for engine_id, old_row in before_other_rows.items():
            current = rows[engine_id]
            if old_row.get('state') == 'unavailable' or current.get('state') == 'unavailable':
                continue
            for field in ('unit', 'configured_model', 'serving_profile', 'boot_enabled',
                          'boot_state', 'controls_available'):
                if current.get(field) != old_row.get(field):
                    raise RuntimeError(f'Existing engine {engine_id} changed field {field}')

    eventually(check_dashboard, seconds=120, label='dashboard M5N metadata')


def main():
    if os.geteuid() != 0:
        sys.exit('Run this updater with sudo python3.')
    with (LAB / '.deployment.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_lifecycle_idle()

        runtime = discover_agent_runtime()
        gateway_runtime = discover_gateway_runtime()
        agent_config_path = runtime['agent_config']

        old_unit_bytes = UNIT.read_bytes()
        old_routes_bytes = ROUTES.read_bytes()
        old_agent_bytes = agent_config_path.read_bytes()

        profile_alias, new_profile_bytes = validate_profile()
        new_unit_bytes = validate_unit(old_unit_bytes, profile_alias)
        new_routes_bytes = validate_routes(old_routes_bytes, profile_alias)
        new_agent_bytes = validate_agent(old_agent_bytes, runtime, profile_alias,
                                         old_unit_bytes, new_unit_bytes)

        gateway_active = user_unit_state(GATEWAY_UNIT_NAME).get('ActiveState')
        if gateway_active != 'active':
            raise RuntimeError('Gateway service must be active before the alias update')
        engine_state = user_unit_state(UNIT.name)
        engine_active = engine_state.get('ActiveState') in ('active', 'activating', 'failed')
        gateway_models = {row['id']: row for row in gateway_json('/v1/models').get('data', [])}
        dashboard = dashboard_json('/api/engines')
        dashboard_rows = {row['id']: row for row in dashboard.get('items', [])}
        if ENGINE not in dashboard_rows:
            raise RuntimeError('Dashboard does not list M5N before the alias update')

        if profile_alias == ALIAS:
            verify_live(engine_active, agent_config_path, gateway_models, dashboard_rows)
            print(f'{ALIAS} is already configured; no changes made.', flush=True)
            return

        release = Path(tempfile.mkdtemp(prefix='p100-lab-m5n-alias-', dir='/opt'))
        release.chmod(0o755)
        backup = release / 'backup'
        backup.mkdir(mode=0o700)
        snapshot = {}
        for path in (PROFILE, UNIT, ROUTES, agent_config_path):
            info = path.stat()
            snapshot[path] = (path.read_bytes(), info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
            (backup / path.name).write_bytes(snapshot[path][0])
            (backup / path.name).chmod(0o600)

        profile_candidate = release / 'profile.json'
        profile_candidate.write_bytes(new_profile_bytes)
        profile_candidate.chmod(0o600)
        routes_candidate = release / 'routes.json'
        routes_candidate.write_bytes(new_routes_bytes)
        routes_candidate.chmod(0o600)
        agent_candidate = release / 'agent-config.json'
        agent_candidate.write_bytes(new_agent_bytes)
        agent_candidate.chmod(0o600)
        validate_gateway_config(routes_candidate, gateway_runtime)
        validate_agent_config(agent_candidate, runtime, serving_profile(ALIAS),
                              sha256(new_unit_bytes))

        changed = []
        engine_restarted = False
        agent_restarted = False
        gateway_restarted = False
        try:
            write_preserving(PROFILE, new_profile_bytes)
            changed.append(PROFILE)
            write_preserving(UNIT, new_unit_bytes)
            changed.append(UNIT)
            write_preserving(ROUTES, new_routes_bytes)
            changed.append(ROUTES)
            write_preserving(agent_config_path, new_agent_bytes)
            changed.append(agent_config_path)
            user('systemctl', '--user', 'daemon-reload', timeout=60)

            if engine_active:
                engine_restarted = True
                restart_engine(UNIT.name)
                wait_engine_ready(ALIAS, seconds=180)

            agent_restarted = True
            run('systemctl', 'restart', AGENT_UNIT_NAME, timeout=60)
            eventually(lambda: system_unit_active(AGENT_UNIT_NAME) and AGENT_SOCKET.exists(),
                       seconds=120, label='engine agent restart')

            gateway_restarted = True
            user('systemctl', '--user', 'restart', GATEWAY_UNIT_NAME, timeout=60)
            eventually(lambda: user_unit_state(GATEWAY_UNIT_NAME).get('ActiveState') == 'active'
                       and gateway_json('/v1/models'), seconds=60, label='gateway restart')

            verify_live(engine_active, agent_config_path, gateway_models, dashboard_rows)
            if OLD_ALIAS in ROUTES.read_text():
                raise RuntimeError('Legacy model ID remains in gateway routes')
            print(f'Renamed M5N gateway model ID to {ALIAS}; backup: {release}', flush=True)
        except BaseException as error:
            diagnostic = f'{type(error).__name__}: {error}\n'
            if isinstance(error, subprocess.CalledProcessError):
                diagnostic += (error.stdout or '') + '\n' + (error.stderr or '') + '\n'
            (backup / 'failure.txt').write_text(diagnostic)
            print('Update failed; restoring previous configuration.', flush=True)
            try:
                for path, (content, uid, gid, mode) in snapshot.items():
                    write(path, content, uid, gid, mode)
                user('systemctl', '--user', 'daemon-reload', timeout=60)
                if engine_restarted:
                    restart_engine(UNIT.name)
                    wait_engine_ready(profile_alias, seconds=180)
                if agent_restarted:
                    run('systemctl', 'restart', AGENT_UNIT_NAME, timeout=60)
                    eventually(lambda: system_unit_active(AGENT_UNIT_NAME) and AGENT_SOCKET.exists()
                               and agent_status(agent_config_path).get('serving_profile')
                               == serving_profile(profile_alias),
                               seconds=120, label='engine agent rollback restart')
                if gateway_restarted:
                    user('systemctl', '--user', 'restart', GATEWAY_UNIT_NAME, timeout=60)
                    eventually(lambda: user_unit_state(GATEWAY_UNIT_NAME).get('ActiveState') == 'active'
                               and profile_alias in {row['id'] for row in
                                                     gateway_json('/v1/models').get('data', [])},
                               seconds=60, label='gateway rollback restart')
                print(f'Previous configuration restored; backup: {release}', flush=True)
            except Exception as rollback_error:
                (backup / 'rollback-failure.txt').write_text(
                    f'{type(rollback_error).__name__}: {rollback_error}\n')
                print(f'Rollback requires inspection. Backup: {release}', flush=True)
            raise
        finally:
            try:
                (backup / 'result.json').write_text(json.dumps({
                    'engine': ENGINE, 'old_alias': OLD_ALIAS, 'alias': ALIAS,
                    'backup': str(backup), 'changed': bool(changed)}, indent=2) + '\n')
            except OSError:
                pass


if __name__ == '__main__':
    main()
