import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";

const token = process.env.HA_ACCESS_TOKEN;
const refreshToken = process.env.HA_REFRESH_TOKEN;
const clientId = process.env.HA_CLIENT_ID;
const configEntryId = process.env.HA_CONFIG_ENTRY_ID;
const authHeaders = { Authorization: "Bearer " + token };

test("real Home Assistant loads panel routes and accepts a reversible mutation", async ({ page }) => {
  test.setTimeout(50000);
  expect(token).toBeTruthy();
  await page.setExtraHTTPHeaders({ Authorization: "Bearer " + token });
  await page.addInitScript(({ accessToken, refresh, client }) => {
    localStorage.setItem("hassTokens", JSON.stringify({
      access_token: accessToken,
      refresh_token: refresh,
      expires: Date.now() + 30 * 60 * 1000,
      expires_in: 1800,
      clientId: client,
      hassUrl: window.location.origin,
    }));
  }, { accessToken: token, refresh: refreshToken, client: clientId });

  const browserErrors = [];
  const failedIntegrationResponses = [];
  page.on("pageerror", (error) => {
    const detail = error.stack || error.message || String(error);
    if (detail.includes("circuitsetup_energy_analyzer")) {
      browserErrors.push(detail);
    }
  });
  page.on("console", (message) => {
    if (
      message.type() === "error"
      && message.location().url.includes("circuitsetup_energy_analyzer")
    ) {
      browserErrors.push(JSON.stringify({
        text: message.text(),
        location: message.location(),
      }));
    }
  });
  page.on("response", (response) => {
    if (
      response.url().includes("circuitsetup_energy_analyzer")
      && response.status() >= 400
    ) {
      failedIntegrationResponses.push(
        [response.status(), response.url()].join(" "),
      );
    }
  });
  await page.route("**/api/history/period/**", (route) => route.fulfill({ json: [] }));

  const routes = [
    ["?appliance_insights=1", "Appliance Insights"],
    [`?appliance_detail=1&circuit_id=fridge&entry_id=${configEntryId}`, "Kitchen Fridge"],
    ["?setup_health=1", "Setup Health"],
    ["?nilm_workspace=1&circuit_id=mains", "Load Separation"],
  ];
  for (const [query, heading] of routes) {
    await page.goto("/circuitsetup-energy-analyzer-evidence" + query);
    const panel = page.locator("circuitsetup-energy-analyzer-panel");
    await expect(panel.locator("h1")).toHaveText(heading, { timeout: 30_000 });
    if (query.startsWith("?appliance_detail")) {
      const patterns = panel.locator("details").filter({ hasText: "Operating patterns" });
      await expect(patterns.locator("summary")).toContainText("Learning");
      await patterns.locator("summary").click();
      await expect(patterns.getByText(/14 reference days/)).toBeVisible();
    }
    if (heading === "Setup Health") {
      const coverage = panel.locator("details").filter({ hasText: "Appliance measurements" });
      await coverage.locator("summary").click();
      await expect(coverage).toContainText("Fridge");
      await expect(coverage).toContainText("Last sample");
    }
    expect(await panel.textContent()).not.toMatch(
      /\b(?:config_panel|panel)\.[a-z0-9_.]+\b/i,
    );
  }

  const evidenceRoute = "/circuitsetup-energy-analyzer-evidence";
  await page.goto(evidenceRoute + "?automations=1&entry_id=" + configEntryId);
  const library = page.locator("circuitsetup-energy-analyzer-panel");
  await expect(library.locator("h1")).toHaveText("Automation library");
  await expect(library.locator("[data-recipe]")).toHaveValue("refrigeration");
  await expect(library.locator('[name="source"]')).toHaveValue("sensor.kitchen_fridge_power");
  const activity = library.locator('[name="activity"]');
  const checkActivity = async (helper) => {
    await activity.focus();
    const summary = await activity.inputValue();
    expect(summary).toMatch(/^sensor\./);
    expect(await activity.locator("option").evaluateAll(opts => opts.map(o => o.value)))
      .toEqual(["", summary, helper]);
    return summary;
  };
  // Both meters have a "fridge". Only the name specific to this meter is safe.
  const fridgeSummary = await checkActivity("binary_sensor.kitchen_fridge_running");
  await library.locator("[data-circuit]").selectOption("sump");
  await expect(library.locator('[name="starts"]')).toHaveValue("3");
  await expect(library.locator('[name="source"]')).toHaveValue("sensor.sump_amps");
  const sumpSummary = await checkActivity("binary_sensor.sump_pump_running");
  expect(sumpSummary).not.toBe(fridgeSummary);
  await library.locator("[data-circuit]").selectOption("well");
  await expect(library.locator('[name="starts"]')).toHaveValue("6");
  const wellSummary = await checkActivity("binary_sensor.well_running");
  expect(wellSummary).not.toBe(sumpSummary);
  await activity.selectOption("binary_sensor.well_running");
  await library.locator('[name="runtime"]').fill("0");
  await expect(library.locator('[name="adaptive"]')).not.toBeChecked();
  const advanced = library.locator("details[data-advanced]");
  if (!await advanced.evaluate(node => node.open)) await advanced.locator("summary").click();
  await library.locator('[name="start"]').fill("180");
  await library.locator('[name="stop"]').fill("120");
  for (const phone of ["mobile_app_phone_one", "mobile_app_phone_two"]) {
    await library.locator(`[value="${phone}"]`).check();
  }
  await library.locator("[data-save-defaults]").click();
  await expect(library.locator("[data-notice]")).toContainText("Defaults saved");
  await library.locator("[data-test-notice]").click();
  await expect(library.locator("[data-notice]")).toContainText("Test sent");
  await library.locator("[data-save-automation]").click();
  await expect(library.locator("[data-notice]")).toContainText("Automation saved");
  const editPath = await library.locator("[data-edit-automation]").getAttribute("href");
  // Editing another field must preserve a saved helper even after it disappears.
  const removed = await page.request.delete("/api/states/binary_sensor.well_running", {headers: authHeaders});
  expect(removed.ok()).toBeTruthy();
  await page.reload();
  await library.locator("[data-circuit]").selectOption("well");
  await expect(library.locator('[name="runtime"]')).toHaveValue("0");
  await expect(activity).toHaveValue("binary_sensor.well_running");
  await activity.focus();
  expect(await activity.locator("option").evaluateAll(opts => opts.map(o => o.value)))
    .toEqual(["", "binary_sensor.well_running", wellSummary]);
  await expect(library.locator('[value="mobile_app_phone_one"]')).toBeChecked();
  await library.locator('[name="starts"]').fill("4");
  await library.locator("[data-save-automation]").click();
  await expect(library.locator("[data-notice]")).toContainText("reloading the updated settings");
  await expect(library.locator("[data-edit-automation]")).toHaveAttribute("href", editPath);
  const saved = await page.request.get("/api/config/automation/config/" + editPath.split("/").pop(), {headers: authHeaders});
  expect((await saved.json()).use_blueprint.input).toMatchObject({
    starts: 4, activity: "binary_sensor.well_running",
  });
  await library.locator("[data-toggle-automation]").click();
  await expect(library.locator("[data-toggle-automation]")).toHaveText("Enable");
  await library.locator("[data-toggle-automation]").click();
  await expect(library.locator("[data-toggle-automation]")).toHaveText("Disable");
  await library.locator("[data-circuit]").selectOption("sump");
  await expect(library.locator('[value="mobile_app_phone_two"]')).toBeChecked();
  await expect(library.locator('[name="alias"]')).toHaveValue("Sump pump");
  await library.locator('[name="alias"]').fill("Sump pump alerts");
  await library.locator('[name="leak"]').focus();
  await library.locator('[name="leak"]').selectOption("binary_sensor.basement_moisture");
  await library.locator('[name="rain"]').focus();
  await library.locator('[name="rain"]').selectOption("binary_sensor.outdoor_rain");
  await library.locator("[data-save-automation]").click();
  await expect(library.locator("[data-notice]")).toContainText("Automation saved");
  await expect(library.locator("[data-edit-automation]")).not.toHaveAttribute("href", editPath);
  await expect(library.locator('[name="leak"]')).toHaveValue("binary_sensor.basement_moisture");
  if (process.env.ANALYZER_SHOTS) {
    await page.setViewportSize({width: 1440, height: 1100});
    await page.evaluate(() => document.fonts.ready);
    const bounds = await library.locator("main").boundingBox();
    await page.screenshot({
      path: process.env.ANALYZER_SHOTS + "/automation-library.png",
      clip: {x: bounds.x - 20, y: bounds.y - 20, width: bounds.width + 40, height: bounds.height + 40},
    });
  }
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 1000 });
    await library.locator("main").evaluate(el => el.scrollIntoView({block:"start"}));
    expect(await library.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBeTruthy();
    if (process.env.ANALYZER_SHOTS) {
      await page.screenshot({path: process.env.ANALYZER_SHOTS + "/library-" + width + ".png"});
    }
  }
  await page.setViewportSize({width: 1440, height: 1000});
  await page.goto(evidenceRoute + "?appliance_detail=1&circuit_id=fridge");
  const panel = page.locator("circuitsetup-energy-analyzer-panel");
  await expect(panel.getByRole("heading", { name: "Choose a meter" })).toBeVisible();
  await expect(panel.locator("[data-alert-decision]")).toHaveCount(0);
  await panel.getByRole("link", { name: /garage/i }).click();
  await expect(panel.locator("h1")).toHaveText("Garage Fridge");
  const evidence = panel.locator("[data-detail-first-check]").getByRole("link", { name: /^Open evidence$/i });
  await expect(evidence).toHaveAttribute("href", /entry_id=browser-garage/);
  await evidence.click();
  await page.reload();
  await expect(panel).toContainText("Garage Fridge used more energy than usual.");
  expect(new URL(page.url()).searchParams.get("alert_id")).toBe(process.env.HA_SHARED_ALERT_ID);
  await panel.locator('[data-alert-decision][value="mark_expected"]').check();
  await panel.locator("#apply_alert_decision").click();
  await expect(panel).toContainText("Marked as expected behavior.", { timeout: 16_000 });

  await page.goto(evidenceRoute + `?circuit_id=fridge&entry_id=${configEntryId}`);
  await expect(panel.locator("h1")).toHaveText("Kitchen Fridge", {
    timeout: 30_000,
  });
  const tuning = panel.locator('details[data-alert-disclosure="tune"]:not([open]) > summary');
  if (await tuning.count()) await tuning.click();
  await panel.locator("#relearn_baseline").click();
  await expect(panel.locator("#cancel_action_confirmation")).toBeVisible();
  await expect(panel.locator("#confirm_action")).toBeVisible();
  await panel.locator("#cancel_action_confirmation").click();
  await expect(panel.locator("ha-dialog")).toHaveCount(0);
  if (await tuning.count()) await tuning.click();
  await panel.locator("#relearn_baseline").click();
  await panel.locator("#confirm_action").click();
  await expect(panel.locator("ha-dialog")).toHaveCount(0);
  expect(browserErrors).toEqual([]);
  expect(failedIntegrationResponses).toEqual([]);
});

