// Production templates and styles, synthetic data only. The shell scrolls
// independently of the document; a card may also clip its own action row.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { chromium } from 'playwright-core';
import { createServer } from 'vite';

const key = 'sample_' + 'long_identifier_'.repeat(3);
const longToken = 'x'.repeat(200);
const user = '100000000000000001';
const channel = { id: 'example-channel', name: key, category: 'Demonstration', effective: { enabled: true } };
const loop = { id: 'example-loop', status: 'completed', goal: longToken, mode: 'notify',
  stop_condition: longToken, iteration_history: [longToken], iterations: [], context_history: [longToken] };
const agent = { id: 'example', label: 'Sample', status: 'running', goal: longToken, iteration_count: 1 };
const trace = { message_id: 'sample', user_content: longToken, final_response: longToken,
  iterations: [{ iteration: 0, tool_calls: [{ name: longToken, input: longToken }] }] };
const fixtures = {
  '/api/config': { discord: {}, logging: { level: 'INFO' } },
  '/api/config/meta': { status: { persistence_error: longToken },
    fields: [{ path: 'logging.level', type: 'string', sensitivity: 'public', label: 'Log level' }] },
  '/api/discord/guilds': [{ id: 'example-guild', name: key, member_count: 500, channels: [channel] }],
  '/api/discord/members': [{ id: user, display_name: key, username: 'sample' }],
  '/api/sessions': [{ channel_id: key, message_count: 123, last_user_id: user, has_summary: true }],
  '/api/auth/session': { channel_id: key },
  [`/api/sessions/${key}`]: { summary: longToken, messages: [{ role: 'user', content: longToken }] },
  '/api/knowledge': [{ source: key, chunks: 100, uploader: 'Example' }],
  '/api/knowledge/search': [{ source: longToken, content: 'Sample match', score: 0.9, chunk_index: 1 }],
  '/api/memory': { global: { keys: [key], count: 1 } },
  '/api/memory/global': { entries: { [key]: longToken } },
  '/api/learned': { entries: ['correction', 'preference', 'operational', 'other'].map(category =>
    ({ category, key: category + key, content: longToken, user_id: user })) },
  '/api/tools': [],
  '/api/tools/builtins': { global_enabled: true, tools: [{ name: 'sample_backend_tool', state: 'unavailable', description: longToken }] },
  '/api/skills': [{ name: key, status: 'loaded', description: longToken, execution_count: 1000, code: 'pass' },
    { name: 'sample', status: 'error', error: longToken }],
  '/api/mcp/status': { enabled: true, servers: [{ name: 'sample', transport: 'stdio', last_error: longToken, env_keys: ['SAMPLE_SETTING'] }] },
  '/api/resource-usage': { sessions: { active_count: 12, per_session: [], persist_dir: {} }, knowledge: {}, trajectories: {} },
  '/api/usage': { work: { settled_turns: 100, input_tokens: { total: 888888888 } } },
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
  '/api/schedules': [{ id: 'sample', action: 'check', description: longToken, last_error: longToken, cron: '0 9 * * *', timezone: 'America/Argentina/Buenos_Aires' }],
  '/api/schedules/status': { available: true },
  '/api/schedules/sample/history': [],
  '/api/audit': [{ tool_name: 'sample', input: longToken, error: longToken }],
  '/api/audit/verify': { valid: false, first_bad_file: longToken },
  '/api/trajectories/search/query': { results: [trace] },
  '/api/trajectories/message/sample': { entry: { ...trace, message_id: longToken } },
  '/api/health/components': { overall: 'degraded', components: [{ name: 'sample', status: 'degraded', detail: longToken }] },
  '/api/governor/stats': { recent_blocks: [{ risk: 'sample', reason: 'Example', command: longToken }] },
  '/api/startup/diagnostics': { results: [{ name: 'Example', detail: longToken }] },
  '/api/computer': { available: false, state: 'unavailable', recovery: { status: 'example', reason: longToken } },
  '/api/personality': { preset: 'custom', custom_identity: longToken },
  '/api/update/check': { current: '1.0.0', error: longToken },
  '/api/logs/search': { entries: [{ type: 'web_action', method: 'GET', path: longToken }] },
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
<body><main class="hm-main"><div class="page-viewport"><div class="section-panel" id="app"></div></div></main>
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
  const pages = import.meta.glob('/ui/js/pages/*.js');
  const { default: Page } = await pages['/ui/js/pages/' + name + '.js']();
  createApp({ render: () => h(KeepAlive, null, { default: () => h(Page) }) })
    .component('odin-icon', OdinIcon).directive('modal-focus', {}).mount('#app');
  await nextTick();
  if (name === 'logs') subscriptions.get('logs')({ type: 'log', line: JSON.stringify({ tool_name: 'sample', result_summary: '${longToken}' }) });
  if (name === 'execution') subscriptions.get('events')({ type: 'tool_start', action: 'sample',
    agent_id: 'example', agent_label: '${longToken}', tool_input: { command: '${longToken}' } });
</script></body></html>`;
server.middlewares.use(async (request, response, next) => {
  if (!request.url.startsWith('/__mobile.html?')) return next();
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
const readError = (name, path) => [name, '.error-state', null, '.error-state p', path];
const cases = [
  // Page, ready selector, optional action, long-token container, GET to fail.
  ['discord-config', '.hm-table tbody tr', 'button:text-is("Show channels")', '.discord-gateway-card [role=alert]', '/api/discord/connection'],
  ['sessions', '.sess-summary-banner', page => page.locator('.session-card [role=button]').first().press('Enter'), '.sess-summary-banner'],
  ['chat', '.chat-bubble-text', null, '.chat-bubble-text'],
  ['resources', 'button:text-is("Storage")'],
  ['tools', '.tl-state-unavailable', '.tl-tool-card', '.tl-tool-detail-desc'],
  ['knowledge', '.kb-tree-actions', lookup('Search knowledge base...', longToken), '.kb-search-result .badge'],
  ['memory', '.mem-tree-entry', '.mem-tree-header', '.mem-tree-value'],
  ['skills', '.sk-card-runs', null, '.sk-card-desc'],
  ['learned', '[aria-label="Edit entry"]', null, '.hm-card p'],
  ['usage', '.stat-card'],
  ['execution', 'details[open]', 'summary', 'span:text-matches("^agent ")'],
  ['agents', '.ag-detail-text', '.ag-card-body', '.ag-card-goal'],
  ['processes', '.toggle-switch', null, '.hm-card div[title]'],
  ['logs', '.logs-timeline-label', null, '.output-inline-summary'],
  ['logs', '.log-line', searchLogs, '.log-line .logs-tool-badge'],
  ['logs', '.text-red-300', searchLogs, '.text-red-300', '/api/logs/search'],
  ['traces', iteration, 'tbody tr[role="button"]', iteration],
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
  ['llm-config', '.modal-content button:text-is("Down")', 'button:text-is("Configure agent allowlist")', '.hm-card .text-yellow-400'],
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
const failures = [];
let browser;
try {
  await server.listen();
  const origin = `http://127.0.0.1:${server.httpServer.address().port}`;
  const executablePath = [process.env.CHROME_PATH, '/usr/bin/google-chrome', '/usr/bin/chromium',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'].find(path => path && fs.existsSync(path));
  browser = await chromium.launch({ executablePath, headless: true, args: ['--no-sandbox'] });
  const page = await browser.newPage({ viewport: { width: 360, height: 800 }, reducedMotion: 'reduce' });
  page.setDefaultTimeout(5000);
  page.on('pageerror', error => { console.error(error); failures.push(error.message); });
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    return route.request().method() === 'GET' && url.origin === origin && !url.pathname.startsWith('/api/')
      ? route.continue() : route.abort();
  });
  for (const [name, ready, open, scope, fail] of cases) {
    await page.goto(`${origin}/__mobile.html?page=${name}&fail=${fail || ''}`);
    if (typeof open === 'function') await open(page);
    else if (open) await page.locator(open).first().click();
    await page.locator(ready).first().waitFor();
    if (scope) await page.locator(scope).filter({ hasText: longToken }).first().waitFor();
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
        // The dashboard intentionally shows single-line summaries.
        if (el.matches('.dash-agent-goal, .dash-error-msg') && getComputedStyle(el).textOverflow === 'ellipsis') continue;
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
  }
  assert.equal(failures.length, 0, failures.join('\n'));
  console.log(`mobile-layout-browser: ${cases.length} states across ${new Set(cases.map(([name]) => name)).size} views fit at 360px`);
} finally {
  await browser?.close();
  await server.close();
}
