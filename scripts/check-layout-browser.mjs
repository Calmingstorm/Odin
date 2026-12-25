// Production templates and styles, synthetic data only. The shell scrolls
// independently of the document; a card may also clip its own action row.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { chromium } from 'playwright-core';
import { createServer } from 'vite';

const key = 'sample_' + 'long_identifier_'.repeat(3);
const longToken = 'x'.repeat(200);
const longError = longToken + ' A sample line of text.'.repeat(220);
const user = '100000000000000001';
const channel = { id: 'example-channel', name: key, category: 'Demonstration', effective: { enabled: true } };
const loop = { id: 'example-loop', status: 'completed', goal: longToken, mode: 'notify',
  stop_condition: longToken, iteration_history: [longToken], iterations: [], context_history: [longToken] };
const agent = { id: 'example', label: 'Sample', status: 'running', goal: longToken, iteration_count: 1 };
const prose = 'A sample line of text. '.repeat(12);
// Discord no longer knows this user, so the pages show the bare ID.
const trace = { message_id: 'sample', user_id: '200000000000000002', channel_id: '200000000000000003', tools_used: ['run_command', 'search_knowledge'], user_content: longToken, final_response: longToken,
  iterations: [{ iteration: 0, tool_calls: [{ id: 'a', name: longToken, input: longToken }], tool_results: [{ tool_use_id: 'a', content: prose }] }] };
