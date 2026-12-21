// Update page (one-click updates for every install type).
//
// Drives the REAL page setup and renders its real template against scripted
// API replies, including Odin disappearing while he restarts, a proxy
// answering 502 for him, a lost session, a rollback and Docker's commands.
// Timers are recorded, never waited on; polls are driven by hand.

import assert from 'node:assert/strict';
import { createSSRApp } from 'vue';
import { renderToString } from '@vue/server-renderer';

function storage() {
  const values = new Map();
  return {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key),
  };
}

globalThis.localStorage = storage();
globalThis.sessionStorage = storage();
globalThis.document = {
  createElement() { return {}; },
  querySelectorAll() { return []; },
  addEventListener() {},
  removeEventListener() {},
};
let reloaded = 0;
let timers = [];
globalThis.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
globalThis.clearTimeout = () => {};
globalThis.window = {
  matchMedia() { return { matches: false }; },
  setInterval() { return 0; }, clearInterval() {},
  setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout,
  location: { hash: '#update' },
  addEventListener() {}, removeEventListener() {},
};
globalThis.location = {
  protocol: 'http:', host: 'localhost', hash: '#update', reload() { reloaded += 1; },
};

// Scripted replies, consumed in order: { match: 'GET /api/update/status', status, body }
// or { match, down: true } for a refused connection.
let script = [];
const requests = [];
globalThis.fetch = async (path, options = {}) => {
  const call = `${options.method || 'GET'} ${path}`;
  requests.push(call);
  const index = script.findIndex(step => call.startsWith(step.match));
  if (index < 0) throw new Error(`unscripted request: ${call}`);
  const [step] = script.splice(index, 1);
  if (step.down) throw new TypeError('Failed to fetch');
  return new Response(JSON.stringify(step.body ?? {}), {
    status: step.status ?? 200, headers: { 'Content-Type': 'application/json' },
  });
};

const quietWarn = console.warn;
async function quietly(run) {
  console.warn = () => {};
  try { return await run(); } finally { console.warn = quietWarn; }
}

const { default: page } = await quietly(() => import('../ui/js/pages/update.js'));

function render(state) {
  return quietly(() => renderToString(createSSRApp({ ...page, setup: () => state })));
}

const PACKAGE_MANUAL = {
  note: 'Run these on the machine Odin runs on:',
  commands: ['curl -LO https://github.com/Calmingstorm/Odin/releases/download/v4.40.0/odin_4.40.0_amd64.deb',
             'sudo apt install ./odin_4.40.0_amd64.deb'],
};
const CHECK = {
  current: '4.39.0', latest: 'v4.40.0', update_available: true, changelog: '## [4.40.0]\nNotes',
  release_url: 'https://github.com/Calmingstorm/Odin/releases/tag/v4.40.0',
  install_type: 'package', can_apply: true, apply_blocker: null, manual: PACKAGE_MANUAL,
};
const idle = { install_type: 'package', current: '4.39.0', update: { state: 'idle' } };
const status = (update, extra = {}) => ({ install_type: 'package', current: '4.39.0', update, ...extra });

async function fresh(statusReply, checkReply = CHECK) {
  script = [{ match: 'GET /api/update/status', body: statusReply },
            { match: 'GET /api/update/check', body: checkReply }];
  timers = [];
  const state = await quietly(() => page.setup());
  await state.pollOnce();
  await state.checkUpdate();
  assert.equal(script.length, 0, 'the page skipped its first status or check request');
  return state;
}

// --- A package install with an update offers the button -------------------
{
  const state = await fresh(idle);
  const html = await render(state);
  assert.match(html, /Update available: v4\.40\.0/);
  assert.match(html, /Update &amp; Restart/, 'a package install lost its Update button');
  assert.match(html, /Installed as: \.deb package/);
  assert.doesNotMatch(html, /sudo apt install/, 'manual steps shown although the button works');
  assert.equal(state.showManual.value, false);
}

