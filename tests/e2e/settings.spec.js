import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

async function openSettings(page, stale = false, versions = {}) {
  const writes = [];
  const meters = [{entry_id:"kitchen", name:"Kitchen"}, {entry_id:"garage", name:"Garage"}];
  await page.route("**/api/**", async route => {
    const req = route.request();
    const url = new URL(req.url());
    const entry = url.searchParams.get("entry_id");
    if (req.method() === "POST") {
      writes.push({entry, ...req.postDataJSON()});
      if (stale) return route.fulfill({status:409,json:{status:"stale"}});
      return route.fulfill({json:{status:"ok"}});
    }
    const circuits = ["oven","dryer"].map(id => ({
      circuit_id:id, name:entry + " " + id,
      sensitivity:"quiet", default_sensitivity:"balanced",
      daily_goal_kwh: writes.find(row => row.circuit_id === id && row.action === "goal")?.value ?? 0,
      notifications: {delivery_mode:"immediate", high_daily_energy:true, finished_running:false, cooldown_minutes:30},
    }));
    return route.fulfill({json:{
      ...versions, meters, entry_id:entry, circuits, revision:"revision-" + writes.length,
      digest:{enabled:false,delivery:"panel_only",notify_service:""},
      retention:"standard", layout:"simple",
    }});
  });
  await page.goto("/tests/e2e/panel.html?analyzer_settings=1&entry_id=kitchen&circuit_id=dryer");
  await expect(page.getByRole("heading", {name:"Analyzer settings"})).toBeVisible();
  return writes;
}

test("search and save a daily goal without losing context", async ({page}) => {
  const writes = await openSettings(page);
  const search = page.getByRole("searchbox");
  await search.fill("nothing like this");
  await expect(page.getByText(/No settings match/)).toBeVisible();
  await search.fill("goal");
  await expect(page.locator('[data-setting="digest"]')).toBeHidden();
  const goal = page.getByRole("spinbutton");
  await goal.fill("3.5");
  await expect(search).toBeDisabled();
  await goal.press("Enter");
  await expect(page.getByText("Settings saved.")).toBeVisible();
  await expect(search).toHaveValue("goal");
  await expect(goal).toHaveValue("3.5");
  expect(writes).toEqual([{entry:"kitchen",circuit_id:"dryer",revision:"revision-0",action:"goal",value:3.5}]);
});

test("switch meters, cancel an edit and save notification changes", async ({page}) => {
  const writes = await openSettings(page);
  await page.locator('[data-setting-picker="entry_id"]').selectOption("garage");
  await expect(page.locator('[data-setting-picker="circuit_id"]')).toHaveValue("oven");
  await page.locator('[data-setting-picker="circuit_id"]').selectOption("dryer");
  const form = page.locator('[data-setting="notifications"]');
  await form.getByLabel("Finished running").check();
  await expect(page.getByRole("spinbutton")).toBeDisabled();
  await form.getByRole("button",{name:"Cancel"}).click();
  await expect(form.getByLabel("Finished running")).not.toBeChecked();
  await form.getByLabel("Delivery").selectOption("daily_summary");
  await form.getByRole("button",{name:"Save"}).click();
  await expect(page.getByText("Settings saved.")).toBeVisible();
  expect(writes).toEqual([{entry:"garage",circuit_id:"dryer",revision:"revision-0",action:"notifications",
    value:{delivery_mode:"daily_summary",high_daily_energy:true,finished_running:false}}]);
});

test("a stale edit must be reviewed and reloaded before saving", async ({page}) => {
  const writes = await openSettings(page,true);
  const form = page.locator('[data-setting="sensitivity"]');
  await form.getByRole("combobox").selectOption("sensitive");
  await form.getByRole("button",{name:"Save"}).click();
  await expect(form.getByText(/changed elsewhere/)).toBeVisible();
  await expect(form.getByRole("button",{name:"Save"})).toBeDisabled();
  await form.getByRole("button",{name:"Reload settings"}).click();
  await expect(form.getByRole("combobox")).toHaveValue("quiet");
  expect(writes).toHaveLength(1);
});

test("settings fit the screen and expose accessible controls", async ({page}) => {
  await page.emulateMedia({colorScheme:"dark"});
  await openSettings(page);
  await expect(page.getByRole("searchbox")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const results = await new AxeBuilder({page}).include("circuitsetup-energy-analyzer-panel").analyze();
  expect(results.violations).toEqual([]);
});

for (const [installed, restart] of [["1.2.3", false], ["1.2.4", true], [null, false]]) {
  test(`version search reports installed ${installed} and restart requirement`, async ({page}) => {
    const writes = await openSettings(page, false, {
      running_version: "1.2.3", installed_version: installed,
    });
    await page.getByRole("searchbox").fill("version");
    const diagnostics = page.locator("[data-analyzer-versions]");
    await expect(diagnostics).toBeVisible();
    await expect(diagnostics).toContainText("Running version 1.2.3");
    await expect(diagnostics).toContainText(`Installed version ${installed || "Unavailable"}`);
    await expect(diagnostics.getByRole("status")).toHaveCount(restart ? 1 : 0);
    expect(writes).toEqual([]);
  });
}
