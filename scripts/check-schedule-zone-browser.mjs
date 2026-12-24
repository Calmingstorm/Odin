// The Schedules page's time zone field (#870), on the real page in Chromium with API fixtures.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { chromium } from 'playwright-core';
import { createServer } from 'vite';

const server = await createServer({
  configFile: false, root: process.cwd(), appType: 'custom',
  resolve: { alias: { vue: 'vue/dist/vue.esm-bundler.js' } },
  define: { __VUE_OPTIONS_API__: 'true', __VUE_PROD_DEVTOOLS__: 'false', __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: 'false' },
  server: { host: '127.0.0.1', port: 0, watch: null },
});
const html = `<!doctype html><html><body><div id="app"></div><script type="module">
import { createApp } from 'vue';
import Schedules from '/ui/js/pages/schedules.js';
import { api } from '/ui/js/api.js';
api.setToken('fixture-only');
const app = createApp(Schedules);
app.component('odin-icon', { template: '<span></span>' });
app.mount('#app');
window.ready = true;
</script></body></html>`;
server.middlewares.use(async (req, res, next) => {
  if (req.url !== '/__schedules_fixture__.html') return next();
  res.setHeader('Content-Type', 'text/html');
  res.end(await server.transformIndexHtml(req.url, html));
});

const row = (id, extra) => ({ id, description: id, action: 'reminder', created_at: '2026-01-01T00:00:00+00:00', ...extra });
const schedules = [
  row('zoned', { cron: '0 9 * * *', timezone: 'Europe/Kyiv', next_run: '2027-01-01T07:00:00+00:00' }),
  row('plain', { cron: '30 6 * * 1', next_run: '2027-01-04T06:30:00+00:00' }),
  row('once', { one_time: true, run_at: '2027-01-01T07:00:00+00:00', next_run: '2027-01-01T07:00:00+00:00' }),
  row('hook', { trigger: { source: 'github' } }),
  row('ended', { cron: '0 0 1 1 * 0 2026', last_run: '2026-01-01T00:00:01+00:00' }),
];
let browser;
try {
  await server.listen();
  const executablePath = [process.env.CHROME_PATH, '/usr/bin/google-chrome', '/usr/bin/chromium'].filter(Boolean).find(fs.existsSync);
  assert.ok(executablePath, 'Chromium required');
  browser = await chromium.launch({ executablePath, headless: true, args: ['--no-sandbox'] });
  const errors = [];

  // Opens the page as a browser in `timezoneId` sees it, with the create form open.
  async function open(timezoneId) {
    const page = await browser.newPage({ timezoneId, locale: 'en-US' });
    const sent = [], held = [];
    const state = { page, sent, held, hold: false, preview: { valid: true, next_runs: ['2026-12-24T14:00:00+00:00'] } };
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/api/**', async route => {
      const request = route.request(), path = new URL(request.url()).pathname;
      const respond = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
      if (request.method() === 'POST') {
        sent.push({ path, body: request.postDataJSON() });
        if (path !== '/api/schedules/validate-cron') return respond({ id: 'new' }, 201);
        const preview = state.preview;
        if (state.hold) { held.push(() => respond(preview)); return; }
        return respond(preview);
      }
      if (path === '/api/schedules/status') return respond({ available: true });
      return respond(path === '/api/schedules' ? schedules : []);
    });
    await page.goto(`http://127.0.0.1:${server.httpServer.address().port}/__schedules_fixture__.html`);
    await page.waitForFunction(() => window.ready);
    await page.getByRole('button', { name: 'New Schedule' }).click();
    return Object.assign(state, {
      zone: page.getByLabel('Time zone of the cron expression'),
      validate: page.getByRole('button', { name: 'Validate' }),
    });
  }

  // The field starts with the browser's zone, under the name a server knows.
  for (const [timezoneId, name] of [
    ['America/New_York', 'America/New_York'], ['Asia/Calcutta', 'Asia/Kolkata'], ['UTC', 'UTC']]) {
    const { page, zone } = await open(timezoneId);
    assert.equal(await zone.inputValue(), name, `field in ${timezoneId}`);
    await page.close();
  }

  const view = await open('America/New_York');
  const { page, zone, sent, held, validate } = view;
  const shown = page.locator('.text-green-400', { hasText: 'Valid.' });
  const options = await page.locator('#schedule-time-zones option').evaluateAll(all => all.map(o => o.value));
  assert.equal(options[0], 'UTC');
  for (const name of ['America/New_York', 'Asia/Kolkata', 'Europe/Kyiv']) assert.ok(options.includes(name), name);
  for (const name of ['Asia/Calcutta', 'Europe/Kiev']) assert.ok(!options.includes(name), name);

  // The preview is asked for with the zone and read on that zone's clock.
  await page.getByRole('button', { name: 'Daily 9am' }).click();
  await validate.click();
  await shown.waitFor();
  assert.deepEqual(sent.at(-1).body, { expression: '0 9 * * *', cron_timezone: 'America/New_York' });
  assert.match(await shown.innerText(), /on the America\/New_York clock:\s+Thu, Dec 24, 09:00:00 AM/);
  await zone.fill('Asia/Tokyo');
  assert.equal(await shown.count(), 0, 'a preview of another zone stays on screen');
  await validate.click();
  await shown.waitFor();
  assert.match(await shown.innerText(), /on the Asia\/Tokyo clock:\s+Thu, Dec 24, 11:00:00 PM/);

  // An answer that comes after the zone changed is not shown as the new zone's.
  view.hold = true;
  await zone.fill('Europe/London');
  await validate.click();
  while (!held.length) await page.waitForTimeout(10);
  await zone.fill('Europe/Paris');
  assert.ok(await validate.isEnabled(), 'the button waits for an answer nobody will see');
  await Promise.all([page.waitForResponse('**/validate-cron'), held.shift()()]);
  await page.waitForTimeout(50);
  assert.equal(await shown.count(), 0, 'a late answer is shown for the wrong zone');
  view.hold = false;

  // Cleared: the server gets no zone and the preview says UTC, which is what runs.
  await zone.fill('');
  await page.getByText('Empty: the expression runs on the UTC clock.').waitFor();
  await validate.click();
  await shown.waitFor();
  assert.deepEqual(sent.at(-1).body, { expression: '0 9 * * *' });
  assert.match(await shown.innerText(), /on the UTC clock:\s+Thu, Dec 24, 02:00:00 PM/);

  // A refused zone shows the server's reason.
  view.preview = { valid: false, error: "Invalid timezone 'Mars/Olympus'" };
  await zone.fill('Mars/Olympus');
  await validate.click();
  await page.getByText("Invalid timezone 'Mars/Olympus'").waitFor();

  // Create sends the zone with a cron, nothing when it is cleared, and never with a one-time run.
  async function create(fill) {
    if (!await zone.isVisible()) await page.getByRole('button', { name: 'New Schedule' }).click();
    await page.getByLabel('Description').fill('check');
    await page.getByLabel('Channel ID').fill('123');
    await fill();
    await page.getByRole('button', { name: 'Create', exact: true }).click();
    await zone.waitFor({ state: 'detached' });
    const { path, body } = sent.at(-1);
    assert.equal(path, '/api/schedules');
    return [body.cron, body.cron_timezone, Boolean(body.run_at)];
  }
  const cron = page.getByPlaceholder('e.g. 0 */6 * * *');
  assert.deepEqual(await create(async () => { await cron.fill('0 9 * * *'); await zone.fill(' Asia/Tokyo '); }),
    ['0 9 * * *', 'Asia/Tokyo', false]);
  await page.getByRole('button', { name: 'New Schedule' }).click();
  assert.equal(await zone.inputValue(), 'America/New_York', 'the next form starts with the browser zone again');
  assert.deepEqual(await create(() => cron.fill('0 9 * * *')), ['0 9 * * *', 'America/New_York', false]);
  assert.deepEqual(await create(async () => { await cron.fill('0 9 * * *'); await zone.fill(' '); }),
    ['0 9 * * *', undefined, false]);
  assert.deepEqual(await create(() => page.getByLabel('One-Time (your local time)').fill('2027-01-05T09:00')),
    [undefined, undefined, true]);

  // The list and the details name the zone of a cron schedule, and only of those.
  const cells = await page.locator('tbody tr td:nth-child(4)').allInnerTexts();
  assert.deepEqual(cells.slice(0, 2).map(text => text.split(/\s*\n\s*/)), [['0 9 * * *', 'Europe/Kyiv'], ['30 6 * * 1', 'UTC']]);
  assert.ok(cells.slice(2, 4).every(text => !/UTC|\//.test(text)), JSON.stringify(cells));
  const details = async id => {
    await page.getByRole('button', { name: `Expand ${id}` }).click();
    const text = await page.locator('.sched-detail-grid').innerText();
    await page.getByRole('button', { name: `Collapse ${id}` }).click();
    return text.replace(/\s+/g, ' ');
  };
  assert.match(await details('zoned'), /Time zone ?Europe\/Kyiv/);
  assert.match(await details('plain'), /Time zone ?UTC/);
  assert.doesNotMatch(await details('once'), /Time zone/);
  assert.match(await details('ended'), /Next run ?none/);
  assert.match(await details('hook'), /Next run ?on trigger/);

  assert.deepEqual(errors, []);
  console.log('schedule-zone: field, preview clock, create, list and details passed');
} finally { await browser?.close(); await server.close(); }