// --- Starting it, then following it through the restart ------------------
{
  const state = await fresh(idle);
  script = [{ match: 'POST /api/update/apply', status: 202,
              body: { status: 'started', install_type: 'package', version: 'v4.40.0', request_id: 'r1' } }];
  await state.startUpdate();
  assert.equal(state.updating.value, true, 'a started update is not shown as running');
  let html = await render(state);
  assert.match(html, /Updating to v4\.40\.0/);
  assert.match(html, /Check the release/);
  assert.doesNotMatch(html, /Update available: v/, 'the offer stayed up while updating');
  assert.equal(timers.at(-1).ms, 2000, 'no status poll was scheduled');

  script = [{ match: 'GET /api/update/status',
              body: status({ id: 'r1', state: 'downloading', target: '4.40.0', previous: '4.39.0',
                             message: 'Downloading Odin 4.40.0.' }) }];
  await state.pollOnce();
  html = await render(state);
  assert.match(html, /✓<\/span>\s*<span>Check the release/, 'a finished step was not ticked');
  assert.match(html, /Downloading Odin 4\.40\.0\./);

  // Odin goes away while apt restarts him; then a proxy answers 502 for him.
  script = [{ match: 'GET /api/update/status', down: true }];
  await state.pollOnce();
  assert.equal(state.unreachable.value, true);
  html = await render(state);
  assert.match(html, /Odin is restarting\. This page keeps checking/);
  script = [{ match: 'GET /api/update/status', status: 502, body: null }];
  await state.pollOnce();
  assert.equal(state.unreachable.value, true, 'a proxy 502 during the restart ended the wait');
  assert.equal(state.error.value, null, 'a restart showed as an error');
  assert.equal(timers.at(-1).ms, 2000, 'polling stopped while Odin was away');

  script = [{ match: 'GET /api/update/status',
              body: status({ id: 'r1', state: 'restarting', target: '4.40.0', previous: '4.39.0',
                             message: 'Odin 4.40.0 is installed; checking that it stays up.' }) }];
  await state.pollOnce();
  assert.equal(state.unreachable.value, false);
  script = [{ match: 'GET /api/update/status',
              body: { ...status({ id: 'r1', state: 'done', target: '4.40.0', previous: '4.39.0',
                                  message: 'Updated to Odin 4.40.0.' }), current: '4.40.0' } }];
  await state.pollOnce();
  html = await render(state);
  assert.match(html, /Updated to v4\.40\.0/);
  assert.match(html, /reloads into the new version/);
  const reload = timers.at(-1);
  assert.equal(reload.ms, 2500, 'a finished update did not schedule the reload');
  reload.fn();
  assert.equal(reloaded, 1);
}

// --- An earlier update's result never ends the wait for this one ---------
{
  const state = await fresh(idle);
  script = [{ match: 'POST /api/update/apply', status: 202,
              body: { status: 'started', install_type: 'package', version: 'v4.40.0', request_id: 'new' } }];
  await state.startUpdate();
  reloaded = 0;
  script = [{ match: 'GET /api/update/status',
              body: status({ id: 'old', state: 'done', target: '4.39.0', message: 'Updated to Odin 4.39.0.',
                             finished_at: new Date().toISOString() }) }];
  await state.pollOnce();
  assert.equal(state.updating.value, true, "an earlier update's done ended this one");
  assert.notEqual(timers.at(-1).ms, 2500, "an earlier update's done scheduled a reload");
  assert.equal(timers.at(-1).ms, 2000, 'polling stopped on a foreign report');
  script = [{ match: 'GET /api/update/status',
              body: status({ id: 'new', state: 'downloading', target: '4.40.0', message: 'Downloading.' }) }];
  await state.pollOnce();
  assert.match(await render(state), /Downloading\./);
}

