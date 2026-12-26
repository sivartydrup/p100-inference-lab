import { test, expect } from '@playwright/test';
import { token, fixture } from './fixtures';

test('stream parser handles chunk boundaries, ignores repeats and bounds frames', async ({ page }) => {
  await page.goto('/');
  const result = await page.evaluate(async () => {
    const modulePath = '/src/telemetryStream.ts';
    const { readTelemetry } = await import(modulePath);
    const original = window.fetch;
    const run = async (chunks: string[]) => {
      window.fetch = async () => new Response(new ReadableStream({ start(controller) {
        chunks.forEach(chunk => controller.enqueue(new TextEncoder().encode(chunk)));
        controller.close();
      } }), { headers: { 'Content-Type': 'text/event-stream' } });
      const accepted: number[] = [];
      const controller = new AbortController();
      try { await readTelemetry('memory-only', controller, (sample: { sample_sequence: number }) => accepted.push(sample.sample_sequence)); }
      catch { /* EOF and malformed frames intentionally terminate the stream. */ }
      return { accepted, aborted: controller.signal.aborted };
    };
    const frame = (sequence: number) => 'data: ' + JSON.stringify({ mode: 'live', telemetry_stream: true,
      sample_sequence: sequence, sample_age_ms: 0 }) + '\r\n\r\n';
    try {
      const body = frame(1) + frame(1) + ': heartbeat\r\n\r\n' + frame(2);
      return [await run([...body]), await run(['data: ' + 'x'.repeat(65_537)]),
        await run(['event: unavailable\ndata: {}\n\n'])];
    } finally { window.fetch = original; }
  });
  expect(result).toEqual([{ accepted: [1, 2], aborted: true },
    { accepted: [], aborted: true }, { accepted: [], aborted: true }]);
});

test('inference stream updates live request activity', async ({ page }) => {
  let inferenceRequests = 0;
  const request = { id: 7, engine: 'scream-m5n', model: 'live-model', started_at: Date.now() / 1000,
    status: 'responding', prompt_tokens: 10, completion_tokens: 2,
    prefill_tokens_per_second: 20, generation_tokens_per_second: 30 };
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/inference/stream') {
      inferenceRequests++;
      const frame = { mode: 'live', telemetry_stream: true, sample_sequence: inferenceRequests, sample_age_ms: 0,
        requests: { state: 'live', sampled_at: Date.now() / 1000, active_count: 1, active: [request], recent: [] } };
      return route.fulfill({ contentType: 'text/event-stream', body: `event: telemetry\ndata: ${JSON.stringify(frame)}\n\n` });
    }
    const key = path.split('/').pop()!;
    if (key === 'engines') {
      return route.fulfill({ json: { controls_enabled: false, items: [
        { id: 'scream-m5n', unit: 'p100-lab-scream-m5n.service', state: 'active', ready: true, note: 'Live service' },
      ], requests: { state: 'live', sampled_at: Date.now() / 1000, active_count: 0, active: [], recent: [] } } });
    }
    await route.fulfill({ json: fixture[key] });
  });
  await page.goto('/');
  await page.getByLabel('Access token').fill(token);
  await page.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect.poll(() => inferenceRequests).toBeGreaterThan(0);
  const active = page.getByRole('region', { name: 'Active requests' });
  await expect(active.getByRole('heading', { name: '1 active request' })).toBeVisible();
  await expect(active.getByText('responding', { exact: true })).toBeVisible();
});

for (const stale of [false, true]) {
  test(`authenticated stream ${stale ? 'rejects stale frames and falls back' : 'updates telemetry and clears on disconnect'}`, async ({ page }) => {
    let streams = 0;
    await page.route('**/api/**', async route => {
      expect(route.request().headers().authorization).toBe('Bearer ' + token);
      expect(route.request().url()).not.toContain(token);
      const key = route.request().url().split('/').pop()!;
      if (key === 'stream') {
        streams++;
        const system = { ...(fixture.system as object), telemetry_stream: true,
          sample_sequence: 2, sample_age_ms: stale ? 30_000 : 0, cpu_percent: 42 };
        await route.fulfill({ contentType: 'text/event-stream', body: `: heartbeat\n\nevent: telemetry\ndata: ${JSON.stringify(system)}\n\n` });
      } else {
        await route.fulfill({ json: key === 'system'
          ? { ...(fixture.system as object), telemetry_stream: true, sample_sequence: 1, sample_age_ms: 0 }
          : fixture[key] });
      }
    });
    await page.goto('/');
    await page.getByLabel('Access token').fill(token);
    await page.getByRole('button', { name: 'Connect', exact: true }).click();
    await expect.poll(() => streams).toBeGreaterThan(0);
    await expect(page.locator('.topbar-status')).toHaveAttribute('title', /polling/i);
    await expect(page.getByText(stale ? '12%' : '42%', { exact: true })).toBeVisible();
    if (stale) await expect(page.getByText('42%', { exact: true })).toHaveCount(0);
    await page.getByRole('button', { name: 'Disconnect', exact: true }).click();
    const stopped = streams;
    await page.waitForTimeout(2_200);
    expect(streams).toBe(stopped);
    expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0);
  });
}
