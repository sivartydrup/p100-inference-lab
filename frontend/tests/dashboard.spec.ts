import { test, expect } from "@playwright/test";
import { token, fixture } from "./fixtures";

test("inference activity appears above GPU health with loaded model and request metrics", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/**", async (route) => {
    const endpoint = route.request().url().split("/").pop()!;
    await route.fulfill({ json: endpoint === "engines" ? {
      controls_enabled: false,
      items: [{ id: "kmic", state: "active", ready: true, model: "loaded-model", unit: "kmic.service",
        note: "", controls_available: false, runtime: { context: 8192, temperature: 0.5 } }],
      requests: { state: "live", active_count: 1, active: [{
        id: 1, engine: "kmic", model: "loaded-model", started_at: 1796600000, status: "awaiting_output",
      }], recent: [{
        id: 2, engine: "kmic", model: "loaded-model", started_at: 1796599990, status: "completed",
        prompt_tokens: 32, completion_tokens: 0, prefill_tokens_per_second: 200,
        generation_tokens_per_second: null, first_output_ms: 40, duration_ms: 80,
      }] },
    } : fixture[endpoint] });
  });
  await page.goto("/");
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect", exact: true }).click();
  const inference = page.getByRole("region", { name: "Inference activity" });
  await expect(inference.getByRole("heading", { name: "loaded-model" })).toBeVisible();
  await expect(inference.getByText("8,192 tokens")).toBeVisible();
  await expect(inference.getByText("1 in flight")).toBeVisible();
  await expect(inference.getByText("Awaiting output")).toBeVisible();
  const complete = inference.getByRole("row").filter({ hasText: "Completed" });
  await expect(complete.getByRole("cell", { name: "200", exact: true })).toBeVisible();
  await expect(complete.getByRole("cell", { name: "0", exact: true })).toBeVisible();
  expect(await inference.evaluate(element => element.nextElementSibling?.querySelector("h2")?.textContent))
    .toBe("GPU health");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});

test("authentication, monitoring, disabled controls and token clearing", async ({
  page,
}) => {
  await page.route("**/api/**", async (route) => {
    expect(route.request().headers()["authorization"]).toBe("Bearer " + token);
    await route.fulfill({
      json: fixture[route.request().url().split("/").pop()!],
    });
  });
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "Connect to your lab" }),
  ).toBeVisible();
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByText("LIVE HOST DATA", { exact: true })).toBeVisible();
  await expect(
    page.getByText("No GPUs reported.", { exact: false }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "start", exact: true }).first(),
  ).toBeDisabled();
  await expect(
    page.getByRole("cell", { name: "test-model.gguf", exact: true }),
  ).toBeVisible();
  expect(
    await page.evaluate(
      () =>
        Object.keys(localStorage).length + Object.keys(sessionStorage).length,
    ),
  ).toBe(0);
  await page.screenshot({
    path: "test-results/dashboard-desktop.png",
    fullPage: true,
  });
  await page.getByRole("button", { name: "Disconnect & clear token" }).click();
  await expect(page.getByLabel("Access token")).toHaveValue("");
});
test("authentication failure is visible and mobile layout fits", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/**", (route) =>
    route.fulfill({ status: 401, json: { detail: "Unauthorized" } }),
  );
  await page.goto("/");
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.locator("#telemetry-warning")).toContainText("Authentication failed");
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
});

test("mock samples are clearly labelled", async ({ page }) => {
  await page.route("**/api/**", async (route) => {
    const key = route.request().url().split("/").pop()!;
    const value =
      key === "system"
        ? { ...(fixture.system as object), mode: "mock" }
        : fixture[key];
    await route.fulfill({ json: value });
  });
  await page.goto("/");
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect", exact: true }).click();
  await expect(
    page.getByText("MOCK DEVELOPMENT DATA", { exact: true }),
  ).toBeVisible();
});

test("stalled refresh times out, marks old telemetry stale and recovers", async ({
  page,
}) => {
  await page.clock.install();
  let systemRequests = 0;
  let recover = false;
  await page.route("**/api/**", async (route) => {
    const key = route.request().url().split("/").pop()!;
    if (key === "system") {
      systemRequests++;
      if (systemRequests > 1 && !recover) return; // Leave the request pending.
    }
    await route.fulfill({
      json:
        key === "system" && recover
          ? { ...(fixture.system as object), cpu_percent: 41 }
          : fixture[key],
    });
  });
  await page.goto("/");
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect", exact: true }).click();
  await expect(page.getByText("LIVE HOST DATA", { exact: true })).toBeVisible();
  await page.clock.runFor(5_000);
  await expect.poll(() => systemRequests).toBe(2);
  await page.clock.runFor(10_000);
  await expect(page.locator("#telemetry-warning")).toContainText("Refresh timed out");
  await expect(
    page.getByText("STALE / NO LIVE DATA", { exact: true }),
  ).toBeVisible();
  await expect(page.getByText("LIVE HOST DATA", { exact: true })).toHaveCount(
    0,
  );
  await expect(page.getByText("12%", { exact: true })).toBeVisible();
  expect(systemRequests).toBe(2);

  recover = true;
  await page.clock.runFor(5_000);
  await expect.poll(() => systemRequests).toBe(3);
  await expect(page.getByText("LIVE HOST DATA", { exact: true })).toBeVisible();
  await expect(page.locator("#telemetry-warning")).toHaveCount(0);
  await expect(page.getByText("41%", { exact: true })).toBeVisible();
});

test("sample age expires on returning to a suspended tab", async ({ page }) => {
  await page.clock.install();
  await page.route("**/api/**", (route) =>
    route.fulfill({ json: fixture[route.request().url().split("/").pop()!] }),
  );
  await page.goto("/");
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect", exact: true }).click();
  await expect(page.getByText("LIVE HOST DATA", { exact: true })).toBeVisible();
  // Advance wall time without running timers, as when a tab/device was suspended.
  await page.clock.setSystemTime(new Date(Date.now() + 60_000));
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  await expect(
    page.getByText("STALE / NO LIVE DATA", { exact: true }),
  ).toBeVisible();
  await expect(page.locator("#telemetry-warning")).toContainText(
    "No fresh sample received",
  );
});

test("a pre-suspension response cannot make expired telemetry live again", async ({
  page,
}) => {
  await page.clock.install();
  let systemRequests = 0;
  let releaseOldResponse: (() => Promise<void>) | undefined;
  await page.route("**/api/**", async (route) => {
    const key = route.request().url().split("/").pop()!;
    if (key === "system") {
      systemRequests++;
      if (systemRequests === 2) {
        releaseOldResponse = () =>
          route.fulfill({
            json: { ...(fixture.system as object), cpu_percent: 33 },
          });
        return;
      }
    }
    await route.fulfill({
      json:
        key === "system" && systemRequests > 2
          ? { ...(fixture.system as object), cpu_percent: 41 }
          : fixture[key],
    });
  });
  await page.goto("/");
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect", exact: true }).click();
  await expect(page.getByText("LIVE HOST DATA", { exact: true })).toBeVisible();
  await page.clock.runFor(5_000);
  await expect.poll(() => Boolean(releaseOldResponse)).toBe(true);
  const suspendedAt = await page.evaluate(() => Date.now());
  await page.clock.setSystemTime(new Date(suspendedAt + 60_000));
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  await expect(
    page.getByText("STALE / NO LIVE DATA", { exact: true }),
  ).toBeVisible();
  await releaseOldResponse!();
  await expect(page.locator("#telemetry-warning")).toContainText("Refresh timed out");
  await expect(page.getByText("LIVE HOST DATA", { exact: true })).toHaveCount(
    0,
  );
  await expect(page.getByText("12%", { exact: true })).toBeVisible();
  await expect(page.getByText("33%", { exact: true })).toHaveCount(0);
  await page.clock.runFor(5_000);
  await expect(page.getByText("LIVE HOST DATA", { exact: true })).toBeVisible();
  await expect(page.getByText("41%", { exact: true })).toBeVisible();
});

test("disconnect stops a stalled poll and prevents further retries", async ({
  page,
}) => {
  await page.clock.install();
  let systemRequests = 0;
  await page.route("**/api/**", (route) => {
    const key = route.request().url().split("/").pop()!;
    if (key === "system" && ++systemRequests > 1) return;
    return route.fulfill({ json: fixture[key] });
  });
  await page.goto("/");
  await page.getByLabel("Access token").fill(token);
  await page.getByRole("button", { name: "Connect", exact: true }).click();
  await expect(page.getByText("LIVE HOST DATA", { exact: true })).toBeVisible();
  await page.clock.runFor(5_000);
  await expect.poll(() => systemRequests).toBe(2);
  await page.getByRole("button", { name: "Disconnect & clear token" }).click();
  await page.clock.runFor(60_000);
  expect(systemRequests).toBe(2);
  await expect(page.getByLabel("Access token")).toHaveValue("");
  await expect(page.locator("#telemetry-warning")).toHaveCount(0);
  await expect(page.getByText("LIVE HOST DATA", { exact: true })).toHaveCount(
    0,
  );
});
