// End-to-end coverage for the Probes settings tab at /settings/probes.
//
// This spec REWRITES THE LIVE PROBE MAP of whatever backend it reaches. It
// snapshots the map first and restores it in afterAll, but a crash mid-run
// leaves the grill with the test's map. Never point it at a real cooker.
//
// Preconditions: control.py + gunicorn running, gunicorn restarted since
// POST /api/probe_map landed, and PIFIRE_DB_PATH pointing at the DB the
// backend serves if you are in a jj workspace.
//
// LOCATOR DISCIPLINE: every getByRole below is scoped by getByRole("region")
// or carries exact: true. "Save probe configuration" and "Save" are different
// buttons on this page; do not shorten the name.
import { expect, type Page, test } from "@playwright/test";

import { ensureStopped, expectCurrentMatchesProbeMap } from "./helpers";

let original: unknown;

test.beforeAll(async ({ request }) => {
  const res = await request.get("/api/settings");
  original = (await res.json()).settings.probe_settings.probe_map;
  expect(original).toBeTruthy();
});

// A stopped controller may retain the labels from its last running tick.
// Restore active edits in Monitor before the stopped rename test.
test.afterAll(async ({ request }) => {
  const res = await request.post("/api/probe_map", { data: { probe_map: original } });
  expect(res.ok(), "restoring the original probe map failed").toBeTruthy();
  await expectCurrentMatchesProbeMap(request);
});

function probeRows(page: Page, type: "Primary" | "Food") {
  return page
    .getByRole("region", { name: "Probe ports" })
    .getByRole("row")
    .filter({ has: page.getByRole("cell", { name: type, exact: true }) });
}

async function renameProbe(page: Page, type: "Primary" | "Food") {
  const renamed = `E2E${Date.now().toString().slice(-6)}`;
  const row = probeRows(page, type).first();
  await expect(row).toBeVisible({ timeout: 15000 });
  await row.getByRole("button", { name: "Edit", exact: true }).click();
  const form = page.getByRole("dialog", { name: "edit probe" });
  await form.getByLabel("Probe Name").fill(renamed);
  await form.getByRole("button", { name: "Save", exact: true }).click();

  const save = page.getByRole("button", { name: "Save probe configuration", exact: true });
  await expect(save).toBeEnabled();
  await save.click();
  await expect(page.getByText("Applied ✓", { exact: true })).toBeVisible({ timeout: 10000 });
  return renamed;
}

test("Monitor applies food probe edits while locking the pit and its device", async ({
  page,
  request,
}) => {
  try {
    // Acknowledging the mode request precedes the control tick that applies it.
    // The settings loader snapshots mode on navigation, not on every tick.
    const requested = await request.post("/api/set/mode/monitor");
    expect(requested.ok()).toBeTruthy();
    await expect
      .poll(async () => (await (await request.get("/api/get/mode")).json()).data.mode)
      .toBe("Monitor");
    await page.goto("/settings/probes");
    await expect(page.getByText(/pit probe.*locked during Monitor/i)).toBeVisible({
      timeout: 15000,
    });
    const pit = probeRows(page, "Primary");
    const device = await pit.getByRole("cell").nth(3).innerText();
    const backingDevice = page
      .getByRole("region", { name: "Probe devices" })
      .getByRole("row")
      .filter({ has: page.getByRole("cell", { name: device, exact: true }) });
    for (const row of [pit, backingDevice]) {
      await expect(row.getByRole("button", { name: "Edit", exact: true })).toBeDisabled();
      await expect(row.getByRole("button", { name: "Delete", exact: true })).toBeDisabled();
    }
    const renamed = await renameProbe(page, "Food");
    const after = (await (await request.get("/api/settings")).json()).settings;
    expect(after.probe_settings.probe_map.probe_info).toContainEqual(
      expect.objectContaining({ label: renamed, type: "Food" }),
    );
    await expectCurrentMatchesProbeMap(request);
    expect((await (await request.get("/api/get/mode")).json()).data.mode).toBe("Monitor");
  } finally {
    try {
      const restored = await request.post("/api/probe_map", { data: { probe_map: original } });
      expect(restored.ok()).toBeTruthy();
      await expectCurrentMatchesProbeMap(request);
    } finally {
      await ensureStopped(request);
    }
  }
});

test("renaming the pit while stopped round-trips to live settings", async ({ page, request }) => {
  await ensureStopped(request);
  await page.goto("/settings/probes");
  const renamed = await renameProbe(page, "Primary");
  const after = (await (await request.get("/api/settings")).json()).settings;
  expect(after.probe_settings.probe_map.probe_info).toContainEqual(
    expect.objectContaining({ label: renamed, type: "Primary" }),
  );
  // wizard.py:230's regeneration, ported into apply_probe_map: the history
  // chart config must have followed the map.
  expect(Object.keys(after.history_page.probe_config).length).toBeGreaterThan(0);
  expect(Object.keys(after.history_page.probe_config)).toContain(renamed);
});

test("the page fits 1280x720 without page scroll", async ({ page }) => {
  await page.goto("/settings/probes");
  await expect(page.getByRole("region", { name: "Probe devices" })).toBeVisible({ timeout: 15000 });
  // Both halves: an overflow:hidden container CLIPS an oversized grid rather
  // than scrolling, so scrollHeight alone passes vacuously (pellets.spec.ts
  // learned this the hard way with a row sitting at y=704).
  const metrics = await page.evaluate(() => ({
    scroll: document.documentElement.scrollHeight,
    inner: window.innerHeight,
    lastBottom: [...document.querySelectorAll(".pf-settings-actions button")]
      .map((el) => el.getBoundingClientRect().bottom)
      .reduce((a, b) => Math.max(a, b), 0),
  }));
  expect(metrics.scroll).toBeLessThanOrEqual(metrics.inner);
  expect(metrics.lastBottom).toBeLessThanOrEqual(metrics.inner);
});
