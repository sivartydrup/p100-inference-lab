import React, { useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";
import { followTelemetry, readTelemetry } from "./telemetryStream";
import { FanMonitoring, type Fans } from "./FanMonitoring";
import { EngineServices, type Engine } from "./EngineServices";
import type { Library } from "./ModelLibrary";
import { engineNames } from "./engines";

type View = "monitor" | "hardware" | "services";

type GPU = {
  index: string;
  name: string;
  memory_total_mib: number | null;
  memory_used_mib: number | null;
  temperature_c: number | null;
  power_w: number | null;
  utilization_percent: number | null;
  pcie_gen?: number | null;
  pcie_width?: number | null;
  clock_sm_mhz?: number | null;
  clock_memory_mhz?: number | null;
  ecc_mode?: string | null;
  ecc_corrected_volatile?: number | null;
  ecc_uncorrected_volatile?: number | null;
  ecc_corrected_aggregate?: number | null;
  ecc_uncorrected_aggregate?: number | null;
  retired_pages_sbe?: number | null;
  retired_pages_dbe?: number | null;
  retired_pages_pending?: boolean | null;
  power_limit_w?: number | null;
  throttle_reasons?: string[] | null;
  fan_speed_percent?: number | null;
};

type CPU = {
  percent?: number | null;
  model?: string | null;
  cores?: number | null;
  threads?: number | null;
  freq_mhz?: number | null;
  temp_c?: number | null;
  load_avg?: (number | null)[] | null;
};

type Memory = {
  total: number;
  used: number;
  percent: number;
  available?: number;
  cached?: number | null;
  buffers?: number | null;
  shared?: number | null;
  swap_total?: number;
  swap_used?: number;
  swap_percent?: number;
};

type Disk = {
  total?: number | null;
  used?: number | null;
  percent?: number | null;
  device?: string | null;
  read_bytes_per_sec?: number | null;
  write_bytes_per_sec?: number | null;
  temperature_c?: number | null;
};

type Power = {
  gpu_w?: number | null;
  cpu_package_w?: number | null;
  total_w?: number | null;
};

type System = {
  mode: "mock" | "live";
  scope: string;
  cpu_percent: number;
  cpu?: CPU;
  memory: Memory;
  disk: Disk;
  gpus: { available: boolean; devices: GPU[]; message: string | null };
  power?: Power;
  sampled_at: string;
  fans?: Fans;
  telemetry_stream?: boolean;
  sample_sequence?: number;
  sample_age_ms?: number;
};

type InferenceRequest = {
  id: number;
  engine: string;
  model: string;
  started_at: number;
  duration_ms?: number | null;
  first_output_ms?: number | null;
  status: string;
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  cache_hit_percent?: number | null;
  prefill_tokens_per_second?: number | null;
  generation_tokens_per_second?: number | null;
};

type RequestSnapshot = {
  state?: string;
  sampled_at?: number;
  active_count?: number;
  active?: InferenceRequest[];
  recent?: InferenceRequest[];
};

type LifecycleSnapshot = {
  enabled?: boolean;
  phase?: string;
  switching?: boolean;
  target_model?: string | null;
  target_engine?: string | null;
  old_engine?: string | null;
  waiters?: number;
  started_at?: number | null;
  elapsed_seconds?: number | null;
  cooldown_seconds?: number;
  last_error?: { code?: string; message?: string; target_model?: string; retry_after?: number } | null;
};

type EngineRow = Engine & {
  runtime?: { context?: number; total_slots?: number; n_batch?: number; n_ubatch?: number };
};

type Snapshot = {
  system: System;
  engines: {
    items: EngineRow[];
    controls_enabled: boolean;
    requests?: RequestSnapshot;
    lifecycle?: LifecycleSnapshot | null;
  };
  models: Library;
};

const POLL_INTERVAL_MS = 5_000;
const REQUEST_TIMEOUT_MS = 20_000;
const STALE_AFTER_MS = 25_000;
const MODELS_REFRESH_MS = 30_000;
const HISTORY_LIMIT = 60;

const fmt = (value: number | null | undefined, digits = 1) =>
  value == null || !Number.isFinite(value)
    ? "—"
    : value.toLocaleString(undefined, { maximumFractionDigits: digits });

const fmtInt = (value: number | null | undefined) =>
  value == null || !Number.isFinite(value) ? "—" : Math.round(value).toLocaleString();

const fmtBytes = (value: number | null | undefined) => {
  if (value == null || !Number.isFinite(value)) return "—";
  if (value >= 2 ** 30) return fmt(value / 2 ** 30, 1) + " GiB";
  if (value >= 2 ** 20) return fmt(value / 2 ** 20, 1) + " MiB";
  if (value >= 2 ** 10) return fmt(value / 2 ** 10, 1) + " KiB";
  return fmt(value, 0) + " B";
};

const fmtRate = (value: number | null | undefined) =>
  value == null || !Number.isFinite(value) ? "—" : `${fmt(value, 1)} tok/s`;

const fmtByteRate = (value: number | null | undefined) =>
  value == null || !Number.isFinite(value) ? "—" : `${fmtBytes(value)}/s`;

const fmtDuration = (milliseconds: number | null | undefined) => {
  if (milliseconds == null || !Number.isFinite(milliseconds)) return "—";
  return milliseconds < 1000 ? `${fmt(milliseconds, 0)} ms` : `${fmt(milliseconds / 1000, 1)} s`;
};

const fmtTime = (epochSeconds: number) => {
  const date = new Date(epochSeconds * 1000);
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
};

const shortName = (value: string | null | undefined, length = 42) => {
  if (!value) return "—";
  const base = value.replace(/\\/g, "/").split("/").pop() || value;
  return base.length > length ? base.slice(0, length - 1) + "…" : base;
};

const sum = (values: (number | null | undefined)[]) => {
  const present = values.filter((value): value is number => value != null && Number.isFinite(value));
  return present.length ? present.reduce((total, value) => total + value, 0) : null;
};

const average = (values: (number | null | undefined)[]) => {
  const present = values.filter((value): value is number => value != null && Number.isFinite(value));
  return present.length ? present.reduce((total, value) => total + value, 0) / present.length : null;
};

function Sparkline({ values, tone = "accent" }: { values: number[]; tone?: string }) {
  const points = values.filter((value) => Number.isFinite(value));
  if (points.length < 2) return <div className="sparkline sparkline-empty" aria-hidden="true" />;
  const low = Math.min(...points);
  const high = Math.max(...points);
  const range = high - low || 1;
  const coords = points
    .map((value, index) => {
      const x = (index / (points.length - 1)) * 100;
      const y = 32 - ((value - low) / range) * 28;
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(" ");
  return (
    <svg className={"sparkline sparkline-" + tone} viewBox="0 0 100 36" preserveAspectRatio="none" aria-hidden="true">
      <polyline points={coords} fill="none" stroke="currentColor" strokeWidth="2" vectorEffect="non-scaling-stroke" />
    </svg>
  );
}

function Meter({ value, tone }: { value: number | null; tone?: string }) {
  const percent = value == null ? 0 : Math.max(0, Math.min(100, value));
  return (
    <div className="meter" aria-hidden="true">
      <span className={tone ? "meter-" + tone : ""} style={{ width: `${percent}%` }} />
    </div>
  );
}

function MetricCard({ label, value, detail, tone, children }: {
  label: string; value: string; detail?: React.ReactNode; tone?: string; children?: React.ReactNode;
}) {
  return (
    <article className={"metric-card" + (tone ? " tone-" + tone : "")}>
      <div className="metric-label">{label}<span className="info-dot" title={label}>i</span></div>
      <div className="metric-value">{value}</div>
      {detail && <div className="metric-detail">{detail}</div>}
      {children}
    </article>
  );
}

function GpuCard({ gpu, activeEngine, activeRequests, onManage }: {
  gpu: GPU; activeEngine?: EngineRow; activeRequests: InferenceRequest[]; onManage: () => void;
}) {
  const loaded = Boolean(activeEngine);
  const usedGib = (gpu.memory_used_mib ?? 0) / 1024;
  const totalGib = (gpu.memory_total_mib ?? 0) / 1024;
  const memPercent = totalGib ? (usedGib / totalGib) * 100 : 0;
  const activeModel = activeEngine?.configured_model || activeEngine?.serving_profile?.alias || activeEngine?.model || activeEngine?.id;
  const liveWrite = sum(activeRequests.map((request) => request.generation_tokens_per_second));
  return (
    <article className="gpu-card">
      <div className="gpu-card-head">
        <div>
          <span className="eyebrow">
            Card {gpu.index}
            {gpu.pcie_gen ? ` · Gen${gpu.pcie_gen}` : ""}
            {gpu.pcie_width ? ` x${gpu.pcie_width}` : ""}
          </span>
          <h3>{loaded ? shortName(activeModel, 42) : "Free"}</h3>
          <p className="gpu-model">{gpu.name}</p>
        </div>
        <span className={"state-pill " + (loaded ? "pill-loaded" : "pill-idle")}>{loaded ? "Loaded" : "Idle"}</span>
      </div>
      <div className="gpu-readings">
        <div><span>Load</span><strong>{fmt(gpu.utilization_percent, 0)}%</strong></div>
        <div><span>Power</span><strong>{fmt(gpu.power_w, 1)} W</strong></div>
        <div><span>Temp</span><strong>{fmt(gpu.temperature_c, 0)} °C</strong></div>
      </div>
      <div className="gpu-engine-line">
        {loaded ? (
          <>
            <span>Engine: {engineNames[activeEngine!.id] || activeEngine!.id}</span>
            {liveWrite != null && <span>{fmtRate(liveWrite)} writing</span>}
            {activeRequests.length > 0 && <span>{activeRequests.length} active request{activeRequests.length === 1 ? "" : "s"}</span>}
          </>
        ) : (
          <span>No engine loaded · both P100s available</span>
        )}
      </div>
      <div className="gpu-bar-label">
        <span>VRAM {fmt(usedGib, 2)} / {fmt(totalGib, 1)} GiB</span>
        <span>{gpu.clock_sm_mhz ? `${fmtInt(gpu.clock_sm_mhz)} MHz` : "Clock —"}</span>
      </div>
       <Meter value={memPercent} tone={loaded ? "accent" : "muted"} />
      {(gpu.ecc_corrected_volatile != null || gpu.ecc_uncorrected_volatile != null
        || gpu.power_limit_w != null || (gpu.throttle_reasons?.length ?? 0) > 0) && (
        <div className="gpu-health">
          <span>ECC {fmtInt(gpu.ecc_corrected_volatile)}/{fmtInt(gpu.ecc_uncorrected_volatile)}</span>
          {gpu.power_limit_w != null && <span>Limit {fmt(gpu.power_limit_w, 0)} W</span>}
          <span className={gpu.throttle_reasons?.length ? "health-warn" : "health-ok"}>
            {gpu.throttle_reasons?.length ? `Throttled: ${gpu.throttle_reasons.join(", ")}` : "No throttle"}
          </span>
        </div>
      )}
      <div className="gpu-card-foot">
        <span className="muted">
          {gpu.clock_memory_mhz ? `HBM ${fmtInt(gpu.clock_memory_mhz)} MHz` : "HBM clock —"}
        </span>
        <button type="button" className="secondary" onClick={onManage}>Manage engines</button>
      </div>
    </article>
  );
}

function RequestStatus({ status }: { status: string }) {
  const tone =
    status === "completed" ? "pill-loaded" :
      status === "failed" ? "pill-failed" :
        status === "interrupted" ? "pill-warn" :
          "pill-active";
  const label = status.replace(/_/g, " ");
  return <span className={"state-pill " + tone}>{label}</span>;
}

function App() {
  const [token, setToken] = useState("");
  const [connected, setConnected] = useState(false);
  const [data, setData] = useState<Snapshot | null>(null);
  const [error, setError] = useState("");
  const [receivedAt, setReceivedAt] = useState<number | null>(null);
  const [now, setNow] = useState(Date.now());
  const [refreshSequence, setRefreshSequence] = useState(0);
  const [view, setView] = useState<View>("monitor");
  const [history, setHistory] = useState<System[]>([]);
  const streaming = useRef(false);
  const modelsRef = useRef<Library | null>(null);
  const modelsFetchedAt = useRef(0);
  const [streamStatus, setStreamStatus] = useState("Polling every 5 seconds");
  const streamAvailable = data?.system.telemetry_stream === true;
  const requestStreamAvailable = data?.engines.requests != null && data.engines.requests.state !== "not_configured";

  const recordSystem = (system: System) => {
    setHistory((previous) => [...previous.slice(-(HISTORY_LIMIT - 1)), system]);
  };

  useEffect(() => {
    if (!connected || !streamAvailable) return;
    let disposed = false, controller: AbortController | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined, wake: (() => void) | undefined;
    const visibility = () => { controller?.abort(); wake?.(); };
    document.addEventListener("visibilitychange", visibility);
    const pause = () => new Promise<void>((resolve) => {
      wake = resolve; timer = setTimeout(resolve, 2_000);
    }).finally(() => { clearTimeout(timer); wake = undefined; });
    async function connectStream() {
      while (!disposed) {
        if (document.hidden) { await pause(); continue; }
        controller = new AbortController();
        setStreamStatus("Connecting live telemetry · polling fallback");
        try {
          await readTelemetry<System>(token, controller, (system) => {
            if (disposed || controller?.signal.aborted || document.hidden) return;
            streaming.current = true;
            setStreamStatus("Streaming updates · about every second");
            setData((previous) => previous ? { ...previous, system } : previous);
            recordSystem(system);
            const received = Date.now() - (system.sample_age_ms || 0);
            setReceivedAt(received);
            setNow(Date.now());
          });
        } catch { /* Continue polling fallback while reconnecting. */ }
        streaming.current = false;
        if (!disposed) {
          setStreamStatus("Live stream paused · polling every 5 seconds");
          await pause();
        }
      }
    }
    void connectStream();
    return () => {
      disposed = true;
      streaming.current = false;
      controller?.abort();
      clearTimeout(timer);
      wake?.();
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [connected, streamAvailable, token, refreshSequence]);

  useEffect(() => {
    if (!connected || !requestStreamAvailable) return;
    return followTelemetry<{ requests?: RequestSnapshot }>(
      "/api/inference/stream", token, (frame) => {
        if (!frame.requests) return;
        setData((previous) => previous ? {
          ...previous,
          engines: { ...previous.engines, requests: frame.requests },
        } : previous);
      },
    );
  }, [connected, requestStreamAvailable, token]);

  async function api(path: string, signal: AbortSignal) {
    const response = await fetch("/api/" + path, {
      signal,
      headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
      cache: "no-store",
    });
    if (!response.ok) {
      throw new Error(
        response.status === 401
          ? "Authentication failed. Check your token."
          : "Request failed (" + response.status + "). Check the backend.",
      );
    }
    return response.json();
  }

  useEffect(() => {
    if (!connected) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    modelsRef.current = null;
    modelsFetchedAt.current = 0;
    const updateAge = () => setNow(Date.now());
    const ageTimer = setInterval(updateAge, 1_000);
    document.addEventListener("visibilitychange", updateAge);
    const poll = async () => {
      const controller = new AbortController();
      const startedAt = Date.now();
      let timedOut = false;
      const deadline = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, REQUEST_TIMEOUT_MS);
      try {
        const modelsDue = !modelsRef.current || Date.now() - modelsFetchedAt.current >= MODELS_REFRESH_MS;
        const modelsRequest: Promise<Library> = modelsDue
          ? api("models", controller.signal)
          : Promise.resolve(modelsRef.current as Library);
        const [system, engines, models] = await Promise.all([
          api("system", controller.signal),
          api("engines", controller.signal),
          modelsRequest,
        ]);
        if (Date.now() - startedAt >= REQUEST_TIMEOUT_MS) {
          timedOut = true;
          throw new Error("Snapshot deadline exceeded");
        }
        if (modelsDue) {
          modelsRef.current = models;
          modelsFetchedAt.current = Date.now();
        }
        if (!disposed) {
          setData((previous) => ({
            system: streaming.current && previous ? previous.system : system,
            engines,
            models,
          }));
          if (!streaming.current) {
            const received = Date.now() - (system.sample_age_ms || 0);
            setReceivedAt(received);
            recordSystem(system);
          }
          setNow(Date.now());
          setError("");
        }
      } catch (caught) {
        if (!disposed) {
          setError(
            timedOut
              ? `Refresh timed out after ${REQUEST_TIMEOUT_MS / 1000} seconds. Retrying automatically.`
              : (caught as Error).message,
          );
        }
      } finally {
        clearTimeout(deadline);
        controller.abort();
        if (!disposed) timer = setTimeout(poll, POLL_INTERVAL_MS);
      }
    };
    void poll();
    return () => {
      disposed = true;
      clearTimeout(timer);
      clearInterval(ageTimer);
      document.removeEventListener("visibilitychange", updateAge);
    };
  }, [connected, token, refreshSequence]);

  const stale = Boolean(
    data && (error || receivedAt === null || now - receivedAt >= STALE_AFTER_MS),
  );

  const activeRequests = data?.engines.requests?.active ?? [];
  const recentRequests = data?.engines.requests?.recent ?? [];
  const allRequests = useMemo(() => {
    const byId = new Map<number, InferenceRequest>();
    [...recentRequests, ...activeRequests].forEach((request) => byId.set(request.id, request));
    return [...byId.values()].sort((a, b) => b.started_at - a.started_at).slice(0, 100);
  }, [activeRequests, recentRequests]);
  const activeEngine = data?.engines.items.find((engine) =>
    engine.state === "active" || engine.state === "activating" || engine.ready);
  const gpus = data?.system.gpus.devices ?? [];
  const cpu = data?.system.cpu;
  const disk = data?.system.disk;
  const power = data?.system.power;
  const memory = data?.system.memory;
  const activeWriting = sum(activeRequests.map((request) => request.generation_tokens_per_second));
  const activeReading = sum(activeRequests.map((request) => request.prefill_tokens_per_second));
  const recentWriting = average(recentRequests.slice(0, 10).map((request) => request.generation_tokens_per_second));
  const recentReading = average(recentRequests.slice(0, 10).map((request) => request.prefill_tokens_per_second));
  const writingValue = activeRequests.length ? activeWriting : recentWriting;
  const readingValue = activeRequests.length ? activeReading : recentReading;
  const cacheSamples = [...activeRequests, ...recentRequests.slice(0, 10)]
    .map((request) => request.cache_hit_percent)
    .filter((value): value is number => value != null && Number.isFinite(value));
  const cacheAverage = cacheSamples.length
    ? cacheSamples.reduce((total, value) => total + value, 0) / cacheSamples.length
    : null;
  const slotTotal = activeEngine?.runtime?.total_slots ?? activeEngine?.serving_profile?.generation_slots ?? 1;
  const activeSlots = activeEngine ? Math.min(activeRequests.length, slotTotal) : activeRequests.length;
  const queuedSlots = activeEngine ? Math.max(0, activeRequests.length - slotTotal) : 0;
  const diskHistory = history.map((sample) => (sample.disk?.read_bytes_per_sec ?? 0) + (sample.disk?.write_bytes_per_sec ?? 0));
  const tempHistory = history.map((sample) => sample.cpu?.temp_c ?? NaN).filter(Number.isFinite);
  const powerHistory = history.map((sample) => sample.power?.total_w ?? sample.power?.gpu_w ?? NaN).filter(Number.isFinite);
  const gpuPower = power?.gpu_w ?? sum(gpus.map((gpu) => gpu.power_w));
  const cpuTemp = cpu?.temp_c;
  const connectionLabel = connected && data
    ? stale
      ? "Stale / no live data"
      : data.system.mode === "mock"
        ? "Mock data"
        : "Live"
    : "Disconnected";
  const ageSeconds = receivedAt == null ? null : Math.max(0, Math.round((now - receivedAt) / 1000));
  const lifecycle = data?.engines.lifecycle;
  const switchingModel = Boolean(lifecycle?.switching);
  const lifecycleFailed = !switchingModel && lifecycle?.phase === "failed" && lifecycle?.last_error;
  const lifecyclePhase = lifecycle?.phase || "switching";
  const lifecycleElapsed = lifecycle?.started_at
    ? Math.max(0, Math.round(now / 1000 - lifecycle.started_at))
    : null;
  const lifecyclePhaseLabel =
    lifecyclePhase === "loading" ? "Loading model" :
      lifecyclePhase === "starting" ? "Starting engine" :
        lifecyclePhase === "stopping" ? "Stopping previous engine" :
          lifecyclePhase === "rollback" ? "Restoring previous engine" :
            "Switching model";
  const lifecycleSteps = ["stopping", "starting", "loading"] as const;
  const lifecycleStepIndex = lifecycleSteps.indexOf(lifecyclePhase as typeof lifecycleSteps[number]);

  function disconnect() {
    setConnected(false);
    setToken("");
    setData(null);
    setError("");
    setReceivedAt(null);
    setHistory([]);
  }

  if (!connected) {
    return (
      <div className="login-shell">
        <header className="topbar">
          <div className="brand"><span className="brand-mark">P100</span><span className="brand-sub">INFERENCE LAB</span></div>
          <span className="topbar-status"><span className="status-dot status-off" />Disconnected</span>
        </header>
        <main className="login-main">
          <section className="login-card">
            <span className="eyebrow">HOST DASHBOARD</span>
            <h1>Connect to your lab</h1>
            <p>Enter the backend access token. It stays in memory for this tab only.</p>
            <form onSubmit={(event) => { event.preventDefault(); setConnected(true); }}>
              <label>
                Access token
                <input
                  type="password"
                  autoComplete="off"
                  value={token}
                  minLength={32}
                  required
                  onChange={(event) => setToken(event.target.value)}
                />
              </label>
              <button type="submit">Connect</button>
            </form>
            <p className="muted">
              On a trusted LAN, open http://192.168.0.188:3000. HTTP is unencrypted; use an SSH tunnel or HTTPS on untrusted networks.
            </p>
          </section>
        </main>
      </div>
    );
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand"><span className="brand-mark">P100</span><span className="brand-sub">INFERENCE LAB</span></div>
        <nav className="tabs" aria-label="Dashboard sections">
          {(["monitor", "hardware", "services"] as View[]).map((item) => (
            <button
              key={item}
              type="button"
              className={"tab" + (view === item ? " tab-active" : "")}
              aria-current={view === item ? "page" : undefined}
              onClick={() => setView(item)}
            >
              {item === "monitor" ? "Monitor" : item === "hardware" ? "Hardware" : "Services & models"}
            </button>
          ))}
        </nav>
        <div className="topbar-right">
          <span className="topbar-status" title={streamAvailable ? streamStatus : "Polling every 5 seconds"}>
            <span className={"status-dot " + (stale ? "status-warn" : "status-on")} />
            {connectionLabel}
            {ageSeconds != null && <span className="status-meta">· {ageSeconds}s ago</span>}
          </span>
          <button type="button" className="secondary compact" onClick={disconnect}>Disconnect</button>
        </div>
      </header>

      <main className="content">
        {(error || stale) && (
          <p id="telemetry-warning" role="alert" className="error">
            {error || `No fresh sample received in ${STALE_AFTER_MS / 1000} seconds.`}{" "}
            {data && "Showing the last successful sample; data is stale."}
          </p>
        )}
        {switchingModel && lifecycle && (
          <section className="lifecycle-banner" role="status" aria-live="polite">
            <span className="lifecycle-spinner" aria-hidden="true" />
            <div className="lifecycle-copy">
              <span className="eyebrow">MODEL SWITCH · {lifecyclePhaseLabel.toUpperCase()}</span>
              <h2>{lifecyclePhaseLabel}</h2>
              <p className="muted">
                {shortName(engineNames[lifecycle.target_engine || ""] || lifecycle.target_engine || "Target model", 34)}
                {lifecycle.target_model && <> · <code>{shortName(lifecycle.target_model, 46)}</code></>}
                {lifecycle.old_engine && <> · replacing {engineNames[lifecycle.old_engine] || lifecycle.old_engine}</>}
                {lifecycleElapsed != null && <> · {lifecycleElapsed}s elapsed</>}
                {lifecycle.waiters ? <> · {lifecycle.waiters} waiting</> : null}
              </p>
              <div className="lifecycle-steps" aria-label="Model switch progress">
                {lifecycleSteps.map((step, index) => (
                  <span key={step} className={
                    step === lifecyclePhase ? "lifecycle-step lifecycle-step-current" :
                      lifecycleStepIndex >= 0 && index < lifecycleStepIndex ? "lifecycle-step lifecycle-step-done" :
                        "lifecycle-step"
                  }>{step}</span>
                ))}
              </div>
            </div>
          </section>
        )}
        {lifecycleFailed && lifecycle && (
          <section className="lifecycle-banner lifecycle-banner-error" role="alert">
            <div className="lifecycle-copy">
              <span className="eyebrow">MODEL SWITCH · FAILED</span>
              <p>{lifecycle.last_error?.message || "The model switch failed."}</p>
            </div>
          </section>
        )}
        {!data ? (
          <p className="empty">Waiting for telemetry…</p>
        ) : view === "monitor" ? (
          <>
            <section className="metric-grid metric-grid-top" aria-label="Inference summary">
              <MetricCard
                label="Writing"
                value={fmtRate(writingValue)}
                detail={activeRequests.length
                  ? `${activeRequests.length} active request${activeRequests.length === 1 ? "" : "s"}`
                  : "Recent requests average"}
                tone="violet"
              />
              <MetricCard
                label="Prompt reading"
                value={fmtRate(readingValue)}
                detail={activeRequests.length ? "Active request prefill" : "Recent requests average"}
                tone="blue"
              />
              <MetricCard
                label="Cache reuse"
                value={cacheAverage == null ? "—" : `${fmt(cacheAverage, 1)}%`}
                detail={cacheSamples.length
                  ? `Average across ${cacheSamples.length} request${cacheSamples.length === 1 ? "" : "s"}`
                  : "No prompt cache data yet"}
                tone="green"
              />
              <MetricCard
                label="Active slots"
                value={activeEngine ? `${activeSlots} / ${slotTotal}` : `${activeRequests.length}`}
                detail={activeEngine
                  ? `${activeEngine.configured_model || activeEngine.serving_profile?.alias || activeEngine.id} · ${queuedSlots} queued`
                  : "No engine loaded"}
                tone="amber"
              />
            </section>

            <section className="metric-grid" aria-label="Host summary">
              <MetricCard
                label="Processor"
                value={`${fmt(cpu?.percent ?? data.system.cpu_percent, 0)}%`}
                detail={cpu?.model ? `${cpu.model} · ${cpu.threads ?? cpu.cores ?? "—"} threads${cpu.cores ? ` · ${cpu.cores} cores` : ""}` : "CPU utilization"}
                tone="green"
              >
                <div className="metric-subrow">
                  <span>{cpu?.freq_mhz ? `${fmt(cpu.freq_mhz, 0)} MHz` : "Frequency —"}</span>
                  <span>{cpuTemp != null ? `${fmt(cpuTemp, 0)} °C` : "Temp —"}</span>
                </div>
              </MetricCard>
              <MetricCard
                label="Memory"
                value={`${fmt((memory?.used ?? 0) / 2 ** 30, 1)} / ${fmt((memory?.total ?? 0) / 2 ** 30, 0)} GiB`}
                detail={`${fmt(memory?.percent, 1)}% used · ${fmtBytes(memory?.shared)} shared · ${fmtBytes(memory?.available)} available`}
                tone="blue"
              >
                <Meter value={memory?.percent ?? null} tone="blue" />
              </MetricCard>
              <MetricCard
                label="Drives"
                value={fmt(disk?.percent, 1) + "%"}
                detail={`${disk?.device || "storage"}${disk?.temperature_c != null ? ` · ${fmt(disk.temperature_c, 0)} °C` : ""}`}
                tone="violet"
              >
                <Meter value={disk?.percent ?? null} tone="violet" />
                <div className="metric-subrow">
                  <span>read {fmtByteRate(disk?.read_bytes_per_sec)}</span>
                  <span>write {fmtByteRate(disk?.write_bytes_per_sec)}</span>
                </div>
                <Sparkline values={diskHistory} tone="violet" />
              </MetricCard>
              <MetricCard
                label="Power"
                value={power?.total_w != null ? `${fmt(power.total_w, 1)} W`
                  : gpuPower == null ? "—" : `${fmt(gpuPower, 1)} W`}
                detail={power?.cpu_package_w != null
                  ? `GPU ${fmt(gpuPower, 1)} W · CPU package ${fmt(power.cpu_package_w, 1)} W`
                  : "GPU total · CPU package unavailable"}
                tone="amber"
              >
                <Sparkline values={powerHistory} tone="amber" />
              </MetricCard>
            </section>

            <section aria-label="GPU cards">
              <div className="section-heading">
                <div><span className="eyebrow">ACCELERATORS</span><h2>P100 cards</h2></div>
                <span className="muted">{gpus.length} card{gpus.length === 1 ? "" : "s"} detected</span>
              </div>
              {gpus.length ? (
                <div className="gpu-grid">
                  {gpus.map((gpu) => (
                    <GpuCard
                      key={gpu.index}
                      gpu={gpu}
                      activeEngine={activeEngine}
                      activeRequests={activeRequests}
                      onManage={() => setView("services")}
                    />
                  ))}
                </div>
              ) : (
                <p className="empty">No GPUs reported. {data.system.gpus.message || ""}</p>
              )}
            </section>

            <section className="activity-panel" aria-label="Active requests">
              <div>
                <span className="eyebrow">QUEUE & ACTIVE</span>
                <h2>{activeRequests.length ? `${activeRequests.length} active request${activeRequests.length === 1 ? "" : "s"}` : "Nothing active"}</h2>
                <p className="muted">
                  {activeEngine
                    ? `${engineNames[activeEngine.id] || activeEngine.id} · gateway forwards requests directly to the engine.`
                    : "No engine loaded. Start an engine from Services & models."}
                </p>
              </div>
              <div className="activity-chips">
                {activeRequests.map((request) => (
                  <div className="request-chip" key={request.id}>
                    <span className="status-dot status-on" />
                    <div><strong>{shortName(engineNames[request.engine] || request.model, 30)}</strong><small><RequestStatus status={request.status} /></small></div>
                    <span>{fmtRate(request.generation_tokens_per_second)}</span>
                  </div>
                ))}
                {!activeRequests.length && <span className="muted">Queue idle · last {recentRequests.length} requests retained</span>}
              </div>
            </section>

            <section className="panel request-panel" aria-label="Recent requests">
              <div className="panel-head">
                <div><span className="eyebrow">RECENT REQUESTS</span><h2>Gateway activity</h2></div>
                <span className="muted">Showing {allRequests.length} of last 100</span>
              </div>
              {allRequests.length ? (
                <div className="table-wrap">
                  <table className="request-table">
                    <thead>
                      <tr>
                        <th>Time</th><th>Model / engine</th><th>Prompt</th><th>Reading</th><th>Written</th><th>Writing</th><th>Cache</th><th>TTFT</th><th>Duration</th><th>Result</th>
                      </tr>
                    </thead>
                    <tbody>
                      {allRequests.map((request) => (
                        <tr key={request.id}>
                          <td>{fmtTime(request.started_at)}</td>
                          <td><strong>{shortName(engineNames[request.engine] || request.model, 34)}</strong><small>{shortName(request.model, 38)}</small></td>
                          <td>{fmtInt(request.prompt_tokens)}</td>
                          <td className="value-blue">{fmtRate(request.prefill_tokens_per_second)}</td>
                          <td>{fmtInt(request.completion_tokens)}</td>
                          <td className="value-violet">{fmtRate(request.generation_tokens_per_second)}</td>
                          <td>{request.cache_hit_percent == null ? "—" : `${fmt(request.cache_hit_percent, 1)}%`}</td>
                          <td>{fmtDuration(request.first_output_ms)}</td>
                          <td>{fmtDuration(request.duration_ms)}</td>
                          <td><RequestStatus status={request.status} /></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="empty">No gateway requests recorded yet. Start an engine and send a request through the gateway to populate this table.</p>
              )}
            </section>
          </>
        ) : view === "hardware" ? (
          <>
            <section className="detail-grid" aria-label="Hardware details">
              <article className="detail-card">
                <span className="eyebrow">PROCESSOR</span>
                <h2>{cpu?.model || "CPU"}</h2>
                <dl>
                  <dt>Utilization</dt><dd>{fmt(cpu?.percent ?? data.system.cpu_percent, 1)}%</dd>
                  <dt>Cores</dt><dd>{cpu?.cores ?? "—"}</dd>
                  <dt>Threads</dt><dd>{cpu?.threads ?? cpu?.cores ?? "—"}</dd>
                  <dt>Frequency</dt><dd>{cpu?.freq_mhz ? `${fmt(cpu.freq_mhz, 0)} MHz` : "—"}</dd>
                  <dt>Temperature</dt><dd>{cpuTemp != null ? `${fmt(cpuTemp, 1)} °C` : "Unavailable"}</dd>
                  <dt>Load average</dt><dd>{cpu?.load_avg ? cpu.load_avg.map((value) => fmt(value, 2)).join(" / ") : "—"}</dd>
                </dl>
                <Meter value={cpu?.percent ?? data.system.cpu_percent} tone="green" />
                <Sparkline values={tempHistory} tone="green" />
              </article>
              <article className="detail-card">
                <span className="eyebrow">MEMORY</span>
                <h2>{fmt((memory?.used ?? 0) / 2 ** 30, 1)} / {fmt((memory?.total ?? 0) / 2 ** 30, 0)} GiB</h2>
                <dl>
                  <dt>Used</dt><dd>{fmt(memory?.percent, 1)}%</dd>
                  <dt>Available</dt><dd>{fmtBytes(memory?.available)}</dd>
                  <dt>Cached</dt><dd>{fmtBytes(memory?.cached)}</dd>
                  <dt>Shared</dt><dd>{fmtBytes(memory?.shared)}</dd>
                  <dt>Swap</dt><dd>{memory?.swap_total ? `${fmt((memory.swap_used ?? 0) / 2 ** 30, 2)} / ${fmt(memory.swap_total / 2 ** 30, 1)} GiB (${fmt(memory.swap_percent, 1)}%)` : "—"}</dd>
                </dl>
                <Meter value={memory?.percent ?? null} tone="blue" />
              </article>
              <article className="detail-card">
                <span className="eyebrow">DRIVES</span>
                <h2>{disk?.device || "NVMe"}</h2>
                <dl>
                  <dt>Filesystem used</dt><dd>{fmt(disk?.percent, 1)}% ({fmtBytes(disk?.used)} / {fmtBytes(disk?.total)})</dd>
                  <dt>Temperature</dt><dd>{disk?.temperature_c != null ? `${fmt(disk.temperature_c, 1)} °C` : "Unavailable"}</dd>
                  <dt>Read</dt><dd>{fmtByteRate(disk?.read_bytes_per_sec)}</dd>
                  <dt>Write</dt><dd>{fmtByteRate(disk?.write_bytes_per_sec)}</dd>
                </dl>
                <Meter value={disk?.percent ?? null} tone="violet" />
                <Sparkline values={diskHistory} tone="violet" />
              </article>
              <article className="detail-card">
                <span className="eyebrow">POWER</span>
                <h2>{power?.total_w != null ? `${fmt(power.total_w, 1)} W` : gpuPower != null ? `${fmt(gpuPower, 1)} W GPU` : "Unavailable"}</h2>
                <dl>
                  <dt>GPU total</dt><dd>{gpuPower != null ? `${fmt(gpuPower, 1)} W` : "—"}</dd>
                  <dt>CPU package</dt><dd>{power?.cpu_package_w != null ? `${fmt(power.cpu_package_w, 1)} W` : "Unavailable"}</dd>
                  <dt>Combined</dt><dd>{power?.total_w != null ? `${fmt(power.total_w, 1)} W` : "—"}</dd>
                </dl>
                <Sparkline values={powerHistory} tone="amber" />
              </article>
            </section>
            <section className="panel" aria-label="GPU details">
              <div className="panel-head"><div><span className="eyebrow">ACCELERATORS</span><h2>GPU detail</h2></div></div>
              <div className="gpu-grid">
                {gpus.map((gpu) => (
                  <article className="detail-card" key={gpu.index}>
                    <span className="eyebrow">Card {gpu.index}{gpu.pcie_gen ? ` · Gen${gpu.pcie_gen}` : ""}{gpu.pcie_width ? ` x${gpu.pcie_width}` : ""}</span>
                    <h2>{gpu.name}</h2>
                    <dl>
                      <dt>VRAM</dt><dd>{fmt(gpu.memory_used_mib, 0)} / {fmt(gpu.memory_total_mib, 0)} MiB</dd>
                      <dt>Utilization</dt><dd>{fmt(gpu.utilization_percent, 0)}%</dd>
                      <dt>Power</dt><dd>{fmt(gpu.power_w, 1)} W</dd>
                      <dt>Power limit</dt><dd>{gpu.power_limit_w != null ? `${fmt(gpu.power_limit_w, 0)} W` : "—"}</dd>
                      <dt>Temperature</dt><dd>{fmt(gpu.temperature_c, 0)} °C</dd>
                      <dt>ECC mode</dt><dd>{gpu.ecc_mode ?? "—"}</dd>
                      <dt>ECC errors</dt><dd>{fmtInt(gpu.ecc_corrected_volatile)} corrected / {fmtInt(gpu.ecc_uncorrected_volatile)} uncorrected</dd>
                      <dt>Retired pages</dt><dd>SBE {fmtInt(gpu.retired_pages_sbe)} · DBE {fmtInt(gpu.retired_pages_dbe)} · pending {gpu.retired_pages_pending == null ? "—" : gpu.retired_pages_pending ? "yes" : "no"}</dd>
                      <dt>Throttle</dt><dd className={gpu.throttle_reasons?.length ? "health-warn" : "health-ok"}>{gpu.throttle_reasons?.length ? gpu.throttle_reasons.join(", ") : "None"}</dd>
                      <dt>GPU fan</dt><dd>{gpu.fan_speed_percent != null ? `${fmt(gpu.fan_speed_percent, 0)}%` : "N/A"}</dd>
                    </dl>
                  </article>
                ))}
              </div>
            </section>
            <FanMonitoring fans={data.system.fans} stale={stale} token={token} />
          </>
        ) : (
          <div className="services-view">
            <EngineServices
              items={data.engines.items}
              controlsEnabled={data.engines.controls_enabled}
              token={token}
              stale={stale}
              switching={switchingModel}
              library={data.models}
              refresh={() => setRefreshSequence((value) => value + 1)}
            />
          </div>
        )}
      </main>
      <footer className="footer">
        P100 Inference Lab · {data?.system.scope || "No inference requests are issued by this dashboard."}
      </footer>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
