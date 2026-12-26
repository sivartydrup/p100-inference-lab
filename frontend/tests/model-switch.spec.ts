import { test, expect } from '@playwright/test';
import { fixture, token } from './fixtures';

const controlToken = 'engine-control-'.repeat(4);
const engine = {
  id: 'scream-mg', unit: 'p100-lab-scream-mg.service', state: 'active', ready: true,
  note: 'Live service status', model: 'scream-mg-muse-glimmer-1.5-30b-1m',
  controls_available: true,
};

test('shows live model switching banner and locks engine controls', async ({ page }) => {
  await page.route('**/api/**', async route => {
    const key = route.request().url().split('/').pop()!;
    if (key === 'engines') {
      return route.fulfill({ json: {
        controls_enabled: true,
        items: [engine],
        lifecycle: {
          enabled: true, phase: 'loading', switching: true,
          target_model: 'scream-m5n-nemochonk-nano-95b-a7b-256k',
          target_engine: 'scream-m5n', old_engine: 'scream-mg',
          waiters: 2, started_at: Date.now() / 1000 - 12,
        },
      } });
    }
    await route.fulfill({ json: fixture[key] });
  });
  await page.goto('/');
  await page.getByLabel('Access token', { exact: true }).fill(token);
  await page.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('MODEL SWITCH · LOADING MODEL');
  await expect(page.getByRole('status')).toContainText('2 waiting');
  await page.getByRole('button', { name: 'Services & models', exact: true }).click();
  const engines = page.getByRole('region', { name: 'Engine services', exact: true });
  await expect(engines.getByText('Model switch in progress — engine controls are temporarily disabled.')).toBeVisible();
  await engines.getByLabel('Engine control token').fill(controlToken);
  await engines.getByRole('button', { name: 'Unlock controls', exact: true }).click();
  await expect(engines.getByRole('button', { name: 'stop', exact: true })).toBeDisabled();
});

test('shows failed model switch message', async ({ page }) => {
  await page.route('**/api/**', async route => {
    const key = route.request().url().split('/').pop()!;
    if (key === 'engines') {
      return route.fulfill({ json: {
        controls_enabled: true,
        items: [engine],
        lifecycle: {
          enabled: true, phase: 'failed', switching: false,
          last_error: { code: 'model_load_failed', message: 'Could not start target engine.' },
        },
      } });
    }
    await route.fulfill({ json: fixture[key] });
  });
  await page.goto('/');
  await page.getByLabel('Access token', { exact: true }).fill(token);
  await page.getByRole('button', { name: 'Connect', exact: true }).click();
  await expect(page.getByRole('alert')).toContainText('MODEL SWITCH · FAILED');
  await expect(page.getByRole('alert')).toContainText('Could not start target engine.');
});
