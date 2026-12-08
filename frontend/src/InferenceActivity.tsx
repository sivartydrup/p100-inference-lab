import { Fragment } from 'react';
import type { Engine } from './EngineServices';
import { engineNames } from './engines';

const statuses = {
  awaiting_output: 'Awaiting output',
  responding: 'Responding',
  completed: 'Completed',
  failed: 'Failed',
  interrupted: 'Interrupted',
};

type InferenceRequest = {
  id: number;
  engine: string;
  model: string;
  started_at: number;
  status: keyof typeof statuses;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  prefill_tokens_per_second: number | null;
  generation_tokens_per_second: number | null;
  first_output_ms: number | null;
  duration_ms: number | null;
};

export type RequestActivity =
  | { state: 'not_configured' | 'unavailable' }
  | { state: 'live'; active_count: number; active: InferenceRequest[]; recent: InferenceRequest[] };

const runtimeFields = {
  total_slots: 'Parallel slots',
  n_batch: 'Batch',
  n_ubatch: 'Microbatch',
  n_params: 'Model parameters',
  temperature: 'Default temperature',
  top_k: 'Default top-k',
  top_p: 'Default top-p',
  min_p: 'Default min-p',
  repeat_penalty: 'Default repeat penalty',
} as const;

function format(value: number) {
  return value.toLocaleString(undefined, { maximumFractionDigits: 3 });
}

export function InferenceActivity({ engines, requests, stale }: {
  engines: Engine[]; requests?: RequestActivity; stale: boolean;
}) {
  const loaded = engines.filter(engine => engine.state === 'active' && engine.ready && engine.model);
  const starting = engines.some(engine => ['active', 'activating'].includes(engine.state));
  const known = engines.some(engine => engine.controls_available !== undefined && engine.state !== 'unavailable');
  const live = !stale && requests?.state === 'live' ? requests : undefined;
  const rows = live ? [...live.active, ...live.recent] : [];

  return <section id="inference" aria-labelledby="inference-heading">
    <div className="section-title"><h2 id="inference-heading">Inference activity</h2></div>
    {stale ? <p className="empty">Loaded model status is stale.</p> : loaded.length ? (
      <div className="gpu-grid">
        {loaded.map(engine => {
          const runtime = engine.runtime;
          const profile = engine.serving_profile;
          return <article key={engine.id} className="loaded-model">
            <small>{engineNames[engine.id] || engine.id}</small>
            <h3>{engine.model}</h3>
            <dl>
              <dt>{runtime?.context != null || !profile ? 'Reported context' : 'Configured context'}</dt>
              <dd>{runtime?.context != null ? format(runtime.context) + ' tokens'
                : profile ? format(profile.context) + ' tokens' : 'Unavailable'}</dd>
              {profile && <>
                <dt>Configured quantization</dt><dd>{profile.quantization}</dd>
                <dt>Configured output limit</dt><dd>{format(profile.max_output)} tokens</dd>
              </>}
              {(Object.keys(runtimeFields) as (keyof typeof runtimeFields)[]).map(key => {
                const value = runtime?.[key];
                return value == null ? null : <Fragment key={key}><dt>{runtimeFields[key]}</dt><dd>{format(value)}</dd></Fragment>;
              })}
            </dl>
          </article>;
        })}
      </div>
    ) : <p className="empty">{starting ? 'Waiting for an engine to report a loaded model.'
      : known ? 'No model loaded.' : 'Loaded model status is unavailable.'}</p>}

    <div className="section-title inference-requests-title">
      <h3>Gateway requests</h3>
      {live && <span className="state active">{format(live.active_count)} in flight</span>}
    </div>
    {!live ? <p className="empty">{stale ? 'Request telemetry is stale.'
      : requests?.state === 'unavailable' ? 'Gateway request telemetry is unavailable.'
        : 'Gateway request telemetry is not configured.'}</p>
      : !rows.length ? <p className="empty">No requests observed yet.</p> : <>
        <div className="table-wrap" tabIndex={0} role="region" aria-label="Gateway request activity">
          <table>
            <thead><tr>
              <th scope="col">Started</th><th scope="col">Engine / model</th><th scope="col">Status</th>
              <th scope="col">Prefill (tok/s)</th><th scope="col">Generation (tok/s)</th>
              <th scope="col">Tokens read</th><th scope="col">Tokens written</th>
              <th scope="col">First output</th><th scope="col">Duration</th>
            </tr></thead>
            <tbody>{rows.map(row => <tr key={row.id}>
              <td>{new Date(row.started_at * 1000).toLocaleTimeString()}</td>
              <td>{engineNames[row.engine] || row.engine}<br /><code>{row.model}</code></td>
              <td>{statuses[row.status]}</td>
              <td>{metric(row.prefill_tokens_per_second)}</td>
              <td>{metric(row.generation_tokens_per_second)}</td>
              <td>{metric(row.prompt_tokens)}</td><td>{metric(row.completion_tokens)}</td>
              <td>{metric(row.first_output_ms, ' ms')}</td><td>{metric(row.duration_ms, ' ms')}</td>
            </tr>)}</tbody>
          </table>
        </div>
        <p className="muted">Showing up to 12 in-flight and 12 recent requests. Token metrics appear when the engine reports them.</p>
      </>}
  </section>;
}

function metric(value: number | null, unit = '') {
  return value == null ? <span aria-label="Unavailable">—</span> : format(value) + unit;
}
