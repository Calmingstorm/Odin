// WebUI fixes from the 2026-12-21 audit (#856, #876, #877, #878, #879, #881).
//
// Each block drives the REAL page setup with fixture API replies and renders
// its real template, so a field name, resolver or form rule that drifts from
// what the server writes fails here instead of on an operator's screen.

import assert from 'node:assert/strict';
import { createSSRApp, nextTick } from 'vue';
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
globalThis.window = {
  matchMedia() { return { matches: false }; },
  setInterval() { return 0; }, clearInterval() {}, setTimeout, clearTimeout,
  location: { hash: '#dashboard' },
  addEventListener() {}, removeEventListener() {},
};
globalThis.location = { protocol: 'http:', host: 'localhost', hash: '#dashboard' };

// One route table per block: "METHOD /path" (prefix match) -> reply body.
const requests = [];
let routes = {};
globalThis.fetch = async (path, options = {}) => {
  const method = options.method || 'GET';
  const body = options.body ? JSON.parse(options.body) : null;
  requests.push({ method, path, body });
  const key = Object.keys(routes).find(route => {
    const [routeMethod, prefix] = route.split(' ');
    return routeMethod === method && path.startsWith(prefix);
  });
  const reply = key ? routes[key] : [];
  const value = typeof reply === 'function' ? reply(body, path) : reply;
  return new Response(JSON.stringify(value), {
    status: 200, headers: { 'Content-Type': 'application/json' },
  });
};

const quietWarn = console.warn;
async function quietly(run) {
  console.warn = () => {};
  try { return await run(); } finally { console.warn = quietWarn; }
}

async function load(page) {
  const { default: module } = await quietly(() => import(`../ui/js/pages/${page}.js`));
  return module;
}

function render(page, state) {
  return quietly(() => renderToString(createSSRApp({ ...page, setup: () => state })));
}

// --- #876 Audit Log: the fields AuditLogger writes -------------------------
{
  const page = await load('audit');
  routes = {
    'GET /api/audit/verify': { availability: 'not_enabled', valid: false },
    'GET /api/audit': [
      { timestamp: '2026-12-21T15:00:00+00:00', user_id: '441', user_name: '.calmingstorm',
        tool_name: 'run_command', tool_input: { host: 'server', command: 'uptime' },
        result_summary: 'up 3 days, load 0.10', execution_time_ms: 120 },
      { timestamp: '2026-12-21T15:01:00+00:00', type: 'web_action', method: 'GET',
        path: '/api/status', user_name: 'web-admin', status: 200 },
      { timestamp: '2026-12-21T15:02:00+00:00', type: 'tool_start', tool_name: 'read_file',
        actor: 'scheduler', detail: 'started read of the report' },
    ],
  };
  const state = await quietly(() => page.setup());
  await state.fetchAudit();
  state.expandedIdx.value = 0;
  let html = await render(page, state);
  assert.match(html, /\.calmingstorm/, 'Discord identity lost its user_name fallback');
  assert.match(html, />server<\/td>/, 'host column ignored tool_input.host');
  assert.match(html, /up 3 days, load 0\.10/, 'expanded row hid result_summary');
  assert.match(html, /GET \/api\/status/, 'web action rendered without METHOD /path');
  assert.match(html, /web-admin/, 'web action lost its user_name');
  assert.match(html, />scheduler</, 'entry without user_id or user_name lost its actor');
  state.expandedIdx.value = 2;
  html = await render(page, state);
  assert.match(html, /started read of the report/, 'expanded event row hid detail');
}

// --- #881 Trace Viewer: {tool_use_id, content} results ---------------------
{
  const page = await load('traces');
  routes = {};
  const state = await quietly(() => page.setup());
  state.singleTrace.value = {
    message_id: 'm1', iteration_count: 1, tools_used: ['run_command'], total_duration_ms: 0,
    total_input_tokens: 1, total_output_tokens: 1,
    iterations: [{
      tool_calls: [{ id: 'call_a', name: 'run_command', input: { command: 'uptime' } },
                   { id: 'call_b', name: 'read_file', input: { path: '/tmp/x' } }],
      tool_results: [{ tool_use_id: 'call_b', content: 'line one\nline two', truncated: true },
                     { tool_use_id: 'call_a', content: 'up 3 days' },
                     { tool_use_id: 'gone', content: 'orphan' }],
    }],
  };
  state.toggleIteration('single', 0);
  const html = await render(page, state);
  assert.match(html, /read_file<\/span><span class="text-gray-500"> \(truncated\)/,
    'result was not named after its call, or truncation was hidden');
  assert.match(html, /line one\nline two/, 'result content rendered as a JSON wrapper');
  assert.doesNotMatch(html, /tool_use_id/, 'a raw result wrapper reached the page');
  assert.match(html, /result 2/, 'a result with no matching call lost its fallback label');
  assert.equal(state.resultBody({ output: 'legacy' }), 'legacy', 'older result shapes stopped rendering');
}

