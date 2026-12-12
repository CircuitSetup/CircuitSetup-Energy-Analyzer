import { expect, test } from "@playwright/test";
import { apiPayload } from "./panel-fixtures.js";

async function openReview(page) {
  await page.route("**/api/**", (route) => {
    const url = new URL(route.request().url());
    return route.fulfill({ json: apiPayload(url.pathname, url.searchParams) });
  });
  await page.goto("/tests/e2e/panel.html?nilm_workspace=1&circuit_id=mains");
  await page.waitForFunction(() => window.__panelReady === true && window.__panel?._nilmWorkspace?.status === "ok");
  return page.locator("circuitsetup-energy-analyzer-panel");
}

test("guided identification is explicit and uncertainty changes no saved data", async ({ page }) => {
  const panel = await openReview(page);
  const guided = panel.locator("[data-nilm-guided-load]");
  await expect(guided.getByRole("heading", { name: "Do you recognize this appliance?" })).toBeVisible();
  await expect(guided).toContainText("Typical watts");
  await expect(guided).toContainText("Typical duration");
  await expect(guided).toContainText("Times seen");
  await expect(guided).toContainText("Last seen");
  const before = await page.evaluate(() => JSON.stringify(window.__panel._nilmWorkspace));
  await guided.getByRole("button", { name: "I'm not sure", exact: true }).click();
  await expect(panel.locator("[data-nilm-guided-message]")).toContainText("Nothing was learned or changed");
  expect(await page.evaluate(() => JSON.stringify(window.__panel._nilmWorkspace))).toBe(before);
});

test("identify opens a draft and technical controls remain discoverable", async ({ page }) => {
  const panel = await openReview(page);
  await expect(panel.locator("[data-nilm-signature-advanced]")).not.toHaveAttribute("open");
  await panel.getByRole("button", { name: "Identify appliance", exact: true }).click();
  await expect(panel.locator("[data-nilm-label-input]")).toBeVisible();
  await panel.locator("[data-nilm-review-advanced] > summary").click();
  await expect(panel.getByRole("radio", { name: "Ignore", exact: true })).toBeVisible();
});

test("another occurrence wraps completed sessions and excludes ambiguous and unfinished sessions", async ({ page }) => {
  const panel = await openReview(page);
  await page.evaluate(() => {
    const p = window.__panel;
    const signature = p._nilmSelectedReviewItem(p._nilmWorkspace).item;
    const fingerprint = p._nilmSignatureFingerprint(signature);
    const sessions = [0, 1].map((offset) => ({ session_id: `guided-${offset}`, signature_fingerprint: fingerprint, start: `2026-02-16T0${offset + 1}:00:00Z`, end: `2026-02-16T0${offset + 1}:10:00Z` }));
    p._nilmWorkspace.sessions = [...sessions, { ...sessions[0], session_id: "ambiguous", ambiguous: true }, { ...sessions[0], session_id: "unfinished", end: null }];
    signature.latest_session = sessions[1];
    p._nilmFocusedSignature = fingerprint;
    p._nilmFocusedOccurrenceIndex = 1;
    p._loadNilmWorkspaceHistoryForWindow = async () => true;
    p._render();
  });
  const another = panel.getByRole("button", { name: "Show another occurrence", exact: true });
  await another.click();
  expect(await page.evaluate(() => window.__panel._nilmFocusedOccurrenceIndex)).toBe(0);
  await another.click();
  expect(await page.evaluate(() => window.__panel._nilmFocusedOccurrenceIndex)).toBe(1);
  await page.evaluate(() => {
    window.__panel._nilmWorkspace.sessions = [];
    window.__panel._nilmSelectedReviewItem(window.__panel._nilmWorkspace).item.latest_session = null;
    window.__panel._render();
  });
  await expect(another).toBeDisabled();
  await expect(panel.locator("[data-nilm-guided-load]")).toContainText("No other completed occurrence");
});
