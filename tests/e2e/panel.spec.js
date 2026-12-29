import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";
import { apiPayload, chartHistory, evidence, householdIssues, hvacAssociations } from "./panel-fixtures.js";

const HARNESS = "/tests/e2e/panel.html";
const browserLogs = new WeakMap();

test.beforeEach(async ({ page }) => {
  const entries = [];
  browserLogs.set(page, entries);
  page.on("console", (message) => entries.push({ type: `console:${message.type()}`, text: message.text() }));
  page.on("pageerror", (error) => entries.push({ type: "pageerror", text: error.message }));
  page.on("requestfailed", (request) => entries.push({
    type: "requestfailed",
    text: `${request.method()} ${request.url()}: ${request.failure()?.errorText || "failed"}`,
  }));
  page.on("response", (response) => {
    if (response.status() >= 400) {
      entries.push({
        type: "http:error",
        text: `${response.status()} ${response.url()}`,
      });
    }
  });
});

test.afterEach(async ({ page }, testInfo) => {
  const entries = browserLogs.get(page) || [];
  const allowedErrors = testInfo.annotations
    .filter(({ type }) => type === "allow-browser-error")
    .map(({ description }) => description);
  const unexpected = entries.filter((entry) => (
    entry.type === "pageerror"
    || entry.type === "requestfailed"
    || entry.type === "console:error"
    || entry.type === "http:error"
  ) && !allowedErrors.some((allowed) => entry.text.includes(allowed)));
  if (testInfo.status !== testInfo.expectedStatus || unexpected.length) {
    await testInfo.attach("browser-console.json", {
      body: Buffer.from(JSON.stringify(entries, null, 2)),
      contentType: "application/json",
    });
  }
  expect(unexpected).toEqual([]);
});

function isEnergyInsightsRequest(url) {
  return url.pathname.endsWith("/appliance_insights") && !url.searchParams.has("view");
}

async function mockPanelApi(page, override) {
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const overridden = override ? await override({ request, route, url }) : false;
    if (overridden) return;
    await route.fulfill({ json: apiPayload(url.pathname, url.searchParams) });
  });
}

async function openPanel(page, query) {
  await page.goto(`${HARNESS}${query}`);
  await page.waitForFunction(() => window.__panelReady === true);
  const panel = page.locator("circuitsetup-energy-analyzer-panel");
  await expect(panel.locator("[data-loading-skeleton]")).toHaveCount(0);
  await expect(panel.locator("h1")).toBeVisible();
  return panel;
}

async function openDashboardGraphs(page) {
  await page.goto(`${HARNESS}?alert_id=alert-kitchen-energy`);
  await page.waitForFunction(() => window.__panelReady === true);
  await page.evaluate(() => {
    const hass = window.__panel._hass;
    const panelConfig = window.__panel._panel;
    hass.states["sensor.kitchen_power"] = {
      state: "610",
      attributes: { friendly_name: "Kitchen Power", unit_of_measurement: "W" },
    };
    window.__panel.remove();
    const dashboard = document.createElement("circuitsetup-energy-analyzer-dashboard-graphs");
    dashboard.setConfig({
      appliance_power_entities: ["sensor.kitchen_power"],
      detail_path: "/circuitsetup-energy-analyzer-evidence?alert_id=alert-kitchen-energy",
      title: "Appliance energy",
    });
    dashboard.panel = panelConfig;
    dashboard.hass = hass;
    const main = document.createElement("main");
    const heading = document.createElement("h1");
    heading.textContent = "Energy dashboard";
    main.append(heading, dashboard);
    document.body.append(main);
    window.__panel = dashboard;
  });
  const dashboard = page.locator("circuitsetup-energy-analyzer-dashboard-graphs");
  return dashboard;
}

async function openDashboardCard(
  page,
  tagName,
  config,
  states = {},
  hassConfig = {},
  dashboardRange = null,
) {
  await page.goto(HARNESS);
  await page.waitForFunction(() => window.__panelReady === true);
  await page.evaluate(({
    tagName: tag,
    cardConfig,
    cardStates,
    nextHassConfig,
    nextDashboardRange,
  }) => {
    if (nextDashboardRange) {
      localStorage.setItem(
        "circuitsetup-energy-analyzer-dashboard-range",
        JSON.stringify(nextDashboardRange),
      );
    } else {
      localStorage.removeItem("circuitsetup-energy-analyzer-dashboard-range");
    }
    const hass = window.__panel._hass;
    const panelConfig = window.__panel._panel;
    Object.assign(hass.config, nextHassConfig);
    Object.assign(hass.states, cardStates);
    window.__panel.remove();
    const main = document.createElement("main");
    const heading = document.createElement("h1");
    heading.textContent = cardConfig.title || "Energy dashboard";
    heading.style.cssText = "position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0";
    main.append(heading);
    const card = document.createElement(tag);
    card.panel = panelConfig;
    card.setConfig(cardConfig);
    card.hass = hass;
    main.append(card);
    document.body.append(main);
    window.__dashboardCard = card;
    window.__dashboardHass = hass;
    window.__setDashboardState = (entityId, state) => {
      hass.states[entityId] = state;
      card.hass = hass;
    };
  }, {
    tagName,
    cardConfig: config,
    cardStates: states,
    nextHassConfig: hassConfig,
    nextDashboardRange: dashboardRange,
  });
  return page.locator(tagName);
}

async function openDashboardCards(page, specs, states = {}) {
  await page.goto(HARNESS);
  await page.waitForFunction(() => window.__panelReady === true);
  await page.evaluate(({ cardSpecs, cardStates }) => {
    localStorage.removeItem("circuitsetup-energy-analyzer-dashboard-range");
    const hass = window.__panel._hass;
    const panelConfig = window.__panel._panel;
    Object.assign(hass.states, cardStates);
    window.__panel.remove();
    const main = document.createElement("main");
    for (const spec of cardSpecs) {
      const card = document.createElement(spec.tagName);
      card.panel = panelConfig;
      card.setConfig(spec.config);
      card.hass = hass;
      main.append(card);
    }
    document.body.append(main);
    window.__dashboardCards = [...main.children];
  }, { cardSpecs: specs, cardStates: states });
}

async function toHaveNoViolations(page) {
  const results = await new AxeBuilder({ page }).analyze();
  expect(results.violations, JSON.stringify(results.violations, null, 2)).toEqual([]);
}

async function datetimeLocalValue(page, isoValue, timeZone = "") {
  return page.evaluate(({ value, zone }) => {
    const date = new Date(value);
    if (!zone) {
      return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
    }
    const parts = Object.fromEntries(
      new Intl.DateTimeFormat("en-US-u-ca-gregory-nu-latn", {
        timeZone: zone,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hourCycle: "h23",
      }).formatToParts(date).map((part) => [part.type, part.value]),
    );
    const hour = Number(parts.hour) === 24 ? "00" : parts.hour;
    return `${parts.year}-${parts.month}-${parts.day}T${hour}:${parts.minute}`;
  }, { value: isoValue, zone: timeZone });
}

test("datetime-local conversion follows the Home Assistant timezone and preserves DST folds", async ({ page }) => {
  await mockPanelApi(page);
  await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=mains");
  const values = await page.evaluate(() => {
    const panel = window.__panel;
    panel._hass.config.time_zone = "America/New_York";
    const foldStart = Date.parse("2026-11-01T06:30:42.123Z");
    const foldEnd = Date.parse("2026-11-01T07:00:17.456Z");
    panel._setNilmIntervalDraft({
      start: new Date(foldStart).toISOString(),
      end: new Date(foldEnd).toISOString(),
    });
    const foldDraft = panel._nilmIntervalDraftItems()[0];
    const result = {
      summerLocal: panel._datetimeLocalFromMillis(Date.parse("2026-07-13T18:00:00.000Z")),
      summerIso: panel._datetimeLocalToIso("2026-07-13T14:00"),
      winterIso: panel._datetimeLocalToIso("2026-01-13T13:00"),
      skippedTime: panel._datetimeLocalToIso("2026-03-08T02:30"),
      repeatedDefault: panel._datetimeLocalToIso("2026-11-01T01:30"),
      repeatedPreserved: panel._datetimeLocalToIso("2026-11-01T01:30", foldStart),
      invalidDate: panel._datetimeLocalToIso("2026-02-30T10:00"),
      preservedDraftStart: panel._datetimeLocalToIso(foldDraft.start, foldDraft.start_millis),
      preservedDraftEnd: panel._datetimeLocalToIso(foldDraft.end, foldDraft.end_millis),
    };
    panel._hass.config.time_zone = "Asia/Kathmandu";
    result.kathmanduIso = panel._datetimeLocalToIso("2026-07-13T23:45");
    panel._hass.config.time_zone = "Invalid/Zone";
    result.invalidZoneFallback = panel._datetimeLocalToIso("2026-07-13T18:00");
    return result;
  });
  expect(values).toEqual({
    summerLocal: "2026-07-13T14:00",
    summerIso: "2026-07-13T18:00:00.000Z",
    winterIso: "2026-01-13T18:00:00.000Z",
    skippedTime: "",
    repeatedDefault: "2026-11-01T05:30:00.000Z",
    repeatedPreserved: "2026-11-01T06:30:42.123Z",
    invalidDate: "",
    preservedDraftStart: "2026-11-01T06:30:42.123Z",
    preservedDraftEnd: "2026-11-01T07:00:17.456Z",
    kathmanduIso: "2026-07-13T18:00:00.000Z",
    invalidZoneFallback: "2026-07-13T18:00:00.000Z",
  });
});
test("HVAC associations render ready and learning thermostat gauges", async ({ page }) => {
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    {
      title: "HVAC & Thermostats",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/hvac_associations",
      labels: { slower: "Slower", faster: "Faster", stable: "Stable" },
    },
    {
      "climate.downstairs": { state: "cool", attributes: { temperature_unit: "°F" } },
      "climate.upstairs": { state: "heat", attributes: { temperature_unit: "°C" } },
      "climate.bedroom": { state: "heat", attributes: { temperature_unit: "°F" } },
    },
  );

  await expect(card.locator("[data-hvac-association]")).toHaveCount(3);
  await expect(card.locator('[data-thermostat="climate.downstairs"] [data-mode="heating"]')).toContainText("92%");
  await expect(card.locator('[data-thermostat="climate.downstairs"] [data-mode="cooling"]')).toContainText("108%");
  await expect(card.locator('[data-thermostat="climate.upstairs"] [data-mode="heating"]')).toContainText("25 min");
  await expect(card.locator('[data-thermostat="climate.upstairs"] [data-mode="heating"] .gauge-value')).toHaveCount(0);
  await expect(card.locator('[data-thermostat="climate.downstairs"] [data-mode="heating"] .trend')).toHaveText("Slower");
  await expect(card.locator('[data-thermostat="climate.bedroom"] [data-mode="cooling"]')).toHaveCount(0);
  for (const mode of ["heating", "cooling"]) {
    await expect(card.locator(`[data-thermostat="climate.downstairs"] [data-mode="${mode}"] svg`)).toHaveAttribute(
      "aria-label",
      new RegExp(`Heat Pump.*Downstairs.*${mode}.*(?:92|108)%.*(?:45|55) min`, "i"),
    );
  }
});

test("HVAC associations show learning, attribution, native detail links, and fit narrow screens", async ({ page }) => {
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    { title: "HVAC & Thermostats", entry_id: "entry-1", api_path: "circuitsetup_energy_analyzer/hvac_associations" },
    {
      "climate.downstairs": { state: "cool", attributes: { temperature_unit: "°F" } },
      "climate.upstairs": { state: "heat", attributes: { temperature_unit: "°C" } },
      "climate.bedroom": { state: "heat", attributes: { temperature_unit: "°F" } },
    },
  );
  const upstairs = card.locator('[data-thermostat="climate.upstairs"]');
  await expect(upstairs.locator('[data-mode="heating"]')).toContainText("Building weather baseline");
  await expect(upstairs.locator('[data-mode="cooling"]')).toContainText("—");
  await expect(card.locator('[data-thermostat="climate.bedroom"]')).toContainText("Needs attention");
  await expect(card.locator('[data-thermostat="climate.bedroom"]')).toContainText("Gas heat: supporting blower attribution.");
  await expect(card.locator('[data-thermostat="climate.downstairs"]')).toContainText("Cooling blower supports air handling");
  await expect(card.locator('[data-thermostat="climate.downstairs"]')).toHaveAttribute(
    "href",
    hvacAssociations.items[0].detail_path,
  );
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await card.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  const axe = await new AxeBuilder({ page }).analyze();
  expect(axe.violations.filter((violation) => ["serious", "critical"].includes(violation.impact))).toEqual([]);
});

test("HVAC associations explain how to set up an empty filtered card on desktop and mobile", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/hvac_associations")) return false;
    await route.fulfill({ json: { status: "ok", count: 0, items: [] } });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    { title: "HVAC & Thermostats", entry_id: "entry-1", api_path: "circuitsetup_energy_analyzer/hvac_associations" },
    {},
  );

  await expect(card.locator("[data-hvac-associations-empty]")).toContainText(
    "Link a thermostat in the appliance Advanced Settings, then update the generated dashboard.",
  );
  await expect(card.locator(".association-grid")).toHaveCount(0);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(card.locator("[data-hvac-associations-empty]")).toBeVisible();
  expect(await card.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
});

test("HVAC associations retry one failed request", async ({ page }) => {
  test.info().annotations.push(
    { type: "allow-browser-error", description: "503 http://127.0.0.1:4173/api/circuitsetup_energy_analyzer/hvac_associations?entry_id=entry-1" },
    { type: "allow-browser-error", description: "Failed to load resource: the server responded with a status of 503" },
    { type: "allow-browser-error", description: "hvac_associations?entry_id=entry-1: net::ERR_ABORTED" },
  );
  let attempts = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/hvac_associations")) return false;
    attempts += 1;
    if (attempts === 1) {
      await route.fulfill({ status: 503, body: "" });
      return true;
    }
    return false;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    { entry_id: "entry-1", api_path: "circuitsetup_energy_analyzer/hvac_associations" },
    { "climate.downstairs": { state: "cool", attributes: { temperature_unit: "°F" } } },
  );
  await card.locator("[data-retry-hvac-associations]").click();
  await expect(card.locator("[data-hvac-association]")).toHaveCount(3);
  expect(attempts).toBe(2);
});

test("HVAC associations reload a reused card for a new API key", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/hvac_associations")) return false;
    const entryId = url.searchParams.get("entry_id");
    await route.fulfill({
      json: {
        status: "ok",
        items: [{
          ...hvacAssociations.items[0],
          entry_id: entryId,
          appliance_name: entryId === "entry-b" ? "Second Heat Pump" : "First Heat Pump",
          thermostat_entity_id: entryId === "entry-b" ? "climate.second" : "climate.first",
          thermostat_name: entryId === "entry-b" ? "Second" : "First",
        }],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    { entry_id: "entry-a", api_path: "circuitsetup_energy_analyzer/hvac_associations" },
    {
      "climate.first": { state: "cool", attributes: { temperature_unit: "°F" } },
      "climate.second": { state: "cool", attributes: { temperature_unit: "°F" } },
    },
  );
  await expect(card).toContainText("First Heat Pump");
  await page.evaluate(() => window.__dashboardCard.setConfig({
    entry_id: "entry-b",
    api_path: "circuitsetup_energy_analyzer/hvac_associations",
  }));
  await expect(card).toContainText("Second Heat Pump");
  await expect(card).not.toContainText("First Heat Pump");
  await expect.poll(() => page.evaluate(() => window.__apiCalls
    .filter((call) => call.apiPath.includes("hvac_associations"))
    .map((call) => call.apiPath))).toEqual([
    "circuitsetup_energy_analyzer/hvac_associations?entry_id=entry-a",
    "circuitsetup_energy_analyzer/hvac_associations?entry_id=entry-b",
  ]);
});

test("HVAC associations reload a reused card for the same API key after an empty response", async ({ page }) => {
  let requests = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/hvac_associations")) return false;
    requests += 1;
    await route.fulfill({
      json: requests === 1 ? { status: "ok", items: [] } : {
        status: "ok",
        items: [{
          ...hvacAssociations.items[0],
          entry_id: "entry-1",
          appliance_name: "Updated Heat Pump",
          thermostat_entity_id: "climate.updated",
          thermostat_name: "Updated",
        }],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    { entry_id: "entry-1", api_path: "circuitsetup_energy_analyzer/hvac_associations" },
    { "climate.updated": { state: "cool", attributes: { temperature_unit: "°F" } } },
  );
  await expect(card.locator("[data-hvac-associations-empty]")).toBeVisible();
  await page.evaluate(() => window.__dashboardCard.setConfig({
    entry_id: "entry-1",
    api_path: "circuitsetup_energy_analyzer/hvac_associations",
  }));
  await expect(card).toContainText("Updated Heat Pump");
  expect(requests).toBe(2);
});

test("HVAC associations ignore an old in-flight API key", async ({ page }) => {
  let releaseFirst;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/hvac_associations")) return false;
    const entryId = url.searchParams.get("entry_id");
    const fulfill = () => route.fulfill({
      json: {
        status: "ok",
        items: [{
          ...hvacAssociations.items[0],
          entry_id: entryId,
          appliance_name: entryId === "entry-b" ? "Second Heat Pump" : "First Heat Pump",
          thermostat_entity_id: "climate.downstairs",
        }],
      },
    });
    if (entryId === "entry-a") {
      await new Promise((resolve) => { releaseFirst = async () => { await fulfill(); resolve(); }; });
      return true;
    }
    await fulfill();
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    { entry_id: "entry-a", api_path: "circuitsetup_energy_analyzer/hvac_associations" },
    { "climate.downstairs": { state: "cool", attributes: { temperature_unit: "°F" } } },
  );
  await expect.poll(() => Boolean(releaseFirst)).toBe(true);
  await page.evaluate(() => window.__dashboardCard.setConfig({
    entry_id: "entry-b",
    api_path: "circuitsetup_energy_analyzer/hvac_associations",
  }));
  await expect(card).toContainText("Second Heat Pump");
  await releaseFirst();
  await expect(card).toContainText("Second Heat Pump");
  await expect(card).not.toContainText("First Heat Pump");
});

test("HVAC associations refresh only for revisions and setup changes", async ({ page }) => {
  let requests = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/hvac_associations")) return false;
    requests += 1;
    await route.fulfill({
      json: requests === 4 ? { ...hvacAssociations, items: [] } : {
        ...hvacAssociations,
        items: [{
          ...hvacAssociations.items[0],
          modes: {
            ...hvacAssociations.items[0].modes,
            heating: {
              ...hvacAssociations.items[0].modes.heating,
              score: [92, 107, 123][requests - 1],
            },
          },
        }],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    {
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/hvac_associations",
      revision_entities: ["sensor.heat_pump_health_summary"],
    },
    {
      "climate.downstairs": {
        state: "cool",
        last_updated: "2026-07-29T12:00:00.000Z",
        attributes: { temperature_unit: "°F", temperature: 72 },
      },
      "sensor.downstairs_temperature": {
        state: "72",
        last_updated: "2026-07-29T12:00:00.000Z",
        attributes: { unit_of_measurement: "°F" },
      },
      "sensor.heat_pump_health_summary": {
        state: "Ready",
        attributes: { hvac_association_revision: 1 },
      },
    },
  );
  await expect(card.locator('[data-mode="heating"]')).toContainText("92%");

  await page.evaluate(() => window.__setDashboardState("sensor.unrelated", {
    state: "changed",
    last_updated: "2026-07-29T12:01:00.000Z",
    attributes: {},
  }));
  await expect.poll(() => requests).toBe(1);

  await page.evaluate(() => window.__setDashboardState("sensor.heat_pump_health_summary", {
    state: "Possible issue",
    attributes: { hvac_association_revision: 1, active_alert_count: 1 },
  }));
  await expect.poll(() => requests).toBe(1);

  await page.evaluate(() => window.__setDashboardState("sensor.heat_pump_health_summary", {
    state: "Ready",
    attributes: { hvac_association_revision: 2 },
  }));
  await expect(card.locator('[data-mode="heating"]')).toContainText("107%");
  expect(requests).toBe(2);

  await page.evaluate(() => window.__setDashboardState("climate.downstairs", {
    state: "cool",
    last_updated: "2026-07-29T12:02:00.000Z",
    attributes: { temperature_unit: "°F", temperature: 73 },
  }));
  await expect.poll(() => requests).toBe(2);

  await page.evaluate(() => window.__setDashboardState("sensor.downstairs_temperature", {
    state: "73",
    last_updated: "2026-07-29T12:03:00.000Z",
    attributes: { unit_of_measurement: "°F" },
  }));
  await expect.poll(() => requests).toBe(2);

  await page.evaluate(() => window.__setDashboardState("climate.downstairs", {
    state: "unavailable",
    last_updated: "2026-07-29T12:04:00.000Z",
    attributes: { temperature_unit: "°F", temperature: 73 },
  }));
  await expect(card.locator('[data-mode="heating"]')).toContainText("123%");
  expect(requests).toBe(3);

  await page.evaluate(() => window.__setDashboardState("sensor.downstairs_temperature", {
    state: "unavailable",
    last_updated: "2026-07-29T12:05:00.000Z",
    attributes: { unit_of_measurement: "°F" },
  }));
  await expect(card.locator("[data-hvac-associations-empty]")).toBeVisible();
  expect(requests).toBe(4);

  await page.evaluate(() => window.__setDashboardState("climate.downstairs", {
    state: "off",
    last_updated: "2026-07-29T12:06:00.000Z",
    attributes: { temperature_unit: "°F", temperature: 73 },
  }));
  await expect.poll(() => requests).toBe(4);
});

test("HVAC associations use the revision event without a health entity", async ({ page }) => {
  let requests = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/hvac_associations")) return false;
    requests += 1;
    await route.fulfill({
      json: {
        ...hvacAssociations,
        items: [{
          ...hvacAssociations.items[0],
          modes: {
            ...hvacAssociations.items[0].modes,
            heating: {
              ...hvacAssociations.items[0].modes.heating,
              score: requests === 1 ? 92 : 107,
            },
          },
        }],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    { entry_id: "entry-1", api_path: "circuitsetup_energy_analyzer/hvac_associations" },
    {
      "climate.downstairs": {
        state: "cool",
        attributes: { temperature_unit: "°F", temperature: 72 },
      },
    },
  );
  await expect(card.locator('[data-mode="heating"]')).toContainText("92%");

  await page.evaluate(() => {
    window.__dashboardHass.connection = {
      subscribeEvents: async (handler, eventType) => {
        window.__associationEventHandler = handler;
        window.__associationEventType = eventType;
        return () => { window.__associationUnsubscribed = true; };
      },
    };
    window.__dashboardCard.hass = window.__dashboardHass;
  });
  await expect.poll(() => page.evaluate(() => window.__associationEventType))
    .toBe("circuitsetup_energy_analyzer_hvac_association_updated");

  await page.evaluate(() => window.__associationEventHandler({
    data: { entry_id: "other-entry" },
  }));
  await expect.poll(() => requests).toBe(1);

  await page.evaluate(() => window.__associationEventHandler({
    data: { entry_id: "entry-1" },
  }));
  await expect(card.locator('[data-mode="heating"]')).toContainText("107%");
  expect(requests).toBe(2);

  await page.evaluate(() => window.__dashboardCard.remove());
  await expect.poll(() => page.evaluate(() => window.__associationUnsubscribed))
    .toBe(true);
});

test("HVAC associations keep unrelated updates out of a pending refresh", async ({ page }) => {
  let requests = 0;
  let releaseRefresh;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/hvac_associations")) return false;
    requests += 1;
    const fulfill = async () => route.fulfill({
      json: {
        ...hvacAssociations,
        items: [{
          ...hvacAssociations.items[0],
          modes: {
            ...hvacAssociations.items[0].modes,
            heating: {
              ...hvacAssociations.items[0].modes.heating,
              score: requests === 1 ? 92 : 107,
            },
          },
        }],
      },
    });
    if (requests === 2) {
      await new Promise((resolve) => { releaseRefresh = async () => { await fulfill(); resolve(); }; });
      return true;
    }
    await fulfill();
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    {
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/hvac_associations",
      revision_entities: ["sensor.heat_pump_health_summary"],
    },
    {
      "climate.downstairs": { state: "cool", attributes: { temperature_unit: "°F", temperature: 72 } },
      "sensor.downstairs_temperature": { state: "72", attributes: { unit_of_measurement: "°F" } },
      "sensor.heat_pump_health_summary": {
        state: "Ready",
        attributes: { hvac_association_revision: 1 },
      },
    },
  );
  await expect(card.locator('[data-mode="heating"]')).toContainText("92%");

  await page.evaluate(() => window.__setDashboardState("sensor.heat_pump_health_summary", {
    state: "Ready",
    attributes: { hvac_association_revision: 2 },
  }));
  await expect.poll(() => Boolean(releaseRefresh)).toBe(true);

  await page.evaluate(() => window.__setDashboardState("sensor.unrelated", {
    state: "changed",
    attributes: {},
  }));
  await expect.poll(() => requests).toBe(2);
  await releaseRefresh();
  await expect(card.locator('[data-mode="heating"]')).toContainText("107%");
});

test("HVAC associations label ready modes without a trend as stable", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/hvac_associations")) return false;
    await route.fulfill({
      json: {
        ...hvacAssociations,
        items: [{
          ...hvacAssociations.items[0],
          modes: {
            heating: {
              ...hvacAssociations.items[0].modes.heating,
              trend: null,
            },
          },
        }],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-hvac-associations",
    {
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/hvac_associations",
      labels: { stable: "Stable" },
    },
    { "climate.downstairs": { state: "cool", attributes: { temperature_unit: "°F" } } },
  );
  await expect(card.locator('[data-mode="heating"] .trend')).toHaveText("Stable");
});

test("Home summary omits power flow and separates contribution", async ({ page, isMobile }) => {
  await page.clock.install({ time: new Date("2026-07-12T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [
          [
            { entity_id: "sensor.mains_power", state: "1000", last_changed: "2026-07-10T00:00:00.000Z" },
            { state: "0", last_changed: "2026-07-12T23:59:59.999Z" },
          ],
          [
            { entity_id: "sensor.mains_cost_today", state: "1.00", last_changed: "2026-07-10T00:00:00.000Z" },
            { state: "2.50", last_changed: "2026-07-12T12:00:00.000Z" },
          ],
          [
            { entity_id: "sensor.oven_power", state: "1", last_changed: "2026-07-10T00:00:00.000Z" },
            { state: "0", last_changed: "2026-07-12T23:59:59.999Z" },
          ],
          [
            { entity_id: "sensor.oven_cost", state: "1.00", last_changed: "2026-07-10T00:00:00.000Z" },
            { state: "2.50", last_changed: "2026-07-12T12:00:00.000Z" },
          ],
        ],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({
      json: {
        status: "ok",
        items: ["fridge", "washer", "oven"].map((id, index) => ({
          entry_id: "entry-1",
          circuit_id: id,
          display_name: id,
          daily_totals: ["10", "11"].map((day) => ({
            date: `2026-07-${day}`,
            energy_kwh: index + 1,
            cost: (index + 1) * 0.1,
          })),
        })),
        whole_house: [{
          entry_id: "entry-1",
          circuit_id: "mains",
          daily_totals: ["10", "11"].map((day) => ({
            date: `2026-07-${day}`,
            energy_kwh: 24,
            cost: 1,
          })),
        }],
      },
    });
    return true;
  });
  const states = {
    "sensor.mains_power": { state: "1820", attributes: { unit_of_measurement: "W" } },
    "sensor.mains_energy_today": { state: "12.4", attributes: { unit_of_measurement: "kWh" } },
    "sensor.mains_cost_today": { state: "unavailable", attributes: {} },
    "sensor.mains_average_energy": { state: "11.8", attributes: { unit_of_measurement: "kWh" } },
    "sensor.mains_average_cost": { state: "2.16", attributes: { unit_of_measurement: "USD" } },
    "sensor.mains_l1_current": { state: "7", attributes: { unit_of_measurement: "A" } },
    "sensor.mains_l2_current": { state: "9", attributes: { unit_of_measurement: "A" } },
    "sensor.mains_known": { state: "1450", attributes: { unit_of_measurement: "W" } },
    "sensor.mains_unassigned": { state: "370", attributes: { unit_of_measurement: "W" } },
    "sensor.mains_coverage": { state: "79.7", attributes: { unit_of_measurement: "%" } },
    "sensor.fridge_activity": { state: "Running", attributes: { is_running: true } },
    "sensor.fridge_power": { state: "100", attributes: { unit_of_measurement: "W" } },
    "sensor.fridge_energy": { state: "1.4", attributes: { unit_of_measurement: "kWh" } },
    "sensor.fridge_cost": { state: "0.28", attributes: { unit_of_measurement: "USD" } },
    "sensor.fridge_health": { state: "Normal", attributes: {} },
    "sensor.washer_activity": { state: "Running", attributes: { is_running: true } },
    "sensor.washer_power": { state: "1200", attributes: { unit_of_measurement: "W" } },
    "sensor.washer_energy": { state: "2.2", attributes: { unit_of_measurement: "kWh" } },
    "sensor.washer_cost": { state: "0.5", attributes: { unit_of_measurement: "USD" } },
    "sensor.washer_health": { state: "Normal", attributes: {} },
    "sensor.oven_activity": { state: "Idle", attributes: { is_running: false } },
    "sensor.oven_power": { state: "0.1", attributes: { unit_of_measurement: "kW" } },
    "sensor.oven_energy": { state: "0.7", attributes: { unit_of_measurement: "kWh" } },
    "sensor.oven_cost": { state: "0.14", attributes: { unit_of_measurement: "USD" } },
    "sensor.oven_health": {
      state: "Ready",
      attributes: { electrical_summary: "Possible Imbalance" },
    },
  };
  const appliances = ["fridge", "washer", "oven"].map((id) => ({
    circuit_id: id,
    name: id[0].toUpperCase() + id.slice(1),
    detail_path: `/circuitsetup-energy-analyzer-evidence?appliance_detail=1&circuit_id=${id}`,
    activity_entity: `sensor.${id}_activity`,
    power_entities: [`sensor.${id}_power`],
    energy_today_entity: `sensor.${id}_energy`,
    cost_today_entity: `sensor.${id}_cost`,
    health_entity: `sensor.${id}_health`,
  }));
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        power_entities: ["sensor.mains_power"],
        current_entities: ["sensor.mains_l1_current", "sensor.mains_l2_current"],
        daily_energy_usage_entity: "sensor.mains_energy_today",
        cost_today_entity: "sensor.mains_cost_today",
        average_kwh_per_day_entity: "sensor.mains_average_energy",
        average_cost_per_day_entity: "sensor.mains_average_cost",
        monitored_power_entity: "sensor.mains_known",
        balance_power_entity: "sensor.mains_unassigned",
        monitored_coverage_entity: "sensor.mains_coverage",
      },
      appliances,
      labels: { unavailable: "Unavailable" },
    },
    states,
  );

  await expect(card).not.toContainText("Active now");
  await expect(card.locator("[data-appliance-id]")).toHaveCount(0);
  await expect(card.locator(".contribution")).toHaveCSS("margin-top", "12px");
  const summaryKpis = card.locator(".kpis:has(.metric)");
  await expect.poll(() => summaryKpis.evaluate((element) => (
    getComputedStyle(element).gridTemplateColumns
      .split(" ")
      .filter((track) => Number.parseFloat(track) > 0)
      .length
  ))).toBe(isMobile ? 2 : 6);
  await expect(summaryKpis.locator(".metric").first()).toHaveCSS(
    "background-color",
    "rgba(0, 0, 0, 0)",
  );
  await expect(card.locator(".contribution h3")).toHaveText("Appliance Energy/Cost");
  await expect(card.locator(".contribution h3 + .controls")).toBeVisible();
  await expect(card.locator("[data-contribution-window]")).toHaveCount(0);
  await expect(card.locator(".flow")).toHaveCount(0);
  await expect(card).not.toContainText("House power:");
  const clearedTotals = await page.evaluate(() => {
    window.__apiCalls.length = 0;
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-10T00:00:00.000Z",
        end: "2026-07-12T23:59:59.999Z",
        compare: false,
      },
    }));
    return {
      contributions: window.__dashboardCard._rollingContributionByCircuit,
      summary: window.__dashboardCard._rangeSummary,
    };
  });
  expect(clearedTotals).toEqual({ contributions: {}, summary: {} });
  await expect(card.locator(".flow")).toHaveCount(0);
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 10-12)" })).toContainText("60.4 kWh");
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 10-12)" }).locator("small"))
    .toHaveText("Average: 35.4 kWh (3 days)");
  await expect(card.locator(".metric").filter({ hasText: "Cost (Jul 10-12)" })).toContainText("$2.92");
  await expect(card.locator(".metric").filter({ hasText: "Cost (Jul 10-12)" }).locator("small"))
    .toHaveText("Average: $6.48 (3 days)");
  await expect(card.locator(".metric").filter({ hasText: "Amps Now" })).toContainText("16 A");
  await expect(card.locator(".metric").filter({ hasText: "Amps Now" }).locator("small"))
    .toHaveCount(0);
  await expect(card.locator(".metric").filter({ hasText: "House power" })).toHaveCount(0);
  await expect(card).not.toContainText("% more");
  await expect(card).not.toContainText("% less");
  await expect(card.locator(".bar-row").filter({ hasText: "Oven" })).toContainText("6.7 kWh");
  await page.evaluate(() => {
    window.__setDashboardState("sensor.mains_l2_current", {
      state: "unavailable",
      attributes: { unit_of_measurement: "A" },
    });
  });
  await expect(card.locator(".metric").filter({ hasText: "Amps Now" }))
    .toContainText("Unavailable");
  const contributionHistory = card.locator("[data-chart-history]");
  await expect(contributionHistory).toBeVisible();
  expect(await contributionHistory.evaluate((link) => {
    const url = new URL(link.href);
    return {
      entities: url.searchParams.get("entity_id"),
      start: url.searchParams.get("start_date"),
      end: url.searchParams.get("end_date"),
    };
  })).toEqual({
    entities: "sensor.fridge_energy,sensor.washer_energy,sensor.oven_energy",
    start: "2026-07-10T00:00:00.000Z",
    end: "2026-07-12T23:59:59.999Z",
  });
  await card.locator('[data-contribution-mode="cost"]').click();
  await expect(card.locator(".bar-row").filter({ hasText: "Oven" })).toContainText("$0.74");
  await expect.poll(() => contributionHistory.evaluate((link) => (
    new URL(link.href).searchParams.get("entity_id")
  ))).toBe("sensor.fridge_cost,sensor.washer_cost,sensor.oven_cost");
  const historyCalls = await page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.includes("history/period/")).length
  ));
  const insightCalls = await page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.split("?")[0].endsWith("/appliance_insights")).length
  ));
  await page.evaluate(() => {
    window.__setDashboardState("sensor.fridge_energy", {
      state: "2.4",
      attributes: { unit_of_measurement: "kWh" },
    });
    window.__dashboardCard.hass = window.__dashboardHass;
  });
  await card.locator('[data-contribution-mode="energy"]').click();
  await expect(card.locator(".bar-row").filter({ hasText: "Fridge" })).toContainText("4.4 kWh");
  expect(await page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.includes("history/period/")).length
  ))).toBe(0);
  expect(await page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.split("?")[0].endsWith("/appliance_insights")).length
  ))).toBe(insightCalls);
  expect(historyCalls).toBe(0);
  await toHaveNoViolations(page);
  await page.evaluate(() => {
    const root = document.documentElement.style;
    root.setProperty("--card-background-color", "#1f2937");
    root.setProperty("--secondary-background-color", "#374151");
    root.setProperty("--primary-text-color", "#f9fafb");
    root.setProperty("--secondary-text-color", "#d1d5db");
    root.setProperty("--divider-color", "#6b7280");
    root.setProperty("--warning-color", "#fbbf24");
  });
  await toHaveNoViolations(page);
});

test("home summary uses the mains graph history for the amps average", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-12T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [
          [
            { entity_id: "sensor.mains_power", state: "1000", last_changed: "2026-07-12T00:00:00.000Z" },
            { state: "2000", last_changed: "2026-07-12T12:00:00.000Z" },
          ],
          [
            { entity_id: "sensor.mains_l1_current", state: "2000", last_changed: "2026-07-12T00:00:00.000Z" },
            { state: "4000", last_changed: "2026-07-12T12:00:00.000Z" },
          ],
          [
            { entity_id: "sensor.mains_l2_current", state: "0.003", last_changed: "2026-07-12T00:00:00.000Z" },
            { state: "0.006", last_changed: "2026-07-12T12:00:00.000Z" },
          ],
        ],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  await openDashboardCards(page, [
    {
      tagName: "circuitsetup-energy-analyzer-context-graph",
      config: {
        title: "Mains total power and amps",
        entities: [
          { entity: "sensor.mains_power", name: "Mains total power", series_id: "mains:power", axis: "left" },
          { entity: "sensor.mains_l1_current", name: "Total Amps", series_id: "mains:current", axis: "right" },
          { entity: "sensor.mains_l2_current", name: "Total Amps", series_id: "mains:current", axis: "right" },
        ],
      },
    },
    {
      tagName: "circuitsetup-energy-analyzer-house-flow",
      config: {
        title: "Home energy summary",
        api_path: "circuitsetup_energy_analyzer/appliance_insights",
        primary_mains: {
          power_entities: ["sensor.mains_power"],
          current_entities: ["sensor.mains_l1_current", "sensor.mains_l2_current"],
        },
      },
    },
  ], {
    "sensor.mains_power": { state: "2000", attributes: { unit_of_measurement: "W" } },
    "sensor.mains_l1_current": { state: "4000", attributes: { unit_of_measurement: "mA" } },
    "sensor.mains_l2_current": { state: "0.006", attributes: { unit_of_measurement: "kA" } },
  });

  const summary = page.locator("circuitsetup-energy-analyzer-house-flow");
  const amps = summary.locator(".metric").filter({ hasText: "Amps Now" });
  await expect(amps).toContainText("10 A");
  await expect(amps.locator("small")).toHaveCount(0);
});

test("mains graph calculates power across the selected range from amps, volts, and PF", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [
          [
            { entity_id: "sensor.mains_current", state: "10", last_changed: "2026-07-31T00:00:00.000Z" },
            { state: "5", last_changed: "2026-07-31T12:00:00.000Z" },
          ],
          [
            { entity_id: "sensor.mains_voltage", state: "120", last_changed: "2026-07-31T00:00:00.000Z" },
            { state: "120", last_changed: "2026-07-31T12:00:00.000Z" },
          ],
          [
            { entity_id: "sensor.mains_power_factor", state: "0.9", last_changed: "2026-07-31T00:00:00.000Z" },
            { state: "0.9", last_changed: "2026-07-31T12:00:00.000Z" },
          ],
        ],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  await openDashboardCards(page, [
    {
      tagName: "circuitsetup-energy-analyzer-context-graph",
      config: {
        title: "Mains total power and amps",
        entities: [
          { entity: "sensor.mains_current", name: "Total Amps", series_id: "mains:current", axis: "right" },
          { entity: "sensor.mains_voltage", name: "Mains voltage", series_id: "mains:voltage", axis: "left", hidden: true },
          { entity: "sensor.mains_power_factor", name: "Mains power factor", series_id: "mains:power_factor", axis: "left", hidden: true },
        ],
      },
    },
    {
      tagName: "circuitsetup-energy-analyzer-house-flow",
      config: {
        title: "Home energy summary",
        api_path: "circuitsetup_energy_analyzer/appliance_insights",
        primary_mains: {
          current_entities: ["sensor.mains_current"],
          voltage_entities: ["sensor.mains_voltage"],
          power_factor_entities: ["sensor.mains_power_factor"],
        },
      },
    },
  ], {
    "sensor.mains_current": { state: "10", attributes: { unit_of_measurement: "A" } },
    "sensor.mains_voltage": { state: "120", attributes: { unit_of_measurement: "V" } },
    "sensor.mains_power_factor": { state: "0.9", attributes: {} },
  });

  const graph = page.locator("circuitsetup-energy-analyzer-context-graph");
  await expect(graph.locator(".legend")).toContainText("Mains total power (calculated)");
  await expect(graph.locator(".legend")).not.toContainText("Mains voltage");
  await expect(graph.locator(".legend")).not.toContainText("Mains power factor");
  const values = await graph.locator('[data-chart-point][data-chart-name="Mains total power (calculated)"]')
    .evaluateAll((points) => points.map((point) => Number(String(point.dataset.chartValue).replaceAll(",", ""))));
  expect(values).toEqual([1080, 540]);
  await expect(page.locator("circuitsetup-energy-analyzer-house-flow .metric")
    .filter({ hasText: "Power Now" })).toContainText("1,080 W");
});

test("mains graph keeps a gap when calculated power inputs are unavailable", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [
          [
            { entity_id: "sensor.mains_current", state: "10", last_changed: "2026-07-31T00:00:00.000Z" },
            { state: "unavailable", last_changed: "2026-07-31T06:00:00.000Z" },
            { state: "5", last_changed: "2026-07-31T12:00:00.000Z" },
          ],
          [{ entity_id: "sensor.mains_voltage", state: "120", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_power_factor", state: "0.9", last_changed: "2026-07-31T00:00:00.000Z" }],
        ],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "Mains total power and amps",
      entities: [
        { entity: "sensor.mains_current", name: "Total Amps", series_id: "mains:current", axis: "right" },
        { entity: "sensor.mains_voltage", name: "Mains voltage", series_id: "mains:voltage", axis: "left", hidden: true },
        { entity: "sensor.mains_power_factor", name: "Mains power factor", series_id: "mains:power_factor", axis: "left", hidden: true },
      ],
    },
    {
      "sensor.mains_current": { state: "5", attributes: { unit_of_measurement: "A" } },
      "sensor.mains_voltage": { state: "120", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_power_factor": { state: "0.9", attributes: {} },
    },
  );

  await expect.poll(() => page.evaluate(() => {
    const card = window.__dashboardCard;
    const entities = card._resolvedEntities(card._dashboardConfig);
    const power = card._mainsAwareSeries(card._history, entities, Date.parse("2026-07-31T00:00:00.000Z"), "")
      .find((item) => item.series_id === "mains:power");
    return (power?.points || []).map((point) => Number.isFinite(point.value) ? point.value : null);
  })).toEqual([1080, null, 540]);
});

test("mains graph does not calculate power from incomplete configured histories", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [
          [{ entity_id: "sensor.mains_l1_current", state: "10", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_l2_current", state: "5", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_l1_voltage", state: "120", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_l1_power_factor", state: "0.9", last_changed: "2026-07-31T00:00:00.000Z" }],
        ],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const graph = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "Mains total power and amps",
      entities: [
        { entity: "sensor.mains_l1_current", name: "Total Amps", series_id: "mains:current", axis: "right" },
        { entity: "sensor.mains_l2_current", name: "Total Amps", series_id: "mains:current", axis: "right" },
        { entity: "sensor.mains_l1_voltage", name: "Mains voltage", series_id: "mains:voltage", axis: "left", hidden: true },
        { entity: "sensor.mains_l2_voltage", name: "Mains voltage", series_id: "mains:voltage", axis: "left", hidden: true },
        { entity: "sensor.mains_l1_power_factor", name: "Mains power factor", series_id: "mains:power_factor", axis: "left", hidden: true },
        { entity: "sensor.mains_l2_power_factor", name: "Mains power factor", series_id: "mains:power_factor", axis: "left", hidden: true },
      ],
    },
  );

  await expect(graph.locator(".legend")).not.toContainText("Mains total power (calculated)");
});

test("mains graph rejects out-of-range historical power factors", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    await route.fulfill({
      json: [
        [{ entity_id: "sensor.mains_current", state: "10", last_changed: "2026-07-31T00:00:00.000Z" }],
        [{ entity_id: "sensor.mains_voltage", state: "120", last_changed: "2026-07-31T00:00:00.000Z" }],
        [{ entity_id: "sensor.mains_power_factor", state: "150", last_changed: "2026-07-31T00:00:00.000Z" }],
      ],
    });
    return true;
  });
  await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "Mains total power and amps",
      y_axis_label: "W",
      entities: [
        { entity: "sensor.mains_current", name: "Total Amps", series_id: "mains:current", axis: "right" },
        { entity: "sensor.mains_voltage", name: "Mains voltage", series_id: "mains:voltage", axis: "left", hidden: true },
        { entity: "sensor.mains_power_factor", name: "Mains power factor", series_id: "mains:power_factor", axis: "left", hidden: true },
      ],
    },
    {
      "sensor.mains_current": { state: "10", attributes: { unit_of_measurement: "A" } },
      "sensor.mains_voltage": { state: "120", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_power_factor": { state: "150", attributes: { unit_of_measurement: "%" } },
    },
  );

  await expect.poll(() => page.evaluate(() => {
    const card = window.__dashboardCard;
    const entities = card._resolvedEntities(card._dashboardConfig);
    const power = card._mainsAwareSeries(
      card._history,
      entities,
      Date.parse("2026-07-31T00:00:00.000Z"),
      "W",
    ).find((item) => item.series_id === "mains:power");
    return (power?.points || []).map((point) => Number.isFinite(point.value) ? point.value : null);
  })).toEqual([null]);
});

test("mains graph normalizes milliwatt history to watts", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    await route.fulfill({
      json: [[{
        entity_id: "sensor.mains_power",
        state: "1000",
        last_changed: "2026-07-31T00:00:00.000Z",
      }]],
    });
    return true;
  });
  const graph = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "Mains total power and amps",
      y_axis_label: "W",
      entities: [{
        entity: "sensor.mains_power",
        name: "Mains total power",
        series_id: "mains:power",
        axis: "left",
      }],
    },
    {
      "sensor.mains_power": { state: "1000", attributes: { unit_of_measurement: "mW" } },
    },
  );

  await expect(graph.locator('[data-chart-name="Mains total power"]'))
    .toHaveAttribute("data-chart-value", "1");
});

test("home summary converts megawatt power sources to watts", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: { power_entities: ["sensor.mains_power_megawatt"] },
    },
    {
      "sensor.mains_power_megawatt": { state: "1", attributes: { unit_of_measurement: "MW" } },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Power Now" })).toContainText("1,000,000 W");
});

test("updating a library automation preserves its blueprint path and omitted inputs", async ({ page }) => {
  await mockPanelApi(page);
  await page.goto("/tests/e2e/panel.html");
  await page.evaluate(async () => {
    const { AutomationMethods } = await import(
      "/custom_components/circuitsetup_energy_analyzer/frontend/energy-analyzer-automations.js"
    );
    const panel = new AutomationMethods();
    const priorPath = "circuitsetup_energy_analyzer/finished_123456789abc.yaml";
    const followUp = [{ event: "washer_done" }];
    let config = { alias: "Washer", use_blueprint: { path: priorPath, input: { follow_up: followUp, activity: "sensor.washer" } } };
    const blueprintCalls = [];
    panel._hass = {
      callWS: async (message) => {
        blueprintCalls.push(message.type);
        return { [priorPath]: { metadata: { input: {
          reminder: { default: 7 },
          start: { default: 20 },
          stop: { default: 15 },
        } } } };
      },
      callApi: async (method, _path, value) => {
        if (method === "POST") config = value;
        return config;
      },
    };
    panel._autoText = (key) => key;
    panel._escape = String;
    const host = document.createElement("div");
    host.id = "automation-regression";
    panel.shadowRoot = host.attachShadow({ mode: "open" });
    document.body.append(host);
    const circuit = { circuit_id: "washer", id_prefix: "csea_washer_", name: "Washer", sources: {} };
    const recipe = {
      title: "Finished",
      description: "Completion",
      blueprint: { path: "circuitsetup_energy_analyzer/finished_abcdef123456.yaml" },
      fields: {
        activity: { name: "Running signal", selector: { entity: { filter: [{ domain: ["sensor"] }] } }, default: "" },
        reminder: { name: "Reminder", selector: { number: { min: 0, max: 10, step: 1 } }, default: 5 },
        start: { name: "Start", selector: { number: { min: 1, max: 100, step: 1 } }, default: 20 },
        stop: { name: "Stop", selector: { number: { min: 1, max: 100, step: 1 } }, default: 10 },
        link: { name: "Link", selector: { text: {} }, default: "" },
      },
    };
    panel._payload = { meters: [], circuits: [circuit], catalog: { finished: recipe }, phones: [] };
    panel._hass.states = {};
    panel._render = () => {
      panel.shadowRoot.innerHTML = panel._renderAutomations();
      panel._bindAutomations();
    };
    await panel._selectAutomation(circuit, "finished");
    window.automationRegression = { read: () => ({ config, blueprintCalls }) };
  });
  const host = page.locator("#automation-regression");
  const save = () => host.locator("[data-save-automation]").click();
  const read = () => page.evaluate(() => window.automationRegression.read());
  await host.locator('[name="alias"]').fill("Washer finished");
  await save();
  await expect.poll(read).toEqual({
    config: {
      alias: "Washer finished",
      use_blueprint: {
        path: "circuitsetup_energy_analyzer/finished_123456789abc.yaml",
        input: { follow_up: [{ event: "washer_done" }], activity: "sensor.washer" },
      },
    },
    blueprintCalls: ["blueprint/list"],
  });
  await host.locator('[name="activity"]').selectOption("");
  await save();
  await expect.poll(async () => (await read()).config.use_blueprint.input).toEqual({
    follow_up: [{ event: "washer_done" }],
    activity: "",
  });
  await host.locator('[name="reminder"]').fill("0");
  await save();
  await expect.poll(async () => (await read()).config.use_blueprint.input).toEqual({
    follow_up: [{ event: "washer_done" }],
    activity: "",
    reminder: 0,
  });
  await host.locator("[data-advanced] summary").click();
  await expect(host.locator('[name="stop"]')).toHaveValue("15");
  await host.locator('[name="start"]').fill("12");
  await save();
  await expect(host.locator("[data-notice]")).toHaveText("threshold");
  expect((await read()).config.use_blueprint.input).not.toHaveProperty("start");
});

test("secondary mains normalizes all power sources and requires complete readings", async ({ page }) => {
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      mode: "mains",
      primary_mains: {},
      secondary_mains: [
        { name: "Garage feed", power_entities: ["sensor.garage_l1", "sensor.garage_l2"] },
        { name: "Workshop feed", power_entities: ["sensor.workshop_l1", "sensor.workshop_l2"] },
      ],
    },
    {
      "sensor.garage_l1": { state: "1", attributes: { unit_of_measurement: "kW" } },
      "sensor.garage_l2": { state: "500", attributes: { unit_of_measurement: "W" } },
      "sensor.workshop_l1": { state: "500", attributes: { unit_of_measurement: "W" } },
      "sensor.workshop_l2": { state: "unavailable", attributes: { unit_of_measurement: "W" } },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Garage feed" })).toContainText("1,500 W");
  await expect(card.locator(".metric").filter({ hasText: "Workshop feed" })).toContainText("Unavailable");
});

test("home summary uses filtered mains power sources for live totals", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        power_entities: ["sensor.mains_voltage_power", "sensor.mains_power"],
        chart_power_entities: ["sensor.mains_power"],
      },
    },
    {
      "sensor.mains_voltage_power": { state: "230", attributes: { unit_of_measurement: "W" } },
      "sensor.mains_power": { state: "1000", attributes: { unit_of_measurement: "W" } },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Power Now" })).toContainText("1,000 W");
});

test("home summary pairs live derived metrics by leg", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        current_entities: ["sensor.mains_l1_current", "sensor.mains_l2_current"],
        current_legs: ["a", "b"],
        voltage_entities: ["sensor.mains_l2_voltage", "sensor.mains_l1_voltage"],
        voltage_legs: ["b", "a"],
        power_factor_entities: ["sensor.mains_l2_power_factor", "sensor.mains_l1_power_factor"],
        power_factor_legs: ["b", "a"],
      },
    },
    {
      "sensor.mains_l1_current": { state: "10", attributes: { unit_of_measurement: "A" } },
      "sensor.mains_l2_current": { state: "20", attributes: { unit_of_measurement: "A" } },
      "sensor.mains_l1_voltage": { state: "100", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_l2_voltage": { state: "200", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_l1_power_factor": { state: "0.5", attributes: {} },
      "sensor.mains_l2_power_factor": { state: "1", attributes: {} },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Power Now" })).toContainText("4,500 W");
});

test("home summary rejects a legged singleton source for another leg", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        current_entities: ["sensor.mains_l1_current", "sensor.mains_l2_current"],
        current_legs: ["a", "b"],
        voltage_entities: ["sensor.mains_l1_voltage"],
        voltage_legs: ["a"],
        power_factor_entities: ["sensor.mains_l1_power_factor"],
        power_factor_legs: ["a"],
      },
    },
    {
      "sensor.mains_l1_current": { state: "10", attributes: { unit_of_measurement: "A" } },
      "sensor.mains_l2_current": { state: "20", attributes: { unit_of_measurement: "A" } },
      "sensor.mains_l1_voltage": { state: "100", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_l1_power_factor": { state: "0.5", attributes: {} },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Power Now" })).toContainText("Unavailable");
});

test("home summary derives zero power when live PF is zero", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        current_entities: ["sensor.mains_current"],
        voltage_entities: ["sensor.mains_voltage"],
        power_factor_entities: ["sensor.mains_power_factor"],
      },
    },
    {
      "sensor.mains_current": { state: "0", attributes: { unit_of_measurement: "A" } },
      "sensor.mains_voltage": { state: "120", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_power_factor": { state: "0", attributes: {} },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Power Now" })).toContainText("0 W");
});

test("home summary derives signed power from a negative power factor", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        current_entities: ["sensor.mains_current"],
        voltage_entities: ["sensor.mains_voltage"],
        power_factor_entities: ["sensor.mains_power_factor"],
      },
    },
    {
      "sensor.mains_current": { state: "10", attributes: { unit_of_measurement: "A" } },
      "sensor.mains_voltage": { state: "120", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_power_factor": { state: "-50", attributes: { unit_of_measurement: "%" } },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Power Now" })).toContainText("-600 W");
});

test("home summary derives amps from signed power and power factor", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        power_entities: ["sensor.mains_power"],
        voltage_entities: ["sensor.mains_voltage"],
        power_factor_entities: ["sensor.mains_power_factor"],
      },
    },
    {
      "sensor.mains_power": { state: "-1000", attributes: { unit_of_measurement: "W" } },
      "sensor.mains_voltage": { state: "100", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_power_factor": { state: "-0.5", attributes: {} },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Amps Now" })).toContainText("20 A");
});

test("mains graph pairs calculated history by leg", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [
          [{ entity_id: "sensor.mains_l1_current", state: "10", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_l2_current", state: "20", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_l2_voltage", state: "200", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_l1_voltage", state: "100", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_l2_power_factor", state: "1", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_l1_power_factor", state: "0.5", last_changed: "2026-07-31T00:00:00.000Z" }],
        ],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const graph = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "Mains total power and amps",
      entities: [
        { entity: "sensor.mains_l1_current", name: "Total Amps", series_id: "mains:current", axis: "right", leg: "a" },
        { entity: "sensor.mains_l2_current", name: "Total Amps", series_id: "mains:current", axis: "right", leg: "b" },
        { entity: "sensor.mains_l2_voltage", name: "Mains voltage", series_id: "mains:voltage", axis: "left", hidden: true, leg: "b" },
        { entity: "sensor.mains_l1_voltage", name: "Mains voltage", series_id: "mains:voltage", axis: "left", hidden: true, leg: "a" },
        { entity: "sensor.mains_l2_power_factor", name: "Mains power factor", series_id: "mains:power_factor", axis: "left", hidden: true, leg: "b" },
        { entity: "sensor.mains_l1_power_factor", name: "Mains power factor", series_id: "mains:power_factor", axis: "left", hidden: true, leg: "a" },
      ],
    },
  );

  const values = await graph.locator('[data-chart-point][data-chart-name="Mains total power (calculated)"]')
    .evaluateAll((points) => points.map((point) => Number(String(point.dataset.chartValue).replaceAll(",", ""))));
  expect(values).toEqual([4500]);
});

test("home summary omits derived amps without power factor", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        power_entities: ["sensor.mains_power"],
        voltage_entities: ["sensor.mains_voltage"],
      },
    },
    {
      "sensor.mains_power": { state: "1200", attributes: { unit_of_measurement: "W" } },
      "sensor.mains_voltage": { state: "120", attributes: { unit_of_measurement: "V" } },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Amps Now" })).toHaveCount(0);
});

test("completed day labels amps as the time-weighted average", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-01T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [
          [
            { entity_id: "sensor.mains_l1_current", state: "2", last_changed: "2026-07-31T00:00:00.000Z" },
            { state: "4", last_changed: "2026-07-31T12:00:00.000Z" },
          ],
          [
            { entity_id: "sensor.mains_l2_current", state: "3", last_changed: "2026-07-31T00:00:00.000Z" },
            { state: "6", last_changed: "2026-07-31T12:00:00.000Z" },
          ],
        ],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  await openDashboardCards(page, [
    {
      tagName: "circuitsetup-energy-analyzer-context-graph",
      config: {
        title: "Mains total power and amps",
        entities: [
          { entity: "sensor.mains_l1_current", name: "Total Amps", series_id: "mains:current", axis: "left" },
          { entity: "sensor.mains_l2_current", name: "Total Amps", series_id: "mains:current", axis: "left" },
        ],
      },
    },
    {
      tagName: "circuitsetup-energy-analyzer-house-flow",
      config: {
        title: "Home energy summary",
        api_path: "circuitsetup_energy_analyzer/appliance_insights",
        primary_mains: {
          current_entities: ["sensor.mains_l1_current", "sensor.mains_l2_current"],
        },
      },
    },
  ], {
    "sensor.mains_l1_current": { state: "4", attributes: { unit_of_measurement: "A" } },
    "sensor.mains_l2_current": { state: "6", attributes: { unit_of_measurement: "A" } },
  });
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-31T00:00:00.000Z",
        end: "2026-07-31T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  const amps = page.locator("circuitsetup-energy-analyzer-house-flow")
    .locator(".metric")
    .filter({ hasText: "Average Amps (Jul 31)" });
  await expect(amps).toContainText("7.5 A");
  await expect(amps.locator("small")).toHaveCount(0);
});

test("completed day derives average amps from appliance current history", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-01T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [[
          { entity_id: "sensor.fridge_current", state: "2", last_changed: "2026-07-31T00:00:00.000Z" },
          { state: "4", last_changed: "2026-07-31T12:00:00.000Z" },
        ]],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [{ circuit_id: "fridge", name: "Fridge", current_entities: ["sensor.fridge_current"] }],
    },
    {
      "sensor.fridge_current": { state: "4", attributes: { unit_of_measurement: "A" } },
    },
  );
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-31T00:00:00.000Z",
        end: "2026-07-31T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  await expect(card.locator(".metric").filter({ hasText: "Average Amps (Jul 31)" })).toContainText("3 A");
});

test("completed day falls back to appliance current history when mains history is missing", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-01T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [[
          { entity_id: "sensor.fridge_current", state: "2", last_changed: "2026-07-31T00:00:00.000Z" },
          { state: "4", last_changed: "2026-07-31T12:00:00.000Z" },
        ]],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: { current_entities: ["sensor.mains_current"] },
      appliances: [{ circuit_id: "fridge", name: "Fridge", current_entities: ["sensor.fridge_current"] }],
    },
    {
      "sensor.mains_current": { state: "10", attributes: { unit_of_measurement: "A" } },
      "sensor.fridge_current": { state: "4", attributes: { unit_of_measurement: "A" } },
    },
  );
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-31T00:00:00.000Z",
        end: "2026-07-31T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  await expect(card.locator(".metric").filter({ hasText: "Average Amps (Jul 31)" })).toContainText("3 A");
});

test("completed day reloads fallback amps when the range changes", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-02T12:00:00.000Z") });
  const historyDates = [];
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      const date = url.pathname.includes("2026-07-31") ? "2026-07-31" : "2026-07-30";
      historyDates.push(date);
      await route.fulfill({
        json: [[{
          entity_id: "sensor.fridge_current",
          state: date === "2026-07-31" ? "2" : "4",
          last_changed: `${date}T00:00:00.000Z`,
        }]],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [{ circuit_id: "fridge", name: "Fridge", current_entities: ["sensor.fridge_current"] }],
    },
    {
      "sensor.fridge_current": { state: "4", attributes: { unit_of_measurement: "A" } },
    },
  );
  const setRange = async (date) => page.evaluate((start) => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: `${start}T00:00:00.000Z`,
        end: `${start}T23:59:59.999Z`,
        compare: false,
      },
    }));
  }, date);

  await setRange("2026-07-31");
  await expect(card.locator(".metric").filter({ hasText: "Average Amps (Jul 31)" })).toContainText("2 A");
  const jul30CallsBefore = historyDates.filter((date) => date === "2026-07-30").length;
  await setRange("2026-07-30");
  await expect.poll(() => historyDates.filter((date) => date === "2026-07-30").length).toBeGreaterThan(jul30CallsBefore);
  await expect(card.locator(".metric").filter({ hasText: "Average Amps (Jul 30)" })).toContainText("4 A");
});

test("multi-day fallback amps use Recorder statistics instead of raw history", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-01T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [{
        circuit_id: "fridge",
        name: "Fridge",
        power_entities: ["sensor.fridge_power"],
        voltage_entities: ["sensor.fridge_voltage"],
        power_factor_entities: ["sensor.fridge_power_factor"],
      }],
    },
    {
      "sensor.fridge_power": { state: "1000", attributes: { unit_of_measurement: "W" } },
      "sensor.fridge_voltage": { state: "100", attributes: { unit_of_measurement: "V" } },
      "sensor.fridge_power_factor": { state: "0.5", attributes: {} },
    },
  );
  await page.evaluate(() => {
    window.__apiCalls.length = 0;
    window.__wsCalls = [];
    window.__dashboardHass.callWS = async (request) => {
      window.__wsCalls.push(request);
      return {
        "sensor.fridge_power": [{ start: Date.parse("2026-07-28T00:00:00.000Z"), mean: 1000 }],
        "sensor.fridge_voltage": [{ start: Date.parse("2026-07-28T00:00:00.000Z"), mean: 100 }],
        "sensor.fridge_power_factor": [{ start: Date.parse("2026-07-28T00:00:00.000Z"), mean: 0.5 }],
      };
    };
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-28T00:00:00.000Z",
        end: "2026-07-30T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  await expect.poll(() => page.evaluate(() => window.__wsCalls.length)).toBe(1);
  expect(await page.evaluate(() => window.__wsCalls[0])).toEqual({
    type: "recorder/statistics_during_period",
    start_time: "2026-07-28T00:00:00.000Z",
    end_time: "2026-07-30T23:59:59.999Z",
    statistic_ids: [
      "sensor.fridge_power",
      "sensor.fridge_voltage",
      "sensor.fridge_power_factor",
    ],
    period: "hour",
    types: ["mean"],
  });
  expect(await page.evaluate(() => (
    window.__apiCalls.some(({ apiPath }) => apiPath.includes("history/period/2026-07-28"))
  ))).toBe(false);
  await expect(card.locator(".metric").filter({ hasText: "Average Amps (Jul 28-30)" }))
    .toContainText("20 A");
});

test("completed day retries fallback amps after a Recorder failure", async ({ page }) => {
  test.info().annotations.push(
    { type: "allow-browser-error", description: "503 http://127.0.0.1:4173/api/history/period/" },
    { type: "allow-browser-error", description: "Failed to load resource: the server responded with a status of 503" },
    { type: "allow-browser-error", description: "history/period/" },
  );
  await page.clock.install({ time: new Date("2026-08-01T12:00:00.000Z") });
  let historyCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      if (!url.searchParams.get("filter_entity_id")?.includes("sensor.fridge_current")) return false;
      historyCalls += 1;
      if (historyCalls === 1) {
        await route.fulfill({ status: 503, body: "" });
        return true;
      }
      await route.fulfill({
        json: [[
          { entity_id: "sensor.fridge_current", state: "2", last_changed: "2026-07-31T00:00:00.000Z" },
        ]],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [{ circuit_id: "fridge", name: "Fridge", current_entities: ["sensor.fridge_current"] }],
    },
    {
      "sensor.fridge_current": { state: "2", attributes: { unit_of_measurement: "A" } },
    },
    {},
    {
      start: "2026-07-31T00:00:00.000Z",
      end: "2026-07-31T23:59:59.999Z",
      compare: false,
    },
  );

  await expect.poll(() => page.evaluate(() => Boolean(window.__dashboardCard._historicalAmpsRefreshTimer))).toBe(true);
  await page.clock.fastForward(5_000);
  await expect.poll(() => historyCalls).toBeGreaterThan(1);
  await expect(card.locator(".metric").filter({ hasText: "Average Amps (Jul 31)" })).toContainText("2 A");
});

test("completed day does not carry amps through unavailable history", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-01T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [[
          { entity_id: "sensor.fridge_current", state: "2", last_changed: "2026-07-31T00:00:00.000Z" },
          { state: "unavailable", last_changed: "2026-07-31T12:00:00.000Z" },
          { state: "4", last_changed: "2026-07-31T18:00:00.000Z" },
        ]],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [{ circuit_id: "fridge", name: "Fridge", current_entities: ["sensor.fridge_current"] }],
    },
    {
      "sensor.fridge_current": { state: "4", attributes: { unit_of_measurement: "A" } },
    },
  );
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-31T00:00:00.000Z",
        end: "2026-07-31T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  await expect(card.locator(".metric").filter({ hasText: "Average Amps (Jul 31)" })).toContainText("2.67 A");
});

test("completed day does not sum partial appliance amp history", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-01T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [[
          { entity_id: "sensor.fridge_current", state: "2", last_changed: "2026-07-31T00:00:00.000Z" },
        ]],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [
        { circuit_id: "fridge", name: "Fridge", current_entities: ["sensor.fridge_current"] },
        { circuit_id: "hvac", name: "HVAC", current_entities: ["sensor.hvac_current"] },
      ],
    },
    {
      "sensor.fridge_current": { state: "2", attributes: { unit_of_measurement: "A" } },
      "sensor.hvac_current": { state: "8", attributes: { unit_of_measurement: "A" } },
    },
  );
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-31T00:00:00.000Z",
        end: "2026-07-31T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  await expect(card.locator(".metric").filter({ hasText: "Average Amps (Jul 31)" })).toContainText("Unavailable");
});

test("completed day derives average amps from signed power and PF history", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-01T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [
          [{ entity_id: "sensor.mains_power", state: "-1000", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_voltage", state: "100", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_power_factor", state: "-0.5", last_changed: "2026-07-31T00:00:00.000Z" }],
        ],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        power_entities: ["sensor.mains_power"],
        voltage_entities: ["sensor.mains_voltage"],
        power_factor_entities: ["sensor.mains_power_factor"],
      },
    },
    {
      "sensor.mains_power": { state: "-1000", attributes: { unit_of_measurement: "W" } },
      "sensor.mains_voltage": { state: "100", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_power_factor": { state: "-0.5", attributes: {} },
    },
  );
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-31T00:00:00.000Z",
        end: "2026-07-31T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  await expect(card.locator(".metric").filter({ hasText: "Average Amps (Jul 31)" })).toContainText("20 A");
});

test("completed day derives amps when direct current history has no usable values", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-01T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [
          [{ entity_id: "sensor.mains_current", state: "unavailable", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_power", state: "1000", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_voltage", state: "100", last_changed: "2026-07-31T00:00:00.000Z" }],
          [{ entity_id: "sensor.mains_power_factor", state: "0.5", last_changed: "2026-07-31T00:00:00.000Z" }],
        ],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        current_entities: ["sensor.mains_current"],
        power_entities: ["sensor.mains_power"],
        voltage_entities: ["sensor.mains_voltage"],
        power_factor_entities: ["sensor.mains_power_factor"],
      },
    },
    {
      "sensor.mains_current": { state: "10", attributes: { unit_of_measurement: "A" } },
      "sensor.mains_power": { state: "1000", attributes: { unit_of_measurement: "W" } },
      "sensor.mains_voltage": { state: "100", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_power_factor": { state: "0.5", attributes: {} },
    },
  );
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-31T00:00:00.000Z",
        end: "2026-07-31T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  await expect(card.locator(".metric").filter({ hasText: "Average Amps (Jul 31)" })).toContainText("20 A");
});

test("home summary uses mains totals and derives power from amps, volts, and PF", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        current_entities: ["sensor.mains_current"],
        voltage_entities: ["sensor.mains_voltage"],
        power_factor_entities: ["sensor.mains_power_factor"],
        daily_energy_usage_entity: "sensor.mains_energy_today",
      },
      appliances: [
        {
          circuit_id: "fridge",
          name: "Fridge",
          power_entities: ["sensor.fridge_power"],
          energy_today_entity: "sensor.fridge_energy",
        },
      ],
    },
    {
      "sensor.mains_current": { state: "10", attributes: { unit_of_measurement: "A" } },
      "sensor.mains_voltage": { state: "120", attributes: { unit_of_measurement: "V" } },
      "sensor.mains_power_factor": { state: "0.9", attributes: {} },
      "sensor.mains_energy_today": { state: "4.2", attributes: { unit_of_measurement: "kWh" } },
      "sensor.fridge_power": { state: "500", attributes: { unit_of_measurement: "W" } },
      "sensor.fridge_energy": { state: "0.5", attributes: { unit_of_measurement: "kWh" } },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Power Now" }))
    .toContainText("1,080 W");
  await expect(card.locator(".metric").filter({ hasText: "Amps Now" }))
    .toContainText("10 A");
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 31)" }))
    .toContainText("4.2 kWh");
});

test("home summary totals circuit power, amps, and energy when mains are unavailable", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-31T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [
        {
          circuit_id: "fridge",
          name: "Fridge",
          power_entities: ["sensor.fridge_power"],
          current_entities: ["sensor.fridge_current"],
          energy_today_entity: "sensor.fridge_energy",
        },
        {
          circuit_id: "hvac",
          name: "HVAC",
          power_entities: ["sensor.hvac_power"],
          current_entities: ["sensor.hvac_current"],
          energy_today_entity: "sensor.hvac_energy",
        },
      ],
    },
    {
      "sensor.fridge_power": { state: "300", attributes: { unit_of_measurement: "W" } },
      "sensor.fridge_current": { state: "2", attributes: { unit_of_measurement: "A" } },
      "sensor.fridge_energy": { state: "1.1", attributes: { unit_of_measurement: "kWh" } },
      "sensor.hvac_power": { state: "900", attributes: { unit_of_measurement: "W" } },
      "sensor.hvac_current": { state: "8", attributes: { unit_of_measurement: "A" } },
      "sensor.hvac_energy": { state: "2.4", attributes: { unit_of_measurement: "kWh" } },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Power Now" }))
    .toContainText("1,200 W");
  await expect(card.locator(".metric").filter({ hasText: "Amps Now" }))
    .toContainText("10 A");
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 31)" }))
    .toContainText("3.5 kWh");
});

test("home summary rejects incomplete mains current history", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-13T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [[
          {
            entity_id: "sensor.mains_l1_current",
            state: "4",
            last_changed: "2026-07-12T00:00:00.000Z",
          },
        ]],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({ json: { status: "ok", items: [], whole_house: [] } });
    return true;
  });
  await openDashboardCards(page, [
    {
      tagName: "circuitsetup-energy-analyzer-context-graph",
      config: {
        title: "Mains total power and amps",
        entities: [
          { entity: "sensor.mains_l1_current", name: "Total Amps", series_id: "mains:current", axis: "left" },
          { entity: "sensor.mains_l2_current", name: "Total Amps", series_id: "mains:current", axis: "left" },
        ],
      },
    },
    {
      tagName: "circuitsetup-energy-analyzer-house-flow",
      config: {
        title: "Home energy summary",
        api_path: "circuitsetup_energy_analyzer/appliance_insights",
        primary_mains: {
          current_entities: ["sensor.mains_l1_current", "sensor.mains_l2_current"],
        },
      },
    },
  ], {
    "sensor.mains_l1_current": { state: "4", attributes: { unit_of_measurement: "A" } },
    "sensor.mains_l2_current": { state: "6", attributes: { unit_of_measurement: "A" } },
  });
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-12T00:00:00.000Z",
        end: "2026-07-12T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  const amps = page.locator("circuitsetup-energy-analyzer-house-flow")
    .locator(".metric")
    .filter({ hasText: "Average Amps (Jul 12)" });
  await expect(amps).toContainText("Unavailable");
  await expect(amps.locator("small")).toHaveCount(0);
});

test("home summary totals monitored appliances when mains today totals are unavailable", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-26T18:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        daily_energy_usage_entity: "sensor.mains_energy_today",
        cost_today_entity: "sensor.mains_cost_today",
      },
      appliances: [
        {
          circuit_id: "fridge",
          name: "Fridge",
          energy_today_entity: "sensor.fridge_energy",
          cost_today_entity: "sensor.fridge_cost",
        },
        {
          circuit_id: "hvac",
          name: "HVAC",
          energy_today_entity: "sensor.hvac_energy",
          cost_today_entity: "sensor.hvac_cost",
        },
      ],
    },
    {
      "sensor.mains_energy_today": { state: "unavailable", attributes: {} },
      "sensor.mains_cost_today": { state: "unavailable", attributes: {} },
      "sensor.fridge_energy": { state: "1.4", attributes: { unit_of_measurement: "kWh" } },
      "sensor.fridge_cost": { state: "0.28", attributes: {} },
      "sensor.hvac_energy": { state: "2.2", attributes: { unit_of_measurement: "kWh" } },
      "sensor.hvac_cost": { state: "0.5", attributes: {} },
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 26)" }))
    .toContainText("3.6 kWh");
  await expect(card.locator(".metric").filter({ hasText: "Cost (Jul 26)" }))
    .toContainText("$0.78");
  await page.evaluate(() => {
    window.__setDashboardState("sensor.hvac_energy", {
      state: "unavailable",
      attributes: { unit_of_measurement: "kWh" },
    });
    window.__dashboardCard.hass = window.__dashboardHass;
  });
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 26)" }))
    .toContainText("Unavailable");
  await expect(card.locator(".metric").filter({ hasText: "Cost (Jul 26)" }))
    .toContainText("$0.78");
});

test("home totals use retained completed days without Recorder history", async ({ page }) => {
  test.info().annotations.push(
    { type: "allow-browser-error", description: "503 http://127.0.0.1:4173/api/circuitsetup_energy_analyzer/appliance_insights" },
    { type: "allow-browser-error", description: "Failed to load resource: the server responded with a status of 503" },
    { type: "allow-browser-error", description: "appliance_insights?entry_id=entry-1: net::ERR_ABORTED" },
  );
  let insightCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    insightCalls += 1;
    if (insightCalls === 1) {
      await route.fulfill({ status: 503, body: "" });
      return true;
    }
    await route.fulfill({
      json: {
        status: "ok",
        items: [{
          entry_id: "entry-1",
          circuit_id: "current-only",
          display_name: "Current-only appliance",
          daily_totals: [
            { date: "2026-05-01", energy_kwh: 2, cost: 0.4 },
            { date: "2026-05-02", energy_kwh: 3, cost: 0.6 },
          ],
        }],
        whole_house: [{
          entry_id: "entry-1",
          circuit_id: "mains",
          daily_totals: [
            { date: "2026-05-01", energy_kwh: 8, cost: 1.6 },
            { date: "2026-05-02", energy_kwh: 10, cost: 2 },
          ],
        }],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: { circuit_id: "mains" },
      appliances: [{ circuit_id: "current-only", name: "Current-only appliance" }],
    },
    {},
    {},
    {
      start: "2026-05-01T00:00:00.000Z",
      end: "2026-05-02T23:59:59.999Z",
      compare: false,
    },
  );

  await expect.poll(() => insightCalls).toBe(2);
  await expect(card.locator(".metric").filter({ hasText: "Energy (May 1-2)" })).toContainText("18 kWh");
  await expect(card.locator(".metric").filter({ hasText: "Cost (May 1-2)" })).toContainText("$3.60");
  await expect(card.locator(".bar-row").filter({ hasText: "Current-only appliance" })).toContainText("5 kWh");
  expect(await page.evaluate(() => (
    window.__apiCalls.some(({ apiPath }) => apiPath.includes("history/period/2026-05"))
  ))).toBe(false);
});

test("completed home totals fall back to complete retained appliance totals", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-01T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({
      json: {
        status: "ok",
        items: [
          {
            entry_id: "entry-1",
            circuit_id: "fridge",
            daily_totals: [{ date: "2026-07-31", energy_kwh: 2, cost: 0.4 }],
          },
          {
            entry_id: "entry-1",
            circuit_id: "hvac",
            daily_totals: [{ date: "2026-07-31", energy_kwh: 3, cost: 0.6 }],
          },
        ],
        whole_house: [],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: { circuit_id: "mains" },
      appliances: [
        { circuit_id: "fridge", name: "Fridge" },
        { circuit_id: "hvac", name: "HVAC" },
      ],
    },
    {},
    {},
    {
      start: "2026-07-31T00:00:00.000Z",
      end: "2026-07-31T23:59:59.999Z",
      compare: false,
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 31)" }))
    .toContainText("5 kWh");
  await expect(card.locator(".metric").filter({ hasText: "Cost (Jul 31)" }))
    .toContainText("$1.00");
});

test("historical home totals retry after an API failure", async ({ page }) => {
  test.info().annotations.push(
    { type: "allow-browser-error", description: "503 http://127.0.0.1:4173/api/circuitsetup_energy_analyzer/appliance_insights" },
    { type: "allow-browser-error", description: "Failed to load resource: the server responded with a status of 503" },
    { type: "allow-browser-error", description: "appliance_insights: net::ERR_ABORTED" },
  );
  await page.clock.install({ time: new Date("2026-07-12T22:00:00.000Z") });
  let insightCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    insightCalls += 1;
    await route.fulfill({ status: 503, body: "" });
    return true;
  });
  await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: { circuit_id: "mains" },
    },
    {},
    {},
    {
      start: "2026-07-10T00:00:00.000Z",
      end: "2026-07-10T23:59:59.999Z",
      compare: false,
    },
  );

  await expect.poll(() => page.evaluate(() => (
    window.__dashboardCard._rangeTotalsReloadTimer
  ))).toBeGreaterThan(0);
  const callsBeforeRetry = insightCalls;
  await page.clock.fastForward(5_000);
  await expect.poll(() => insightCalls).toBeGreaterThan(callsBeforeRetry);
});

test("home totals retry when the first midnight payload is stale", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-12T23:59:00.000Z") });
  let afterMidnight = false;
  let rolloverCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    const completedDayReady = afterMidnight && rolloverCalls++ > 0;
    await route.fulfill({
      json: {
        status: "ok",
        items: [{
          entry_id: "entry-1",
          circuit_id: "fridge",
          daily_totals: [
            { date: "2026-07-11", energy_kwh: 1, cost: 0.2 },
            ...(completedDayReady
              ? [{ date: "2026-07-12", energy_kwh: 2, cost: 0.5 }]
              : []),
          ],
        }],
        whole_house: [{
          entry_id: "entry-1",
          circuit_id: "mains",
          daily_totals: [
            { date: "2026-07-11", energy_kwh: 10, cost: 2 },
            ...(completedDayReady
              ? [{ date: "2026-07-12", energy_kwh: 4, cost: 1 }]
              : []),
          ],
        }],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        circuit_id: "mains",
        daily_energy_usage_entity: "sensor.mains_energy_today",
        cost_today_entity: "sensor.mains_cost_today",
      },
      appliances: [{
        circuit_id: "fridge",
        name: "Fridge",
        energy_today_entity: "sensor.fridge_energy",
        cost_today_entity: "sensor.fridge_cost",
      }],
    },
    {
      "sensor.mains_energy_today": { state: "4", attributes: { unit_of_measurement: "kWh" } },
      "sensor.mains_cost_today": { state: "1", attributes: { unit_of_measurement: "USD" } },
      "sensor.fridge_energy": { state: "2", attributes: { unit_of_measurement: "kWh" } },
      "sensor.fridge_cost": { state: "0.5", attributes: { unit_of_measurement: "USD" } },
    },
  );
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-11T00:00:00.000Z",
        end: "2026-07-12T23:59:59.999Z",
        compare: false,
      },
    }));
  });
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 11-12)" })).toContainText("14 kWh");
  await expect(card.locator(".bar-row").filter({ hasText: "Fridge" })).toContainText("3 kWh");
  const insightCalls = await page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.endsWith("/appliance_insights?entry_id=entry-1")).length
  ));
  const requestKeyBeforeMidnight = await page.evaluate(() => (
    window.__dashboardCard._contributionLoadKey
  ));

  await page.clock.fastForward("02:00");
  afterMidnight = true;
  await page.evaluate(() => {
    window.__dashboardHass.states["sensor.mains_energy_today"].state = "0";
    window.__dashboardHass.states["sensor.mains_cost_today"].state = "0";
    window.__dashboardHass.states["sensor.fridge_energy"].state = "0";
    window.__dashboardHass.states["sensor.fridge_cost"].state = "0";
    window.__dashboardCard.hass = window.__dashboardHass;
  });

  await expect.poll(() => page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.endsWith("/appliance_insights?entry_id=entry-1")).length
  ))).toBe(insightCalls + 1);
  expect(await page.evaluate(() => window.__dashboardCard._contributionLoadKey))
    .not.toBe(requestKeyBeforeMidnight);
  await expect.poll(() => page.evaluate(() => Boolean(window.__dashboardCard._rangeTotalsReloadTimer))).toBe(true);
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 11-12)" })).toContainText("Unavailable");
  await page.clock.fastForward(30_000);
  await expect.poll(() => page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.endsWith("/appliance_insights?entry_id=entry-1")).length
  ))).toBe(insightCalls + 2);
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 11-12)" })).toContainText("14 kWh");
  await expect(card.locator(".metric").filter({ hasText: "Cost (Jul 11-12)" })).toContainText("$3.00");
  await expect(card.locator(".bar-row").filter({ hasText: "Fridge" })).toContainText("3 kWh");
});

test("newly mounted home totals retry stale rollover data", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-13T00:01:00.000Z") });
  let insightCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    insightCalls += 1;
    await route.fulfill({
      json: {
        status: "ok",
        items: [],
        whole_house: [{
          entry_id: "entry-1",
          circuit_id: "mains",
          daily_totals: [
            { date: "2026-07-10", energy_kwh: 3, cost: 0.75 },
            { date: "2026-07-11", energy_kwh: 10, cost: 2 },
            ...(insightCalls > 3
              ? [{ date: "2026-07-12", energy_kwh: 4, cost: 1 }]
              : []),
          ],
        }],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: { circuit_id: "mains" },
      appliances: [],
    },
    {},
    {},
    {
      start: "2026-07-11T00:00:00.000Z",
      end: "2026-07-12T23:59:59.999Z",
      compare: false,
    },
  );

  await expect.poll(() => page.evaluate(() => Boolean(window.__dashboardCard._rangeTotalsReloadTimer))).toBe(true);
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 11-12)" })).toContainText("Unavailable");
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-10T00:00:00.000Z",
        end: "2026-07-12T23:59:59.999Z",
        compare: false,
      },
    }));
  });
  for (const expectedCalls of [2, 3]) {
    await expect.poll(() => insightCalls).toBe(expectedCalls);
    // The request count advances before the card processes the response.
    await expect.poll(() => page.evaluate(() => (
      Boolean(window.__dashboardCard._rangeTotalsReloadTimer)
    ))).toBe(true);
    await page.clock.fastForward(30_000);
  }
  await expect.poll(() => insightCalls).toBe(4);
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 10-12)" })).toContainText("17 kWh");
});

test("home totals retry when a configured appliance is missing after rollover", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-13T00:01:00.000Z") });
  let insightCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    insightCalls += 1;
    await route.fulfill({
      json: {
        status: "ok",
        items: [
          {
            entry_id: "entry-1",
            circuit_id: "fridge",
            daily_totals: [{ date: "2026-07-12", energy_kwh: 2, cost: 0.4 }],
          },
          ...(insightCalls > 1 ? [{
            entry_id: "entry-1",
            circuit_id: "hvac",
            daily_totals: [{ date: "2026-07-12", energy_kwh: 3, cost: 0.6 }],
          }] : []),
        ],
        whole_house: [],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-house-flow",
    {
      title: "Home energy summary",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: { circuit_id: "mains" },
      appliances: [
        { circuit_id: "fridge", name: "Fridge" },
        { circuit_id: "hvac", name: "HVAC" },
      ],
    },
    {},
    {},
    {
      start: "2026-07-12T00:00:00.000Z",
      end: "2026-07-12T23:59:59.999Z",
      compare: false,
    },
  );

  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 12)" }))
    .toContainText("Unavailable");
  await expect.poll(() => page.evaluate(() => (
    Boolean(window.__dashboardCard._rangeTotalsReloadTimer)
  ))).toBe(true);
  await page.clock.fastForward(30_000);
  await expect.poll(() => insightCalls).toBe(2);
  await expect(card.locator(".metric").filter({ hasText: "Energy (Jul 12)" }))
    .toContainText("5 kWh");
});

test("appliance grid filters live state and loads Activity Summary history", async ({ page, isMobile }) => {
  await page.clock.install({ time: new Date("2026-07-12T22:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") === "attention") {
      await route.fulfill({ json: householdIssues(url.searchParams, [{
        entry_id: "entry-1", meter_label: "Home meter", appliance_key: "circuit:oven",
        circuit_id: "oven", display_name: "Oven", source_type: "direct_meter",
        reason: "Possible Imbalance", actions: [],
      }]) });
      return true;
    }
    if (!url.pathname.includes("/history/period")) return false;
    await route.fulfill({
      json: [[
        { entity_id: "sensor.fridge_activity", state: "Idle", last_changed: "2026-07-10T00:00:00.000Z" },
        { state: "Running", last_changed: "2026-07-10T04:00:00.000Z" },
        { state: "Idle", last_changed: "2026-07-10T05:00:00.000Z" },
        { state: "Running", last_changed: "2026-07-12T21:00:00.000Z" },
      ]],
    });
    return true;
  });
  const states = {
    "sensor.fridge_activity": {
      state: "Running",
      last_changed: "2026-07-12T21:00:00.000Z",
      attributes: { is_running: true },
    },
    "sensor.fridge_power": { state: "140", attributes: { unit_of_measurement: "W" } },
    "sensor.fridge_energy": { state: "1.4", attributes: { unit_of_measurement: "kWh" } },
    "sensor.fridge_cost": { state: "0.28", attributes: { unit_of_measurement: "USD" } },
    "sensor.fridge_health": { state: "Normal", attributes: {} },
    "sensor.oven_activity": { state: "Idle", attributes: { is_running: false } },
    "sensor.oven_power": { state: "0", attributes: { unit_of_measurement: "W" } },
    "sensor.oven_energy": { state: "3.1", attributes: { unit_of_measurement: "kWh" } },
    "sensor.oven_cost": { state: "0.7", attributes: { unit_of_measurement: "USD" } },
    "sensor.oven_health": {
      state: "Ready",
      attributes: { electrical_summary: "Possible Imbalance" },
    },
  };
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-appliance-grid",
    {
      title: "Appliances",
      columns: 2,
      appliances: ["fridge", "oven"].map((id) => ({
        circuit_id: id,
        name: id[0].toUpperCase() + id.slice(1),
        icon: id === "fridge" ? "mdi:fridge-outline" : "mdi:stove",
        area: id === "fridge" ? "Kitchen" : "Cooking",
        detail_path: `/circuitsetup-energy-analyzer-evidence?appliance_detail=1&circuit_id=${id}`,
        activity_entity: `sensor.${id}_activity`,
        power_entities: [`sensor.${id}_power`],
        energy_today_entity: `sensor.${id}_energy`,
        cost_today_entity: `sensor.${id}_cost`,
        health_entity: `sensor.${id}_health`,
      })),
      labels: { all: "All", running: "Running", run_timeline: "Run timeline" },
    },
    states,
  );

  await expect(card.locator(".appliance-grid")).toHaveAttribute("data-columns", "2");
  if (!isMobile) {
    const applianceTiles = await card.locator("[data-appliance-id]").evaluateAll((tiles) => (
      tiles.map((tile) => tile.getBoundingClientRect().toJSON())
    ));
    expect(applianceTiles[1].top).toBe(applianceTiles[0].top);
  }

  const search = card.locator("[data-appliance-search]");
  await search.focus();
  await page.evaluate(() => {
    window.__setDashboardState("sensor.fridge_power", {
      state: "150",
      attributes: { unit_of_measurement: "W" },
    });
  });
  await expect(search).toBeFocused();
  await search.press("Tab");
  await expect(card.locator('[data-appliance-id="fridge"]')).toContainText("150 W");

  await search.pressSequentially("fridge");
  await expect(search).toHaveValue("fridge");
  await expect(search).toBeFocused();
  await expect(card.locator("[data-appliance-id]:visible")).toHaveCount(1);
  await page.evaluate(() => {
    window.__setDashboardState("sensor.fridge_power", {
      state: "150",
      attributes: { unit_of_measurement: "W" },
    });
  });
  await expect(search).toHaveValue("fridge");
  await expect(search).toBeFocused();
  await search.press("Tab");
  await expect(card.locator("[data-appliance-id]:visible")).toHaveCount(1);
  await expect(card.locator('[data-appliance-id="fridge"]')).toContainText("$0.28");
  await search.fill("");
  await search.press("Tab");
  await expect(card.getByRole("tab", { name: "Highest energy" })).toHaveCount(0);
  await expect(card.getByRole("tab", { name: "Highest cost" })).toHaveCount(0);
  await card.getByRole("tab", { name: "Needs attention", exact: true }).click();
  await expect(card.locator("[data-appliance-id]")).toHaveCount(1);
  await expect(card.locator('[data-appliance-id="oven"]')).toContainText(
    "Possible Imbalance",
  );
  await card.getByRole("tab", { name: "Running", exact: true }).click();
  await expect(card.locator("[data-appliance-id]")).toHaveCount(1);
  const timeline = card.locator("[data-timeline-selection]");
  await timeline.focus();
  await page.evaluate(() => {
    window.__setDashboardState("sensor.oven_power", {
      state: "25",
      attributes: { unit_of_measurement: "W" },
    });
  });
  await expect(timeline).toBeFocused();
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-10T00:00:00.000Z",
        end: "2026-07-12T23:59:59.999Z",
        compare: false,
      },
    }));
  });
  await timeline.selectOption("fridge");
  await expect.poll(() => page.evaluate(() => (
    window.__apiCalls.some(({ apiPath }) => (
      apiPath.includes("2026-07-10T00:00:00.000Z")
      && apiPath.includes("end_time=2026-07-12T23%3A59%3A59.999Z")
      && apiPath.includes("sensor.fridge_activity")
    ))
  ))).toBe(true);
  await expect(card.locator("[data-running-band]")).toHaveCount(2);
  const finalBandWidth = await card.locator("[data-running-band]").nth(1).evaluate(
    (band) => Number.parseFloat(band.style.width),
  );
  expect(finalBandWidth).toBeCloseTo(100 / 72, 2);
  await expect(card.locator("[data-timeline-tick]")).toHaveCount(5);
  await expect(card.locator("[data-timeline-tick]").first()).toHaveText("Jul 10");
  await expect(card.locator("[data-timeline-tick]").last()).toHaveText("Jul 12");
  await expect(card.locator(".timeline > h3 + .controls")).toBeVisible();
  const timelineHistory = card.locator("[data-chart-history]");
  await expect(timelineHistory).toBeVisible();
  expect(await timelineHistory.evaluate((link) => {
    const url = new URL(link.href);
    return {
      entities: url.searchParams.get("entity_id"),
      start: url.searchParams.get("start_date"),
      end: url.searchParams.get("end_date"),
    };
  })).toEqual({
    entities: "sensor.fridge_activity",
    start: "2026-07-10T00:00:00.000Z",
    end: "2026-07-12T23:59:59.999Z",
  });
  await expect(card.locator('[data-appliance-id="fridge"] .appliance-heading ha-icon')).toHaveAttribute("icon", "mdi:fridge-outline");
  const timelineHistoryCalls = await page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.includes("sensor.fridge_activity")).length
  ));
  await page.evaluate(() => {
    window.__setDashboardState("sensor.fridge_activity", {
      state: "Idle",
      last_changed: "2026-07-12T22:00:00.000Z",
      attributes: { is_running: false },
    });
  });
  await expect.poll(() => page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.includes("sensor.fridge_activity")).length
  ))).toBeGreaterThan(timelineHistoryCalls);
  await card.locator('[data-appliance-id="fridge"]').click();
  await expect(page).toHaveURL(/appliance_detail=1&circuit_id=fridge/);
});

test("historical appliance grid uses selected-date totals without live status", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-12T22:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [[
          { entity_id: "sensor.fridge_activity", state: "Idle", last_changed: "2026-07-10T00:00:00.000Z" },
          { state: "Running", last_changed: "2026-07-10T04:00:00.000Z" },
          { state: "Idle", last_changed: "2026-07-10T05:00:00.000Z" },
        ]],
      });
      return true;
    }
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({
      json: {
        status: "ok",
        items: [{
          entry_id: "entry-1",
          circuit_id: "fridge",
          daily_totals: [{ date: "2026-07-10", energy_kwh: 2.5, cost: 0.75 }],
        }],
        whole_house: [],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-appliance-grid",
    {
      title: "Appliances",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [{
        circuit_id: "fridge",
        name: "Fridge",
        activity_entity: "sensor.fridge_activity",
        power_entities: ["sensor.fridge_power"],
        energy_today_entity: "sensor.fridge_energy",
        cost_today_entity: "sensor.fridge_cost",
        health_entity: "sensor.fridge_health",
      }],
    },
    {
      "sensor.fridge_activity": {
        state: "Running",
        last_changed: "2026-07-12T21:00:00.000Z",
        attributes: {},
      },
      "sensor.fridge_power": { state: "150", attributes: { unit_of_measurement: "W" } },
      "sensor.fridge_energy": { state: "9.9", attributes: { unit_of_measurement: "kWh" } },
      "sensor.fridge_cost": { state: "4.2", attributes: {} },
      "sensor.fridge_health": {
        state: "Ready",
        attributes: { electrical_summary: "Possible Imbalance" },
      },
    },
    {},
    {
      start: "2026-07-10T00:00:00.000Z",
      end: "2026-07-10T23:59:59.999Z",
      compare: false,
    },
  );

  await expect(card.getByRole("tab", { name: "Running", exact: true })).toHaveCount(0);
  await expect(card.getByRole("tab", { name: "Needs attention", exact: true })).toHaveCount(0);
  await expect(card.locator("[data-timeline-selection]")).not.toContainText("Currently running");
  await expect(card.locator("[data-timeline-selection]")).toHaveValue("all");
  const tile = card.locator('[data-appliance-id="fridge"]');
  await expect(tile).toContainText("Energy Jul 10: 2.5 kWh · $0.75");
  await expect(tile).not.toContainText("150 W");
  await expect(tile).toContainText("Health: Possible Imbalance");
});

test("appliance grid shows learning days only for a single-day range", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-24T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-appliance-grid",
    {
      title: "Appliances",
      appliances: [{
        circuit_id: "fridge",
        name: "Fridge",
        activity_entity: "sensor.fridge_activity",
        power_entities: ["sensor.fridge_power"],
        energy_today_entity: "sensor.fridge_energy",
        cost_today_entity: "sensor.fridge_cost",
        health_entity: "sensor.fridge_health",
      }],
    },
    {
      "sensor.fridge_activity": { state: "Idle", attributes: {} },
      "sensor.fridge_power": { state: "0", attributes: { unit_of_measurement: "W" } },
      "sensor.fridge_energy": { state: "1.4", attributes: { unit_of_measurement: "kWh" } },
      "sensor.fridge_cost": { state: "0.28", attributes: { unit_of_measurement: "USD" } },
      "sensor.fridge_health": {
        state: "Learning",
        attributes: {
          learning_days_complete: 3,
          learning_days_required: 7,
        },
      },
    },
  );

  const tile = card.locator('[data-appliance-id="fridge"]');
  await expect(tile).toContainText("Health: Learning · 4 of 7 days left");
  await page.evaluate(() => {
    window.__setDashboardState("sensor.fridge_health", {
      state: "Learning",
      attributes: {
        learning_days_complete: 0,
        learning_days_required: 0,
      },
    });
  });
  await expect(tile).toContainText("Health: Learning");
  await expect(tile).not.toContainText("days left");
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-23T00:00:00.000Z",
        end: "2026-07-24T23:59:59.999Z",
        compare: false,
      },
    }));
  });
  await expect(tile).not.toContainText("4 of 7 days left");
  await expect(tile).not.toContainText("Health:");
});

test("historical appliance totals retry after a transient API failure", async ({ page }) => {
  test.info().annotations.push(
    { type: "allow-browser-error", description: "503 http://127.0.0.1:4173/api/circuitsetup_energy_analyzer/appliance_insights" },
    { type: "allow-browser-error", description: "Failed to load resource: the server responded with a status of 503" },
    { type: "allow-browser-error", description: "appliance_insights?entry_id=entry-1: net::ERR_ABORTED" },
  );
  await page.clock.install({ time: new Date("2026-07-12T22:00:00.000Z") });
  let insightCalls = 0;
  let allowSuccess = false;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    insightCalls += 1;
    if (!allowSuccess) {
      await route.fulfill({ status: 503, body: "" });
      return true;
    }
    await route.fulfill({
      json: {
        status: "ok",
        items: [{
          entry_id: "entry-1",
          circuit_id: "fridge",
          daily_totals: [{ date: "2026-07-10", energy_kwh: 2.5, cost: 0.75 }],
        }],
        whole_house: [],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-appliance-grid",
    {
      title: "Appliances",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [{ circuit_id: "fridge", name: "Fridge" }],
    },
    {},
    {},
    {
      start: "2026-07-10T00:00:00.000Z",
      end: "2026-07-10T23:59:59.999Z",
      compare: false,
    },
  );

  await expect.poll(() => insightCalls).toBeGreaterThan(0);
  await expect.poll(() => page.evaluate(() => (
    window.__dashboardCard._applianceRangeReloadTimer
  ))).toBeGreaterThan(0);
  const callsBeforeRetry = insightCalls;
  allowSuccess = true;
  await page.clock.fastForward(5_000);
  await expect.poll(() => insightCalls).toBeGreaterThan(callsBeforeRetry);
  await expect(card.locator('[data-appliance-id="fridge"]'))
    .toContainText("Energy Jul 10: 2.5 kWh · $0.75");
});

test("current-inclusive appliance totals update without reloading retained history", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-12T22:00:00.000Z") });
  let insightCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    insightCalls += 1;
    await route.fulfill({
      json: {
        status: "ok",
        items: [{
          entry_id: "entry-1",
          circuit_id: "fridge",
          daily_totals: [
            { date: "2026-07-10", energy_kwh: 1, cost: 0.1 },
            { date: "2026-07-11", energy_kwh: 2, cost: 0.2 },
          ],
        }],
        whole_house: [],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-appliance-grid",
    {
      title: "Appliances",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [{
        circuit_id: "fridge",
        name: "Fridge",
        energy_today_entity: "sensor.fridge_energy",
        cost_today_entity: "sensor.fridge_cost",
      }],
    },
    {
      "sensor.fridge_energy": { state: "3", attributes: { unit_of_measurement: "kWh" } },
      "sensor.fridge_cost": { state: "0.3", attributes: {} },
    },
    {},
    {
      start: "2026-07-10T00:00:00.000Z",
      end: "2026-07-12T23:59:59.999Z",
      compare: false,
    },
  );
  const tile = card.locator('[data-appliance-id="fridge"]');
  await expect(tile).toContainText("Energy Jul 10-12: 6 kWh · $0.60");

  await page.evaluate(() => {
    window.__dashboardHass.states["sensor.fridge_energy"] = {
      state: "4",
      attributes: { unit_of_measurement: "kWh" },
    };
    window.__dashboardHass.states["sensor.fridge_cost"] = {
      state: "0.4",
      attributes: {},
    };
    window.__dashboardCard.hass = window.__dashboardHass;
  });

  await expect(tile).toContainText("Energy Jul 10-12: 7 kWh · $0.70");
  expect(insightCalls).toBe(1);
});

test("appliance grid switches today's selection to historical layout after midnight", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-12T23:59:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-appliance-grid",
    {
      title: "Appliances",
      appliances: [{
        circuit_id: "fridge",
        name: "Fridge",
        activity_entity: "sensor.fridge_activity",
        energy_today_entity: "sensor.fridge_energy",
      }],
    },
    {
      "sensor.fridge_activity": {
        state: "Running",
        attributes: { is_running: true },
      },
      "sensor.fridge_energy": {
        state: "3",
        attributes: { unit_of_measurement: "kWh" },
      },
    },
  );
  await expect(card.getByRole("tab", { name: "Running", exact: true })).toHaveCount(1);
  await expect(card.locator('[data-appliance-id="fridge"]')).toContainText("Energy today");

  await page.clock.fastForward(2 * 60_000);
  await page.evaluate(() => {
    window.__dashboardCard.hass = window.__dashboardHass;
  });

  await expect(card.getByRole("tab", { name: "Running", exact: true })).toHaveCount(0);
  await expect(card.locator('[data-appliance-id="fridge"]')).toContainText("Energy Jul 12");
  await expect(card.locator('[data-appliance-id="fridge"]')).not.toContainText("Energy today");
});

test("appliance totals retry when the first post-midnight payload is stale", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-12T23:59:00.000Z") });
  let insightCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    insightCalls += 1;
    await route.fulfill({
      json: {
        status: "ok",
        items: [{
          circuit_id: "fridge",
          daily_totals: insightCalls > 1
            ? [{ date: "2026-07-12", energy_kwh: 2.5, cost: 0.75 }]
            : [],
        }],
        whole_house: [],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-appliance-grid",
    {
      title: "Appliances",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [{
        circuit_id: "fridge",
        name: "Fridge",
        energy_today_entity: "sensor.fridge_energy",
      }],
    },
    {
      "sensor.fridge_energy": {
        state: "2.5",
        attributes: { unit_of_measurement: "kWh" },
      },
    },
    { time_zone: "UTC" },
  );

  await page.clock.fastForward(2 * 60_000);
  await page.evaluate(() => {
    window.__dashboardHass.states["sensor.fridge_energy"].state = "0";
    window.__dashboardCard.hass = window.__dashboardHass;
  });

  await expect.poll(() => insightCalls).toBe(1);
  await expect.poll(() => page.evaluate(() => (
    window.__dashboardCard._applianceRangeReloadTimer
  ))).toBeGreaterThan(0);
  await page.clock.fastForward(30_000);
  await expect.poll(() => insightCalls).toBe(2);
  await expect(card.locator('[data-appliance-id="fridge"]'))
    .toContainText("Energy Jul 12: 2.5 kWh · $0.75");
});

test("activity timeline caps long selections to the latest 31 days", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    await route.fulfill({
      json: [[
        { entity_id: "sensor.fridge_activity", state: "Running", last_changed: "2026-05-31T00:00:00.000Z" },
        { state: "Idle", last_changed: "2026-06-01T00:00:00.000Z" },
      ]],
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-appliance-grid",
    {
      title: "Appliances",
      appliances: [{
        circuit_id: "fridge",
        name: "Fridge",
        activity_entity: "sensor.fridge_activity",
      }],
    },
    {
      "sensor.fridge_activity": { state: "Running", attributes: {} },
    },
  );

  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-01-01T00:00:00.000Z",
        end: "2026-06-30T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  await expect.poll(() => page.evaluate(() => (
    window.__apiCalls.map(({ apiPath }) => apiPath)
      .find((apiPath) => apiPath.includes("end_time=2026-06-30")) || ""
  ))).toContain("history/period/2026-05-31T00:00:00.000Z");
  await expect(card.locator("[data-timeline-tick]").first()).toHaveText("May 31");
  await expect(card.locator("[data-timeline-tick]").last()).toHaveText("Jun 30");
});

test("energy and cost card follows the dashboard range and preserves cost source", async ({ page }) => {
  const dailyTotals = Array.from({ length: 10 }, (_, index) => ({
    date: `2026-07-${String(index + 1).padStart(2, "0")}`,
    energy_kwh: index + 1,
    cost: index === 9 ? null : (index + 1) * 0.2,
    cost_source: index < 5 ? "recorded" : index === 9 ? "unavailable" : "estimated",
  }));
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({
      json: {
        status: "ok",
        items: [{
          entry_id: "entry-1",
          circuit_id: "fridge",
          appliance_key: "circuit:fridge",
          display_name: "Fridge",
          daily_totals: dailyTotals.slice(-2),
        }],
        whole_house: [{
          entry_id: "entry-1",
          circuit_id: "mains",
          display_name: "Whole home",
          daily_totals: dailyTotals,
        }],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-energy-cost",
    {
      title: "Energy and costs",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: { circuit_id: "mains" },
      labels: {
        seven_days: "7 days",
        thirty_days: "30 days",
        whole_house: "Whole house",
        energy_cost_history: "Energy and cost history",
        unavailable: "Unavailable",
      },
    },
    {},
  );

  await expect(card).toBeHidden();
  await expect(card).not.toContainText("Energy and costs");
  await expect(card).not.toContainText("Today versus normal");
  await expect(card.locator(".metric")).toHaveCount(0);
  await page.evaluate(() => {
    window.__dashboardHass.config.time_zone = "Pacific/Auckland";
    window.__dashboardCard.hass = window.__dashboardHass;
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-03T12:00:00.000Z",
        end: "2026-07-10T11:59:59.999Z",
        compare: false,
      },
    }));
  });
  await expect(card).toBeVisible();
  await expect(card).toContainText("Energy and costs");
  await expect(card).toContainText("Energy and cost history");
  await expect(card.locator("svg.chart").first()).toBeVisible();
  const completedHistoryLink = card.locator("[data-chart-history]");
  await expect(completedHistoryLink).toBeVisible();
  expect(await completedHistoryLink.evaluate((link) => {
    const url = new URL(link.href);
    return {
      entities: url.searchParams.get("entity_id"),
      start: url.searchParams.get("start_date"),
      end: url.searchParams.get("end_date"),
    };
  })).toEqual({
    entities: null,
    start: "2026-07-03T12:00:00.000Z",
    end: "2026-07-10T11:59:59.999Z",
  });
  await expect(card.locator("[data-energy-bar]")).toHaveCount(7);
  await expect(card.locator("[data-history-days]")).toHaveCount(0);
  await expect(card.locator(".contribution")).toHaveCount(0);
  await card.locator('[data-cost-source="recorded"]').first().focus();
  await expect(card.locator(".chart-frame").first().locator("[data-chart-tooltip]")).toHaveAttribute("aria-hidden", "false");
  await expect(card.locator(".chart-frame").first().locator("[data-chart-tooltip]")).toContainText("$0.80");
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-06-30T12:00:00.000Z",
        end: "2026-07-10T11:59:59.999Z",
        compare: false,
      },
    }));
  });
  await expect(card.locator("[data-energy-bar]")).toHaveCount(10);
  await expect(card.locator('[data-cost-source="recorded"]')).toHaveCount(5);
  await expect(card.locator('[data-cost-source="estimated"]')).toHaveCount(4);
  await expect(card).toContainText("Unavailable");
  await expect(card).not.toContainText("Water flow context");
  await toHaveNoViolations(page);
});

test("water context graph combines paired appliance watts with one flow series", async ({ page }) => {
  const historyRequests = [];
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    historyRequests.push(url.searchParams.get("filter_entity_id"));
    const hoursAgo = (hours) => new Date(Date.now() - hours * 60 * 60 * 1000).toISOString();
    await route.fulfill({
      json: [
        [
          { entity_id: "sensor.washer_power", state: "0", last_changed: hoursAgo(24) },
          { state: "900", last_changed: hoursAgo(2) },
          { state: "0", last_changed: hoursAgo(0) },
        ],
        [
          { entity_id: "sensor.dishwasher_power", state: "0", last_changed: hoursAgo(24) },
          { state: "1200", last_changed: hoursAgo(4) },
          { state: "0", last_changed: hoursAgo(0) },
        ],
        [
          { entity_id: "sensor.laundry_flow", state: "0", last_changed: hoursAgo(24) },
          { state: "2.3", last_changed: hoursAgo(3) },
          { state: "0", last_changed: hoursAgo(0) },
        ],
      ],
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "Water flow context",
      y_axis_label: "W",
      water_contexts: [
        {
          name: "Washer",
          correlation_entity: "sensor.washer_water_context",
          power_entities: ["sensor.washer_power"],
        },
        {
          name: "Dishwasher",
          correlation_entity: "sensor.dishwasher_water_context",
          power_entities: ["sensor.dishwasher_power"],
        },
      ],
    },
    {
      "sensor.washer_water_context": {
        state: "correlated",
        attributes: { flow_sensor_entities: ["sensor.laundry_flow"] },
      },
      "sensor.dishwasher_water_context": {
        state: "correlated",
        attributes: { flow_sensor_entities: ["sensor.laundry_flow"] },
      },
      "sensor.washer_power": {
        state: "0",
        attributes: { friendly_name: "Washer power", unit_of_measurement: "W" },
      },
      "sensor.dishwasher_power": {
        state: "0",
        attributes: { friendly_name: "Dishwasher power", unit_of_measurement: "W" },
      },
      "sensor.laundry_flow": {
        state: "0",
        attributes: { friendly_name: "Laundry flow meter", unit_of_measurement: "gal/min" },
      },
    },
  );

  await expect(card.locator("[data-context-hours]")).toHaveCount(0);
  await expect(card.locator("svg.chart")).toHaveAttribute("data-chart-right-axis", "gal/min");
  await expect(card.locator(".legend")).toContainText("Washer power");
  await expect(card.locator(".legend")).toContainText("Dishwasher power");
  await expect(card.locator(".legend-item").filter({ hasText: "Laundry flow meter" })).toHaveCount(1);
  const waterRequest = historyRequests.find((request) => request.includes("sensor.washer_power"));
  expect(waterRequest.split(",")).toEqual([
    "sensor.washer_power",
    "sensor.dishwasher_power",
    "sensor.laundry_flow",
  ]);
  await toHaveNoViolations(page);
  await page.evaluate(() => {
    window.__setDashboardState("sensor.washer_water_context", {
      state: "not_correlated",
      attributes: {},
    });
    window.__setDashboardState("sensor.dishwasher_water_context", {
      state: "not_correlated",
      attributes: {},
    });
  });
  await expect(card).toBeHidden();
});

test("energy and cost history includes live monitored totals for today", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-26T18:00:00.000Z") });
  let insightCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    insightCalls += 1;
    const completed = {
      date: "2026-07-26",
      energy_kwh: 3.6,
      cost: 0.78,
      cost_source: "recorded",
    };
    await route.fulfill({
      json: {
        status: "ok",
        items: insightCalls > 1 ? [
          {
            entry_id: "entry-1",
            circuit_id: "fridge",
            display_name: "Fridge",
            daily_totals: insightCalls > 2 ? [completed] : [],
          },
          {
            entry_id: "entry-1",
            circuit_id: "hvac",
            display_name: "HVAC",
            daily_totals: [completed],
          },
        ] : [],
        whole_house: insightCalls > 1 ? [{
          entry_id: "entry-1",
          circuit_id: "mains",
          daily_totals: [completed],
        }] : [],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-energy-cost",
    {
      title: "Energy and costs",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      primary_mains: {
        circuit_id: "mains",
        daily_energy_usage_entity: "sensor.mains_energy_today",
        cost_today_entity: "sensor.mains_cost_today",
      },
      appliances: [
        {
          circuit_id: "fridge",
          energy_today_entity: "sensor.fridge_energy",
          cost_today_entity: "sensor.fridge_cost",
        },
        {
          circuit_id: "hvac",
          energy_today_entity: "sensor.hvac_energy",
          cost_today_entity: "sensor.hvac_cost",
        },
      ],
      labels: {
        no_history: "No running history is available for this period.",
      },
    },
    {
      "sensor.mains_energy_today": { state: "unavailable", attributes: {} },
      "sensor.mains_cost_today": { state: "unavailable", attributes: {} },
      "sensor.fridge_energy": { state: "1.4", attributes: { unit_of_measurement: "kWh" } },
      "sensor.fridge_cost": { state: "0.28", attributes: {} },
      "sensor.hvac_energy": { state: "2.2", attributes: { unit_of_measurement: "kWh" } },
      "sensor.hvac_cost": { state: "0.5", attributes: {} },
    },
    { time_zone: "UTC" },
    {
      start: "2026-07-25T00:00:00.000Z",
      end: "2026-07-26T23:59:59.999Z",
      compare: false,
    },
  );

  await expect(card).toContainText("Energy and cost history");
  await expect(card).not.toContainText("No running history");
  await expect(card.locator("[data-energy-bar]")).toHaveCount(1);
  await expect(card.locator('[data-cost-source="current"]')).toHaveCount(1);
  await page.evaluate(() => {
    window.__setDashboardState("sensor.mains_cost_today", { state: "1.23", attributes: {} });
    window.__setDashboardState("sensor.hvac_energy", {
      state: "unavailable",
      attributes: { unit_of_measurement: "kWh" },
    });
    window.__dashboardCard.hass = window.__dashboardHass;
  });
  await expect(card.locator("[data-energy-bar]")).toHaveCount(0);
  await expect(card.locator('[data-cost-source="current"]')).toHaveCount(1);
  await page.clock.fastForward("06:01:00");
  await page.evaluate(() => {
    window.__setDashboardState("sensor.mains_energy_today", {
      state: "0.2",
      attributes: { unit_of_measurement: "kWh" },
    });
    window.__setDashboardState("sensor.mains_cost_today", { state: "0.04", attributes: {} });
    window.__dashboardCard.hass = window.__dashboardHass;
  });
  await expect.poll(() => insightCalls).toBe(2);
  await expect.poll(() => page.evaluate(() => (
    Boolean(window.__dashboardCard._insightsReloadTimer)
  ))).toBe(true);
  await page.clock.fastForward(30_000);
  await expect.poll(() => insightCalls).toBe(3);
  await expect(card.locator("[data-energy-bar]")).toHaveCount(1);
  await expect(card.locator('[data-cost-source="recorded"]')).toHaveCount(1);
  await expect(card.locator('[data-cost-source="current"]')).toHaveCount(0);
});

test("no-mains energy history retries the selected appliance after midnight", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-27T00:01:00.000Z") });
  let insightCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    insightCalls += 1;
    const completed = {
      date: "2026-07-26",
      energy_kwh: 2.4,
      cost: 0.48,
      cost_source: "recorded",
    };
    await route.fulfill({
      json: {
        status: "ok",
        items: [
          {
            entry_id: "other-entry",
            circuit_id: "other",
            display_name: "Other entry",
            daily_totals: [completed],
          },
          {
            entry_id: "entry-1",
            circuit_id: "fridge",
            display_name: "Fridge",
            daily_totals: insightCalls > 1 ? [completed] : [],
          },
          {
            entry_id: "entry-1",
            circuit_id: "hvac",
            display_name: "HVAC",
            daily_totals: [completed],
          },
        ],
        whole_house: [],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-energy-cost",
    {
      title: "Energy and costs",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [],
    },
    {},
    { time_zone: "UTC" },
    {
      start: "2026-07-25T00:00:00.000Z",
      end: "2026-07-26T23:59:59.999Z",
      compare: false,
    },
  );

  await expect(card.locator("[data-energy-selection]")).toHaveValue("fridge");
  await expect.poll(() => page.evaluate(() => (
    Boolean(window.__dashboardCard._insightsReloadTimer)
  ))).toBe(true);
  await page.clock.fastForward(30_000);
  await expect.poll(() => insightCalls).toBe(2);
  await expect(card.locator("[data-energy-bar]")).toHaveCount(1);
});

test("no-mains energy history waits for an appliance selection", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    await route.fulfill({
      json: { status: "ok", items: [], whole_house: [] },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-energy-cost",
    {
      title: "Energy and costs",
      entry_id: "entry-1",
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      appliances: [{
        circuit_id: "fridge",
        energy_today_entity: "sensor.fridge_energy",
        cost_today_entity: "sensor.fridge_cost",
      }],
    },
    {
      "sensor.fridge_energy": { state: "1.4", attributes: {} },
      "sensor.fridge_cost": { state: "0.28", attributes: {} },
    },
  );

  await expect(card.locator("[data-energy-selection] option")).toHaveCount(0);
  await expect(card.locator("[data-energy-bar]")).toHaveCount(0);
  await expect(card.locator('[data-cost-source="current"]')).toHaveCount(0);
});

test("re-entering the dashboard defaults its date range to today", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-02T12:00:00.000Z") });
  await mockPanelApi(page);
  const historicalRange = {
    start: "2026-07-30T00:00:00.000Z",
    end: "2026-07-31T23:59:59.999Z",
    compare: true,
  };
  await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
    { time_zone: "UTC" },
    historicalRange,
  );

  await page.evaluate(() => {
    window.__dashboardCard.remove();
    const card = document.createElement("circuitsetup-energy-analyzer-date-range");
    card.panel = window.__panel._panel;
    card.setConfig({});
    card.hass = window.__dashboardHass;
    document.body.append(card);
    window.__dashboardCard = card;
  });

  const reentered = page.locator("circuitsetup-energy-analyzer-date-range");
  const todayRange = {
    start: "2026-08-02T00:00:00.000Z",
    end: "2026-08-02T23:59:59.999Z",
    compare: false,
  };
  await expect.poll(() => reentered.locator("ha-date-range-picker").evaluate((picker) => ({
    start: picker.startDate.toISOString(),
    end: picker.endDate.toISOString(),
    compare: false,
  }))).toEqual(todayRange);
  await expect.poll(() => page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"))
  ))).toEqual(todayRange);
});

test("Now resets the dashboard date range shared with graph history requests", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-24T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    await route.fulfill({
      json: [[
        {
          entity_id: "sensor.fridge_power",
          state: "120",
          last_changed: "2026-07-09T23:00:00.000Z",
        },
        { state: "160", last_changed: "2026-07-12T23:00:00.000Z" },
      ]],
    });
    return true;
  });
  await openDashboardCards(page, [
    {
      tagName: "circuitsetup-energy-analyzer-date-range",
      config: { labels: { compare: "Compare", download_data: "Download data" } },
    },
    {
      tagName: "circuitsetup-energy-analyzer-context-graph",
      config: {
        title: "All appliance power",
        entities: [{
          entity: "sensor.fridge_power",
          name: "Fridge",
          series_id: "circuit:fridge",
          axis: "left",
        }],
      },
    },
  ], {
    "sensor.fridge_power": {
      state: "160",
      attributes: { unit_of_measurement: "W" },
    },
  });
  await page.evaluate(() => {
    window.__wsCalls = [];
    window.__dashboardCards[1]._hass.callWS = async (request) => {
      window.__wsCalls.push(request);
      return {
        "sensor.fridge_power": [
          { start: Date.parse("2026-07-10T00:00:00.000Z"), mean: 140 },
          { start: Date.parse("2026-07-12T23:00:00.000Z"), mean: 160 },
        ],
      };
    };
  });
  const selector = page.locator("circuitsetup-energy-analyzer-date-range");
  await selector.locator("ha-date-range-picker").evaluate((picker) => {
    picker.dispatchEvent(new CustomEvent("value-changed", {
      bubbles: true,
      composed: true,
      detail: {
        value: {
          startDate: new Date("2026-07-10T00:00:00.000Z"),
          endDate: new Date("2026-07-12T23:59:59.999Z"),
        },
      },
    }));
  });

  await expect.poll(() => page.evaluate(() => window.__wsCalls.length)).toBe(1);
  expect(await page.evaluate(() => window.__wsCalls[0])).toEqual({
    type: "recorder/statistics_during_period",
    start_time: "2026-07-10T00:00:00.000Z",
    end_time: "2026-07-12T23:59:59.999Z",
    statistic_ids: ["sensor.fridge_power"],
    period: "hour",
    types: ["mean"],
  });
  await expect(page.locator(`[data-chart-time="${Date.parse("2026-07-10T00:00:00.000Z")}"]`)).toHaveCount(1);
  await expect(page.locator(`[data-chart-time="${Date.parse("2026-07-09T23:00:00.000Z")}"]`)).toHaveCount(0);
  await expect(selector).toContainText("Jul 10–Jul 12");
  await selector.locator("[data-range-previous]").click();
  await expect.poll(() => page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range")).start
  ))).toBe("2026-07-07T00:00:00.000Z");
  await selector.locator("[data-range-next]").click();
  await expect.poll(() => page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range")).start
  ))).toBe("2026-07-10T00:00:00.000Z");
  await selector.locator("[data-range-now]").dispatchEvent("click");
  const nowRange = await page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"))
  ));
  expect(nowRange).toEqual({
    start: "2026-07-24T00:00:00.000Z",
    end: "2026-07-24T23:59:59.999Z",
    compare: false,
  });
  await expect.poll(() => page.evaluate(() => (
    localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range-preset")
  ))).toBe("today");
});

test("dashboard graph combines dual-phase appliance power into one series", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-24T03:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    const tail = decodeURIComponent(url.pathname).includes("2026-07-24T01:59:59.000Z");
    await route.fulfill({
      json: tail ? [
        [
          {
            entity_id: "sensor.dryer_l1_power",
            state: "0.5",
            last_changed: "2026-07-24T02:00:00.000Z",
          },
          { state: "0.6", last_changed: "2026-07-24T02:30:00.000Z" },
        ],
        [{
          entity_id: "sensor.dryer_l2_power",
          state: "800",
          last_changed: "2026-07-24T02:15:00.000Z",
        }],
      ] : [
        [
          {
            entity_id: "sensor.dryer_l1_power",
            state: "0.4",
            last_changed: "2026-07-24T00:00:00.000Z",
          },
          { state: "unavailable", last_changed: "2026-07-24T01:00:00.000Z" },
          { state: "0.5", last_changed: "2026-07-24T02:00:00.000Z" },
        ],
        [
          {
            entity_id: "sensor.dryer_l2_power",
            state: "600",
            last_changed: "2026-07-24T00:30:00.000Z",
          },
          { state: "700", last_changed: "2026-07-24T01:30:00.000Z" },
        ],
      ],
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "All appliance power",
      y_axis_label: "W",
      entities: [
        {
          entity: "sensor.dryer_l1_power",
          name: "Dryer",
          series_id: "circuit:dryer",
          axis: "left",
        },
        {
          entity: "sensor.dryer_l2_power",
          name: "Dryer",
          series_id: "circuit:dryer",
          axis: "left",
        },
      ],
    },
    {
      "sensor.dryer_l1_power": {
        state: "0.5",
        attributes: { unit_of_measurement: "kW" },
      },
      "sensor.dryer_l2_power": {
        state: "700",
        attributes: { unit_of_measurement: "W" },
      },
    },
  );

  await expect(card.locator(".legend-item").filter({ hasText: "Dryer" })).toHaveCount(1);
  await expect(card.locator(`[data-chart-time="${Date.parse("2026-07-24T01:00:00.000Z")}"]`)).toHaveAttribute("data-chart-value", "600");
  await expect(card.locator('[data-chart-name="Dryer"][data-chart-value="1,200"]')).toHaveCount(1);
  const historyLink = card.locator("[data-chart-history]");
  await expect(historyLink).toBeVisible();
  await expect.poll(() => historyLink.evaluate((link) => (
    new URL(link.href).searchParams.get("entity_id")
  ))).toBe("sensor.dryer_l1_power,sensor.dryer_l2_power");
  const historyCalls = await page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.includes("history/period/")).length
  ));
  await page.clock.fastForward("01:01");
  await page.evaluate(() => {
    window.__dashboardCard.hass = window.__dashboardHass;
  });
  await expect.poll(() => page.evaluate(() => (
    window.__apiCalls.map(({ apiPath }) => apiPath)
      .find((apiPath) => apiPath.includes("2026-07-24T01:59:59.000Z")) || ""
  ))).toContain("2026-07-24T01:59:59.000Z");
  expect(await page.evaluate(() => (
    window.__apiCalls.filter(({ apiPath }) => apiPath.includes("history/period/")).length
  ))).toBe(historyCalls + 1);
  await expect(card.locator(`[data-chart-time="${Date.parse("2026-07-24T02:00:00.000Z")}"]`)).toHaveCount(1);
  await expect(card.locator('[data-chart-name="Dryer"][data-chart-value="1,400"]')).toHaveCount(1);
  await historyLink.click();
  await expect(page).toHaveURL(/\/history\?.*back=1/);
});

test("dashboard graphs use Recorder statistics for long ranges", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    await route.fulfill({ json: [] });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "All appliance power",
      entities: [{
        entity: "sensor.fridge_power",
        name: "Fridge",
        series_id: "circuit:fridge",
        axis: "left",
      }],
    },
    {
      "sensor.fridge_power": {
        state: "160",
        attributes: { unit_of_measurement: "W" },
      },
    },
  );
  await page.evaluate(() => {
    window.__wsCalls = [];
    window.__dashboardHass.callWS = async (request) => {
      window.__wsCalls.push(request);
      return {
        "sensor.fridge_power": [
          { start: Date.parse("2026-01-03T00:00:00.000Z"), mean: null },
          { start: Date.parse("2026-01-02T00:00:00.000Z"), mean: 0 },
          { start: Date.parse("2026-01-01T00:00:00.000Z"), mean: 100 },
          { start: Date.parse("2026-06-30T00:00:00.000Z"), mean: 140 },
        ],
      };
    };
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-01-01T00:00:00.000Z",
        end: "2026-06-30T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  await expect.poll(() => page.evaluate(() => window.__wsCalls.length)).toBe(1);
  expect(await page.evaluate(() => window.__wsCalls[0])).toEqual({
    type: "recorder/statistics_during_period",
    start_time: "2026-01-01T00:00:00.000Z",
    end_time: "2026-06-30T23:59:59.999Z",
    statistic_ids: ["sensor.fridge_power"],
    period: "day",
    types: ["mean"],
  });
  expect(await page.evaluate(() => (
    window.__apiCalls.some(({ apiPath }) => apiPath.includes("history/period/2026-01"))
  ))).toBe(false);
  await expect(card.locator(".legend")).toContainText("Fridge");
  await expect(card.locator(`[data-chart-time="${Date.parse("2026-01-02T00:00:00.000Z")}"][data-chart-value="0"]`)).toHaveCount(1);
  await expect(card.locator(`[data-chart-time="${Date.parse("2026-01-03T00:00:00.000Z")}"]`)).toHaveCount(0);

  await page.evaluate(() => {
    window.__apiCalls.length = 0;
    window.__wsCalls.length = 0;
    window.__dashboardHass.config.time_zone = "America/New_York";
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-10-10T04:00:00.000Z",
        end: "2026-11-10T04:59:59.999Z",
        compare: false,
      },
    }));
  });
  await expect.poll(() => page.evaluate(() => window.__wsCalls.length)).toBe(1);
  expect(await page.evaluate(() => window.__wsCalls[0])).toEqual({
    type: "recorder/statistics_during_period",
    start_time: "2026-10-10T04:00:00.000Z",
    end_time: "2026-11-10T04:59:59.999Z",
    statistic_ids: ["sensor.fridge_power"],
    period: "hour",
    types: ["mean"],
  });
  expect(await page.evaluate(() => (
    window.__apiCalls.some(({ apiPath }) => apiPath.includes("history/period/2026-10-10"))
  ))).toBe(false);
});

test("multi-day graph refresh keeps Recorder statistics granularity", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-24T03:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    await route.fulfill({
      json: [[{
        entity_id: "sensor.fridge_power",
        state: "120",
        last_changed: "2026-07-24T02:00:00.000Z",
      }]],
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "All appliance power",
      entities: [{
        entity: "sensor.fridge_power",
        name: "Fridge",
        axis: "left",
      }],
    },
    {
      "sensor.fridge_power": {
        state: "120",
        attributes: { unit_of_measurement: "W" },
      },
    },
  );
  await expect(card.locator("svg.chart")).toBeVisible();
  await page.evaluate(() => {
    window.__apiCalls.length = 0;
    window.__wsCalls = [];
    window.__dashboardHass.callWS = async (request) => {
      window.__wsCalls.push(request);
      if (window.__wsCalls.length === 2) throw new Error("temporary statistics failure");
      const result = {
        "sensor.fridge_power": window.__wsCalls.length === 1
          ? [
            { start: Date.parse("2026-07-22T00:00:00.000Z"), mean: 80 },
            { start: Date.parse("2026-07-24T02:00:00.000Z"), mean: 120 },
          ]
          : [
            { start: Date.parse("2026-07-24T02:00:00.000Z"), mean: 120 },
            { start: Date.parse("2026-07-24T02:30:00.000Z"), mean: 140 },
          ],
      };
      return window.__wsCalls.length === 3
        ? new Promise((resolve) => {
          window.__resolveStatisticsTail = () => resolve(result);
        })
        : result;
    };
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-22T00:00:00.000Z",
        end: "2026-07-24T23:59:59.999Z",
        compare: false,
      },
    }));
  });
  await expect.poll(() => page.evaluate(() => window.__wsCalls.length)).toBe(1);

  await page.clock.fastForward("01:01");
  await page.evaluate(() => {
    window.__dashboardCard.hass = window.__dashboardHass;
  });

  await expect.poll(() => page.evaluate(() => window.__wsCalls.length)).toBe(2);
  expect(await page.evaluate(() => window.__wsCalls[1])).toEqual({
    type: "recorder/statistics_during_period",
    start_time: "2026-07-24T01:59:59.000Z",
    end_time: "2026-07-24T23:59:59.999Z",
    statistic_ids: ["sensor.fridge_power"],
    period: "hour",
    types: ["mean"],
  });
  expect(await page.evaluate(() => (
    window.__apiCalls.some(({ apiPath }) => apiPath.includes("history/period/"))
  ))).toBe(false);
  await page.waitForFunction(() => window.__dashboardCard._historyRefreshInFlight === false);
  await page.evaluate(() => {
    window.__dashboardCard.hass = window.__dashboardHass;
  });
  await expect.poll(() => page.evaluate(() => window.__wsCalls.length)).toBe(3);
  expect(await page.evaluate(() => window.__wsCalls[2])).toEqual({
    type: "recorder/statistics_during_period",
    start_time: "2026-07-24T01:59:59.000Z",
    end_time: "2026-07-24T23:59:59.999Z",
    statistic_ids: ["sensor.fridge_power"],
    period: "hour",
    types: ["mean"],
  });
  await page.evaluate(() => {
    window.__dashboardCard.hass = window.__dashboardHass;
    window.__resolveStatisticsTail();
  });
  await page.waitForFunction(() => window.__dashboardCard._historyRefreshInFlight === false);
  await page.evaluate(() => {
    window.__dashboardCard.hass = window.__dashboardHass;
  });
  await page.waitForTimeout(50);
  expect(await page.evaluate(() => window.__wsCalls.length)).toBe(3);
});

test("multi-day graphs fall back only for missing statistic ids", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    const ids = url.searchParams.get("filter_entity_id");
    await route.fulfill({
      json: ids === "sensor.legacy_power" ? [[
        {
          entity_id: "sensor.legacy_power",
          state: "40",
          last_changed: "2026-07-10T00:00:00.000Z",
        },
        { state: "60", last_changed: "2026-07-12T23:45:00.000Z" },
      ]] : [],
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "Mixed statistics support",
      entities: [
        { entity: "sensor.fridge_power", name: "Fridge", axis: "left" },
        { entity: "sensor.legacy_power", name: "Legacy", axis: "left" },
      ],
    },
    {
      "sensor.fridge_power": {
        state: "120",
        attributes: { unit_of_measurement: "W" },
      },
      "sensor.legacy_power": {
        state: "60",
        attributes: { unit_of_measurement: "W" },
      },
    },
  );
  await page.evaluate(() => {
    window.__apiCalls.length = 0;
    window.__wsCalls = [];
    window.__dashboardHass.callWS = async (request) => {
      window.__wsCalls.push(request);
      return {
        "sensor.fridge_power": [
          { start: Date.parse("2026-07-10T00:00:00.000Z"), mean: 100 },
          { start: Date.parse("2026-07-12T23:00:00.000Z"), mean: 120 },
        ],
      };
    };
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-10T00:00:00.000Z",
        end: "2026-07-12T23:59:59.999Z",
        compare: false,
      },
    }));
  });

  await expect.poll(() => page.evaluate(() => (
    window.__apiCalls.map(({ apiPath }) => apiPath)
      .find((apiPath) => apiPath.includes("filter_entity_id=sensor.legacy_power")) || ""
  ))).toContain("history/period/2026-07-10T00:00:00.000Z");
  expect(await page.evaluate(() => (
    window.__apiCalls.some(({ apiPath }) => (
      apiPath.includes("filter_entity_id=sensor.fridge_power")
    ))
  ))).toBe(false);
  await expect(card.locator(".legend")).toContainText("Fridge");
  await expect(card.locator(".legend")).toContainText("Legacy");
  await page.evaluate(() => {
    window.__dashboardCard._historyRefreshDue = true;
    window.__dashboardCard._render();
  });
  await expect.poll(() => page.evaluate(() => window.__wsCalls.length)).toBe(2);
  expect(await page.evaluate(() => window.__wsCalls[1].start_time))
    .toBe("2026-07-12T22:59:59.000Z");
});

test("state updates do not duplicate a pending graph history load", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    await route.fulfill({
      json: [[{
        entity_id: "sensor.fridge_power",
        state: "120",
        last_changed: new Date().toISOString(),
      }]],
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "All appliance power",
      entities: [{
        entity: "sensor.fridge_power",
        name: "Fridge",
        axis: "left",
      }],
    },
    {
      "sensor.fridge_power": {
        state: "120",
        attributes: { unit_of_measurement: "W" },
      },
    },
  );
  await expect(card.locator("svg.chart")).toBeVisible();
  await page.evaluate(() => {
    window.__pendingHistoryCalls = 0;
    window.__dashboardHass.callApi = async () => {
      window.__pendingHistoryCalls += 1;
      return new Promise((resolve) => {
        window.__resolvePendingHistory = resolve;
      });
    };
    window.__dashboardCard._historyKey = "";
    window.__dashboardCard._historyLoadedAt = 0;
    window.__dashboardCard._render();
  });
  await expect.poll(() => page.evaluate(() => window.__pendingHistoryCalls)).toBe(1);

  await page.evaluate(() => {
    window.__dashboardCard.hass = window.__dashboardHass;
  });
  await page.waitForTimeout(50);
  expect(await page.evaluate(() => window.__pendingHistoryCalls)).toBe(1);
  await page.evaluate(() => {
    window.__resolvePendingHistory([[
      {
        entity_id: "sensor.fridge_power",
        state: "120",
        last_changed: new Date().toISOString(),
      },
    ]]);
  });
});

test("dashboard comparison overlays previous data and downloads CSV", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    const start = decodeURIComponent(url.pathname.split("/history/period/")[1]);
    const previous = start.startsWith("2026-07-07");
    await route.fulfill({
      json: [[
        {
          entity_id: "sensor.fridge_power",
          state: previous ? "80" : "120",
          last_changed: previous
            ? "2026-07-07T00:00:00.000Z"
            : "2026-07-10T00:00:00.000Z",
        },
        {
          state: previous ? "100" : "160",
          last_changed: previous
            ? "2026-07-09T23:00:00.000Z"
            : "2026-07-12T23:00:00.000Z",
        },
      ], [
        {
          entity_id: "sensor.freezer_power",
          state: previous ? "180" : "220",
          last_changed: previous
            ? "2026-07-07T00:00:00.000Z"
            : "2026-07-10T00:00:00.000Z",
        },
        {
          state: previous ? "200" : "260",
          last_changed: previous
            ? "2026-07-09T23:00:00.000Z"
            : "2026-07-12T23:00:00.000Z",
        },
      ]],
    });
    return true;
  });
  await openDashboardCards(page, [
    {
      tagName: "circuitsetup-energy-analyzer-date-range",
      config: { labels: { compare: "Compare", download_data: "Download data" } },
    },
    {
      tagName: "circuitsetup-energy-analyzer-context-graph",
      config: {
        title: "All appliance power",
        entities: [{
          entity: "sensor.fridge_power",
          name: "Fridge",
          series_id: "circuit:fridge",
          axis: "left",
        }, {
          entity: "sensor.freezer_power",
          name: "Fridge",
          series_id: "circuit:freezer",
          axis: "left",
        }],
      },
    },
  ], {
    "sensor.fridge_power": {
      state: "160",
      attributes: { unit_of_measurement: "W" },
    },
    "sensor.freezer_power": {
      state: "260",
      attributes: { unit_of_measurement: "W" },
    },
  });
  await page.evaluate(() => {
    window.__dashboardCards[1]._hass.callWS = async (request) => {
      const previous = request.start_time.startsWith("2026-07-07");
      const start = previous ? "2026-07-07T00:00:00.000Z" : "2026-07-10T00:00:00.000Z";
      const end = previous ? "2026-07-09T23:00:00.000Z" : "2026-07-12T23:00:00.000Z";
      return {
        "sensor.fridge_power": [
          { start: Date.parse(start), mean: previous ? 80 : 120 },
          { start: Date.parse(end), mean: previous ? 100 : 160 },
        ],
        "sensor.freezer_power": [
          { start: Date.parse(start), mean: previous ? 180 : 220 },
          { start: Date.parse(end), mean: previous ? 200 : 260 },
        ],
      };
    };
  });
  const selector = page.locator("circuitsetup-energy-analyzer-date-range");
  await selector.locator("ha-date-range-picker").evaluate((picker) => {
    picker.dispatchEvent(new CustomEvent("value-changed", {
      bubbles: true,
      composed: true,
      detail: {
        value: {
          startDate: new Date("2026-07-10T00:00:00.000Z"),
          endDate: new Date("2026-07-12T23:59:59.999Z"),
        },
      },
    }));
  });
  await selector.locator("[data-range-compare]").click();
  const graph = page.locator("circuitsetup-energy-analyzer-context-graph");

  await expect(graph.locator(".legend")).toContainText("Fridge (previous)");
  await expect(graph.locator('polyline[stroke-dasharray="6 4"]')).toHaveCount(2);
  const downloadPromise = page.waitForEvent("download");
  await selector.locator("[data-range-download]").click();
  const download = await downloadPromise;
  const csv = await download.createReadStream().then(async (stream) => {
    const chunks = [];
    for await (const chunk of stream) chunks.push(chunk);
    return Buffer.concat(chunks).toString("utf8");
  });
  expect(csv).toContain("Fridge");
  expect(csv).toContain("Fridge (2)");
  expect(csv).toContain("Fridge (previous)");
  expect(csv).toContain("Fridge (previous) (2)");
  expect(csv).toContain("2026-07-07T00:00:00.000Z");
});

test("dashboard date navigation uses calendar days across DST", async ({ page }) => {
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
  );
  await page.evaluate(() => {
    window.__dashboardHass.config.time_zone = "America/New_York";
    window.__dashboardCard.hass = window.__dashboardHass;
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-03-08T05:00:00.000Z",
        end: "2026-03-09T03:59:59.999Z",
        compare: true,
      },
    }));
  });
  await card.locator("[data-range-previous]").click();
  const previous = await page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"))
  ));

  expect(previous).toEqual({
    start: "2026-03-07T05:00:00.000Z",
    end: "2026-03-08T04:59:59.999Z",
    compare: true,
  });
});

test("dashboard date picker calendar survives current-range refreshes", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-26T12:00:00.000Z") });
  await page.addInitScript(() => {
    customElements.define("ha-date-range-picker", class extends HTMLElement {
      connectedCallback() {
        this.innerHTML = "<button type=\"button\">Calendar</button>";
      }
    });
  });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
    { time_zone: "UTC" },
    {
      start: "2026-07-26T00:00:00.000Z",
      end: "2026-07-26T23:59:59.999Z",
      compare: false,
    },
  );
  await page.waitForFunction(() => window.__dashboardCard._loading === false);
  await card.locator("ha-date-range-picker button").click();
  await card.locator("ha-date-range-picker").evaluate((picker) => {
    window.__openDatePicker = picker;
  });
  expect(await page.evaluate(() => window.__dashboardCard._datePickerOpen)).toBe(true);
  expect(await page.evaluate(() => ({
    minimal: window.__openDatePicker.minimal,
    placement: window.__openDatePicker.popoverPlacement,
  }))).toEqual({ minimal: true, placement: "top-start" });

  await page.evaluate(() => {
    window.dispatchEvent(new Event("circuitsetup-dashboard-data-changed"));
    window.__dashboardCard.hass = window.__dashboardHass;
  });

  expect(await page.evaluate(() => (
    window.__openDatePicker.isConnected
    && window.__dashboardCard.shadowRoot.querySelector("ha-date-range-picker")
      === window.__openDatePicker
  ))).toBe(true);
  await page.evaluate(() => {
    window.__openDatePicker.dispatchEvent(new CustomEvent("picker-closed"));
  });
  expect(await page.evaluate(() => window.__dashboardCard._datePickerOpen)).toBe(false);
});

test("dashboard date picker applies repeated ranges before the stock close finishes", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-26T12:00:00.000Z") });
  await page.addInitScript(() => {
    customElements.define("ha-date-range-picker", class extends HTMLElement {
      connectedCallback() {
        this.innerHTML = "<button type=\"button\">Calendar</button>";
      }
    });
  });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
    { time_zone: "UTC" },
    {
      start: "2026-07-26T00:00:00.000Z",
      end: "2026-07-26T23:59:59.999Z",
      compare: false,
    },
  );

  for (const range of [
    ["2026-07-23T00:00:00.000Z", "2026-07-24T23:59:59.999Z"],
    ["2026-07-24T00:00:00.000Z", "2026-07-26T23:59:59.999Z"],
  ]) {
    await card.locator("ha-date-range-picker button").click();
    await card.locator("ha-date-range-picker").evaluate((picker, selected) => {
      window.__openDatePicker = picker;
      picker.dispatchEvent(new CustomEvent("value-changed", {
        detail: {
          value: {
            startDate: new Date(selected[0]),
            endDate: new Date(selected[1]),
          },
        },
      }));
    }, range);
    await expect.poll(() => page.evaluate(() => (
      JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"))
    ))).toEqual({
      start: range[0],
      end: range[1],
      compare: false,
    });
    expect(await page.evaluate(() => ({
      connected: window.__openDatePicker.isConnected,
      open: window.__dashboardCard._datePickerOpen,
    }))).toEqual({ connected: true, open: true });
    await page.evaluate(() => {
      window.__openDatePicker.dispatchEvent(new CustomEvent("picker-closed"));
    });
    await expect.poll(() => page.evaluate(() => (
      window.__dashboardCard._datePickerOpen
    ))).toBe(false);
  }
});

test("dashboard date picker applies one calendar click as a single day", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-26T12:00:00.000Z") });
  await page.addInitScript(() => {
    customElements.define("ha-date-range-picker", class extends HTMLElement {
      constructor() {
        super();
        this.attachShadow({ mode: "open" });
        this.updateComplete = Promise.resolve();
      }

      open() {
        this._wrapper = document.createElement("wa-popover");
        this.shadowRoot.replaceChildren(this._wrapper);
      }

      show() {
        const inner = document.createElement("date-range-picker");
        inner.attachShadow({ mode: "open" });
        this._calendar = document.createElement("calendar-range");
        inner.shadowRoot.append(this._calendar);
        inner.updateComplete = Promise.resolve();
        this._wrapper.dispatchEvent(new CustomEvent("wa-after-show"));
        this.shadowRoot.append(inner);
      }

      selectSingle(date) {
        this._calendar.dispatchEvent(new CustomEvent("rangestart", {
          detail: new Date(date),
        }));
        this.dispatchEvent(new CustomEvent("value-changed", {
          detail: {
            value: {
              startDate: this.startDate,
              endDate: this.endDate,
            },
          },
        }));
      }
    });
  });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
    { time_zone: "America/New_York" },
    {
      start: "2026-07-22T04:00:00.000Z",
      end: "2026-07-24T03:59:59.999Z",
      compare: false,
    },
  );

  await card.locator("[data-range-open]").click();
  await card.locator("ha-date-range-picker").evaluate((picker) => {
    picker.show();
  });
  await card.locator("ha-date-range-picker").evaluate((picker) => {
    picker.selectSingle("2026-07-24T00:00:00.000Z");
  });
  await expect.poll(() => page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"))
  ))).toEqual({
    start: "2026-07-24T04:00:00.000Z",
    end: "2026-07-25T03:59:59.999Z",
    compare: false,
  });
});

test("dashboard date picker survives a live refresh that races its open event", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-26T12:00:00.000Z") });
  await page.addInitScript(() => {
    customElements.define("ha-date-range-picker", class extends HTMLElement {
      open() {
        window.__openDatePicker = this;
      }
    });
  });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
    { time_zone: "UTC" },
    {
      start: "2026-07-26T00:00:00.000Z",
      end: "2026-07-26T23:59:59.999Z",
      compare: false,
    },
  );

  await card.locator("[data-range-open]").click();
  await page.evaluate(() => {
    window.__dashboardCard.hass = window.__dashboardHass;
  });

  expect(await page.evaluate(() => (
    window.__openDatePicker.isConnected
    && window.__dashboardCard.shadowRoot.querySelector("ha-date-range-picker")
      === window.__openDatePicker
  ))).toBe(true);
});

test("dashboard date picker receives Home Assistant before connecting", async ({ page }) => {
  await page.addInitScript(() => {
    window.__datePickerConnectedWithoutHass = false;
    customElements.define("ha-date-range-picker", class extends HTMLElement {
      connectedCallback() {
        if (!this.hass) window.__datePickerConnectedWithoutHass = true;
      }
    });
  });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
  );

  await expect(card.locator("ha-date-range-picker")).toHaveCount(1);
  expect(await card.locator("ha-date-range-picker").evaluate((picker) => ({
    connectedWithoutHass: window.__datePickerConnectedWithoutHass,
    receivedHass: picker.hass === window.__dashboardHass,
  }))).toEqual({
    connectedWithoutHass: false,
    receivedHass: true,
  });
});

test("dashboard date selector loads every stock Energy control", async ({ page }) => {
  await page.addInitScript(() => {
    customElements.define("ha-date-range-picker", class extends HTMLElement {});
    window.__dateControlHelperLoads = 0;
    window.loadCardHelpers = async () => ({
      createCardElement() {
        window.__dateControlHelperLoads += 1;
        for (const tag of ["ha-dropdown", "ha-dropdown-item", "ha-ripple", "ha-spinner"]) {
          if (!customElements.get(tag)) customElements.define(tag, class extends HTMLElement {});
        }
      },
    });
  });
  await mockPanelApi(page);
  await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
  );

  await expect.poll(() => page.evaluate(() => window.__dateControlHelperLoads)).toBe(1);
  expect(await page.evaluate(() => (
    ["ha-dropdown", "ha-dropdown-item", "ha-ripple", "ha-spinner"]
      .every((tag) => Boolean(customElements.get(tag)))
  ))).toBe(true);
});

test("dashboard date selector mirrors stock Energy controls and presets", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-24T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
  );

  await expect(card.locator(".row > .backdrop")).toHaveCount(1);
  await expect(card.locator(".content > .date-picker-icon ha-date-range-picker")).toHaveCount(1);
  await expect(card.locator(".date-range ha-ripple")).toHaveCount(1);
  await expect(card.locator(".date-range ha-spinner.loading-indicator")).toHaveCount(1);
  const narrow = await card.evaluate((element) => element._narrow);
  await expect(card.locator(".date-actions ha-button[data-range-now]")).toHaveCount(narrow ? 0 : 1);
  await expect(card.locator(".date-actions > .overflow > ha-icon-button[data-range-previous]")).toHaveCount(1);
  await expect(card.locator(".date-actions > .overflow > ha-icon-button[data-range-next]")).toHaveCount(1);
  await expect(card.locator("ha-dropdown ha-dropdown-item[data-range-compare]")).toHaveCount(1);
  await expect(card.locator("ha-dropdown ha-dropdown-item[data-range-download]")).toHaveCount(1);
  expect(await card.locator("ha-date-range-picker").evaluate((picker) => (
    Object.keys(picker.ranges || {})
  ))).toEqual([
    "Today",
    "Yesterday",
    "This week",
    "This month",
    "This quarter",
    "This year",
    "Last 7 days",
    "Last 30 days",
    "Last 365 days",
    "Last 12 months",
  ]);
});

test("dashboard date preset applies before the picker closes", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-24T12:00:00.000Z") });
  await page.addInitScript(() => {
    customElements.define("ha-date-range-picker", class extends HTMLElement {});
  });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
    { time_zone: "UTC" },
    {
      start: "2026-07-24T00:00:00.000Z",
      end: "2026-07-24T23:59:59.999Z",
      compare: false,
    },
  );

  await card.locator("ha-date-range-picker").evaluate((picker) => {
    const [startDate, endDate] = picker.ranges.Yesterday;
    picker.dispatchEvent(new CustomEvent("value-changed", {
      detail: { value: { startDate, endDate } },
    }));
    picker.dispatchEvent(new CustomEvent("preset-selected", {
      detail: { index: 1 },
    }));
    window.__rangeWhenPresetCloses = JSON.parse(
      localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"),
    );
  });

  expect(await page.evaluate(() => window.__rangeWhenPresetCloses)).toEqual({
    start: "2026-07-23T00:00:00.000Z",
    end: "2026-07-23T23:59:59.999Z",
    compare: false,
  });
  expect(await page.evaluate(() => (
    localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range-preset")
  ))).toBe("yesterday");
});

test("dashboard date selector shows the stock delayed loading indicator", async ({ page }) => {
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
  );

  await card.locator("[data-range-previous]").click();
  await expect(card.locator("ha-spinner.loading-indicator")).toHaveClass(/is-loading/, {
    timeout: 1_000,
  });
  await page.evaluate(() => {
    window.dispatchEvent(new Event("circuitsetup-dashboard-data-changed"));
  });
  await expect(card.locator("ha-spinner.loading-indicator")).not.toHaveClass(/is-loading/);
});

test("dashboard date selector uses stock responsive overflow", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 800 });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
  );
  await expect.poll(() => card.evaluate((element) => element._narrow)).toBe(true);
  await expect(card.locator("ha-button[data-range-now]")).toHaveCount(0);
  await expect(card.locator("ha-dropdown-item[data-range-now]")).toHaveCount(1);
  await expect(card.locator(".overflow > ha-icon-button[data-range-previous]")).toHaveCount(1);

  await card.evaluate((element) => {
    element.style.width = "250px";
    element._measure();
  });
  await expect.poll(() => card.evaluate((element) => element._collapseButtons)).toBe(true);
  await expect(card.locator(".overflow > ha-icon-button[data-range-previous]")).toHaveCount(0);
  await expect(card.locator("ha-dropdown-item[data-range-previous]")).toHaveCount(1);
});

test("dashboard date selector reattaches its resize observer", async ({ page }) => {
  await page.addInitScript(() => {
    window.__dateSelectorObserveCalls = 0;
    window.ResizeObserver = class {
      observe(target) {
        if (!target.hasAttribute("data-chart-layout")) window.__dateSelectorObserveCalls += 1;
      }

      disconnect() {}
    };
  });
  await mockPanelApi(page);
  await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
  );
  await expect.poll(() => page.evaluate(() => window.__dateSelectorObserveCalls)).toBe(1);

  await page.evaluate(() => {
    const card = window.__dashboardCard;
    const parent = card.parentElement;
    card.remove();
    parent.append(card);
  });

  await expect.poll(() => page.evaluate(() => window.__dateSelectorObserveCalls)).toBe(2);
});

test("dashboard date selector uses stock month navigation within history bounds", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-24T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
    { time_zone: "UTC" },
    {
      start: "2026-06-01T00:00:00.000Z",
      end: "2026-06-30T23:59:59.999Z",
      compare: false,
    },
  );

  await card.locator("[data-range-previous]").click();
  await expect.poll(() => page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"))
  ))).toEqual({
    start: "2026-05-01T00:00:00.000Z",
    end: "2026-05-31T23:59:59.999Z",
    compare: false,
  });

  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-06-01T00:00:00.000Z",
        end: "2026-06-30T23:59:59.999Z",
        compare: false,
      },
    }));
  });
  await card.locator("[data-range-now]").click();
  await expect.poll(() => page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"))
  ))).toEqual({
    start: "2026-07-24T00:00:00.000Z",
    end: "2026-07-24T23:59:59.999Z",
    compare: false,
  });
  await expect.poll(() => page.evaluate(() => (
    localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range-preset")
  ))).toBe("today");
});

test("dashboard date selector preserves partial current calendar preset navigation", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-24T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
    { time_zone: "UTC" },
  );
  const cases = [
    {
      index: 2,
      key: "this_week",
      start: "2026-07-19T00:00:00.000Z",
      end: "2026-07-25T23:59:59.999Z",
      previous: ["2026-07-12T00:00:00.000Z", "2026-07-18T23:59:59.999Z"],
    },
    {
      index: 3,
      key: "this_month",
      start: "2026-07-01T00:00:00.000Z",
      end: "2026-07-31T23:59:59.999Z",
      previous: ["2026-06-01T00:00:00.000Z", "2026-06-30T23:59:59.999Z"],
    },
    {
      index: 4,
      key: "this_quarter",
      start: "2026-07-01T00:00:00.000Z",
      end: "2026-09-30T23:59:59.999Z",
      previous: ["2026-04-01T00:00:00.000Z", "2026-06-30T23:59:59.999Z"],
    },
    {
      index: 5,
      key: "this_year",
      start: "2026-01-01T00:00:00.000Z",
      end: "2026-12-31T23:59:59.999Z",
      previous: ["2025-01-01T00:00:00.000Z", "2025-12-31T23:59:59.999Z"],
    },
  ];

  for (const item of cases) {
    await card.locator("ha-date-range-picker").evaluate((picker, preset) => {
      picker.dispatchEvent(new CustomEvent("value-changed", {
        bubbles: true,
        composed: true,
        detail: {
          value: {
            startDate: new Date(preset.start),
            endDate: new Date(preset.end),
          },
        },
      }));
      picker.dispatchEvent(new CustomEvent("preset-selected", {
        bubbles: true,
        composed: true,
        detail: { index: preset.index },
      }));
    }, item);
    await expect.poll(() => page.evaluate(() => [
      window.__dashboardCard._rangePresetKey,
      localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range-preset"),
    ])).toEqual([item.key, item.key]);
    await card.locator("[data-range-previous]").click();
    await expect.poll(() => page.evaluate(() => {
      const range = JSON.parse(
        localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"),
      );
      return [range.start, range.end];
    })).toEqual(item.previous);
  }
});

test("dashboard date selector matches stock cross-year date formatting", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-24T12:00:00.000Z") });
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
    { time_zone: "UTC" },
    {
      start: "2025-12-31T00:00:00.000Z",
      end: "2026-01-01T23:59:59.999Z",
      compare: false,
    },
  );

  await expect(card.locator("[data-range-label]")).toHaveText("Dec 31–Jan 1");
  await expect(card.locator("[data-range-subtitle]")).toHaveText("2025–2026");
});

test("dashboard date range is bounded by retained history and today", async ({ page }) => {
  test.info().annotations.push(
    { type: "allow-browser-error", description: "503 http://127.0.0.1:4173/api/circuitsetup_energy_analyzer/appliance_insights" },
    { type: "allow-browser-error", description: "Failed to load resource: the server responded with a status of 503" },
    { type: "allow-browser-error", description: "appliance_insights?entry_id=entry-1: net::ERR_ABORTED" },
  );
  await page.clock.install({ time: new Date("2026-07-24T12:00:00.000Z") });
  let insightCalls = 0;
  let failNext = false;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!isEnergyInsightsRequest(url)) return false;
    insightCalls += 1;
    if (failNext) {
      failNext = false;
      await route.fulfill({ status: 503, body: "" });
      return true;
    }
    await route.fulfill({
      json: {
        status: "ok",
        items: [{
          entry_id: "entry-1",
          daily_totals: [
            { date: "2026-07-10", energy_kwh: 1 },
            { date: "2026-07-11", energy_kwh: 2 },
          ],
        }],
        whole_house: [{
          entry_id: "entry-1",
          daily_totals: [{ date: "2026-07-12", energy_kwh: 10 }],
        }],
      },
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {
      api_path: "circuitsetup_energy_analyzer/appliance_insights",
      entry_id: "entry-1",
    },
    {},
    { time_zone: "UTC" },
    {
      start: "2026-07-11T00:00:00.000Z",
      end: "2026-07-11T23:59:59.999Z",
      compare: false,
    },
  );
  await expect.poll(() => page.evaluate(() => (
    window.__dashboardCard._historyBoundsLoaded
  ))).toBe(true);
  failNext = true;
  const callsBeforeFailure = insightCalls;
  await page.evaluate(() => {
    window.__dashboardCard._historyBoundsLoaded = false;
    window.__dashboardCard._render();
  });
  await expect.poll(() => insightCalls).toBe(callsBeforeFailure + 1);
  await expect.poll(() => page.evaluate(() => (
    window.__dashboardCard._historyBoundsReloadTimer
  ))).toBeGreaterThan(0);
  await page.clock.fastForward(5_000);
  await expect.poll(() => insightCalls).toBe(callsBeforeFailure + 2);
  await expect.poll(() => card.locator("[data-range-previous]").getAttribute("disabled"))
    .toBeNull();

  await card.locator("ha-date-range-picker").evaluate((picker) => {
    picker.dispatchEvent(new CustomEvent("value-changed", {
      bubbles: true,
      composed: true,
      detail: {
        value: {
          startDate: new Date("2026-07-01T00:00:00.000Z"),
          endDate: new Date("2026-07-03T23:59:59.999Z"),
        },
      },
    }));
  });
  await expect.poll(() => page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"))
  ))).toEqual({
    start: "2026-07-10T00:00:00.000Z",
    end: "2026-07-12T23:59:59.999Z",
    compare: false,
  });

  await card.locator("ha-date-range-picker").evaluate((picker) => {
    picker.dispatchEvent(new CustomEvent("value-changed", {
      bubbles: true,
      composed: true,
      detail: {
        value: {
          startDate: new Date("2026-08-01T00:00:00.000Z"),
          endDate: new Date("2026-08-03T23:59:59.999Z"),
        },
      },
    }));
  });
  await expect.poll(() => page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"))
  ))).toEqual({
    start: "2026-07-22T00:00:00.000Z",
    end: "2026-07-24T23:59:59.999Z",
    compare: false,
  });
  await expect(card.locator("[data-range-next]")).toHaveAttribute("disabled", "");
});

test("historical graph tooltip survives Home Assistant state updates", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-12T12:00:00.000Z") });
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    await route.fulfill({
      json: [[
        {
          entity_id: "sensor.fridge_power",
          state: "100",
          last_changed: "2026-07-10T00:00:00.000Z",
        },
        { state: "150", last_changed: "2026-07-10T12:00:00.000Z" },
      ]],
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "All appliance power",
      y_axis_label: "W",
      entities: [{
        entity: "sensor.fridge_power",
        name: "Fridge",
        series_id: "circuit:fridge",
        axis: "left",
      }],
    },
    {
      "sensor.fridge_power": {
        state: "200",
        attributes: { unit_of_measurement: "W" },
      },
    },
    {},
    {
      start: "2026-07-10T00:00:00.000Z",
      end: "2026-07-10T23:59:59.999Z",
      compare: false,
    },
  );
  const point = card.locator("[data-chart-point]").first();
  await expect(point).toBeVisible();
  await point.evaluate((element) => {
    const svg = element.closest("svg");
    const rect = svg.getBoundingClientRect();
    svg.dispatchEvent(new PointerEvent("pointermove", {
      bubbles: true,
      clientX: rect.left + rect.width / 2,
      clientY: rect.top + rect.height / 2,
    }));
  });
  await expect(card.locator("[data-chart-tooltip]")).toHaveAttribute("aria-hidden", "false");
  await page.evaluate(() => {
    window.__inspectedHistoricalPoint = window.__dashboardCard.shadowRoot
      .querySelector("[data-chart-point]");
    window.__dashboardCard.hass = window.__dashboardHass;
  });

  expect(await page.evaluate(() => window.__inspectedHistoricalPoint.isConnected)).toBe(true);
  await expect(card.locator("[data-chart-tooltip]")).toHaveAttribute("aria-hidden", "false");
});

test("dashboard chart legend colors stay distinct", async ({ page }) => {
  await mockPanelApi(page);
  await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
  );

  const colors = await page.evaluate(() => {
    [
      "--energy-grid-consumption-color",
      "--energy-solar-color",
      "--energy-battery-out-color",
      "--energy-battery-in-color",
      "--energy-water-color",
      "--energy-gas-color",
    ].forEach((name) => document.documentElement.style.setProperty(name, "#123456"));
    const container = document.createElement("div");
    container.innerHTML = window.__dashboardCard._chartSvg(
      Array.from({ length: 12 }, (_, index) => ({
        name: `Series ${index + 1}`,
        points: [
          { time: Date.parse("2026-07-24T00:00:00.000Z"), value: index },
          { time: Date.parse("2026-07-24T01:00:00.000Z"), value: index + 1 },
        ],
      })),
      {
        graph_window_start: "2026-07-24T00:00:00.000Z",
        graph_window_end: "2026-07-24T01:00:00.000Z",
      },
    );
    document.body.append(container);
    return [...container.querySelectorAll(".legend-marker")]
      .map((marker) => getComputedStyle(marker).color);
  });

  expect(new Set(colors).size).toBe(colors.length);
});

test("dashboard initializes today in the Home Assistant timezone", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-07-24T20:00:00.000Z") });
  await mockPanelApi(page);
  await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-date-range",
    {},
    {},
    { time_zone: "Pacific/Auckland" },
  );

  const range = await page.evaluate(() => (
    JSON.parse(localStorage.getItem("circuitsetup-energy-analyzer-dashboard-range"))
  ));
  expect(range).toEqual({
    start: "2026-07-24T12:00:00.000Z",
    end: "2026-07-25T11:59:59.999Z",
    compare: false,
  });
});

test("HVAC context graph overlays outdoor temperature on a selectable right axis", async ({ page }) => {
  let historyRequestCount = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.includes("/history/period")) return false;
    historyRequestCount += 1;
    const requestNumber = historyRequestCount;
    if (requestNumber === 1) {
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    const hoursAgo = (hours) => new Date(Date.now() - hours * 60 * 60 * 1000).toISOString();
    const peakPower = requestNumber === 1 ? "2.3" : "9.9";
    await route.fulfill({
      json: [
        [
          { entity_id: "sensor.hvac_power", state: "0", last_changed: hoursAgo(24) },
          { state: peakPower, last_changed: hoursAgo(4) },
          { state: "0.8", last_changed: hoursAgo(0) },
        ],
        [
          { entity_id: "sensor.aux_heat_power", state: "0", last_changed: hoursAgo(24) },
          { state: "1000", last_changed: hoursAgo(4) },
          { state: "500", last_changed: hoursAgo(0) },
        ],
        [
          { entity_id: "sensor.outdoor_temperature", state: "78", last_changed: hoursAgo(24) },
          { state: "91", last_changed: hoursAgo(4) },
          { state: "84", last_changed: hoursAgo(0) },
        ],
      ],
    });
    return true;
  });
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-context-graph",
    {
      title: "HVAC activity and outdoor temperature",
      entities: [
        { entity: "sensor.hvac_power", name: "HVAC power", axis: "left" },
        { entity: "sensor.aux_heat_power", name: "Aux heat power", axis: "left" },
        { entity: "sensor.outdoor_temperature", name: "Outdoor temperature", axis: "right" },
      ],
    },
    {
      "sensor.hvac_power": { state: "0.8", attributes: { unit_of_measurement: "kW" } },
      "sensor.aux_heat_power": { state: "500", attributes: { unit_of_measurement: "W" } },
      "sensor.outdoor_temperature": { state: "84", attributes: { unit_of_measurement: "°F" } },
    },
  );

  await expect(card.locator("h2")).toHaveCSS("font-size", "24px");
  await expect(card.locator("h2")).toHaveCSS("font-weight", "400");
  await expect(card.locator(".dashboard-card")).toHaveCSS("font-size", "14px");
  await expect(card.locator("[data-context-hours]")).toHaveCount(0);
  await expect(card.locator(".legend-marker")).toHaveCount(3);
  await expect(card.locator("[data-chart-point]").first()).toHaveCSS("fill", "rgb(41, 107, 174)");
  const chart = card.locator("svg.chart");
  const fullSpan = await chart.evaluate((element) => (
    Number(element.dataset.chartEnd) - Number(element.dataset.chartStart)
  ));
  const chartBox = await chart.boundingBox();
  await chart.dblclick({ position: { x: chartBox.width / 2, y: chartBox.height / 2 } });
  await expect.poll(() => chart.evaluate((element) => (
    Number(element.dataset.chartEnd) - Number(element.dataset.chartStart)
  ))).toBeLessThan(fullSpan * 0.6);
  await expect.poll(() => card.locator("[data-chart-history]").evaluate((link) => {
    const url = new URL(link.href);
    return Number(new Date(url.searchParams.get("end_date")))
      - Number(new Date(url.searchParams.get("start_date")));
  })).toBeLessThan(fullSpan * 0.6);
  await expect(card.locator("[data-chart-reset]")).toHaveCount(0);
  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: window.__dashboardCard._rangeFromDateKeys(
        window.__dashboardCard._chartDateKey(Date.now()),
        window.__dashboardCard._chartDateKey(Date.now()),
      ),
    }));
  });
  await expect.poll(() => chart.evaluate((element) => (
    Number(element.dataset.chartEnd) - Number(element.dataset.chartStart)
  ))).toBe(fullSpan);
  await expect(card.locator("[data-chart-reset]")).toHaveCount(0);
  await page.evaluate(() => {
    window.__dashboardCard._hass.callWS = async () => ({
      "sensor.hvac_power": [
        { start: Date.now() - 24 * 60 * 60 * 1000, mean: 0 },
        { start: Date.now() - 4 * 60 * 60 * 1000, mean: 9.9 },
        { start: Date.now(), mean: 0.8 },
      ],
      "sensor.aux_heat_power": [
        { start: Date.now() - 24 * 60 * 60 * 1000, mean: 0 },
        { start: Date.now() - 4 * 60 * 60 * 1000, mean: 1000 },
        { start: Date.now(), mean: 500 },
      ],
      "sensor.outdoor_temperature": [
        { start: Date.now() - 24 * 60 * 60 * 1000, mean: 78 },
        { start: Date.now() - 4 * 60 * 60 * 1000, mean: 91 },
        { start: Date.now(), mean: 84 },
      ],
    });
    const end = new Date();
    const start = new Date(end.getTime() - 30 * 24 * 60 * 60 * 1000);
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: { start: start.toISOString(), end: end.toISOString(), compare: false },
    }));
  });
  await expect(card.locator("svg.chart")).toHaveAttribute("data-chart-right-axis", "°F");
  await expect(card.locator(".axis-label").filter({ hasText: "kW" })).toHaveCount(1);
  await expect(card.locator('[data-chart-name="Aux heat power"][data-chart-value="1"]')).toHaveAttribute("data-chart-unit", "kW");
  await expect(card.locator("svg.chart")).toHaveAttribute("aria-label", /9.9/);
  await expect(card.locator(".legend")).toContainText("HVAC power");
  await expect(card.locator(".legend")).toContainText("Outdoor temperature");
  await page.waitForTimeout(300);
  await expect(card.locator("svg.chart")).toHaveAttribute("aria-label", /9.9/);
  await toHaveNoViolations(page);
});

test("dashboard summary cards use the shared header style", async ({ page }) => {
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-summary",
    {
      title: "Billing Cycle",
      entities: [{ entity: "sensor.billing_cost", name: "Cost so far" }],
    },
    {
      "sensor.billing_cost": { state: "42.10", attributes: { unit_of_measurement: "USD" } },
    },
  );

  await expect(card.locator("h2")).toHaveCSS("font-size", "24px");
  await expect(card.locator(".summary-row")).toContainText("Cost so far");
  await expect(card.locator(".summary-row")).toContainText("$42.10");
  await toHaveNoViolations(page);
});

test("historical dashboard keeps live summary and house status current", async ({ page }) => {
  await mockPanelApi(page);
  await openDashboardCards(
    page,
    [
      {
        tagName: "circuitsetup-energy-analyzer-summary",
        config: {
          title: "Billing Cycle",
          entities: [{ entity: "sensor.billing_cost", name: "Cost so far" }],
        },
      },
      {
        tagName: "circuitsetup-energy-analyzer-house-flow",
        config: {
          title: "Live status",
          mode: "mains",
          setup_health_entity: "sensor.setup_health",
          primary_mains: {
            power_entities: ["sensor.mains_power"],
            monitored_coverage_entity: "sensor.coverage",
            nilm_signature_count_entity: "sensor.signatures",
          },
        },
      },
    ],
    {
      "sensor.billing_cost": { state: "42.10", attributes: { unit_of_measurement: "USD" } },
      "sensor.mains_power": { state: "100", attributes: { unit_of_measurement: "W" } },
      "sensor.coverage": { state: "78", attributes: { unit_of_measurement: "%" } },
      "sensor.signatures": { state: "4", attributes: {} },
      "sensor.setup_health": { state: "Ready", attributes: {} },
    },
  );
  const summary = page.locator("circuitsetup-energy-analyzer-summary");
  const house = page.locator("circuitsetup-energy-analyzer-house-flow");
  await expect(summary).toContainText("$42.10");
  await expect(house).not.toContainText("House power:");
  await expect(house).toContainText("Ready");
  await expect(house.locator(".metric", { hasText: "Known load coverage" })).toContainText("78");
  await expect(house.locator(".metric", { hasText: "Detected signatures" })).toContainText("4");
  await expect(house).not.toContainText("Unavailable");

  await page.evaluate(() => {
    window.dispatchEvent(new CustomEvent("circuitsetup-dashboard-range-changed", {
      detail: {
        start: "2026-07-10T00:00:00.000Z",
        end: "2026-07-10T23:59:59.999Z",
        compare: false,
      },
    }));
    const hass = window.__dashboardCards[0]._hass;
    hass.states["sensor.billing_cost"] = {
      state: "43.20",
      attributes: { unit_of_measurement: "USD" },
    };
    hass.states["sensor.mains_power"] = {
      state: "250",
      attributes: { unit_of_measurement: "W" },
    };
    hass.states["sensor.setup_health"] = { state: "Needs attention", attributes: {} };
    for (const card of window.__dashboardCards) card.hass = hass;
  });

  await expect(summary).toContainText("$43.20");
  await expect(house).not.toContainText("House power:");
  await expect(house).toContainText("Needs attention");
});

test("analyzer detail links render as a tight vertical list", async ({ page }) => {
  await mockPanelApi(page);
  const card = await openDashboardCard(
    page,
    "circuitsetup-energy-analyzer-summary",
    {
      title: "Detail links",
      links: [
        { name: "Fridge details", path: "/fridge" },
        { name: "Washer details", path: "/washer" },
      ],
    },
  );

  await expect(card.locator(".summary-list")).toHaveCSS("gap", "0px");
  await expect(card.locator(".summary-link")).toHaveCount(2);
  const links = await card.locator(".summary-link").evaluateAll((rows) => (
    rows.map((row) => row.getBoundingClientRect().toJSON())
  ));
  expect(links[1].top).toBe(links[0].bottom);
});

for (const route of [
  { name: "appliance insights", query: "?appliance_insights=1", heading: "Appliance Insights" },
  { name: "appliance detail", query: "?appliance_detail=1&circuit_id=kitchen", heading: "Kitchen Appliances" },
  { name: "setup health", query: "?setup_health=1", heading: "Setup Health" },
  { name: "NILM workspace", query: "?nilm_workspace=1&circuit_id=mains", heading: "Load Separation" },
]) {
  test(`${route.name} renders without browser errors`, async ({ page }) => {
    await mockPanelApi(page);
    const panel = await openPanel(page, route.query);
    await expect(panel.locator("h1")).toHaveText(route.heading);
    await expect(panel.locator(".error")).toHaveCount(0);
  });
}

test("shared Home Assistant surface preserves non-NILM panel routes", async ({ page, isMobile }) => {
  await mockPanelApi(page);
  for (const route of [
    {
      query: "?alert_id=alert-kitchen-energy",
      action: "#apply_alert_decision",
      decision: '[data-alert-decision][value="mark_expected"]',
    },
    { query: "?review_suggested_settings=1", action: '[data-recommendation-action="apply"]' },
    { query: "?circuit_id=kitchen&recommendation_id=energy-threshold", action: '[data-recommendation-action="apply"]' },
    { query: "?appliance_insights=1", action: ".appliance-insights-table a" },
    { query: "?setup_health=1", action: "[data-save-weekly-digest]" },
  ]) {
    const panel = await openPanel(page, route.query);
    await expect(panel.locator(".page-header")).toHaveCount(1);
    await expect(panel.locator(".panel.page-header")).toHaveCount(0);
    await expect(panel.locator("main .panel, main .section-surface").first()).toBeVisible();
    if (route.decision) {
      await panel.locator(route.decision).check();
    }
    await expect(panel.locator(route.action).first()).toBeEnabled();
    expect(await panel.locator(route.action).first().evaluate((action) => action.tabIndex)).toBeGreaterThanOrEqual(0);
    const hostOverflow = await panel.evaluate((host) => host.shadowRoot.scrollWidth > host.shadowRoot.clientWidth);
    expect(hostOverflow).toBe(false);
    if (isMobile) {
      const documentOverflow = await page.evaluate(() => (
        document.documentElement.scrollWidth > document.documentElement.clientWidth + 1
      ));
      expect(documentOverflow).toBe(false);
    }
  }
});

test("Appliance Detail keeps real power with an interior var name token", async ({ page }) => {
  await mockPanelApi(page);
  await openPanel(page, "?appliance_detail=1&circuit_id=kitchen");

  const entities = await page.evaluate(() => (
    window.__panel._applianceDetailHistoryChartGroups([
      { entity_id: "sensor.pump_var_speed_power", unit: "W", points: [] },
      { entity_id: "sensor.pump_kva_speed_power", unit: "W", points: [] },
      { entity_id: "sensor.pump_var", unit: "W", points: [] },
      { entity_id: "sensor.pump_kva", unit: "W", points: [] },
      { entity_id: "sensor.legacy_apparent_meter", unit: "MVA", points: [] },
      { entity_id: "sensor.legacy_reactive_meter", unit: "kvar", points: [] },
    ]).flatMap((group) => group.series.map((item) => item.entity_id))
  ));

  expect(entities).toEqual([
    "sensor.pump_var_speed_power",
    "sensor.pump_kva_speed_power",
  ]);
});

test("Appliance Detail omits session timeline and page-level controls", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?appliance_detail=1&circuit_id=kitchen");
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();
  await expect(panel.getByRole("heading", { name: "Today vs Normal" })).toBeVisible();
  const predictiveHealth = panel.locator("[data-appliance-behavior-health]");
  await expect(predictiveHealth).toBeVisible();
  await expect(predictiveHealth).toContainText("Possible degradation");
  await expect(predictiveHealth).toContainText("30%");
  await expect(predictiveHealth).toContainText("season: summer");
  await expect(panel.getByText("Session Timeline")).toHaveCount(0);
  await expect(panel.locator(".session-strip")).toHaveCount(0);
  await expect(panel.getByText("Appliance Notifications")).toHaveCount(0);
  await expect(panel.locator("[data-appliance-notifications]")).toHaveCount(0);
  await expect(panel.getByText("Expected Schedule")).toHaveCount(0);
  await expect(panel.locator("[data-expected-schedule]")).toHaveCount(0);
  await expect(panel.locator("[data-appliance-detail-action]")).toHaveCount(0);
  await expect(panel.locator("[data-water-flow-context]")).toHaveCount(0);
});

test("Appliance Detail shows a pump incident timeline", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/appliance_detail")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.detail.pump_incidents = [{
      since: 1796074711, kind: "sustained_draw", status: "open",
      message: "Pump circuit draw has persisted for 45 minutes.",
      timeline: [{
        at: 1796077411, min_w: 79, max_w: 156, starts: 1, phase: "opened", running: true,
        flow_readings: { "sensor.flow": { active: null, value: null } },
        contacts: { "binary_sensor.floor": { name: "Basement contact", wet: false } },
      }],
    }];
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?appliance_detail=1&circuit_id=kitchen");
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();
  const incident = panel.locator("[data-pump-incidents]");
  await expect(incident.getByRole("heading", { name: "Pump incident timelines" })).toBeVisible();
  const row = incident.getByRole("row").last();
  await expect(row).toContainText("79–156 W");
  await expect(row).toContainText("Unavailable");
  await expect(row).toContainText("Basement contact · Dry");
  await expect(row).toContainText("Opened");
  await expect(incident.getByRole("columnheader", { name: "Classified starts in 15 min" })).toBeVisible();
});

test("Appliance Detail shows water flow context", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/appliance_detail")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.detail.water_flow_context = {
      status: "possible_flow_without_load",
      friendly_summary: "Water flow has no mapped running appliance.",
      confidence: 0.75,
      flow_sensor_active: true,
      flow_active_minutes: 18.5,
      appliance_runtime_minutes: 12,
      mapped_appliance_count: 1,
      mapped_appliance_runtime_minutes: 6,
      recent_related_runtime_minutes: 0,
      recent_flow_explains_activity: true,
      mismatch_minutes: 6.5,
      flow_mismatch_threshold_minutes: 10,
      flow_sensors: [
        {
          entity_id: "binary_sensor.washer_flow",
          name: "<b>Washer Flow</b>",
        },
        { entity_id: "sensor.house_flow", name: "House Flow" },
      ],
      learning: {
        comparable_window_count: 4,
        required_comparable_windows: 10,
      },
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(
    page,
    "?appliance_detail=1&circuit_id=kitchen",
  );
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();
  const context = panel.locator("[data-water-flow-context]");

  await expect(context).toBeVisible();
  await expect(
    context.locator(".appliance-section-heading .status"),
  ).toHaveText("Possible Flow Without Load");
  await expect(context).toContainText(
    "Water flow has no mapped running appliance.",
  );
  await expect(context).toContainText("Active");
  await expect(context).toContainText("18.5 min");
  await expect(context).toContainText("12 min");
  await expect(context).toContainText("6.5 min");
  await expect(context).toContainText("10 min");
  await expect(context).toContainText("75%");
  await expect(context).toContainText("4 of 10 comparable windows");
  await expect(context).toContainText("Mapped appliances: 1");
  await expect(context).toContainText("Mapped runtime: 6 min");
  await expect(context).toContainText(
    "Recent flow explains appliance activity",
  );
  await expect(context).toContainText("<b>Washer Flow</b>");
  await expect(context).toContainText("House Flow");
  await expect(context.locator("b")).toHaveCount(0);
  await toHaveNoViolations(page);
});

test("Appliance Detail omits unavailable water flow context metrics", async ({
  page,
}) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/appliance_detail")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.detail.water_flow_context = {
      status: "future_status",
      friendly_summary: null,
      confidence: null,
      flow_sensor_active: false,
      flow_active_minutes: null,
      appliance_runtime_minutes: null,
      mapped_appliance_count: null,
      mapped_appliance_runtime_minutes: null,
      recent_related_runtime_minutes: null,
      recent_flow_explains_activity: false,
      mismatch_minutes: 0,
      flow_mismatch_threshold_minutes: null,
      flow_sensors: [
        { entity_id: "sensor.flow", name: "" },
      ],
      learning: {
        comparable_window_count: 0,
        required_comparable_windows: 10,
      },
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(
    page,
    "?appliance_detail=1&circuit_id=kitchen",
  );
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();
  const context = panel.locator("[data-water-flow-context]");

  await expect(context).toContainText("Future Status");
  await expect(context).toContainText("Inactive");
  await expect(context).toContainText("0 min");
  await expect(context).toContainText("0 of 10 comparable windows");
  await expect(context).toContainText("sensor.flow");
  await expect(context.locator(".metric-heading")).toHaveText([
    "Water flow",
    "Mismatch",
  ]);
});

test("Appliance Detail shows weather-normalized HVAC response", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?appliance_detail=1&circuit_id=kitchen");
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();
  const efficiency = panel.locator("[data-hvac-efficiency]");

  await expect(efficiency).toBeVisible();
  await expect(efficiency).toContainText("80 / 100");
  await expect(efficiency).toContainText("learned weather-normalized baseline");
  await expect(efficiency).toContainText("Upstairs");
  await expect(efficiency).toContainText("Downstairs");
  await expect(efficiency).toContainText("50 min");
  await expect(efficiency).toContainText("62.5 min");
  await expect(efficiency).toContainText("Outdoor temperature");
  await expect(efficiency).toContainText("95°F");
  await expect(efficiency).toContainText("Gas-furnace blower proxy");
  await expect(efficiency).toContainText("Cooling blower supports air handling");
});

test("Sump Pump detail attributes completed cycles to rain and HVAC humidity", async ({ page }) => {
  const now = Date.now();
  const hour = 3_600_000;
  const driverHistorySpans = [];
  const weatherAttributeFlags = [];
  const at = (hoursAgo) => new Date(now - hoursAgo * hour).toISOString();
  const rows = (entityId, events) => events
    .sort((left, right) => Date.parse(left[0]) - Date.parse(right[0]))
    .map(([lastChanged, state, attributes = {}]) => ({
      entity_id: entityId,
      state,
      attributes,
      last_changed: lastChanged,
    }));
  const baselineStarts = Array.from({ length: 15 }, (_, index) => 384 - index * 24);
  const compressorEvents = baselineStarts.flatMap((hoursAgo) => [
    [at(hoursAgo), "Running"],
    [at(hoursAgo - 0.5), "Idle"],
  ]);
  compressorEvents.push(
    [at(9.1), "Running"], [at(8.6), "Idle"],
    [at(6.1), "Running"], [at(5.6), "Idle"],
  );
  const humidityEvents = baselineStarts.map((hoursAgo) => [
    at(hoursAgo), "sunny", { humidity: 50 },
  ]);
  humidityEvents.push(
    [at(9.05), "sunny", { humidity: 62 }],
    [at(8.7), "sunny", { humidity: 62 }],
    [at(6.05), "rainy", { humidity: 65 }],
    [at(5.7), "rainy", { humidity: 65 }],
  );
  const weatherHistory = rows("weather.home", humidityEvents).map((event) => ({
    ...event,
    last_updated: event.last_changed,
    last_changed: event.state === "sunny" ? at(384) : at(6.05),
  }));
  const driverHistory = [
    rows("sensor.sump_activity", [
      [at(12), "Running"], [at(11.75), "Idle"],
      [at(9), "Running"], [at(8.75), "Idle"],
      [at(6), "Running"], [at(5.75), "Idle"],
      [at(3), "Running"], [at(2.75), "Idle"],
    ]),
    rows("sensor.compressor_activity", compressorEvents),
    rows("sensor.blower_activity", [
      [at(6), "Running"], [at(5.7), "Idle"],
    ]),
    rows("binary_sensor.rain", [
      [at(500), "off"],
      [at(13), "on"], [at(11.5), "off"],
      [at(7), "on"], [at(5.5), "off"],
    ]),
    weatherHistory,
  ];

  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/appliance_detail")) {
      const payload = structuredClone(apiPayload(url.pathname));
      payload.detail.display_name = "Basement Sump Pump";
      payload.detail.appliance_profile = "sump_pump";
      delete payload.detail.hvac_efficiency;
      payload.detail.sump_driver_context = {
        default_hours: 720,
        period_hours: [24, 168, 720],
        rain_response_window_minutes: 120,
        pump_activity_entity_id: "sensor.sump_activity",
        compressor_activity_entity_ids: ["sensor.compressor_activity"],
        blower_activity_entity_ids: ["sensor.blower_activity"],
        rain_intensity_entity_id: "",
        rain_entity_id: "binary_sensor.rain",
        humidity_entity_id: "weather.home",
      };
      payload.history = {
        entities: ["sensor.sump_power"],
        entity_series: [{ entity_id: "sensor.sump_power", unit: "W" }],
        default_hours: 720,
        period_hours: [24, 168, 720],
      };
      await route.fulfill({ json: payload });
      return true;
    }
    if (url.pathname.includes("/history/period")) {
      const requested = url.searchParams.get("filter_entity_id") || "";
      if (requested.includes("sensor.sump_activity")) {
        const start = Date.parse(decodeURIComponent(url.pathname.split("/").at(-1)));
        const end = Date.parse(url.searchParams.get("end_time"));
        driverHistorySpans.push(Math.round((end - start) / hour));
      }
      if (requested.includes("weather.home")) {
        weatherAttributeFlags.push(url.searchParams.get("significant_changes_only"));
      }
      const requestedEntities = new Set(requested.split(","));
      const requestedDriverHistory = driverHistory.filter((series) => requestedEntities.has(series[0]?.entity_id));
      await route.fulfill({
        json: requestedDriverHistory.length
          ? requestedDriverHistory
          : [[{
            entity_id: "sensor.sump_power",
            state: "0",
            last_changed: at(24),
          }, {
            entity_id: "sensor.sump_power",
            state: "700",
            last_changed: at(12),
          }]],
      });
      return true;
    }
    return false;
  });

  const panel = await openPanel(page, "?appliance_detail=1&circuit_id=sump");
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();
  const drivers = panel.locator("[data-sump-driver-history]");

  await expect(drivers).toBeVisible();
  await expect(drivers).toContainText("Rain 1 of 4 cycles");
  await expect(drivers).toContainText("HVAC + humidity 1 of 4 cycles");
  await expect(drivers).toContainText("Combined 1 of 4 cycles");
  await expect(drivers).toContainText("Unexplained 1 of 4 cycles");
  await expect(drivers).toContainText("Learned humidity baseline 50%");
  await expect(drivers).toContainText("Rain uses on/off history; accumulation unavailable.");
  await expect(drivers.locator('[data-sump-cycle-category="rain"]')).toHaveCount(1);
  await expect(drivers.locator('[data-sump-cycle-category="hvac_humidity"]')).toHaveCount(1);
  await expect(drivers.locator('[data-sump-cycle-category="combined"]')).toHaveCount(1);
  await expect(drivers.locator('[data-sump-cycle-category="unexplained"]')).toHaveCount(1);
  await expect(drivers.locator('[data-sump-cycle-category="combined"] title')).toContainText("Blower support: yes");
  await expect(drivers.locator('[data-sump-driver-band="compressor"]')).toHaveCount(17);
  await expect(drivers.locator('[data-sump-driver-band="blower"]')).toHaveCount(1);
  expect(weatherAttributeFlags).toContain("0");

  await panel.locator('[data-appliance-history-graph-zoom="0.5"]').click();
  await expect.poll(() => drivers.locator("svg.chart").evaluate((chart) => (
    Math.round((Number(chart.dataset.chartEnd) - Number(chart.dataset.chartStart)) / 3_600_000)
  ))).toBe(168);
  await panel.locator('[data-appliance-history-period="24"]').click();
  await expect.poll(() => driverHistorySpans.at(-1)).toBe(26);
  await panel.locator('[data-appliance-history-graph-zoom="2"]').click();
  await expect.poll(() => driverHistorySpans.at(-1)).toBe(170);
  const rainLayer = drivers.locator('[data-sump-driver-layer="rain"]');
  await rainLayer.click();
  await expect(rainLayer).toHaveAttribute("aria-pressed", "false");
  await expect(drivers.locator("[data-sump-rain-bar]")).toHaveCount(0);
  await toHaveNoViolations(page);
});

test("Sump Pump rain calculation converts inches and keeps partial history unknown", async ({ page }) => {
  await mockPanelApi(page);
  await openPanel(page, "?appliance_detail=1&circuit_id=kitchen");

  const result = await page.evaluate(() => {
    const row = (entityId, time, state, attributes = {}) => ({
      entity_id: entityId,
      state,
      attributes,
      last_changed: new Date(time).toISOString(),
    });
    const context = {
      pump_activity_entity_id: "sensor.pump",
      compressor_activity_entity_ids: ["sensor.missing_compressor"],
      blower_activity_entity_ids: [],
      rain_intensity_entity_id: "sensor.rain_rate",
      rain_entity_id: "binary_sensor.rain",
      humidity_entity_id: "sensor.humidity",
      rain_response_window_minutes: 0,
    };
    const pump = [[
      row("sensor.pump", 1_000, "Running"),
      row("sensor.pump", 2_000, "Idle"),
    ]];
    const missingCompressor = window.__panel._analyzeSumpDriverHistory([
      ...pump,
      [row("binary_sensor.rain", 0, "off")],
    ], { ...context, rain_intensity_entity_id: "" }, 0, 3_000);
    const unavailableCompressor = window.__panel._analyzeSumpDriverHistory([
      ...pump,
      [
        row("sensor.missing_compressor", 0, "Idle"),
        row("sensor.missing_compressor", 1_500, "Unavailable"),
      ],
      [row("binary_sensor.rain", 0, "off")],
    ], { ...context, rain_intensity_entity_id: "" }, 0, 3_000);
    const unavailableBlower = window.__panel._analyzeSumpDriverHistory([
      ...pump,
      [row("sensor.blower", 0, "Unavailable")],
      [row("binary_sensor.rain", 0, "off")],
    ], {
      ...context,
      compressor_activity_entity_ids: [],
      blower_activity_entity_ids: ["sensor.blower"],
      rain_intensity_entity_id: "",
    }, 0, 3_000);
    const unsupportedRainUnit = window.__panel._analyzeSumpDriverHistory([
      ...pump,
      [row("sensor.rain_rate", 0, "1", { unit_of_measurement: "mm" })],
      [row("binary_sensor.rain", 0, "on")],
    ], { ...context, compressor_activity_entity_ids: [] }, 0, 3_000);
    const partialNumericRain = window.__panel._analyzeSumpDriverHistory([
      ...pump,
      [row("sensor.rain_rate", 1_500, "1", { unit_of_measurement: "mm/h" })],
      [row("binary_sensor.rain", 0, "on")],
    ], { ...context, compressor_activity_entity_ids: [] }, 0, 3_000);
    const preWindowCycles = window.__panel._analyzeSumpDriverHistory([
      [row("sensor.pump", 0, "Running"), row("sensor.pump", 1_000, "Idle")],
    ], {
      ...context,
      compressor_activity_entity_ids: [],
      rain_intensity_entity_id: "",
      rain_entity_id: "",
    }, 2_000, 3_000).cycles.length;
    return {
    inches: window.__panel._sumpRainAccumulation([
      { time: 0, state: "1" },
      { time: 3_600_000, state: "0" },
    ], 0, 7_200_000, 25.4),
    missingNumeric: window.__panel._sumpRainAccumulation([
      { time: 1_000, state: "0" },
    ], 0, 2_000, 1),
    missingBinary: window.__panel._sumpBinaryRain([
      { time: 1_000, state: "off" },
    ], 0, 2_000),
    missingBinaryGap: window.__panel._sumpBinaryRain([
      { time: 0, state: "off" },
      { time: 1_000, state: "unavailable" },
    ], 0, 2_000),
    observedBinary: window.__panel._sumpBinaryRain([
      { time: 1_000, state: "on" },
    ], 0, 2_000),
    weatherRainValue: window.__panel._sumpRainValue({
      state: "rainy",
      attributes: { precipitation: 0.5, precipitation_unit: "in/h" },
    }),
    weatherRainState: window.__panel._sumpBinaryRain([
      { time: 0, state: "rainy" },
    ], 0, 2_000),
    weatherSunnyState: window.__panel._sumpBinaryRain([
      { time: 0, state: "sunny" },
    ], 0, 2_000),
    missingHumidity: window.__panel._sumpHumidityMedian([
      { time: 0, state: "sunny", attributes: { humidity: 50 } },
      { time: 1_000, state: "unavailable", attributes: {} },
    ], 0, 2_000),
    interruptedCycles: window.__panel._sumpActivityIntervals([
      { time: 0, state: "Running" },
      { time: 1_000, state: "Unavailable" },
      { time: 2_000, state: "Idle" },
    ], 3_000, true).length,
      fallbackStopCycles: window.__panel._sumpActivityIntervals([
        { time: 0, state: "Running" },
        { time: 1_000, state: "On" },
      ], 2_000, true).length,
      missingCompressorCategory: missingCompressor.cycles[0].category,
      unavailableCompressorCategory: unavailableCompressor.cycles[0].category,
      unavailableBlowerSupport: unavailableBlower.cycles[0].blower,
      unsupportedRainUnit: {
        category: unsupportedRainUnit.cycles[0].category,
        source: unsupportedRainUnit.rainSource,
      },
      partialNumericRain: {
        category: partialNumericRain.cycles[0].category,
        fallback: partialNumericRain.cycles[0].rainFallback,
      },
      preWindowCycles,
    };
  });

  expect(result).toEqual({
    inches: 25.4,
    missingNumeric: null,
    missingBinary: null,
    missingBinaryGap: null,
    observedBinary: true,
    weatherRainValue: 0.5,
    weatherRainState: true,
    weatherSunnyState: false,
    missingHumidity: null,
    interruptedCycles: 0,
    fallbackStopCycles: 0,
    missingCompressorCategory: "unclassified",
    unavailableCompressorCategory: "unclassified",
    unavailableBlowerSupport: null,
    unsupportedRainUnit: { category: "rain", source: "binary" },
    partialNumericRain: { category: "rain", fallback: true },
    preWindowCycles: 0,
  });
});

test("Appliance Detail keeps HVAC runtime independent of temperature units", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?appliance_detail=1&circuit_id=kitchen");
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();
  await page.evaluate(() => {
    window.__panel._hass.config.unit_system = { temperature: "°C" };
    window.__panel._render();
  });
  const efficiency = panel.locator("[data-hvac-efficiency]");

  await expect(efficiency).toContainText("50 min");
  await expect(efficiency).toContainText("62.5 min");
  await expect(efficiency).toContainText("35°C");
  await expect(efficiency).not.toContainText("°F");
});

test("Appliance Detail omits unavailable HVAC efficiency metrics", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/appliance_detail")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.detail.hvac_efficiency = {
      status: "learning",
      summary_score: null,
      trend: null,
      threshold_pct: 25,
      learning: {
        reference_count: 2,
        recent_count: 0,
        required_reference: 50,
        required_recent: 5,
      },
      heating: [{
        thermostat_entity_id: "climate.upstairs",
        thermostat_name: "Upstairs",
        status: "learning",
        score: null,
        baseline_runtime_minutes: null,
        recent_runtime_minutes: null,
        outdoor_temperature_f: null,
        attribution: "direct",
        supporting_blower_ids: [],
      }],
      cooling: [],
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?appliance_detail=1&circuit_id=kitchen");
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();
  const efficiency = panel.locator("[data-hvac-efficiency]");

  await expect(efficiency).toContainText("Upstairs");
  await expect(efficiency).not.toContainText("2 of 50 reference core days · 0 of 5 recent core days");
  await expect(efficiency).not.toContainText("0 / 100");
  await expect(efficiency).not.toContainText("0 min/°F");
  await expect(efficiency).not.toContainText("Outdoor: 0°F");
  await expect(efficiency.locator('.hvac-efficiency-gauge[data-hvac-learning="true"]')).toHaveCount(1);
  await expect(efficiency.locator(".hvac-efficiency-score .muted")).toHaveCount(0);
});

test("NILM lane tabs support keyboard navigation", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  const needsReview = panel.locator('[data-nilm-lane="needs_review"]');
  await needsReview.focus();
  await needsReview.press("ArrowRight");
  const assigned = panel.locator('[data-nilm-lane="assigned"]');
  await expect(assigned).toBeFocused();
  await expect(assigned).toHaveAttribute("aria-selected", "true");
});


test("NILM ambiguity audit is absent when no completed uncertain evidence exists", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await expect(panel.locator("[data-nilm-ambiguity-audit]")).toHaveCount(0);
});


test("NILM ambiguity audit is neutral, bounded, and focuses without editing", async ({ page }) => {
  let collectionRequests = 0;
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  const groupId = "amb-group-assignment";
  const boundaryGroupId = "amb-group-boundary";
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      collectionRequests += 1;
      expect(url.searchParams.get("collection")).toBe("ambiguous_sessions");
      expect(url.searchParams.get("limit")).toBe("20");
      if (url.searchParams.get("group_id") === boundaryGroupId) {
        await route.fulfill({ json: {
          status: "ok",
          total_count: 1,
          returned_count: 1,
          truncated: false,
          next_cursor: null,
          items: [{
            session_id: "ambiguous-boundary",
            group_id: boundaryGroupId,
            start: "2026-07-13T15:00:00Z",
            end: "2026-07-13T15:10:00Z",
            duration_seconds: 600,
            median_power_w: 900,
            estimated_energy_kwh: 0.15,
            ambiguous: true,
            ambiguity_category: "stop_boundary_conflict",
            ambiguity_reason_codes: ["stop_boundary_conflict"],
            candidate_explanations: [],
            safe_actions: ["open_on_graph", "create_manual_interval"],
          }],
        } });
        return true;
      }
      expect(url.searchParams.get("group_id")).toBeNull();
      await route.fulfill({ json: {
        status: "ok",
        total_count: 21,
        returned_count: 20,
        truncated: true,
        next_cursor: "opaque-cursor",
        items: [
          {
            session_id: "ambiguous-2",
            group_id: groupId,
            start: "2026-07-13T17:00:00Z",
            end: "2026-07-13T17:25:00Z",
            on_edge_id: "on-2",
            off_edge_id: "off-2",
            duration_seconds: 1500,
            median_power_w: 900,
            estimated_energy_kwh: 0.375,
            ambiguous: true,
            ambiguity_category: "assignment_candidate_conflict",
            ambiguity_reason_codes: ["assignment_candidate_conflict"],
            candidate_explanations: [
              {
                candidate_id: "assignment-dryer",
                candidate_kind: "assignment",
                assignment_id: "dryer",
                signature_fingerprint: "signature-dryer",
                total_score: 0.92,
                score_margin_from_best: 0,
                reason_code: "assignment_candidate_conflict",
                display_label: "Dryer",
              },
              {
                candidate_id: "assignment-ev",
                candidate_kind: "assignment",
                assignment_id: "ev",
                signature_fingerprint: "signature-ev",
                total_score: 0.9,
                score_margin_from_best: 0.02,
                reason_code: "assignment_candidate_conflict",
                display_label: "EV charger",
              },
            ],
            safe_actions: ["open_on_graph", "create_manual_interval"],
          },
          {
            session_id: "ambiguous-1",
            group_id: groupId,
            start: "2026-07-13T16:00:00Z",
            end: "2026-07-13T16:20:00Z",
            duration_seconds: 1200,
            median_power_w: 900,
            estimated_energy_kwh: 0.3,
            ambiguous: true,
            ambiguity_category: "assignment_candidate_conflict",
            ambiguity_reason_codes: ["assignment_candidate_conflict"],
            candidate_explanations: [],
            safe_actions: ["open_on_graph", "create_manual_interval"],
          },
          ...Array.from({ length: 18 }, (_, index) => ({
            session_id: `ambiguous-extra-${index}`,
            group_id: groupId,
            start: "2026-07-13T15:00:00Z",
            end: "2026-07-13T15:10:00Z",
            duration_seconds: 600,
            median_power_w: 900,
            estimated_energy_kwh: 0.15,
            ambiguous: true,
            ambiguity_category: "assignment_candidate_conflict",
            ambiguity_reason_codes: ["assignment_candidate_conflict"],
            candidate_explanations: [],
            safe_actions: ["open_on_graph", "create_manual_interval"],
          })),
        ],
      } });
      return true;
    }
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T16:50:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T17:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T17:25:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      entities: ["sensor.mains_power"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      max_hours: 24,
    };
    payload.ambiguity_audit = {
      total_count: 21,
      requires_action: false,
      collapsed_by_default: true,
      group_count: 2,
      group_preview: [
        {
          group_id: groupId,
          category: "assignment_candidate_conflict",
          candidate_labels: ["Dryer", "EV charger"],
          occurrence_count: 20,
          latest_at: "2026-07-13T17:25:00Z",
        },
        {
          group_id: boundaryGroupId,
          category: "stop_boundary_conflict",
          candidate_labels: [],
          occurrence_count: 1,
          latest_at: "2026-07-13T15:10:00Z",
        },
      ],
      group_preview_truncated: false,
      fetch_path: `${collectionPath}?collection=ambiguous_sessions&circuit_id=mains`,
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  const audit = panel.locator("[data-nilm-ambiguity-audit]");
  const toggle = audit.locator("[data-nilm-ambiguity-toggle]");

  await expect(audit).toBeVisible();
  await expect(audit).toContainText("21 events could not be identified confidently");
  await expect(audit).toContainText("No action is required");
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await expect(toggle).toHaveAttribute(
    "aria-describedby",
    "nilm_ambiguity_audit_summary nilm_ambiguity_audit_no_action",
  );
  await expect(audit.locator("[data-nilm-ambiguity-content]")).toBeHidden();
  await expect(audit.locator("[data-nilm-session-action], [data-nilm-assignment-action]")).toHaveCount(0);

  await toggle.click();
  await expect.poll(() => collectionRequests).toBe(1);
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expect(audit.locator("[data-nilm-ambiguity-live]")).toContainText("loaded");
  const group = audit.locator(`[data-nilm-ambiguity-group="${groupId}"]`);
  await expect(group).toContainText("Dryer");
  await expect(group).toContainText("20 occurrences");
  await group.click();
  expect(collectionRequests).toBe(1);

  const occurrence = audit.locator('[data-nilm-ambiguity-occurrence="ambiguous-2"]');
  await expect(occurrence).toBeVisible();
  await expect(occurrence).toContainText("EV charger");
  await expect(occurrence.locator("[data-nilm-ambiguity-open-graph]")).toBeVisible();
  await expect(occurrence.locator("[data-nilm-ambiguity-create-interval]")).toBeVisible();
  await expect(occurrence.locator("[data-nilm-apply-decision], [data-nilm-session-action]")).toHaveCount(0);

  const boundaryGroup = audit.locator(`[data-nilm-ambiguity-group="${boundaryGroupId}"]`);
  await boundaryGroup.click();
  await expect(audit.locator('[data-nilm-ambiguity-occurrence="ambiguous-boundary"]')).toBeVisible();
  await expect.poll(() => collectionRequests).toBe(2);

  const openOnGraph = occurrence.locator("[data-nilm-ambiguity-open-graph]");
  await openOnGraph.click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  await expect(occurrence).toHaveAttribute("data-nilm-selected", "true");
  await expect(panel.locator('[data-nilm-ambiguity-open-graph][data-nilm-ambiguity-session-id="ambiguous-2"]')).toBeFocused();
  await expect(panel.locator('.nilm-session-band[data-nilm-selected="true"]')).toHaveAttribute(
    "data-nilm-session-start",
    "2026-07-13T17:00:00Z",
  );
  await occurrence.locator("[data-nilm-ambiguity-create-interval]").click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toBeVisible();
  await expect(panel.locator('[data-nilm-label-interval-input="start"]')).toHaveValue(/2026-07-13T17:00/);
  expect(collectionRequests).toBe(2);

  await page.setViewportSize({ width: 390, height: 844 });
  expect(await audit.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await toHaveNoViolations(page);
});


test("NILM evidence quality and provenance remain bounded and accessible", async ({ page }) => {
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  const recent = {
    ...structuredClone(apiPayload("/api/circuitsetup_energy_analyzer/nilm_workspace").sessions[0]),
    session_id: "recent-session",
    start: "2026-07-13T18:00:00Z",
    end: "2026-07-13T18:30:00Z",
  };
  const older = {
    ...recent,
    session_id: "older-session",
    start: "2026-07-13T16:00:00Z",
    end: "2026-07-13T16:30:00Z",
  };
  let pageRequests = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      pageRequests += 1;
      expect(url.searchParams.get("collection")).toBe("sessions");
      expect(url.searchParams.get("cursor")).toBe("session-cursor");
      expect(url.searchParams.get("limit")).toBe("20");
      await route.fulfill({ json: {
        status: "ok",
        items: [older],
        total_count: 2,
        returned_count: 1,
        truncated: false,
        next_cursor: null,
      } });
      return true;
    }
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.sessions = [recent];
    payload.collection_meta = {
      sessions: {
        total_count: 2,
        returned_count: 1,
        truncated: true,
        next_cursor: "session-cursor",
      },
    };
    payload.signatures[0].estimate_quality = [
      {
        window: "today",
        status: "complete",
        runtime_minutes: 0,
        energy_kwh: 0,
        requested_start: "2026-07-13T00:00:00Z",
        requested_end: "2026-07-13T18:30:00Z",
        coverage_start: "2026-07-13T04:00:00Z",
        coverage_end: "2026-07-13T18:30:00Z",
        coverage_days: 0.604,
        included_session_count: 0,
        excluded_session_count: 0,
        energy_source: "measured",
        power_coverage: 0,
        longest_trace_gap_seconds: 0,
        retention_truncated: false,
      },
      {
        window: "7_days",
        status: "partial_history",
        runtime_minutes: 125,
        energy_kwh: 1.2,
        included_session_count: 2,
        excluded_session_count: 1,
        energy_source: "partial",
        power_coverage: 0.92,
        retention_truncated: true,
      },
      {
        window: "30_days",
        status: "ambiguous",
        runtime_minutes: 0,
        energy_kwh: 0,
        included_session_count: 0,
        excluded_session_count: 1,
        energy_source: "unavailable",
        power_coverage: null,
        retention_truncated: false,
      },
    ];
    payload.signatures.push({
      signature_id: "unknown-empty-signature",
      display_label: "Unknown",
      estimate_quality: [{
        window: "30_days",
        status: "ambiguous",
        runtime_minutes: 0,
        energy_kwh: 0,
        included_session_count: 0,
        excluded_session_count: 4,
        energy_source: "unavailable",
        power_coverage: null,
        retention_truncated: false,
      }],
    });
    payload.signatures.push({
      signature_id: "legacy-signature",
      display_label: "Legacy estimate",
      estimate_quality: [{
        window: "30_days",
        status: "legacy_unverified",
        runtime_minutes: null,
        energy_kwh: null,
        included_session_count: 0,
        excluded_session_count: 0,
        energy_source: "estimated",
        power_coverage: null,
        retention_truncated: false,
      }],
    });
    payload.known_load_attributions = [{
      attribution_id: "attribution-1",
      timestamp: "2026-07-13T18:00:00Z",
      aggregate_edge_id: "aggregate-edge-1",
      aggregate_delta_w: 1204,
      explained_delta_w: 1006,
      residual_delta_w: 198,
      known_circuit_ids: ["Dryer"],
      selection_method: "global_assignment",
      compound: false,
      time_offsets_s: [1.8],
      topology_statuses: ["consistent"],
      rejected_candidate_summaries: [{
        known_circuit_id: "Pool pump",
        topology_status: "rejected",
        selection_status: "rejected",
      }],
    }, {
      attribution_id: "attribution-empty",
      timestamp: "2026-07-13T18:05:00Z",
      aggregate_edge_id: "aggregate-empty",
      aggregate_delta_w: 0,
      explained_delta_w: 0,
      residual_delta_w: 0,
      known_load_labels: ["Unknown"],
      selection_method: "unattributed",
      compound: false,
      rejected_candidate_summaries: [],
    }];
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await page.evaluate(() => {
    window.__panel._nilmFocusedInterval = {
      start: Date.parse("2026-07-13T18:00:00Z"),
      end: Date.parse("2026-07-13T18:30:00Z"),
    };
    window.__panel._render();
  });
  const loadMore = panel.locator("[data-nilm-load-more-sessions]");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  await expect(panel.locator("[data-nilm-session-page-status]")).toContainText("Showing 1 of 2 sessions.");
  await loadMore.click();
  await expect.poll(() => pageRequests).toBe(1);
  await expect(panel.locator("[data-nilm-session-page-status]")).toContainText("Showing 2 of 2 sessions.");
  await expect.poll(() => page.evaluate(() => ({
    sessions: window.__panel._nilmWorkspace.sessions.map((item) => item.session_id),
    focus: window.__panel._nilmFocusedInterval,
  }))).toEqual({
    sessions: ["recent-session", "older-session"],
    focus: {
      start: Date.parse("2026-07-13T18:00:00Z"),
      end: Date.parse("2026-07-13T18:30:00Z"),
    },
  });

  const evidence = panel.locator("[data-nilm-evidence-details]");
  await evidence.locator("summary").first().click();
  await expect(evidence.locator('[data-nilm-estimate-quality-window="today"]')).toContainText("Complete");
  await expect(evidence.locator('[data-nilm-estimate-quality-window="7_days"]')).toContainText("Partial history");
  await expect(evidence).not.toContainText("Ambiguous");
  await expect(evidence.locator('[data-nilm-estimate-quality-window="30_days"]')).toHaveCount(1);
  await expect(evidence.getByRole("heading", { name: "Estimate quality for Unknown", exact: true })).toHaveCount(0);
  await expect(evidence.locator("[data-nilm-known-load-attribution]")).toHaveCount(1);
  await expect(evidence).toContainText("Legacy estimate");
  await expect(evidence).toContainText("Requested range");
  await expect(evidence).toContainText("Actual retained coverage range");
  await expect(evidence).toContainText("0 kWh");
  await expect(evidence).toContainText("0%");
  await expect(evidence.locator("[data-nilm-conservation-check]")).toContainText(
    "Conservation check: +1,204 W = +1,006 W + +198 W",
  );
  await expect(evidence).toContainText("Rejected candidate: Pool pump (Topology rejected)");

  await page.setViewportSize({ width: 390, height: 844 });
  await evidence.scrollIntoViewIfNeeded();
  expect(await evidence.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await toHaveNoViolations(page);
});


test("Secondary details is a persistent native disclosure", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  const secondaryDetails = panel.locator("[data-nilm-secondary-collections]");
  const summary = secondaryDetails.locator(":scope > summary");

  await expect(secondaryDetails).toHaveJSProperty("tagName", "DETAILS");
  await expect(secondaryDetails).not.toHaveAttribute("open");
  await summary.focus();
  await summary.press("Space");
  await expect(secondaryDetails).toHaveJSProperty("open", true);

  await panel.locator('[data-nilm-lane="assigned"]').click();
  await panel.locator('[data-nilm-lane="needs_review"]').click();
  await expect(secondaryDetails).toHaveJSProperty("open", true);

  await page.evaluate(() => {
    history.pushState({}, "", `${location.pathname}?nilm_workspace=1&circuit_id=secondary`);
  });
  await expect.poll(() => page.evaluate(() => window.__panel._loadedRouteKey))
    .toContain("circuit_id=secondary");
  await expect(secondaryDetails).not.toHaveAttribute("open");
  await toHaveNoViolations(page);
});

test("deep-linked NILM exact items keep ambiguity audit-only", async ({ page }) => {
  const itemPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/item";
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  const exactRequests = [];
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === itemPath) {
      const kind = url.searchParams.get("kind");
      const id = url.searchParams.get("id");
      exactRequests.push({ kind, id });
      if (kind === "session" && id === "older-session") {
        await route.fulfill({ json: {
          status: "ok",
          kind,
          item: {
            session_id: "older-session",
            start: "2026-07-13T16:00:00Z",
            end: "2026-07-13T16:30:00Z",
          },
          focus: {
            start: "2026-07-13T16:00:00Z",
            end: "2026-07-13T16:30:00Z",
          },
          safe_actions: [],
        } });
        return true;
      }
      if (kind === "ambiguous_session") {
        await route.fulfill({ json: {
          status: "ok",
          kind,
          item: {
            session_id: "ambiguous-only",
            group_id: "ambiguous-direct-group",
            start: "2026-07-13T17:00:00Z",
            end: "2026-07-13T17:20:00Z",
            ambiguity_category: "assignment_candidate_conflict",
            safe_actions: ["open_on_graph", "create_manual_interval"],
          },
          focus: {
            start: "2026-07-13T17:00:00Z",
            end: "2026-07-13T17:20:00Z",
          },
          safe_actions: ["open_on_graph"],
        } });
        return true;
      }
      await route.fulfill({ json: { status: "not_found", kind, item: null, focus: null, safe_actions: [] } });
      return true;
    }
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (url.pathname === collectionPath) {
      await route.fulfill({ json: { status: "ok", items: [], total_count: 1, returned_count: 0, truncated: false, next_cursor: null } });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    payload.sessions = [{
      ...payload.sessions[0],
      session_id: "recent-session",
      start: "2026-07-13T18:00:00Z",
      end: "2026-07-13T18:30:00Z",
    }];
    payload.collection_meta = {
      sessions: { total_count: 2, returned_count: 1, truncated: true, next_cursor: "session-cursor" },
    };
    payload.ambiguity_audit = {
      total_count: 1,
      requires_action: false,
      collapsed_by_default: true,
      group_count: 1,
      group_preview: [{
        group_id: "ambiguous-direct-group",
        category: "assignment_candidate_conflict",
        occurrence_count: 1,
        latest_at: "2026-07-13T17:20:00Z",
      }],
      group_preview_truncated: false,
      fetch_path: `${collectionPath}?collection=ambiguous_sessions&circuit_id=mains`,
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const sessionPanel = await openPanel(
    page,
    "?nilm_workspace=1&circuit_id=mains&session_id=older-session",
  );
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T16:00:00Z"),
    end: Date.parse("2026-07-13T16:30:00Z"),
  });
  await expect(sessionPanel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => window.__panel._nilmWorkspace.sessions.map((item) => item.session_id)))
    .toEqual(["recent-session"]);

  const ambiguousPanel = await openPanel(
    page,
    "?nilm_workspace=1&circuit_id=mains&ambiguous_session_id=ambiguous-only",
  );
  const audit = ambiguousPanel.locator("[data-nilm-ambiguity-audit]");
  const occurrence = audit.locator('[data-nilm-ambiguity-occurrence="ambiguous-only"]');
  await expect(ambiguousPanel.locator("[data-nilm-secondary-collections]")).toHaveAttribute("open", "");
  await expect(audit.locator("[data-nilm-ambiguity-toggle]")).toHaveAttribute("aria-expanded", "true");
  await expect(occurrence).toBeVisible();
  await expect(occurrence.locator("[data-nilm-ambiguity-open-graph]")).toBeVisible();
  await expect(occurrence.locator("[data-nilm-ambiguity-create-interval]")).toHaveCount(0);
  await expect(ambiguousPanel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  const missingPanel = await openPanel(
    page,
    "?nilm_workspace=1&circuit_id=mains&session_id=missing-session",
  );
  await expect.poll(() => exactRequests).toEqual([
    { kind: "session", id: "older-session" },
    { kind: "ambiguous_session", id: "ambiguous-only" },
    { kind: "session", id: "missing-session" },
  ]);
  await expect.poll(() => page.evaluate(() => window.__panel._nilmRouteItemError)).toBe(
    "The requested Session is no longer available.",
  );
  await expect(missingPanel.locator("[data-nilm-deep-link-feedback]")).toContainText(
    "The requested Session is no longer available.",
  );
  await toHaveNoViolations(page);
});


test("NILM ignores a stale exact-item response after a route change", async ({ page }) => {
  const itemPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/item";
  let releaseFirstItem;
  let markFirstItemStarted;
  let markFirstItemFulfilled;
  const firstItemStarted = new Promise((resolve) => { markFirstItemStarted = resolve; });
  const firstItemFulfilled = new Promise((resolve) => { markFirstItemFulfilled = resolve; });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === itemPath) {
      expect(url.searchParams.get("kind")).toBe("session");
      expect(url.searchParams.get("id")).toBe("older-session");
      const released = new Promise((resolve) => { releaseFirstItem = resolve; });
      markFirstItemStarted();
      await released;
      await route.fulfill({ json: {
        status: "ok",
        kind: "session",
        item: {
          session_id: "older-session",
          start: "2026-07-13T16:00:00Z",
          end: "2026-07-13T16:30:00Z",
        },
        focus: {
          start: "2026-07-13T16:00:00Z",
          end: "2026-07-13T16:30:00Z",
        },
        safe_actions: [],
      } });
      markFirstItemFulfilled();
      return true;
    }
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    payload.sessions = [{
      ...payload.sessions[0],
      session_id: "recent-session",
      start: "2026-07-13T18:00:00Z",
      end: "2026-07-13T18:30:00Z",
    }];
    await route.fulfill({ json: payload });
    return true;
  });

  const oldQuery = "?nilm_workspace=1&circuit_id=mains&session_id=older-session";
  await page.goto(`${HARNESS}${oldQuery}`);
  await page.waitForFunction(() => window.__panelReady === true);
  await firstItemStarted;
  await page.evaluate(() => {
    history.pushState({}, "", `${location.pathname}?nilm_workspace=1&circuit_id=mains&session_id=recent-session`);
  });
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T18:00:00Z"),
    end: Date.parse("2026-07-13T18:30:00Z"),
  });

  releaseFirstItem();
  await firstItemFulfilled;
  await expect.poll(() => page.evaluate(() => ({
    focus: window.__panel._nilmFocusedInterval,
    error: window.__panel._nilmRouteItemError,
  }))).toEqual({
    focus: {
      start: Date.parse("2026-07-13T18:00:00Z"),
      end: Date.parse("2026-07-13T18:30:00Z"),
    },
    error: "",
  });
});


test("NILM ignores a stale session page after a route change", async ({ page }) => {
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  let releasePage;
  let markPageStarted;
  let markPageFulfilled;
  const pageStarted = new Promise((resolve) => { markPageStarted = resolve; });
  const pageFulfilled = new Promise((resolve) => { markPageFulfilled = resolve; });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      expect(url.searchParams.get("collection")).toBe("sessions");
      const released = new Promise((resolve) => { releasePage = resolve; });
      markPageStarted();
      await released;
      await route.fulfill({ json: {
        status: "ok",
        items: [{
          session_id: "stale-older-session",
          start: "2026-07-13T16:00:00Z",
          end: "2026-07-13T16:30:00Z",
        }],
        total_count: 2,
        returned_count: 1,
        truncated: false,
        next_cursor: null,
      } });
      markPageFulfilled();
      return true;
    }
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    payload.sessions = [{
      ...payload.sessions[0],
      session_id: "recent-session",
      start: "2026-07-13T18:00:00Z",
      end: "2026-07-13T18:30:00Z",
    }];
    payload.collection_meta = {
      sessions: {
        total_count: 2,
        returned_count: 1,
        truncated: true,
        next_cursor: "session-cursor",
      },
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  await panel.locator("[data-nilm-load-more-sessions]").click();
  await pageStarted;
  await page.evaluate(() => {
    history.pushState({}, "", `${location.pathname}?nilm_workspace=1&circuit_id=mains&session_id=recent-session`);
  });
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T18:00:00Z"),
    end: Date.parse("2026-07-13T18:30:00Z"),
  });

  releasePage();
  await pageFulfilled;
  await expect.poll(() => page.evaluate(() => ({
    sessions: window.__panel._nilmWorkspace.sessions.map((item) => item.session_id),
    pageLoading: window.__panel._nilmSessionPageLoading,
  }))).toEqual({
    sessions: ["recent-session"],
    pageLoading: false,
  });
});


test("NILM ambiguity audit reveals additional groups without moving keyboard focus", async ({ page }) => {
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  const groupIds = [
    "amb-group-one",
    "amb-group-two",
    "amb-group-three",
    "amb-group-four",
  ];
  const fourthGroupId = groupIds[3];
  let groupSummaryRequests = 0;
  let fourthGroupRequests = 0;
  const groups = groupIds.map((groupId, index) => ({
    group_id: groupId,
    category: "assignment_candidate_conflict",
    candidate_labels: [`Candidate ${index + 1}`],
    occurrence_count: 1,
    latest_at: `2026-07-13T${String(17 - index).padStart(2, "0")}:00:00Z`,
  }));
  const item = (sessionId, groupId) => ({
    session_id: sessionId,
    group_id: groupId,
    start: "2026-07-13T16:00:00Z",
    end: "2026-07-13T16:20:00Z",
    duration_seconds: 1200,
    median_power_w: 900,
    ambiguous: true,
    ambiguity_category: "assignment_candidate_conflict",
    ambiguity_reason_codes: ["assignment_candidate_conflict"],
    candidate_explanations: [],
    safe_actions: ["open_on_graph", "create_manual_interval"],
  });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      if (url.searchParams.get("view") === "groups") {
        groupSummaryRequests += 1;
        expect(url.searchParams.get("cursor")).toBeNull();
        await route.fulfill({ json: {
          status: "ok",
          items: [],
          groups,
          total_count: 5,
          returned_count: groups.length,
          truncated: true,
          next_cursor: "groups-next-page",
        } });
        return true;
      }
      if (url.searchParams.get("group_id") === fourthGroupId) {
        fourthGroupRequests += 1;
        await route.fulfill({ json: {
          status: "ok",
          total_count: 1,
          returned_count: 1,
          truncated: false,
          next_cursor: null,
          items: [item("fourth-group-session", fourthGroupId)],
        } });
        return true;
      }
      expect(url.searchParams.get("group_id")).toBeNull();
      await route.fulfill({ json: {
        status: "ok",
        total_count: 5,
        returned_count: 1,
        truncated: true,
        next_cursor: "global-next-page",
        items: [item("first-group-session", groupIds[0])],
      } });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.ambiguity_audit = {
      total_count: 5,
      requires_action: false,
      collapsed_by_default: true,
      group_count: 5,
      group_preview: groups.slice(0, 3),
      group_preview_truncated: true,
      fetch_path: `${collectionPath}?collection=ambiguous_sessions&circuit_id=mains`,
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  const audit = panel.locator("[data-nilm-ambiguity-audit]");
  await audit.locator("[data-nilm-ambiguity-toggle]").click();
  await expect(audit.locator("[data-nilm-ambiguity-group]")).toHaveCount(3);

  const loadGroups = audit.locator("[data-nilm-ambiguity-load-groups]");
  await loadGroups.focus();
  await loadGroups.press("Enter");
  await expect.poll(() => groupSummaryRequests).toBe(1);
  await expect(audit.locator(`[data-nilm-ambiguity-group="${fourthGroupId}"]`)).toBeVisible();
  await expect(loadGroups).toContainText("Load more uncertainty groups");
  await expect(loadGroups).toBeFocused();

  await audit.locator(`[data-nilm-ambiguity-group="${fourthGroupId}"]`).click();
  await expect.poll(() => fourthGroupRequests).toBe(1);
  await expect(audit.locator('[data-nilm-ambiguity-occurrence="fourth-group-session"]')).toBeVisible();
});


test("NILM ambiguity audit clears an in-flight group-summary fetch when collapsed", async ({ page }) => {
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  let groupSummaryStarted = false;
  let releaseGroupSummary;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      if (url.searchParams.get("view") === "groups") {
        groupSummaryStarted = true;
        await new Promise((resolve) => {
          releaseGroupSummary = async () => {
            await route.fulfill({ json: {
              status: "ok",
              items: [],
              groups: [],
              total_count: 4,
              returned_count: 0,
              truncated: false,
              next_cursor: null,
            } });
            resolve();
          };
        });
        return true;
      }
      await route.fulfill({ json: {
        status: "ok",
        total_count: 4,
        returned_count: 1,
        truncated: true,
        next_cursor: "global-next-page",
        items: [{
          session_id: "first-group-session",
          group_id: "amb-group-one",
          start: "2026-07-13T16:00:00Z",
          end: "2026-07-13T16:20:00Z",
          ambiguous: true,
          safe_actions: ["open_on_graph", "create_manual_interval"],
        }],
      } });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.ambiguity_audit = {
      total_count: 4,
      requires_action: false,
      collapsed_by_default: true,
      group_count: 4,
      group_preview: [
        "one",
        "two",
        "three",
      ].map((suffix, index) => ({
        group_id: `amb-group-${suffix}`,
        category: "assignment_candidate_conflict",
        candidate_labels: [],
        occurrence_count: 1,
        latest_at: `2026-07-13T${String(17 - index).padStart(2, "0")}:00:00Z`,
      })),
      group_preview_truncated: true,
      fetch_path: `${collectionPath}?collection=ambiguous_sessions&circuit_id=mains`,
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  const audit = panel.locator("[data-nilm-ambiguity-audit]");
  const toggle = audit.locator("[data-nilm-ambiguity-toggle]");
  await toggle.click();
  await audit.locator("[data-nilm-ambiguity-load-groups]").click();
  await expect.poll(() => groupSummaryStarted).toBe(true);

  await toggle.click();
  await expect(audit.locator("[data-nilm-ambiguity-content]")).toBeHidden();
  await releaseGroupSummary();
  await page.evaluate(() => new Promise((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(resolve));
  }));
  await expect.poll(() => page.evaluate(() => (
    window.__panel._nilmAmbiguityAuditGroupSummariesLoading
  ))).toBe(false);

  await toggle.click();
  await expect(audit.locator("[data-nilm-ambiguity-load-groups]")).toBeEnabled();
});


test("NILM ambiguity audit clears an in-flight occurrence fetch when its group closes", async ({ page }) => {
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  const groupId = "amb-group-delayed-close";
  let groupRequests = 0;
  let releaseFirstGroupRequest;
  const item = {
    session_id: "fresh-after-close",
    group_id: groupId,
    start: "2026-07-13T16:00:00Z",
    end: "2026-07-13T16:20:00Z",
    ambiguous: true,
    safe_actions: ["open_on_graph", "create_manual_interval"],
  };
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      if (url.searchParams.get("group_id") === groupId) {
        groupRequests += 1;
        if (groupRequests === 1) {
          await new Promise((resolve) => {
            releaseFirstGroupRequest = async () => {
              await route.fulfill({ json: {
                status: "ok",
                total_count: 1,
                returned_count: 1,
                truncated: false,
                next_cursor: null,
                items: [item],
              } });
              resolve();
            };
          });
          return true;
        }
        await route.fulfill({ json: {
          status: "ok",
          total_count: 1,
          returned_count: 1,
          truncated: false,
          next_cursor: null,
          items: [item],
        } });
        return true;
      }
      await route.fulfill({ json: {
        status: "ok",
        total_count: 1,
        returned_count: 0,
        truncated: true,
        next_cursor: "global-next-page",
        items: [],
      } });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.ambiguity_audit = {
      total_count: 1,
      requires_action: false,
      collapsed_by_default: true,
      group_count: 1,
      group_preview: [{
        group_id: groupId,
        category: "assignment_candidate_conflict",
        candidate_labels: [],
        occurrence_count: 1,
        latest_at: "2026-07-13T16:20:00Z",
      }],
      group_preview_truncated: false,
      fetch_path: `${collectionPath}?collection=ambiguous_sessions&circuit_id=mains`,
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  const audit = panel.locator("[data-nilm-ambiguity-audit]");
  await audit.locator("[data-nilm-ambiguity-toggle]").click();
  const group = audit.locator(`[data-nilm-ambiguity-group="${groupId}"]`);
  await group.click();
  await expect.poll(() => groupRequests).toBe(1);

  await group.click();
  await releaseFirstGroupRequest();
  await page.evaluate(() => new Promise((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(resolve));
  }));
  await expect.poll(() => page.evaluate(() => Boolean(
    window.__panel._nilmAmbiguityAuditGroupResults.get("amb-group-delayed-close")?.loading,
  ))).toBe(false);

  await group.click();
  await expect.poll(() => groupRequests).toBe(2);
  await expect(audit.locator('[data-nilm-ambiguity-occurrence="fresh-after-close"]')).toBeVisible();
});


test("NILM ambiguity audit loads further bounded occurrence pages", async ({ page }) => {
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  const groupId = "amb-group-paged";
  let groupPageRequests = 0;
  const item = (index) => ({
    session_id: `paged-session-${index}`,
    group_id: groupId,
    start: "2026-07-13T16:00:00Z",
    end: "2026-07-13T16:20:00Z",
    duration_seconds: 1200,
    median_power_w: 900,
    ambiguous: true,
    ambiguity_category: "assignment_candidate_conflict",
    ambiguity_reason_codes: ["assignment_candidate_conflict"],
    candidate_explanations: [],
    safe_actions: ["open_on_graph", "create_manual_interval"],
  });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      if (url.searchParams.get("group_id") === groupId) {
        groupPageRequests += 1;
        const cursor = url.searchParams.get("cursor");
        expect(cursor).toBe(groupPageRequests === 1 ? null : "group-page-two");
        const items = groupPageRequests === 1
          ? Array.from({ length: 20 }, (_, index) => item(index))
          : [item(20)];
        await route.fulfill({ json: {
          status: "ok",
          total_count: 21,
          returned_count: items.length,
          truncated: groupPageRequests === 1,
          next_cursor: groupPageRequests === 1 ? "group-page-two" : null,
          items,
        } });
        return true;
      }
      await route.fulfill({ json: {
        status: "ok",
        total_count: 21,
        returned_count: 1,
        truncated: true,
        next_cursor: "global-next-page",
        items: [item(0)],
      } });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.ambiguity_audit = {
      total_count: 21,
      requires_action: false,
      collapsed_by_default: true,
      group_count: 1,
      group_preview: [{
        group_id: groupId,
        category: "assignment_candidate_conflict",
        candidate_labels: ["Dryer", "EV charger"],
        occurrence_count: 21,
        latest_at: "2026-07-13T16:20:00Z",
      }],
      group_preview_truncated: false,
      fetch_path: `${collectionPath}?collection=ambiguous_sessions&circuit_id=mains`,
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  const audit = panel.locator("[data-nilm-ambiguity-audit]");
  await audit.locator("[data-nilm-ambiguity-toggle]").click();
  await audit.locator(`[data-nilm-ambiguity-group="${groupId}"]`).click();
  await expect.poll(() => groupPageRequests).toBe(1);

  const loadOccurrences = audit.locator(`[data-nilm-ambiguity-load-occurrences="${groupId}"]`);
  await expect(loadOccurrences).toBeVisible();
  await loadOccurrences.click();
  await expect.poll(() => groupPageRequests).toBe(2);
  await expect(audit.locator('[data-nilm-ambiguity-occurrence="paged-session-20"]')).toBeVisible();
  await expect(loadOccurrences).toHaveCount(0);
});


test("NILM ambiguity audit drops a stale group response after a route change", async ({ page }) => {
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  const loadedGroupId = "amb-group-loaded";
  const delayedGroupId = "amb-group-delayed";
  let delayedGroupStarted = false;
  let releaseDelayedGroup;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      if (url.searchParams.get("group_id") === delayedGroupId) {
        delayedGroupStarted = true;
        await new Promise((resolve) => {
          releaseDelayedGroup = async () => {
            await route.fulfill({ json: {
              status: "ok",
              total_count: 1,
              returned_count: 1,
              truncated: false,
              next_cursor: null,
              items: [{
                session_id: "stale-group-session",
                group_id: delayedGroupId,
                start: "2026-07-13T16:00:00Z",
                end: "2026-07-13T16:20:00Z",
                ambiguous: true,
                safe_actions: ["open_on_graph", "create_manual_interval"],
              }],
            } });
            resolve();
          };
        });
        return true;
      }
      await route.fulfill({ json: {
        status: "ok",
        total_count: 2,
        returned_count: 1,
        truncated: true,
        next_cursor: "opaque-cursor",
        items: [{
          session_id: "loaded-group-session",
          group_id: loadedGroupId,
          start: "2026-07-13T17:00:00Z",
          end: "2026-07-13T17:25:00Z",
          ambiguous: true,
          safe_actions: ["open_on_graph", "create_manual_interval"],
        }],
      } });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.ambiguity_audit = {
      total_count: 2,
      requires_action: false,
      collapsed_by_default: true,
      group_count: 2,
      group_preview: [
        {
          group_id: loadedGroupId,
          category: "assignment_candidate_conflict",
          occurrence_count: 1,
          latest_at: "2026-07-13T17:25:00Z",
        },
        {
          group_id: delayedGroupId,
          category: "stop_boundary_conflict",
          occurrence_count: 1,
          latest_at: "2026-07-13T16:20:00Z",
        },
      ],
      group_preview_truncated: false,
      fetch_path: `${collectionPath}?collection=ambiguous_sessions&circuit_id=mains`,
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  await panel.locator("[data-nilm-ambiguity-toggle]").click();
  await expect(panel.locator(`[data-nilm-ambiguity-group="${delayedGroupId}"]`)).toBeVisible();
  await panel.locator(`[data-nilm-ambiguity-group="${delayedGroupId}"]`).click();
  await expect.poll(() => delayedGroupStarted).toBe(true);

  await page.evaluate(() => {
    history.pushState({}, "", `${location.pathname}?nilm_workspace=1&circuit_id=secondary`);
  });
  await expect.poll(() => page.evaluate(() => window.__panel._loadedRouteKey)).toContain("circuit_id=secondary");

  await releaseDelayedGroup();
  await page.evaluate(() => new Promise((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(resolve));
  }));
  await expect.poll(() => page.evaluate(() => Boolean(
    window.__panel._nilmAmbiguityAuditGroupResults.get("amb-group-delayed")?.fetched,
  ))).toBe(false);
  await expect(panel.locator('[data-nilm-ambiguity-occurrence="stale-group-session"]')).toHaveCount(0);
});


test("NILM ambiguity audit coalesces a refresh that arrives during its reload", async ({ page }) => {
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  const initialGroupId = "amb-group-initial";
  const refreshedGroupId = "amb-group-refreshed";
  const latestGroupId = "amb-group-latest";
  let workspaceRequests = 0;
  let collectionRequests = 0;
  let delayedRefreshCollectionStarted = false;
  let releaseDelayedRefreshCollection;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      collectionRequests += 1;
      if (collectionRequests === 2) {
        delayedRefreshCollectionStarted = true;
        await new Promise((resolve) => {
          releaseDelayedRefreshCollection = async () => {
            await route.fulfill({ json: {
              status: "ok",
              total_count: 1,
              returned_count: 1,
              truncated: false,
              next_cursor: null,
              items: [],
            } });
            resolve();
          };
        });
        return true;
      }
      await route.fulfill({ json: {
        status: "ok",
        total_count: 1,
        returned_count: 1,
        truncated: false,
        next_cursor: null,
        items: [],
      } });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    workspaceRequests += 1;
    const groupId = workspaceRequests > 2
      ? latestGroupId
      : workspaceRequests > 1
        ? refreshedGroupId
        : initialGroupId;
    payload.ambiguity_audit = {
      total_count: workspaceRequests > 2 ? 2 : 1,
      requires_action: false,
      collapsed_by_default: true,
      group_count: 1,
      group_preview: [{
        group_id: groupId,
        category: "assignment_candidate_conflict",
        occurrence_count: workspaceRequests > 2 ? 2 : 1,
        latest_at: "2026-07-13T17:25:00Z",
      }],
      group_preview_truncated: false,
      fetch_path: `${collectionPath}?collection=ambiguous_sessions&circuit_id=mains`,
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  const audit = panel.locator("[data-nilm-ambiguity-audit]");
  await audit.locator("[data-nilm-ambiguity-toggle]").click();
  await expect.poll(() => collectionRequests).toBe(1);

  const firstRefresh = page.evaluate(() => window.__panel._refreshNilmWorkspaceData());
  await expect.poll(() => delayedRefreshCollectionStarted).toBe(true);
  const secondRefresh = page.evaluate(() => window.__panel._refreshNilmWorkspaceData());
  await expect.poll(() => page.evaluate(() => (
    window.__panel._nilmWorkspaceRefreshCycle?.requested
  ))).toBe(2);
  await releaseDelayedRefreshCollection();
  await Promise.all([firstRefresh, secondRefresh]);

  await expect.poll(() => workspaceRequests).toBe(3);
  await expect.poll(() => collectionRequests).toBe(3);
  await expect.poll(() => page.evaluate(() => (
    window.__panel._nilmWorkspace.ambiguity_audit.group_preview[0].group_id
  ))).toBe(latestGroupId);
  await expect(audit).toContainText("2 events could not be identified confidently");
});


test("NILM ambiguity audit refreshes cached evidence after an accepted workspace refresh", async ({ page }) => {
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  const groupId = "amb-group-refresh";
  let collectionRequests = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      collectionRequests += 1;
      const refreshed = collectionRequests > 1;
      await route.fulfill({ json: {
        status: "ok",
        total_count: 1,
        returned_count: 1,
        truncated: false,
        next_cursor: null,
        items: [{
          session_id: refreshed ? "current-ambiguous-session" : "stale-ambiguous-session",
          group_id: groupId,
          start: "2026-07-13T17:00:00Z",
          end: "2026-07-13T17:25:00Z",
          ambiguous: true,
          safe_actions: ["open_on_graph", "create_manual_interval"],
        }],
      } });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.ambiguity_audit = {
      total_count: 1,
      requires_action: false,
      collapsed_by_default: true,
      group_count: 1,
      group_preview: [{
        group_id: groupId,
        category: "assignment_candidate_conflict",
        occurrence_count: 1,
        latest_at: "2026-07-13T17:25:00Z",
      }],
      group_preview_truncated: false,
      fetch_path: `${collectionPath}?collection=ambiguous_sessions&circuit_id=mains`,
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  const audit = panel.locator("[data-nilm-ambiguity-audit]");
  await audit.locator("[data-nilm-ambiguity-toggle]").click();
  const group = audit.locator(`[data-nilm-ambiguity-group="${groupId}"]`);
  await group.click();
  await expect(audit.locator('[data-nilm-ambiguity-occurrence="stale-ambiguous-session"]')).toBeVisible();

  await page.evaluate(async () => {
    await window.__panel._refreshNilmWorkspaceData();
  });

  await expect.poll(() => collectionRequests).toBe(2);
  await expect(audit.locator('[data-nilm-ambiguity-occurrence="stale-ambiguous-session"]')).toHaveCount(0);
  await group.click();
  await expect(audit.locator('[data-nilm-ambiguity-occurrence="current-ambiguous-session"]')).toBeVisible();
});


test("NILM ambiguity audit drops a stale collection response after a route change", async ({ page }) => {
  const collectionPath = "/api/circuitsetup_energy_analyzer/nilm_workspace/collection";
  let collectionStarted = false;
  let releaseCollection;
  let workspaceRequests = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname === collectionPath) {
      collectionStarted = true;
      await new Promise((resolve) => {
        releaseCollection = async () => {
          await route.fulfill({ json: {
            status: "ok",
            total_count: 1,
            returned_count: 1,
            truncated: false,
            next_cursor: null,
            items: [{
              session_id: "stale-ambiguous-session",
              group_id: "amb-group-stale",
              start: "2026-07-13T17:00:00Z",
              end: "2026-07-13T17:25:00Z",
              ambiguous: true,
              safe_actions: ["open_on_graph", "create_manual_interval"],
            }],
          } });
          resolve();
        };
      });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    workspaceRequests += 1;
    if (workspaceRequests === 1) {
      payload.ambiguity_audit = {
        total_count: 1,
        requires_action: false,
        collapsed_by_default: true,
        group_count: 1,
        group_preview: [{
          group_id: "amb-group-stale",
          category: "assignment_candidate_conflict",
          occurrence_count: 1,
          latest_at: "2026-07-13T17:25:00Z",
        }],
        group_preview_truncated: false,
        fetch_path: `${collectionPath}?collection=ambiguous_sessions&circuit_id=mains`,
      };
    }
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  await panel.locator("[data-nilm-ambiguity-toggle]").click();
  await expect.poll(() => collectionStarted).toBe(true);
  await page.evaluate(() => {
    history.pushState({}, "", `${location.pathname}?nilm_workspace=1&circuit_id=secondary`);
  });
  await expect.poll(() => page.evaluate(() => window.__panel._loadedRouteKey)).toContain("circuit_id=secondary");

  await releaseCollection();
  await expect.poll(() => page.evaluate(() => window.__panel._nilmAmbiguityAuditItems)).toEqual([]);
  await expect(panel.locator("[data-nilm-ambiguity-audit]")).toHaveCount(0);
});


test("NILM compact review workspace uses Home Assistant surfaces", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T15:55:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T16:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T18:45:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      entities: ["sensor.mains_power"],
      source_entities: ["sensor.mains_power"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    Object.assign(payload.assignments[0], {
      feedback_evidence_score: 0.62,
      confidence_kind: "feedback_evidence",
      model_fit: null,
    });
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await page.evaluate(() => {
    const root = document.documentElement.style;
    root.setProperty("--ha-card-background", "#e5e7eb");
    root.setProperty("--divider-color", "#d8dde6");
    root.setProperty("--primary-color", "#0b6bcb");
    root.setProperty("--ha-card-border-radius", "12px");
  });

  const reviewWorkspace = panel.locator("[data-nilm-review-workspace]");
  await expect(panel.locator("[data-nilm-model-evidence]")).toHaveCount(0);
  await expect(reviewWorkspace).toHaveCount(1);
  await expect(reviewWorkspace.locator("[role=tablist]")).toHaveCount(1);
  await expect(reviewWorkspace.locator("#nilm_review_lane_panel")).toHaveCount(1);
  await expect(reviewWorkspace).toContainText(
    "Review recurring loads, assign or identify them, validate sessions or link reference sensors, then publish when the estimate is trustworthy. The graph is measured source power; appliance power and energy are estimates. Uncertain or unexplained power remains unassigned.",
  );

  await expect(panel.locator(".nilm-lane").first()).toHaveCSS(
    "background-color",
    "rgb(229, 231, 235)",
  );
  await expect(panel.locator(".nilm-review-card").first()).toHaveCSS(
    "background-color",
    "rgb(229, 231, 235)",
  );
  await expect(panel.locator(".nilm-review-card").first()).toHaveCSS(
    "border-radius",
    "12px",
  );
  await expect(panel.locator('[data-nilm-lane][aria-selected="true"]')).toBeVisible();
  await expect(panel.locator(".nilm-review-inspector")).toBeVisible();
  await expect(panel.getByRole("button", { name: "Identify appliance", exact: true })).toBeEnabled();
  const needsReview = panel.locator('[data-nilm-lane="needs_review"]');
  await needsReview.focus();
  await needsReview.press("ArrowRight");
  const assigned = panel.locator('[data-nilm-lane="assigned"]');
  await expect(assigned).toBeFocused();
  await expect(assigned).toHaveAttribute("aria-selected", "true");
  await expect(needsReview).toHaveAttribute("aria-selected", "false");
  await expect(reviewWorkspace).not.toContainText(
    "Review recurring loads, assign or identify them, validate sessions or link reference sensors, then publish when the estimate is trustworthy. The graph is measured source power; appliance power and energy are estimates. Uncertain or unexplained power remains unassigned.",
  );
  await expect(panel.getByText("Feedback evidence score: 62%")).toHaveCount(2);
  await panel.locator('[data-nilm-review-item="assignment:dishwasher"]').click();
  await expect(panel.locator("[data-nilm-review-inspector]")).toContainText("Dishwasher");
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toMatchObject({
    start: Date.parse("2026-07-13T18:00:00Z"),
    end: Date.parse("2026-07-13T18:45:00Z"),
  });
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await reviewWorkspace.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.evaluate(() => {
    const root = document.documentElement.style;
    root.removeProperty("--ha-card-background");
    root.removeProperty("--divider-color");
    root.removeProperty("--primary-color");
    root.removeProperty("--ha-card-border-radius");
  });
  await toHaveNoViolations(page);
});

test("NILM assignment inspector distinguishes missing rates from real zero rates", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator('[data-nilm-lane="assigned"]').click();
  await panel.locator('[data-nilm-review-item="assignment:dishwasher"]').click();

  const inspector = panel.locator("[data-nilm-review-inspector]");
  await expect(inspector).not.toContainText(/False positives \d+%, False negatives \d+%/);

  for (const [falsePositiveRate, falseNegativeRate] of [
    ["  ", 0],
    [0, false],
    [[], 0],
    [0, []],
    [{}, 0],
  ]) {
    await page.evaluate(({ falsePositiveRate, falseNegativeRate }) => {
      Object.assign(window.__panel._nilmWorkspace.assignments[0], {
        false_positive_rate: falsePositiveRate,
        false_negative_rate: falseNegativeRate,
      });
      window.__panel._render();
    }, { falsePositiveRate, falseNegativeRate });
    await expect(inspector).not.toContainText(/False positives \d+%, False negatives \d+%/);
  }

  await page.evaluate(() => {
    Object.assign(window.__panel._nilmWorkspace.assignments[0], {
      false_positive_rate: 0,
      false_negative_rate: 0,
    });
    window.__panel._render();
  });
  await expect(inspector).toContainText("False positives 0%, False negatives 0%");

  await page.evaluate(() => {
    Object.assign(window.__panel._nilmWorkspace.assignments[0], {
      false_positive_rate: " 0.125 ",
      false_negative_rate: 0.25,
    });
    window.__panel._render();
  });
  await expect(inspector).toContainText("False positives 13%, False negatives 25%");
});

test("NILM workspace says when an edge has no dominant leg", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.edges = [{
      timestamp: "2026-07-13T18:00:00Z",
      direction: "on",
      delta_w: 900,
      split_phase_type: "unknown",
      dominant_leg: null,
    }];
    payload.source = { source_kind: "mains" };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await expect(panel.locator("[data-nilm-secondary-collections]")).toContainText(
    "No dominant leg",
  );
});

test("NILM component graph focuses and navigates complete occurrences", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T15:55:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T16:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T16:30:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T16:55:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T17:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T17:20:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T18:45:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.assignments[0].signature_fingerprints = ["signature-1", "signature-2"];
    payload.sessions.push({
      session_id: "nilm-session-ambiguous",
      signature_fingerprint: "signature-2",
      assignment_id: "dishwasher",
      display_label: "Dishwasher",
      start: "2026-07-13T19:00:00Z",
      end: "2026-07-13T19:30:00Z",
      ambiguous: true,
    });
    payload.label_intervals[0].start = "2026-07-13T17:00:00Z";
    payload.label_intervals[0].end = "2026-07-13T17:20:00Z";
    payload.history = {
      ...payload.history,
      entities: ["sensor.mains_power"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await expect(panel.locator(".nilm-edge-marker")).toHaveCount(0);
  await panel.locator('[data-nilm-review-item="signature:signature-1"]').click();
  const controls = panel.locator("[data-nilm-occurrence-controls]");
  await expect(controls).toContainText("45m");
  await expect(panel.locator('.nilm-session-band[data-nilm-selected="true"]')).toHaveCount(1);
  await expect(panel.locator(".nilm-edge-marker")).toHaveCount(2);
  await expect(panel.locator('.nilm-session-band[data-nilm-selected="true"] title')).toContainText(
    "pairing confidence",
  );
  await expect(controls.locator('[data-nilm-occurrence-step="1"]')).toBeDisabled();

  await controls.locator('[data-nilm-occurrence-step="-1"]').click();
  await expect(controls).toContainText("30m");
  await expect(controls.locator('[data-nilm-occurrence-step="-1"]')).toBeDisabled();
  await expect(controls.locator('[data-nilm-occurrence-step="1"]')).toBeEnabled();
  await expect(panel.locator(".nilm-edge-marker")).toHaveCount(2);

  await panel.locator('[data-nilm-lane="assigned"]').click();
  await expect(panel.locator(".nilm-edge-marker")).toHaveCount(0);
  await panel.locator('[data-nilm-review-item="assignment:dishwasher"]').click();
  await expect(panel.locator('.nilm-session-band[data-nilm-selected="true"]')).toHaveAttribute(
    "data-nilm-session-start",
    "2026-07-13T18:00:00Z",
  );
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);

  await page.evaluate(() => {
    window.__panel._nilmWorkspace.sessions = window.__panel._nilmWorkspace.sessions.map((session) => ({
      ...session,
      ambiguous: true,
    }));
    window.__panel._render();
  });
  await panel.locator('[data-nilm-review-item="assignment:dishwasher"]').click();
  await expect(panel.locator('.nilm-session-band[data-nilm-selected="true"]')).toHaveAttribute(
    "data-nilm-session-start",
    "2026-07-13T17:00:00Z",
  );

  const graphWindow = await page.evaluate(() => ({ ...window.__panel._nilmGraphWindow }));
  await page.evaluate(() => {
    window.__panel._nilmWorkspace.label_intervals = [];
    window.__panel._render();
  });
  await panel.locator('[data-nilm-review-item="assignment:dishwasher"]').click();
  await expect(panel.getByText("No completed interval is available for this assignment yet.")).toBeVisible();
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toBeNull();
  await expect.poll(() => page.evaluate(() => window.__panel._nilmGraphWindow)).toEqual(graphWindow);
  await page.evaluate(() => {
    window.__panel._nilmFocusedInterval = { start: 1, end: 2 };
  });
  await page.goto(`${HARNESS}?nilm_workspace=1&circuit_id=other`);
  await page.waitForFunction(() => window.__panelReady === true);
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toBeNull();
});

test("NILM focused history failures preserve signature occurrence and interval state", async ({ page }) => {
  test.info().annotations.push(
    { type: "allow-browser-error", description: "500 http://127.0.0.1:4173/api/circuitsetup_energy_analyzer/nilm_workspace_history" },
    { type: "allow-browser-error", description: "Failed to load resource: the server responded with a status of 500" },
  );
  let failFocusedHistory = true;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      if (failFocusedHistory && url.searchParams.has("start")) {
        await route.fulfill({ status: 500, json: { message: "forced focused-history failure" } });
        return true;
      }
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "100", last_changed: "2026-07-13T15:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      start: "2026-07-13T15:00:00Z",
      end: "2026-07-13T20:00:00Z",
      hours: 5,
      max_hours: 24,
      entities: ["sensor.mains_power"],
      source_entities: ["sensor.mains_power"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=5",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=5",
    };
    await route.fulfill({ json: payload });
    return true;
  });
  await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await expect.poll(() => page.evaluate(() => (
    window.__panel._nilmWorkspaceHistorySeries.length
  ))).toBeGreaterThan(0);

  const initial = await page.evaluate(() => ({
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval ?? null,
    graphWindow: window.__panel._nilmGraphWindow,
    history: { ...window.__panel._nilmWorkspace.history },
    series: structuredClone(window.__panel._nilmWorkspaceHistorySeries),
    lastActionMessage: window.__panel._lastActionMessage,
  }));
  await page.evaluate(() => window.__panel._focusNilmSignatureOnGraph(
    "signature-1",
    { scroll: false, toggle: false },
  ));
  await expect.poll(() => page.evaluate(() => ({
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval ?? null,
    graphWindow: window.__panel._nilmGraphWindow,
    history: { ...window.__panel._nilmWorkspace.history },
    series: window.__panel._nilmWorkspaceHistorySeries,
    lastActionMessage: window.__panel._lastActionMessage,
  }))).toEqual(initial);
  await expect.poll(() => page.evaluate(() => window.__panel._nilmWorkspaceHistoryError))
    .toContain("Could not load NILM workspace history");

  failFocusedHistory = false;
  await page.evaluate(() => window.__panel._focusNilmSignatureOnGraph(
    "signature-1",
    { scroll: false, toggle: false },
  ));
  const focused = await page.evaluate(() => ({
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval ?? null,
    graphWindow: { ...window.__panel._nilmGraphWindow },
    history: { ...window.__panel._nilmWorkspace.history },
    series: structuredClone(window.__panel._nilmWorkspaceHistorySeries),
    lastActionMessage: window.__panel._lastActionMessage,
  }));

  failFocusedHistory = true;
  await page.evaluate(() => window.__panel._stepNilmOccurrence(-1));
  await expect.poll(() => page.evaluate(() => ({
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval ?? null,
    graphWindow: window.__panel._nilmGraphWindow,
    history: { ...window.__panel._nilmWorkspace.history },
    series: window.__panel._nilmWorkspaceHistorySeries,
    lastActionMessage: window.__panel._lastActionMessage,
  }))).toEqual(focused);

  await page.evaluate(() => {
    window.__panel._lastActionMessage = "Existing action message";
    window.__panel._nilmIntervalEditorOpen = false;
  });
  const beforeInterval = await page.evaluate(() => ({
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval ?? null,
    graphWindow: { ...window.__panel._nilmGraphWindow },
    history: { ...window.__panel._nilmWorkspace.history },
    series: structuredClone(window.__panel._nilmWorkspaceHistorySeries),
  }));
  await page.evaluate(() => window.__panel._selectNilmSessionIntervalByIndex(0));
  await expect.poll(() => page.evaluate(() => ({
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval ?? null,
    graphWindow: window.__panel._nilmGraphWindow,
    history: { ...window.__panel._nilmWorkspace.history },
    series: window.__panel._nilmWorkspaceHistorySeries,
  }))).toEqual(beforeInterval);
  await expect.poll(() => page.evaluate(() => window.__panel._lastActionMessage))
    .toBe("Existing action message");
  await expect.poll(() => page.evaluate(() => window.__panel._nilmIntervalEditorOpen)).toBe(true);
  await expect.poll(() => page.evaluate(() => window.__panel._nilmLabelIntervalDraft.intervals[0]))
    .toMatchObject({
      start: await datetimeLocalValue(page, "2026-07-13T16:00:00Z"),
      end: await datetimeLocalValue(page, "2026-07-13T16:30:00Z"),
      interval_id: "",
      start_millis: Date.parse("2026-07-13T16:00:00Z"),
      end_millis: Date.parse("2026-07-13T16:30:00Z"),
    });
});

test("NILM stale and null history completions do not leave optimistic focus", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "100", last_changed: "2026-07-13T15:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      start: "2026-07-13T15:00:00Z",
      end: "2026-07-13T20:00:00Z",
      hours: 5,
      max_hours: 24,
      entities: ["sensor.mains_power"],
      source_entities: ["sensor.mains_power"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=5",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=5",
    };
    await route.fulfill({ json: payload });
    return true;
  });
  await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await page.evaluate(() => {
    window.__focusResolvers = [];
    window.__panel._requestJson = () => new Promise((resolve) => {
      window.__focusResolvers.push(resolve);
    });
    window.__focusOperation = window.__panel._focusNilmSignatureOnGraph(
      "signature-1",
      { scroll: false, toggle: false },
    );
  });
  await page.waitForFunction(() => window.__focusResolvers.length === 1);
  const newerPan = await page.evaluate(() => {
    const panelElement = window.__panel;
    panelElement._beginNilmGraphIntent();
    panelElement._nilmGraphWindow = { start: 101, end: 202, min: 0, max: 303 };
    panelElement._nilmFocusedInterval = { start: 111, end: 122 };
    panelElement._lastActionMessage = "Newer pan intent";
    panelElement._render();
    return {
      focusedSignature: "",
      focusedOccurrenceIndex: -1,
      focusedInterval: { ...panelElement._nilmFocusedInterval },
      graphWindow: { ...panelElement._nilmGraphWindow },
      lastActionMessage: panelElement._lastActionMessage,
    };
  });
  await page.evaluate(async () => {
    window.__focusResolvers[0]([]);
    await window.__focusOperation;
  });
  await expect.poll(() => page.evaluate(() => ({
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval,
    graphWindow: window.__panel._nilmGraphWindow,
    lastActionMessage: window.__panel._lastActionMessage,
  }))).toEqual(newerPan);

  await page.evaluate(async () => {
    window.__panel._requestJson = async () => [];
    await window.__panel._focusNilmSignatureOnGraph(
      "signature-1",
      { scroll: false, toggle: false },
    );
  });
  const focused = await page.evaluate(() => ({
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval,
    graphWindow: { ...window.__panel._nilmGraphWindow },
    lastActionMessage: window.__panel._lastActionMessage,
  }));
  expect(focused.focusedOccurrenceIndex).toBe(1);

  await page.evaluate(() => {
    window.__focusResolvers = [];
    window.__panel._requestJson = () => new Promise((resolve) => {
      window.__focusResolvers.push(resolve);
    });
    window.__stepOperation = window.__panel._stepNilmOccurrence(-1);
  });
  await page.waitForFunction(() => window.__focusResolvers.length === 1);
  await page.evaluate(() => {
    window.__backgroundHistory = window.__panel._loadNilmWorkspaceHistoryForWindow(
      { ...window.__panel._nilmGraphWindow },
    );
  });
  await page.waitForFunction(() => window.__focusResolvers.length === 2);
  await page.evaluate(async () => {
    window.__focusResolvers[1]([]);
    await window.__backgroundHistory;
    window.__focusResolvers[0]([]);
    await window.__stepOperation;
  });
  await expect.poll(() => page.evaluate(() => ({
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval,
    graphWindow: window.__panel._nilmGraphWindow,
    lastActionMessage: window.__panel._lastActionMessage,
  }))).toEqual(focused);
});

test("NILM workspace renders kW history as watts", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({
        json: [[
          { entity_id: "sensor.mains_power", state: "0.8", last_changed: "2026-07-13T12:00:00Z" },
          { entity_id: "sensor.mains_power", state: "1.2", last_changed: "2026-07-13T20:00:00Z" },
        ]],
      });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      entities: ["sensor.mains_power"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await page.evaluate(() => {
    const hass = window.__panel._hass;
    window.__panel.hass = {
      ...hass,
      states: {
        ...hass.states,
        "sensor.mains_power": {
          state: "1.2",
          attributes: { unit_of_measurement: "kW" },
        },
      },
    };
    window.__panel._render();
  });

  const points = panel.locator("[data-chart-point]");
  await expect(points).toHaveCount(2);
  await expect(points.first()).toHaveAttribute("data-chart-value", "800");
  await expect(points.first()).toHaveAttribute("data-chart-unit", "W");
  await expect(panel.locator(".axis-label")).toContainText("W");
  await expect(panel.locator("[data-nilm-open-interval-editor]")).toBeVisible();
});

test("NILM workspace rejects non-real-power history instead of relabeling it as watts", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({
        json: [
          [
            { entity_id: "sensor.mains_power", state: "800", last_changed: "2026-07-13T12:00:00Z", effective_role: "real_power", source_unit: "W" },
            { entity_id: "sensor.mains_power", state: "1200", last_changed: "2026-07-13T20:00:00Z", effective_role: "real_power", source_unit: "W" },
          ],
          [
            { entity_id: "sensor.mains_reactive", state: "300", last_changed: "2026-07-13T12:00:00Z", effective_role: "real_power", source_unit: "var" },
            { entity_id: "sensor.mains_reactive", state: "500", last_changed: "2026-07-13T20:00:00Z", effective_role: "real_power", source_unit: "var" },
          ],
        ],
      });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      entities: ["sensor.mains_power", "sensor.mains_reactive"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await expect(panel.locator('[data-chart-name="Mains Power"]')).toHaveCount(2);
  await expect(panel.locator('[data-chart-name="Mains Reactive"]')).toHaveCount(0);
  await expect(panel.locator("[data-chart-point]")).toHaveCount(2);
});

test("NILM workspace shows the backend real-power requirement when watts are unavailable", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({
        json: [[
          { entity_id: "sensor.mains_reactive", state: "300", last_changed: "2026-07-13T12:00:00Z", effective_role: "reactive_power", source_unit: "var" },
          { entity_id: "sensor.mains_reactive", state: "500", last_changed: "2026-07-13T20:00:00Z", effective_role: "reactive_power", source_unit: "var" },
        ]],
      });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      entities: ["sensor.mains_reactive"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      missing_real_power_reason: "Configure a real-power sensor reported in W, kW, mW, or MW.",
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await expect(panel.locator("svg.chart")).toHaveCount(0);
  await expect(panel.getByText("Configure a real-power sensor reported in W, kW, mW, or MW.")).toBeVisible();
});

test("NILM workspace separates hidden lanes and restores hidden assignments", async ({ page }) => {
  let workspaceRequests = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    workspaceRequests += 1;
    const payload = structuredClone(apiPayload(url.pathname));
    const ignored = {
      ...payload.assignments[0],
      assignment_id: "ignored-load",
      display_name: "Ignored Pump",
      lifecycle_state: workspaceRequests === 1 ? "ignored" : "assigned",
      actions: workspaceRequests === 1 ? {
        restore: {
          domain: "circuitsetup_energy_analyzer",
          service: "restore_nilm_item",
          data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "ignored-load" },
        },
      } : {},
    };
    const retired = {
      ...payload.assignments[0],
      assignment_id: "retired-load",
      display_name: "Removed Pump",
      lifecycle_state: "retired",
      actions: {
        restore: {
          domain: "circuitsetup_energy_analyzer",
          service: "restore_nilm_item",
          data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "retired-load" },
        },
      },
    };
    payload.assignments = [payload.assignments[0], ignored, retired];
    payload.lanes = {
      needs_review: { label: "Needs Review", signature_ids: ["signature-1"], assignment_ids: [], interval_ids: [] },
      assigned: { label: "Assigned", signature_ids: [], assignment_ids: workspaceRequests === 1 ? ["dishwasher"] : ["dishwasher", "ignored-load"], interval_ids: [] },
      published: { label: "Published", signature_ids: [], assignment_ids: [], interval_ids: [] },
      hidden: { label: "Removed", signature_ids: [], assignment_ids: workspaceRequests === 1 ? ["ignored-load", "retired-load"] : ["retired-load"], interval_ids: [] },
    };
    payload.lane_counts = { needs_review: 1, assigned: workspaceRequests === 1 ? 1 : 2, published: 0, hidden: workspaceRequests === 1 ? 2 : 1 };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await expect(panel.locator("[data-nilm-lane]")).toHaveCount(4);
  await expect(panel.getByText("Expected", { exact: true })).toHaveCount(0);
  await panel.locator('[data-nilm-lane="hidden"]').click();
  await expect(panel.getByText("Removed loads stay out of active review and can be restored for review.")).toBeVisible();
  await expect(panel.locator('[data-nilm-review-item="assignment:ignored-load"]')).toBeVisible();
  await expect(panel.locator('[data-nilm-review-item="assignment:retired-load"]')).toBeVisible();
  const descriptionBox = await panel.locator("[data-nilm-lane-description]").boundingBox();
  const listBox = await panel.locator(".nilm-review-list").boundingBox();
  const inspectorBox = await panel.locator(".nilm-review-inspector").boundingBox();
  expect(descriptionBox).not.toBeNull();
  expect(listBox).not.toBeNull();
  expect(inspectorBox).not.toBeNull();
  expect(listBox.y).toBeGreaterThanOrEqual(descriptionBox.y + descriptionBox.height - 1);
  if (page.viewportSize().width > 800) {
    expect(Math.abs(inspectorBox.y - listBox.y)).toBeLessThanOrEqual(1);
  } else {
    expect(inspectorBox.y).toBeGreaterThanOrEqual(listBox.y + listBox.height - 1);
  }
  await panel.locator('[data-nilm-review-item="assignment:ignored-load"]').click();
  await panel.locator("[data-nilm-assignment-advanced] > summary").click();
  await panel.locator('[data-nilm-assignment-action="restore"]').click();
  await expect(panel.locator('[data-nilm-lane="assigned"]')).toHaveAttribute("aria-selected", "true");
  await expect(panel.locator('[data-nilm-review-item="assignment:ignored-load"]')).toBeVisible();
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "restore_nilm_item",
    data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "ignored-load" },
  });
});

test("NILM workspace restores hidden signatures and keeps blocked publication disabled", async ({ page }) => {
  let restored = false;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    const hiddenSignature = {
      ...payload.signatures[0],
      signature_id: "hidden-signature",
      display_label: "Removed condensate signature",
      review_state: restored ? "needs_review" : "ignored",
      actions: restored ? {} : {
        restore: {
          domain: "circuitsetup_energy_analyzer",
          service: "restore_nilm_item",
          data: { entry_id: "entry-1", circuit_id: "mains", signature_id: "hidden-signature" },
        },
      },
    };
    payload.signatures = [payload.signatures[0], hiddenSignature];
    payload.assignments[0].publication = {
      available: false,
      reason: "Confirm enough matched sessions before publishing.",
    };
    payload.lanes.needs_review.signature_ids = restored ? ["signature-1", "hidden-signature"] : ["signature-1"];
    payload.lanes.hidden.signature_ids = restored ? [] : ["hidden-signature"];
    payload.lane_counts.needs_review = restored ? 2 : 1;
    payload.lane_counts.hidden = restored ? 0 : 1;
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=mains");
  await panel.locator('[data-nilm-lane="assigned"]').click();
  await expect(panel.getByText("Confirm enough matched sessions before publishing.")).toHaveCount(0);
  await panel.locator("[data-nilm-assignment-advanced] > summary").click();
  await expect(panel.getByRole("button", { name: "Create HA Device" })).toBeDisabled();

  await panel.locator('[data-nilm-lane="hidden"]').click();
  await panel.locator('[data-nilm-review-item="signature:hidden-signature"]').click();
  restored = true;
  await panel.locator('[data-nilm-signature-action="restore"]').click();
  await expect(panel.locator('[data-nilm-lane="hidden"] strong')).toHaveText("0");
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "restore_nilm_item",
    data: { entry_id: "entry-1", circuit_id: "mains", signature_id: "hidden-signature" },
  });
});

test("NILM workspace shows and confirms a configured primary only for primary mixed circuits", async ({ page }) => {
  let primaryConfirmed = false;
  let pureMixed = false;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.circuit = pureMixed
      ? { circuit_id: "pure_mixed", name: "Pure Mixed" }
      : { circuit_id: "hvac_2", name: "HVAC 2" };
    payload.source = { ...payload.source, source_kind: pureMixed ? "mixed" : "primary_mixed" };
    payload.known_load_overlays = [{ circuit_id: "fridge", name: "Fridge", entity_ids: ["sensor.fridge_power"] }];
    payload.solar_overlays = [{ circuit_id: "solar", name: "Solar", entity_ids: ["sensor.solar_power"] }];
    if (!pureMixed) {
      payload.configured_primary = {
        assignment_id: "hvac_2-configured-primary",
        display_name: "HVAC Blower",
        appliance_profile: "hvac_blower",
        current_binding: primaryConfirmed ? { signature_id: "signature-blower", display_label: "Blower signature" } : null,
        evidence: { confirmed_interval_count: 2 },
        signature: primaryConfirmed
          ? { status: "established", signature_id: "signature-blower", display_label: "Blower signature", recurrence_count: 14 }
          : { status: "not_established" },
        attribution: primaryConfirmed
          ? { status: "active", matching_detection_count: 2 }
          : { status: "inactive", matching_detection_count: 0 },
        suggestion: primaryConfirmed ? null : {
          signature_id: "signature-blower",
          display_label: "Blower signature",
          confidence: 0.94,
          evidence_summary: "900 W · 14 matched cycles · follows AC2 calls",
          action: {
            domain: "circuitsetup_energy_analyzer",
            service: "assign_signature_to_appliance",
            data: {
              entry_id: "entry-1",
              circuit_id: "hvac_2",
              signature_id: "signature-blower",
              assignment_id: "hvac_2-configured-primary",
              label: "HVAC Blower",
            },
          },
        },
      };
    }
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=hvac_2");
  const primary = panel.locator("[data-nilm-configured-primary]");
  await expect(panel.getByRole("heading", { name: "Known Load Overlays" })).toHaveCount(0);
  await expect(panel.getByRole("heading", { name: "Solar/Net Overlays" })).toHaveCount(0);
  await expect(primary).toContainText("HVAC Blower");
  await expect(primary).toContainText("Configured: HVAC Blower is the primary appliance.");
  await expect(primary).toContainText("Evidence: 2 confirmed intervals saved.");
  await expect(primary).toContainText("Signature not established yet.");
  await expect(primary).toContainText("Attribution: No matching detections are currently assigned.");
  await expect(primary).toContainText("900 W · 14 matched cycles · follows AC2 calls");
  primaryConfirmed = true;
  await primary.locator("[data-nilm-primary-confirm]").click();
  await expect(primary).toContainText("Configured primary assignment updated.");
  await expect(primary).toContainText("Signature: Blower signature is established (14 recurring detections).");
  await expect(primary).toContainText("Attribution: 2 matching detections are assigned automatically.");
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "assign_signature_to_appliance",
    data: { entry_id: "entry-1", circuit_id: "hvac_2", assignment_id: "hvac_2-configured-primary", signature_id: "signature-blower" },
  });

  pureMixed = true;
  await page.goto(`${HARNESS}?nilm_workspace=1&entry_id=entry-1&circuit_id=pure_mixed`);
  await page.waitForFunction(() => window.__panelReady === true);
  await expect(page.locator("circuitsetup-energy-analyzer-panel [data-nilm-configured-primary]")).toHaveCount(0);
  await expect(page.locator("circuitsetup-energy-analyzer-panel").getByRole("heading", { name: "Known Load Overlays" })).toHaveCount(0);
  await expect(page.locator("circuitsetup-energy-analyzer-panel").getByRole("heading", { name: "Solar/Net Overlays" })).toHaveCount(0);
});

test("NILM workspace verifies configured primary signature replacement", async ({ page }) => {
  let replacementPersisted = false;
  const sessionIds = ["session-condensate-1", "session-condensate-2"];
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.circuit = { circuit_id: "hvac_1", name: "HVAC 1" };
    payload.source = { ...payload.source, source_kind: "primary_mixed" };
    payload.assignments = [{
      assignment_id: "hvac_1-configured-primary",
      display_name: "HVAC 1",
      appliance_profile: "hvac_blower",
      session_ids: [...sessionIds],
      signature_fingerprints: [replacementPersisted ? "blower-fingerprint" : "condensate-fingerprint"],
      lifecycle_state: "assigned",
    }];
    payload.configured_primary = {
      assignment_id: "hvac_1-configured-primary",
      display_name: "HVAC 1",
      appliance_profile: "hvac_blower",
      current_binding: replacementPersisted
        ? { signature_id: "signature-blower", display_label: "Blower signature" }
        : { signature_id: "signature-condensate", display_label: "Condensate signature" },
      evidence: { confirmed_interval_count: 2 },
      signature: replacementPersisted
        ? { status: "established", signature_id: "signature-blower", display_label: "Blower signature", recurrence_count: 14 }
        : { status: "established", signature_id: "signature-condensate", display_label: "Condensate signature", recurrence_count: 9 },
      attribution: { status: "active", matching_detection_count: 2 },
      suggestion: replacementPersisted ? null : {
        signature_id: "signature-blower",
        display_label: "Blower signature",
        confidence: 0.94,
        evidence_summary: "900 W · 14 matched cycles · follows AC2 calls",
        action: {
          domain: "circuitsetup_energy_analyzer",
          service: "assign_signature_to_appliance",
          data: {
            entry_id: "entry-1",
            circuit_id: "hvac_1",
            signature_id: "signature-blower",
            assignment_id: "hvac_1-configured-primary",
            label: "HVAC 1",
          },
        },
      },
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=hvac_1");
  const primary = panel.locator("[data-nilm-configured-primary]");
  await expect(primary).toContainText("Current signature: Condensate signature");
  await expect(primary).toContainText("Suggested signature: Blower signature");
  const changeButton = primary.getByRole("button", { name: "Change primary signature to Blower signature" });
  await expect(changeButton).toBeVisible();

  replacementPersisted = true;
  await changeButton.click();

  await expect(primary).toContainText("Changed primary signature from Condensate signature to Blower signature.");
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "assign_signature_to_appliance",
    data: {
      entry_id: "entry-1",
      circuit_id: "hvac_1",
      assignment_id: "hvac_1-configured-primary",
      signature_id: "signature-blower",
    },
  });
});

test("NILM workspace keeps the configured primary signature replacement suggestion when refresh does not persist it", async ({ page }) => {
  let replacementRequested = false;
  const sessionIds = ["session-condensate-1", "session-condensate-2"];
  const suggestion = {
    signature_id: "signature-blower",
    display_label: "Blower signature",
    confidence: 0.94,
    evidence_summary: "900 W · 14 matched cycles · follows AC2 calls",
    action: {
      domain: "circuitsetup_energy_analyzer",
      service: "assign_signature_to_appliance",
      data: {
        entry_id: "entry-1",
        circuit_id: "hvac_1",
        signature_id: "signature-blower",
        assignment_id: "hvac_1-configured-primary",
        label: "HVAC 1",
      },
    },
  };
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.circuit = { circuit_id: "hvac_1", name: "HVAC 1" };
    payload.source = { ...payload.source, source_kind: "primary_mixed" };
    payload.assignments = [{
      assignment_id: "hvac_1-configured-primary",
      display_name: "HVAC 1",
      appliance_profile: "hvac_blower",
      session_ids: [...sessionIds],
      signature_fingerprints: ["condensate-fingerprint"],
      lifecycle_state: "assigned",
    }];
    payload.configured_primary = {
      assignment_id: "hvac_1-configured-primary",
      display_name: "HVAC 1",
      appliance_profile: "hvac_blower",
      current_binding: { signature_id: "signature-condensate", display_label: "Condensate signature" },
      evidence: { confirmed_interval_count: 2 },
      signature: { status: "established", signature_id: "signature-condensate", display_label: "Condensate signature", recurrence_count: 9 },
      attribution: { status: "active", matching_detection_count: 2 },
      suggestion: replacementRequested ? null : suggestion,
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=hvac_1");
  const primary = panel.locator("[data-nilm-configured-primary]");
  const changeButton = primary.getByRole("button", { name: "Change primary signature to Blower signature" });
  replacementRequested = true;
  await changeButton.click();

  await expect(primary).toContainText("The configured primary signature change was not retained after refresh. Try again.");
  await expect(primary).toContainText("Suggested signature: Blower signature");
  await expect(primary.getByRole("button", { name: "Change primary signature to Blower signature" })).toBeVisible();
});

test("NILM workspace lets the configured primary assignment be approved from Needs Review", async ({ page }) => {
  let confirmed = false;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.circuit = { circuit_id: "hvac_1", name: "HVAC 1" };
    payload.assignments = [{
      assignment_id: "hvac_1-configured-primary",
      display_name: "HVAC 1",
      lifecycle_state: confirmed ? "validated" : "needs_validation",
      signature_fingerprints: ["blower-component"],
      confidence: 0.95,
      actions: confirmed ? {} : {
        confirm_primary: {
          domain: "circuitsetup_energy_analyzer",
          service: "confirm_nilm_configured_primary",
          data: {
            entry_id: "entry-1",
            circuit_id: "hvac_1",
            assignment_id: "hvac_1-configured-primary",
          },
        },
      },
    }];
    payload.lanes.needs_review.assignment_ids = ["hvac_1-configured-primary"];
    payload.lanes.needs_review.signature_ids = [];
    payload.lane_counts.needs_review = 1;
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=hvac_1");
  await panel.locator('[data-nilm-review-item="assignment:hvac_1-configured-primary"]').click();
  await panel.locator("[data-nilm-assignment-advanced] > summary").click();
  const confirm = panel.locator('[data-nilm-assignment-action="confirm_primary"]');
  await expect(confirm).toHaveText("Confirm primary appliance");
  confirmed = true;
  await confirm.click();
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "confirm_nilm_configured_primary",
    data: {
      entry_id: "entry-1",
      circuit_id: "hvac_1",
      assignment_id: "hvac_1-configured-primary",
    },
  });
  await expect(panel.locator('[data-nilm-assignment-action="confirm_primary"]')).toHaveCount(0);
});

test("NILM workspace merges a reviewed detection into the configured primary", async ({ page }) => {
  let merged = false;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.circuit = { circuit_id: "hvac_1", name: "HVAC 1" };
    payload.assignments = merged ? [{
      assignment_id: "hvac_1-configured-primary",
      display_name: "HVAC 1",
      lifecycle_state: "validated",
      signature_fingerprints: ["direction=on|watts=300-400"],
      label_interval_ids: ["label-hvac-1"],
      confidence: 0.95,
      actions: {},
    }] : [{
      assignment_id: "hvac_1-configured-primary",
      display_name: "HVAC 1",
      lifecycle_state: "validated",
      signature_fingerprints: ["direction=off|watts=200-300"],
      actions: {},
    }, {
      assignment_id: "assignment-hvac-1",
      display_name: "HVAC 1 (estimated)",
      lifecycle_state: "assigned",
      signature_fingerprints: ["direction=on|watts=300-400"],
      label_interval_ids: ["label-hvac-1"],
      confidence: 0.95,
      actions: {
        confirm_primary: {
          domain: "circuitsetup_energy_analyzer",
          service: "merge_nilm_assignments",
          data: {
            entry_id: "entry-1",
            circuit_id: "hvac_1",
            source_assignment_id: "assignment-hvac-1",
            target_assignment_id: "hvac_1-configured-primary",
          },
        },
      },
    }];
    payload.lanes.needs_review.assignment_ids = merged ? [] : ["assignment-hvac-1"];
    payload.lanes.assigned.assignment_ids = merged ? ["hvac_1-configured-primary"] : [];
    payload.lane_counts.needs_review = merged ? 0 : 1;
    payload.lane_counts.assigned = merged ? 1 : 0;
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=hvac_1");
  await panel.locator('[data-nilm-review-item="assignment:assignment-hvac-1"]').click();
  merged = true;
  await panel.locator("[data-nilm-assignment-advanced] > summary").click();
  await panel.locator('[data-nilm-assignment-action="confirm_primary"]').click();
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "merge_nilm_assignments",
    data: {
      entry_id: "entry-1",
      circuit_id: "hvac_1",
      source_assignment_id: "assignment-hvac-1",
      target_assignment_id: "hvac_1-configured-primary",
    },
  });
  await expect(panel.locator('[data-nilm-review-item="assignment:assignment-hvac-1"]')).toHaveCount(0);
});

test("NILM workspace keeps recommendations qualified and permits manual helper changes", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    const setAction = (helperCircuitId) => ({
      domain: "circuitsetup_energy_analyzer",
      service: "set_nilm_helper_link",
      data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "dishwasher", helper_circuit_id: helperCircuitId, relationship: "corroborates" },
    });
    payload.assignments[0].helper_candidates = [
      { helper_circuit_id: "ac_1", helper_name: "AC 1", matched_on_count: 8, source_on_count: 10, start_lag_seconds: 42, actions: { set: setAction("ac_1") } },
      { helper_circuit_id: "weak", helper_name: "Weak zero-match circuit", matched_on_count: 0, source_on_count: 10, start_lag_seconds: 0, actions: { set: setAction("weak") } },
    ];
    payload.assignments[0].helper_options = [
      { helper_circuit_id: "ac_1", helper_name: "AC 1", actions: { set: setAction("ac_1") } },
      { helper_circuit_id: "ac_2", helper_name: "AC 2", actions: { set: setAction("ac_2") } },
    ];
    payload.assignments[0].helper_links = [{
      helper_circuit_id: "old_helper",
      helper_name: "Old helper",
      matched_on_count: 7,
      source_on_count: 10,
      start_lag_seconds: 30,
      relationship: "corroborates",
      actions: {
        remove: {
          domain: "circuitsetup_energy_analyzer",
          service: "remove_nilm_helper_link",
          data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "dishwasher", helper_circuit_id: "old_helper" },
        },
      },
    }];
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=mains");
  await panel.locator('[data-nilm-lane="assigned"]').click();
  await panel.locator("[data-nilm-assignment-advanced] > summary").click();
  const helperEvidence = panel.locator("[data-nilm-helper-list]");
  await expect(helperEvidence.locator('[data-nilm-helper-circuit-id="ac_1"] button[aria-pressed]')).toBeVisible();
  await expect(helperEvidence.getByText("Weak zero-match circuit", { exact: true })).toHaveCount(0);
  await expect(panel.locator("[data-nilm-helper-relationship]")).toHaveCount(0);
  await panel.locator("[data-nilm-helper-option]").selectOption("ac_2");
  await panel.locator("[data-nilm-assignment-action=helper_manual]").click();
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "set_nilm_helper_link",
    data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "dishwasher", helper_circuit_id: "ac_2", relationship: "corroborates" },
  });
  await panel.locator('[data-nilm-helper-circuit-id="old_helper"] [data-nilm-assignment-action^="helper_remove"]').click();
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "remove_nilm_helper_link",
    data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "dishwasher", helper_circuit_id: "old_helper" },
  });
});

test("NILM workspace hides empty Helper evidence but retains confirmed Helper controls", async ({ page }) => {
  let includeConfirmedHelper = false;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.assignments[0].helper_candidates = [];
    payload.assignments[0].helper_options = [];
    payload.assignments[0].helper_links = includeConfirmedHelper ? [{
      helper_circuit_id: "old_helper",
      helper_name: "Old helper",
      matched_on_count: 7,
      source_on_count: 10,
      start_lag_seconds: 30,
      relationship: "corroborates",
      actions: {
        remove: {
          domain: "circuitsetup_energy_analyzer",
          service: "remove_nilm_helper_link",
          data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "dishwasher", helper_circuit_id: "old_helper" },
        },
      },
    }] : [];
    await route.fulfill({ json: payload });
    return true;
  });

  let panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=mains");
  await panel.locator('[data-nilm-lane="assigned"]').click();
  await expect(panel.locator("[data-nilm-helper-list]")).toHaveCount(0);

  includeConfirmedHelper = true;
  panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=mains");
  await panel.locator('[data-nilm-lane="assigned"]').click();
  await panel.locator("[data-nilm-assignment-advanced] > summary").click();
  const helperEvidence = panel.locator("[data-nilm-helper-list]");
  await expect(helperEvidence).toHaveCount(1);
  await expect(helperEvidence.getByText("Runs with this load (evidence only)", { exact: true })).toBeVisible();
  await expect(helperEvidence.locator('[data-nilm-assignment-action="helper_togglelink_0"]')).toBeVisible();
  await expect(helperEvidence.locator('[data-nilm-assignment-action="helper_remove_0"]')).toBeVisible();
});

test("NILM assignment links authoritative state and separate power history", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.assignments[0].reference = {
      state_entity_id: null,
      power_entity_id: null,
      threshold_w: 25,
      available: false,
      is_running: null,
      measured_power_w: null,
      fallback_to_nilm: true,
      suggested_power_entity_id: "sensor.pump_power",
      state_options: [
        { entity_id: "switch.pump", name: "Pump switch", device_id: "device-pump", role: "state", unit: null },
      ],
      power_options: [
        { entity_id: "sensor.pump_power", name: "Pump power", device_id: "device-pump", role: "real_power", unit: "W" },
      ],
      actions: {
        set: {
          domain: "circuitsetup_energy_analyzer",
          service: "set_nilm_reference_link",
          data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "dishwasher" },
        },
        import: {
          domain: "circuitsetup_energy_analyzer",
          service: "generate_nilm_sensor_label_intervals",
          data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "dishwasher", label: "Dishwasher" },
        },
      },
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=mains");
  const homeAssistantTimeZone = "America/New_York";
  const referenceStart = "2026-07-13T18:00:00.000Z";
  const referenceEnd = "2026-07-13T18:45:00.000Z";
  await page.evaluate((timeZone) => {
    window.__panel._hass.config.time_zone = timeZone;
  }, homeAssistantTimeZone);
  await panel.locator('[data-nilm-lane="assigned"]').click();
  await panel.locator("[data-nilm-assignment-advanced] > summary").click();
  const details = panel.locator("[data-nilm-reference-details]");
  await details.locator(":scope > summary").click();
  const statePicker = details.locator('ha-entity-picker[data-nilm-reference-input="stateEntityId"]');
  const powerPicker = details.locator('ha-entity-picker[data-nilm-reference-input="powerEntityId"]');
  await expect.poll(() => statePicker.evaluate((el) => el.includeEntities)).toEqual(["switch.pump"]);
  await expect.poll(() => powerPicker.evaluate((el) => el.includeEntities)).toEqual(["sensor.pump_power"]);
  await expect.poll(() => statePicker.evaluate((el) => el.allowCustomEntity)).toBe(false);
  await expect.poll(() => powerPicker.evaluate((el) => el.allowCustomEntity)).toBe(false);
  await expect(details.getByLabel("Authoritative state entity")).toHaveCount(1);
  await expect(details.getByLabel("Measured power entity")).toHaveCount(1);
  const stateBox = await statePicker.boundingBox();
  const powerBox = await powerPicker.boundingBox();
  const startBox = await details.locator('[data-nilm-reference-input="start"]').boundingBox();
  expect(powerBox.y).toBeGreaterThan(stateBox.y);
  expect(startBox.y).toBeGreaterThan(powerBox.y);
  await statePicker.evaluate((el) => el.dispatchEvent(new CustomEvent("value-changed", {
    bubbles: true,
    composed: true,
    detail: { value: "switch.pump" },
  })));
  const renderedPowerPicker = details.locator('ha-entity-picker[data-nilm-reference-input="powerEntityId"]');
  await expect.poll(() => renderedPowerPicker.evaluate((el) => el.includeEntities)).toEqual(["sensor.pump_power"]);
  await expect.poll(() => renderedPowerPicker.evaluate((el) => el.value)).toBe("");
  await renderedPowerPicker.evaluate((el) => el.dispatchEvent(new CustomEvent("value-changed", {
    bubbles: true,
    composed: true,
    detail: { value: "sensor.pump_power" },
  })));
  await details.locator('[data-nilm-reference-input="start"]').fill(
    await datetimeLocalValue(page, referenceStart, homeAssistantTimeZone),
  );
  await details.locator('[data-nilm-reference-input="end"]').fill(
    await datetimeLocalValue(page, referenceEnd, homeAssistantTimeZone),
  );
  await details.locator('[data-nilm-reference-action="link_import"]').click();

  await expect.poll(() => page.evaluate(() => window.__serviceCalls.map((call) => call.service).slice(-2))).toEqual([
    "set_nilm_reference_link",
    "generate_nilm_sensor_label_intervals",
  ]);
  const calls = await page.evaluate(() => window.__serviceCalls.slice(-2));
  expect(calls[0].data).toMatchObject({
    reference_state_entity_id: "switch.pump",
    reference_power_entity_id: "sensor.pump_power",
  });
  expect(calls[0].data).not.toHaveProperty("reference_threshold_w");
  expect(calls[1].data).toMatchObject({
    ground_truth_entity_id: "switch.pump",
    reference_power_entity_id: "sensor.pump_power",
    start: referenceStart,
    end: referenceEnd,
  });
  expect(calls[1].data).not.toHaveProperty("threshold_w");
  await expect(details).toHaveAttribute("open", "");
  await toHaveNoViolations(page);
});

test("NILM validation hides when no reference intervals exist", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=mains");

  await expect(panel.getByText("Validation compares saved labels with NILM's predicted sessions.")).toHaveCount(0);
  await expect(panel.getByText("No reference sensor intervals are saved yet.")).toHaveCount(0);
  await expect(panel.getByText("Reference intervals")).toHaveCount(0);
  await expect(panel.getByText(/Validation precision \(n=0\)/)).toHaveCount(0);
  await expect(panel.getByText("Recall")).toHaveCount(0);
  await toHaveNoViolations(page);
});

test("NILM validation renders evaluable prediction count and estimate error details", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.validation = {
      metrics: {
        ground_truth_interval_count: 2,
        prediction_count: 3,
        evaluable_prediction_count: 2,
        matched_ground_truth_count: 1,
        matched_prediction_count: 1,
        precision: 0.5,
        recall: 0.5,
      },
      prediction_preview: [
        {
          interval_id: "interval-1",
          label: "Dishwasher",
          ground_truth_entity_id: "sensor.dishwasher_power",
          source: "reference_sensor",
          prediction_status: "matched",
          matched_assignment_id: "dishwasher",
          matched_session_id: "nilm-session-1",
          overlap_seconds: 2700,
          measured_power_w: 820,
          estimated_power_w: 800,
          power_error_w: 20,
          measured_energy_kwh: 0.42,
          estimated_energy_kwh: 0.4,
          energy_error_kwh: 0.02,
        },
      ],
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&entry_id=entry-1&circuit_id=mains");
  await panel.locator("[data-nilm-secondary-collections] > summary").click();

  const referenceMetric = panel.locator(".metric").filter({ hasText: "Reference intervals" });
  await expect(referenceMetric).toContainText("2");
  await expect(panel.getByText("Validation precision (n=2)")).toBeVisible();
  await expect(panel.getByText("50%")).toHaveCount(2);
  await expect(panel.getByText("Power: measured 820 W, estimated 800 W, error 20 W")).toBeVisible();
  await expect(panel.getByText("Energy: measured 0.42 kWh, estimated 0.4 kWh, error 0.02 kWh")).toBeVisible();
  await toHaveNoViolations(page);
});

test("NILM workspace gates electrical topology facts by source capability", async ({ page }) => {
  let topologyMode = "single";
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    const signature = payload.signatures[0];
    signature.voltage_class = topologyMode === "split" ? "240 V split phase" : "unknown";
    signature.dominant_leg = topologyMode === "split" ? "L1" : "unknown";
    signature.topology_applicability = topologyMode === "single" ? "not_applicable" : topologyMode === "split" ? "available" : "unavailable";
    signature.topology_requirement = topologyMode === "missing" ? "Both leg real-power sensors are required for topology evidence." : null;
    if (topologyMode === "missing") {
      delete signature.typical_power_w;
      delete signature.typical_duration_seconds;
      delete signature.seen_count;
      delete signature.known_load_overlap;
      delete signature.why_grouped;
      delete signature.last_seen;
    }
    await route.fulfill({ json: payload });
    return true;
  });

  let panel = await openPanel(page, "?nilm_workspace=1&circuit_id=single");
  await expect(panel.getByText(/Voltage class:/)).toHaveCount(0);
  await expect(panel.getByText(/Dominant leg:/)).toHaveCount(0);

  topologyMode = "split";
  panel = await openPanel(page, "?nilm_workspace=1&circuit_id=split");
  await panel.locator("[data-nilm-signature-advanced] > summary").click();
  await expect(panel.getByText("Voltage class: 240 V split phase")).toBeVisible();
  await expect(panel.getByText("Dominant leg: L1")).toBeVisible();

  topologyMode = "missing";
  panel = await openPanel(page, "?nilm_workspace=1&circuit_id=missing");
  await panel.locator("[data-nilm-signature-advanced] > summary").click();
  await expect(panel.getByText("Both leg real-power sensors are required for topology evidence.")).toBeVisible();
  await expect(panel.getByText("Voltage class: unknown")).toHaveCount(0);
  await expect(panel.getByText("Dominant leg: unknown")).toHaveCount(0);
});

test("NILM assignment helpers reload history and ignore stale toggle responses", async ({ page }) => {
  const historyQueries = [];
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      const helpers = url.searchParams.getAll("helper_circuit_id");
      historyQueries.push(helpers);
      if (helpers.length === 2) await new Promise((resolve) => setTimeout(resolve, 200));
      await route.fulfill({ json: [[{
        entity_id: helpers.length === 2 ? "sensor.stale" : `sensor.${helpers[0] || "source"}`,
        state: "1", last_changed: "2026-07-13T20:00:00Z",
      }]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    const helper = (id, confirmed = true) => ({
      helper_circuit_id: id,
      helper_name: id.toUpperCase(),
      state: confirmed ? "confirmed" : "suggested",
      matched_on_count: 9,
      source_on_count: 10,
      start_lag_seconds: 42,
      relationship: "corroborates",
      relationship_options: ["corroborates", "direct_component"],
      actions: {},
    });
    payload.assignments = [
      { ...payload.assignments[0], assignment_id: "first", display_name: "First", helper_links: [helper("helper-a")], helper_candidates: [] },
      { ...payload.assignments[0], assignment_id: "second", display_name: "Second", helper_links: [helper("helper-b")], helper_candidates: [helper("helper-c", false)] },
    ];
    payload.assignments[1].signature_fingerprints = [];
    payload.sessions = payload.sessions.map((session) => ({ ...session, ambiguous: true }));
    payload.label_intervals = [];
    payload.lanes.assigned.assignment_ids = ["first", "second"];
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator('[data-nilm-lane="assigned"]').click();
  await panel.locator('[data-nilm-review-item="assignment:second"]').click();
  await expect(panel.getByText("No completed interval is available for this assignment yet.")).toBeVisible();
  await expect.poll(() => historyQueries.some((ids) => ids.join() === "helper-b")).toBe(true);

  await panel.locator("[data-nilm-assignment-advanced] > summary").click();
  await panel.locator('[data-nilm-helper-circuit-id="helper-c"] button[aria-pressed]').click();
  await panel.locator('[data-nilm-helper-circuit-id="helper-b"] button[aria-pressed]').click();
  await expect.poll(() => page.evaluate(() => (
    window.__panel._nilmWorkspaceHistorySeries[0][0].entity_id
  ))).toBe("sensor.helper-c");
  await panel.locator('[data-nilm-review-item="assignment:first"]').click();
  await panel.locator('[data-nilm-review-item="assignment:second"]').click();
  await expect.poll(() => historyQueries.at(-1).join()).toBe("helper-c");
});

test("major panel routes pass automated accessibility checks", async ({ page }) => {
  await mockPanelApi(page);
  for (const query of [
    "?appliance_insights=1",
    "?appliance_detail=1&circuit_id=kitchen",
    "?setup_health=1",
    "?nilm_workspace=1&circuit_id=mains",
    "?alert_id=alert-kitchen-energy",
  ]) {
    await openPanel(page, query);
    await toHaveNoViolations(page);
  }
});

test("matched alert graph ends at evidence and keeps comparison compact", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?alert_id=alert-kitchen-energy");
  const chart = panel.locator("svg.chart");
  await expect(chart).toBeVisible();
  await expect(chart).toHaveAttribute("aria-label", /7:30PM/);
  const historyPath = await page.evaluate(() => window.__apiCalls
    .map(({ apiPath }) => apiPath)
    .find((apiPath) => apiPath.includes("history/period/")) || "");
  expect(historyPath).toContain("history/period/2026-07-13T17%3A00%3A00Z");
  expect(historyPath).toContain("filter_entity_id=sensor.kitchen_power");
  expect(historyPath).toContain("end_time=2026-07-13T19%3A30%3A00Z");
  expect(historyPath).not.toContain("sensor.kitchen_current");

  const layout = await panel.locator(".comparison-scale").evaluate((scale) => {
    const track = scale.querySelector(".comparison-track").getBoundingClientRect();
    const observed = scale.querySelector(".comparison-marker.observed strong").getBoundingClientRect();
    const thresholdLabel = scale.querySelector(".comparison-marker.threshold span").getBoundingClientRect();
    const observedLabel = scale.querySelector(".comparison-marker.observed span").getBoundingClientRect();
    const thresholdValue = scale.querySelector(".comparison-marker.threshold strong").getBoundingClientRect();
    return {
      height: scale.getBoundingClientRect().height,
      observedGap: observed.top - track.bottom,
      markersOverlap: (
        thresholdLabel.right > observedLabel.left
        || thresholdValue.right > observed.left
      ),
    };
  });
  expect(layout.height).toBeLessThanOrEqual(100);
  expect(layout.observedGap).toBeLessThanOrEqual(35);
  expect(layout.markersOverlap).toBe(false);
});

test("chart mouseover shows a clamped Home Assistant-style tooltip", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?alert_id=alert-kitchen-energy");
  const chart = panel.locator("svg.chart");
  const tooltip = panel.locator("[data-chart-tooltip]");

  await panel.locator("[data-chart-point]").last().hover({ force: true });
  await expect(tooltip).toBeVisible();
  await expect(tooltip).toContainText("Kitchen Power");
  await expect(tooltip).toContainText("610 W");
  await expect(panel.locator('[data-chart-point][data-selected="true"]')).toHaveCount(1);
  await expect(panel.locator('[data-chart-crosshair][data-visible="true"]')).toHaveCount(1);

  const bounds = await panel.locator("[data-chart-frame]").evaluate((frame) => {
    const frameRect = frame.getBoundingClientRect();
    const tooltipRect = frame.querySelector("[data-chart-tooltip]").getBoundingClientRect();
    return {
      left: tooltipRect.left - frameRect.left,
      right: frameRect.right - tooltipRect.right,
      top: tooltipRect.top - frameRect.top,
      bottom: frameRect.bottom - tooltipRect.bottom,
    };
  });
  expect(bounds.left).toBeGreaterThanOrEqual(0);
  expect(bounds.right).toBeGreaterThanOrEqual(0);
  expect(bounds.top).toBeGreaterThanOrEqual(0);
  expect(bounds.bottom).toBeGreaterThanOrEqual(0);

  await page.mouse.move(0, 0);
  await expect(tooltip).toBeHidden();
  await expect(chart.locator('[data-chart-point][data-selected="true"]')).toHaveCount(0);
});

test("reactive-power alert evidence keeps its VAR graph", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      await route.fulfill({
        json: [[
          { entity_id: "sensor.kitchen_var", state: "120", last_changed: "2026-07-13T17:00:00Z" },
          { entity_id: "sensor.kitchen_var", state: "180", last_changed: "2026-07-13T19:30:00Z" },
        ]],
      });
      return true;
    }
    if (!url.pathname.endsWith("/alert_evidence")) return false;
    await route.fulfill({
      json: {
        ...evidence,
        alert: {
          ...evidence.alert,
          feature: "reactive_power",
          feature_name: "Reactive Power",
          graph_entities: ["sensor.kitchen_var"],
          y_axis_label: "var",
        },
      },
    });
    return true;
  });

  const panel = await openPanel(page, "?alert_id=alert-kitchen-energy");
  await expect(panel.locator("svg.chart")).toBeVisible();
  await expect(panel.locator(".axis-label")).toContainText("var");
});

test("matched low-side alert keeps comparison markers apart", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/alert_evidence")) return false;
    await route.fulfill({
      json: {
        ...evidence,
        alert: {
          ...evidence.alert,
          observed_value: 1.6,
          expected_value: 2.0,
          baseline_value: 2.0,
          threshold: 1.8,
        },
      },
    });
    return true;
  });
  const panel = await openPanel(page, "?alert_id=alert-kitchen-energy");
  const markersOverlap = await panel.locator(".comparison-scale").evaluate((scale) => {
    const threshold = scale.querySelector(".comparison-marker.threshold span").getBoundingClientRect();
    const observed = scale.querySelector(".comparison-marker.observed span").getBoundingClientRect();
    return threshold.right > observed.left && observed.right > threshold.left;
  });
  expect(markersOverlap).toBe(false);
});

test("dashboard chart keeps detail link without chart data disclosure", async ({ page, isMobile }) => {
  await mockPanelApi(page);
  const dashboard = await openDashboardGraphs(page);
  const detailLink = dashboard.locator("[data-dashboard-alert-detail]");

  const chart = dashboard.locator("svg.chart");
  await expect(chart).toBeVisible();
  await expect(chart).toHaveAttribute("aria-label", /Alert evidence chart with 1 series and 3 points\./);
  await expect(detailLink).toBeVisible();
  await expect(dashboard.locator(".chart-data-fallback")).toHaveCount(0);
  await expect(dashboard.locator(".chart-data-summary")).toHaveCount(0);
  await expect(dashboard.getByText("View chart data")).toHaveCount(0);
  await dashboard.locator("[data-chart-point]").last().hover({ force: true });
  await expect(dashboard.locator("[data-chart-tooltip]")).toContainText("610 W");

  const layout = await dashboard.evaluate((host) => {
    const chart = host.shadowRoot.querySelector("svg.chart").getBoundingClientRect();
    return { chartLeft: chart.left, chartRight: chart.right, viewportWidth: window.innerWidth };
  });
  expect(layout.chartLeft).toBeGreaterThanOrEqual(0);
  expect(layout.chartRight).toBeLessThanOrEqual(layout.viewportWidth + 1);
  if (isMobile) {
    expect(layout.viewportWidth).toBe(390);
  }
  await toHaveNoViolations(page);
});

test("mobile layout has no horizontal page overflow", async ({ page, isMobile }) => {
  test.skip(!isMobile, "Mobile overflow is covered by the mobile project.");
  await mockPanelApi(page);
  await openPanel(page, "?appliance_insights=1");
  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth + 1);
});

test("Appliance Insights filters attention and NILM appliances", async ({ page, isMobile }) => {
  test.skip(isMobile, "Mobile route and overflow coverage runs separately.");
  await mockPanelApi(page);
  const panel = await openPanel(page, "?appliance_insights=1");
  await expect(panel.locator("tbody tr")).toHaveCount(3);
  await expect(panel.locator("tbody")).toContainText("Feedback evidence score: 81%");

  await panel.locator('[data-appliance-insights-filter="needs_attention"]').check();
  await expect(panel).toContainText("Kitchen Appliances");
  await expect(panel).toContainText("Dishwasher Estimate");
  await expect(panel).not.toContainText("Bedroom Fan");

  await panel.locator('[data-appliance-insights-filter="nilm_estimated"]').check();
  await expect(panel).not.toContainText("Kitchen Appliances");
  await expect(panel).toContainText("Dishwasher Estimate");
  await expect(panel.getByRole("link", { name: "Verify appliance match" })).toBeVisible();
});

test("Appliance Detail exposes ranges and comparisons", async ({ page, isMobile }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?appliance_detail=1&circuit_id=kitchen");
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();

  await expect(panel.locator(".appliance-detail-facts")).toHaveCount(0);
  const behavior = panel.locator("[data-appliance-behavior-health]");
  await expect(behavior.locator("[data-appliance-now] .metric-heading")).toHaveText([
    "Activity",
    "Power",
    "Health",
    "Energy",
  ]);
  await expect(behavior.locator("[data-behavior-expectations]")).toContainText("Predictive Health");
  await expect(behavior.getByRole("heading", { name: "Now" })).toBeVisible();
  const expectationFont = await behavior.locator(".appliance-expectation-title").evaluate(
    (node) => Number.parseFloat(getComputedStyle(node).fontSize),
  );
  const expectationHeaderFont = await behavior.getByRole("heading", { name: "Behavior Expectations" }).evaluate(
    (node) => Number.parseFloat(getComputedStyle(node).fontSize),
  );
  expect(expectationFont).toBeLessThan(expectationHeaderFont);
  await expect(panel.getByRole("heading", { name: "Today vs Normal" })).toBeVisible();
  await expect(panel.locator("[data-appliance-comparison-table]")).toBeVisible();
  await expect(panel.getByRole("columnheader", { name: "Projected" })).toBeVisible();
  await expect(panel.locator("[data-appliance-comparison-table]")).toContainText("Cost so far");
  const asOfFont = await panel.locator(".appliance-comparison-as-of").evaluate(
    (node) => Number.parseFloat(getComputedStyle(node).fontSize),
  );
  const comparisonHeaderFont = await panel.getByRole("heading", { name: "Today vs Normal" }).evaluate(
    (node) => Number.parseFloat(getComputedStyle(node).fontSize),
  );
  expect(asOfFont).toBeLessThan(comparisonHeaderFont);
  const dailyCost = panel.locator("[data-appliance-daily-cost]");
  await expect(dailyCost).toBeVisible();
  await expect(dailyCost.locator("svg.chart")).toHaveCount(1);
  await expect(dailyCost.locator('[data-chart-right-axis="$"]')).toBeVisible();
  await expect(dailyCost.locator('polyline[stroke-dasharray="6 4"]')).toHaveCount(1);
  await expect(dailyCost).toContainText("Cost Today");
  await expect(dailyCost).toContainText("Average Cost per Day");
  await expect(dailyCost).toContainText("kWh Today");
  await expect(dailyCost).toContainText("Average kWh per Day");
  await expect(dailyCost.locator(".metric-heading")).toHaveText([
    "kWh Today",
    "Average kWh per Day",
    "Cost Today",
    "Average Cost per Day",
  ]);
  await expect(panel.getByRole("heading", { name: "What To Check First" })).toHaveCount(0);
  await expect(panel.getByText("Cost Today", { exact: true })).toHaveCount(1);
  const horizontalOverflow = await panel.evaluate((host) => (
    host.shadowRoot.scrollWidth > host.shadowRoot.clientWidth
  ));
  expect(horizontalOverflow).toBe(false);
  const graphControls = panel.locator("[data-appliance-history-graph]");
  await expect(graphControls.locator(".labeled-graph-controls")).toHaveCount(0);
  await expect(graphControls.locator("button")).toHaveText(["", "", "", ""]);

  const period = panel.locator('[data-appliance-history-period="24"]');
  await expect(period).toHaveAttribute("aria-pressed", "true");
  await expect.poll(() => page.evaluate(() => {
    const graphWindow = window.__panel._applianceDetailHistoryGraphWindow();
    return Math.round((graphWindow.end - graphWindow.start) / 3_600_000);
  })).toBe(24);
  const sevenDayPeriod = panel.locator('[data-appliance-history-period="168"]');
  await sevenDayPeriod.click();
  await expect(sevenDayPeriod).toHaveAttribute("aria-pressed", "true");
  await expect.poll(() => page.evaluate(() => {
    const graphWindow = window.__panel._applianceDetailHistoryGraphWindow();
    return Math.round((graphWindow.end - graphWindow.start) / 3_600_000);
  })).toBe(168);
  await panel.locator('[data-appliance-history-graph-zoom="0.5"]').click();
  await expect.poll(() => page.evaluate(() => {
    const graphWindow = window.__panel._applianceDetailHistoryGraphWindow();
    return Math.round((graphWindow.end - graphWindow.start) / 3_600_000);
  })).toBe(24);
  const beforePan = await page.evaluate(() => window.__panel._applianceDetailHistoryGraphWindow().start);
  await panel.locator('[data-appliance-history-graph-pan="-0.5"]').click();
  await expect.poll(() => page.evaluate(() => window.__panel._applianceDetailHistoryGraphWindow().start)).toBeLessThan(beforePan);
  await panel.locator('[data-appliance-history-graph-zoom="2"]').click();
  await expect.poll(() => page.evaluate(() => {
    const graphWindow = window.__panel._applianceDetailHistoryGraphWindow();
    return Math.round((graphWindow.end - graphWindow.start) / 3_600_000);
  })).toBe(168);

  await period.click();
  await expect(period).toHaveAttribute("aria-pressed", "true");
  await toHaveNoViolations(page);
});

test("Appliance Detail preserves detailed history and adjacent periods", async ({ page, isMobile }) => {
  const historyRequests = [];
  const historyRows = Array.from({ length: 2000 }, (_, index) => ({
    entity_id: "sensor.kitchen_power",
    state: String(index),
    last_changed: new Date(Date.now() - (2000 - index) * 60_000).toISOString(),
  }));
  let applianceDetailRequests = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/appliance_detail")) {
      applianceDetailRequests += 1;
      const payload = apiPayload(url.pathname);
      await route.fulfill({ json: {
        ...payload,
        daily_totals: Array.from({ length: 30 }, (_, index) => ({
          date: `2026-07-${String(index + 1).padStart(2, "0")}`,
          energy_kwh: index + 1,
          cost: (index + 1) / 10,
        })),
        history: {
          ...payload.history,
          entities: ["sensor.kitchen_power"],
          entity_series: [{ entity_id: "sensor.kitchen_power", unit: "W" }],
        },
      } });
      return true;
    }
    if (url.pathname.includes("/history/period")) {
      if (url.searchParams.get("filter_entity_id") === "sensor.kitchen_power") historyRequests.push(url);
      await route.fulfill({ json: [historyRows] });
      return true;
    }
    return false;
  });
  const panel = await openPanel(page, "?appliance_detail=1&circuit_id=kitchen");
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();
  await expect.poll(() => page.evaluate(() => (
    window.__panel._applianceDetailChartSeries[0].points.length
  ))).toBe(2000);

  const dailyCost = panel.locator("[data-appliance-daily-cost]");
  await expect(dailyCost.locator('[data-appliance-daily-period="7"]')).toBeVisible();
  await expect(dailyCost.locator('[data-appliance-daily-period="30"]')).toBeVisible();
  const apiCallsBeforeDailyPeriod = await page.evaluate(() => window.__apiCalls.length);
  await dailyCost.locator('[data-appliance-daily-period="7"]').click();
  await expect(dailyCost.locator('[data-appliance-daily-period="7"]')).toHaveAttribute("aria-pressed", "true");
  await expect(dailyCost.locator('[data-appliance-daily-period="30"]')).toHaveAttribute("aria-pressed", "false");
  await expect.poll(() => page.evaluate(() => window.__panel._applianceDetailDailyPeriodDays)).toBe(7);
  await expect.poll(() => page.evaluate(() => new Set([...window.__panel.shadowRoot.querySelectorAll("[data-appliance-daily-cost] [data-chart-point]")].map((point) => point.dataset.chartTime)).size)).toBe(7);
  await expect(dailyCost.locator('[data-chart-value="24"]')).toHaveCount(1);
  await expect(dailyCost.locator('[data-chart-value="1"]')).toHaveCount(0);
  expect(await page.evaluate(() => window.__apiCalls.length)).toBe(apiCallsBeforeDailyPeriod);
  expect(applianceDetailRequests).toBe(1);
  const alignment = await panel.evaluate((host) => {
    const graph = host.shadowRoot.querySelector("[data-appliance-detail-history] svg.chart").getBoundingClientRect();
    const controls = host.shadowRoot.querySelector("[data-appliance-history-graph]").getBoundingClientRect();
    const range = host.shadowRoot.querySelector("[data-appliance-history-graph-window]").getBoundingClientRect();
    return { graphLeft: graph.left, controlsLeft: controls.left, rangeLeft: range.left };
  });
  expect(alignment.controlsLeft).toBeCloseTo(alignment.graphLeft, 0);
  expect(alignment.rangeLeft).toBeCloseTo(alignment.graphLeft, 0);
  const horizontalOverflow = await panel.evaluate((host) => host.shadowRoot.scrollWidth > host.shadowRoot.clientWidth);
  expect(horizontalOverflow).toBe(false);
  if (isMobile) expect(await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)).toBe(false);

  const historyStart = (url) => decodeURIComponent(url.pathname.split("/").at(-1));
  const originalStart = await page.evaluate(() => new Date(window.__panel._applianceDetailHistoryBounds.min).toISOString());
  const originalEnd = await page.evaluate(() => new Date(window.__panel._applianceDetailHistoryBounds.max).toISOString());
  const historyRequestsBeforePaging = historyRequests.length;
  const panEarlier = panel.locator('[data-appliance-history-graph-pan="-0.5"]');
  const panLater = panel.locator('[data-appliance-history-graph-pan="0.5"]');
  await expect(panEarlier).toBeEnabled();
  await expect(panLater).toBeDisabled();
  await panEarlier.click();
  await expect.poll(() => historyRequests.length).toBeGreaterThan(1);
  expect(historyRequests.at(-1).searchParams.get("end_time")).toBe(originalStart);
  await expect(panLater).toBeEnabled();
  await panLater.click();
  await expect.poll(() => historyRequests.at(-1).searchParams.get("end_time")).toBe(originalEnd);
  await expect(panLater).toBeDisabled();
  expect(historyRequests).toHaveLength(historyRequestsBeforePaging + 2);

  const requestsBeforeSevenDays = historyRequests.length;
  await panel.locator('[data-appliance-history-period="168"]').click();
  await expect.poll(() => historyRequests.length).toBeGreaterThan(requestsBeforeSevenDays);
  const sevenDayStart = historyStart(historyRequests.at(-1));
  await panEarlier.click();
  await expect.poll(() => historyRequests.at(-1).searchParams.get("end_time")).toBe(sevenDayStart);
  await expect(dailyCost.locator('[data-appliance-daily-period="30"]')).toBeVisible();
});

test("Appliance Detail ignores an older history response", async ({ page }) => {
  const pendingHistoryResponses = [];
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/appliance_detail")) {
      const payload = apiPayload(url.pathname);
      await route.fulfill({ json: {
        ...payload,
        history: {
          ...payload.history,
          entities: ["sensor.kitchen_power"],
          entity_series: [{ entity_id: "sensor.kitchen_power", unit: "W" }],
        },
      } });
      return true;
    }
    if (url.pathname.includes("/history/period") && url.searchParams.get("filter_entity_id") === "sensor.kitchen_power") {
      const responseValue = pendingHistoryResponses.length + 1;
      await new Promise((resolve) => pendingHistoryResponses.push(() => resolve(route.fulfill({ json: [[{
        entity_id: "sensor.kitchen_power",
        state: String(responseValue),
        last_changed: new Date().toISOString(),
      }]] }))));
      return true;
    }
    return false;
  });
  await page.goto(`${HARNESS}?appliance_detail=1&circuit_id=kitchen`);
  await page.waitForFunction(() => window.__panelReady === true && window.__panel._applianceDetail);
  await expect.poll(() => pendingHistoryResponses.length).toBe(1);
  await page.evaluate(() => {
    void window.__panel._loadApplianceDetailHistory(168, window.__panel._evidenceRequestId, window.__panel._loadedRouteKey);
  });
  await expect.poll(() => pendingHistoryResponses.length).toBe(2);
  await pendingHistoryResponses[1]();
  await expect.poll(() => page.evaluate(() => window.__panel._applianceDetailHistoryHours)).toBe(168);
  const currentBounds = await page.evaluate(() => window.__panel._applianceDetailHistoryBounds);
  await pendingHistoryResponses[0]();
  await expect.poll(() => page.evaluate(() => window.__panel._applianceDetailHistoryBounds)).toEqual(currentBounds);
  await expect.poll(() => page.evaluate(() => window.__panel._applianceDetailChartSeries[0].points[0].value)).toBe(2);
});

test("Appliance Detail omits a cost axis without an effective rate", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/appliance_detail")) return false;
    const payload = apiPayload(url.pathname);
    await route.fulfill({
      json: {
        ...payload,
        daily_totals: payload.daily_totals.map((row) => ({ ...row, cost: null })),
      },
    });
    return true;
  });
  const panel = await openPanel(page, "?appliance_detail=1&circuit_id=kitchen");
  for (const section of await panel.locator(".detail-disclosure > summary").all()) await section.click();
  const dailyCost = panel.locator("[data-appliance-daily-cost]");

  await expect(dailyCost.locator("svg.chart")).toHaveCount(1);
  await expect(dailyCost.locator("[data-chart-right-axis]")).toHaveCount(0);
  await expect(dailyCost.locator('polyline[stroke-dasharray="6 4"]')).toHaveCount(0);
});

test("Review Evidence keeps recommendation data, graph, and actions in order", async ({ page, isMobile }) => {
  test.skip(isMobile, "Mobile route and accessibility coverage runs separately.");
  test.info().annotations.push(
    { type: "allow-browser-error", description: "503 http://127.0.0.1:4173/api/history/period/" },
    { type: "allow-browser-error", description: "Failed to load resource: the server responded with a status of 503" },
  );
  let historyCalls = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.includes("/history/period")) {
      historyCalls += 1;
      if (historyCalls === 1) {
        await route.fulfill({ status: 503, json: { message: "Try again" } });
      } else {
        await route.fulfill({
          json: [
            chartHistory[0],
            [
              { entity_id: "sensor.kitchen_current", state: "2.1", last_changed: "2026-07-13T17:00:00Z" },
              { entity_id: "sensor.kitchen_current", state: "4.9", last_changed: "2026-07-13T18:30:00Z" },
              { entity_id: "sensor.kitchen_current", state: "3.0", last_changed: "2026-07-13T19:30:00Z" },
            ],
          ],
        });
      }
      return true;
    }
    if (!url.pathname.endsWith("/alert_evidence") || !url.searchParams.has("recommendation_id")) {
      return false;
    }
    const selected = {
      ...evidence.setting_recommendations[0],
      graph_entities: ["sensor.kitchen_power", "sensor.kitchen_current"],
      graph_entity_series: [
        { entity_id: "sensor.kitchen_power", unit: "W" },
        { entity_id: "sensor.kitchen_current", unit: "A" },
      ],
      evidence_preview: "Observed Days: 12; Daily P95: 2.5 kWh",
      actions: {
        ...evidence.setting_recommendations[0].actions,
        dismiss: {
          domain: "circuitsetup_energy_analyzer",
          service: "dismiss_setting_recommendation",
          data: { recommendation_id: "energy-threshold" },
        },
      },
    };
    await route.fulfill({ json: { ...evidence, alert: null, selected_recommendation: selected } });
    return true;
  });
  const panel = await openPanel(page, "?circuit_id=kitchen&recommendation_id=energy-threshold");

  await expect(panel.locator("h1")).toHaveText("Review Evidence");
  await expect(panel.getByText("Reviewing evidence for Kitchen Appliances Daily Energy Threshold.")).toHaveCount(1);
  await expect(panel.locator(".recommendation-values")).toContainText("2.2 kWh");
  await expect(panel.locator("[data-retry-alert-history]")).toBeVisible();
  await panel.locator("[data-retry-alert-history]").click();
  await expect(panel.locator("[data-recommendation-evidence-graph] svg.chart")).toBeVisible();
  await expect(panel.locator("[data-recommendation-evidence-graph] svg.chart")).toHaveAttribute("data-chart-right-axis", "A");
  expect(historyCalls).toBe(2);
  const order = await panel.locator(".selected-recommendation-evidence").evaluate((section) => ({
    data: section.querySelector(".recommendation-values").getBoundingClientRect().top,
    graph: section.querySelector("svg.chart").getBoundingClientRect().top,
    actions: section.querySelector(".recommendation-evidence-actions").getBoundingClientRect().top,
  }));
  expect(order.data).toBeLessThan(order.graph);
  expect(order.graph).toBeLessThan(order.actions);
  await expect(panel.getByText("Respond to this alert")).toHaveCount(0);
});

test("Suggested Settings uses a compact support column", async ({ page, isMobile }) => {
  test.skip(isMobile, "The desktop layout is covered here; mobile already stacks the card.");
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/alert_evidence")) return false;
    const recommendation = {
      ...evidence.setting_recommendations[0],
      evidence_preview: "Observed Days: 12; Daily P95: 2.5 kWh",
    };
    await route.fulfill({
      json: {
        ...evidence,
        setting_recommendations: [recommendation],
        ...(url.searchParams.has("recommendation_id")
          ? { selected_recommendation: recommendation }
          : {}),
      },
    });
    return true;
  });

  for (const query of [
    "?review_suggested_settings=1&circuit_id=kitchen",
    "?appliance_detail=1&circuit_id=kitchen",
    "?circuit_id=kitchen&recommendation_id=energy-threshold",
  ]) {
    const panel = await openPanel(page, query);
    const layout = panel.locator(".recommendation-layout").first();
    await expect(layout.locator(".recommendation-evidence")).toContainText("Observed Days: 12");
    for (const support of ["expected-effect", "evidence", "historical-impact", "limitations"]) {
      await expect(layout.locator(`[data-recommendation-support="${support}"]`)).toHaveCount(1);
    }
    const card = await layout.evaluate((element) => {
      const heading = element.querySelector(".recommendation-heading");
      const summary = element.querySelector(".recommendation-summary");
      const support = element.querySelector(".recommendation-support");
      const expectedEffect = support.querySelector('[data-recommendation-support="expected-effect"]');
      const evidence = support.querySelector('[data-recommendation-support="evidence"]');
      const historicalImpact = support.querySelector('[data-recommendation-support="historical-impact"]');
      const limitations = support.querySelector('[data-recommendation-support="limitations"]');
      const evidenceCopy = evidence.querySelector(".recommendation-support-copy");
      const style = (node) => ({
        color: getComputedStyle(node).color,
        fontSize: Number.parseFloat(getComputedStyle(node).fontSize),
      });
      return {
        headingPresent: Boolean(heading),
        headingBottom: heading?.getBoundingClientRect().bottom || 0,
        headingFontSize: heading ? Number.parseFloat(getComputedStyle(heading).fontSize) : null,
        summaryTop: summary.getBoundingClientRect().top,
        summaryLeft: summary.getBoundingClientRect().left,
        supportTop: support.getBoundingClientRect().top,
        supportLeft: support.getBoundingClientRect().left,
        supportAlignContent: getComputedStyle(support).alignContent,
        expectedEffect: style(expectedEffect),
        evidence: style(evidenceCopy),
        historicalImpact: style(historicalImpact),
        limitations: style(limitations),
        twoColumnRows: Array.from(support.querySelectorAll(".recommendation-support-row")).every((row) => (
          getComputedStyle(row).gridTemplateColumns.split(" ").length === 2
        )),
      };
    });
    expect(card.headingPresent).toBe(!query.includes("recommendation_id"));
    expect(card.summaryTop).toBeGreaterThan(card.headingBottom);
    expect(card.supportTop).toBeGreaterThan(card.headingBottom);
    expect(card.supportLeft).toBeGreaterThan(card.summaryLeft);
    expect(card.supportAlignContent).toBe("start");
    expect(card.expectedEffect).toEqual(card.evidence);
    expect(card.historicalImpact).toEqual(card.evidence);
    expect(card.limitations).toEqual(card.evidence);
    if (card.headingFontSize !== null) {
      expect(card.evidence.fontSize).toBeLessThan(card.headingFontSize);
    }
    expect(card.twoColumnRows).toBe(true);
  }
});

test("Suggested Settings labels an unset current value as not set", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/alert_evidence")) return false;
    await route.fulfill({
      json: {
        ...evidence,
        setting_recommendations: [{
          ...evidence.setting_recommendations[0],
          current_value: null,
        }],
      },
    });
    return true;
  });

  const panel = await openPanel(page, "?review_suggested_settings=1&circuit_id=kitchen");
  const values = panel.locator(".recommendation-values").first();

  await expect(values).toContainText("Not set");
  await expect(values).not.toContainText("Unknown");
});

test("alert responses and setting preview actions call their services", async ({ page, isMobile }) => {
  test.skip(isMobile, "Mobile route and accessibility coverage runs separately.");
  await page.clock.install();
  await mockPanelApi(page);
  const panel = await openPanel(page, "?alert_id=alert-kitchen-energy");

  await panel.locator('[data-alert-decision][value="mark_expected"]').check();
  await panel.locator("#apply_alert_decision").click();
  await page.clock.fastForward(8100);
  await panel.locator('[data-alert-decision][value="mark_confirmed"]').check();
  await panel.locator("#apply_alert_decision").click();
  await page.clock.fastForward(8100);
  await panel.locator('[data-alert-decision][value="mark_unhelpful"]').check();
  await panel.locator("#apply_alert_decision").click();
  await page.clock.fastForward(8100);

  const recommendations = panel.locator('[data-alert-disclosure="recommendations"]');
  await recommendations.locator("summary").first().click();
  const preview = recommendations.locator(".setting-impact-preview");
  await expect(preview).toContainText("24");
  await expect(preview).toContainText("Recent history only.");
  await recommendations.locator('[data-recommendation-action="apply"]').click();

  await panel.locator('[data-alert-disclosure="recommendations"] summary').first().click();
  await panel.locator('[data-recommendation-action="reset"]').click();
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.map((call) => call.service))).toEqual([
    "mark_alert_expected",
    "mark_alert_confirmed",
    "mark_alert_unhelpful",
    "apply_setting_recommendation",
    "reset_setting_recommendation",
  ]);
});

test("NILM workspace reviews an assigned session once in the Needs Review lane", async ({ page }) => {
  const sessionId = "nilm-session-1";
  const validateData = {
    circuit_id: "mains",
    session_id: sessionId,
    assignment_id: "dishwasher",
  };
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const validated = await page.evaluate(() => window.__serviceCalls?.some((call) => (
      call.service === "validate_nilm_session"
      && call.data?.session_id === "nilm-session-1"
    )) || false);
    const payload = structuredClone(apiPayload(url.pathname));
    const session = payload.sessions.find((item) => item.session_id === sessionId);
    session.assignment_id = "dishwasher";
    session.ambiguous = false;
    session.actions = {
      validate: {
        domain: "circuitsetup_energy_analyzer",
        service: "validate_nilm_session",
        data: validateData,
      },
      reject: {
        domain: "circuitsetup_energy_analyzer",
        service: "reject_nilm_session",
        data: validateData,
      },
    };
    payload.lanes.needs_review = {
      ...payload.lanes.needs_review,
      signature_ids: [],
      session_ids: validated ? [] : [sessionId],
    };
    payload.lane_counts.needs_review = validated ? 0 : 1;
    if (validated) {
      payload.sessions = payload.sessions.filter((item) => item.session_id !== sessionId);
    }
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  const reviewCard = panel.locator(`[data-nilm-review-item="session:${sessionId}"]`);

  await expect(reviewCard).toHaveCount(1);
  await expect(panel.locator("[data-nilm-session-validation-card]")).toHaveCount(0);
  await reviewCard.click();

  const inspector = panel.locator("[data-nilm-review-inspector]");
  await expect(inspector).toBeVisible();
  await expect(inspector.locator('[data-nilm-session-action="validate"]')).toHaveText("Correct");
  await expect(inspector.locator('[data-nilm-session-action="reject"]')).toHaveText("Wrong appliance");
  await expect(inspector.locator("[data-nilm-session-interval-index]")).toHaveText("Adjust Interval");
  await inspector.locator('[data-nilm-session-action="validate"]').click();

  await expect.poll(() => page.evaluate(() => window.__serviceCalls.find((call) => (
    call.service === "validate_nilm_session"
  )))).toMatchObject({
    domain: "circuitsetup_energy_analyzer",
    service: "validate_nilm_session",
    data: validateData,
  });
  await expect(reviewCard).toHaveCount(0);
});

test("NILM review supports decisions and interval labeling", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const assignmentCalled = await page.evaluate(() => window.__serviceCalls?.some((call) => (
      call.service === "assign_session_to_appliance"
      && call.data?.session_id === "nilm-session-0"
    )) || false);
    const payload = structuredClone(apiPayload(url.pathname));
    payload.source = { ...payload.source, source_kind: "mains" };
    const session = payload.sessions.find((item) => item.session_id === "nilm-session-0");
    session.actions = {
      assign: {
        domain: "circuitsetup_energy_analyzer",
        service: "assign_session_to_appliance",
        data: {
          circuit_id: "mains",
          session_id: "nilm-session-0",
          signature_fingerprint: "signature-1",
        },
        requires: ["label"],
        assignment_options: [
          { value: "mains-configured-primary", label: "Configured primary: HVAC 2" },
        ],
      },
    };
    payload.lanes.needs_review = {
      ...payload.lanes.needs_review,
      signature_ids: [],
      session_ids: assignmentCalled ? [] : ["nilm-session-0"],
    };
    if (assignmentCalled) {
      session.assignment_id = "mains-configured-primary";
      payload.assignments.push({
        ...payload.assignments[0],
        assignment_id: "mains-configured-primary",
        appliance_id: "mains-configured-primary",
        display_name: "HVAC 2",
        session_ids: ["nilm-session-0"],
        signature_fingerprints: ["signature-1"],
        label_interval_ids: [],
      });
      payload.lanes.assigned.assignment_ids = [
        ...payload.lanes.assigned.assignment_ids,
        "mains-configured-primary",
      ];
      payload.lane_counts.needs_review = 0;
      payload.lane_counts.assigned = 2;
    }
    payload.known_load_overlays = [{ circuit_id: "fridge", name: "Fridge", entity_ids: ["sensor.fridge_power"] }];
    payload.history = {
      ...payload.history,
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      max_hours: 24,
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  const homeAssistantTimeZone = "America/New_York";
  await page.evaluate((timeZone) => {
    window.__panel._hass.config.time_zone = timeZone;
  }, homeAssistantTimeZone);
  await expect(panel.getByText("Suggested Settings", { exact: true })).toHaveCount(0);
  await expect(panel.getByText("Applied Suggested Settings", { exact: true })).toHaveCount(0);
  await expect(panel.locator("[data-nilm-secondary-details]")).toHaveCount(0);
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  await expect(panel.getByRole("heading", { name: "Known Load Overlays" })).toBeVisible();

  await expect(panel.getByText("This detection matches Unknown 900 W load; this decision applies to the signature and future matching detections.")).toBeVisible();
  await expect(panel.locator('[data-nilm-decision][value="mark_expected"]')).toHaveCount(0);
  await panel.getByRole("button", { name: "Identify appliance", exact: true }).click();
  await panel.locator('[data-nilm-existing-assignment="session_0"]').selectOption("mains-configured-primary");
  await panel.locator("[data-nilm-apply-decision]").click();

  await panel.locator('[data-nilm-lane="assigned"]').click();
  await panel.locator("[data-nilm-assignment-advanced] > summary").click();
  await panel.locator('[data-nilm-assignment-action="validate_history"]').click();
  await panel.locator("[data-nilm-sensitivity] > summary").click();
  await panel.locator("[data-nilm-sensitivity-action]").click();

  await page.evaluate(() => window.__panel._callNilmLabelIntervalAction(0, "adjust"));
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  await panel.locator("[data-nilm-open-interval-editor]").click();
  await expect(panel.locator('[data-nilm-label-interval-input="observed_transition_w"]')).toHaveCount(0);
  await panel.locator('[data-nilm-label-interval-input="label"]').fill("Dishwasher");
  await panel.locator('[data-nilm-label-interval-input="appliance_profile"]').selectOption("dishwasher");
  const intervalStart = "2026-07-13T18:00:00.000Z";
  const intervalEnd = "2026-07-13T18:45:00.000Z";
  const localIntervalStart = await datetimeLocalValue(page, intervalStart, homeAssistantTimeZone);
  const localIntervalEnd = await datetimeLocalValue(page, intervalEnd, homeAssistantTimeZone);
  await panel.locator('[data-nilm-label-interval-input="start"]').fill(localIntervalStart);
  await panel.locator('[data-nilm-label-interval-input="end"]').fill(localIntervalEnd);
  await page.evaluate(() => {
    window.__panel._nilmWorkspace.actions.label_interval.service = "save_nilm_interval_changes";
  });
  await panel.locator('[data-nilm-label-interval-action="save"]').click();

  await expect.poll(() => page.evaluate(() => window.__serviceCalls.map((call) => call.service))).toEqual([
    "assign_session_to_appliance",
    "validate_nilm_assignment_history",
    "set_nilm_detection_sensitivity",
    "save_nilm_interval_changes",
  ]);
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    data: {
      intervals: [{ start: intervalStart, end: intervalEnd }],
      removed_interval_ids: [],
    },
  });
  await panel.locator("[data-nilm-secondary-collections] > summary").click();
  await toHaveNoViolations(page);
});

test("Needs Review session assignment uses the canonical session action", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const assignmentCalled = await page.evaluate(() => window.__serviceCalls?.some((call) => (
      call.service === "assign_session_to_appliance"
      && call.data?.session_id === "nilm-session-0"
    )) || false);
    const payload = structuredClone(apiPayload(url.pathname));
    const session = payload.sessions.find((item) => item.session_id === "nilm-session-0");
    session.signature_review.actions.assign.assignment_options = [
      { value: "dishwasher", label: "Dishwasher" },
    ];
    session.actions = {
      assign: {
        domain: "circuitsetup_energy_analyzer",
        service: "assign_session_to_appliance",
        data: {
          circuit_id: "mains",
          session_id: "nilm-session-0",
          signature_fingerprint: "signature-1",
        },
        requires: ["label"],
        assignment_options: [{ value: "dishwasher", label: "Dishwasher" }],
      },
    };
    payload.lanes.needs_review = {
      ...payload.lanes.needs_review,
      signature_ids: [],
      session_ids: assignmentCalled ? [] : ["nilm-session-0"],
    };
    if (assignmentCalled) {
      session.assignment_id = "dishwasher";
      payload.assignments[0].session_ids = ["nilm-session-0"];
      payload.assignments[0].signature_fingerprints = ["signature-1"];
    }
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await panel.getByRole("button", { name: "Identify appliance", exact: true }).click();
  await panel.locator('[data-nilm-existing-assignment="session_0"]').selectOption("dishwasher");
  await panel.locator("[data-nilm-apply-decision]").click();

  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "assign_session_to_appliance",
    data: {
      session_id: "nilm-session-0",
      signature_fingerprint: "signature-1",
      assignment_id: "dishwasher",
      label: "Dishwasher",
    },
  });
});

test("Needs Review session assignment accepts a duration-bound session alias", async ({ page }) => {
  const originalSessionId = "nilm-session-0";
  const reopenedSessionId = "nilm-session-reopened";
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const assignmentCalled = await page.evaluate(() => window.__serviceCalls?.some((call) => (
      call.service === "assign_session_to_appliance"
      && call.data?.session_id === "nilm-session-0"
    )) || false);
    const payload = structuredClone(apiPayload(url.pathname));
    const session = payload.sessions.find((item) => item.session_id === originalSessionId);
    session.signature_review.actions.assign.assignment_options = [
      { value: "dishwasher", label: "Dishwasher" },
    ];
    session.actions = {
      assign: {
        domain: "circuitsetup_energy_analyzer",
        service: "assign_session_to_appliance",
        data: {
          circuit_id: "mains",
          session_id: originalSessionId,
          signature_fingerprint: "signature-1",
        },
        requires: ["label"],
        assignment_options: [{ value: "dishwasher", label: "Dishwasher" }],
      },
    };
    payload.lanes.needs_review = {
      ...payload.lanes.needs_review,
      signature_ids: [],
      session_ids: assignmentCalled ? [] : [originalSessionId],
    };
    if (assignmentCalled) {
      session.session_id = reopenedSessionId;
      session.assignment_id = "dishwasher";
      session.end = null;
      session._duration_bound_close = { session_id: originalSessionId };
      delete session.actions;
      delete session.signature_review;
      payload.assignments[0].session_ids = [reopenedSessionId];
      payload.assignments[0].signature_fingerprints = ["signature-1"];
    }
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await panel.getByRole("button", { name: "Identify appliance", exact: true }).click();
  await panel.locator('[data-nilm-existing-assignment="session_0"]').selectOption("dishwasher");
  await panel.locator("[data-nilm-apply-decision]").click();

  await expect.poll(() => page.evaluate(({ originalSessionId, reopenedSessionId }) => ({
    persisted: window.__panel._nilmSessionAssignmentPersisted(
      originalSessionId,
      "dishwasher",
    ),
    sessionIds: window.__panel._nilmWorkspace.assignments[0].session_ids,
  }), { originalSessionId, reopenedSessionId })).toEqual({
    persisted: true,
    sessionIds: [reopenedSessionId],
  });
  await expect(panel.getByText(
    "The NILM session assignment was not retained after refresh. Try again.",
    { exact: true },
  )).toHaveCount(0);
});

test("Needs Review session assignment accepts a revised on-edge session", async ({ page }) => {
  const originalSessionId = "nilm-session-original";
  const revisedSessionId = "nilm-session-revised";
  const onEdgeId = "nilm-on-edge-1";
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const assignmentCalled = await page.evaluate(() => window.__serviceCalls?.some((call) => (
      call.service === "assign_session_to_appliance"
      && call.data?.session_id === "nilm-session-original"
    )) || false);
    const payload = structuredClone(apiPayload(url.pathname));
    const session = payload.sessions.find((item) => item.session_id === "nilm-session-0");
    session.session_id = originalSessionId;
    session.on_edge_id = onEdgeId;
    session.signature_review.actions.assign.assignment_options = [
      { value: "dishwasher", label: "Dishwasher" },
    ];
    session.actions = {
      assign: {
        domain: "circuitsetup_energy_analyzer",
        service: "assign_session_to_appliance",
        data: {
          circuit_id: "mains",
          session_id: originalSessionId,
          signature_fingerprint: "signature-1",
          on_edge_id: onEdgeId,
        },
        requires: ["label"],
        assignment_options: [{ value: "dishwasher", label: "Dishwasher" }],
      },
    };
    payload.lanes.needs_review = {
      ...payload.lanes.needs_review,
      signature_ids: [],
      session_ids: assignmentCalled ? [] : [originalSessionId],
    };
    if (assignmentCalled) {
      session.assignment_id = "dishwasher";
      delete session.actions;
      delete session.signature_review;
      payload.sessions.push({
        ...structuredClone(session),
        session_id: revisedSessionId,
      });
      payload.assignments[0].session_ids = [revisedSessionId];
      payload.assignments[0].signature_fingerprints = ["signature-1"];
    }
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await panel.getByRole("button", { name: "Identify appliance", exact: true }).click();
  await panel.locator('[data-nilm-existing-assignment="session_0"]').selectOption("dishwasher");
  await panel.locator("[data-nilm-apply-decision]").click();

  await expect.poll(() => page.evaluate((expected) => ({
    persisted: window.__panel._nilmSessionAssignmentPersisted(
      expected.originalSessionId,
      "dishwasher",
      expected.onEdgeId,
    ),
    onEdgeId: window.__serviceCalls.find(
      (call) => call.service === "assign_session_to_appliance",
    )?.data?.on_edge_id,
  }), { originalSessionId, onEdgeId })).toEqual({
    persisted: true,
    onEdgeId,
  });
  await expect(panel.getByText(
    "The NILM session assignment was not retained after refresh. Try again.",
    { exact: true },
  )).toHaveCount(0);
});

test("Needs Review session assignment preserves review state when assignment membership is missing", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const assignmentCalled = await page.evaluate(() => window.__serviceCalls?.some((call) => (
      call.service === "assign_session_to_appliance"
      && call.data?.session_id === "nilm-session-0"
    )) || false);
    const payload = structuredClone(apiPayload(url.pathname));
    const session = payload.sessions.find((item) => item.session_id === "nilm-session-0");
    session.signature_review.actions.assign.assignment_options = [
      { value: "dishwasher", label: "Dishwasher" },
    ];
    session.actions = {
      assign: {
        domain: "circuitsetup_energy_analyzer",
        service: "assign_session_to_appliance",
        data: {
          circuit_id: "mains",
          session_id: "nilm-session-0",
          signature_fingerprint: "signature-1",
        },
        requires: ["label"],
        assignment_options: [{ value: "dishwasher", label: "Dishwasher" }],
      },
    };
    payload.lanes.needs_review = {
      ...payload.lanes.needs_review,
      signature_ids: [],
      session_ids: ["nilm-session-0"],
    };
    if (assignmentCalled) {
      session.assignment_id = "dishwasher";
      payload.assignments[0].session_ids = [];
      payload.assignments[0].signature_fingerprints = ["signature-1"];
    }
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await panel.getByRole("button", { name: "Identify appliance", exact: true }).click();
  await panel.locator('#nilm_label_session_0').fill("Keep this review label");
  await panel.locator('[data-nilm-existing-assignment="session_0"]').selectOption("dishwasher");
  await panel.locator("[data-nilm-apply-decision]").click();

  await expect(panel.getByText(
    "The NILM session assignment was not retained after refresh. Try again.",
    { exact: true },
  )).toBeVisible();
  await expect(panel.locator(".inline-feedback.success")).toHaveCount(0);
  await expect(panel.locator('[data-nilm-review-item="session:nilm-session-0"]'))
    .toHaveAttribute("aria-pressed", "true");
  await expect.poll(() => page.evaluate(() => ({
    decision: window.__panel._nilmDecisionDrafts.get("signature-1"),
    label: window.__panel._nilmLabelDrafts.get("signature-1"),
  }))).toMatchObject({
    decision: { decision: "identify", identifyMode: "assign", assignmentId: "dishwasher" },
    label: "Keep this review label",
  });
});

test("Needs Review session assignment leaves shared-signature siblings queued", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const assignmentCalled = await page.evaluate(() => window.__serviceCalls?.some((call) => (
      call.service === "assign_session_to_appliance"
      && call.data?.session_id === "nilm-session-0"
    )) || false);
    const payload = structuredClone(apiPayload(url.pathname));
    const session = payload.sessions.find((item) => item.session_id === "nilm-session-0");
    const sibling = {
      ...structuredClone(session),
      session_id: "nilm-session-sibling",
      on_edge_id: "nilm-on-edge-sibling",
      off_edge_id: "nilm-off-edge-sibling",
      start: "2026-06-02T13:00:00+00:00",
      end: "2026-06-02T13:15:00+00:00",
    };
    payload.sessions.push(sibling);
    session.signature_review.actions.assign.assignment_options = [
      { value: "dishwasher", label: "Dishwasher" },
    ];
    session.actions = {
      assign: {
        domain: "circuitsetup_energy_analyzer",
        service: "assign_session_to_appliance",
        data: {
          circuit_id: "mains",
          session_id: "nilm-session-0",
          signature_fingerprint: "signature-1",
        },
        requires: ["label"],
        assignment_options: [{ value: "dishwasher", label: "Dishwasher" }],
      },
    };
    payload.lanes.needs_review = {
      ...payload.lanes.needs_review,
      signature_ids: [],
      session_ids: assignmentCalled
        ? ["nilm-session-sibling"]
        : ["nilm-session-0", "nilm-session-sibling"],
    };
    if (assignmentCalled) {
      session.assignment_id = "dishwasher";
      payload.assignments[0].session_ids = ["nilm-session-0"];
      payload.assignments[0].signature_fingerprints = [];
    }
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await panel.getByRole("button", { name: "Identify appliance", exact: true }).click();
  await panel.locator('#nilm_label_session_0').fill("Keep this review label");
  await panel.locator('[data-nilm-existing-assignment="session_0"]').selectOption("dishwasher");
  await panel.locator("[data-nilm-apply-decision]").click();

  await expect(panel.getByText(
    "The NILM session assignment was not retained after refresh. Try again.",
    { exact: true },
  )).toHaveCount(0);
  await expect(panel.locator('[data-nilm-review-item="session:nilm-session-0"]'))
    .toHaveCount(0);
  await expect(panel.locator('[data-nilm-review-item="session:nilm-session-sibling"]'))
    .toHaveAttribute("aria-pressed", "true");
  await expect.poll(() => page.evaluate(() => window.__panel._inlineFeedback))
    .toMatchObject({ kind: "success" });
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.filter((call) => (
    call.service === "assign_session_to_appliance"
  )).length)).toBe(1);
});

test("NILM session assignment keeps the selected existing appliance across rerenders", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const assignmentCalled = await page.evaluate(() => window.__serviceCalls?.some((call) => (
      call.service === "assign_session_to_appliance"
      && call.data?.session_id === "nilm-session-0"
    )) || false);
    const payload = structuredClone(apiPayload(url.pathname));
    const session = payload.sessions.find((item) => item.session_id === "nilm-session-0");
    delete session.signature_review;
    session.actions = {
      assign: {
        domain: "circuitsetup_energy_analyzer",
        service: "assign_session_to_appliance",
        data: {
          circuit_id: "mains",
          session_id: "nilm-session-0",
          signature_fingerprint: "signature-1",
        },
        requires: ["label"],
        assignment_options: [{ value: "dishwasher", label: "Dishwasher" }],
      },
    };
    payload.lanes.needs_review = {
      ...payload.lanes.needs_review,
      signature_ids: [],
      session_ids: assignmentCalled ? [] : ["nilm-session-0"],
    };
    if (assignmentCalled) {
      session.assignment_id = "dishwasher";
      payload.assignments[0].session_ids = ["nilm-session-0"];
      payload.assignments[0].signature_fingerprints = ["signature-1"];
    }
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  const existingAssignment = panel.locator('[data-nilm-existing-assignment="sessions_0"]');
  await expect(existingAssignment).toHaveCount(1);
  await existingAssignment.selectOption("dishwasher");
  await expect(existingAssignment).toHaveValue("dishwasher");
  await page.evaluate(() => window.__panel._render());
  await expect(existingAssignment).toHaveValue("dishwasher");
  await existingAssignment.selectOption("");
  await expect(existingAssignment).toHaveValue("");
  await expect.poll(() => page.evaluate(() => window.__panel._nilmSessionAssignmentDrafts.get("nilm-session-0")))
    .toBe("");
  const applianceName = panel.locator('[data-nilm-session-label-key="nilm-session-0"]');
  await expect(applianceName).toHaveCount(1);
  await applianceName.fill("Window AC");
  await expect(applianceName).toHaveValue("Window AC");
  await applianceName.fill("");
  await expect(applianceName).toHaveValue("");
  await expect.poll(() => page.evaluate(() => ({
    has: window.__panel._nilmSessionLabelDrafts.has("nilm-session-0"),
    value: window.__panel._nilmSessionLabelDrafts.get("nilm-session-0"),
  }))).toEqual({ has: true, value: "" });
  await existingAssignment.selectOption("dishwasher");
  await panel.locator('[data-nilm-session-action="assign"]').last().click();

  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "assign_session_to_appliance",
    data: {
      assignment_id: "dishwasher",
      label: "Dishwasher",
      session_id: "nilm-session-0",
    },
  });
  await expect(panel.locator('[data-nilm-session-label-key="nilm-session-0"]')).toHaveCount(0);
  await expect(panel.locator('[data-nilm-review-item="session:nilm-session-0"]')).toHaveCount(0);
});

test("NILM session assignment preserves drafts when refreshed session ownership is missing", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const assignmentCalled = await page.evaluate(() => window.__serviceCalls?.some((call) => (
      call.service === "assign_session_to_appliance"
      && call.data?.session_id === "nilm-session-0"
    )) || false);
    const payload = structuredClone(apiPayload(url.pathname));
    const session = payload.sessions.find((item) => item.session_id === "nilm-session-0");
    delete session.signature_review;
    session.actions = {
      assign: {
        domain: "circuitsetup_energy_analyzer",
        service: "assign_session_to_appliance",
        data: {
          circuit_id: "mains",
          session_id: "nilm-session-0",
          signature_fingerprint: "signature-1",
        },
        requires: ["label"],
        assignment_options: [{ value: "dishwasher", label: "Dishwasher" }],
      },
    };
    payload.lanes.needs_review = {
      ...payload.lanes.needs_review,
      signature_ids: [],
      session_ids: ["nilm-session-0"],
    };
    if (assignmentCalled) {
      delete session.assignment_id;
      payload.assignments[0].session_ids = ["nilm-session-0"];
      payload.assignments[0].signature_fingerprints = ["signature-1"];
    }
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await panel.locator('[data-nilm-session-label-key="nilm-session-0"]').last().fill("Keep Window AC");
  await panel.locator('[data-nilm-existing-assignment="sessions_0"]').last().selectOption("dishwasher");
  await panel.locator('[data-nilm-session-action="assign"]').last().click();

  await expect(panel.getByText(
    "The NILM session assignment was not retained after refresh. Try again.",
    { exact: true },
  )).toBeVisible();
  await expect(panel.locator(".inline-feedback.success")).toHaveCount(0);
  await expect(panel.locator('[data-nilm-review-item="session:nilm-session-0"]'))
    .toHaveAttribute("aria-pressed", "true");
  const applianceName = panel.locator('[data-nilm-session-label-key="nilm-session-0"]');
  await expect(applianceName).toHaveCount(1);
  await expect(applianceName).toHaveValue("Keep Window AC");
  await expect.poll(() => page.evaluate(() => ({
    assignment: window.__panel._nilmSessionAssignmentDrafts.get("nilm-session-0"),
    label: window.__panel._nilmSessionLabelDrafts.get("nilm-session-0"),
  }))).toEqual({ assignment: "dishwasher", label: "Keep Window AC" });
});

test("assigned NILM intervals can be labeled, inspected, and removed", async ({ page }) => {
  let workspaceLoads = 0;
  const historyWindows = [];
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      historyWindows.push({
        start: url.searchParams.get("start"),
        end: url.searchParams.get("end"),
      });
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T17:30:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "950", last_changed: "2026-07-13T18:05:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T18:45:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T19:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-14T14:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "800", last_changed: "2026-07-14T17:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-14T20:00:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    workspaceLoads += 1;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      start: "2026-07-14T14:00:00Z",
      end: "2026-07-14T20:00:00Z",
      hours: 6,
      max_hours: 24,
      entities: ["sensor.mains_power"],
      source_entities: ["sensor.mains_power"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=6",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=6",
    };
    payload.label_intervals.push({
      ...payload.label_intervals[0],
      interval_id: "interval-2",
      label: "Second interval",
    });
    payload.assignments[0].label_interval_ids.push("interval-2");
    if (workspaceLoads > 1) {
      payload.label_intervals = payload.label_intervals.filter(
        (interval) => interval.interval_id === "interval-1",
      );
      payload.assignments[0].label_interval_ids = ["interval-1"];
    }
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await expect(panel.locator("svg[data-chart-start]")).toBeVisible();
  await expect(panel.locator("[data-nilm-open-interval-editor]")).toBeVisible();
  await panel.locator("[data-nilm-open-interval-editor]").click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toBeVisible();
  await panel.locator("[data-nilm-cancel-interval-editor]").click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);

  const homeAssistantTimeZone = "America/New_York";
  await page.evaluate((timeZone) => {
    window.__panel._hass.config.time_zone = timeZone;
  }, homeAssistantTimeZone);
  await panel.locator('[data-nilm-lane="assigned"]').click();
  const savedIntervals = panel.locator("[data-nilm-assigned-intervals] .metric");
  await expect(savedIntervals).toHaveCount(2);
  const savedInterval = savedIntervals.nth(1);
  await expect(savedInterval).toContainText("Labeled interval");
  const initialHistoryRequests = historyWindows.length;
  await savedInterval.locator('[data-nilm-label-interval-action="adjust"]').click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  await panel.locator("[data-nilm-edit-focused-interval]").click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toBeVisible();
  await expect(panel.locator('[data-nilm-label-interval-input="start"]')).toHaveValue(
    await datetimeLocalValue(page, "2026-07-13T18:00:00Z", homeAssistantTimeZone),
  );
  await expect(panel.locator('[data-nilm-label-interval-input="end"]')).toHaveValue(
    await datetimeLocalValue(page, "2026-07-13T18:45:00Z", homeAssistantTimeZone),
  );
  await expect(panel.locator('[data-nilm-label-interval-input="label"]')).toHaveValue("Second interval");
  await expect.poll(() => historyWindows.length).toBe(initialHistoryRequests + 1);
  const adjustedWindow = historyWindows.at(-1);
  expect(Date.parse(adjustedWindow.start)).toBeLessThanOrEqual(Date.parse("2026-07-13T17:55:00Z"));
  expect(Date.parse(adjustedWindow.end)).toBeGreaterThanOrEqual(Date.parse("2026-07-13T18:50:00Z"));
  const band = panel.locator('.nilm-session-band[data-nilm-band-kind="draft"]');
  await expect(band).toHaveCount(1);
  await expect(band).toHaveAttribute("data-nilm-selected", "true");

  const originalX = await band.getAttribute("x");
  await panel.locator('[data-nilm-label-interval-input="start"]').fill(
    await datetimeLocalValue(page, "2026-07-13T18:05:00Z", homeAssistantTimeZone),
  );
  await expect.poll(() => band.getAttribute("x")).not.toBe(originalX);

  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval.start))
    .toBe(Date.parse("2026-07-13T18:05:00Z"));
  const beforeOutsideEdit = historyWindows.length;
  await panel.locator('[data-nilm-label-interval-input="start"]').fill(
    await datetimeLocalValue(page, "2026-07-13T17:40:00Z", homeAssistantTimeZone),
  );
  await expect.poll(() => historyWindows.length).toBe(beforeOutsideEdit);

  await panel.locator('[data-nilm-label-interval-input="start"]').fill(
    await datetimeLocalValue(page, "2026-07-13T16:40:00Z", homeAssistantTimeZone),
  );
  await expect.poll(() => historyWindows.length).toBe(beforeOutsideEdit + 1);

  const beforeInvalidEdit = historyWindows.length;
  await panel.locator('[data-nilm-label-interval-input="end"]').fill(
    await datetimeLocalValue(page, "2026-07-13T16:30:00Z", homeAssistantTimeZone),
  );
  await expect.poll(() => historyWindows.length).toBe(beforeInvalidEdit);
  await expect(panel.locator('[data-nilm-label-interval-action="save"]')).toBeDisabled();
  await toHaveNoViolations(page);

  await panel.locator('[data-nilm-label-interval-input="end"]').fill(
    await datetimeLocalValue(page, "2026-07-13T18:45:00Z", homeAssistantTimeZone),
  );
  await panel.locator('[data-nilm-label-interval-input="start"]').fill(
    await datetimeLocalValue(page, "2026-07-13T18:00:00Z", homeAssistantTimeZone),
  );
  await page.evaluate(() => {
    window.__panel._nilmWorkspace.actions.label_interval.service = "save_nilm_interval_changes";
  });
  const callsBeforeRemoval = await page.evaluate(() => window.__serviceCalls.length);
  await panel.locator('[data-nilm-interval-editor] [data-nilm-remove-interval="0"]').click();
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.length)).toBe(callsBeforeRemoval);
  await panel.locator('[data-nilm-label-interval-action="save"]').click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => (
    window.__panel._nilmWorkspace.label_intervals.map((interval) => interval.interval_id)
  ))).toEqual(["interval-1"]);
  await expect.poll(() => page.evaluate(() => (
    window.__panel._nilmFocusedLabelInterval()?.interval_id || null
  ))).toBeNull();
  await expect(panel.locator('.nilm-session-band[data-nilm-band-kind="label"][data-nilm-selected="true"]')).toHaveCount(0);
  await expect(panel.locator("[data-nilm-edit-focused-interval]")).toHaveCount(0);
  await expect(panel.locator("[data-nilm-open-interval-editor]")).toBeVisible();
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "save_nilm_interval_changes",
    data: { intervals: [], removed_interval_ids: ["interval-2"] },
  });
});

test("NILM identified interval review cards focus the graph", async ({ page }) => {
  const historyWindows = [];
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      historyWindows.push({
        start: url.searchParams.get("start"),
        end: url.searchParams.get("end"),
      });
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T17:55:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T18:45:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = { ...payload.history, api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8", fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8" };
    payload.lanes.needs_review = { ...payload.lanes.needs_review, interval_ids: ["interval-1"] };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator('[data-nilm-review-item="interval:interval-1"]').click();

  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T18:00:00Z"),
    end: Date.parse("2026-07-13T18:45:00Z"),
    interval_id: "interval-1",
  });
  await expect(panel.locator('.nilm-session-band[data-nilm-band-kind="label"][data-nilm-selected="true"]')).toHaveCount(1);
  expect(Date.parse(historyWindows.at(-1).start)).toBeLessThanOrEqual(Date.parse("2026-07-13T17:55:00Z"));
  expect(Date.parse(historyWindows.at(-1).end)).toBeGreaterThanOrEqual(Date.parse("2026-07-13T18:50:00Z"));
});

test("open non-ambiguous NILM review sessions select without opening the editor", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.sessions[0] = {
      ...payload.sessions[0],
      session_id: "open-session-1",
      end: null,
      duration_seconds: null,
      off_delta_w: null,
    };
    payload.lanes.needs_review = {
      ...payload.lanes.needs_review,
      signature_ids: ["signature-1"],
      session_ids: ["open-session-1"],
    };
    payload.lane_counts.needs_review = 2;
    payload.history = {
      ...payload.history,
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  const reviewCard = panel.locator('[data-nilm-review-item="session:open-session-1"]');

  await reviewCard.click();

  const reviewInspector = panel.locator("[data-nilm-review-inspector]");
  await expect(reviewCard).toHaveAttribute("aria-pressed", "true");
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  await expect(reviewInspector).toBeVisible();
  await expect(reviewInspector.getByRole("button", { name: "Identify appliance", exact: true })).toBeVisible();
  await reviewInspector.locator("[data-nilm-review-advanced] > summary").click();
  await expect(reviewInspector.locator('[data-nilm-decision][value="ignore"]')).toBeVisible();
});

test("New NILM review signatures load their latest session on the graph", async ({ page }) => {
  const historyWindows = [];
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      historyWindows.push({
        start: url.searchParams.get("start"),
        end: url.searchParams.get("end"),
      });
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.sessions = [{
      ...payload.sessions[0],
      signature_fingerprint: "stored-v2-fingerprint",
    }];
    payload.history = {
      ...payload.history,
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  const reviewCard = panel.locator('[data-nilm-review-item="signature:signature-1"]');

  await reviewCard.click();

  await expect(reviewCard).toHaveAttribute("aria-pressed", "true");
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => (
    window.__panel._nilmSignatureSessions("signature-1").map((session) => session.session_id)
  ))).toEqual(["nilm-session-0", "nilm-session-1"]);
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedOccurrence())).toMatchObject({
    session_id: "nilm-session-1",
    start: "2026-07-13T18:00:00Z",
    end: "2026-07-13T18:45:00Z",
  });
  await expect(
    panel.locator('.nilm-session-band[data-nilm-session-start="2026-07-13T18:00:00Z"][data-nilm-selected="true"]'),
  ).toHaveCount(1);
  expect(Date.parse(historyWindows.at(-1).start)).toBeLessThanOrEqual(Date.parse("2026-07-13T17:55:00Z"));
  expect(Date.parse(historyWindows.at(-1).end)).toBeGreaterThanOrEqual(Date.parse("2026-07-13T18:50:00Z"));
});

function nilmGraphFocusHistoryFixture() {
  return [[
    { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T15:55:00Z", effective_role: "real_power", source_unit: "W" },
    { entity_id: "sensor.mains_power", state: "700", last_changed: "2026-07-13T16:00:00Z", effective_role: "real_power", source_unit: "W" },
    { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T16:30:00Z", effective_role: "real_power", source_unit: "W" },
    { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T17:55:00Z", effective_role: "real_power", source_unit: "W" },
    { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
    { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T18:45:00Z", effective_role: "real_power", source_unit: "W" },
  ]];
}

function nilmGraphFocusWorkspaceFixture(pathname) {
  const payload = structuredClone(apiPayload(pathname));
  payload.history = {
    ...payload.history,
    api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
  };
  payload.assignments.push({
    assignment_id: "empty-assignment",
    appliance_id: "empty-assignment",
    display_name: "Empty assignment",
    state: "assigned",
    signature_fingerprints: [],
    label_interval_ids: [],
  });
  payload.label_intervals.push(
    {
      ...payload.label_intervals[0],
      interval_id: "interval-missing-start",
      assignment_id: "",
      label: "Missing start",
      start: "",
      end: "2026-07-13T17:30:00Z",
    },
    {
      ...payload.label_intervals[0],
      interval_id: "interval-reversed",
      assignment_id: "",
      label: "Reversed interval",
      start: "2026-07-13T17:30:00Z",
      end: "2026-07-13T17:00:00Z",
    },
  );
  payload.lanes.needs_review = {
    ...payload.lanes.needs_review,
    interval_ids: ["interval-1", "interval-missing-start", "interval-reversed"],
  };
  payload.lanes.assigned = {
    ...payload.lanes.assigned,
    assignment_ids: ["dishwasher", "empty-assignment"],
  };
  return payload;
}

test("NILM stale targeted routes cannot replace newer graph focus", async ({ page }) => {
  let historyRequests = 0;
  let releaseFirstHistory;
  let markFirstHistoryStarted;
  let markFirstHistoryFulfilled;
  const firstHistoryStarted = new Promise((resolve) => { markFirstHistoryStarted = resolve; });
  const firstHistoryFulfilled = new Promise((resolve) => { markFirstHistoryFulfilled = resolve; });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      historyRequests += 1;
      if (historyRequests === 1) {
        const released = new Promise((resolve) => { releaseFirstHistory = resolve; });
        markFirstHistoryStarted();
        await released;
        await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
        markFirstHistoryFulfilled();
        return true;
      }
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    await route.fulfill({ json: nilmGraphFocusWorkspaceFixture(url.pathname) });
    return true;
  });

  const oldQuery = "?nilm_workspace=1&circuit_id=mains&interval_id=interval-1";
  await page.goto(`${HARNESS}${oldQuery}`);
  await page.waitForFunction(() => window.__panelReady === true);
  const panel = page.locator("circuitsetup-energy-analyzer-panel");
  await firstHistoryStarted;
  await page.evaluate((oldRouteKey) => {
    const original = window.__panel._isCurrentRequest.bind(window.__panel);
    window.__panel.__staleRouteBoundaryChecks = 0;
    window.__panel._isCurrentRequest = (requestId, routeKey) => {
      const current = original(requestId, routeKey);
      if (!current && routeKey === oldRouteKey) {
        window.__panel.__staleRouteBoundaryChecks += 1;
      }
      return current;
    };
  }, `${HARNESS}${oldQuery}`);
  await page.evaluate(() => {
    history.pushState({}, "", `${location.pathname}?nilm_workspace=1&circuit_id=mains&session_id=nilm-session-0`);
  });
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T16:00:00Z"),
    end: Date.parse("2026-07-13T16:30:00Z"),
  });

  releaseFirstHistory();
  await firstHistoryFulfilled;
  await expect.poll(() => page.evaluate(() => window.__panel.__staleRouteBoundaryChecks)).toBeGreaterThan(0);
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T16:00:00Z"),
    end: Date.parse("2026-07-13T16:30:00Z"),
  });
  await expect(panel.locator('.nilm-session-band[data-nilm-session-start="2026-07-13T16:00:00Z"][data-nilm-selected="true"]')).toHaveCount(1);
});

test("NILM invalid interval targets clear focus and reload graph history", async ({ page }) => {
  const historyWindows = [];
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      historyWindows.push({
        start: url.searchParams.get("start"),
        end: url.searchParams.get("end"),
      });
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    await route.fulfill({ json: nilmGraphFocusWorkspaceFixture(url.pathname) });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await panel.locator('[data-nilm-review-item="interval:interval-1"]').click();
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).not.toBeNull();
  const beforeMissingStart = historyWindows.length;
  await panel.locator('[data-nilm-review-item="interval:interval-missing-start"]').click();
  await expect.poll(() => historyWindows.length).toBe(beforeMissingStart + 1);
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toBeNull();
  await expect(panel.locator('.nilm-session-band[data-nilm-selected="true"]')).toHaveCount(0);

  await panel.locator('[data-nilm-review-item="interval:interval-1"]').click();
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).not.toBeNull();
  const beforeReversed = historyWindows.length;
  await panel.locator('[data-nilm-review-item="interval:interval-reversed"]').click();
  await expect.poll(() => historyWindows.length).toBe(beforeReversed + 1);
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toBeNull();
  await expect(panel.locator('.nilm-session-band[data-nilm-selected="true"]')).toHaveCount(0);
});

test("NILM valid graph focus clears a prior assignment failure message", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    await route.fulfill({ json: nilmGraphFocusWorkspaceFixture(url.pathname) });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator('[data-nilm-lane="assigned"]').click();
  await panel.locator('[data-nilm-review-item="assignment:empty-assignment"]').click();
  await expect(panel.getByText("No completed interval is available for this assignment yet.")).toBeVisible();
  await panel.locator('[data-nilm-review-item="assignment:dishwasher"]').click();

  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T18:00:00Z"),
    end: Date.parse("2026-07-13T18:45:00Z"),
  });
  await expect.poll(() => page.evaluate(() => window.__panel._lastActionMessage)).toBe("");
});

test("NILM session selection clears prior signature graph evidence", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    await route.fulfill({ json: nilmGraphFocusWorkspaceFixture(url.pathname) });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await panel.locator('[data-nilm-review-item="signature:signature-1"]').click();
  await panel.locator('[data-nilm-occurrence-step="-1"]').click();
  const sessionBand = panel.locator(
    '.nilm-session-band[data-nilm-session-start="2026-07-13T16:00:00Z"]',
  );
  await expect(sessionBand).toHaveAttribute("data-nilm-selected", "true");
  await expect(panel.locator(".nilm-edge-marker")).toHaveCount(2);

  await sessionBand.dispatchEvent("click");

  await expect.poll(() => page.evaluate(() => ({
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval,
  }))).toEqual({
    focusedSignature: "",
    focusedOccurrenceIndex: -1,
    focusedInterval: {
      start: Date.parse("2026-07-13T16:00:00Z"),
      end: Date.parse("2026-07-13T16:30:00Z"),
    },
  });
  await expect(panel.locator("[data-nilm-occurrence-controls]")).toHaveCount(0);
  await expect(panel.locator(".nilm-edge-marker")).toHaveCount(0);
});

test("NILM signature review focus reports missing graph targets", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    await route.fulfill({ json: nilmGraphFocusWorkspaceFixture(url.pathname) });
    return true;
  });
  await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  const focused = await page.evaluate(() => window.__panel._focusNilmReviewItem({
    kind: "signature",
    item: { signature_id: "missing-signature" },
    index: -1,
  }, { scroll: false }));
  expect(focused).toBe(false);
});

test("NILM targeted routes focus identified intervals on initial load", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace/item")) {
      await route.fulfill({ json: {
        status: "not_found",
        item: null,
        focus: null,
        safe_actions: [],
      } });
      return true;
    }
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: nilmGraphFocusHistoryFixture() });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    await route.fulfill({ json: nilmGraphFocusWorkspaceFixture(url.pathname) });
    return true;
  });
  const intervalPanel = await openPanel(
    page,
    "?nilm_workspace=1&circuit_id=mains&interval_id=interval-1",
  );
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T18:00:00Z"),
    end: Date.parse("2026-07-13T18:45:00Z"),
    interval_id: "interval-1",
  });
  await expect(intervalPanel.locator('[data-nilm-review-item="interval:interval-1"]')).toHaveAttribute("aria-pressed", "true");
  await expect(intervalPanel.locator('.nilm-session-band[data-nilm-band-kind="label"][data-nilm-selected="true"]')).toHaveCount(1);

  const assignmentPanel = await openPanel(
    page,
    "?nilm_workspace=1&circuit_id=mains&assignment_id=dishwasher",
  );
  await expect(assignmentPanel.locator('[data-nilm-lane="assigned"]')).toHaveAttribute("aria-selected", "true");
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T18:00:00Z"),
    end: Date.parse("2026-07-13T18:45:00Z"),
  });
  await expect(assignmentPanel.locator('.nilm-session-band[data-nilm-band-kind="label"][data-nilm-selected="true"]')).toHaveCount(1);

  const sessionPanel = await openPanel(
    page,
    "?nilm_workspace=1&circuit_id=mains&session_id=nilm-session-0",
  );
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T16:00:00Z"),
    end: Date.parse("2026-07-13T16:30:00Z"),
  });
  await expect(sessionPanel.locator("[data-nilm-interval-editor]")).toHaveCount(0);

  const precedencePanel = await openPanel(
    page,
    "?nilm_workspace=1&circuit_id=mains&interval_id=interval-1&session_id=nilm-session-0&assignment_id=dishwasher",
  );
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toEqual({
    start: Date.parse("2026-07-13T18:00:00Z"),
    end: Date.parse("2026-07-13T18:45:00Z"),
    interval_id: "interval-1",
  });
  await expect(precedencePanel.locator('[data-nilm-review-item="interval:interval-1"]')).toHaveAttribute("aria-pressed", "true");

  const unknownPanel = await openPanel(
    page,
    "?nilm_workspace=1&circuit_id=mains&interval_id=missing&session_id=missing&assignment_id=missing",
  );
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toBeNull();
  await expect(unknownPanel.locator('.nilm-session-band[data-nilm-selected="true"]')).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => window.__panel._nilmWorkspaceHistorySeries.length)).toBeGreaterThan(0);
});

test("NILM interval editor saves the selected existing appliance", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.actions.label_interval = {
      ...payload.actions.label_interval,
      service: "save_nilm_interval_changes",
      assignment_options: [{ value: "dishwasher", label: "Dishwasher" }],
    };
    payload.assignments.find((assignment) => assignment.assignment_id === "dishwasher").appliance_profile = null;
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");

  await panel.locator("[data-nilm-open-interval-editor]").click();
  await panel.locator('[data-nilm-existing-assignment="label_interval"]').selectOption("dishwasher");
  await expect(panel.locator('[data-nilm-label-interval-input="label"]')).toHaveValue("Dishwasher");
  await panel.locator('[data-nilm-label-interval-input="start"]').fill(
    await datetimeLocalValue(page, "2026-07-13T20:00:00Z"),
  );
  await panel.locator('[data-nilm-label-interval-input="end"]').fill(
    await datetimeLocalValue(page, "2026-07-13T20:45:00Z"),
  );
  await panel.locator('[data-nilm-label-interval-action="save"]').click();

  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "save_nilm_interval_changes",
    data: {
      assignment_id: "dishwasher",
      intervals: [{ start: "2026-07-13T20:00:00.000Z", end: "2026-07-13T20:45:00.000Z" }],
      removed_interval_ids: [],
    },
  });
  const serviceCalls = await page.evaluate(() => window.__serviceCalls);
  expect(serviceCalls).toHaveLength(1);
  expect(serviceCalls[0].data).not.toHaveProperty("appliance_profile");
});

test("NILM permanent deletion requires confirmation before removing an assignment", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    const entryId = url.searchParams.get("entry_id");
    payload.assignments.push({
      assignment_id: "retired-dishwasher",
      appliance_id: "dishwasher",
      display_name: "Retired Dishwasher",
      appliance_profile: "dishwasher",
      state: "retired",
      lifecycle_state: "retired",
      actions: {
        delete_permanently: {
          domain: "circuitsetup_energy_analyzer",
          service: "delete_nilm_appliance_assignment",
          data: { entry_id: entryId, circuit_id: "mains", assignment_id: "retired-dishwasher" },
        },
      },
    });
    payload.lanes.hidden.assignment_ids = ["retired-dishwasher"];
    payload.lane_counts.hidden = 1;
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains&entry_id=entry-1");
  const hidden = panel.locator('[data-nilm-lane="hidden"]');
  await hidden.waitFor();
  await page.evaluate(() => {
    history.pushState({}, "", `${location.pathname}?nilm_workspace=1&circuit_id=mains&entry_id=entry-2`);
  });
  await hidden.click();
  await panel.locator("[data-nilm-assignment-advanced] > summary").click();
  const remove = panel.locator('[data-nilm-assignment-action="delete_permanently"]');
  await remove.click();
  await expect(panel.locator("#action_confirmation_dialog")).toBeVisible();
  await page.goBack();
  await expect(panel.locator("#action_confirmation_dialog")).toHaveCount(0);
  await hidden.click();
  await panel.locator("[data-nilm-assignment-advanced]:not([open]) > summary").click();
  await expect(remove).toBeVisible();
  expect(await page.evaluate(() => window.__serviceCalls)).toHaveLength(0);
  await remove.click();
  const dialog = panel.locator("#action_confirmation_dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.locator("ha-dialog-footer")).toBeVisible();
  await expect(dialog.locator("ha-button#cancel_action_confirmation")).toBeVisible();
  await expect(dialog.locator("ha-button#confirm_action")).toBeVisible();
  await expect(dialog.locator("#confirm_action")).toHaveAttribute("variant", "danger");
  await expect(dialog).toContainText("Only this assignment and its generated Home Assistant entities are deleted");
  await expect(dialog).toContainText("evidence remains unassigned");
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.length)).toBe(0);

  await dialog.dispatchEvent("closed");
  await expect(dialog).toHaveCount(0);
  await panel.locator('[data-nilm-lane="hidden"]').click();
  await expect(panel.locator("#action_confirmation_dialog")).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.length)).toBe(0);

  await remove.click();
  await panel.locator("#confirm_action").click();
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.at(-1))).toMatchObject({
    service: "delete_nilm_appliance_assignment",
    data: { entry_id: "entry-1", circuit_id: "mains", assignment_id: "retired-dishwasher" },
  });
});

test("assigned NILM intervals keep newer graph intent over delayed history", async ({ page }) => {
  let delayNextFocusedHistory = false;
  let releaseFocusedHistory = null;
  let markFocusedHistoryStarted = null;
  let markFocusedHistoryFinished = null;
  const armFocusedHistoryDelay = () => {
    delayNextFocusedHistory = true;
    return {
      started: new Promise((resolve) => { markFocusedHistoryStarted = resolve; }),
      finished: new Promise((resolve) => { markFocusedHistoryFinished = resolve; }),
    };
  };
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      let delayed = false;
      if (delayNextFocusedHistory && url.searchParams.has("start")) {
        delayed = true;
        delayNextFocusedHistory = false;
        markFocusedHistoryStarted();
        await new Promise((resolve) => { releaseFocusedHistory = resolve; });
      }
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T16:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "950", last_changed: "2026-07-13T18:05:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T18:45:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      if (delayed) markFocusedHistoryFinished();
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      start: "2026-07-13T12:00:00Z",
      end: "2026-07-13T19:00:00Z",
      hours: 7,
      max_hours: 24,
      entities: ["sensor.mains_power"],
      source_entities: ["sensor.mains_power"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=7",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=7",
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator('[data-nilm-lane="assigned"]').click();
  await panel.locator('[data-nilm-label-interval-action="adjust"]').click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  await panel.locator("[data-nilm-edit-focused-interval]").click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toBeVisible();
  await page.evaluate(() => {
    const panelElement = window.__panel;
    const loadInterval = panelElement._loadNilmIntervalOnGraph;
    window.__nilmIntervalLoadCompletions = [];
    panelElement._loadNilmIntervalOnGraph = async function (...args) {
      try {
        return await loadInterval.apply(this, args);
      } finally {
        window.__nilmIntervalLoadCompletions.push(Date.parse(args[0]?.start || ""));
      }
    };
  });

  let delayedHistory = armFocusedHistoryDelay();
  await panel.locator('[data-nilm-label-interval-input="start"]').fill(
    await datetimeLocalValue(page, "2026-07-13T11:00:00Z"),
  );
  await delayedHistory.started;
  await panel.locator('[data-nilm-label-interval-input="start"]').fill(
    await datetimeLocalValue(page, "2026-07-13T18:05:00Z"),
  );
  const inWindowIntent = await page.evaluate(() => ({
    focus: { ...window.__panel._nilmFocusedInterval },
    window: { ...window.__panel._nilmGraphWindow },
  }));
  releaseFocusedHistory();
  await delayedHistory.finished;
  await expect.poll(() => page.evaluate(() => window.__nilmIntervalLoadCompletions))
    .toContain(Date.parse("2026-07-13T11:00:00Z"));
  await expect.poll(() => page.evaluate(() => ({
    focus: window.__panel._nilmFocusedInterval,
    window: window.__panel._nilmGraphWindow,
  }))).toEqual(inWindowIntent);

  delayedHistory = armFocusedHistoryDelay();
  await panel.locator('[data-nilm-label-interval-input="start"]').fill(
    await datetimeLocalValue(page, "2026-07-13T10:00:00Z"),
  );
  await delayedHistory.started;
  const directWindowIntent = await page.evaluate(() => {
    const panelElement = window.__panel;
    const bounds = panelElement._nilmWorkspaceGraphWindow(panelElement._nilmWorkspace);
    panelElement._setNilmGraphWindow(
      Date.parse("2026-07-13T17:30:00Z"),
      Date.parse("2026-07-13T18:30:00Z"),
      bounds,
    );
    return { ...panelElement._nilmGraphWindow };
  });
  releaseFocusedHistory();
  await delayedHistory.finished;
  await expect.poll(() => page.evaluate(() => window.__nilmIntervalLoadCompletions))
    .toContain(Date.parse("2026-07-13T10:00:00Z"));
  await expect.poll(() => page.evaluate(() => window.__panel._nilmGraphWindow))
    .toEqual(directWindowIntent);

  delayedHistory = armFocusedHistoryDelay();
  await panel.locator('[data-nilm-review-item="assignment:dishwasher"]').click();
  await delayedHistory.started;
  await page.evaluate(() => {
    window.__panel._nilmWorkspace.sessions = window.__panel._nilmWorkspace.sessions.map((session) => ({
      ...session,
      ambiguous: true,
    }));
    window.__panel._nilmWorkspace.label_intervals = [];
    window.__panel._render();
  });
  const preservedWindow = await page.evaluate(() => ({ ...window.__panel._nilmGraphWindow }));
  await panel.locator('[data-nilm-review-item="assignment:dishwasher"]').click();
  await expect(panel.getByText("No completed interval is available for this assignment yet.")).toBeVisible();
  releaseFocusedHistory();
  await delayedHistory.finished;
  await expect.poll(() => page.evaluate(() => window.__nilmIntervalLoadCompletions))
    .toContain(Date.parse("2026-07-13T18:00:00Z"));
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval)).toBeNull();
  await expect.poll(() => page.evaluate(() => window.__panel._nilmGraphWindow)).toEqual(preservedWindow);
});

test("NILM interval boundary handles support keyboard and pointer editing", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T17:55:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "930", last_changed: "2026-07-13T18:05:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "925", last_changed: "2026-07-13T18:10:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "920", last_changed: "2026-07-13T18:40:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T18:45:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T18:50:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      entities: ["sensor.mains_power"],
      source_entities: ["sensor.mains_power"],
      max_hours: 24,
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator('[data-nilm-lane="assigned"]').click();
  await panel.locator('[data-nilm-label-interval-action="adjust"]').click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  await panel.locator("[data-nilm-edit-focused-interval]").click();

  const startHandle = panel.locator('[data-nilm-boundary-handle="start"]');
  const endHandle = panel.locator('[data-nilm-boundary-handle="end"]');
  await expect(startHandle).toHaveAttribute("role", "slider");
  await expect(startHandle).toHaveAttribute("tabindex", "0");
  await expect(endHandle).toHaveAttribute("role", "slider");
  await startHandle.focus();
  await startHandle.press("ArrowRight");
  await expect(startHandle).toBeFocused();
  await expect(panel.locator('[data-nilm-label-interval-input="start"]')).toHaveValue(
    await datetimeLocalValue(page, "2026-07-13T18:05:00Z"),
  );
  await startHandle.press("ArrowRight");
  await expect(startHandle).toBeFocused();
  await expect(panel.locator('[data-nilm-label-interval-input="start"]')).toHaveValue(
    await datetimeLocalValue(page, "2026-07-13T18:10:00Z"),
  );
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.length)).toBe(0);

  const oldEnd = await panel.locator('[data-nilm-label-interval-input="end"]').inputValue();
  const endBox = await endHandle.boundingBox();
  expect(endBox).not.toBeNull();
  await page.mouse.move(endBox.x + endBox.width / 2, endBox.y + endBox.height / 2);
  await page.mouse.down();
  await page.mouse.move(endBox.x - 24, endBox.y + endBox.height / 2);
  await expect(panel.locator('[data-nilm-label-interval-input="end"]')).not.toHaveValue(oldEnd);
  await page.mouse.up();
  await expect(panel.locator('[data-nilm-label-interval-input="end"]')).not.toHaveValue(oldEnd);
  const values = await panel.locator('[data-nilm-label-interval-input="start"], [data-nilm-label-interval-input="end"]').evaluateAll(
    (inputs) => inputs.map((input) => input.value),
  );
  expect(Date.parse(values[1])).toBeGreaterThan(Date.parse(values[0]));
  await panel.locator('[data-nilm-label-interval-input="end"]').fill(
    await datetimeLocalValue(page, "2026-07-13T18:15:00Z"),
  );
  const renderedStartHandle = panel.locator('[data-nilm-boundary-handle="start"]');
  const startBox = await renderedStartHandle.boundingBox();
  const startBeforeCrossing = await panel.locator('[data-nilm-label-interval-input="start"]').inputValue();
  await page.mouse.move(startBox.x + startBox.width / 2, startBox.y + startBox.height / 2);
  await page.mouse.down();
  await page.mouse.move(startBox.x + 500, startBox.y + startBox.height / 2);
  await expect(panel.locator('[data-nilm-label-interval-input="start"]')).toHaveValue(startBeforeCrossing);
  await page.mouse.up();
  const clampedStartHandle = panel.locator('[data-nilm-boundary-handle="start"]');
  const clampedStartBox = await clampedStartHandle.boundingBox();
  const graphMinimum = await page.evaluate(() => (
    window.__panel._datetimeLocalFromMillis(window.__panel._nilmGraphWindow.start)
  ));
  await page.mouse.move(clampedStartBox.x + clampedStartBox.width / 2, clampedStartBox.y + clampedStartBox.height / 2);
  await page.mouse.down();
  await page.mouse.move(clampedStartBox.x - 500, clampedStartBox.y + clampedStartBox.height / 2);
  await expect(panel.locator('[data-nilm-label-interval-input="start"]')).toHaveValue(
    graphMinimum,
  );
  await page.mouse.up();
  await expect.poll(() => page.evaluate(() => window.__serviceCalls.length)).toBe(0);
  await panel.locator('[data-nilm-boundary-handle="end"]').focus();
  await toHaveNoViolations(page);
});

test("NILM interval drag previews live and finalizes at graph leave", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T17:55:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "930", last_changed: "2026-07-13T18:05:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "925", last_changed: "2026-07-13T18:10:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "920", last_changed: "2026-07-13T18:40:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T18:45:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "0", last_changed: "2026-07-13T18:50:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      entities: ["sensor.mains_power"],
      source_entities: ["sensor.mains_power"],
      max_hours: 24,
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=8",
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator("[data-nilm-open-interval-editor]").click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toContainText(
    "Select one complete run of one appliance.",
  );
  await expect(panel.locator("[data-nilm-interval-guidance]")).toContainText(
    "Start just before its power rises.",
  );

  const chart = panel.locator("[data-nilm-chart-select]");
  const box = await chart.boundingBox();
  expect(box).not.toBeNull();
  await page.mouse.move(box.x + box.width * 0.25, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * 0.60, box.y + box.height / 2);
  await expect(chart.locator("[data-nilm-provisional-band]")).toBeVisible();
  await expect(panel.locator('[data-nilm-label-interval-input="start"]')).toHaveValue("");

  await page.mouse.move(box.x + box.width + 20, box.y + box.height / 2);
  await expect(panel.locator("[data-nilm-provisional-band]")).toHaveCount(0);
  await expect(panel.locator('.nilm-session-band[data-nilm-band-kind="draft"]')).toBeVisible();
  const start = panel.locator('[data-nilm-label-interval-input="start"]');
  const end = panel.locator('[data-nilm-label-interval-input="end"]');
  await expect(start).not.toHaveValue("");
  await expect(end).not.toHaveValue("");
  const oldStart = await start.inputValue();
  await panel.locator('[data-nilm-boundary-handle="start"]').press("ArrowRight");
  await expect(start).not.toHaveValue(oldStart);
  await page.mouse.up();
});

test("NILM interval history failure preserves the graph without opening the editor", async ({ page }) => {
  test.info().annotations.push(
    { type: "allow-browser-error", description: "500 http://127.0.0.1:4173/api/circuitsetup_energy_analyzer/nilm_workspace_history" },
    { type: "allow-browser-error", description: "Failed to load resource: the server responded with a status of 500" },
  );
  let failFocusedHistory = true;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      if (failFocusedHistory && url.searchParams.has("start")) {
        await route.fulfill({ status: 500, json: { message: "forced focused-history failure" } });
        return true;
      }
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "100", last_changed: "2026-07-13T16:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      start: "2026-07-13T15:00:00Z",
      end: "2026-07-13T20:00:00Z",
      hours: 5,
      max_hours: 24,
      entities: ["sensor.mains_power"],
      source_entities: ["sensor.mains_power"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=5",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=5",
    };
    await route.fulfill({ json: payload });
    return true;
  });

  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await panel.locator('[data-nilm-lane="assigned"]').click();
  const initial = await page.evaluate(() => ({
    graphWindow: window.__panel._nilmGraphWindow,
    focusedInterval: window.__panel._nilmFocusedInterval ?? null,
    history: { ...window.__panel._nilmWorkspace.history },
    series: structuredClone(window.__panel._nilmWorkspaceHistorySeries),
    historyError: window.__panel._nilmWorkspaceHistoryError,
    failedRequest: window.__panel._nilmWorkspaceHistoryFailedRequest,
  }));
  const initialGraph = {
    graphWindow: initial.graphWindow,
    focusedInterval: initial.focusedInterval,
    history: initial.history,
    series: initial.series,
  };
  await panel.locator('[data-nilm-label-interval-action="adjust"]').click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toHaveCount(0);
  await expect(panel.locator("[data-nilm-open-interval-editor]")).toHaveCount(0);
  await expect(panel.locator("[data-retry-nilm-history]")).toBeVisible();
  await expect.poll(() => page.evaluate(() => ({
    graphWindow: window.__panel._nilmGraphWindow,
    focusedInterval: window.__panel._nilmFocusedInterval ?? null,
    history: { ...window.__panel._nilmWorkspace.history },
    series: window.__panel._nilmWorkspaceHistorySeries,
  }))).toEqual(initialGraph);

  failFocusedHistory = false;
  await panel.locator('[data-nilm-label-interval-action="adjust"]').click();
  await expect.poll(() => page.evaluate(() => window.__panel._nilmFocusedInterval?.start))
    .toBe(Date.parse("2026-07-13T18:00:00Z"));
  const preEdit = await page.evaluate(() => {
    const panelElement = window.__panel;
    return {
      graphWindow: { ...panelElement._nilmGraphWindow },
      focusedInterval: { ...panelElement._nilmFocusedInterval },
      history: { ...panelElement._nilmWorkspace.history },
      series: structuredClone(panelElement._nilmWorkspaceHistorySeries),
    };
  });
  await panel.locator("[data-nilm-edit-focused-interval]").click();
  await expect(panel.locator("[data-nilm-interval-editor]")).toBeVisible();
  await panel.locator('[data-nilm-label-interval-input="start"]').fill(
    await datetimeLocalValue(page, "2026-07-13T18:05:00Z"),
  );
  await panel.locator("[data-nilm-cancel-interval-editor]").click();
  await expect.poll(() => page.evaluate(() => ({
    graphWindow: window.__panel._nilmGraphWindow,
    focusedInterval: window.__panel._nilmFocusedInterval,
    history: { ...window.__panel._nilmWorkspace.history },
    series: window.__panel._nilmWorkspaceHistorySeries,
  }))).toEqual(preEdit);
});

test("NILM graph drag and edge marker Cancel restore pre-edit graph state", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.pathname.endsWith("/nilm_workspace_history")) {
      await route.fulfill({ json: [[
        { entity_id: "sensor.mains_power", state: "100", last_changed: "2026-07-13T15:00:00Z", effective_role: "real_power", source_unit: "W" },
        { entity_id: "sensor.mains_power", state: "900", last_changed: "2026-07-13T18:00:00Z", effective_role: "real_power", source_unit: "W" },
      ]] });
      return true;
    }
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    const payload = structuredClone(apiPayload(url.pathname));
    payload.history = {
      ...payload.history,
      start: "2026-07-13T15:00:00Z",
      end: "2026-07-13T20:00:00Z",
      hours: 5,
      max_hours: 24,
      entities: ["sensor.mains_power"],
      source_entities: ["sensor.mains_power"],
      api_path: "circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=5",
      fetch_path: "/api/circuitsetup_energy_analyzer/nilm_workspace_history?circuit_id=mains&hours=5",
    };
    await route.fulfill({ json: payload });
    return true;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  await expect(panel.locator("svg.chart")).toBeVisible();

  const dragPreEdit = await page.evaluate(() => {
    const panelElement = window.__panel;
    panelElement._nilmGraphWindow = { start: 101, end: 202, min: 0, max: 303 };
    panelElement._nilmFocusedInterval = { start: 111, end: 122 };
    panelElement._nilmWorkspaceHistoryError = "Existing drag history error";
    panelElement._nilmWorkspaceHistoryFailedRequest = {
      window: { start: 1, end: 2 }, hours: 1,
      apiPath: "drag-api", fetchPath: "drag-fetch",
    };
    const chart = panelElement.shadowRoot.querySelector("svg.chart");
    const bounds = chart.getBoundingClientRect();
    panelElement._startNilmChartSelection(
      { target: { dataset: {} }, clientX: bounds.left + bounds.width * 0.25 },
      chart,
    );
    chart.dispatchEvent(new PointerEvent("pointerup", {
      clientX: bounds.left + bounds.width * 0.75,
    }));
    return {
      graphWindow: { start: 101, end: 202, min: 0, max: 303 },
      focusedSignature: panelElement._nilmFocusedSignature,
      focusedOccurrenceIndex: panelElement._nilmFocusedOccurrenceIndex,
      focusedInterval: { start: 111, end: 122 },
      history: { ...panelElement._nilmWorkspace.history },
      series: structuredClone(panelElement._nilmWorkspaceHistorySeries),
      historyError: "Existing drag history error",
      failedRequest: {
        window: { start: 1, end: 2 }, hours: 1,
        apiPath: "drag-api", fetchPath: "drag-fetch",
      },
      serviceCalls: window.__serviceCalls.length,
    };
  });
  await expect(panel.locator("[data-nilm-interval-editor]")).toBeVisible();
  await panel.locator("[data-nilm-cancel-interval-editor]").click();
  await expect.poll(() => page.evaluate(() => ({
    graphWindow: window.__panel._nilmGraphWindow,
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval,
    history: { ...window.__panel._nilmWorkspace.history },
    series: window.__panel._nilmWorkspaceHistorySeries,
    historyError: window.__panel._nilmWorkspaceHistoryError,
    failedRequest: window.__panel._nilmWorkspaceHistoryFailedRequest,
    serviceCalls: window.__serviceCalls.length,
  }))).toEqual(dragPreEdit);

  await page.evaluate(async () => {
    window.__panel._nilmWorkspaceHistoryError = "";
    window.__panel._nilmWorkspaceHistoryFailedRequest = null;
    window.__panel._render();
    await window.__panel._focusNilmSignatureOnGraph(
      "signature-1",
      { scroll: false, toggle: false },
    );
  });
  const edge = panel.locator(".nilm-edge-marker").first();
  await expect(edge).toHaveCount(1);
  const edgePreEdit = await page.evaluate(() => {
    const panelElement = window.__panel;
    panelElement._nilmFocusedInterval = { start: 211, end: 222 };
    panelElement._nilmWorkspaceHistoryError = "Existing edge history error";
    panelElement._nilmWorkspaceHistoryFailedRequest = {
      window: { start: 3, end: 4 }, hours: 2,
      apiPath: "edge-api", fetchPath: "edge-fetch",
    };
    return {
      graphWindow: { ...panelElement._nilmGraphWindow },
      focusedSignature: panelElement._nilmFocusedSignature,
      focusedOccurrenceIndex: panelElement._nilmFocusedOccurrenceIndex,
      focusedInterval: { ...panelElement._nilmFocusedInterval },
      history: { ...panelElement._nilmWorkspace.history },
      series: structuredClone(panelElement._nilmWorkspaceHistorySeries),
      historyError: panelElement._nilmWorkspaceHistoryError,
      failedRequest: structuredClone(panelElement._nilmWorkspaceHistoryFailedRequest),
      serviceCalls: window.__serviceCalls.length,
    };
  });
  await edge.dispatchEvent("click");
  await expect(panel.locator("[data-nilm-interval-editor]")).toBeVisible();
  await panel.locator("[data-nilm-cancel-interval-editor]").click();
  await expect.poll(() => page.evaluate(() => ({
    graphWindow: window.__panel._nilmGraphWindow,
    focusedSignature: window.__panel._nilmFocusedSignature,
    focusedOccurrenceIndex: window.__panel._nilmFocusedOccurrenceIndex,
    focusedInterval: window.__panel._nilmFocusedInterval,
    history: { ...window.__panel._nilmWorkspace.history },
    series: window.__panel._nilmWorkspaceHistorySeries,
    historyError: window.__panel._nilmWorkspaceHistoryError,
    failedRequest: window.__panel._nilmWorkspaceHistoryFailedRequest,
    serviceCalls: window.__serviceCalls.length,
  }))).toEqual(edgePreEdit);
});

test("failed NILM request can be retried", async ({ page }) => {
  test.info().annotations.push(
    { type: "allow-browser-error", description: "500 http://127.0.0.1:4173/api/circuitsetup_energy_analyzer/nilm_workspace" },
    { type: "allow-browser-error", description: "Failed to load resource: the server responded with a status of 500" },
  );
  let attempts = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (!url.pathname.endsWith("/nilm_workspace")) return false;
    attempts += 1;
    if (attempts === 1) {
      await route.fulfill({ status: 500, json: { message: "forced E2E failure" } });
      return true;
    }
    return false;
  });
  const panel = await openPanel(page, "?nilm_workspace=1&circuit_id=mains");
  const retry = panel.locator("[data-retry-nilm-workspace]");
  await expect(retry).toBeVisible();
  await retry.click();
  await expect(panel.locator("[data-retry-nilm-workspace]")).toHaveCount(0);
  await expect(panel.locator('[data-nilm-lane="needs_review"]')).toBeVisible();
  expect(attempts).toBe(2);
});

test("integration surfaces inherit the Home Assistant font", async ({ page }) => {
  await mockPanelApi(page);
  const panel = await openPanel(page, "?setup_health=1");
  await page.evaluate(() => {
    document.body.style.fontFamily = '"Courier New", monospace';
  });
  await expect.poll(() => panel.locator("h1").evaluate(
    (heading) => getComputedStyle(heading).fontFamily,
  )).toContain("Courier New");
});

// Exercise production navigation URLs on the static test server.
async function serveHouseholdPanel(page) {
  await page.route("**/circuitsetup-energy-analyzer-evidence?*", (route) => (
    route.fulfill({ path: "tests/e2e/panel.html", contentType: "text/html" })
  ));
}

test("household issues opens the scoped list by keyboard and keeps the meter on reload and Back", async ({ page }) => {
  const python = process.env.PYTHON || (existsSync(".venv/Scripts/python.exe") ? ".venv/Scripts/python.exe" : "python");
  const cases = JSON.parse(execFileSync(python, ["-m", "tests.e2e.household_issues_fixture"], { encoding: "utf8" }));
  await serveHouseholdPanel(page);
  await mockPanelApi(page, async ({ route, url }) => {
    const meter = cases[url.searchParams.get("entry_id")];
    if (url.searchParams.get("view") === "attention" && meter) {
      await route.fulfill({ json: meter.issues });
    } else if (url.pathname.endsWith("/alert_evidence") && meter) {
      await route.fulfill({ json: meter.evidence });
    } else {
      return false;
    }
    return true;
  });
  const card = await openDashboardCard(page, "circuitsetup-energy-analyzer-house-flow", {
    entry_id: "garage-meter",
    api_path: "circuitsetup_energy_analyzer/appliance_insights",
  });
  const issuesLink = card.getByRole("link", { name: /issues/i }).first();
  await expect(issuesLink).toContainText("1");
  await expect(card).toContainText("Garage fridge");
  await issuesLink.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/needs_attention=1/);
  expect(new URL(page.url()).searchParams.get("entry_id")).toBe("garage-meter");
  const panel = page.locator("circuitsetup-energy-analyzer-panel");
  await expect(panel).toContainText("Garage fridge used more energy than usual.");
  await page.reload();
  await expect(panel).toContainText("Garage fridge used more energy than usual.");
  await expect(panel).toContainText("Directly monitored appliances: 1");
  const action = panel.getByRole("link", { name: "Review evidence" });
  await expect(action).toHaveAttribute("href", /entry_id=garage-meter/);
  await action.click();
  await expect(panel.getByRole("heading", { name: "Garage fridge", exact: true })).toBeVisible();
  expect(new URL(page.url()).searchParams.get("alert_id")).toBe(cases["garage-meter"].evidence.alert.alert_id);
  await page.goBack();
  await expect(panel).toContainText("Garage fridge used more energy than usual.");
  expect(new URL(page.url()).searchParams.get("entry_id")).toBe("garage-meter");
});

test("household issues sends the washer sensor to Home Assistant and the uncertain match to its assignment", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    await route.fulfill({ json: householdIssues(url.searchParams) });
    return true;
  });
  const panel = await openPanel(page, "?appliance_insights=1&needs_attention=1");
  await page.evaluate(() => {
    const element = window.__panel;
    element._hass.states["sensor.washer_power"] = { state: "unavailable", attributes: {} };
    element.hass = element._hass;
    document.addEventListener("hass-more-info", event => { window.__openSensor = event.detail.entityId; });
  });
  await panel.getByRole("button", { name: "Open sensor" }).click();
  await expect.poll(() => page.evaluate(() => window.__openSensor)).toBe("sensor.washer_power");
  const match = panel.getByRole("link", { name: "Verify appliance match" });
  await expect(match).toHaveAttribute("href", /assignment_id=dishwasher/);
  await expect(match).toHaveAttribute("href", /entry_id=kitchen-meter/);
});

test("household issues shares an in-flight request and ignores a reply from the previous meter", async ({ page }) => {
  const requests = [];
  let resolveGarage;
  const garageGate = new Promise(resolve => { resolveGarage = resolve; });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    const meter = url.searchParams.get("entry_id");
    requests.push(meter);
    if (meter === "garage-meter") await garageGate;
    await route.fulfill({ json: householdIssues(url.searchParams) });
    return true;
  });
  const initial = { entry_id: "garage-meter", api_path: "circuitsetup_energy_analyzer/appliance_insights" };
  await openDashboardCards(page, [
    { tagName: "circuitsetup-energy-analyzer-house-flow", config: initial },
    { tagName: "circuitsetup-energy-analyzer-appliance-grid", config: initial },
  ]);
  try {
    await expect.poll(() => requests).toEqual(["garage-meter"]);
    await page.evaluate(config => {
      for (const card of window.__dashboardCards) card.setConfig({ ...config, entry_id: "kitchen-meter" });
    }, initial);
    const home = page.locator("circuitsetup-energy-analyzer-house-flow");
    await expect(home).toContainText("Washer");
    const completed = page.waitForResponse(response => {
      const url = new URL(response.url());
      return url.searchParams.get("view") === "attention" && url.searchParams.get("entry_id") === "garage-meter";
    });
    resolveGarage();
    await completed;
    await expect(home).toContainText("Washer");
    await expect(home).not.toContainText("Garage fridge");
    expect(requests).toEqual(["garage-meter", "kitchen-meter"]);
  } finally {
    resolveGarage();
  }
});

test("household issues reaches the last appliance when 101 need attention", async ({ page }) => {
  const rows = Array.from({ length: 101 }, (_unused, index) => ({
    ...householdIssues(new URLSearchParams("entry_id=garage-meter")).items[0],
    appliance_key: `circuit:load-${index + 1}`, circuit_id: `load-${index + 1}`,
    display_name: `Appliance ${String(index + 1).padStart(3, "0")}`,
  }));
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    await route.fulfill({ json: householdIssues(url.searchParams, rows) });
    return true;
  });
  const panel = await openPanel(page, "?appliance_insights=1&needs_attention=1&entry_id=garage-meter");
  await expect(panel).toContainText("101");
  await expect(panel).toContainText("Appliance 001");
  const more = panel.getByRole("button", { name: /load more|show more|next/i });
  await more.click();
  await expect(panel).toContainText("Appliance 101");
});

test("household issues shows a retry after a failure and the count when it recovers", async ({ page }, testInfo) => {
  testInfo.annotations.push({ type: "allow-browser-error", description: "503" });
  let failed = false;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    if (!failed) {
      failed = true;
      await route.fulfill({ status: 503, json: {} });
    } else {
      await route.fulfill({ json: householdIssues(url.searchParams) });
    }
    return true;
  });
  const card = await openDashboardCard(page, "circuitsetup-energy-analyzer-house-flow", {
    entry_id: "garage-meter", api_path: "circuitsetup_energy_analyzer/appliance_insights",
  });
  await expect(card).toContainText("Issues unavailable");
  await card.getByRole("button", { name: /retry/i }).click();
  await expect(card.getByRole("link", { name: /issues/i }).first()).toContainText("1");
  await expect(card).toContainText("Garage fridge");
});

test("household issues keeps learning separate from a setup problem", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    const reply = householdIssues(new URLSearchParams());
    await route.fulfill({ json: {
      ...reply, items: [], total_affected: 0, matching_count: 0,
      coverage: { ...reply.coverage, direct_monitored: 1, learning: 1, estimates_awaiting_verification: 0 },
    } });
    return true;
  });
  const card = await openDashboardCard(page, "circuitsetup-energy-analyzer-house-flow", {
    entry_id: "garage-meter", setup_health_entity: "sensor.garage_setup",
    setup_health_path: "/circuitsetup-energy-analyzer-evidence?setup_health=1&entry_id=garage-meter",
  }, {
    "sensor.garage_setup": {
      state: "Let analyzer learn",
      attributes: { primary_issue: "learning", issue_count: 1, issues: [{ issue: "learning" }] },
    },
  });
  await expect(card).toContainText("Learning normal use");
  await expect(card).not.toContainText("Setup needs attention");
  await page.evaluate(() => window.__setDashboardState("sensor.garage_setup", {
    state: "Fix stale source sensor",
    attributes: {
      primary_issue: "stale_source_sensor", issue_count: 2,
      issues: [{ issue: "stale_source_sensor" }, { issue: "learning" }],
    },
  }));
  await expect(card).toContainText("Setup needs attention");
});

test("household issues refreshes both cards together and stops after they leave", async ({ page }) => {
  await page.clock.install();
  let requests = 0;
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    requests++;
    await route.fulfill({ json: householdIssues(url.searchParams) });
    return true;
  });
  const config = { entry_id: "garage-meter", api_path: "circuitsetup_energy_analyzer/appliance_insights" };
  await openDashboardCards(page, [
    { tagName: "circuitsetup-energy-analyzer-house-flow", config },
    { tagName: "circuitsetup-energy-analyzer-appliance-grid", config },
  ]);
  const home = page.locator("circuitsetup-energy-analyzer-house-flow");
  await expect(home).toContainText("Garage fridge");
  expect(requests).toBe(1);
  await page.clock.fastForward(30_000);
  await expect.poll(() => requests).toBe(2);
  await page.evaluate(() => window.__dashboardCards.forEach(card => card.remove()));
  await page.clock.fastForward(60_000);
  expect(requests).toBe(2);
});

test("household issues retries a failed findings request from the filtered grid", async ({ page }, testInfo) => {
  testInfo.annotations.push({ type: "allow-browser-error", description: "503" });
  const meters = [];
  let releaseFailure;
  const pending = new Promise(resolve => { releaseFailure = resolve; });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    meters.push(url.searchParams.get("entry_id"));
    if (meters.length === 1) {
      await pending;
      await route.fulfill({ status: 503, json: {} });
    } else {
      const payload = householdIssues(url.searchParams);
      await route.fulfill({ json: { ...payload, items: [], total_affected: 0, matching_count: 0 } });
    }
    return true;
  });
  try {
    const grid = await openDashboardCard(page, "circuitsetup-energy-analyzer-appliance-grid", {
      entry_id: "garage-meter", appliances: [{ name: "Garage fridge", circuit_id: "fridge" }],
    });
    const tab = grid.getByRole("tab", { name: "Needs attention" });
    await tab.click();
    await expect(grid.getByRole("status")).toContainText("Checking issues");
    releaseFailure();
    await expect(grid.getByRole("status")).toContainText("Issues unavailable");
    await grid.getByRole("button", { name: "Retry" }).click();
    await expect(grid.getByRole("status")).toContainText("No current issues");
    await expect(tab).toHaveAttribute("aria-selected", "true");
    expect(meters).toEqual(["garage-meter", "garage-meter"]);
  } finally {
    releaseFailure();
  }
});

test("household issues keeps a clipped appliance tile unclassified until its finding arrives", async ({ page }) => {
  let releaseLast;
  const lastPage = new Promise(resolve => { releaseLast = resolve; });
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    const initial = householdIssues(new URLSearchParams("entry_id=garage-meter"));
    if (Number(url.searchParams.get("offset")) > 0) {
      await lastPage;
      await route.fulfill({ json: { ...initial, total_affected: 101, matching_count: 101 } });
    } else {
      const item = initial.items[0];
      const items = Array.from({ length: 100 }, (_, index) => ({
        ...item, appliance_key: `circuit:load${index}`, circuit_id: `load${index}`,
      }));
      await route.fulfill({ json: { ...initial, items, total_affected: 101, matching_count: 101, next_offset: 100 } });
    }
    return true;
  });
  try {
    const grid = await openDashboardCard(page, "circuitsetup-energy-analyzer-appliance-grid", {
      entry_id: "garage-meter", appliances: [
        { name: "Garage fridge", circuit_id: "fridge" },
        { name: "Known load", circuit_id: "load0" },
      ],
    });
    const tile = grid.locator('[data-appliance-id="fridge"]');
    await expect(tile).toBeVisible();
    await expect(tile).not.toContainText(/no current issues|no issues found/i);
    await expect(tile).toContainText(/checking|unclassified|unknown|pending|unavailable/i);
    await grid.getByRole("tab", { name: "Needs attention" }).click();
    await expect(grid.locator('[data-appliance-id="load0"]')).toBeVisible();
    await expect(tile).toHaveCount(0);
    await expect(grid.getByRole("status")).toContainText("Checking issues");
    releaseLast();
    await expect(tile).toBeVisible();
    await expect(grid.getByText("Checking issues", { exact: true })).toHaveCount(0);
  } finally {
    releaseLast();
  }
});

test("household issues widens to All meters while every action keeps its owner", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    await route.fulfill({ json: householdIssues(url.searchParams) });
    return true;
  });
  const panel = await openPanel(page, "?appliance_insights=1&needs_attention=1&entry_id=garage-meter");
  await expect(panel).toContainText("Garage fridge used more energy than usual.");
  await expect(panel).not.toContainText("The dishwasher match needs verification.");
  const meter = panel.getByRole("combobox", { name: /meter/i });
  await meter.selectOption({ label: "All meters" });
  await expect(panel).toContainText("The dishwasher match needs verification.");
  expect(new URL(page.url()).searchParams.has("entry_id")).toBe(false);
  await expect(panel.getByRole("link", { name: "Review evidence" })).toHaveAttribute("href", /entry_id=garage-meter/);
  await expect(panel.getByRole("link", { name: "Verify appliance match" })).toHaveAttribute("href", /entry_id=kitchen-meter/);
});

test("household issues routes a removed sensor to the owning meter's Setup Health", async ({ page }) => {
  await serveHouseholdPanel(page);
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    await route.fulfill({ json: householdIssues(url.searchParams) });
    return true;
  });
  const panel = await openPanel(page, "?appliance_insights=1&needs_attention=1&entry_id=kitchen-meter");
  const action = panel.getByRole("link", { name: /open setup health/i });
  await action.click();
  const route = new URL(page.url()).searchParams;
  expect(route.get("setup_health")).toBe("1");
  expect(route.get("entry_id")).toBe("kitchen-meter");
});

test("household issues distinguishes whole-home-only coverage from an empty filtered list", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    const reply = householdIssues(url.searchParams);
    const entry = url.searchParams.get("entry_id");
    if (["mains-only", "offline", "offline-mains"].includes(entry)) {
      await route.fulfill({ json: {
        ...reply, status: "ok", meters: [{ entry_id: entry, label: "Main panel" }],
        coverage: { ...reply.coverage, direct_monitored: entry === "offline" ? 1 : 0,
          whole_home_feeds: entry === "offline" ? 0 : 1, unavailable: entry === "mains-only" ? 0 : 1 },
      } });
    } else {
      await route.fulfill({ json: reply });
    }
    return true;
  });
  let panel = await openPanel(page, "?appliance_insights=1&needs_attention=1&entry_id=mains-only");
  await expect(panel).toContainText("Whole-home feeds: 1");
  await expect(panel).toContainText(/no (individual |identified )?appliances|no .* appliances .*identified/i);
  panel = await openPanel(page, "?appliance_insights=1&needs_attention=1&entry_id=offline");
  await expect(panel).toContainText("Unavailable: 1");
  await expect(panel).toContainText(/monitoring data is unavailable|readings.*unavailable|sensors.*unavailable/i);
  panel = await openPanel(page, "?appliance_insights=1&needs_attention=1&entry_id=offline-mains");
  await expect(panel).toContainText("Whole-home feeds: 1");
  await expect(panel).toContainText("Unavailable: 1");
  await expect(panel).toContainText("Monitoring data is unavailable");
  await expect(panel).not.toContainText("Whole-home monitoring is active");
  panel = await openPanel(page, "?appliance_insights=1&needs_attention=1&entry_id=garage-meter");
  await panel.locator('[data-appliance-insights-filter="nilm_estimated"]').check();
  await expect(panel).toContainText(/match.*filter|filter.*match/i);
});

test("household issues flags a converted estimate on its directly metered grid tile", async ({ page }) => {
  await mockPanelApi(page, async ({ route, url }) => {
    if (url.searchParams.get("view") !== "attention") return false;
    const reply = householdIssues(url.searchParams);
    reply.items[0] = { ...reply.items[0], appliance_key: "nilm:converted", assignment_id: "converted" };
    await route.fulfill({ json: reply });
    return true;
  });
  const grid = await openDashboardCard(page, "circuitsetup-energy-analyzer-appliance-grid", {
    entry_id: "garage-meter", appliances: [{ name: "Garage fridge", circuit_id: "fridge" }],
  });
  const tile = grid.locator('[data-appliance-id="fridge"]');
  await expect(tile).toContainText("Needs attention");
  await grid.getByRole("tab", { name: "Needs attention", exact: true }).click();
  await expect(tile).toBeVisible();
});