test("real Home Assistant creates and updates the recommended dashboard", async ({ request }) => {
  expect(token).toBeTruthy();
  expect(configEntryId).toBeTruthy();

  for (let attempt = 0; attempt < 2; attempt += 1) {
    const started = await request.post(
      "/api/config/config_entries/options/flow",
      {
        data: { handler: configEntryId },
        headers: authHeaders,
      },
    );
    expect(started.ok(), await started.text()).toBeTruthy();
    const menu = await started.json();
    expect(menu.type).toBe("menu");
    expect(menu.menu_options).toContain("dashboard");

    const selected = await request.post(
      `/api/config/config_entries/options/flow/${menu.flow_id}`,
      {
        data: { next_step_id: "dashboard" },
        headers: authHeaders,
      },
    );
    expect(selected.ok(), await selected.text()).toBeTruthy();
    const form = await selected.json();
    expect(form.type).toBe("form");
    expect(form.step_id).toBe("dashboard");

    const submitted = await request.post(
      `/api/config/config_entries/options/flow/${menu.flow_id}`,
      {
        data: {
          dashboard_layout: "simple",
          apply_entity_detail_profile: false,
          remove_dashboard: false,
        },
        headers: authHeaders,
      },
    );
    expect(submitted.ok(), await submitted.text()).toBeTruthy();
    expect((await submitted.json()).type).toBe("create_entry");
  }
});

