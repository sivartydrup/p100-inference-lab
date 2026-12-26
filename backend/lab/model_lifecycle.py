"""Safe, single-flight on-demand switching between managed P100 engines."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Literal
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

logger = logging.getLogger(__name__)

GIB = 1024 ** 3
SYSTEMD_USER_UNITS = {
    'scream': 'p100-lab-scream.service',
    'scream-512k': 'p100-lab-scream-512k.service',
    'scream-q4e': 'p100-lab-scream-q4e.service',
    'everflow': 'p100-lab-everflow.service',
    'scream-m5n': 'p100-lab-scream-m5n.service',
    'scream-mg': 'p100-lab-scream-mg.service',
    'scream-ds41': 'p100-lab-scream-ds41.service',
}


def _local_http(value: str) -> str:
    url = urlsplit(value)
    ip = ipaddress.IPv4Address(url.hostname)
    if (url.scheme != 'http' or not (ip.is_loopback or ip.is_private) or
            url.netloc != f'{ip}:{url.port}' or not 1024 <= url.port <= 65535 or
            url.path not in ('', '/') or url.query or url.fragment):
        raise ValueError('Expected a fixed private IPv4 HTTP endpoint')
    return value.rstrip('/')


class ModelLoadRule(BaseModel):
    model_config = ConfigDict(extra='forbid')
    min_free_ram_gb: float = Field(default=0, ge=0, le=4096)
    min_free_disk_gb: float = Field(default=0, ge=0, le=4096)
    load_timeout_seconds: float | None = Field(default=None, ge=1, le=3600)
    required_paths: list[Path] = Field(default_factory=list, max_length=64)

    @field_validator('required_paths')
    @classmethod
    def absolute_paths(cls, value):
        if any(not path.is_absolute() for path in value):
            raise ValueError('Required paths must be absolute')
        return value


class LifecycleConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool = False
    controller: Literal['dashboard', 'systemd_user'] = 'dashboard'
    dashboard_url: str | None = None
    api_token_file: Path | None = None
    control_token_file: Path | None = None
    status_file: Path | None = None
    wait_timeout_seconds: float = Field(default=900, ge=1, le=3600)
    load_timeout_seconds: float = Field(default=900, ge=1, le=3600)
    stop_timeout_seconds: float = Field(default=60, ge=1, le=600)
    start_retry_timeout_seconds: float | None = Field(default=None, ge=1, le=600)
    idle_grace_seconds: float = Field(default=3, ge=0, le=60)
    switch_cooldown_seconds: float = Field(default=30, ge=0, le=3600)
    failure_cooldown_seconds: float = Field(default=60, ge=0, le=3600)
    rollback_on_failure: bool = True
    max_waiters: int = Field(default=4, ge=1, le=32)
    meminfo_path: Path = Path('/proc/meminfo')
    disk_path: Path = Path('/')
    models: dict[str, ModelLoadRule] = Field(default_factory=dict)

    @field_validator('dashboard_url')
    @classmethod
    def dashboard_endpoint(cls, value):
        return _local_http(value) if value is not None else value

    @field_validator('api_token_file', 'control_token_file', 'status_file',
                     'meminfo_path', 'disk_path')
    @classmethod
    def absolute_file(cls, value):
        if value is not None and not value.is_absolute():
            raise ValueError('Lifecycle paths must be absolute')
        return value

    @model_validator(mode='after')
    def required_settings(self):
        if (self.enabled and self.controller == 'dashboard' and
                (self.dashboard_url is None or self.api_token_file is None or
                 self.control_token_file is None)):
            raise ValueError('Dashboard lifecycle requires dashboard URL and token files')
        return self


@dataclass(frozen=True)
class LifecycleError:
    status_code: int
    code: str
    message: str
    retry_after: int | None = None


@dataclass
class Admission:
    observation: object | None = None
    error: LifecycleError | None = None


@dataclass
class SwitchOutcome:
    ok: bool
    error: LifecycleError | None = None


@dataclass
class SwitchState:
    alias: str
    engine: str
    old_engine: str | None
    old_alias: str | None
    started_monotonic: float
    started_wall: float
    task: asyncio.Task | None = None
    future: asyncio.Future[SwitchOutcome] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future())
    waiters: int = 0
    phase: str = 'switching'


class ModelLifecycle:
    """Automatic model loading for configured aliases.

    All routing decisions and active-request registrations happen under one
    lock.  A switch runs in a shielded background task so a client disconnect
    never cancels a load that is already starting an engine.
    """

    def __init__(self, config: LifecycleConfig, *, models, upstreams, client,
                 telemetry=None, api_token, control_token):
        self.config = config
        self.models = dict(models)
        self.upstreams = dict(upstreams)
        self.client = client
        self.telemetry = telemetry
        self.api_token = api_token
        self.control_token = control_token
        self._route_lock = asyncio.Lock()
        self._switch: SwitchState | None = None
        self._phase = 'idle'
        self._last_outcome: dict | None = None
        self._last_error: LifecycleError | None = None
        self._last_error_alias: str | None = None
        self._last_success_engine: str | None = None
        self._cooldown_until = 0.0
        self._epoch = 0
        self._status_task: asyncio.Task | None = None
        self._restore_previous_status()
        self._publish_status()

    def _rule(self, alias):
        return self.config.models.get(alias) or ModelLoadRule()

    def is_loading(self, alias):
        return self._switch is not None and self._switch.alias == alias

    def status(self):
        now = time.monotonic()
        switch = self._switch
        result = {
            'enabled': self.config.enabled,
            'phase': self._phase,
            'switching': switch is not None,
            'target_model': switch.alias if switch else None,
            'target_engine': switch.engine if switch else None,
            'old_engine': switch.old_engine if switch else None,
            'waiters': switch.waiters if switch else 0,
            'last_success_engine': self._last_success_engine,
            'cooldown_seconds': max(0, int(math.ceil(self._cooldown_until - now))) if self._cooldown_until > now else 0,
            'last_outcome': dict(self._last_outcome) if self._last_outcome is not None else None,
            'last_error': None,
        }
        if switch is not None:
            result['started_at'] = switch.started_wall
            result['elapsed_seconds'] = round(now - switch.started_monotonic, 1)
        if self._last_error is not None and self._last_outcome is not None:
            result['last_error'] = {
                **self._last_outcome,
                'retry_after': max(0, int(math.ceil(self._cooldown_until - now)))
                if self._cooldown_until > now else 0,
            }
        return result

    def _publish_status(self):
        if self.config.status_file is None:
            return
        payload = json.dumps(self.status(), separators=(',', ':')) + '\n'
        try:
            path = self.config.status_file
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                             prefix='.model-lifecycle-', delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.fchmod(stream.fileno(), 0o644)
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
        except OSError:
            logger.warning('Could not publish model lifecycle status')

    def _restore_previous_status(self):
        path = self.config.status_file
        if path is None:
            return
        try:
            raw = path.read_bytes()
            if len(raw) > 65536:
                return
            data = json.loads(raw)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        engine = data.get('last_success_engine')
        if isinstance(engine, str) and engine in self.upstreams:
            self._last_success_engine = engine
        outcome = data.get('last_outcome')
        if isinstance(outcome, dict):
            clean = {
                key: outcome[key]
                for key in ('code', 'message', 'target_model', 'finished_at')
                if key in outcome
            }
            if isinstance(clean.get('code'), str) and isinstance(clean.get('message'), str):
                self._last_outcome = clean
                if clean['code'] != 'ok':
                    self._last_error = LifecycleError(
                        503, clean['code'], clean['message'])
                    target = clean.get('target_model')
                    self._last_error_alias = target if isinstance(target, str) else None

    async def start(self):
        if self._status_task is None and self.config.status_file is not None:
            self._status_task = asyncio.create_task(self._status_loop())

    async def _status_loop(self):
        try:
            while True:
                await asyncio.sleep(1)
                try:
                    await asyncio.to_thread(self._publish_status)
                except Exception:
                    logger.warning('Could not publish periodic model lifecycle status')
        except asyncio.CancelledError:
            raise

    async def reconcile(self):
        """Reconcile status with the actual units after a gateway restart."""
        self._phase = 'idle'
        self._switch = None
        self._publish_status()
        try:
            loaded = await self._probe_loaded_engines()
        except Exception:
            logger.warning('Could not reconcile loaded engines after startup')
            return
        if len(loaded) == 1:
            engine, alias = next(iter(loaded.items()))
            self._last_success_engine = engine
            previous = self._last_outcome or {}
            if previous.get('code') != 'ok' or previous.get('target_model') != alias:
                self._last_outcome = {
                    'code': 'ok',
                    'message': f'Loaded {alias}',
                    'target_model': alias,
                    'finished_at': time.time(),
                }
            self._last_error = None
            self._last_error_alias = None
        elif len(loaded) > 1:
            logger.warning('Multiple engines are loaded at lifecycle startup: %s',
                           ', '.join(sorted(loaded)))
        self._publish_status()

    def _remember_error(self, error, alias):
        self._last_error = error
        self._last_error_alias = alias
        self._last_outcome = {
            'code': error.code,
            'message': error.message,
            'target_model': alias,
            'finished_at': time.time(),
        }
        self._publish_status()

    def _remember_success(self, alias, engine):
        self._last_error = None
        self._last_error_alias = None
        self._last_success_engine = engine
        self._last_outcome = {
            'code': 'ok',
            'message': f'Loaded {alias}',
            'target_model': alias,
            'finished_at': time.time(),
        }
        self._publish_status()

    def _cooldown_error(self, alias):
        remaining = self._cooldown_until - time.monotonic()
        if remaining <= 0:
            return None
        retry = max(1, int(math.ceil(remaining)))
        if (self._last_error is not None and self._last_error_alias == alias):
            return LifecycleError(
                self._last_error.status_code, self._last_error.code,
                f'{self._last_error.message} Retry after the cooldown.',
                retry_after=retry,
            )
        return LifecycleError(
            503, 'model_switch_cooldown',
            'A model switch is cooling down; retry shortly.', retry_after=retry,
        )

    async def close(self):
        status_task = self._status_task
        self._status_task = None
        if status_task is not None:
            status_task.cancel()
            try:
                await status_task
            except asyncio.CancelledError:
                pass
        switch = self._switch
        if switch is not None and switch.task is not None:
            switch.task.cancel()
            try:
                await switch.task
            except asyncio.CancelledError:
                pass
            if not switch.future.done():
                switch.future.set_result(SwitchOutcome(
                    False, LifecycleError(503, 'model_switching',
                                          'The gateway is shutting down.')))
            self._switch = None
        self._phase = 'idle'
        self._publish_status()

    async def _current_models(self, engine):
        upstream = self.upstreams.get(engine)
        if upstream is None:
            return {}
        try:
            response = await self.client.get(
                upstream[0] + '/v1/models',
                headers={'Authorization': 'Bearer ' + upstream[1], 'Accept-Encoding': 'identity'},
                timeout=3,
            )
            response.raise_for_status()
            data = response.json().get('data')
            if not isinstance(data, list):
                return {}
            return {
                row['id']: row for row in data
                if isinstance(row, dict) and isinstance(row.get('id'), str)
                and row.get('status') != {'value': 'unloaded'}
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    async def _health_ready(self, engine):
        upstream = self.upstreams.get(engine)
        if upstream is None:
            return False
        try:
            response = await self.client.get(
                upstream[0] + '/health',
                headers={'Authorization': 'Bearer ' + upstream[1], 'Accept-Encoding': 'identity'},
                timeout=2,
            )
            if response.status_code != 200:
                return False
            try:
                payload = response.json()
            except ValueError:
                return True
        except httpx.HTTPError:
            return False
        if isinstance(payload, dict):
            if payload.get('loaded') is False:
                return False
            status = str(payload.get('status', '')).lower()
            if status in {'loading', 'unloaded', 'error', 'failed'}:
                return False
        return True

    async def _probe_loaded_engines(self):
        engines = list(self.upstreams)
        results = await asyncio.gather(*(self._current_models(engine) for engine in engines))
        loaded = {}
        for engine, rows in zip(engines, results):
            if not rows:
                continue
            configured = [alias for alias, (target_engine, _) in self.models.items()
                          if target_engine == engine and alias in rows]
            loaded[engine] = configured[0] if configured else next(iter(rows), None)
        return loaded

    @staticmethod
    def _slots_active(value):
        if isinstance(value, dict):
            if value.get('is_processing') is True:
                return True
            state = value.get('state')
            if isinstance(state, str) and state.lower() in {
                    'processing', 'decoding', 'prefill', 'prefilling', 'responding', 'busy', 'loading'}:
                return True
            for child in value.values():
                if isinstance(child, (dict, list)):
                    nested = ModelLifecycle._slots_active(child)
                    if nested is True:
                        return True
            return False
        if isinstance(value, list):
            if not value:
                return False
            return any(ModelLifecycle._slots_active(child) for child in value)
        return False

    async def _slots_busy(self, engine):
        upstream = self.upstreams.get(engine)
        if upstream is None:
            return None
        try:
            response = await self.client.get(
                upstream[0] + '/slots',
                headers={'Authorization': 'Bearer ' + upstream[1], 'Accept-Encoding': 'identity'},
                timeout=2,
            )
            response.raise_for_status()
            slots = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(slots, (list, dict)):
            return None
        return self._slots_active(slots)

    def _recent_activity(self, engine):
        if self.telemetry is None or self.config.idle_grace_seconds <= 0:
            return False
        now = time.time()
        for row in list(self.telemetry.recent):
            if row.engine != engine or row.duration_ms is None:
                continue
            finished = row.started_at + row.duration_ms / 1000.0
            if 0 <= now - finished < self.config.idle_grace_seconds:
                return True
        return False

    async def _engine_busy(self, engine):
        if self.telemetry is not None and self.telemetry.active_count_for(engine) > 0:
            return True, 'an active gateway request'
        if self._recent_activity(engine):
            return True, 'recent engine activity'
        if not await self._health_ready(engine):
            return True, 'the engine is still loading or unhealthy'
        slots_busy = await self._slots_busy(engine)
        if slots_busy is None:
            return True, 'engine slot status could not be verified'
        if slots_busy:
            return True, 'an active engine slot'
        return False, ''

    @staticmethod
    def _mem_available_bytes(path):
        try:
            text = Path(path).read_text(encoding='utf-8')
            for line in text.splitlines():
                if line.startswith('MemAvailable:'):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
        except (OSError, ValueError):
            pass
        return None

    def _systemd_env(self):
        env = os.environ.copy()
        runtime_dir = env.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
        env['XDG_RUNTIME_DIR'] = runtime_dir
        env.setdefault('DBUS_SESSION_BUS_ADDRESS', f'unix:path={runtime_dir}/bus')
        return env

    def _systemd_memory_bytes(self, engine):
        unit = SYSTEMD_USER_UNITS.get(engine)
        if unit is None:
            return None
        try:
            result = subprocess.run(
                ['/usr/bin/systemctl', '--user', 'show', unit,
                 '--property=MemoryCurrent', '--value'],
                env=self._systemd_env(), text=True, capture_output=True,
                timeout=3, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        value = result.stdout.strip()
        if result.returncode != 0 or not value.isdigit():
            return None
        memory = int(value)
        if memory <= 0 or memory >= (1 << 62):
            return None
        return memory

    def _systemd_active(self, engine):
        unit = SYSTEMD_USER_UNITS.get(engine)
        if unit is None:
            return None
        try:
            result = subprocess.run(
                ['/usr/bin/systemctl', '--user', 'show', unit,
                 '--property=ActiveState', '--value'],
                env=self._systemd_env(), text=True, capture_output=True,
                timeout=3, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip() in {'active', 'activating', 'deactivating', 'reloading'}

    async def _wait_engine_stopped(self, engine, deadline):
        while True:
            if self.config.controller == 'systemd_user':
                active = await asyncio.to_thread(self._systemd_active, engine)
                stopped = active is False
            else:
                stopped = (not await self._current_models(engine) and
                           not await self._health_ready(engine))
            if stopped:
                return None
            if time.monotonic() >= deadline:
                return LifecycleError(
                    503, 'model_load_failed',
                    f'{engine} did not stop within {int(self.config.stop_timeout_seconds)} seconds.',
                )
            await asyncio.sleep(0.25)

    async def _static_preflight(self, alias, old_engine=None, old_alias=None):
        rule = self._rule(alias)
        for required in rule.required_paths:
            if not required.is_file() or not os.access(required, os.R_OK):
                return LifecycleError(503, 'model_preflight_failed',
                                      f'Required model files for {alias} are unavailable.')
        if rule.min_free_disk_gb > 0:
            try:
                free = shutil.disk_usage(str(self.config.disk_path)).free
            except OSError:
                return LifecycleError(503, 'model_preflight_failed',
                                      f'Could not verify free disk space for {alias}.')
            if free < rule.min_free_disk_gb * GIB:
                return LifecycleError(503, 'model_preflight_failed',
                                      f'Insufficient free disk space to load {alias}.')
        if rule.min_free_ram_gb > 0:
            available = self._mem_available_bytes(self.config.meminfo_path)
            if available is None:
                return LifecycleError(503, 'model_preflight_failed',
                                      f'Could not verify available RAM for {alias}.')
            estimate = available
            if old_engine is not None and old_alias is not None:
                old_memory = None
                if self.config.controller == 'systemd_user':
                    old_memory = await asyncio.to_thread(self._systemd_memory_bytes, old_engine)
                if old_memory is None:
                    old_rule = self._rule(old_alias)
                    old_memory = int(old_rule.min_free_ram_gb * GIB)
                estimate += old_memory
            if estimate < rule.min_free_ram_gb * GIB:
                return LifecycleError(503, 'model_preflight_failed',
                                      f'Insufficient free RAM to load {alias}.')
        return None

    def _dashboard_headers(self):
        return {'Authorization': 'Bearer ' + self.api_token,
                'X-Lab-Engine-Token': self.control_token}

    async def _dashboard_status(self, target_engine, old_engine=None):
        if self.config.controller == 'systemd_user':
            return await self._systemd_status(target_engine, old_engine)
        try:
            response = await self.client.get(
                self.config.dashboard_url + '/api/engines',
                headers={'Authorization': 'Bearer ' + self.api_token},
                timeout=20,
            )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError):
            return LifecycleError(503, 'model_preflight_failed',
                                  'Dashboard engine status could not be verified.')
        if not isinstance(data, dict) or data.get('controls_enabled') is not True:
            return LifecycleError(503, 'model_preflight_failed',
                                  'Engine controls are disabled in the dashboard.')
        items = data.get('items')
        if not isinstance(items, list):
            return LifecycleError(503, 'model_preflight_failed',
                                  'Dashboard engine status was invalid.')
        by_id = {row.get('id'): row for row in items if isinstance(row, dict)}
        for engine in [target_engine, *([old_engine] if old_engine else [])]:
            row = by_id.get(engine)
            if row is None or row.get('controls_available') is not True:
                return LifecycleError(503, 'model_preflight_failed',
                                      f'Engine controls are unavailable for {engine}.')
        return None

    async def _systemctl_user(self, action, unit, timeout):
        if action not in {'start', 'stop'} or unit not in SYSTEMD_USER_UNITS.values():
            return False, 'Unsupported managed unit action.'
        env = os.environ.copy()
        runtime_dir = env.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
        env['XDG_RUNTIME_DIR'] = runtime_dir
        env.setdefault('DBUS_SESSION_BUS_ADDRESS', f'unix:path={runtime_dir}/bus')

        def invoke():
            return subprocess.run(
                ['/usr/bin/systemctl', '--user', action, unit],
                env=env, text=True, capture_output=True,
                timeout=timeout, check=False,
            )

        try:
            result = await asyncio.to_thread(invoke)
        except (OSError, subprocess.TimeoutExpired):
            return False, f'User systemd {action} did not complete for {unit}.'
        if result.returncode != 0:
            message = (result.stderr or result.stdout or '').strip()
            return False, message[:300] or f'User systemd refused {action} for {unit}.'
        return True, ''

    def _systemd_unit_loaded(self, engine):
        unit = SYSTEMD_USER_UNITS.get(engine)
        if unit is None:
            return False
        env = os.environ.copy()
        runtime_dir = env.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
        env['XDG_RUNTIME_DIR'] = runtime_dir
        env.setdefault('DBUS_SESSION_BUS_ADDRESS', f'unix:path={runtime_dir}/bus')
        try:
            result = subprocess.run(
                ['/usr/bin/systemctl', '--user', 'show', unit,
                 '--property=LoadState', '--value'],
                env=env, text=True, capture_output=True, timeout=5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0 and result.stdout.strip() == 'loaded'

    async def _systemd_status(self, target_engine, old_engine=None):
        engines = [target_engine, *([old_engine] if old_engine else [])]
        for engine in engines:
            unit = SYSTEMD_USER_UNITS.get(engine)
            if unit is None or not await asyncio.to_thread(self._systemd_unit_loaded, engine):
                return LifecycleError(
                    503, 'model_preflight_failed',
                    f'Managed user unit for {engine} is unavailable.',
                )
        return None

    async def _control(self, engine, action):
        if self.config.controller == 'systemd_user':
            unit = SYSTEMD_USER_UNITS.get(engine)
            if unit is None:
                return False, f'No managed user unit is configured for {engine}.'
            timeout = min(55.0, self.config.stop_timeout_seconds) if action == 'stop' else 30.0
            return await self._systemctl_user(action, unit, timeout)
        if self.config.dashboard_url is None:
            return False, 'Dashboard control URL is not configured.'
        headers = {**self._dashboard_headers(), 'Content-Type': 'application/json'}
        try:
            response = await self.client.post(
                f'{self.config.dashboard_url}/api/engines/{quote(engine, safe="")}/control',
                headers=headers, json={'action': action}, timeout=20,
            )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError):
            return False, f'Dashboard refused the {action} request for {engine}.'
        if not isinstance(data, dict) or data.get('accepted') is not True or data.get('operation') != action:
            return False, f'Dashboard did not accept the {action} request for {engine}.'
        return True, ''

    async def _wait_memory(self, rule, deadline):
        if rule.min_free_ram_gb <= 0:
            return None
        while True:
            available = self._mem_available_bytes(self.config.meminfo_path)
            if available is not None and available >= rule.min_free_ram_gb * GIB:
                return None
            if time.monotonic() >= deadline:
                return LifecycleError(503, 'model_preflight_failed',
                                      'Insufficient free RAM after stopping the current model.')
            await asyncio.sleep(0.5)

    async def _rollback_old_engine(self, state, alias, error):
        if (not self.config.rollback_on_failure or state.old_engine is None or
                state.old_alias is None):
            return error
        old_engine = state.old_engine
        old_alias = state.old_alias
        logger.warning('Rolling back to %s after failed load of %s', old_alias, alias)
        state.phase = 'rollback'
        self._phase = 'rollback'
        self._publish_status()
        ok, message = await self._control(old_engine, 'start')
        if not ok:
            return LifecycleError(
                error.status_code, error.code,
                f'{error.message} Restoring {old_alias} failed: {message}',
                retry_after=error.retry_after,
            )
        old_rule = self._rule(old_alias)
        deadline = time.monotonic() + (
            old_rule.load_timeout_seconds or self.config.load_timeout_seconds)
        while time.monotonic() < deadline:
            if (old_alias in await self._current_models(old_engine) and
                    await self._health_ready(old_engine)):
                return LifecycleError(
                    error.status_code, error.code,
                    f'{error.message} Previous model {old_alias} was restored.',
                    retry_after=error.retry_after,
                )
            await asyncio.sleep(0.5)
        try:
            await asyncio.wait_for(self._control(old_engine, 'stop'), timeout=8)
        except Exception:
            logger.warning('Timed-out rollback engine could not be stopped')
        return LifecycleError(
            error.status_code, error.code,
            f'{error.message} Previous model {old_alias} did not become ready.',
            retry_after=error.retry_after,
        )

    async def _perform_switch(self, state, alias):
        rule = self._rule(alias)
        load_timeout = rule.load_timeout_seconds or self.config.load_timeout_seconds
        old_engine = state.old_engine
        old_alias = state.old_alias

        busy, reason = ((False, '') if old_engine is None else await self._engine_busy(old_engine))
        if busy:
            return SwitchOutcome(False, LifecycleError(
                503, 'model_busy',
                f'{old_alias or old_engine} is busy ({reason}); {alias} cannot be loaded until it is idle.',
                retry_after=10,
            ))
        preflight = await self._static_preflight(alias, old_engine, old_alias)
        if preflight is not None:
            return SwitchOutcome(False, preflight)
        dashboard = await self._dashboard_status(state.engine, old_engine)
        if dashboard is not None:
            return SwitchOutcome(False, dashboard)

        if old_engine is not None:
            # Re-check after async preflight so a direct client request cannot
            # be interrupted between admission and stopping the engine.
            busy, reason = await self._engine_busy(old_engine)
            if busy:
                return SwitchOutcome(False, LifecycleError(
                    503, 'model_busy',
                    f'{old_alias or old_engine} is busy ({reason}); {alias} cannot be loaded until it is idle.',
                    retry_after=10,
                ))
            state.phase = 'stopping'
            self._phase = 'stopping'
            self._publish_status()
            ok, message = await self._control(old_engine, 'stop')
            if not ok:
                return SwitchOutcome(False, LifecycleError(
                    503, 'model_load_failed', f'Could not stop {old_engine}: {message}'))
            stop_deadline = time.monotonic() + self.config.stop_timeout_seconds
            stopped_error = await self._wait_engine_stopped(old_engine, stop_deadline)
            if stopped_error is not None:
                return SwitchOutcome(False, await self._rollback_old_engine(
                    state, alias, stopped_error))
            memory_deadline = time.monotonic() + max(1.0, self.config.stop_timeout_seconds)
            memory_error = await self._wait_memory(rule, memory_deadline)
            if memory_error is not None:
                return SwitchOutcome(False, await self._rollback_old_engine(
                    state, alias, memory_error))
        else:
            memory_deadline = time.monotonic() + min(self.config.stop_timeout_seconds, 10.0)
            memory_error = await self._wait_memory(rule, memory_deadline)
            if memory_error is not None:
                return SwitchOutcome(False, memory_error)

        state.phase = 'starting'
        self._phase = 'starting'
        self._publish_status()
        accepted = False
        last_message = 'engine start was refused.'
        start_budget = (self.config.start_retry_timeout_seconds or
                        max(1.0, self.config.stop_timeout_seconds))
        start_deadline = time.monotonic() + start_budget
        while time.monotonic() < start_deadline:
            ok, message = await self._control(state.engine, 'start')
            if ok:
                accepted = True
                break
            last_message = message
            await asyncio.sleep(0.5)
        if not accepted:
            error = LifecycleError(
                503, 'model_load_failed', f'Could not start {alias}: {last_message}')
            if old_engine is not None:
                error = await self._rollback_old_engine(state, alias, error)
            return SwitchOutcome(False, error)

        state.phase = 'loading'
        self._phase = 'loading'
        self._publish_status()
        load_deadline = time.monotonic() + load_timeout
        while time.monotonic() < load_deadline:
            if (alias in await self._current_models(state.engine) and
                    await self._health_ready(state.engine)):
                return SwitchOutcome(True)
            await asyncio.sleep(0.5)
        try:
            cleanup_timeout = max(8.0, min(self.config.stop_timeout_seconds, 30.0))
            await asyncio.wait_for(self._control(state.engine, 'stop'), timeout=cleanup_timeout)
        except Exception:
            logger.warning('Timed-out model engine could not be stopped')
        error = LifecycleError(
            503, 'model_load_failed',
            f'Timed out after {int(round(load_timeout))} seconds loading {alias}.',
        )
        if old_engine is not None:
            error = await self._rollback_old_engine(state, alias, error)
        return SwitchOutcome(False, error)

    async def _run_switch(self, state, alias):
        logger.info('Auto-loading %s on %s (current engine: %s)',
                    alias, state.engine, state.old_engine or 'none')
        outcome = SwitchOutcome(False, LifecycleError(503, 'model_load_failed', 'Model load failed.'))
        try:
            outcome = await self._perform_switch(state, alias)
        except asyncio.CancelledError:
            outcome = SwitchOutcome(False, LifecycleError(503, 'model_switching',
                                                          'The model switch was cancelled.'))
            raise
        except Exception:
            logger.exception('Model switch task failed')
            outcome = SwitchOutcome(False, LifecycleError(503, 'model_load_failed',
                                                          f'Loading {alias} failed.'))
        finally:
            if outcome.ok:
                self._phase = 'idle'
                self._cooldown_until = time.monotonic() + self.config.switch_cooldown_seconds
            else:
                self._phase = 'failed'
                self._cooldown_until = time.monotonic() + self.config.failure_cooldown_seconds
            self._epoch += 1
            self._switch = None
            if outcome.ok:
                self._remember_success(alias, state.engine)
                logger.info('Auto-load complete: %s on %s', alias, state.engine)
            else:
                error = outcome.error or LifecycleError(503, 'model_load_failed', f'Loading {alias} failed.')
                self._remember_error(error, alias)
                logger.warning('Auto-load failed for %s on %s: %s', alias, state.engine, error.message)
            if not state.future.done():
                state.future.set_result(outcome)

    async def admit(self, alias, engine):
        """Route a request, waiting for a safe single-flight load if needed."""
        attempts = 0
        while attempts < 5:
            attempts += 1
            wait_state = None
            epoch = None
            async with self._route_lock:
                if self._switch is not None:
                    if self._switch.alias != alias:
                        return Admission(error=LifecycleError(
                            503, 'model_switching',
                            f'A model switch to {self._switch.alias} is in progress; retry shortly.',
                            retry_after=10,
                        ))
                    if self._switch.waiters >= self.config.max_waiters:
                        return Admission(error=LifecycleError(
                            503, 'model_loading',
                            f'{alias} is still loading and the waiter limit was reached; retry shortly.',
                            retry_after=10,
                        ))
                    self._switch.waiters += 1
                    self._publish_status()
                    wait_state = self._switch
                else:
                    epoch = self._epoch

            if wait_state is None:
                # Probe outside the route lock so slow engines cannot serialize
                # unrelated requests. The epoch check below handles races with
                # a switch completing during the probe.
                loaded = await self._probe_loaded_engines()
                if loaded.get(engine) == alias:
                    if not await self._health_ready(engine):
                        return Admission(error=LifecycleError(
                            503, 'model_loading',
                            f'{alias} is still loading; retry shortly.', retry_after=10,
                        ))
                    async with self._route_lock:
                        if self._switch is not None or self._epoch != epoch:
                            continue
                        observation = (self.telemetry.begin(engine, alias)
                                       if self.telemetry is not None else None)
                        return Admission(observation=observation)
                if len(loaded) > 1:
                    return Admission(error=LifecycleError(
                        503, 'model_busy',
                        'More than one engine is loaded; stop one manually before switching.',
                        retry_after=10,
                    ))
                old_engine = next(iter(loaded), None)
                old_alias = loaded.get(old_engine) if old_engine else None
                if old_engine is not None:
                    busy, reason = await self._engine_busy(old_engine)
                    if busy:
                        return Admission(error=LifecycleError(
                            503, 'model_busy',
                            f'{old_alias or old_engine} is busy ({reason}); {alias} cannot be loaded until it is idle.',
                            retry_after=10,
                        ))
                cooldown = self._cooldown_error(alias)
                if cooldown is not None:
                    return Admission(error=cooldown)
                async with self._route_lock:
                    if self._switch is not None or self._epoch != epoch:
                        continue
                    state = SwitchState(
                        alias=alias, engine=engine, old_engine=old_engine, old_alias=old_alias,
                        started_monotonic=time.monotonic(), started_wall=time.time(),
                    )
                    state.waiters = 1
                    self._switch = state
                    self._phase = 'switching'
                    self._publish_status()
                    state.task = asyncio.create_task(self._run_switch(state, alias))
                    wait_state = state

            try:
                outcome = await asyncio.wait_for(
                    asyncio.shield(wait_state.future), timeout=self.config.wait_timeout_seconds)
            except asyncio.TimeoutError:
                return Admission(error=LifecycleError(
                    503, 'model_loading', f'{alias} is still loading; retry shortly.', retry_after=10))
            finally:
                async with self._route_lock:
                    wait_state.waiters = max(0, wait_state.waiters - 1)
                    self._publish_status()
            if not outcome.ok:
                error = outcome.error or LifecycleError(503, 'model_load_failed', f'Loading {alias} failed.')
                if error.retry_after is None:
                    remaining = self._cooldown_until - time.monotonic()
                    if remaining > 0:
                        error = LifecycleError(error.status_code, error.code, error.message,
                                               retry_after=max(1, int(math.ceil(remaining))))
                return Admission(error=error)

        return Admission(error=LifecycleError(
            503, 'model_loading', f'{alias} did not become ready; retry shortly.', retry_after=10))
