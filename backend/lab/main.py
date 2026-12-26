import hmac
import asyncio
import json
import os
from .inference_telemetry import read_snapshot as read_inference_snapshot
import sqlite3
import platform
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, ConfigDict

from .adapters import ENGINE_IDS, MANAGED_UNITS, NativeAdapter, inventory
from .telemetry import sample
from .telemetry_stream import TelemetryHub, TelemetryUnavailable
from .engine_bridge import exchange as engine_exchange, EngineUnavailable
from . import fan_control


EngineId = Literal["scream", "scream-512k", "scream-q4e", "everflow", "scream-m5n", "scream-mg", "scream-ds41"]


def read_lifecycle_snapshot(path):
    if not path:
        return None
    try:
        lifecycle_file = Path(path).with_name("model-lifecycle.json")
        with lifecycle_file.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            return None
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["start", "stop", "enable_boot", "disable_boot"]


def create_app(config=None):
    config = config or {}
    token_file = os.getenv("LAB_API_TOKEN_FILE")
    token = config.get("token", Path(token_file).read_text().strip() if token_file else os.getenv("LAB_API_TOKEN", ""))
    agent_socket = config.get('engine_socket', os.getenv('LAB_ENGINE_AGENT_SOCKET'))
    ipc_file = os.getenv('LAB_ENGINE_AGENT_TOKEN_FILE')
    ipc_token = config.get('engine_ipc_token', Path(ipc_file).read_text().strip() if ipc_file else '')
    control_file = os.getenv('LAB_ENGINE_CONTROL_TOKEN_FILE')
    engine_token = config.get('engine_control_token', Path(control_file).read_text().strip() if control_file else '')
    controls = config.get('engine_controls', os.getenv('LAB_ENABLE_ENGINE_CONTROL', 'false').lower() == 'true')
    agent_configured = bool(agent_socket and len(ipc_token) >= 32)
    fan_socket = config.get('fan_socket', os.getenv('LAB_FAN_AGENT_SOCKET'))
    fan_file = os.getenv('LAB_FAN_AGENT_TOKEN_FILE')
    fan_token = config.get('fan_ipc_token', Path(fan_file).read_text().strip() if fan_file else '')
    fan_controls = config.get('fan_controls', os.getenv('LAB_ENABLE_FAN_CONTROL', 'false').lower() == 'true')
    mode = config.get("telemetry", os.getenv("LAB_TELEMETRY", "mock" if platform.system() == "Windows" else "live"))
    if mode not in {"mock", "live"}:
        raise ValueError("LAB_TELEMETRY must be mock or live")
    db = Path(config.get("db", os.getenv("LAB_DB", "data/lab.sqlite3")))
    roots = config.get("roots", json.loads(os.getenv("LAB_MODEL_ROOTS", "[]")))
    def system_snapshot():
        snapshot = sample(mode, db.parent)
        snapshot["controls_enabled"] = False
        fans = snapshot.get("fans")
        if isinstance(fans, dict):
            fans["controls_enabled"] = bool(fan_controls)
        return snapshot

    telemetry_hub = TelemetryHub(system_snapshot)
    request_file = os.getenv("LAB_INFERENCE_TELEMETRY_FILE")
    request_hub = TelemetryHub(lambda: {"mode": mode, "requests": read_inference_snapshot(request_file)})
    if not isinstance(roots, list) or not all(isinstance(x, str) for x in roots):
        raise ValueError("LAB_MODEL_ROOTS must be a JSON array of absolute paths")

    @asynccontextmanager
    async def lifespan(app):
        if len(token) < 32:
            raise RuntimeError("Set LAB_API_TOKEN to a random secret of at least 32 characters")
        if fan_controls and (not fan_socket or not 32 <= len(fan_token) <= 128 or
                             not 32 <= len(engine_token) <= 512 or len({token, fan_token, engine_token, ipc_token}) != 4):
            raise RuntimeError('Fan controls require a private broker, distinct IPC token and engine-control credential')
        if controls and (not agent_configured or not 32 <= len(engine_token) <= 512 or
                         engine_token in (token, ipc_token)):
            raise RuntimeError('Engine controls require an agent and a distinct control token')
        if agent_configured and (ipc_token == token or len(ipc_token) > 512):
            raise RuntimeError('Engine agent requires a distinct bounded IPC secret')
        if agent_socket and not agent_configured:
            raise RuntimeError('Configured engine agent requires an IPC secret')
        db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL,
                    engine TEXT NOT NULL, action TEXT NOT NULL, outcome TEXT NOT NULL);
            """)
        try:
            yield
        finally:
            await asyncio.gather(asyncio.to_thread(telemetry_hub.close), asyncio.to_thread(request_hub.close))

    app = FastAPI(title="P100 Inference Lab", version="0.4.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.telemetry_hub = telemetry_hub

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def authenticate(authorization: str | None = Header(default=None)):
        expected = f"Bearer {token}"
        if len(token) < 32 or not authorization or not hmac.compare_digest(authorization.encode(), expected.encode()):
            raise HTTPException(401, "Valid bearer token required", headers={"WWW-Authenticate": "Bearer"})

    auth = [Depends(authenticate)]

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/api/system", dependencies=auth)
    def system():
        try:
            return telemetry_hub.get()
        except TelemetryUnavailable:
            raise HTTPException(503, "Telemetry temporarily unavailable") from None

    @app.get("/api/system/stream", dependencies=auth)
    async def system_stream():
        return stream_response(telemetry_hub)

    @app.get("/api/inference/stream", dependencies=auth)
    async def inference_stream():
        return stream_response(request_hub)

    def stream_response(hub):
        try:
            key, queue = hub.subscribe()
        except TelemetryUnavailable:
            raise HTTPException(429, "Telemetry stream capacity reached", headers={"Retry-After": "5"}) from None
        async def events():
            try:
                while not hub.closed:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=5)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    try:
                        payload = hub.frame(event)
                    except TelemetryUnavailable:
                        yield 'event: unavailable\ndata: {"message":"Telemetry temporarily unavailable"}\n\n'
                        continue
                    yield "event: telemetry\ndata: " + json.dumps(payload, allow_nan=False) + "\n\n"
            finally:
                hub.unsubscribe(key)
        return StreamingResponse(events(), media_type="text/event-stream", background=BackgroundTask(hub.unsubscribe, key), headers={
            "Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    def ask_engine(engine, operation, *args):
        return engine_exchange(agent_socket, ipc_token, operation, *args, engine=engine)

    def engine_status(engine, timeout=8.0):
        unit = MANAGED_UNITS[engine]
        try:
            result = engine_exchange(agent_socket, ipc_token, 'status', engine=engine, timeout=timeout)
            if (result.get('id') != engine or result.get('unit') != unit or
                    result.get('state') not in {'active', 'inactive', 'activating', 'deactivating', 'failed', 'unavailable'}):
                raise EngineUnavailable('Invalid service status')
            result['controls_available'] = controls and result.get('controls_available') is True
            return result
        except EngineUnavailable:
            return {'id': engine, 'unit': unit, 'state': 'unavailable',
                    'controls_available': False, 'ready': False, 'model': None,
                    'note': 'Host engine agent has no current status for this engine.'}

    @app.get("/api/engines", dependencies=auth)
    def engines():
        started = time.monotonic()
        items = []
        for engine in ENGINE_IDS:
            if agent_configured and engine in MANAGED_UNITS:
                remaining = 8.0 - (time.monotonic() - started)
                items.append(engine_status(engine, timeout=max(0.25, min(8.0, remaining))))
            else:
                items.append(NativeAdapter(engine).status())
        return {**({"items": items, "controls_enabled": controls}),
                'requests': read_inference_snapshot(os.getenv('LAB_INFERENCE_TELEMETRY_FILE')),
                'lifecycle': read_lifecycle_snapshot(os.getenv('LAB_INFERENCE_TELEMETRY_FILE'))}

    def authorize_engine(engine, x_lab_engine_token):
        if engine not in MANAGED_UNITS or not controls or not agent_configured:
            raise HTTPException(403, 'Engine controls are disabled')
        if (not x_lab_engine_token or len(x_lab_engine_token) > 512 or
                not hmac.compare_digest(x_lab_engine_token.encode(), engine_token.encode())):
            raise HTTPException(403, 'A separate engine control token is required')

    def mutate_engine(engine, action):
        outcome = 'accepted'
        try:
            result = ask_engine(engine, action)
            if (result.get('accepted') is not True or result.get('operation') != action or
                    result.get('unit') != MANAGED_UNITS[engine]):
                raise EngineUnavailable('Invalid action acknowledgement')
        except EngineUnavailable:
            outcome = 'unknown_or_refused'
            result = None
        with sqlite3.connect(db) as connection:
            connection.execute('INSERT INTO audit(created_at,engine,action,outcome) VALUES(?,?,?,?)',
                               (datetime.now(timezone.utc).isoformat(), engine, action, outcome))
        if result is None:
            raise HTTPException(503, 'Engine action refused or outcome unknown. Refresh status before trying again.')
        return result

    @app.post("/api/engines/{engine}/control", dependencies=auth)
    def control(engine: EngineId, request: Control,
                x_lab_engine_token: str | None = Header(default=None)):
        authorize_engine(engine, x_lab_engine_token)
        lifecycle = read_lifecycle_snapshot(os.getenv('LAB_INFERENCE_TELEMETRY_FILE'))
        if isinstance(lifecycle, dict) and lifecycle.get('switching') is True:
            raise HTTPException(409, 'A model switch is in progress. Wait for it to finish before changing engines.')
        if request.action not in {'start', 'stop'}:
            raise HTTPException(403, 'This engine supports start and stop')
        return mutate_engine(engine, request.action)

    @app.get('/api/fan-controls', dependencies=auth)
    def fan_status():
        if not fan_controls:
            return {'enabled': False, 'available': False, 'channels': {}}
        try:
            return {**fan_control.exchange(fan_socket, fan_token), 'enabled': True}
        except (fan_control.Unavailable, fan_control.Conflict):
            return {'enabled': True, 'available': False, 'channels': {}, 'message': 'Fan controller unavailable; controls disabled.'}

    @app.post('/api/fan-controls', dependencies=auth)
    def change_fan(request: fan_control.Change, x_lab_engine_token: str | None = Header(default=None)):
        if (not fan_controls or not x_lab_engine_token or len(x_lab_engine_token) > 512 or
                not hmac.compare_digest(x_lab_engine_token.encode(), engine_token.encode())):
            raise HTTPException(403, 'Fan controls require the separate engine control token')
        outcome, result, failure = 'unknown_or_refused', None, None
        try:
            result = fan_control.exchange(fan_socket, fan_token, request.model_dump(exclude_none=True))
            outcome = 'accepted'
        except fan_control.Conflict:
            failure = HTTPException(409, 'Fan state changed or safety fallback active. Refresh before changing it.')
        except fan_control.Unavailable:
            failure = HTTPException(503, 'Fan request refused or outcome unknown. Refresh before changing it.')
        with sqlite3.connect(db) as connection:
            connection.execute('INSERT INTO audit(created_at,engine,action,outcome) VALUES(?,?,?,?)',
                               (datetime.now(timezone.utc).isoformat(), 'fans',
                                request.channel + ':' + (request.mode or str(request.pwm)), outcome))
        if failure: raise failure
        return {**result, 'enabled': True}

    @app.get("/api/models", dependencies=auth)
    def models():
        return {**inventory(roots), "presets": []}

    static = Path(config.get("static", os.getenv("LAB_STATIC_DIR", "../frontend/dist")))
    if static.is_dir():
        app.mount("/", StaticFiles(directory=static, html=True), name="dashboard")
    return app


app = create_app()
