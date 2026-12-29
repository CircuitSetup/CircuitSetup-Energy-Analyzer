import { test, expect } from '@playwright/test';
import { apiPayload } from './panel-fixtures.js';

const summary = {
  status: 'ok', meters: [{entry_id:'meter-a', scope:'whole_home_measured',status:'ready',energy_kwh:12,normal_energy_kwh:10,change_percent:20,
    explanation:'Compared with normal by the same time of day.',
    contributors:[{display_name:'Dryer',change_kwh:2,explanation:'Energy is higher with more runtime.',detail_path:'/circuitsetup-energy-analyzer-evidence?entry_id=meter-a&circuit_id=dryer'}]}],
};

async function mount(page, payload = summary, config = {today_summary:true}) {
  await page.route('**/api/**', async route => {
    const url = new URL(route.request().url());
    if(url.searchParams.get('view') === 'summary') return route.fulfill({json:payload});
    return route.fulfill({json:apiPayload(url.pathname,url.searchParams)});
  });
  await page.goto('/tests/e2e/panel.html?alert_id=alert-kitchen-energy');
  await page.waitForFunction(() => window.__panelReady);
  await page.evaluate(config => {
    const hass=window.__panel._hass;
    window.__panel.remove();
    const card=document.createElement('circuitsetup-energy-analyzer-summary');
    card.setConfig({labels:{retry:'Retry'}, ...config, entry_id:'meter-a'});
    document.body.append(card);
    card.hass=hass;
    window.__summary=card;
  },config);
  return page.locator('circuitsetup-energy-analyzer-summary');
}

test('historical totals require each elapsed local date exactly once', async ({page}) => {
  await mount(page);
  const totals = await page.evaluate(() => {
    const sum = (dates) => window.__summary._retainedRangeTotals({
      daily_totals: dates.map(date => ({date, energy_kwh: 5, cost: 1})),
    }, '2026-03-07', '2026-03-10', '2026-03-10');
    const dates = ['2026-03-07', '2026-03-09'];
    return [sum(dates), sum([...dates, dates[0]]), sum([...dates, '2026-03-08'])];
  });
  expect(totals).toEqual([
    {energy: null, cost: null}, {energy: null, cost: null}, {energy: 15, cost: 3},
  ]);
});

test('dashboard history shares concurrent reads per meter and releases completed reads', async ({page}) => {
  await mount(page);
  const paths = await page.evaluate(async () => {
    const requests = [];
    const hass = {
      connection: {},
      async callApi(method, path) {
        requests.push(path);
        return {items: [], whole_house: []};
      },
    };
    function load(entry_id) {
      const card = document.createElement('circuitsetup-energy-analyzer-date-range');
      card._dashboardConfig = {api_path: 'circuitsetup_energy_analyzer/appliance_insights', entry_id};
      card._hass = hass;
      return card._loadHistoryBounds();
    }
    await Promise.all([load('a'), load('a'), load('b')]);
    await load('a');
    return requests;
  });
  expect(paths).toEqual(['a', 'b', 'a'].map(id =>
    'circuitsetup_energy_analyzer/appliance_insights?entry_id=' + id));
});

test('today summary stays measured and scoped when historical graphs are selected', async({page})=>{
  const card=await mount(page);
  await expect(card.getByRole('heading',{name:"Today's measured summary"})).toBeVisible();
  await expect(card.getByText('Whole-home measured energy')).toBeVisible();
  await expect(card.getByText(/Normal by now.*10 kWh/)).toBeVisible();
  await expect(card.getByText('12 kWh',{exact:true})).toBeVisible();
  await expect(card.getByRole('link',{name:'Dryer'})).toHaveAttribute('href',/entry_id=meter-a&circuit_id=dryer/);
  await page.evaluate(()=>window.dispatchEvent(new CustomEvent('circuitsetup-dashboard-range-changed',{detail:{start:Date.parse('2026-01-01'),end:Date.parse('2026-01-02')}})));
  await expect(card.getByText('12 kWh',{exact:true})).toBeVisible();
  await expect(card.getByText('Since midnight, excluding estimated loads.')).toBeVisible();
  expect(await page.evaluate(()=>window.__apiCalls.filter(call=>call.apiPath.includes('view=summary')).map(call=>call.apiPath))).toEqual(['circuitsetup_energy_analyzer/appliance_insights?view=summary&entry_id=meter-a']);
});

test('monitored partial and learning evidence has an honest fallback', async({page})=>{
  const card=await mount(page,{status:'ok',meters:[{entry_id:'meter-a',scope:'monitored_circuits',status:'partial',energy_kwh:null,change_percent:null,contributors:[]}]});
  await expect(card.getByText('Monitored circuits only')).toBeVisible();
  await expect(card.getByText('Partial measured coverage. Some sources are unavailable.')).toBeVisible();
  await expect(card.getByText('Learning normal use. A comparable same-time baseline is not yet available.')).toBeVisible();
  await expect(card.locator('a')).toHaveCount(0);
});

test('existing summary configs keep their original rendering and never load today API', async({page})=>{
  const card=await mount(page,summary,{title:'Existing summary',entities:[],links:[{name:'Setup health',path:'/setup'}]});
  await expect(card.getByRole('heading',{name:'Existing summary'})).toBeVisible();
  await expect(card.getByRole('link',{name:'Setup health'})).toBeVisible();
  await expect(card.locator('[data-today-summary]')).toHaveCount(0);
  expect(await page.evaluate(()=>window.__apiCalls.some(call=>call.apiPath.includes('view=summary')))).toBe(false);
});

test('summary failure is explicit and retry recovers',async({page})=>{
  const card=await mount(page,{status:'invalid'});
  await expect(card.getByText("Today's summary is unavailable.")).toBeVisible();
  await page.route('**/api/**view=summary**',route=>route.fulfill({json:summary}));
  await card.getByRole('button',{name:'Retry',exact:true}).click();
  await expect(card.getByText('12 kWh',{exact:true})).toBeVisible();
});

test("only administrators can explicitly refresh a generated dashboard", async ({page}) => {
  const writes = [];
  await page.route("**/api/**", async route => {
    const req = route.request();
    if (req.method() === "POST") {
      writes.push([new URL(req.url()).searchParams.get("entry_id"), req.postDataJSON()]);
      return route.fulfill({json: {action: "updated"}});
    }
    await route.fulfill({json: {status:"ok", entry_id:"garage"}});
  });
  await page.goto("/tests/e2e/panel.html?setup_health=1&entry_id=garage");
  await expect(page.locator("[data-needs-attention]")).toBeVisible();
  await expect(page.locator("[data-update-dashboard]")).toHaveCount(0);
  await page.evaluate(() => {
    window.__panel._hass.user = {is_admin: true};
    window.__panel._render();
  });
  await page.getByText("Update dashboard", {exact:true}).click();
  expect(writes).toEqual([]);
  await page.locator("[data-update-dashboard]").click();
  await expect(page.getByText("Dashboard updated.")).toBeVisible();
  expect(writes).toEqual([["garage", {action:"update_dashboard"}]]);
});
