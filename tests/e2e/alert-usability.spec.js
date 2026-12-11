import { expect, test } from "@playwright/test";

test("alert decisions wait eight seconds and can be cancelled", async ({ page }) => {
  await page.clock.install();
  await page.goto("/tests/e2e/panel.html?mock_api=1&alert_id=alert-kitchen-energy");
  const apply = page.locator("#apply_alert_decision");
  const choice = page.locator('[value="mark_expected"]');
  await expect(choice).toBeVisible();
  await expect(page.getByText("Check First")).toBeInViewport();
  await choice.check();
  await apply.click();
  await page.getByRole("button", {name: "Undo", exact: true}).click({timeout: 1800});
  await page.clock.fastForward(9000);
  const calls = () => page.evaluate(() => window.__serviceCalls.map(call => call.service));
  expect(await calls()).toEqual([]);
  await choice.check();
  await apply.click();
  await page.clock.fastForward(7000);
  expect(await calls()).toEqual([]);
  await page.clock.fastForward(1100);
  await expect.poll(calls).toEqual(["mark_alert_expected"]);
  await choice.check();
  await apply.click();
  await page.evaluate(() => window.__panel.remove());
  await page.clock.fastForward(8500);
  expect(await calls()).toEqual(["mark_alert_expected"]);
});

test("navigation cancels pending feedback without sending it to the new meter", async ({ page }) => {
  await page.clock.install();
  await page.goto("/tests/e2e/panel.html?mock_api=1&alert_id=alert-kitchen-energy");
  await page.locator('[data-alert-decision][value="mark_unhelpful"]').check();
  await page.locator("#apply_alert_decision").click();
  await page.evaluate(() => {
    history.pushState({}, "", "?mock_api=1&setup_health=1&entry_id=other");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  await expect(page.getByRole("heading", {name:"Setup Health"})).toBeVisible();
  await page.clock.fastForward(9000);
  expect(await page.evaluate(() => window.__serviceCalls)).toEqual([]);
});

test("saved feedback clears only the reviewed meter and decision", async ({ page }) => {
  const requests = [];
  const row = {entry_id:"garage",id:"saved-1",name:"Garage fridge",feature:"daily_energy",
    status:"expected",decided_at:"2026-12-01T03:00:00Z",expires_at:"2027-03-01T03:00:00Z",clearable:true};
  await page.route("**/api/**", async route => {
    const req = route.request();
    if (req.method() === "POST") {
      requests.push([new URL(req.url()).searchParams.get("entry_id"),req.postDataJSON()]);
      return route.fulfill({json:{status:"ok"}});
    }
    await route.fulfill({json:{items:requests.length ? [] : [row]}});
  });
  await page.goto("/tests/e2e/panel.html?saved_feedback=1&entry_id=garage");
  await expect(page.getByText(/Garage fridge/)).toBeVisible();
  await page.getByRole("button", {name:"Clear notification rule"}).click();
  await expect(page.getByText(/No saved feedback/)).toBeVisible();
  expect(requests).toEqual([["garage",{action:"clear_feedback",id:"saved-1",decided_at:row.decided_at}]]);
});
