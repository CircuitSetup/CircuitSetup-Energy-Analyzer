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

test("discovered sensor offers evidence and confirmation opens an unsaved draft", async ({ page }) => {
  const panel = await openReview(page);
  await page.evaluate(() => {
    const p = window.__panel;
    const w = p._nilmWorkspace;
    const signature = p._nilmSelectedReviewItem(w).item;
    w.source = {entry_id: "meter-a", circuit_id: "mains"};
    w.sensor_associations = [{
      name: "Garage <motor>", entity_id: "cover.garage", id: "saved", watts: 450, lag: 1,
      confidence: 0.95, duration: 12, observations: 11, matches: 10,
      relationship: "momentary", assist: true, signature_id: signature.signature_id,
      evidence: {before: 30, after: 480, signal: 1000, start: 1001, end: 1013},
    }];
    p._render();
  });
  const card = panel.locator("[data-association-card]");
  await expect(card).toContainText("Garage <motor>");
  await card.getByText("View evidence").click();
  await expect(card.locator("svg")).toBeVisible();
  const post = page.waitForRequest(req => req.method() === "POST");
  await card.getByRole("button", { name: "Confirm", exact: true }).click();
  const request = await post;
  expect(request.url()).toContain("entry_id=meter-a");
  expect(request.postDataJSON().sensor_association).toEqual({id: "saved", action: "confirm"});
  await expect(panel.locator("[data-nilm-label-input]")).toHaveValue("Garage <motor>");
});

test("saved sensor decisions can be restored without current evidence", async ({ page }) => {
  const panel = await openReview(page);
  await page.evaluate(() => {
    const p = window.__panel;
    p._nilmWorkspace.sensor_associations = [{
      id: "mains|switch.garage|sustained|450", decision: "ignore", saved_only: true,
      entry_id: "meter-a", circuit_id: "mains", entity_id: "switch.garage",
      relationship: "sustained", watts: 450,
    }];
    p._render();
  });
  await panel.getByText("Saved decisions without current suggestions").click();
  const card = panel.locator("[data-association-card]");
  await expect(card).toContainText("switch.garage");
  await expect(card.getByRole("button")).toHaveCount(1);
  const post = page.waitForRequest(req => req.method() === "POST");
  await card.getByRole("button", { name: "Restore", exact: true }).click();
  const request = await post;
  const params = new URL(request.url()).searchParams;
  expect(params.get("entry_id")).toBe("meter-a");
  expect(params.get("circuit_id")).toBe("mains");
  expect(request.postDataJSON().sensor_association).toEqual({
    id: "mains|switch.garage|sustained|450", action: "restore",
  });
});
