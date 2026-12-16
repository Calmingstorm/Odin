// Production templates and styles, synthetic reads only. The shell scrolls
// independently of the document; a card may also clip its own action row.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { chromium } from 'playwright-core';
import { createServer } from 'vite';

const key = 'sample_' + 'long_identifier_'.repeat(3);
const user = '100000000000000001';
const channel = { id: 'example-channel', name: key, category: 'Demonstration', effective: { enabled: true } };
const loop = { id: 'example-loop', status: 'completed', goal: 'Check sample data', mode: 'notify',
  iteration_history: [], iterations: [], context_history: ['Example context'] };
const fixtures = {
  '/api/config': { discord: {}, logging: { level: 'INFO' } },
  '/api/config/meta': { fields: [{ path: 'logging.level', type: 'string', sensitivity: 'public', label: 'Log level' }] },
  '/api/discord/guilds': [{ id: 'example-guild', name: key, member_count: 500, channels: [channel] }],
  '/api/discord/members': [{ id: user, display_name: key, username: 'sample' }],
  '/api/sessions': [{ channel_id: key, message_count: 123, last_user_id: user, has_summary: true }],
  '/api/knowledge': [{ source: key, chunks: 100, uploader: 'Example' }],
  '/api/memory': { global: { keys: [key], count: 1 } },
  '/api/memory/global': { entries: { [key]: 'Sample text' } },
  '/api/learned': { entries: ['correction', 'preference', 'operational', 'other'].map(category =>
    ({ category, key: category + key, content: 'Example', user_id: user })) },
  '/api/tools': [],
  '/api/tools/builtins': { global_enabled: true, tools: [{ name: 'sample_backend_tool', state: 'unavailable', description: 'Example' }] },
  '/api/skills': [{ name: key, status: 'loaded', description: 'Example', execution_count: 1000, code: 'pass' }],
  '/api/mcp/status': { enabled: true, servers: [{ name: 'sample', transport: 'stdio', env_keys: ['SAMPLE_SETTING'] }] },
  '/api/resource-usage': { sessions: { active_count: 12, per_session: [], persist_dir: {} }, knowledge: {}, trajectories: {} },
  '/api/usage': { work: { settled_turns: 100, input_tokens: { total: 888888888 } } },
  '/api/agents/model': { model: 'auto', auto_model_allowlist: ['compat:sample-model-with-a-long-name'] },
  '/api/llm/status': { codex: { enabled: true }, openai_compatible: { enabled: true, model: 'sample' } },
  '/api/codex/status': { configured: true, accounts: [{ index: 0, label: 'Sample', is_current: true }] },
  '/api/host-access': { available_hosts: ['sample.invalid'], users: { [user]: { allowed_hosts: [] } } },
  '/api/tokens': { tokens: [{ user_id: user, source: 'dynamic', tier: 'user', label: 'Sample' }] },
  '/api/processes': [],
  '/api/loops': [loop],
  '/api/loops/example-loop': loop,
  '/api/trajectories/search/query': { results: [{ message_id: 'sample', iterations: [{ iteration: 0, tool_calls: [] }] }] },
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
  api.get = async url => responses[url.split('?')[0]] ?? {};
  const subscriptions = new Map();
  ws.subscribe = (channel, handler) => subscriptions.set(channel, handler);
  ws.unsubscribe = channel => subscriptions.delete(channel);
  ws.onState = () => () => {};
  ws.on = ws.off = () => {};
  const name = new URL(location.href).searchParams.get('page');
  const pages = import.meta.glob('/ui/js/pages/*.js');
  const { default: Page } = await pages['/ui/js/pages/' + name + '.js']();
  createApp({ render: () => h(KeepAlive, null, { default: () => h(Page) }) })
    .component('odin-icon', OdinIcon).directive('modal-focus', {}).mount('#app');
  await nextTick();
  if (name === 'logs') subscriptions.get('logs')({ type: 'log', line: JSON.stringify({ tool_name: 'sample', result_summary: 'Example' }) });
</script></body></html>`;
server.middlewares.use(async (request, response, next) => {
  if (!request.url.startsWith('/__mobile.html?')) return next();
  response.setHeader('Content-Type', 'text/html');
  response.end(await server.transformIndexHtml(request.url, html));
});

// Require actual content, not a loading skeleton or an empty error page.
// Each optional action opens a local disclosure or editor, never submits it.
const cases = [
  ['discord-config', '.hm-table tbody tr', 'button:text-is("Show channels")'],
  ['sessions', '.session-card'],
  ['resources', 'button:text-is("Storage")'],
  ['tools', '.tl-state-unavailable'],
  ['knowledge', '.kb-tree-actions'],
  ['memory', '.mem-tree-entry', '.mem-tree-header'],
  ['skills', '.sk-card-runs'],
  ['learned', '[aria-label="Edit entry"]'],
  ['usage', '.stat-card'],
  ['processes', '.toggle-switch'],
  ['logs', '.logs-timeline-label'],
  ['traces', 'div[role="button"].cursor-pointer', 'tbody tr[role="button"]'],
  ['loops', '.loop-context-details summary', '.loop-card-main'],
  ['config', 'input[type="password"]'],
  ['host-access', '.host-access-table button:text-is("Remove")'],
  ['api-tokens', 'td button:text-is("Edit")'],
  ['mcp-servers', '.mcp-configured-secrets button', '[title="Edit server"]'],
  ['llm-config', '.modal-content button:text-is("Down")', 'button:text-is("Configure agent allowlist")'],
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
    return url.origin === origin && !url.pathname.startsWith('/api/') ? route.continue() : route.abort();
  });
  for (const [name, ready, open] of cases) {
    await page.goto(`${origin}/__mobile.html?page=${name}`);
    if (open) await page.locator(open).first().click();
    await page.locator(ready).first().waitFor();
    const problems = await page.evaluate(async () => {
      await document.fonts.ready;
      const errors = [];
      const checkWidth = el => {
        if (el.scrollWidth > el.clientWidth + 1) errors.push(`${el.className || el.tagName}: ${el.scrollWidth} > ${el.clientWidth}`);
      };
      if (document.scrollingElement.scrollWidth > innerWidth) errors.push('document overflow');
      // Exclude deliberately scrollable tables, logs and code. Check card
      // boundaries as well as the actual page scroller, even if clipped.
      document.querySelectorAll('.hm-main, .hm-card, .sk-card, .kb-tree-node, .mem-tree-node, .tl-tool-card, .modal-content, .logs-timeline-label').forEach(checkWidth);
      for (const el of document.querySelectorAll('.toggle-switch, .loop-context-details summary, .hm-table td button, .mcp-configured-secrets button, .config-center-page input[type=password], div[role=button].cursor-pointer')) {
        const { width, height } = el.getBoundingClientRect();
        if (width && (height < 24 || width < 24)) errors.push(`${el.tagName} target ${width} x ${height}`);
      }
      return errors;
    });
    if (name === 'discord-config') {
      assert.equal(await page.locator('.hm-card:has(.hm-table) .toggle-switch').count(), 12);
    }
    if (name === 'llm-config') {
      const width = await page.locator('.modal-content .break-all').filter({ hasText: 'compat:sample-model' }).first().evaluate(el => el.clientWidth);
      if (width < 150) problems.push(`model name squeezed into ${width}px`);
    }
    if (problems.length) failures.push(`${name}: ${problems.join(', ')}`);
  }
  assert.equal(failures.length, 0, failures.join('\n'));
  console.log(`mobile-layout-browser: ${cases.length} populated views fit at 360px`);
} finally {
  await browser?.close();
  await server.close();
}
