import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync('ui/js/pages/llm-config.js', 'utf8');
// Run the same request-budget contract with both saved provider states.
for (const disabled of [false, true]) {
const requests = [];
const mounted = [];
let timerCallback = null;
let timerInterval = null;

const api = {
  async get(path) {
    requests.push(path);
    if (path === '/api/llm/status') return {
      main_model: 'gpt-5.6-sol',
      codex: { enabled: true, model: 'gpt-5.6-sol' },
      ollama: { enabled: !disabled, base_url: 'http://localhost:11434', model: 'local' },
      openai_compatible: {
        enabled: !disabled, base_url: 'https://openrouter.ai/api/v1', model: 'vendor/model',
        model_profiles: {}, openrouter: {},
      },
    };
    if (path === '/api/ollama/status') return { configured: true, model: 'local' };
    if (path === '/api/ollama/models') return { models: [] };
    if (path === '/api/openai-compatible/status') return { configured: true, model: 'vendor/model' };
    if (path === '/api/openai-compatible/models') return { models: [] };
    if (path === '/api/agents/model') return { model: 'auto', auto_model_allowlist: [] };
    if (path === '/api/codex/status') return { configured: true, accounts: [] };
    if (path === '/api/context/windows') return { models: {} };
    if (path === '/api/openrouter/catalogue') return { models: [] };
    throw new Error(`unexpected GET ${path}`);
  },
  async post(path) { requests.push(path); return {}; },
  async put(path) { requests.push(path); return {}; },
  async delete(path) { requests.push(path); return {}; },
};

const context = vm.createContext({
  URL, console, document: { activeElement: null }, setTimeout, clearTimeout,
  window: {
    setInterval(callback, interval) { timerCallback = callback; timerInterval = interval; return 1; },
    clearInterval() {},
  },
});
function synthetic(identifier, exports) {
  return new vm.SyntheticModule(Object.keys(exports), function initialize() {
    for (const [name, value] of Object.entries(exports)) this.setExport(name, value);
  }, { context, identifier });
}
const modules = new Map([
  ['../api.js', synthetic('api', { api })],
  ['../toast.js', synthetic('toast', { toast() {} })],
  ['../confirm.js', synthetic('confirm', { async confirmDialog() { return false; } })],
  ['vue', synthetic('vue', {
    computed(fn) { return { get value() { return fn(); } }; },
    watch() {},
    onActivated() {}, onDeactivated() {}, onMounted(fn) { mounted.push(fn); },
    onUnmounted() {}, ref(value) { return { value }; },
  })],
  ['../llm-config-payloads.js', synthetic('payloads', {
    codexAdvancedPayload() { return {}; }, codexBasicPayload() { return {}; },
    openaiCompatibleAdvancedPayload() { return {}; }, openaiCompatibleBasicPayload() { return {}; },
    ollamaAdvancedPayload() { return {}; }, ollamaBasicPayload() { return {}; },
  })],
  ['../codex-quota.js', synthetic('codex-quota', {
    quotaBlocks() { return []; }, quotaFailureVisible() { return false; },
    quotaLimitWithoutWindows() { return false; },
  })],
]);

const page = new vm.SourceTextModule(source, { context, identifier: 'llm-config.js' });
await page.link(async specifier => {
  const dependency = modules.get(specifier);
  if (!dependency) throw new Error(`unexpected import ${specifier}`);
  return dependency;
});
await page.evaluate();
const view = page.namespace.default.setup();
assert.equal(mounted.length, 1, 'LLM config must register one mount callback');
mounted[0]();
for (let attempt = 0; attempt < 20 && !requests.includes('/api/context/windows'); attempt += 1) {
  await new Promise(resolve => setTimeout(resolve, 0));
}
assert.equal(typeof timerCallback, 'function', 'mount must arm the live-refresh timer');
assert.equal(timerInterval, 15000, 'live refresh must run no more often than every 15 seconds');
for (let attempt = 0; attempt < 3; attempt += 1) await new Promise(resolve => setTimeout(resolve, 0));
for (const catalogue of ['/api/openai-compatible/models', '/api/ollama/models']) {
  assert.equal(requests.filter(path => path === catalogue).length, 1, `${catalogue} must load once on mount`);
}
assert.equal(requests.filter(path => path === '/api/openrouter/catalogue').length, disabled ? 0 : 1,
  'OpenRouter catalogue fetched on mount only when compatible is saved enabled');

requests.length = 0;
await timerCallback();
assert.deepEqual(requests, [
  '/api/llm/status', '/api/ollama/status', '/api/openai-compatible/status',
  '/api/agents/model', '/api/codex/status', '/api/context/windows',
], 'one live-refresh cycle must cost exactly six status/config requests, with no catalogue downloads');

if (!disabled) {
  const writes = [];
  api.post = async (path, body) => { writes.push([path, body.provider_tag]); return {}; };
  api.put = async (path, body) => { writes.push([path, structuredClone(body.auto_model_allowlist)]); return body; };
  const selected = { model: 'compat:vendor/selected', reasoning_effort: 'high' };
  view.agentsConfig.value.auto_model_allowlist = [selected, 'compat:vendor/existing'];
  view.compatibleForm.value.openrouter.model_pins = { 'vendor/selected': 'first', 'vendor/new': 'second' };
  const names = ['selected', 'existing', 'new', 'new', 'blocked', 'free'];
  view.openRouterCatalogue.value = {
    models: names.map(name => ({ id: `vendor/${name}`, agent_eligible: name !== 'blocked' })),
    quick_add: names.map(name => `compat:vendor/${name}`),
  };
  await view.quickAddOpenRouter();
  assert.deepEqual(writes, [
    ['/api/openrouter/models/vendor/new/select', 'second'],
    ['/api/openrouter/models/vendor/free/select', ''],
    ['/api/agents/model', [selected, 'compat:vendor/existing', 'compat:vendor/new', 'compat:vendor/free']],
  ], 'quick-add must only select new eligible models and preserve existing pins and entries');

  writes.length = 0;
  view.llmStatus.value.codex.enabled = false;
  view.agentsConfig.value.auto_model_allowlist = [];
  view.openRouterCatalogue.value = { models: [{ id: 'vendor/model', agent_eligible: true }], quick_add: ['compat:vendor/model'] };
  await view.quickAddOpenRouter();
  assert.deepEqual(writes, [], 'a no-op quick-add must not materialize provider defaults');
}
}
console.log('LLM config refresh request budget OK (enabled and disabled provider fixtures)');