const fixtures = {
  '/api/config': { discord: {}, logging: { level: 'INFO', sample: longToken } },
  '/api/config/meta': { status: { persistence_error: longToken },
    fields: [{ path: 'logging.level', type: 'string', sensitivity: 'public', label: 'Log level', apply_mode: 'restart', pending_restart: true },
      { path: 'logging.sample', type: 'string', sensitivity: 'public', label: 'Sample text' }] },
  '/api/discord/guilds': [{ id: 'example-guild', name: key, member_count: 500, channels: [channel] }],
  '/api/discord/members': [{ id: user, display_name: key, username: 'sample' }],
  '/api/sessions': [{ channel_id: key, message_count: 123, last_user_id: user, has_summary: true }],
  '/api/auth/session': { channel_id: key },
  [`/api/sessions/${key}`]: { summary: longToken, messages: [{ role: 'user', content: longToken }] },
  '/api/knowledge': [{ source: key, chunks: 100, uploader: 'Example', preview: 'A sample line of text.\n\n'.repeat(6) }],
  '/api/knowledge/search': [{ source: longToken, content: 'Sample match', score: 0.9, chunk_index: 1 }],
  '/api/memory': { global: { keys: [key], count: 1 } },
  '/api/memory/global': { entries: { [key]: longToken } },
  '/api/learned': { entries: ['correction', 'preference', 'operational', 'other'].map(category =>
    ({ category, key: category + key, content: longToken, user_id: user })) },
  '/api/tools': [],
  '/api/tools/builtins': { global_enabled: true, tools: [{ name: 'sample_backend_tool', state: 'unavailable', description: longToken },
    ...['run_command', 'generate_image', 'spawn_agent'].map(name => ({ name, state: name === 'generate_image' ? 'disabled' : 'enabled', enabled: name !== 'generate_image', description: 'A sample description of this tool. '.repeat(4) }))] },
  '/api/skills': [{ name: key, status: 'loaded', description: longToken, execution_count: 1000, code: 'pass' },
    { name: 'sample', status: 'error', error: longToken }],
  '/api/mcp/status': { enabled: true, servers: [{ name: 'sample', transport: 'stdio', last_error: longToken, env_keys: ['SAMPLE_SETTING'] }] },
  '/api/resource-usage': { storage_total_mb: 888888.88,
    sessions: { active_count: 12, total_tokens: 88888888, total_messages: 88888, persist_dir: { total_mb: 8.88 },
      per_session: [{ channel_id: key, tokens: 88888888, messages: 88888, has_summary: true }] },
    knowledge: { available: true, chunk_count: 88888, db_file: { total_mb: 88.88 }, sources: [{ source: longToken, chunks: 88888, uploader: 'Example' }] },
    trajectories: {} },
  '/api/usage': { work: { settled_turns: 88888, accepted_generations: 888888, input_tokens: { total: 8888888888 },
    output_tokens: { total: 888888888 }, reasoning_tokens: 888888888, recorded_processing_ms: 888888888 },
    activity: [{ surface: 'scheduled', outcome: 'completed', count: 88888, duration_ms: 888888888 }],
    serving: [{ provider: 'openai_compatible', model: 'sample-model-with-a-long-name', effort: 'medium', generations: 88888, input_tokens: 8888888888,
      output_tokens: 888888888, reasoning_tokens: 888888888, reasoning_generations_reported: 88888, duration_ms: 888888888 },
      { provider: 'codex', model: 'gpt-6.2-sol', effort: 'medium', generations: 500, input_tokens: 12223345,
        output_tokens: 345121, reasoning_tokens: 80455, reasoning_generations_reported: 499, duration_ms: 3200418 }],
    tools: [{ tool_name: 'sample_backend_tool', executions: 88888, errors: 8888, error_rate_percent: 10.5, avg_duration_ms: 88888 }] },
  '/api/agents/model': { model: 'auto', auto_model_allowlist: ['compat:sample-model-with-a-long-name'] },
  '/api/llm/status': { codex: { enabled: true }, openai_compatible: { enabled: true, model: 'sample' },
    auxiliary: { enabled: false, unavailable_reason: longToken } },
  '/api/codex/status': { configured: true, accounts: [{ index: 0, label: 'Sample', is_current: true }] },
  '/api/host-access': { available_hosts: ['sample.invalid'], users: { [user]: { allowed_hosts: [] } } },
  '/api/tokens': { tokens: [{ user_id: user, source: 'dynamic', tier: 'user', label: 'Sample' }],
    invalid_entries: [{ index: 1, reason: longToken }] },
  '/api/processes': [{ pid: 123, status: 'running', command: longToken, output_preview: [longToken] }],
  '/api/agents': [agent],
  '/api/agents/example': agent,
  '/api/loops': [loop],
  '/api/loops/example-loop': loop,
  '/api/schedules': [{ id: 'sample', action: 'check', description: longToken, last_error: longToken, cron: '0 9 * * *', timezone: 'America/New_York' },
    { id: 'failing', action: 'check', description: 'Tell me when a disk is nearly full', cron: '0 9 * * *', timezone: 'America/New_York', consecutive_failures: 2, last_run: '2026-01-01T09:00:00Z', last_error: 'timed out' },
    { id: 'paused', action: 'reminder', description: 'Reminder', paused: true, one_time: true, run_at: '2026-01-01T09:00:00Z' },
    { id: 'event', action: 'digest', description: 'Check pull requests', trigger: { source: 'github' } },
    { id: 'once', action: 'reminder', description: 'Pay rent', one_time: true, run_at: '2026-01-01T09:00:00Z' },
    { id: 'split', action: 'check', description: 'Check disk space', cron: '*/15 8-11,13-17 * * 1-5', timezone: 'UTC', last_run: '2026-01-01T09:00:00Z' },
    { id: 'ranges', action: 'check', description: 'Check disk space', cron: '1-5,8-12,15-19,22-26 * * * *', timezone: 'UTC' },
    { id: 'daily', action: 'check', description: 'Check disk space', cron: '0 9 * * *', timezone: 'America/New_York', last_run: '2026-01-01T09:00:00Z' }],
  '/api/schedules/status': { available: true },
  '/api/schedules/sample/history': [],
  '/api/audit': [{ tool_name: 'sample', input: longToken, result_summary: prose, error: longToken }],
  '/api/audit/verify': { valid: false, first_bad_file: longToken },
  '/api/trajectories/search/query': { results: [trace, { ...trace, message_id: 'short', user_content: 'Date?', tools_used: ['run_command'], timestamp: '2026-01-01T09:00:00Z',
    total_duration_ms: 14456, total_input_tokens: 24100, total_output_tokens: 1652 }] },
  '/api/trajectories/message/sample': { entry: { ...trace, message_id: longToken } },
  '/api/health/components': { overall: 'degraded', components: [{ name: 'sample', status: 'degraded', detail: longToken },
    { name: 'ssh_hosts', status: 'ok', detail: 'Sample', metadata: { hosts: [{ alias: 'samplehost', ssh_user: 'samplehost', address: '192.0.2.100', os: 'linux' }] } },
    { name: 'sample_2', status: 'ok' }, { name: 'sample_3', status: 'ok' }] },
  '/api/governor/stats': { recent_blocks: [{ risk: 'sample', reason: 'Example', command: longToken }] },
  '/api/startup/diagnostics': { results: [{ name: 'Example', detail: longToken }] },
  '/api/computer': { available: false, state: 'unavailable', recovery: { status: 'example', reason: longToken } },
  '/api/personality': { preset: 'custom', custom_identity: longToken },
  '/api/update/check': { current: '1.0.0', error: longToken },
  '/api/logs/search': { entries: [{ type: 'web_action', method: 'GET', path: longToken }, { tool_name: 'sample', result_summary: prose }] },
  '/api/turn-state/capacity-breakers': { availability: 'not_enabled' },
  '/api/turn-state/turns': { availability: 'available', data: { counts: {},
    diagnostics: { outcome_unknown: { by_tool: [] } },
    turns: [{ source: 'web', channel_id: longToken, message_id: 'sample', status: 'SUSPENDED', operations: [] }] } },
};

