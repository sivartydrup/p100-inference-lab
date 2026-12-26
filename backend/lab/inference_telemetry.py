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

ACTIVE_LIMIT = 12
RECENT_LIMIT = 100
SNAPSHOT_LIMIT = 262144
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
    cache_hit_percent: float | None = Field(default=None, ge=0, le=100)
    prefill_tokens_per_second: float | None = Field(default=None, ge=0)
    generation_tokens_per_second: float | None = Field(default=None, ge=0)


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    sampled_at: float
    active_count: int = Field(ge=0)
    active: list[RequestSummary] = Field(max_length=ACTIVE_LIMIT)
    recent: list[RequestSummary] = Field(max_length=RECENT_LIMIT)


@dataclass
class Observation:
    summary: RequestSummary
    started: float = field(default_factory=time.monotonic)
    upstream_error: bool = False
    stream_finished: bool = False
    native_counts: set[str] = field(default_factory=set)

    usage_cached_tokens: int | None = None
    evaluated_prompt_tokens: int | None = None
    reused_prompt_tokens: int | None = None
    slot_sample: tuple[float, int, int] | None = None

    def observe_cache(self, usage, timings):
        details = usage.get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if type(cached) is int and 0 <= cached < 2**53:
            self.usage_cached_tokens = cached
        evaluated, reused = timings.get("prompt_n"), timings.get("cache_n")
        if type(evaluated) is int and 0 <= evaluated < 2**53:
            self.evaluated_prompt_tokens = evaluated
        if type(reused) is int and 0 <= reused < 2**53:
            self.reused_prompt_tokens = reused

        prompt = self.summary.prompt_tokens if "prompt_tokens" in self.native_counts else None
        cached = self.usage_cached_tokens
        if prompt and cached is not None and cached <= prompt:
            self.summary.cache_hit_percent = 100 * cached / prompt
        elif self.evaluated_prompt_tokens is not None and self.reused_prompt_tokens is not None:
            total = self.evaluated_prompt_tokens + self.reused_prompt_tokens
            self.summary.cache_hit_percent = 100 * self.reused_prompt_tokens / total if total else None
        else:
            self.summary.cache_hit_percent = None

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
        if usage or timings:
            self.observe_cache(usage, timings)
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

    def observe_slots(self, slots):
        if not isinstance(slots, list) or not slots or not all(isinstance(s, dict) for s in slots):
            return False
        if len(slots) != 1:
            return False
        slot = slots[0]
        rich = any(key in slot for key in ("n_prompt_tokens_total", "n_prompt_tokens_processed",
                                          "n_prompt_tokens_cache", "next_token"))
        if not rich:
            return False
        if slot.get("is_processing") is not True:
            return True
        total = slot.get("n_prompt_tokens_total")
        processed = slot.get("n_prompt_tokens_processed")
        cached = slot.get("n_prompt_tokens_cache")
        next_tokens = slot.get("next_token")
        decoded = None
        if isinstance(next_tokens, list) and next_tokens and isinstance(next_tokens[0], dict):
            decoded = next_tokens[0].get("n_decoded")
        total = total if type(total) is int and 0 < total < 2**53 else None
        processed = processed if type(processed) is int and 0 <= processed < 2**53 else None
        cached = cached if type(cached) is int and 0 <= cached < 2**53 else None
        decoded = decoded if type(decoded) is int and 0 <= decoded < 2**53 else None
        if total is not None:
            self.summary.prompt_tokens = total
        if decoded is not None:
            self.summary.completion_tokens = decoded
            if decoded > 0:
                if self.summary.first_output_ms is None:
                    self.summary.first_output_ms = self.elapsed_ms()
                self.summary.status = "responding"
        if (total is not None and cached is not None and cached <= total
                and (cached > 0 or (processed is not None and processed > 0)
                     or (decoded is not None and decoded > 0))):
            self.summary.cache_hit_percent = 100.0 * cached / total
        if processed is None or decoded is None:
            return True
        self._observe_slot_sample(processed, decoded)
        return True

    def observe_strata_live(self, live):
        if not isinstance(live, dict):
            return
        source = live
        slots = live.get("slots")
        if isinstance(slots, list):
            busy = [slot for slot in slots if isinstance(slot, dict) and slot.get("state") not in (None, "idle")]
            if len(busy) == 1:
                source = busy[0]
        state = source.get("state") or live.get("state")
        if state in (None, "idle", "unloaded"):
            return
        prompt = source.get("prompt_tokens")
        if type(prompt) is not int or not (0 < prompt < 2**53):
            prompt = live.get("prompt_tokens")
        prompt = prompt if type(prompt) is int and 0 < prompt < 2**53 else None
        if prompt is not None:
            self.summary.prompt_tokens = prompt
        decoded = source.get("generated")
        if type(decoded) is not int or not (0 <= decoded < 2**53):
            decoded = live.get("generated")
        decoded = decoded if type(decoded) is int and 0 <= decoded < 2**53 else None
        if decoded is not None:
            self.summary.completion_tokens = decoded
            if decoded > 0:
                if self.summary.first_output_ms is None:
                    self.summary.first_output_ms = self.elapsed_ms()
                self.summary.status = "responding"
        reused = live.get("reused")
        if (prompt is not None and type(reused) is int and 0 <= reused <= prompt):
            self.summary.cache_hit_percent = 100.0 * reused / prompt
        processed = source.get("prompt_read")
        if processed is None:
            processed = live.get("prompt_read")
        processed = processed if type(processed) is int and 0 <= processed < 2**53 else None
        if processed is not None and decoded is not None:
            self._observe_slot_sample(processed, decoded)
        rate = source.get("tok_s")
        if type(rate) not in (int, float) or not math.isfinite(rate) or not (0 <= rate < 2**53):
            rate = live.get("tok_s")
        if type(rate) in (int, float) and math.isfinite(rate) and 0 <= rate < 2**53 and rate > 0:
            self.summary.generation_tokens_per_second = rate
        prefill = live.get("prefill_tok_s_mean")
        if type(prefill) in (int, float) and math.isfinite(prefill) and 0 <= prefill < 2**53 and prefill > 0:
            self.summary.prefill_tokens_per_second = prefill

    def _observe_slot_sample(self, processed, decoded):
        now = time.monotonic()
        previous = self.slot_sample
        self.slot_sample = (now, processed, decoded)
        if previous is None:
            return
        elapsed = now - previous[0]
        if elapsed <= 0:
            return
        if decoded > previous[2]:
            rate = (decoded - previous[2]) / elapsed
            if math.isfinite(rate) and 0 <= rate < 2**53:
                self.summary.generation_tokens_per_second = rate
        elif decoded == 0 and processed > previous[1]:
            rate = (processed - previous[1]) / elapsed
            if math.isfinite(rate) and 0 <= rate < 2**53:
                self.summary.prefill_tokens_per_second = rate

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
    def __init__(self, history_file=None):
        self.next_id = 0
        self.active = {}
        self.recent = deque(maxlen=RECENT_LIMIT)
        self.history_file = Path(history_file) if history_file is not None else None
        if self.history_file is not None:
            self._load_history()

    def _load_history(self):
        try:
            data = json.loads(self.history_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            next_id = data.get("next_id")
            if type(next_id) is int and 0 <= next_id < 2**53:
                self.next_id = next_id
            rows = data.get("recent")
        elif isinstance(data, list):
            rows = data
        else:
            return
        if not isinstance(rows, list):
            return
        loaded = []
        for row in rows:
            try:
                loaded.append(RequestSummary.model_validate(row))
            except ValidationError:
                continue
        self.recent = deque(loaded[:RECENT_LIMIT], maxlen=RECENT_LIMIT)
        if self.recent:
            self.next_id = max(self.next_id, max(item.id for item in self.recent))

    def _persist_history(self):
        if self.history_file is None:
            return
        payload = json.dumps({
            "next_id": self.next_id,
            "recent": [item.model_dump(mode="json") for item in self.recent],
        }, separators=(",", ":"))
        try:
            self.history_file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=self.history_file.parent,
                                             prefix=".request-history-", delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.fchmod(stream.fileno(), 0o644)
                    temporary.replace(self.history_file)
                finally:
                    temporary.unlink(missing_ok=True)
        except OSError:
            pass

    def begin(self, engine, model):
        self.next_id += 1
        observation = Observation(RequestSummary(id=self.next_id, engine=engine, model=model[:160],
                                                 started_at=time.time(), status="awaiting_output"))
        self.active[self.next_id] = observation
        return observation

    def active_count_for(self, engine):
        return sum(1 for observation in self.active.values()
                   if observation.summary.engine == engine)

    def finish(self, observation, status):
        summary = observation.summary
        if self.active.pop(summary.id, None) is not None:
            summary.status = status
            summary.duration_ms = observation.elapsed_ms()
            self.recent.appendleft(summary)
            self._persist_history()

    def snapshot(self):
        ids = islice(reversed(self.active), ACTIVE_LIMIT)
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
