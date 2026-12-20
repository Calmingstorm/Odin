import assert from 'node:assert/strict';
import fs from 'node:fs';
import { chromium } from 'playwright-core';
import { createServer } from 'vite';

// The component must be reachable in the shipped application, not only this harness.
const systemSource = fs.readFileSync('ui/js/pages/system.js', 'utf8');
assert.match(systemSource, /import ComputerPage from ['"]\.\/computer\.js['"]/);
assert.match(systemSource, /id: ['"]computer['"], label: ['"]Computer['"], component: ComputerPage/);
const configSource = fs.readFileSync('ui/js/pages/config.js', 'utf8');
assert.match(configSource, /CONFIG_EXCLUDED_SECTIONS = new Set\([\s\S]*?'computer'/);
assert.doesNotMatch(configSource, /Computer use is under development/);
const computerSource = fs.readFileSync('ui/js/pages/computer.js', 'utf8');
assert.match(computerSource, /class="page-header mb-4"/);
assert.match(computerSource, /class="page-header-actions" aria-label="Emergency session controls"/);
assert.ok((computerSource.match(/class="hm-card/g) || []).length >= 7, 'major computer sections use shared cards');
assert.doesNotMatch(computerSource, /style=/, 'computer page must not regress to ad-hoc inline layout');

// Isolated component harness: loopback test server + mocked API, no desktop.
const server = await createServer({
  configFile: false, root: process.cwd(), appType: 'custom',
  resolve: { alias: { vue: 'vue/dist/vue.esm-bundler.js' } },
  define: { __VUE_OPTIONS_API__: 'true', __VUE_PROD_DEVTOOLS__: 'false', __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: 'false' },
  server: { host: '127.0.0.1', port: 0, watch: null },
});
const html = `<!doctype html><html><head>
  <link rel="stylesheet" href="/ui/css/fonts.css">
  <link rel="stylesheet" href="/ui/css/tailwind.css">
  <link rel="stylesheet" href="/ui/css/style.css">
  <link rel="stylesheet" href="/ui/css/foundation.css">
</head><body><div id="app"></div><script type="module">
  import { createApp, h, ref, nextTick, KeepAlive } from 'vue';
  import Computer from '/ui/js/pages/computer.js';
  import { api } from '/ui/js/api.js';
  api.setToken('fixture-only');
  const view = ref(null);
  const visible = ref(true);
  createApp({ render: () => h(KeepAlive, null, { default: () => visible.value ? h(Computer, { ref: view }) : null }) }).mount('#app');
  await nextTick(); window.view = view.value; window.api = api; window.ready = true;
  window.showComputer = async value => { visible.value = value; await nextTick(); };
</script></body></html>`;
server.middlewares.use(async (req, res, next) => {
  if (req.url !== '/__computer_test__.html') return next();
  res.setHeader('Content-Type', 'text/html');
  res.end(await server.transformIndexHtml(req.url, html));
});
let browser;
try {
  await server.listen();
  const executablePath = [process.env.CHROME_PATH, '/usr/bin/google-chrome', '/usr/bin/chromium'].filter(Boolean).find(p => fs.existsSync(p));
  assert.ok(executablePath, 'Chrome/Chromium required');
  browser = await chromium.launch({ executablePath, headless: true, args: ['--no-sandbox'] });
  const page = await browser.newPage({ viewport: { width: 360, height: 800 }, hasTouch: true, reducedMotion: 'reduce' });
  const errors = [], requests = [];
  page.on('pageerror', e => errors.push(e.message));
  let state = 'active', code = 200, blocked = null, holdObserve = false;
  let holdStatus = false, blockedStatus = null;
  let enabled = false, runtimeEnabled = false, runtimeGeneration = 0, holdToggle = false, blockedToggle = null;
  let toggleFailure = null, statusFailure = null;
  let sessionGeneration = 1, recovery, inputAdmission, applicationProvenance;
  let hostSessions = null, selectedHostSession = '', stoppedHostSession = null;
  let holdPause = false, blockedPause = null;
  const bridgeFixtureId = '9999999999999999999';
  let observedSelection = null, exportedSelection = null;
  const computer = { enabled: false, open_app_allowlist: ['*'], monitor_names: ['DP-1'], platform: 'x11' };
  const patches = [], setupReads = [];
  const fields = Object.keys(computer).map(key => ({ path: 'computer.' + key, label: key, sensitivity: 'public',
    apply_mode: key === 'enabled' ? 'live_apply' : 'restart', type: Array.isArray(computer[key]) ? 'array' : 'string' }));
  const startedAt = new Date(Date.now() - 12 * 60000).toISOString();
  let monitorCount = 2;
  let backend = { platform: 'x11', environment: 'isolated', input_supported: false }, restartRequired = ['backend.environment'];
  let applicationProfiles = [{ id: 'drawing', label: 'Drawing', input: 'supported' }, { id: 'xed', label: 'Xed', input: 'supported' }];
  const summary = () => ({ available: true, state, enabled, configured_enabled: enabled, runtime_enabled: runtimeEnabled, generation: runtimeGeneration, session_generation: sessionGeneration, recovery, backend, input_admission: inputAdmission, application_provenance: applicationProvenance, application_profiles: applicationProfiles, restart_required: restartRequired, owner_id: 'alice', session_id: 'computer-session', app: backend?.environment === 'existing_session' ? null : 'drawing', last_action: 'executed', last_verification: 'unknown' });
  const frame = () => ({ frame: { evidence_id: 'opaque-frame', captured_at: new Date().toISOString(), expires_at: new Date(Date.now() + 3600000).toISOString(), fresh_for_ms: 1000 } });
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aHj8AAAAASUVORK5CYII=', 'base64');
  await page.route('**/api/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname;
    if (path === '/api/config/meta') {
      setupReads.push(path);
      return route.fulfill({ json: { fields } });
    }
    if (path === '/api/config') {
      if (req.method() === 'PUT') {
        const patch = req.postDataJSON();
        patches.push(patch);
        Object.assign(computer, patch.computer);
        return route.fulfill({ json: { ok: true } });
      }
      setupReads.push(path);
      return route.fulfill({ json: { computer } });
    }
    if (path === '/api/discord/members') {
      return route.fulfill({ contentType: 'application/json', body: '{"members":[]}' });
    }
    if (path.startsWith('/api/discord/users/')) {
      return route.fulfill({ json: { user: { id: bridgeFixtureId, display_name: 'Bridge fixture' } } });
    }
    requests.push(path);
    assert.ok([...url.searchParams.keys()].every(key => key === 'session_id'), 'credentials must not enter URLs');
    assert.equal(req.headers().authorization, 'Bearer fixture-only');
    if (code !== 200) return route.fulfill({ status: code, contentType: 'application/json', body: JSON.stringify({ error: 'fixture denial' }) });
    let body;
    if (path === '/api/computer') {
      if (statusFailure === 'network') return route.abort('failed');
      if (statusFailure) return route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ error: 'fixture status unavailable' }) });
      if (holdStatus) { blockedStatus = route; return; }
      body = { ...summary(), started_at: startedAt, monitor_count: monitorCount };
      if (hostSessions) {
        selectedHostSession = url.searchParams.get('session_id') || hostSessions[0].session_id;
        const selected = hostSessions.find(session => session.session_id === selectedHostSession);
        assert.ok(selected);
        body = { ...body, ...selected, sessions: hostSessions };
      }
    }
    else if (path === '/api/computer/enabled') {
      assert.equal(req.method(), 'POST');
      assert.deepEqual(Object.keys(req.postDataJSON()), ['enabled']);
      assert.equal(typeof req.postDataJSON().enabled, 'boolean');
      if (toggleFailure === 'preflight') return route.fulfill({ status: 409, contentType: 'application/json', body: JSON.stringify({
        code: 'storage_unavailable', error: 'Private computer storage cannot be prepared.',
        remedy: 'Repair the configured storage ownership and permissions. <b>Do not weaken permissions.</b>',
        outcome: 'not_applied', next_action: 'repair_provisioning',
      }) });
      if (toggleFailure === 'network') return route.abort('failed');
      enabled = req.postDataJSON().enabled; runtimeEnabled = enabled; runtimeGeneration++;
      if (holdToggle) { blockedToggle = route; return; }
      body = { enabled };
    } else if (path === '/api/computer/observe') {
      observedSelection = req.postDataJSON();
      if (holdObserve) { blocked = route; return; }
      body = frame();
    } else if (path === '/api/computer/evidence/opaque-frame') return route.fulfill({ contentType: 'image/png', body: png });
    else if (path === '/api/computer/stop') {
      assert.equal(req.method(), 'POST');
      if (hostSessions) {
        stoppedHostSession = req.postDataJSON();
        const selected = hostSessions.find(session => session.session_id === stoppedHostSession.session_id);
        if (!selected) return route.fulfill({ status: 404, json: { code: 'not_found', error: 'Not found or no longer authorized' } });
        if (stoppedHostSession.generation !== selected.session_generation) {
          return route.fulfill({ status: 409, json: { code: 'stale_generation', error: 'Session generation changed.' } });
        }
        selected.state = 'cancelled'; selected.session_generation++;
      }
      state = 'cancelled'; body = { state };
    }
    else if (path === '/api/computer/recover') {
      assert.deepEqual(req.postDataJSON(), { session_id: 'computer-session', generation: sessionGeneration });
      state = 'closed'; recovery = { status: 'absence_verified', reason: 'owned_runtime_gone', complete: true };
      body = summary();
    }
    else if (path === '/api/computer/reconcile' || path === '/api/computer/acknowledge_legacy') {
      const legacy = recovery?.reason === 'legacy_runtime_identity_missing';
      if (path !== (legacy ? '/api/computer/acknowledge_legacy' : '/api/computer/reconcile')) {
        return route.fulfill({ status: 409, contentType: 'application/json', body: JSON.stringify({
          code: 'runtime_identity_required', error: 'Use legacy acknowledgment for missing runtime identity.',
        }) });
      }
      assert.deepEqual(req.postDataJSON(), { session_id: 'computer-session', generation: sessionGeneration,
        acknowledgment: 'ACKNOWLEDGE UNVERIFIED CLEANUP computer-session' });
      state = 'closed'; sessionGeneration++;
      recovery = { status: 'operator_acknowledged_unverified', reason: 'controller_lost', complete: false };
      body = summary();
    }
    else if (path === '/api/computer/pause') {
      if (holdPause) { blockedPause = route; return; }
      state = 'paused'; body = summary();
    }
    else if (path === '/api/computer/export') {
      const { name: exported, ...selection } = req.postDataJSON();
      assert.equal(exported, 'drawing.png');
      exportedSelection = selection;
      body = { artifact_id: 'opaque-artifact', name: 'drawing.png', expires_at: new Date(Date.now() + 3600000).toISOString() };
    } else if (path === '/api/computer/download/opaque-artifact') return route.fulfill({ contentType: 'application/octet-stream', body: 'fixture saved artifact' });
    else throw new Error('Unexpected route ' + path);
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) });
  });
  await page.goto(`http://127.0.0.1:${server.httpServer.address().port}/__computer_test__.html`);
  await page.waitForFunction(() => window.ready && !view.loading);
  assert.deepEqual(requests, ['/api/computer']);
  const emergencyControls = page.getByLabel('Emergency session controls');
  assert.equal(await emergencyControls.locator('.btn').count(), 2);
  const pauseControl = page.getByRole('button', { name: 'Pause and revoke agent input' });
  assert.ok((await pauseControl.boundingBox()).height >= 44, 'pause/revoke remains a mobile-sized touch target');
  assert.equal(await page.locator('.computer-page > .page-header').evaluate(el => getComputedStyle(el).position), 'sticky', 'emergency controls stay reachable while scrolling');
  assert.equal(await page.locator('.computer-page > .space-y-4 > .hm-card').count(), 3, 'session, settings and advanced');
  assert.equal(await page.locator('.computer-page [style]').count(), 0, 'rendered computer page has no inline layout styles');
  // Form fields wear the WebUI's shared field style, never the browser's white default.
  const assertSharedField = async (locator, message) => {
    const [field, shared] = await locator.evaluate(el => {
      const reference = document.body.appendChild(document.createElement(el.tagName));
      reference.className = 'hm-input';
      const colors = [el, reference].map(node => {
        const style = getComputedStyle(node);
        return [style.backgroundColor, style.color];
      });
      reference.remove();
      return colors;
    });
    assert.deepEqual(field, shared, message);
  };
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading);
  assert.equal(requests.filter(p => /observe|evidence/.test(p)).length, 0);
  const power = page.getByRole('switch', { name: 'Allow computer use', exact: true });
  assert.equal(await power.count(), 1);
  assert.equal(await power.isChecked(), false);
  const overview = page.locator('.computer-status-card');
  assert.match(await overview.innerText(), /Started 12 min ago/);
  assert.match(await overview.innerText(), /2 granted/);
  assert.doesNotMatch(await overview.innerText(), /computer-session|alice/);
  assert.equal(await page.locator('#computer-export-name').isVisible(), false);
  assert.equal(await page.locator('.computer-setup[open], .computer-advanced[open]').count(), 0);
  await page.locator('.computer-setup > summary').click();
  await page.locator('.computer-setup details > summary').filter({ hasText: 'X11' }).click();
  const launch = page.getByLabel('open_app_allowlist', { exact: true });
  assert.equal(await launch.inputValue(), '*');
  const review = page.getByRole('button', { name: /Review 1 change/ });
  for (const text of ['*\napp.desktop', 'app.desktop\napp.desktop', '../app.desktop', 'app',
    Array.from({ length: 65 }, (_, i) => i + '.desktop').join('\n')]) {
    await launch.fill(text);
    assert.ok(await review.isDisabled());
  }
  const saveSetup = page.getByRole('button', { name: 'Save reviewed changes' });
  for (const ids of [['org.kde.krita.desktop', 'Editor++.desktop'], [], ['*']]) {
    const before = patches.length;
    await launch.fill(ids.join('\n'));
    await review.click();
    assert.equal(patches.length, before, 'a review alone cannot save');
    await saveSetup.click();
    await page.getByText(/Desktop setup saved/).waitFor();
    assert.deepEqual(patches[before], { computer: { open_app_allowlist: ids } });
  }
  await page.locator('.computer-setup > summary').click();
  await page.locator('.computer-advanced > summary').click();
  await page.locator('.computer-diagnostics > summary').click();
  const lifecycle = page.getByRole('region', { name: 'Desktop status' });
  assert.match(await lifecycle.innerText(), /Runtime generation\s+0/);
  assert.match(await lifecycle.innerText(), /backend.environment/);
  assert.match(await lifecycle.innerText(), /Input unavailable/);
  assert.match(await page.locator('#app').innerText(), /doesn't start a session/);
  const applications = page.getByRole('region', { name: 'Application profiles', exact: true });
  assert.match(await applications.innerText(), /Drawing: Input eligible/);
  assert.match(await applications.innerText(), /not installation, focus, permission or task success/);
  assert.doesNotMatch(await applications.innerText(), /Inkscape|LibreOffice/);
  backend = { platform: 'x11', environment: 'existing_session', input_supported: false,
    pointer: 'independent', keyboard_focus: 'independent_per_window', widget_focus: 'shared_within_window' };
  applicationProvenance = { pid: 4242, exe_basename: 'custom-editor', wm_class: '<b>CustomEditor</b>', trusted_executable: false };
  applicationProfiles = [
    { id: 'drawing', label: 'Drawing', input: 'capture_only' },
    { id: 'inkscape', label: 'Inkscape', input: 'supported' },
    { id: 'writer', label: 'LibreOffice Writer only', input: 'supported',
      task_scope: 'Keyboard-only Writer note and save. Close/reopen is not offered; save evidence is not reopen evidence.' },
    { id: 'xed', label: 'Xed', input: 'supported' },
  ];
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.status.backend.environment === 'existing_session');
  assert.equal(await applications.count(), 0);
  const attached = page.getByRole('region', { name: 'Attached application', exact: true });
  assert.match(await attached.innerText(), /X11 launch list limits opening apps/);
  assert.match(await attached.innerText(), /Normal dialogs, file pickers, menus/);
  assert.match(await attached.innerText(), /Denied classes remain blocked: terminals/);
  assert.match(await attached.innerText(), /custom-editor/);
  assert.match(await attached.innerText(), /<b>CustomEditor<\/b>/);
  assert.equal(await attached.locator('b').count(), 0, 'provenance is escaped text');
  assert.match(await attached.innerText(), /4242/);
  assert.match(await attached.innerText(), /independent_per_window/);
  assert.match(await attached.innerText(), /shared_within_window/);
  assert.doesNotMatch(await attached.innerText(), /Writer|Inkscape|not offered/);
  applicationProvenance.script_identity = { interpreter_basename: 'python3', argv_digest: 'a'.repeat(64), verified: false };
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.status.application_provenance?.script_identity);
  assert.match(await attached.innerText(), /python3; argv digest a{64}; not verified/);
  assert.match(await lifecycle.innerText(), /Input unavailable/);
  assert.equal(requests.filter(p => /observe|evidence/.test(p)).length, 0, 'profile listing never captures');
  inputAdmission = {
    state: 'refused', code: 'owned_button_release_failed',
    compositor: { name: 'Mutter', version: '46.2', backend: 'nested-x11', build_id: 'fixture-build' },
    reason: 'Owned button release was not delivered after sender EOF.',
    remedy: 'Install a compositor build containing the upstream button-release fix.',
    probe_scope: 'same_stack_disposable', checks: ['sender_eof_button_release_failed'],
  };
  backend = { platform: 'wayland', environment: 'existing_session', input_supported: false };
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.status.input_admission?.state === 'refused');
  assert.match(await attached.innerText(), /Pointer\s+unknown/);
  const admission = page.getByRole('region', { name: 'Input eligibility evidence', exact: true });
  assert.match(await admission.innerText(), /Mutter 46.2 \(nested-x11\)/);
  assert.match(await admission.innerText(), /sender EOF/);
  assert.match(await admission.innerText(), /Operator action: Install/);
  assert.match(await admission.innerText(), /separate disposable compositor/);
  assert.match(await admission.innerText(), /Opening this page runs no input probe/);
  assert.equal(requests.filter(p => /observe|evidence/.test(p)).length, 0, 'admission evidence never probes');
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
  inputAdmission = { ...inputAdmission, state: 'eligible', code: 'release_probe_passed',
    reason: 'Measured lifecycle checks passed.', remedy: 'Reprobe after session change.' };
  backend.input_supported = true;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.status.input_admission?.state === 'eligible');
  assert.match(await admission.innerText(), /eligible: release_probe_passed/);
  assert.doesNotMatch(await lifecycle.innerText(), /Input unavailable/);
  inputAdmission = undefined;
  backend = { platform: 'x11', environment: 'existing_session', input_supported: false };
  await power.click();
  await page.waitForFunction(() => !view.toggling && view.status.runtime_enabled === true);
  assert.equal(await power.isChecked(), true);
  assert.match(await lifecycle.innerText(), /Runtime generation\s+1/);
  assert.match(await lifecycle.innerText(), /Input unavailable/);
  assert.deepEqual(requests.slice(-2), ['/api/computer/enabled', '/api/computer']);
  assert.match(await overview.innerText(), /Blocked/);
  backend.input_supported = true;
  await page.evaluate(() => view.refresh());
  assert.match(await overview.innerText(), /Available/);
  monitorCount = 0;
  await page.evaluate(() => view.refresh());
  assert.match(await overview.innerText(), /Blocked/);
  monitorCount = undefined;
  await page.evaluate(() => view.refresh());
  assert.match(await overview.innerText(), /Not reported/);
  await power.click();
  await page.waitForFunction(() => !view.toggling && view.status.runtime_enabled === false);
  assert.equal(await power.isChecked(), false);
  assert.equal(requests.filter(p => /observe|evidence/.test(p)).length, 0, 'toggle never captures');
  // Real keyboard activation, not direct Vue method invocation.
  const observe = page.getByRole('button', { name: 'View screenshot', exact: true });
  await observe.focus(); await page.keyboard.press('Enter');
  await page.waitForFunction(() => !!view.frameUrl);
  assert.equal(await page.locator('img').count(), 1);
  assert.match(await page.locator('figcaption').innerText(), /Fresh frame/);
  await page.waitForFunction(() => view.freshness.startsWith('Stale'));
  // Explicit hide releases private object URL.
  await page.getByRole('button', { name: 'Hide frame', exact: true }).click();
  assert.equal(await page.locator('img').count(), 0);
  // Hanging Observe cannot disable Stop; late frame response stays discarded.
  holdObserve = true;
  await observe.click();
  await page.waitForFunction(() => view.observing);
  for (let n = 0; n < 50 && !blocked; n++) await new Promise(r => setTimeout(r, 10));
  assert.ok(blocked);
  const stop = page.getByRole('button', { name: 'Stop computer session', exact: true });
  assert.equal(await stop.isEnabled(), true);
  assert.ok((await stop.boundingBox()).height >= 44);
  await stop.tap();
  await page.waitForFunction(() => view.status.state === 'cancelled');
  await blocked.fulfill({ contentType: 'application/json', body: JSON.stringify(frame()) });
  blocked = null; holdObserve = false;
  await page.waitForTimeout(100);
  assert.equal(await page.locator('img').count(), 0);
  await page.getByRole('button', { name: 'Pause and revoke agent input' }).click();
  await page.waitForFunction(() => view.status.state === 'paused');
  assert.match(await page.locator('#app').innerText(), /Input is revoked/);
  await page.getByLabel('Filename', { exact: true }).fill('drawing.png');
  await page.getByRole('button', { name: 'Prepare export', exact: true }).click();
  await page.waitForFunction(() => !!view.artifact);
  const downloaded = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download drawing.png', exact: true }).click();
  assert.equal((await downloaded).suggestedFilename(), 'drawing.png');
  // Revocation clears both frame and prepared artifact, and reconnect never captures.
  await observe.click(); await page.waitForFunction(() => !!view.frameUrl);
  code = 403;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && !!view.error);
  assert.equal(await page.locator('img').count(), 0);
  assert.equal(await page.getByRole('button', { name: 'Download drawing.png' }).count(), 0);
  assert.match(await page.getByRole('alert').innerText(), /Access unavailable or revoked/);
  code = 503;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => view.status.state === 'unavailable');
  assert.equal(await stop.isEnabled(), true);
  const captureCount = requests.filter(p => p.endsWith('/observe')).length;
  code = 200;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading);
  assert.equal(requests.filter(p => p.endsWith('/observe')).length, captureCount);
  // Lifecycle mutations must not serialize emergency stop/pause behind them.
  holdToggle = true;
  await power.click();
  await page.waitForFunction(() => view.toggling);
  for (let n = 0; n < 50 && !blockedToggle; n++) await new Promise(r => setTimeout(r, 10));
  assert.ok(blockedToggle);
  assert.equal(await stop.isEnabled(), true);
  assert.equal(await page.getByRole('button', { name: 'Pause and revoke agent input' }).isEnabled(), true);
  await page.getByRole('button', { name: 'Pause and revoke agent input' }).click();
  await page.waitForFunction(() => !view.pausing && view.status.state === 'paused');
  assert.ok(blockedToggle, 'Pause completed before the blocked lifecycle response');
  await stop.click();
  await page.waitForFunction(() => view.status.state === 'cancelled');
  await blockedToggle.fulfill({ contentType: 'application/json', body: JSON.stringify({ enabled: true }) });
  blockedToggle = null; holdToggle = false;
  await page.waitForFunction(() => !view.toggling);
  assert.equal(await page.locator('img').count(), 0);
  assert.equal(await page.evaluate(() => view.adminReady), false, 'Stop readback does not settle the interrupted Enable');
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.adminReady);
  // A generation change invalidates evidence even with the same session ID.
  await observe.click(); await page.waitForFunction(() => !!view.frameUrl);
  runtimeGeneration++; backend = undefined; restartRequired = false; applicationProfiles = [{ id: 'bogus', label: '<script>bad</script>', input: 'ready' }, null];
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && !view.frameUrl);
  assert.match(await lifecycle.innerText(), /Input capability is unknown/);
  assert.match(await lifecycle.innerText(), /None reported/);
  assert.match(await applications.innerText(), /No application profiles reported/);
  assert.equal(await applications.locator('script').count(), 0);
  // Session revocation, independent of runtime generation, also retires pixels.
  await observe.click(); await page.waitForFunction(() => !!view.frameUrl);
  sessionGeneration++;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && !view.frameUrl);
  state = 'quarantined'; recovery = { status: 'operator_reconciliation_required', reason: 'controller_lost', complete: false };
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.status.state === 'quarantined');
  const beforeRecoveryCapture = requests.filter(p => /observe|evidence/.test(p)).length;
  const verifyWorkload = page.getByRole('button', { name: 'Verify recorded workload absence', exact: true });
  await verifyWorkload.focus(); await page.keyboard.press('Enter');
  await page.waitForFunction(() => !view.recovering && view.status.state === 'closed');
  assert.match(await page.getByRole('region', { name: 'Recovery evidence' }).innerText(), /Cleanup verified/);
  assert.equal(requests.filter(p => /observe|evidence/.test(p)).length, beforeRecoveryCapture);
  // Manual recovery requires an exact, generation-bound human attestation.
  state = 'quarantined'; recovery = { status: 'operator_reconciliation_required', reason: 'controller_lost', complete: false };
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.status.state === 'quarantined');
  const acknowledge = page.getByRole('button', { name: 'Acknowledge unverified cleanup', exact: true });
  const acknowledgment = page.locator('#computer-reconciliation-ack');
  await assertSharedField(acknowledgment, 'the cleanup acknowledgement box uses the shared field style');
  assert.ok(await acknowledge.isDisabled());
  await acknowledgment.fill('yes');
  assert.ok(await acknowledge.isDisabled());
  await acknowledgment.fill('ACKNOWLEDGE UNVERIFIED CLEANUP computer-session');
  assert.ok(await acknowledge.isEnabled());
  sessionGeneration++;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && !view.reconciliationAck);
  assert.ok(await acknowledge.isDisabled(), 'stale attestation is invalidated with session generation');
  await acknowledgment.fill('ACKNOWLEDGE UNVERIFIED CLEANUP computer-session');
  await acknowledge.click();
  await page.waitForFunction(() => !view.recovering && view.status.state === 'closed');
  assert.match(await page.getByRole('region', { name: 'Recovery evidence' }).innerText(), /Cleanup not verified/);
  assert.equal(requests.filter(p => p === '/api/computer/reconcile').length, 1);
  assert.equal(requests.filter(p => /observe|evidence/.test(p)).length, beforeRecoveryCapture);
  // Older persisted sessions have no runtime descriptor. Their explicit
  // attestation must use the legacy route, not the descriptor-only reconcile API.
  state = 'quarantined'; sessionGeneration++;
  recovery = { status: 'operator_cleanup_required', reason: 'legacy_runtime_identity_missing', complete: false };
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.status.state === 'quarantined');
  await acknowledgment.fill('ACKNOWLEDGE UNVERIFIED CLEANUP computer-session');
  await acknowledge.click();
  await page.waitForFunction(() => !view.recovering);
  assert.equal(await page.evaluate(() => view.status.state), 'closed');
  assert.equal(requests.filter(p => p === '/api/computer/acknowledge_legacy').length, 1);
  assert.equal(requests.filter(p => p === '/api/computer/reconcile').length, 1);
  assert.match(await page.getByRole('region', { name: 'Recovery evidence' }).innerText(), /Cleanup not verified/);
  assert.equal(requests.filter(p => /observe|evidence/.test(p)).length, beforeRecoveryCapture);
  // R29: preserve factual status, but revoke every evidence/config/session
  // authority after a preflight rejection, failed read, or unknown mutation.
  const snapshot = await page.evaluate(() => JSON.stringify(view.status));
  const stamp = await page.evaluate(() => view.checkedAt);
  let beforeToggle = requests.filter(p => p.endsWith('/enabled')).length;
  toggleFailure = 'preflight';
  await power.click();
  await page.waitForFunction(() => !view.toggling && !!view.error);
  assert.equal(await page.evaluate(() => JSON.stringify(view.status)), snapshot);
  assert.equal(await page.evaluate(() => view.checkedAt), stamp);
  assert.equal(await page.evaluate(() => view.adminReady), false);
  assert.equal(await power.count(), 0);
  assert.equal(await observe.isDisabled(), true);
  assert.match(await page.locator('.computer-status-card').innerText(), /Last-known session \(not current\)/i);
  assert.match(await page.getByRole('alert').innerText(), /Not applied \(preflight rejection\)/);
  assert.match(await page.getByRole('alert').innerText(), /Repair the configured storage ownership/);
  assert.equal(await page.getByRole('alert').locator('b').count(), 0, 'remedy is escaped text');
  const afterFailure = requests.length;
  await page.evaluate(async () => {
    await view.observe(); await view.exportFile(); await view.download();
    await view.setEnabled(true); await view.recover(); await view.reconcile();
    await view.control('resume');
  });
  assert.equal(requests.length, afterFailure, 'direct method calls cannot use retained authority');
  await page.waitForTimeout(5200);
  assert.equal(requests.length, afterFailure, 'failure requires independent refresh; no implicit retry or reauthorization');
  assert.equal(requests.filter(p => p.endsWith('/enabled')).length, beforeToggle + 1);
  toggleFailure = null;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.adminReady);
  assert.equal(requests.filter(p => p.endsWith('/enabled')).length, beforeToggle + 1, 'refresh never replays enable');

  // A read failure is not an unknown lifecycle mutation. Transient unavailability
  // retains owner/generations/backend details but no frames or export handles.
  await observe.click(); await page.waitForFunction(() => !!view.frameUrl);
  const readSnapshot = await page.evaluate(() => JSON.stringify(view.status));
  statusFailure = 'unavailable';
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && !!view.error);
  assert.equal(await page.evaluate(() => JSON.stringify(view.status)), readSnapshot);
  assert.equal(await page.evaluate(() => view.frameUrl), '');
  assert.match(await page.getByRole('alert').innerText(), /No mutation was requested by this read/);
  assert.doesNotMatch(await page.getByRole('alert').innerText(), /outcome unknown/);
  assert.equal(await observe.isDisabled(), true);
  assert.equal(await stop.isEnabled(), true, 'independent revoke-only emergency path survives failed status');
  statusFailure = null;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.adminReady);

  beforeToggle = requests.filter(p => p.endsWith('/enabled')).length;
  toggleFailure = 'network';
  await power.click();
  await page.waitForFunction(() => !view.toggling && !!view.error);
  assert.match(await page.getByRole('alert').innerText(), /outcome unknown/);
  assert.doesNotMatch(await page.getByRole('alert').innerText(), /Not applied/);
  assert.equal(await page.evaluate(() => JSON.stringify(view.status)), readSnapshot);
  assert.equal(requests.filter(p => p.endsWith('/enabled')).length, beforeToggle + 1);
  toggleFailure = null;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.adminReady);

  // Successful POST followed by failed GET must not be labelled not_applied,
  // and never replaces the complete last-known snapshot with a partial ACK.
  statusFailure = 'network';
  await power.click();
  await page.waitForFunction(() => !view.toggling && !!view.error);
  assert.match(await page.getByRole('alert').innerText(), /mutation was acknowledged, but status refresh failed/);
  assert.equal(await page.evaluate(() => JSON.stringify(view.status)), readSnapshot);
  assert.equal(await page.evaluate(() => view.adminReady), false);
  statusFailure = null;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.adminReady);

  // An already pending read cannot restore readiness after a mutation starts.
  holdStatus = true;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  for (let n = 0; n < 50 && !blockedStatus; n++) await new Promise(r => setTimeout(r, 10));
  assert.ok(blockedStatus);
  const raceStatus = summary();
  holdToggle = true;
  await power.click();
  await page.waitForFunction(() => view.toggling);
  for (let n = 0; n < 50 && !blockedToggle; n++) await new Promise(r => setTimeout(r, 10));
  assert.ok(blockedToggle);
  await blockedStatus.fulfill({ contentType: 'application/json', body: JSON.stringify(raceStatus) });
  blockedStatus = null; holdStatus = false;
  await page.waitForTimeout(50);
  assert.equal(await page.evaluate(() => view.adminReady), false, 'pre-mutation read is retired');
  const raceRequests = requests.length;
  await page.evaluate(async () => { await view.refresh(); await view.observe(); await view.setEnabled(false); });
  assert.equal(requests.length, raceRequests, 'pending mutation cannot gain authority from a late read');
  await blockedToggle.fulfill({ contentType: 'application/json', body: JSON.stringify({ enabled: true }) });
  blockedToggle = null; holdToggle = false;
  await page.waitForFunction(() => !view.toggling && view.adminReady);

  // Direct method invocations after identity change are fenced before the
  // display timer notices the new token; no private handles cross identities.
  const identityRequests = requests.length;
  await page.evaluate(async () => {
    api.setToken('other-fixture');
    await view.observe(); await view.exportFile(); await view.setEnabled(false);
    await view.recover(); await view.reconcile(); await view.download();
    api.setToken('fixture-only');
  });
  assert.equal(requests.length, identityRequests);

  // Rejected mutations hide admin controls and are not retried automatically.
  const togglesBefore = requests.filter(p => p.endsWith('/enabled')).length;
  code = 403;
  await power.click();
  await page.waitForFunction(() => !view.toggling && !!view.error);
  assert.equal(await power.count(), 0);
  assert.equal(await page.locator('.computer-setup').count(), 0);
  assert.equal(requests.filter(p => p.endsWith('/enabled')).length, togglesBefore + 1);
  assert.match(await page.getByRole('alert').innerText(), /Access unavailable or revoked/);
  // Leaving a kept-alive inspector must retire a hung status read. Otherwise
  // its loading flag suppresses every refresh after reactivation indefinitely.
  code = 200;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.adminReady);
  holdStatus = true;
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  for (let n = 0; n < 50 && !blockedStatus; n++) await new Promise(r => setTimeout(r, 10));
  assert.ok(blockedStatus);
  const oldStatus = summary(), retiredStatus = blockedStatus;
  await page.evaluate(() => window.showComputer(false));
  blockedStatus = null; state = 'paused'; sessionGeneration++;
  computer.open_app_allowlist = ['saved-while-away.desktop'];
  const statusCount = requests.filter(p => p === '/api/computer').length;
  const setupCount = setupReads.length;
  await page.evaluate(() => window.showComputer(true));
  for (let n = 0; n < 50 && !blockedStatus; n++) await new Promise(r => setTimeout(r, 10));
  assert.ok(blockedStatus);
  assert.equal(requests.filter(p => p === '/api/computer').length, statusCount + 1,
    'reactivation starts a new status read without waiting for the retired request');
  // P3-15: The kept-alive setup panel only reloads once authorization returns.
  assert.equal(await page.evaluate(() => view.adminReady), false);
  assert.equal(await launch.count(), 0);
  assert.equal(setupReads.length, setupCount, 'setup must not load before the delayed status response');
  holdStatus = false;
  await blockedStatus.fulfill({ json: { ...summary(), started_at: startedAt } });
  await page.waitForFunction(() => !view.loading && view.adminReady && view.status.state === 'paused');
  await launch.waitFor({ state: 'attached', timeout: 5000 });
  assert.equal(await launch.inputValue(), 'saved-while-away.desktop');
  assert.deepEqual(setupReads.slice(setupCount).sort(), ['/api/config', '/api/config/meta']);
  const setup = page.locator('.computer-setup');
  if (!(await setup.evaluate(el => el.open))) await setup.locator(':scope > summary').click();
  const x11Setup = setup.locator('details').filter({ has: page.locator('summary').filter({ hasText: /^X11/ }) });
  if (!(await x11Setup.evaluate(el => el.open))) await x11Setup.locator('summary').click();
  await launch.fill('unsaved-draft.desktop');
  await page.evaluate(() => view.refresh());
  assert.equal(await launch.inputValue(), 'unsaved-draft.desktop', 'ordinary status refresh preserves the draft');
  assert.equal(setupReads.length, setupCount + 2);
  await retiredStatus.fulfill({ contentType: 'application/json', body: JSON.stringify(oldStatus) });
  await page.waitForTimeout(50);
  assert.equal(await page.evaluate(() => view.status.state), 'paused', 'retired response cannot overwrite current state');
  console.log('PASS P3-15: cached Computer tab reloads Desktop setup once after delayed authorization and preserves drafts on status refresh.');
  hostSessions = [
    { session_id: 'admin-session', owner_id: 'alice', state: 'paused', session_generation: 10 },
    { session_id: 'bridge-session', owner_id: bridgeFixtureId, state: 'quarantined', session_generation: 20 },
  ];
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.adminReady && view.status.sessions?.length === 2);
  const observesBeforeSelect = requests.filter(path => path === '/api/computer/observe').length;
  await assertSharedField(page.getByLabel('Host sessions', { exact: true }), 'the Host sessions dropdown uses the shared field style');
  const picker = page.getByLabel('Host sessions', { exact: true });
  await page.waitForFunction(() => document.querySelector('#computer-host-session')?.textContent.includes('Bridge fixture'));
  const labels = await picker.textContent();
  assert.ok(!labels.includes(bridgeFixtureId));
  assert.doesNotMatch(labels, /bridge-session|admin-session/);
  await picker.selectOption('bridge-session');
  await page.waitForFunction(() => !view.loading && view.adminReady && view.status.session_id === 'bridge-session');
  assert.equal(selectedHostSession, 'bridge-session');
  assert.equal(await page.evaluate(() => view.status.owner_id), bridgeFixtureId);
  // Any admin observes and exports a session someone else started, and both act on
  // exactly the selected one (Odin's PR #755 review), never the host's current one.
  await observe.click();
  await page.waitForFunction(() => !view.observing && !!view.frameUrl);
  assert.deepEqual(observedSelection, { session_id: 'bridge-session', generation: 20 });
  await page.getByRole('button', { name: 'Prepare export', exact: true }).click();
  await page.waitForFunction(() => !view.exporting && !!view.artifact);
  assert.deepEqual(exportedSelection, { session_id: 'bridge-session', generation: 20 });
  // P2-13: Stop for an explicit selection does not wait for a held Pause.
  holdPause = true;
  await pauseControl.click();
  for (let n = 0; n < 50 && !blockedPause; n++) await new Promise(r => setTimeout(r, 10));
  assert.ok(blockedPause);
  assert.deepEqual(blockedPause.request().postDataJSON(), { session_id: 'bridge-session', generation: 20 });
  assert.equal(await page.evaluate(() => view.adminReady), false);
  assert.ok(await stop.isEnabled());
  const [stopPosted] = await Promise.all([
    page.waitForRequest(req => req.url().endsWith('/api/computer/stop'), { timeout: 5000 }), stop.click(),
  ]);
  assert.deepEqual(stopPosted.postDataJSON(), { session_id: 'bridge-session', generation: 20 });
  await page.waitForFunction(() => !view.stopping && view.status.state === 'cancelled');
  assert.deepEqual(stoppedHostSession, { session_id: 'bridge-session', generation: 20 });
  assert.equal(hostSessions[0].state, 'paused', 'the default session was not stopped');
  assert.equal(await page.evaluate(() => view.pausing), true, 'Stop completed before Pause was released');
  await blockedPause.fulfill({ json: { ...summary(), session_id: 'bridge-session', state: 'paused' } });
  await page.waitForFunction(() => !view.pausing);
  assert.equal(await page.evaluate(() => view.status.state), 'cancelled', 'late Pause cannot overwrite Stop');
  holdPause = false;

  const stopsBeforeIdentityChange = requests.filter(path => path === '/api/computer/stop').length;
  await page.evaluate(async () => {
    api.setToken('other-fixture');
    await view.control('stop');
    api.setToken('fixture-only');
  });
  assert.match(await page.getByRole('alert').innerText(), /Stop was not sent.*selected session/i);
  assert.equal(requests.filter(path => path === '/api/computer/stop').length, stopsBeforeIdentityChange);

  // A stale or missing target is reported, not retried against the default.
  hostSessions[1].session_generation++;
  await stop.click();
  await page.waitForFunction(() => !view.stopping && !!view.error);
  assert.deepEqual(stoppedHostSession, { session_id: 'bridge-session', generation: 21 });
  assert.match(await page.getByRole('alert').innerText(), /Stop was not applied.*generation changed/);
  await page.getByRole('button', { name: 'Refresh status', exact: true }).click();
  await page.waitForFunction(() => !view.loading && view.adminReady);
  hostSessions.pop();
  await stop.click();
  await page.waitForFunction(() => !view.stopping && !!view.error);
  assert.deepEqual(stoppedHostSession, { session_id: 'bridge-session', generation: 22 });
  assert.match(await page.getByRole('alert').innerText(), /Stop could not be confirmed.*selected session is unavailable/i);
  const stopCount = requests.filter(path => path === '/api/computer/stop').length;
  await stop.click();
  assert.match(await page.getByRole('alert').innerText(), /Stop was not sent.*selected session/i);
  assert.equal(requests.filter(path => path === '/api/computer/stop').length, stopCount);
  assert.equal(hostSessions[0].state, 'paused');
  await page.getByRole('button', { name: 'Clear session selection' }).click();
  await page.waitForFunction(() => !view.loading && view.adminReady && view.status.session_id === 'admin-session');
  assert.equal(requests.filter(path => path === '/api/computer/observe').length, observesBeforeSelect + 1);
  assert.deepEqual(errors, []);
  console.log('PASS P2-13: exact selected Stop during held Pause; stale and unavailable targets never fall back.');
  console.log('PASS computer operator: authenticated lifecycle/readback, R29 preflight not_applied versus unknown mutation versus acknowledged/read failure, preserved historical status, exact selected-session observe/export/stop for any admin, explicit refresh without replay, token/mutation-read race fences, independent stop/pause during blocked toggle and Observe, no late frame, generation invalidation, keyboard/touch, explicit export/download, unavailable/reconnect.');
} finally {
  await browser?.close(); await server.close();
}
