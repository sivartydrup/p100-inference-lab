"""Authenticated OpenAI chat and discovery for the host's configured engines."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from contextlib import suppress
import hmac
import ipaddress
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.background import BackgroundTask
import uvicorn

from .adapters import ENGINE_IDS
from .engine_agent import secret
from .inference_telemetry import RequestTelemetry, ResponseObserver, publish
from .model_lifecycle import LifecycleConfig, ModelLifecycle

logger = logging.getLogger(__name__)

class Upstream(BaseModel):
    model_config = ConfigDict(extra='forbid')
    url: str
    key_file: Path

    @field_validator('url')
    @classmethod
    def local_http(cls, value):
        url = urlsplit(value)
        ip = ipaddress.IPv4Address(url.hostname)
        if (url.scheme != 'http' or not (ip.is_loopback or ip.is_private) or
                url.netloc != f'{ip}:{url.port}' or not 1024 <= url.port <= 65535 or
                url.path not in ('', '/') or url.query or url.fragment):
            raise ValueError('Expected a fixed private IPv4 HTTP endpoint')
        return value.rstrip('/')


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid')
    engine: str
    name: str = Field(min_length=1, max_length=160)
    context: int = Field(ge=512, le=1_048_576)
    max_output: int = Field(gt=0, le=65536)
    reasoning: bool = False
    vision: bool = False


class Configuration(BaseModel):
    model_config = ConfigDict(extra='forbid')
    key_file: Path
    upstreams: dict[str, Upstream]
    models: dict[str, Model]
    lifecycle: LifecycleConfig = Field(default_factory=LifecycleConfig)


def error(status, message, code, *, headers=None):
    return JSONResponse({'error': {'message': message, 'type': 'invalid_request_error' if status < 500
                                   else 'server_error', 'code': code}}, status_code=status, headers=headers)


def lifecycle_response(failure):
    headers = {'Retry-After': str(failure.retry_after)} if failure.retry_after is not None else None
    return error(failure.status_code, failure.message, failure.code, headers=headers)


def create_app(config, *, transport=None, telemetry_file=None):
    key = secret(config.key_file).encode()
    upstream_keys = {name: secret(upstream.key_file) for name, upstream in config.upstreams.items()}
    if (not config.models or set(config.upstreams) - set(ENGINE_IDS) or
            any(model.engine not in config.upstreams or model.max_output >= model.context
                for model in config.models.values()) or
            any(hmac.compare_digest(key, value.encode()) for value in upstream_keys.values())):
        raise ValueError('Invalid gateway routes or overlapping credentials')
    lifecycle_api_token = lifecycle_control_token = None
    if config.lifecycle.enabled:
        if set(config.lifecycle.models) - set(config.models):
            raise ValueError('Lifecycle preflight references unknown models')
        if config.lifecycle.controller == 'dashboard':
            lifecycle_api_token = secret(config.lifecycle.api_token_file)
            lifecycle_control_token = secret(config.lifecycle.control_token_file)
            secrets = [key.decode(), lifecycle_api_token, lifecycle_control_token, *upstream_keys.values()]
            if len({value.encode() if isinstance(value, str) else value for value in secrets}) != len(secrets):
                raise ValueError('Lifecycle credentials must be distinct')
            if not 32 <= len(lifecycle_control_token) <= 512:
                raise ValueError('Invalid lifecycle control token')

    telemetry = (RequestTelemetry(history_file=telemetry_file.with_name('requests-history.json'))
                 if telemetry_file is not None else None)

    async def publish_snapshots():
        failed = False
        while True:
            try:
                await asyncio.to_thread(publish, telemetry_file, telemetry.snapshot())
                failed = False
            except OSError:
                if not failed:
                    logger.warning('Could not publish inference request telemetry')
                failed = True
            await asyncio.sleep(1)

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                     timeout=httpx.Timeout(1800, connect=3, pool=3)) as client:
            app.state.client = client
            lifecycle = None
            if config.lifecycle.enabled:
                lifecycle = ModelLifecycle(
                    config.lifecycle,
                    models={alias: (model.engine, model.name) for alias, model in config.models.items()},
                    upstreams={engine: (upstream.url, upstream_keys[engine])
                               for engine, upstream in config.upstreams.items()},
                    client=client,
                    telemetry=telemetry,
                    api_token=lifecycle_api_token,
                    control_token=lifecycle_control_token,
                )
                await lifecycle.reconcile()
                await lifecycle.start()
            app.state.lifecycle = lifecycle
            publisher = asyncio.create_task(publish_snapshots()) if telemetry is not None else None
            try:
                yield
            finally:
                if lifecycle is not None:
                    await lifecycle.close()
                if publisher is not None:
                    publisher.cancel()
                    with suppress(asyncio.CancelledError):
                        await publisher

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def authorize(request, call_next):
        header = request.headers.get('authorization', '')
        if len(header) > 519 or not hmac.compare_digest(header.encode(), b'Bearer ' + key):
            return error(401, 'A valid inference key is required.', 'invalid_api_key')
        return await call_next(request)

    def request_headers(engine):
        return {'Authorization': 'Bearer ' + upstream_keys[engine], 'Accept-Encoding': 'identity'}

    async def current_models(engine):
        try:
            response = await app.state.client.get(config.upstreams[engine].url + '/v1/models',
                                                  headers=request_headers(engine), timeout=3)
            response.raise_for_status()
            return {row['id']: row for row in response.json()['data']
                    if isinstance(row.get('id'), str) and row.get('status') != {'value': 'unloaded'}}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    @app.get('/v1/models')
    async def models():
        engines = list(config.upstreams)
        snapshots = dict(zip(engines, await asyncio.gather(*(current_models(engine) for engine in engines))))
        # Kmic can stage a smaller operator-selected context for its 27B alias.
        kmic_context = None
        if 'qwen3.8-27b-p100' in snapshots.get('kmic', {}):
            try:
                response = await app.state.client.get(config.upstreams['kmic'].url + '/props',
                                                      headers=request_headers('kmic'), timeout=3)
                response.raise_for_status()
                kmic_context = response.json()['default_generation_settings']['n_ctx']
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                pass
        rows = []
        lifecycle = app.state.lifecycle
        for alias, model in config.models.items():
            context = model.context
            live = snapshots.get(model.engine, {}).get(alias)
            if live:
                metadata = live.get('meta')
                reported = [live.get('max_model_len'), live.get('context_length'),
                            metadata.get('n_ctx') if isinstance(metadata, dict) else None]
                if alias == 'qwen3.8-27b-p100':
                    reported.append(kmic_context)
                context = min([context, *(value for value in reported if type(value) is int and value >= 512)])
            rows.append({'id': alias, 'object': 'model', 'created': 0, 'owned_by': 'p100',
                         'name': model.name, 'engine': model.engine,
                         'available': live is not None,
                         'loaded': live is not None,
                         'loading': bool(lifecycle is not None and lifecycle.is_loading(alias)),
                         'max_model_len': context,
                         'limits': {'max_output_tokens': min(model.max_output, context - 1)},
                         'reasoning': model.reasoning,
                         'architecture': {'input_modalities': ['text', 'image'] if model.vision else ['text'],
                                          'output_modalities': ['text']},
                         'supported_endpoint_types': ['openai']})
        payload = {'object': 'list', 'data': rows}
        if lifecycle is not None:
            status = lifecycle.status()
            payload['lifecycle'] = {
                key: status.get(key)
                for key in ('enabled', 'phase', 'switching', 'target_model',
                            'target_engine', 'old_engine', 'waiters',
                            'elapsed_seconds', 'cooldown_seconds')
            }
        return payload

    @app.get('/api/model-lifecycle')
    async def model_lifecycle_status():
        lifecycle = app.state.lifecycle
        if lifecycle is None:
            return {'enabled': False, 'phase': 'disabled', 'switching': False}
        return lifecycle.status()

    @app.post('/v1/chat/completions')
    async def chat(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 16 * 1024 * 1024:
                return error(413, 'The inference request exceeds 16 MiB.', 'request_too_large')
            body.extend(chunk)
        try:
            payload = json.loads(body)
            alias = payload['model']
            if not isinstance(alias, str):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return error(400, 'The request must specify a model ID.', 'invalid_model')
        model = config.models.get(alias)
        if model is None:
            return error(404, 'Unknown model ID.', 'model_not_found')
        lifecycle = app.state.lifecycle
        if lifecycle is not None:
            admission = await lifecycle.admit(alias, model.engine)
            if admission.error is not None:
                return lifecycle_response(admission.error)
            observation = admission.observation
        else:
            if alias not in await current_models(model.engine):
                return error(503, f'{model.name} is offline. Select and start its engine in P100 Inference Lab.',
                             'model_unavailable')
            observation = telemetry.begin(model.engine, alias) if telemetry is not None else None
        upstream = config.upstreams[model.engine]
        query = app.state.client.build_request('POST', upstream.url + '/v1/chat/completions',
                                               content=bytes(body), headers={
                                                   **request_headers(model.engine), 'Content-Type': 'application/json'})

        def finish(status):
            if observation is not None:
                telemetry.finish(observation, status)

        try:
            response = await app.state.client.send(query, stream=True)
        except httpx.HTTPError:
            finish('failed')
            return error(502, 'The engine connection failed.', 'engine_connection_failed')
        except asyncio.CancelledError:
            finish('interrupted')
            raise
        if not 200 <= response.status_code < 500 or 300 <= response.status_code < 400:
            finish('failed')
            await response.aclose()
            return error(502, 'The engine could not complete the request.', 'engine_error')

        media_type = response.headers.get('content-type', 'application/json')
        event_stream = media_type.partition(';')[0].strip().lower() == 'text/event-stream'
        observer = ResponseObserver(observation, streaming=event_stream) if observation is not None else None
        slot_task = None
        if (observation is not None and telemetry is not None and event_stream
                and 200 <= response.status_code < 300 and model.engine != 'everflow'):
            async def poll_slots():
                while True:
                    await asyncio.sleep(0.5)
                    if telemetry.active.get(observation.summary.id) is not observation:
                        return
                    if telemetry.active_count_for(model.engine) != 1:
                        continue
                    slots = None
                    try:
                        slot_response = await app.state.client.get(
                            upstream.url + '/slots',
                            headers=request_headers(model.engine), timeout=2)
                        slot_response.raise_for_status()
                        slots = slot_response.json()
                    except (httpx.HTTPError, ValueError):
                        slots = None
                    handled = False
                    if slots is not None and telemetry.active.get(observation.summary.id) is observation:
                        handled = observation.observe_slots(slots)
                    if not handled and telemetry.active.get(observation.summary.id) is observation:
                        try:
                            metrics_response = await app.state.client.get(
                                upstream.url + '/metrics',
                                headers=request_headers(model.engine), timeout=2)
                            metrics_response.raise_for_status()
                            if 'json' in metrics_response.headers.get('content-type', '').lower():
                                metrics = metrics_response.json()
                                live = metrics.get('live') if isinstance(metrics, dict) else None
                                if isinstance(live, dict):
                                    observation.observe_strata_live(live)
                        except (httpx.HTTPError, ValueError):
                            pass
            slot_task = asyncio.create_task(poll_slots())

        async def close():
            if slot_task is not None:
                slot_task.cancel()
                with suppress(asyncio.CancelledError):
                    await slot_task
            if observation is not None:
                if response.is_error or observation.upstream_error:
                    finish('failed')
                elif observation.stream_finished:
                    finish('completed')
                else:
                    finish('interrupted')
            await response.aclose()

        async def stream():
            try:
                async for chunk in response.aiter_bytes():
                    if observer is not None:
                        observer.feed(chunk)
                    yield chunk
                if observer is not None:
                    observer.finish()
                    if response.is_error or observation.upstream_error:
                        finish('failed')
                    elif event_stream and not observation.stream_finished:
                        finish('interrupted')
                    else:
                        finish('completed')
            except httpx.HTTPError:
                finish('failed')
                raise
            finally:
                await close()

        headers = {'Content-Type': media_type,
                   'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'}
        return StreamingResponse(stream(), status_code=response.status_code, headers=headers,
                                 background=BackgroundTask(close))

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8090)
    parser.add_argument('--telemetry-file', type=Path)
    args = parser.parse_args()
    address = ipaddress.IPv4Address(args.host)
    if address.is_unspecified or not address.is_private:
        parser.error('Bind to a specific private IPv4 address.')
    config = Configuration.model_validate_json(args.config.read_bytes())
    uvicorn.run(create_app(config, telemetry_file=args.telemetry_file), host=str(address), port=args.port,
                access_log=False)


if __name__ == '__main__':
    main()