// --- A rollback shows why, the log and the manual commands ---------------
{
  const running = status({ id: 'r2', state: 'installing', target: '4.40.0', previous: '4.39.0',
                           message: 'Installing Odin 4.40.0 with apt.' });
  const state = await fresh(running);
  assert.equal(state.updating.value, true, 'an update already running at page load was not followed');
  for (const id of ['another-update', null, undefined]) {
    script = [{ match: 'GET /api/update/status', body: status({ id, state: 'done', target: '4.41.0' }) }];
    await state.pollOnce();
    assert.equal(state.progress.value.id, 'r2', 'a foreign or unidentified result replaced the joined update');
    assert.equal(state.finishedOk.value, false);
    assert.equal(timers.at(-1).ms, 2000, 'a foreign or unidentified result stopped polling');
  }
  script = [{ match: 'GET /api/update/status', body: status({
    id: 'r2', state: 'rolled_back', target: '4.40.0', previous: '4.39.0',
    message: 'apt could not install Odin 4.40.0. Odin 4.39.0 was reinstalled and is running.',
    log_tail: ['E: Sub-process /usr/bin/dpkg returned an error code (1)'],
    finished_at: new Date().toISOString() }, { manual: PACKAGE_MANUAL }) }];
  await state.pollOnce();
  const html = await render(state);
  assert.match(html, /Update failed; Odin v4\.39\.0 was put back/);
  assert.match(html, /returned an error code \(1\)/, 'the install log was not shown');
  assert.match(html, /sudo apt install \.\/odin_4\.40\.0_amd64\.deb/, 'no manual commands after a rollback');
  assert.doesNotMatch(html, /You&#39;re running the latest version/);
}

// --- Missing and superseded status stops polling after a bounded wait ----
{
  const state = await fresh(status({ id: 'joined', state: 'installing', target: '4.40.0' }));
  const realNow = Date.now;
  let now = realNow();
  Date.now = () => now;
  try {
    script = [{ match: 'GET /api/update/status', body: idle }];
    await state.pollOnce();
    now += 10 * 60 * 1000;
    script = [{ match: 'GET /api/update/status', body: status({
      id: 'replacement', state: 'failed', target: '4.41.0', message: 'Unrelated failure.',
    }, { manual: { commands: ['unrelated commands'] } }) }];
    await state.pollOnce();
    assert.equal(state.progress.value.id, 'joined', 'foreign failure replaced the joined update');
    assert.deepEqual(state.manual.value, PACKAGE_MANUAL, 'foreign status supplied manual steps');
    assert.equal(timers.at(-1).ms, 2000);
    now += 10 * 60 * 1000;
    const before = timers.length;
    script = [{ match: 'GET /api/update/status', body: status({ id: 'replacement', state: 'installing' }) }];
    await state.pollOnce();
    assert.equal(timers.length, before, 'polling continued after the status deadline');
  } finally {
    Date.now = realNow;
  }
  const html = await render(state);
  assert.match(html, /Could not confirm how this update finished/);
  assert.doesNotMatch(html, /has not answered|Update &amp; Restart|Unrelated failure/);
  assert.equal(state.updating.value, false, 'the progress spinner stayed active after giving up');
}

// --- Active records without IDs never establish a transaction -----------
{
  const state = await fresh(status({ id: null, state: 'installing', target: '4.40.0' }));
  script = [{ match: 'GET /api/update/status', body: status({ id: 'old', state: 'done', target: '4.39.0' }) }];
  await state.pollOnce();
  assert.equal(state.progress.value, null, 'an anonymous active record attached to an unrelated success');
  assert.equal(timers.at(-1).ms, 2000);

  script = [{ match: 'GET /api/update/status', body: status({ id: 'real', state: 'restarting' }) }];
  await state.pollOnce();
  assert.equal(state.progress.value.id, 'real', 'the page did not join once an identified update appeared');
}

// --- An accepted request without an ID cannot be followed ---------------
{
  const state = await fresh(idle);
  script = [{ match: 'POST /api/update/apply', status: 202, body: { request_id: null } }];
  await state.startUpdate();
  assert.equal(timers.length, 0, 'an anonymous acknowledgement started uncorrelated polling');
  assert.match(await render(state), /Could not confirm how this update finished/);
}

// --- Docker: the host commands, never a button ----------------------------
{
  const state = await fresh({ install_type: 'docker', current: '4.39.0', update: { state: 'idle' } }, {
    ...CHECK, install_type: 'docker', can_apply: false,
    apply_blocker: 'Docker installs update on the host, not from inside the container.',
    manual: { note: 'Run these on the host, in the folder that holds docker-compose.yml:',
              commands: ['git pull --ff-only', 'docker compose up -d --build'] },
  });
  const html = await render(state);
  assert.doesNotMatch(html, /Update &amp; Restart/, 'Docker was offered a button that cannot work');
  assert.match(html, /Docker installs update on the host/);
  assert.match(html, /docker compose up -d --build/);
  assert.match(html, /Installed as: Docker/);
}

// --- Finished updates from before this visit ------------------------------
{
  const done = status({ id: 'old', state: 'done', target: '4.39.0', message: 'Updated to Odin 4.39.0.',
                        finished_at: new Date().toISOString() });
  let state = await fresh(done, { ...CHECK, update_available: false });
  let html = await render(state);
  assert.doesNotMatch(html, /Updated to v4\.39\.0/, 'an old success was shown as news');
  assert.match(html, /You&#39;re running the latest version/);
  assert.equal(timers.length, 0, 'an old success scheduled a reload');

  const recent = status({ id: 'old', state: 'failed', target: '4.40.0', message: 'Could not reach GitHub.',
                          finished_at: new Date().toISOString() }, { manual: PACKAGE_MANUAL });
  state = await fresh(recent);
  html = await render(state);
  assert.match(html, /Update failed/, 'a failure from today was hidden');
  assert.match(html, /Could not reach GitHub/);

  const stale = status({ id: 'old', state: 'failed', target: '4.40.0', message: 'Could not reach GitHub.',
                         finished_at: '2026-01-01T00:00:00Z' });
  state = await fresh(stale);
  html = await render(state);
  assert.doesNotMatch(html, /Update failed/, 'a months-old failure was still shown');
}

// --- A session that ends during the restart -------------------------------
{
  const state = await fresh(status({ id: 'r3', state: 'installing', target: '4.40.0' }));
  script = [{ match: 'GET /api/update/status', status: 401, body: { error: 'Unauthorized' } }];
  await state.pollOnce();
  const html = await render(state);
  assert.equal(state.sessionLost.value, true);
  assert.match(html, /Log in again to see how the update finished/);
}

// --- Odin never comes back ---------------------------------------------------
{
  const state = await fresh(status({ id: 'r4', state: 'installing', target: '4.40.0' }));
  const realNow = Date.now;
  let now = realNow();
  Date.now = () => now;
  try {
    script = [{ match: 'GET /api/update/status', down: true }];
    await state.pollOnce();
    now += 21 * 60 * 1000;
    script = [{ match: 'GET /api/update/status', down: true }];
    await state.pollOnce();
  } finally {
    Date.now = realNow;
  }
  assert.equal(state.gaveUp.value, true);
  const html = await render(state);
  assert.match(html, /has not answered for 20 minutes/);
  assert.match(html, /sudo apt install/, 'no manual commands once the page gave up');
}

// --- A refused start shows the reason and the commands --------------------
{
  const state = await fresh(idle);
  script = [{ match: 'POST /api/update/apply', status: 409,
              body: { error: 'One-click updates are turned off on this machine.', manual: PACKAGE_MANUAL } }];
  await state.startUpdate();
  assert.equal(state.updating.value, false);
  const html = await render(state);
  assert.match(html, /One-click updates are turned off/);
  assert.match(html, /sudo apt install \.\/odin_4\.40\.0_amd64\.deb/, 'a refused start hid the commands');
}

console.log('update page: package, progress through restart, rollback, correlation, docker, history, '
  + 'session, give-up and refusal checks passed');
