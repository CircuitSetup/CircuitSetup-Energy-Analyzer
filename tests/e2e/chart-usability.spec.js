import { test, expect } from '@playwright/test';
import { apiPayload } from './panel-fixtures.js';

test.beforeEach(async ({page}) => {
  await page.route('**/api/**', async route => {
    const url = new URL(route.request().url());
    await route.fulfill({json:apiPayload(url.pathname,url.searchParams)});
  });
  await page.goto('/tests/e2e/panel.html?alert_id=alert-kitchen-energy');
  await page.waitForFunction(() => window.__panelReady === true);
});

test('charts preserve readable labels and expand, zoom, isolate and restore',async ({page}) => {
  const panel=page.locator('circuitsetup-energy-analyzer-panel');
  const chart=panel.locator('[data-chart-layout]').first();
  await expect(chart.locator('svg.chart')).toBeVisible();
  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({width, height:844});
  await expect.poll(async()=>chart.locator('svg.chart').evaluate(svg=> {
    const font=parseFloat(getComputedStyle(svg.querySelector('text')).fontSize);
    return font*svg.getBoundingClientRect().width/svg.viewBox.baseVal.width;
  })).toBeGreaterThanOrEqual(12);
  }
  await chart.locator('[data-chart-expand]').click();
  await expect(chart).toHaveAttribute('role','dialog');
  const before=await chart.locator('svg.chart').getAttribute('data-chart-start');
  await chart.locator('[data-chart-scale="0.5"]').click();
  await expect(chart.locator('svg.chart')).not.toHaveAttribute('data-chart-start',before);
  await chart.locator('[data-chart-isolate]').first().click();
  await expect(chart.locator('[data-chart-isolate]').first()).toHaveAttribute('aria-pressed','true');
  await chart.locator('[data-chart-restore]').click();
  await expect(chart.locator('[data-chart-isolate][aria-pressed="true"]')).toHaveCount(0);
  await chart.locator('[data-chart-expand]').click();
  await expect(chart).not.toHaveAttribute('role','dialog');
});

test('normal range requires explicit comparable numbers and a user toggle',async ({page})=>{
  const result=await page.evaluate(()=>{
    const panel=window.__panel;
    const series=[{name:'Energy',unit:'kWh',points:[{time:0,value:1},{time:3600000,value:3}]}];
    const base={graph_window_start:new Date(0).toISOString(),graph_window_end:new Date(3600000).toISOString(),y_axis_label:'kWh'};
    return {
      valid:panel._chartSvg(series,{...base,normal_range:{min:1,max:2,unit:'kWh'}}),
      mismatch:panel._chartSvg(series,{...base,normal_range:{min:1,max:2,unit:'W'}}),
      missing:panel._chartSvg(series,{...base,normal_range:{min:null,max:2,unit:'kWh'}}),
    };
  });
  expect(result.valid).toContain('data-chart-normal ');
  expect(result.valid).not.toContain('data-chart-normal-range');
  expect(result.mismatch).not.toContain('data-chart-normal ');
  expect(result.missing).not.toContain('data-chart-normal ');
});
