// What the console says, not where it stands: nothing that is already loaded
// loses its end without a sign, every row says what it is about, and counts
// read as people write them. Real page setups and templates, synthetic data.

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
globalThis.document = { createElement() { return {}; }, querySelectorAll() { return []; }, addEventListener() {}, removeEventListener() {} };
globalThis.location = { protocol: 'http:', host: 'localhost', hash: '#dashboard' };
globalThis.window = {
  matchMedia() { return { matches: false }; },
  setInterval() { return 0; }, clearInterval() {}, setTimeout, clearTimeout,
  location: globalThis.location, addEventListener() {}, removeEventListener() {},
};
globalThis.fetch = async () => new Response('[]', { status: 200, headers: { 'Content-Type': 'application/json' } });

// Pages register their lifecycle hooks outside a mounted component here.
const warn = console.warn;
async function quietly(run) {
  console.warn = () => {};
  try { return await run(); } finally { console.warn = warn; }
}
async function open(name) {
  const { default: page } = await quietly(() => import(`../ui/js/pages/${name}.js`));
  const state = await quietly(() => page.setup());
  return { state, render: () => quietly(() => renderToString(createSSRApp({ ...page, setup: () => state }))) };
}

const { auditLabel, counted, formatTs, pieces, truncate } = await import('../ui/js/utils.js');
const end = 'the very last words';
const long = `${'A sample line of text. '.repeat(400)}${end}`;

// --- Previews end after a whole word, and without a stray full stop or comma
assert.equal(truncate('Get pixels from the configured desktop. Then more follows', 40), 'Get pixels from the configured desktop…');
assert.equal(truncate('one two three four', 9), 'one two…');
assert.equal(truncate('one two', 9), 'one two', 'a text that fits stays as it is');
assert.equal(truncate('x'.repeat(30), 10), `${'x'.repeat(10)}…`, 'one long word is still cut');
assert.equal(truncate(null), '');

