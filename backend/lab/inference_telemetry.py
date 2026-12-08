"""Bounded gateway request summaries and the dashboard's snapshot reader."""

from collections import deque
from dataclasses import dataclass, field
from itertools import islice
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

RECENT_LIMIT = 12
SNAPSHOT_LIMIT = 32768
MAX_AGE_SECONDS = 15


class RequestSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    id: int = Field(gt=0)
    engine: str = Field(max_length=32)
    model: str = Field(max_length=160)
    started_at: float = Field(ge=0)
    duration_ms: float | None = Field(default=None, ge=0)
    first_output_ms: float | None = Field(default=None, ge=0)
    status: Literal["awaiting_output", "responding", "completed", "failed", "interrupted"]
    prompt_tokens: int | None = Field(default=None, ge=0, le=2**53 - 1)
    completion_tokens: int | None = Field(default=None, ge=0, le=2**53 - 1)
    prefill_tokens_per_second: float | None = Field(default=None, ge=0)
    generation_tokens_per_second: float | None = Field(default=None, ge=0)


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    sampled_at: float
    active_count: int = Field(ge=0)
    active: list[RequestSummary] = Field(max_length=RECENT_LIMIT)
    recent: list[RequestSummary] = Field(max_length=RECENT_LIMIT)


@dataclass
class Observation:
    summary: RequestSummary
    started: float = field(default_factory=time.monotonic)
    upstream_error: bool = False
    stream_finished: bool = False
    native_counts: set[str] = field(default_factory=set)

    def observe(self, data, *, streaming):
        if not isinstance(data, dict):
            return
        self.upstream_error |= bool(data.get("error"))
        usage, timings = data.get("usage"), data.get("timings")
        usage = usage if isinstance(usage, dict) else {}
        timings = timings if isinstance(timings, dict) else {}
        for name, timing in (("prompt_tokens", "prompt_n"), ("completion_tokens", "predicted_n")):
            value = usage.get(name)
            if type(value) is int and 0 <= value < 2**53:
                setattr(self.summary, name, value)
                self.native_counts.add(name)
            elif name not in self.native_counts:
                value = timings.get(timing)
                if type(value) is int and 0 <= value < 2**53:
                    setattr(self.summary, name, value)
        for name, timing in (("prefill_tokens_per_second", "prompt_per_second"),
                             ("generation_tokens_per_second", "predicted_per_second")):
            value = timings.get(timing)
            if type(value) in (int, float) and 0 <= value < 2**53 and math.isfinite(value):
                setattr(self.summary, name, value)
        choices = data.get("choices")
        if streaming and isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                self.stream_finished |= bool(choice.get("finish_reason"))
                delta = choice.get("delta")
                if (self.summary.first_output_ms is None and isinstance(delta, dict)
                        and any(delta.get(key) for key in ("content", "reasoning_content", "reasoning",
                                                          "tool_calls", "function_call", "refusal"))):
                    self.summary.first_output_ms = self.elapsed_ms()
                    self.summary.status = "responding"

    def elapsed_ms(self):
        return round((time.monotonic() - self.started) * 1000, 1)


class ResponseObserver:
    """Extract structured metrics while forwarding upstream bytes unchanged."""

    def __init__(self, observation, *, streaming):
        self.observation = observation
        self.streaming = streaming
        self.buffer = bytearray()
        self.skipping = False

    def parse(self, payload):
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError):
            return
        self.observation.observe(data, streaming=self.streaming)

    def feed(self, chunk):
        if not self.streaming:
            if not self.skipping:
                if len(self.buffer) + len(chunk) <= 1024 * 1024:
                    self.buffer.extend(chunk)
                else:
                    self.buffer.clear()
                    self.skipping = True
            return
        # OpenAI chat sends one data line per event. Skip oversize lines and resume at the next line.
        start = 0
        while start < len(chunk):
            end = chunk.find(b"\n", start)
            boundary = len(chunk) if end == -1 else end
            if len(self.buffer) + boundary - start > 128 * 1024:
                self.buffer.clear()
                self.skipping = True
            if not self.skipping:
                self.buffer.extend(chunk[start:boundary])
            if end == -1:
                break
            self.finish_line()
            self.skipping = False
            start = end + 1

    def finish_line(self):
        if self.buffer.startswith(b"data:"):
            payload = self.buffer[5:].strip()
            if payload == b"[DONE]":
                self.observation.stream_finished = True
            else:
                self.parse(payload)
        self.buffer.clear()

    def finish(self):
        if self.streaming:
            self.finish_line()
        elif self.buffer:
            self.parse(self.buffer)


class RequestTelemetry:
    def __init__(self):
        self.next_id = 0
        self.active = {}
        self.recent = deque(maxlen=RECENT_LIMIT)

    def begin(self, engine, model):
        self.next_id += 1
        observation = Observation(RequestSummary(id=self.next_id, engine=engine, model=model[:160],
                                                 started_at=time.time(), status="awaiting_output"))
        self.active[self.next_id] = observation
        return observation

    def finish(self, observation, status):
        summary = observation.summary
        if self.active.pop(summary.id, None) is not None:
            summary.status = status
            summary.duration_ms = observation.elapsed_ms()
            self.recent.appendleft(summary)

    def snapshot(self):
        ids = islice(reversed(self.active), RECENT_LIMIT)
        active = [self.active[key] for key in ids]
        return Snapshot(sampled_at=time.time(), active_count=len(self.active),
                        active=[item.summary.model_copy(update={"duration_ms": item.elapsed_ms()}) for item in active],
                        recent=list(self.recent)).model_dump_json()


def publish(path, snapshot):
    file = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            file.write(snapshot)
        os.chmod(temporary, 0o644)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_snapshot(path):
    if path is None:
        return {"state": "not_configured"}
    try:
        with Path(path).open("rb") as file:
            raw = file.read(SNAPSHOT_LIMIT + 1)
        if len(raw) > SNAPSHOT_LIMIT:
            return {"state": "unavailable"}
        snapshot = Snapshot.model_validate_json(raw)
    except (OSError, ValidationError):
        return {"state": "unavailable"}
    if not 0 <= time.time() - snapshot.sampled_at <= MAX_AGE_SECONDS:
        return {"state": "unavailable"}
    return {"state": "live", **snapshot.model_dump()}