test("real settings stay scoped to one meter and reject a stale save", async ({request}) => {
  const api = "/api/circuitsetup_energy_analyzer/";
  const settings = api + "preferences?view=settings&entry_id=";
  const read = async id => {
    const response = await request.get(settings + id, {headers:authHeaders});
    expect(response.ok(), await response.text()).toBeTruthy();
    return response.json();
  };
  const kitchen = await read("browser-kitchen");
  const manifest = JSON.parse(readFileSync("custom_components/circuitsetup_energy_analyzer/manifest.json", "utf8"));
  expect(kitchen.running_version).toBe(manifest.version);
  expect(kitchen.installed_version).toBe(manifest.version);
  const garage = await read("browser-garage");
  expect(garage.circuits[0].name).toBe("Garage Fridge");
  const update = () => request.post(settings + "browser-garage", {
    headers:authHeaders, data:{revision:garage.revision, action:"goal", circuit_id:"fridge", value:4.2},
  });
  const result = await update();
  expect(result.ok(), await result.text()).toBeTruthy();
  expect((await read("browser-garage")).circuits[0].daily_goal_kwh).toBe(4.2);
  expect((await update()).status()).toBe(409);
  expect((await read("browser-kitchen")).revision).toBe(kitchen.revision);
  const summary = await request.get(api + "appliance_insights?view=summary&entry_id=browser-kitchen", {headers:authHeaders});
  expect((await summary.json()).meters.map(row => row.entry_id)).toEqual(["browser-kitchen"]);
});