// --- A narrow column breaks a timestamp between date and time only
{
  const date = new Date('2026-06-09T14:14:55Z');
  const options = { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' };
  const visible = text => text.replace(/\u200b/g, '').replace(/\s/g, ' ');
  const text = formatTs(date);
  assert.equal(visible(text), visible(date.toLocaleString(undefined, options)));
  const halves = text.split(/[ \u200b]/);
  assert.equal(halves.length, 2, 'one break between the date and the time');
  const parts = new Intl.DateTimeFormat(undefined, options).formatToParts(date);
  const fields = parts.filter(p => p.type !== 'literal');
  const isTime = p => ['hour', 'minute', 'second', 'dayPeriod'].includes(p.type);
  const split = halves[0].length;
  let offset = 0;
  for (const part of parts) {
    if (part.type !== 'literal') {
      assert.ok(isTime(part) === isTime(fields[0]) ? offset + part.value.length <= split : offset >= split,
        `${part.type} on the wrong side of the timestamp break`);
    }
    offset += part.value.length;
  }
}
assert.equal(formatTs(''), '—');

// --- One entry, two entries
const one = (1).toLocaleString();
assert.equal(counted(1, 'entry', 'entries'), `${one} entry`);
assert.equal(counted(1204, 'entry', 'entries'), `${(1204).toLocaleString()} entries`);
assert.equal(counted(undefined, 'file'), `${(0).toLocaleString()} files`);

// --- A row without a tool still says what it is about
assert.equal(auditLabel({ tool_name: 'run_command' }), 'run_command');
assert.equal(auditLabel({ type: 'web_action', method: 'PUT', path: '/api/config' }), 'PUT /api/config');
assert.equal(auditLabel({ type: 'agent_result' }), 'agent result');
assert.equal(auditLabel({ type: 'web_action', method: 'POST', path: '/api/hosts/candidates/sample-code/test' }), 'POST /api/hosts/candidates/…/test', 'the code of a new host stays out');

// --- In a narrow column words stay whole, names and paths break after "_" and "/", only a very long word breaks anywhere, and nothing is lost
assert.deepEqual(pieces('run_command'), ['run_', 'command']);
assert.deepEqual(pieces('Pay rent'), ['Pay', ' ', 'rent']);
assert.deepEqual(pieces('America/New_York'), ['America/', 'New_', 'York']);
assert.deepEqual(pieces('x'.repeat(24)), ['x'.repeat(8), 'x'.repeat(8), 'x'.repeat(8)]);
for (const text of ['browser', '__sample__tool_', 'mcp_server_do-it', '/srv//sample/', ' two\nlines ', `${'x'.repeat(19)}${'\u{1F600}'.repeat(9)}`]) assert.equal(pieces(text).join(''), text);
assert.deepEqual(pieces(null), []);

// --- An opened detail shows all of it
{
  const { state, render } = await open('sessions');
  state.loading.value = false;
  state.sessions.value = [{ channel_id: 'sample', message_count: 1, last_active: 1, created_at: 1 }];
  state.expandedId.value = 'sample';
  state.detail.value = { messages: [{ role: 'user', content: long, timestamp: 1 }] };
  for (const view of ['threaded', 'flat']) {
    state.threadView.value = view;
    assert.ok((await render()).includes(end), `sessions, ${view}: the end of a long message is missing`);
  }
}
{
  const { state, render } = await open('audit');
  state.loading.value = false;
  state.entries.value = [{ tool_name: 'sample', result_summary: long }, { type: 'web_action', method: 'GET', path: '/api/status' }];
  state.expandedIdx.value = 0;
  const html = await render();
  assert.ok(html.includes(end), 'audit: the end of a long result is missing');
  assert.match(html, /GET \/api\/status/);
  assert.ok(html.includes(`Showing ${(2).toLocaleString()} entries`));
}
{
  const { state, render } = await open('traces');
  state.singleTrace.value = { message_id: 'sample', tools_used: [], final_response: long,
    iterations: [{ tool_calls: [{ id: 'a', name: 'sample', input: {} }], tool_results: [{ tool_use_id: 'a', content: long }] }] };
  state.toggleIteration('single', 0);
  assert.equal((await render()).split(end).length - 1, 2, 'traces: the end of the result or of the reply is missing');
}
{
  const { state, render } = await open('skills');
  state.loading.value = false;
  state.skills.value = [{ name: 'sample', status: 'loaded', execution_count: 1, code: 'pass' }];
  state.testResults.value = { sample: { result: long } };
  const html = await render();
  assert.ok(html.includes(end), 'skills: the end of a test result is missing');
  assert.ok(html.includes(`${one} run</`) && html.includes(`${one} line</`), 'skills: one is written as many');
}

// --- Dashboard: every row has a name, and a shortened text keeps the whole in its tooltip
{
  const { state, render } = await open('dashboard');
  state.loading.value = false;
  state.status.value = { ...state.status.value, status: 'online', guilds: [], skill_count: 1 };
  state.activity.value = [{ type: 'web_action', method: 'POST', path: '/api/auth/login', timestamp: '2026-01-01T00:00:00Z' }];
  state.errors.value = [{ tool_name: 'sample', error: long, timestamp: '2026-01-01T00:00:00Z' }];
  const html = await render();
  assert.match(html, /dash-activity-tool">POST \/api\/auth\/login</, 'dashboard: a web action has no name');
  assert.ok(html.match(/dash-error-msg" title="[^"]*"/)?.[0].includes(end), 'dashboard: the whole error is not in its tooltip');
  assert.ok(html.includes(`${one} skill<`));
}

// --- Tools stand in the group whose title fits them
{
  const { state } = await open('tools');
  const groups = { computer_act: 'System & Commands', manage_list: 'Memory & State', audio_library: 'AI & Generation',
    generate_audio: 'AI & Generation', email_send: 'Integrations', validate_action: 'Other Tools' };
  state.tools.value = Object.keys(groups).map(name => ({ name, description: '' }));
  const found = Object.fromEntries(state.groupedTools.value.flatMap(group => group.tools.map(tool => [tool.name, group.label])));
  assert.deepEqual(found, groups);
}

console.log('webui-text: whole details, named rows, plain counts and tool groups');