const server = await createServer({
  configFile: false, root: process.cwd(), appType: 'custom',
  resolve: { alias: { vue: 'vue/dist/vue.esm-bundler.js' } },
  define: { __VUE_OPTIONS_API__: 'true', __VUE_PROD_DEVTOOLS__: 'false', __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: 'false' },
  server: { host: '127.0.0.1', port: 0, watch: null },
});
const html = `<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body><div class="app-shell"><aside class="hm-sidebar"></aside>
<main class="hm-main"><div class="page-viewport"><div class="section-panel" id="app"></div></div></main></div>
<script type="module">
  import '/ui/css/fonts.css';
  import '/ui/css/tailwind.css';
  import '/ui/css/style.css';
  import '/ui/css/foundation.css';
  import { createApp, h, KeepAlive, nextTick } from 'vue';
  import { api, ws } from '/ui/js/api.js';
  import { OdinIcon } from '/ui/js/icons.js';
  const responses = ${JSON.stringify(fixtures)};
  const params = new URL(location.href).searchParams;
  api.get = async url => {
    const path = url.split('?')[0];
    if (path === params.get('fail')) throw new Error('${longToken}');
    return responses[path] ?? {};
  };
  const subscriptions = new Map();
  ws.on = ws.subscribe = (channel, handler) => subscriptions.set(channel, handler);
  ws.off = ws.unsubscribe = channel => subscriptions.delete(channel);
  ws.onState = ws.onReconnected = () => () => {};
  const name = params.get('page');
  // Hold Setup on the synthetic URL screen. Never contact a provider.
  if (name === 'setup') api.postWithOptions = async path => {
    if (path === '/api/codex/device-code') return { verify_url: 'https://example.invalid/${longToken}', user_code: 'sample' };
    if (path === '/api/codex/device-poll') return new Promise(() => {});
    throw new Error('Unexpected setup request');
  };
  if (name === 'config') {
    api.put = async () => responses['/api/config'];
    api.post = async () => { throw new Error('${longError}'); };
  }
  const pages = import.meta.glob('/ui/js/pages/*.js');
  const { default: Page } = await pages['/ui/js/pages/' + name + '.js']();
  createApp({ render: () => h(KeepAlive, null, { default: () => h(Page) }) })
    .component('odin-icon', OdinIcon).directive('modal-focus', {}).mount('#app');
  await nextTick();
  if (name === 'logs') for (const entry of [{ tool_name: 'sample', result_summary: '${longToken}' },
    { tool_name: 'memory_manage', tool_input: { action: 'save', scope: 'personal', key: 'reports', value: '${prose}' }, result_summary: 'Saved the note.' },
    { tool_name: 'run_command', tool_input: { command: 'systemctl is-active sample' }, agent_id: 'example', agent_label: 'service-check', status: 'succeeded', execution_time_ms: 133, result_summary: 'active' }]) {
    subscriptions.get('logs')({ type: 'log', line: JSON.stringify(entry) });
  }
  if (name === 'execution') subscriptions.get('events')({ type: 'tool_start', action: 'sample',
    agent_id: 'example', agent_label: '${longToken}', tool_input: { command: '${longToken}' } });
</script></body></html>`;
server.middlewares.use(async (request, response, next) => {
  if (!request.url.startsWith('/__layout.html?')) return next();
  response.setHeader('Content-Type', 'text/html');
  response.end(await server.transformIndexHtml(request.url, html));
});

