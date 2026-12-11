import { expect, test } from "@playwright/test";
import { apiPayload } from "./panel-fixtures.js";

async function detailPanel(page, mutate) {
  await page.route("**/api/**", async route => {
    const url = new URL(route.request().url());
    const payload = structuredClone(apiPayload(url.pathname, url.searchParams));
    if (url.pathname.endsWith("/appliance_detail")) mutate?.(payload.detail);
    await route.fulfill({ json: payload });
  });
  await page.goto("/tests/e2e/panel.html?appliance_detail=1&circuit_id=kitchen");
  await page.waitForFunction(() => window.__panelReady);
  return page.locator("circuitsetup-energy-analyzer-panel");
}

test("detail puts summary and first check before expandable evidence", async ({ page }) => {
  const panel = await detailPanel(page, detail => { detail.today_vs_normal[0].normal_median = 2; });
  const summary = panel.locator("[data-detail-summary]");
  await expect(summary).toContainText("840 W");
  await expect(summary).toContainText("2.4 kWh");
  await expect(summary.locator("[data-detail-same-time]")).toContainText("+20%");
  await expect(summary.locator("[data-detail-normal-range]")).toContainText("Above normal range");
  await expect(summary.locator(".detail-range")).toBeVisible();
  const evidence = summary.getByRole("link", { name: "Open evidence" });
  await expect(evidence).toBeVisible();
  const evidenceBox = await evidence.boundingBox();
  expect(evidenceBox.y + evidenceBox.height).toBeLessThan(844);
  for (const key of ["history", "comparisons", "behavior", "diagnostics"]) {
    await expect(panel.locator('[data-detail-section="' + key + '"]')).not.toHaveAttribute("open");
  }
  await panel.locator('[data-detail-section="breakdown"] > summary').click();
  await expect(summary).toContainText("Runtime: +14 percentage points");
  await expect(summary).toContainText("Unexplained: 0 percentage points");
  await panel.locator('[data-detail-section="history"] > summary').click();
  await page.evaluate(() => window.__panel._render());
  await expect(panel.locator('[data-detail-section="history"]')).toHaveAttribute("open", "");
  await expect(panel.locator('[data-detail-section="breakdown"]')).toHaveAttribute("open", "");
});

test("missing and estimated detail data do not become zero or same-time claims", async ({ page }) => {
  const panel = await detailPanel(page, detail => {
    detail.source_type = "nilm_estimate";
    detail.current_power_w = null;
    detail.daily_energy_kwh = null;
    detail.cost_today = null;
    detail.source_quality = { status: "stale", label: "Stale data" };
    detail.learning_readiness = { status: "learning", label: "4 of 7 sessions" };
    detail.today_vs_normal[0].source = "completed_days";
    detail.energy_change_explanation.runtime_contribution_percent = null;
  });
  const summary = panel.locator("[data-detail-summary]");
  await expect(summary).toContainText("Stale data");
  await expect(summary).toContainText("4 of 7 sessions");
  await expect(summary.locator("[data-detail-same-time]")).toContainText("not available");
  await expect(summary.locator("[data-detail-normal-range]")).toHaveCount(0);
  await panel.locator('[data-detail-section="breakdown"] > summary').click();
  await expect(summary).toContainText("Runtime: Not separated");
});