// --- #877 API Tokens: the default host stays inside the token's hosts ------
{
  const page = await load('api-tokens');
  routes = {
    'GET /api/tokens': { tokens: [], invalid_entries: [] },
    'GET /api/host-access': { available_hosts: ['server', 'web'] },
    'PUT /api/tokens/': { user_id: 'svc', status: 'updated' },
    'POST /api/tokens': { token: 'fixture', user_id: 'new' },
  };
  const state = await quietly(() => page.setup());
  const form = { username: 'svc', tier: 'admin', label: '', allowed_tools_str: '' };
  // Unchecking the host that is the default clears it.
  state.editForm.value = { ...form, host_mode: 'select', allowed_hosts: ['server', 'web'], default_host: 'server' };
  await nextTick();
  state.toggleEditHost('server', false);
  assert.equal(state.editForm.value.default_host, '', 'unchecking the default host kept it');
  // "No host access" clears it, and the save never carries it.
  state.editForm.value.default_host = 'web';
  state.editForm.value.host_mode = 'none';
  await nextTick();
  assert.equal(state.editForm.value.default_host, '', '"No host access" kept a default host');
  state.editing.value = { user_id: 'svc' };
  state.editForm.value.default_host = 'web';  // even if something set it again before save
  await quietly(() => state.saveEdit());
  const put = requests.filter(r => r.method === 'PUT' && r.path === '/api/tokens/svc').at(-1);
  assert.deepEqual([put.body.allowed_hosts, put.body.default_host], [[], ''],
    'a "No host access" save sent a default host the server refuses');
  // All hosts keeps a chosen default.
  state.editForm.value = { ...form, host_mode: 'default', allowed_hosts: [], default_host: 'web' };
  await nextTick();
  assert.equal(state.editForm.value.default_host, 'web', 'all-hosts mode dropped a valid default');
  // Creating a token follows the same rule.
  state.createForm.value = { ...form, user_id: 'new', host_mode: 'select', allowed_hosts: ['web'], default_host: 'server' };
  await quietly(() => state.createToken());
  const post = requests.filter(r => r.method === 'POST' && r.path === '/api/tokens').at(-1);
  assert.equal(post.body.default_host, '', 'token creation sent a default outside its hosts');
}

// --- #878 Discord Channels: inherited toggles follow the latest global save -
{
  const page = await load('discord-config');
  const channel = (id, config) => ({
    id, name: `chan-${id}`, config,
    effective: { enabled: true, require_mention: true, respond_to_bots: false },
  });
  routes = {
    'GET /api/discord/guilds': [{ id: 'g1', name: 'Guild', config: {},
      channels: [channel('c1', {}), channel('c2', { require_mention: true, respond_to_bots: false })] }],
    'GET /api/discord/members': [],
    'GET /api/discord/connection': { state: 'connected' },
    'GET /api/config': { discord: { allowed_users: [], channels: [], require_mention: true,
      respond_to_bots: false, ignore_bot_ids: [], reply_context: true } },
    'PUT /api/config': body => ({ discord: { allowed_users: [], channels: [], ignore_bot_ids: [],
      reply_context: true, ...body.discord } }),
  };
  const state = await quietly(() => page.setup());
  await quietly(() => state.fetchAll());
  state.expanded.value.g1 = true;
  state.globalDraft.value.require_mention = false;
  state.globalDraft.value.respond_to_bots = true;
  await quietly(() => state.saveGlobalDefaults());
  const html = await render(page, state);
  // One table row per channel: enabled, require mention, respond to bots.
  const rows = Object.fromEntries([...html.matchAll(
    /<td class="font-mono text-sm">#chan-(c\d)<\/td>([\s\S]*?)<\/tr>/g)].map(m => [m[1], m[2]]));
  const checked = row => [...row.matchAll(/<input type="checkbox"([^>]*)>/g)].slice(0, 3)
    .map(match => /\schecked/.test(match[1]));
  assert.deepEqual(checked(rows.c1), [true, false, true], 'rendered inherited row is stale');
  assert.deepEqual(checked(rows.c2), [true, true, false], 'rendered override row changed');
  const [inherited, overridden] = state.guilds.value[0].channels;
  const guild = state.guilds.value[0];
  assert.equal(state.channelMention(inherited, guild), false, 'inherited mention toggle kept the pre-save default');
  assert.equal(state.channelBots(inherited, guild), true, 'inherited bots toggle kept the pre-save default');
  assert.equal(state.channelMention(overridden, guild), true, 'a channel override lost to the global default');
  assert.equal(state.channelBots(overridden, guild), false, 'a channel override lost to the global default');
}

// --- #879 Memory: the placeholder names the scope Odin reads ---------------
{
  const page = await load('memory');
  routes = { 'GET /api/memory': {} };
  const state = await quietly(() => page.setup());
  state.showAdd.value = true;
  const html = await render(page, state);
  assert.match(html, /placeholder="e\.g\. global, user_12345"/, 'memory scope hint is wrong');
  assert.doesNotMatch(html, /user:12345/, 'memory scope hint still suggests user:<id>');
}

// --- #856 Processes: a long command wraps inside its card ------------------
{
  const page = await load('processes');
  routes = {};
  const state = await quietly(() => page.setup());
  const command = 'curl https://example.test/' + 'a'.repeat(240);
  state.processes.value = [{ pid: 7, command, host: 'localhost', status: 'completed',
    exit_code: 0, uptime_seconds: 5, output_preview: [] }];
  const html = await render(page, state);
  const element = html.match(/<div class="([^"]*)" title="curl https:\/\/example\.test/);
  assert.ok(element, 'process command element not rendered');
  assert.match(element[1], /\bbreak-all\b/, 'a long command can push the card past the viewport');
}

console.log('audit-fixes-1221: audit fields, trace results, token default host, channel toggles, memory hint and process wrap pinned');