// Require actual content, not a loading skeleton or an empty error page.
// Actions only open local disclosures or look up synthetic records.
const lookup = (placeholder, query = 'sample') => async page => {
  const input = page.getByPlaceholder(placeholder, { exact: true });
  await input.fill(query);
  await input.press('Enter');
};
const iteration = 'div[role="button"].cursor-pointer';
const searchLogs = async page => {
  await page.getByText('Search History', { exact: true }).click();
  await page.getByText('Search', { exact: true }).click();
};
const click = (...selectors) => async page => {
  for (const selector of selectors) await page.locator(selector).first().click();
};
const editConfig = async page => {
  await page.locator('#cfgc-field-logging-sample-input').fill(longToken + 'y');
  await page.locator('button:visible:text-matches("^Review( |$)(?!settings)")').first().click();
};
const failRestart = async page => {
  await editConfig(page);
  await page.locator('.cfgc-review-footer .btn-primary').click();
  await page.locator('.cfgc-restart-dialog .btn-primary').click();
};
const readError = (name, path) => [name, '.error-state', null, '.error-state p', path];
const cases = [
  // Page, ready selector, optional action, long-token container, GET to fail.
  ['discord-config', '.hm-table tbody tr', 'button:text-is("Show channels")', '.discord-gateway-card [role=alert]', '/api/discord/connection'],
  ['sessions', '.sess-summary-banner', page => page.locator('.session-card [role=button]').first().press('Enter'), '.sess-summary-banner'],
  ['chat', '.chat-bubble-text', null, '.chat-bubble-text'],
  ['resources', 'button:text-is("Storage")'],
  ['tools', '.tl-state-unavailable', '.tl-tool-card:has(.tl-state-unavailable)', '.tl-tool-detail-desc'],
  ['tools', '.hm-table td .tl-tool-switch .toggle-switch', click('[aria-label="Table view"]', 'tr:has-text("sample_backend_tool")'), 'td[colspan]'],
  ['resources', 'td:has-text("88,888")', null],
  ['resources', 'td:has-text("88,888")', click('button:text-is("Knowledge")'), 'td'],
  ['sessions', '.modal-content', click('.session-card .btn-danger')],
  ['knowledge', '.modal-content', click('.kb-tree-actions .btn-danger')],
  ['memory', '.modal-content', click('.mem-tree-header', '.mem-tree-entry .btn-danger')],
  ['skills', '.modal-content', click('.sk-action-delete')],
  ['api-tokens', '.modal-content', click('td button:text-is("Edit")')],
  ['config', '.cfgc-review-tray', editConfig, '.cfgc-review-values span'],
  ['config', '.cfgc-restart-dialog:has-text("1 setting still uses its startup value") [role=alert]', failRestart, '.cfgc-restart-dialog [role=alert]'],
  ['knowledge', '.kb-tree-actions', lookup('Search knowledge base...', longToken), '.kb-search-result .badge'],
  ['memory', '.mem-tree-entry', '.mem-tree-header', '.mem-tree-value'],
  ['skills', '.sk-card-runs', null, '.sk-card-desc'],
  ['learned', '[aria-label="Edit entry"]', null, '.hm-card p'],
  ['usage', 'tr:has-text("known (partial)") td:text-is("53.3 min")'],
  ['execution', 'details[open]', 'summary', 'span:text-matches("^agent ")'],
  ['agents', '.ag-detail-text', '.ag-card-body', '.ag-card-goal'],
  ['processes', '.toggle-switch', null, '.hm-card div[title]'],
  ['logs', '.logs-timeline-label', null, '.output-inline-summary'],
  ['logs', '.log-line', searchLogs, '.log-line .logs-tool-badge'],
  ['logs', '.text-red-300', searchLogs, '.text-red-300', '/api/logs/search'],
  ['traces', 'pre:has-text("A sample line")', click('tbody tr[role="button"]', iteration), iteration],
  ['traces', 'td[colspan] button:text-is("Close")', click('tbody tr:has-text("Date?")')],
  ['traces', 'button:text-is("Back to list")', lookup('Look up by message ID...'), iteration],
  ['loops', '.loop-context-details summary', '.loop-card-main', '.loop-card-goal'],
  ['schedules', '.sched-detail-grid', '.row-expander', 'td[colspan] .text-red-300'],
  ['audit', 'td .hm-card pre', async page => {
    await page.locator('tbody tr[role=button]').click();
    await page.getByText('Verify integrity', { exact: true }).click();
  }, '.hm-card.border-red-900'],
  ['health', '.health-card', null, '.health-card-detail'],
  ['internals', '.hm-card code', null, '.hm-card code'],
  ['computer', '#computer-recovery-title', '.computer-advanced > summary', '[aria-labelledby="computer-recovery-title"] p'],
  ['turn-state', '.ts-turn-row', null, '.ts-turn-head'],
  ['personality', '#personality-preset', null, '.hm-card p.whitespace-pre-wrap'],
  ['update', '.hm-card .text-red-400', null, '.hm-card .text-red-400'],
  ['setup', '.login-panel a', 'button:text-is("Start device sign-in")', '.login-panel a'],
  ['config', 'input[type="password"]', null, '.cfgc-health-alert'],
  ['host-access', '.host-access-table button:text-is("Remove")'],
  ['api-tokens', 'td button:text-is("Edit")', null, '.hm-card[role=alert] li'],
  ['mcp-servers', '.mcp-configured-secrets button', '[title="Edit server"]', '.mcp-server-message p'],
  ['mcp-servers', '.mcp-tool-error', '.mcp-tools-toggle', '.mcp-tool-error', '/api/mcp/servers/sample/tools'],
  ['llm-config', '.modal-content button:text-is("Down")', 'button:text-is("Configure agent allowlist")', '.llm-aux-problem'],
  ['hosts', '.hm-card.text-red-400', null, '.hm-card.text-red-400', '/api/hosts'],
  ['dashboard', '.dash-agent-goal', null, '.dash-error-msg'],
  ['personality', '#personality-preset', null, 'span.text-red-400', '/api/personality'],
  readError('schedules', '/api/schedules'),
  readError('dashboard', '/api/status'),
  readError('resources', '/api/resource-usage'),
  readError('usage', '/api/usage'),
  readError('host-access', '/api/host-access'),
  readError('memory', '/api/memory'),
];
// Window widths from phone to wide desktop. Above 900px the menu stands beside the page and takes 252px of it.
const wide = (process.env.LAYOUT_WIDTHS || '320,360,390,540,600,640,641,768,900,912,944,960,1000,1024,1100,1280,1440,1536,1733,1920').split(',').map(Number);
// Text and controls stay inside their own frame: the card, badge, button or cell around them.
// Something that scrolls, or that shortens a line with an ellipsis, owns what is inside it.
const outsideFrame = () => {
  const app = document.querySelector('#app');
  const found = new Set();
  const painted = color => color !== 'transparent' && !/, 0\)$/.test(color);
  const framed = css => (parseFloat(css.borderRightWidth) > 0 && painted(css.borderRightColor))
    || (parseFloat(css.borderTopLeftRadius) > 0 && painted(css.backgroundColor));
  const label = el => (typeof el.className === 'string' && el.className.trim().split(/\s+/).slice(0, 2).join('.')) || el.tagName.toLowerCase();
  const inspect = (rects, start, what) => {
    for (let box = start; box && box !== app; box = box.parentElement) {
      const css = getComputedStyle(box);
      if (/absolute|fixed/.test(css.position) || /auto|scroll/.test(css.overflowX)) return;
      if (css.display === 'inline' && !framed(css)) continue;
      const frame = box.getBoundingClientRect();
      const sideways = rects.some(r => r.right > frame.right + 1 || r.left < frame.left - 1);
      if (css.overflowX !== 'visible') {
        if (sideways && css.textOverflow !== 'ellipsis' && css.webkitLineClamp === 'none') found.add(`${what} cut off by ${label(box)}`);
        return;
      }
      if (!framed(css)) continue;
      if (sideways) found.add(`${what} runs out of ${label(box)}`);
      else if (rects.some(r => r.bottom > frame.bottom + 4 || r.top < frame.top - 4)) found.add(`${what} runs over the edge of ${label(box)}`);
      return;
    }
  };
  const shown = el => el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }) && el.getBoundingClientRect().width > 1.5;
  const walker = document.createTreeWalker(app, NodeFilter.SHOW_TEXT);
  const range = document.createRange();
  while (walker.nextNode()) {
    const el = walker.currentNode.parentElement;
    if (!walker.currentNode.data.trim() || /^(OPTION|SCRIPT|STYLE)$/.test(el.tagName) || !shown(el)) continue;
    range.selectNodeContents(walker.currentNode);
    const lines = [...range.getClientRects()];
    inspect(lines, el, `"${walker.currentNode.data.trim().slice(0, 40)}"`);
    let clip = el;
    while (clip !== app && getComputedStyle(clip).overflowY === 'visible') clip = clip.parentElement;
    const { overflowY, webkitLineClamp } = getComputedStyle(clip);
    const edge = clip.getBoundingClientRect().bottom;
    // A fade over the last line says that there is more. Without one the cut looks broken.
    const fades = getComputedStyle(clip, '::after').backgroundImage.includes('gradient');
    if (/hidden|clip/.test(overflowY) && webkitLineClamp === 'none' && !fades
      && lines.some(line => Math.min(edge - line.top, line.bottom - edge) > line.height / 4)) found.add(`a line of text is cut through in ${label(clip)}`);
    // Long identifiers may break anywhere. A number or an ordinary word may not.
    for (const word of walker.currentNode.data.matchAll(/(?<![^\s"'(])[\w.,:%~$@]{2,20}(?![^\s"')])/g)) {
      range.setStart(walker.currentNode, word.index);
      range.setEnd(walker.currentNode, word.index + word[0].length);
      const parts = [...range.getClientRects()].filter(part => part.width > 0.5);
      if (parts.some(part => part.top > parts[0].top + 4)) found.add(`"${word[0]}" is broken in the middle in ${label(el)}`);
    }
  }
  for (const el of app.querySelectorAll('*')) {
    if (!shown(el) || /absolute|fixed|sticky/.test(getComputedStyle(el).position)) continue;
    if (/^(BUTTON|INPUT|SELECT|TEXTAREA|IMG|TABLE)$/.test(el.tagName) || framed(getComputedStyle(el))) {
      inspect([el.getBoundingClientRect()], el.parentElement, `${label(el)} "${(el.innerText || el.placeholder || '').trim().slice(0, 30)}"`);
    }
  }
  // Two values side by side in a table must not read as one.
  for (const row of app.querySelectorAll('tr')) {
    if (!shown(row)) continue;
    const cells = [...row.cells].map(cell => {
      const texts = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
      const edges = [];
      while (texts.nextNode()) {
        if (!texts.currentNode.data.trim() || !shown(texts.currentNode.parentElement)) continue;
        range.selectNodeContents(texts.currentNode);
        edges.push(range.getBoundingClientRect());
      }
      const { overflowX, paddingRight } = getComputedStyle(cell);
      const end = overflowX === 'visible' ? Infinity : cell.getBoundingClientRect().right - parseFloat(paddingRight);
      return { text: cell.innerText.trim().slice(0, 20), left: Math.min(...edges.map(e => e.left)), right: Math.min(end, Math.max(...edges.map(e => e.right))) };
    }).filter(cell => cell.text);
    cells.slice(1).forEach((cell, i) => {
      if (cell.left - cells[i].right < 8) found.add(`"${cells[i].text}" and "${cell.text}" run together`);
    });
  }
  // What a log line says after its arguments is the result: at least its beginning has to be in view.
  for (const args of app.querySelectorAll('[data-log-arguments]')) {
    const line = args.closest('.output-inline-summary');
    const { right, bottom } = line.getBoundingClientRect();
    range.selectNodeContents(line.lastChild);
    const start = [...range.getClientRects()].find(box => box.width > 0);
    if (start && (start.top > bottom - 4 || Math.min(start.right, right) - start.left < Math.min(start.width, 40))) found.add('the arguments of a log line push its result out of view');
  }
  // The narrower tables (Schedules and Tools) keep their controls even on phones.
  const page = new URLSearchParams(location.search).get('page');
  const roomy = innerWidth >= 1024 || (innerWidth >= 600 && innerWidth <= 900);
  const checkEnds = () => {
    if (roomy || page === 'schedules' || page === 'tools') {
      for (const control of app.querySelectorAll('.table-responsive td :is(.btn, .tl-tool-switch .toggle-switch)')) {
        if (!shown(control)) continue;
        const edge = control.closest('.table-responsive').getBoundingClientRect().right;
        if (control.getBoundingClientRect().right > edge + 1) found.add(`"${control.innerText.trim() || 'switch'}" is out of view in its table`);
      }
    }
    // Check the last number (including its unit), even when a text column follows it.
    // Allow scrolling below the room needed by these fixtures. The single partial
    // row fits at 540px viewport width, before the row with billion-token totals.
    for (const table of app.querySelectorAll('.metrics-table')) {
      const frame = table.closest('.table-responsive');
      const rows = [...table.tBodies[0].rows].filter(shown);
      if (page === 'resources' && frame.clientWidth < 540) continue;
      if (table.closest('[aria-labelledby="usage-serve-heading"]')) {
        const partialOnly = rows.length === 1 && rows[0].innerText.includes('known (partial)');
        if (frame.clientWidth < (partialOnly ? 480 : 540)) continue;
      }
      if (table.closest('[aria-labelledby="usage-tools-heading"]') && frame.clientWidth < 300) continue;
      for (const row of rows) {
        const cell = [...row.cells].findLast(td => td.matches('.text-right') && /^\p{Number}/u.test(td.innerText.trim()));
        if (!cell) continue;
        range.selectNodeContents(cell);
        const lines = [...range.getClientRects()];
        if (lines.some(rect => rect.top > lines[0].top + 4)) found.add(`"${cell.innerText.trim()}" is split across lines`);
        if (range.getBoundingClientRect().right > frame.getBoundingClientRect().right + 1) found.add(`"${cell.innerText.trim()}" is out of view in its ${frame.clientWidth}px table`);
      }
    }
  };
  checkEnds();
  // A list of one gives its columns other widths than a long list: every row, with the details below it, is measured alone too.
  for (const { rows } of app.querySelectorAll('.table-responsive tbody')) {
    const entries = [];
    for (const row of rows) (row.cells.length > 1 || !entries.length ? entries[entries.push([]) - 1] : entries.at(-1)).push(row);
    if (entries.length < 2) continue;
    for (const entry of entries) {
      for (const row of rows) row.hidden = !entry.includes(row);
      checkEnds();
    }
    for (const row of rows) row.hidden = false;
  }
  const ruler = document.createElement('canvas').getContext('2d');
  for (const input of app.querySelectorAll('input[placeholder]')) {
    const css = getComputedStyle(input);
    if (input.value || !shown(input) || (innerWidth < 1100 && css.textOverflow === 'ellipsis')) continue;
    ruler.font = `${css.fontWeight} ${css.fontSize} ${css.fontFamily}`;
    const room = [css.paddingLeft, css.paddingRight, css.borderLeftWidth, css.borderRightWidth].reduce((left, side) => left - parseFloat(side), input.getBoundingClientRect().width);
    if (ruler.measureText(input.placeholder).width > room + 1) found.add(`the hint "${input.placeholder}" is cut off`);
  }
  for (const button of app.querySelectorAll('button.btn')) {
    if (!shown(button)) continue;
    range.selectNodeContents(button);
    const box = button.getBoundingClientRect(), label = range.getBoundingClientRect();
    if (label.width && Math.abs((label.left - box.left) - (box.right - label.right)) > 6) found.add(`"${button.innerText.trim()}" sits off-centre in its button`);
  }
  for (const icon of app.querySelectorAll('.odin-icon')) {
    const text = [...icon.parentElement.childNodes].find(node => node.nodeType === 3 && node.data.trim());
    if (!text || !shown(icon) || getComputedStyle(icon.parentElement).flexDirection === 'column') continue;
    range.selectNodeContents(text);
    if (icon.getBoundingClientRect().bottom <= range.getBoundingClientRect().top + 2) found.add(`the icon stands above its label "${text.data.trim()}" in ${label(icon.parentElement)}`);
  }
  for (const badge of app.querySelectorAll('.badge, .tl-state-badge')) {
    const box = badge.getBoundingClientRect(), before = badge.previousElementSibling?.getBoundingClientRect();
    if (before?.width && box.width && before.top < box.bottom && before.bottom > box.top && Math.abs(box.left - before.right) < 3) found.add(`the badge "${badge.innerText.trim()}" touches what stands before it`);
  }
  if ([...app.querySelectorAll('.toggle-switch input')].some(input => getComputedStyle(input).opacity !== '0')) found.add('the native checkbox shows through a switch');
  const main = document.querySelector('.hm-main');
  if (main.scrollWidth > main.clientWidth + 1 || document.scrollingElement.scrollWidth > innerWidth) found.add('the page scrolls sideways');
  return [...found];
};
// At real laptop and phone window sizes every page keeps a usable, reachable working area.
const windows = [[1366, 768], [1440, 900], [1920, 950], [390, 844]];
const outOfReach = () => {
  const found = new Set();
  for (const el of document.querySelectorAll('.hm-main, .hm-main *')) {
    const css = getComputedStyle(el);
    const box = el.getBoundingClientRect();
    const hidden = el.scrollHeight - el.clientHeight;
    if (hidden < 12 || box.width < 60 || css.display === 'none' || !el.innerText?.trim()) continue;
    const name = (typeof el.className === 'string' && el.className.trim().split(/\s+/)[0]) || el.tagName;
    if (/hidden|clip/.test(css.overflowY) && css.webkitLineClamp === 'none' && box.height > innerHeight / 2) found.add(`${hidden}px of ${name} can't be scrolled to`);
    if (/auto|scroll/.test(css.overflowY) && box.width > innerWidth / 2 && el.clientHeight < 240 && hidden > 240) found.add(`${name} is left with ${el.clientHeight}px for ${el.scrollHeight}px`);
  }
  // A dialog stands over the page: scrolling the page doesn't bring its buttons back.
  for (const button of document.querySelectorAll('[role=dialog] button')) {
    const { top, bottom, width } = button.getBoundingClientRect();
    if (!width || (top >= 0 && bottom <= innerHeight)) continue;
    let scroller = button.parentElement;
    while (scroller && !(scroller.scrollHeight > scroller.clientHeight + 1 && /auto|scroll/.test(getComputedStyle(scroller).overflowY))) scroller = scroller.parentElement;
    if (!scroller?.closest('[role=dialog], .modal-overlay, .cfgc-review-overlay')) found.add(`"${button.innerText.trim()}" can't be reached in its dialog`);
  }
  return [...found];
};
// When a page loads or its window changes, sizes may still move for a few frames. Measuring starts once they rest.
const settle = page => page.evaluate(async () => {
  const frame = () => new Promise(requestAnimationFrame);
  await frame();
  await frame();
  while (document.getAnimations().some(move => move.playState === 'running' && move.effect.getComputedTiming().endTime < 1000)) await frame();
});
const failures = [];
let browser;
try {
  await server.listen();
  const origin = `http://127.0.0.1:${server.httpServer.address().port}`;
  const executablePath = [process.env.CHROME_PATH, '/usr/bin/google-chrome', '/usr/bin/chromium',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'].find(path => path && fs.existsSync(path));
  browser = await chromium.launch({ executablePath, headless: true, args: ['--no-sandbox'] });
  const openPage = async () => {
    const page = await browser.newPage({ viewport: { width: 360, height: 800 }, reducedMotion: 'reduce' });
    page.setDefaultTimeout(10000);
    page.on('pageerror', error => { console.error(error); failures.push(error.message); });
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      return route.request().method() === 'GET' && url.origin === origin && !url.pathname.startsWith('/api/')
        ? route.continue() : route.abort();
    });
    return page;
  };
  const visit = async (page, [name, ready, open, scope, fail]) => {
    await page.goto(`${origin}/__layout.html?page=${name}&fail=${fail || ''}`);
    if (typeof open === 'function') await open(page);
    else if (open) await page.locator(open).first().click();
    await page.locator(ready).first().waitFor();
    if (scope) await page.locator(scope).filter({ hasText: longToken }).first().waitFor();
    await settle(page);
    const problems = await page.evaluate(async token => {
      await document.fonts.ready;
      const errors = [];
      const checkWidth = el => {
        if (el.scrollWidth > el.clientWidth + 1) errors.push(`${el.className || el.tagName}: ${el.scrollWidth} > ${el.clientWidth}`);
      };
      if (document.scrollingElement.scrollWidth > innerWidth) errors.push('document overflow');
      // Exclude deliberately scrollable tables, logs and code. Check card
      // boundaries as well as the actual page scroller, even if clipped.
      document.querySelectorAll('.hm-main, .hm-card:not(.table-responsive), .ag-card, .sk-card, .kb-tree-node, '
        + '.mem-tree-node, .tl-tool-card, .modal-content, .logs-timeline-label, .login-panel, .mcp-server-card').forEach(checkWidth);
      // A block can fit while its text paints outside it, even under a
      // clipped preview. Measure the actual lines, not just the block.
      const walker = document.createTreeWalker(document.querySelector('#app'), NodeFilter.SHOW_TEXT);
      const range = document.createRange();
      while (walker.nextNode()) {
        const node = walker.currentNode;
        if (!node.data.includes(token)) continue;
        const el = node.parentElement;
        if (el.closest('.table-responsive, .output-body, [aria-label="Log output"], .log-line')) continue;
        range.selectNodeContents(node);
        const lines = [...range.getClientRects()];
        for (let box = el; box && box !== document.body; box = box.parentElement) {
          if (getComputedStyle(box).display === 'inline') continue;
          const { left, right } = box.getBoundingClientRect();
          if (lines.some(line => line.left < left - 1 || line.right > right + 1)) {
            errors.push(`text outside ${box.className || box.tagName}`);
            break;
          }
        }
      }
      for (const el of document.querySelectorAll('.toggle-switch, .loop-context-details summary, .hm-table td button, .mcp-configured-secrets button, .config-center-page input[type=password], div[role=button].cursor-pointer')) {
        const { width, height } = el.getBoundingClientRect();
        if (width && (height < 24 || width < 24)) errors.push(`${el.tagName} target ${width} x ${height}`);
      }
      return errors;
    }, longToken);
    if (name === 'discord-config') {
      assert.equal(await page.locator('.hm-card:has(.hm-table) .toggle-switch').count(), 12);
    }
    if (name === 'llm-config') {
      const width = await page.locator('.modal-content .break-all').filter({ hasText: 'compat:sample-model' }).first().evaluate(el => el.clientWidth);
      if (width < 150) problems.push(`model name squeezed into ${width}px`);
    }
    if (problems.length) failures.push(`${name} (${fail || ready}): ${problems.join(', ')}`);
    const seen = new Map();
    // Exercise the first pixel with a sidebar on the affected tables as well.
    const widths = ['schedules', 'tools', 'usage', 'resources'].includes(name) && !fail && !process.env.LAYOUT_WIDTHS
      ? [...wide, 901] : wide;
    for (const width of widths) {
      await page.setViewportSize({ width, height: 900 });
      await settle(page);
      for (const problem of await page.evaluate(outsideFrame)) seen.set(problem, [...(seen.get(problem) || []), width]);
    }
    for (const [problem, widths] of seen) failures.push(`${name} (${fail || ready}) at ${widths.join(', ')}: ${problem}`);
    for (const [width, height] of windows) {
      await page.setViewportSize({ width, height });
      await settle(page);
      for (const problem of await page.evaluate(outOfReach)) failures.push(`${name} (${fail || ready}) at ${width}x${height}: ${problem}`);
    }
    await page.setViewportSize({ width: 360, height: 800 });
  };
  const queue = [...cases];
  await Promise.all([1, 2, 3].map(async () => {
    const page = await openPage();
    while (queue.length) {
      const state = queue.shift();
      try {
        await visit(page, state);
      } catch (error) {
        failures.push(`${state[0]} (${state[4] || state[1]}) wasn't reached: ${error.message.slice(0, 200)}`);
      }
    }
  }));
  assert.equal(failures.length, 0, failures.join('\n'));
  console.log(`layout-browser: ${cases.length} states across ${new Set(cases.map(([name]) => name)).size} views fit from ${Math.min(...wide)} to ${Math.max(...wide)}px`);
} finally {
  await browser?.close();
  await server.close();
}
