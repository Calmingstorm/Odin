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
const realSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (...args) => {
  const timer = realSetTimeout(...args);
  timer.unref?.();
  return timer;
};

const requests = [];
const llmState = {
  active_provider: 'codex',
  active_model: 'gpt-5.6-terra',
  codex: {
    configured: true,
    enabled: true,
    model: 'gpt-5.6-terra',
    reasoning_effort: 'high',
    agent_reasoning_effort: null,
    agent_model: null,
    request_timeout_seconds: 3600,
    stream_stall_timeout_seconds: 180,
    retry: { max_retries: 3, base_delay: 1, max_delay: 30 },
    connection_pool: { max_connections: 10, keepalive_timeout: 30 },
    context_compression: { enabled: true, max_context_chars: 750000, keep_recent_iterations: 30 },
    effective_context_compression: { enabled: false, max_context_chars: null, keep_recent_iterations: 30 },
    context_compression_pending_restart: true,
  },
  ollama: {
    configured: true,
    enabled: true,
    base_url: 'http://127.0.0.1:11434',
    model: 'llama3',
    max_tokens: 4096,
    timeout: 300,
    has_api_key: false,
  },
  openai_compatible: {
    configured: true,
    enabled: true,
    model: 'deepseek-v4-flash',
    max_tokens: 4096,
    request_timeout_seconds: 3600,
    stream_stall_timeout_seconds: 300,
    has_api_key: true,
  },
  auxiliary: { enabled: false, model: 'gpt-5.6-luna' },
};
const contextWindowsState = {
  utilization: 60,
  max_context_chars: null,
  models: {
    'gpt-5.6-sol': {
      floor: 921601, override: null, active_clamp: null, provenance: 'built-in', clamp_expires_at: null,
      configured: { effective_budget: 921601, primary_chars: 1277400 },
      effective: { effective_budget: 921601, primary_chars: 1277400 },
    },
  },
  clamps: [{ account_key: 'a'.repeat(32), model: 'gpt-5.6-sol', value: 300000, expires_at: '2026-08-19T12:00:00Z' }], evidence: { version: 1, accounts: {} },
};
const globalConfig = {
  discord: {
    allowed_users: ['441'],
    channels: ['100'],
    respond_to_bots: true,
    require_mention: true,
    ignore_bot_ids: [],
  },
};
let guildRevision = 0;
let guildSnapshotAtRequest = false;
let liveUpdatesGuilds = null;
const deferred = new Map();
const failed = new Map();
function defer(path) {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  deferred.set(path, { promise, resolve });
  return deferred.get(path);
}
function failNext(path, status = 500) {
  failed.set(path, status);
}

function response(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function providerConfig(path) {
  if (path.includes('/codex/')) return llmState.codex;
  if (path.includes('/ollama/')) return llmState.ollama;
  return llmState.openai_compatible;
}

globalThis.fetch = async (path, options = {}) => {
  const method = options.method || 'GET';
  const body = options.body ? JSON.parse(options.body) : null;
  requests.push({ method, path, body });
  if (path !== '/api/discord/guilds') {
    const gate = deferred.get(`${method} ${path}`);
    if (gate) {
      deferred.delete(`${method} ${path}`);
      await gate.promise;
    }
  }
  const failureStatus = failed.get(`${method} ${path}`);
  if (failureStatus) {
    failed.delete(`${method} ${path}`);
    return response({ error: 'injected save failure' }, failureStatus);
  }

  if (method === 'POST' && path === '/api/context/windows/clear') return response({ cleared: 1 });
  if (path === '/api/personality/presets' && method === 'POST') return response({});
  if (path === '/api/personality') return response({ presets: personalityPresets });
  if (path === '/api/llm/status') return response(llmState);
  if (path === '/api/context/windows') return response(contextWindowsState);
  if (path === '/api/codex/status') return response({ configured: true, accounts: [] });
  if (path === '/api/ollama/status') return response({ configured: true, model: llmState.ollama.model, health: { healthy: true } });
  if (path === '/api/ollama/models') return response({ active_model: llmState.ollama.model, models: [{ name: 'llama3', size: 10 }, { name: 'qwen', size: 20 }] });
  if (path === '/api/openai-compatible/status') return response({ configured: true, model: llmState.openai_compatible.model, health: { healthy: true } });
  if (path === '/api/openai-compatible/models') return response({ models: ['deepseek-v4-flash', 'deepseek-v4-pro'] });
  if (method === 'PUT' && /^\/api\/(?:llm\/(codex|ollama)\/config|openai-compatible\/config)$/.test(path)) {
    Object.assign(providerConfig(path), body);
    if (path.includes('/codex/')) {
      if ('context_budget_overrides' in body) {
        contextWindowsState.models['gpt-5.6-sol'].override = body.context_budget_overrides['gpt-5.6-sol'] ?? null;
      }
      if ('context_utilization' in body) contextWindowsState.utilization = body.context_utilization;
    }
    return response({ status: 'updated' });
  }
  if (path === '/api/discord/guilds') {
    if (liveUpdatesGuilds) return response(liveUpdatesGuilds);
    const revision = guildSnapshotAtRequest ? guildRevision : null;
    const gate = deferred.get(`${method} ${path}`);
    if (gate) {
      deferred.delete(`${method} ${path}`);
      await gate.promise;
    }
    const visibleRevision = revision ?? guildRevision;
    return response([{
      id: 'g1',
      name: visibleRevision ? 'Refreshed Guild' : 'Original Guild',
      member_count: 1,
      icon_url: null,
      config: {},
      channels: [{
        id: 'c1', name: 'general', category: null, config: {},
        effective: { enabled: true, require_mention: true, respond_to_bots: true },
      }],
    }]);
  }
  if (path === '/api/discord/members') return response([]);
  if (path === '/api/config') {
    if (method === 'PUT') Object.assign(globalConfig.discord, body.discord);
    return response(globalConfig);
  }
  if (method === 'PUT' && path === '/api/discord/guild/g1/config') {
    guildRevision += 1;
    return response({ guild_id: 'g1', config: body });
  }
  throw new Error(`unexpected request: ${method} ${path}`);
};

const originalWarn = console.warn;
console.warn = message => {
  if (!String(message).includes('no active component instance')) originalWarn(message);
};

const personalityPresets = {
  odin: { name: 'Odin', identity: 'Default identity', voice: 'Default voice' },
  other: { name: 'Other', identity: 'Other identity', voice: 'Other voice' },
};
const { default: PersonalityPage } = await import('../ui/js/pages/personality.js');
const personality = PersonalityPage.setup();
personality.presets.value = personalityPresets;
for (const [preset, identity, voice] of [
  ['custom', '', 'My voice'], ['custom', 'My identity', ''], ['custom', '', ''], ['other', '', ''],
]) {
  personality.preset.value = preset;
  personality.customIdentity.value = identity;
  personality.customVoice.value = voice;
  personality.newPresetName.value = 'Copy';
  if (preset === 'custom' && !identity) assert.match(personality.previewIdentity.value, /will use Odin default/);
  await personality.saveAsPreset();
  assert.equal(personality.error.value, null);
  const fallback = personalityPresets[preset === 'custom' ? 'odin' : preset];
  assert.deepEqual(requests.at(-2), {
    method: 'POST', path: '/api/personality/presets',
    body: { name: 'Copy', display_name: fallback.name, identity: identity || fallback.identity, voice: voice || fallback.voice },
  });
}

const { default: LLMConfigPage } = await import('../ui/js/pages/llm-config.js');
assert.match(
  LLMConfigPage.template,
  /formatContextCeiling\(llmStatus\.codex\.effective_context_compression\?\.max_context_chars\)/,
  'pending-restart template does not consume the truthful ceiling formatter',
);
assert.doesNotMatch(
  LLMConfigPage.template,
  /effective_context_compression\?\.max_context_chars\s*\|\|\s*0/,
  'pending-restart template renders automatic context as zero characters',
);
const llm = LLMConfigPage.setup();
await llm.fetchAll();
assert.equal(llm.contextBudgetRows.value[0].primaryChars, 1277400, 'Context target did not come from GET /api/context/windows');
assert.match(LLMConfigPage.template, /Fresh-workload target/, 'prior-derived target is mislabeled as active runtime truth');
assert.match(LLMConfigPage.template, /fixed prior for a new workload/, 'fresh-workload semantics are not named');
assert.doesNotMatch(LLMConfigPage.template, /Runtime target|characters · active process/, 'global active-runtime fiction returned');
assert.equal(llm.formatContextCeiling(null), 'automatic (model-derived)', 'automatic runtime ceiling rendered as a numeric zero');
assert.equal(llm.formatContextCeiling(500000), '500,000 characters', 'explicit runtime ceiling lost its unit/value');
const lateContextRefresh = defer('GET /api/context/windows');
const contextRefresh = llm.fetchContextWindows();
await Promise.resolve();
llm.setContextOverride('gpt-5.6-sol', { target: { value: '800000' } });
llm.setContextUtilization({ target: { value: '72' } });
lateContextRefresh.resolve();
await contextRefresh;
assert.equal(llm.codexForm.value.context_budget_overrides['gpt-5.6-sol'], 800000, 'late context-window GET erased an unsaved override');
assert.equal(llm.codexForm.value.context_utilization, 72, 'late context-window GET erased unsaved utilization');
contextWindowsState.models['gpt-5.6-sol'].effective.primary_chars = 111111;
const olderWindows = defer('GET /api/context/windows');
const olderWindowsRequest = llm.fetchContextWindows();
await Promise.resolve();
const newerWindowsRequest = llm.fetchContextWindows();
await newerWindowsRequest;
assert.equal(llm.contextBudgetRows.value[0].primaryChars, 111111, 'newest context-window response did not render');
contextWindowsState.models['gpt-5.6-sol'].effective.primary_chars = 222222;
olderWindows.resolve();
await olderWindowsRequest;
assert.equal(llm.contextBudgetRows.value[0].primaryChars, 111111, 'older context-window response overwrote newer derivation truth');
contextWindowsState.models['gpt-5.6-sol'].effective.primary_chars = 1277400;
const clearBefore = requests.length;
await llm.clearContextClamp(contextWindowsState.clamps[0]);
const clearRequest = requests.slice(clearBefore).find(request => request.method === 'POST' && request.path === '/api/context/windows/clear');
assert.deepEqual(clearRequest?.body, { account_key: 'a'.repeat(32), model: 'gpt-5.6-sol' }, 'clamp clear lost account/model scope');
assert.equal(requests.slice(clearBefore).some(request => request.method === 'GET' && request.path === '/api/context/windows'), true, 'clamp clear did not refresh derivation truth');
assert.equal(llm.codexForm.value.context_budget_overrides['gpt-5.6-sol'], 800000, 'clamp clear erased an unsaved override');
assert.equal(llm.codexForm.value.context_utilization, 72, 'clamp clear erased unsaved utilization');

const providerCases = [
  {
    name: 'codex',
    draft: () => { llm.codexForm.value.request_timeout_seconds = 9876; },
    changeBasic: () => { llm.codexForm.value.model = 'gpt-5.6-sol'; },
    save: llm.saveCodexConfig,
    saveAdvanced: llm.saveCodexAdvancedConfig,
    advancedKeys: ['request_timeout_seconds', 'stream_stall_timeout_seconds', 'retry', 'connection_pool', 'context_compression', 'context_budget_overrides', 'context_utilization'],
    serverAdvanced: () => llmState.codex.request_timeout_seconds,
    draftAdvanced: () => llm.codexForm.value.request_timeout_seconds,
    oldValue: 3600,
    draftValue: 9876,
  },
  {
    name: 'ollama',
    draft: () => { llm.ollamaForm.value.timeout = 777; },
    changeBasic: () => { llm.ollamaForm.value.model = 'qwen'; },
    save: llm.saveOllamaConfig,
    saveAdvanced: llm.saveOllamaAdvancedConfig,
    advancedKeys: ['timeout'],
    serverAdvanced: () => llmState.ollama.timeout,
    draftAdvanced: () => llm.ollamaForm.value.timeout,
    oldValue: 300,
    draftValue: 777,
  },
  {
    name: 'openai-compatible',
    draft: () => { llm.compatibleForm.value.stream_stall_timeout_seconds = 666; },
    changeBasic: () => {
      llm.compatibleForm.value.model = 'deepseek-v4-pro';
      llm.compatibleForm.value.preset = 'deepseek';
    },
    save: llm.saveCompatibleConfig,
    saveAdvanced: llm.saveCompatibleAdvancedConfig,
    advancedKeys: ['request_timeout_seconds', 'stream_stall_timeout_seconds', 'model_profiles', 'context_utilization', 'openrouter'],
    serverAdvanced: () => llmState.openai_compatible.stream_stall_timeout_seconds,
    draftAdvanced: () => llm.compatibleForm.value.stream_stall_timeout_seconds,
    oldValue: 300,
    draftValue: 666,
  },
];

for (const testCase of providerCases) {
  testCase.draft();
  testCase.changeBasic();
  const before = requests.length;
  await testCase.save();
  const configPath = testCase.name === 'openai-compatible'
    ? '/api/openai-compatible/config'
    : `/api/llm/${testCase.name}/config`;
  const put = requests.slice(before).find(request =>
    request.method === 'PUT' && request.path === configPath
  );
  assert.ok(put, `${testCase.name} basic save did not issue its PUT`);
  if (testCase.name === 'openai-compatible') {
    assert.equal(put.body.preset, 'deepseek', 'preset must travel with the endpoint URL');
    assert.equal(put.body.base_url, llm.compatibleForm.value.base_url);
  }
  for (const key of testCase.advancedKeys) {
    assert.equal(key in put.body, false, `${testCase.name} basic save leaked Advanced key ${key}`);
  }
  assert.equal(testCase.serverAdvanced(), testCase.oldValue, `${testCase.name} basic save changed server Advanced state`);
  assert.equal(testCase.draftAdvanced(), testCase.draftValue, `${testCase.name} basic refresh erased the unsaved Advanced draft`);

  const advancedBefore = requests.length;
  await testCase.saveAdvanced();
  const advancedPut = requests.slice(advancedBefore).find(request =>
    request.method === 'PUT' && request.path === configPath
  );
  assert.ok(advancedPut, `${testCase.name} explicit Advanced save did not issue its PUT`);
  assert.deepEqual(
    Object.keys(advancedPut.body).sort(),
    [...testCase.advancedKeys].sort(),
    `${testCase.name} explicit Advanced save crossed into basic fields`,
  );
  assert.equal(testCase.serverAdvanced(), testCase.draftValue, `${testCase.name} explicit Advanced save did not update server state`);
}
assert.equal(llmState.codex.context_budget_overrides['gpt-5.6-sol'], 800000, 'Context override was not persisted by the Advanced save');
assert.equal(llmState.codex.context_utilization, 72, 'Context utilization was not persisted by the Advanced save');
assert.equal(llm.contextPolicyDirty.value, false, 'successful unchanged Advanced save did not clear context-policy dirty state');
const postSaveRefresh = defer('GET /api/context/windows');
const postSaveRequest = llm.fetchContextWindows();
await Promise.resolve();
llm.setContextOverride('gpt-5.6-sol', { target: { value: '810000' } });
llm.setContextUtilization({ target: { value: '73' } });
postSaveRefresh.resolve();
await postSaveRequest;
assert.equal(llm.codexForm.value.context_budget_overrides['gpt-5.6-sol'], 810000, 'late post-save GET erased a newer override');
assert.equal(llm.codexForm.value.context_utilization, 73, 'late post-save GET erased newer utilization');


// A response that finishes after a newer edit must not repopulate either axis
// from server truth and erase that edit.
const midFlightCases = [
  {
    name: 'codex',
    start: () => llm.saveCodexConfig(),
    editBasic: () => { llm.agentsConfig.value.model = 'gpt-5.6-luna'; },
    editAdvanced: () => { llm.codexForm.value.request_timeout_seconds = 5432; },
    basicValue: () => llm.agentsConfig.value.model,
    advancedValue: () => llm.codexForm.value.request_timeout_seconds,
    expectedBasic: 'gpt-5.6-luna', expectedAdvanced: 5432,
  },
  {
    name: 'ollama',
    start: () => llm.saveOllamaConfig(),
    editBasic: () => { llm.ollamaForm.value.base_url = 'http://new-host:11434'; },
    editAdvanced: () => { llm.ollamaForm.value.timeout = 543; },
    basicValue: () => llm.ollamaForm.value.base_url,
    advancedValue: () => llm.ollamaForm.value.timeout,
    expectedBasic: 'http://new-host:11434', expectedAdvanced: 543,
  },
  {
    name: 'openai-compatible',
    start: () => llm.saveCompatibleConfig(),
    editBasic: () => { llm.compatibleForm.value.base_url = 'https://new-endpoint.example/v1'; },
    editAdvanced: () => { llm.compatibleForm.value.stream_stall_timeout_seconds = 432; },
    basicValue: () => llm.compatibleForm.value.base_url,
    advancedValue: () => llm.compatibleForm.value.stream_stall_timeout_seconds,
    expectedBasic: 'https://new-endpoint.example/v1', expectedAdvanced: 432,
  },
];
for (const testCase of midFlightCases) {
  const path = testCase.name === 'openai-compatible'
    ? '/api/openai-compatible/config'
    : `/api/llm/${testCase.name}/config`;
  const gate = defer(`PUT ${path}`);
  const save = testCase.start();
  await Promise.resolve();
  testCase.editBasic();
  testCase.editAdvanced();
  gate.resolve();
  await save;
  assert.equal(testCase.basicValue(), testCase.expectedBasic, `${testCase.name} basic edit made during save was erased`);
  assert.equal(testCase.advancedValue(), testCase.expectedAdvanced, `${testCase.name} Advanced edit made during save was erased`);
}


// A failed provider save must not delete edits made while that request was in
// flight. This is particularly important for write-only API key replacements.
llm.ollamaForm.value.api_key = 'first-key';
llm.ollamaKeyDirty.value = true;
const failedKeySave = defer('PUT /api/llm/ollama/config');
failNext('PUT /api/llm/ollama/config');
const failedSave = llm.saveOllamaConfig();
await Promise.resolve();
llm.ollamaForm.value.api_key = 'second-key';
llm.ollamaKeyDirty.value = true;
failedKeySave.resolve();
await failedSave;
assert.equal(llm.ollamaForm.value.api_key, 'second-key', 'failed Ollama save erased a newer API-key replacement');
assert.equal(llm.ollamaKeyDirty.value, true, 'failed Ollama save marked a newer API-key replacement clean');

const { default: DiscordConfigPage } = await import('../ui/js/pages/discord-config.js');
function renderDiscordPage(state) {
  return renderToString(createSSRApp({ ...DiscordConfigPage, setup: () => state }));
}
const discord = DiscordConfigPage.setup();
await discord.fetchAll();
discord.globalDraft.value.require_mention = false;
const draftBefore = JSON.stringify(discord.globalDraft.value);
const requestStart = requests.length;
await discord.setGuildConfig('g1', 'enabled', false);
const overrideRequests = requests.slice(requestStart);
assert.equal(JSON.stringify(discord.globalDraft.value), draftBefore, 'guild override erased the dirty global draft');
assert.equal(discord.guilds.value[0].name, 'Refreshed Guild', 'guild override did not render refreshed guild data');
assert.equal(overrideRequests.some(request => request.path === '/api/config'), false, 'guild override refreshed global config');
assert.equal(overrideRequests.some(request => request.path === '/api/discord/guilds'), true, 'guild override did not refresh guild data');

// Live updates: a missing value shows as off, an unrelated save never sends the
// key (so it is never written into config.yml), and a changed toggle is sent.
const liveUpdatesPage = DiscordConfigPage.setup();
await liveUpdatesPage.fetchAll();
assert.equal(liveUpdatesPage.globalDraft.value.live_updates, false, 'a missing live_updates did not show as off');
liveUpdatesPage.globalDraft.value.require_mention = false;
let liveSaveStart = requests.length;
await liveUpdatesPage.saveGlobalDefaults();
let liveSaves = requests.slice(liveSaveStart).filter(request => request.method === 'PUT' && request.path === '/api/config');
assert.equal(liveSaves.length, 1, 'global defaults save did not PUT /api/config');
assert.equal('live_updates' in liveSaves[0].body.discord, false, 'an unrelated global save sent live_updates');
liveUpdatesPage.globalDraft.value.live_updates = true;
liveSaveStart = requests.length;
await liveUpdatesPage.saveGlobalDefaults();
liveSaves = requests.slice(liveSaveStart).filter(request => request.method === 'PUT' && request.path === '/api/config');
assert.equal(liveSaves.length, 1, 'changing live updates did not save');
assert.equal(liveSaves[0].body.discord.live_updates, true, 'a changed live_updates toggle was not sent');

// Refresh must distinguish editing the switch from editing another global default.
liveUpdatesPage.globalDraft.value.channels.push('200');
globalConfig.discord.live_updates = false; // Another admin turns it off.
await liveUpdatesPage.fetchAll();
assert.deepEqual(liveUpdatesPage.globalDraft.value.channels, ['100', '200'], 'Refresh erased an unrelated draft');
assert.equal(liveUpdatesPage.globalDraft.value.live_updates, false, 'Refresh kept the stale value of the untouched live-updates switch');
liveSaveStart = requests.length;
await liveUpdatesPage.saveGlobalDefaults();
liveSaves = requests.slice(liveSaveStart).filter(request => request.method === 'PUT' && request.path === '/api/config');
assert.equal(liveSaves.length, 1, 'rebasing live updates prevented the unrelated draft from saving');
assert.equal('live_updates' in liveSaves[0].body.discord, false, 'saving the refreshed draft would undo the other admin’s change');
assert.equal(globalConfig.discord.live_updates, false);

liveUpdatesPage.globalDraft.value.live_updates = true;
await liveUpdatesPage.fetchAll();
assert.equal(liveUpdatesPage.globalDraft.value.live_updates, true, 'Refresh erased an explicit live-updates edit');
liveSaveStart = requests.length;
await liveUpdatesPage.saveGlobalDefaults();
liveSaves = requests.slice(liveSaveStart).filter(request => request.method === 'PUT' && request.path === '/api/config');
assert.equal(liveSaves[0]?.body.discord.live_updates, true, 'the preserved live-updates edit was not saved');

// A pending global save may replace the draft. Disable only the new switch
// so it cannot appear to accept a live-updates edit that will be discarded.
async function globalToggleLabels() {
  const html = await renderDiscordPage(liveUpdatesPage);
  const toggles = html.match(/<div class="discord-global-toggles">([\s\S]*?)<\/div>/)?.[1];
  assert.ok(toggles, 'Global defaults toggles did not render');
  return [...toggles.matchAll(/<label\b[^>]*>[\s\S]*?<\/label>/g)].map(match => match[0]);
}
const isLiveUpdatesLabel = label => label.includes('Post live updates while working');
const isAutoSteerLabel = label => label.includes('Steer follow-ups into a running turn');
const isEveryoneLabel = label => label.includes('from everyone in the channel');
const isLiveSwitchLabel = label => isLiveUpdatesLabel(label) || isAutoSteerLabel(label) || isEveryoneLabel(label);
const disabledInput = /<input\b[^>]*\sdisabled(?=\s|>)/;
const pendingGlobalPut = defer('PUT /api/config');
liveUpdatesPage.globalDraft.value.live_updates = false;
const pendingGlobalSave = liveUpdatesPage.saveGlobalDefaults();
try {
  const labels = await globalToggleLabels();
  assert.match(labels.find(isLiveUpdatesLabel) || '', disabledInput, 'live-updates switch accepts edits while the global save is pending');
  assert.match(labels.find(isAutoSteerLabel) || '', disabledInput, 'auto-steer switch accepts edits while the global save is pending');
  assert.match(labels.find(isEveryoneLabel) || '', disabledInput, 'everyone switch accepts edits while the global save is pending');
  for (const label of labels.filter(label => !isLiveSwitchLabel(label))) assert.doesNotMatch(label, disabledInput);
} finally {
  pendingGlobalPut.resolve();
  await pendingGlobalSave;
}
assert.equal(globalConfig.discord.live_updates, false, 'the submitted live-updates edit was not saved');
assert.doesNotMatch((await globalToggleLabels()).find(isLiveUpdatesLabel) || '', disabledInput, 'live-updates switch stayed disabled after save');

// The GET payload describes the old effective state. Keep the guilds expanded
// across a global save and check the actual rendered channel switches.
function channelFixture(name, config, inherited) {
  return { id: name, name, config, effective: { enabled: true, live_updates: config.live_updates ?? inherited } };
}
liveUpdatesGuilds = [
  { id: 'inherit', name: 'Inherits global', config: {}, channels: [
    channelFixture('global-default', { require_mention: true }, false),
    channelFixture('channel-on', { live_updates: true }, false),
    channelFixture('channel-off', { live_updates: false }, false),
  ] },
  { id: 'on', name: 'Guild override on', config: { live_updates: true }, channels: [
    channelFixture('guild-on', {}, true),
    channelFixture('channel-off-in-on-guild', { live_updates: false }, true),
  ] },
  { id: 'off', name: 'Guild override off', config: { live_updates: false }, channels: [
    channelFixture('guild-off', {}, false),
  ] },
];
await liveUpdatesPage.fetchAll();
for (const guild of liveUpdatesGuilds) liveUpdatesPage.toggleGuild(guild.id);
liveUpdatesPage.globalDraft.value.live_updates = true;

async function assertChannelLiveUpdates(globalEnabled) {
  const html = await renderDiscordPage(liveUpdatesPage);
  const rows = [...html.matchAll(/<tr\b[^>]*>[\s\S]*?<\/tr>/g)].map(match => match[0]);
  for (const [name, expected] of Object.entries({
    'global-default': globalEnabled,
    'channel-on': true,
    'channel-off': false,
    'guild-on': true,
    'channel-off-in-on-guild': false,
    'guild-off': false,
  })) {
    const row = rows.find(row => row.includes(`>#${name}</td>`));
    assert.ok(row, `expanded channel #${name} did not render`);
    const switches = row.match(/<input\b[^>]*>/g);
    assert.equal(switches?.length, 6, `expected six switches for #${name}`);
    assert.equal(/\schecked(?=\s|>)/.test(switches[3]), expected, `wrong rendered live-updates state for #${name} (saved global: ${globalEnabled})`);
  }
}
await assertChannelLiveUpdates(false); // The unsaved draft is not used for inheritance.
await liveUpdatesPage.saveGlobalDefaults();
await assertChannelLiveUpdates(true);
liveUpdatesGuilds = null;

// Auto-steer: the same contract as live updates, and the two switches never
// carry each other: a save sends only the live switch edited here.
const autoSteerPage = DiscordConfigPage.setup();
await autoSteerPage.fetchAll();
assert.equal(autoSteerPage.globalDraft.value.auto_steer, false, 'a missing auto_steer did not show as off');
autoSteerPage.globalDraft.value.require_mention = !autoSteerPage.globalDraft.value.require_mention;
let steerSaveStart = requests.length;
await autoSteerPage.saveGlobalDefaults();
let steerSaves = requests.slice(steerSaveStart).filter(request => request.method === 'PUT' && request.path === '/api/config');
assert.equal(steerSaves.length, 1, 'global defaults save did not PUT /api/config');
assert.equal('auto_steer' in steerSaves[0].body.discord, false, 'an unrelated global save sent auto_steer');
assert.equal('live_updates' in steerSaves[0].body.discord, false, 'an unrelated global save sent live_updates');
autoSteerPage.globalDraft.value.auto_steer = true;
steerSaveStart = requests.length;
await autoSteerPage.saveGlobalDefaults();
steerSaves = requests.slice(steerSaveStart).filter(request => request.method === 'PUT' && request.path === '/api/config');
assert.equal(steerSaves[0]?.body.discord.auto_steer, true, 'a changed auto_steer toggle was not sent');
assert.equal('live_updates' in steerSaves[0].body.discord, false, 'saving auto-steer sent the untouched live-updates switch');
assert.equal(globalConfig.discord.auto_steer, true);

// Another admin turns live updates off; editing auto-steer here must not
// write the stale live-updates value back, and vice versa.
globalConfig.discord.live_updates = !autoSteerPage.globalDraft.value.live_updates;
autoSteerPage.globalDraft.value.auto_steer = false;
await autoSteerPage.fetchAll();
assert.equal(autoSteerPage.globalDraft.value.live_updates, globalConfig.discord.live_updates, 'Refresh kept a stale live-updates value beside an auto-steer edit');
assert.equal(autoSteerPage.globalDraft.value.auto_steer, false, 'Refresh erased an explicit auto-steer edit');
steerSaveStart = requests.length;
await autoSteerPage.saveGlobalDefaults();
steerSaves = requests.slice(steerSaveStart).filter(request => request.method === 'PUT' && request.path === '/api/config');
assert.equal(steerSaves[0]?.body.discord.auto_steer, false, 'the preserved auto-steer edit was not saved');
assert.equal('live_updates' in steerSaves[0].body.discord, false, 'an auto-steer save wrote the other switch');

autoSteerPage.globalDraft.value.channels.push('300');
globalConfig.discord.auto_steer = true; // Another admin turns it on.
await autoSteerPage.fetchAll();
assert.equal(autoSteerPage.globalDraft.value.auto_steer, true, 'Refresh kept the stale value of the untouched auto-steer switch');
steerSaveStart = requests.length;
await autoSteerPage.saveGlobalDefaults();
steerSaves = requests.slice(steerSaveStart).filter(request => request.method === 'PUT' && request.path === '/api/config');
assert.equal('auto_steer' in steerSaves[0].body.discord, false, 'saving the refreshed draft would undo the other admin’s auto-steer change');
assert.equal(globalConfig.discord.auto_steer, true);

// Rendered inheritance: channel override > guild default > saved global.
function steerChannel(name, config, inherited) {
  return { id: name, name, config, effective: { enabled: true, auto_steer: config.auto_steer ?? inherited } };
}
liveUpdatesGuilds = [
  { id: 'inherit', name: 'Inherits global', config: {}, channels: [
    steerChannel('steer-global', {}, false),
    steerChannel('steer-on', { auto_steer: true }, false),
    steerChannel('steer-off', { auto_steer: false }, false),
  ] },
  { id: 'steer-guild-on', name: 'Guild steer on', config: { auto_steer: true }, channels: [
    steerChannel('steer-guild-inherit', {}, true),
    steerChannel('steer-off-in-on-guild', { auto_steer: false }, true),
  ] },
];
globalConfig.discord.auto_steer = false;
await autoSteerPage.fetchAll();
for (const guild of liveUpdatesGuilds) autoSteerPage.toggleGuild(guild.id);
autoSteerPage.globalDraft.value.auto_steer = true;
async function assertChannelAutoSteer(globalEnabled) {
  const html = await renderDiscordPage(autoSteerPage);
  const rows = [...html.matchAll(/<tr\b[^>]*>[\s\S]*?<\/tr>/g)].map(match => match[0]);
  for (const [name, expected] of Object.entries({
    'steer-global': globalEnabled,
    'steer-on': true,
    'steer-off': false,
    'steer-guild-inherit': true,
    'steer-off-in-on-guild': false,
  })) {
    const row = rows.find(row => row.includes(`>#${name}</td>`));
    assert.ok(row, `expanded channel #${name} did not render`);
    const switches = row.match(/<input\b[^>]*>/g);
    assert.equal(switches?.length, 6, `expected six switches for #${name}`);
    assert.equal(/\schecked(?=\s|>)/.test(switches[4]), expected, `wrong rendered auto-steer state for #${name} (saved global: ${globalEnabled})`);
  }
}
await assertChannelAutoSteer(false); // The unsaved draft is not used for inheritance.
await autoSteerPage.saveGlobalDefaults();
await assertChannelAutoSteer(true);
liveUpdatesGuilds = null;

// The "everyone" sub-switch: off by default, usable only while auto-steer is
// on (global draft, server, channel), and sent only when edited, apart from
// its parent.
const everyonePage = DiscordConfigPage.setup();
globalConfig.discord.auto_steer = false;
delete globalConfig.discord.auto_steer_everyone;
await everyonePage.fetchAll();
assert.equal(everyonePage.globalDraft.value.auto_steer_everyone, false, 'a missing auto_steer_everyone did not show as off');
let everyoneLabel = (await renderDiscordPage(everyonePage)).match(/<label\b[^>]*>(?:(?!<\/label>)[\s\S])*from everyone in the channel[\s\S]*?<\/label>/)?.[0] || '';
assert.match(everyoneLabel, disabledInput, 'everyone switch is usable while auto-steer is off');
everyonePage.globalDraft.value.auto_steer = true;
everyoneLabel = (await renderDiscordPage(everyonePage)).match(/<label\b[^>]*>(?:(?!<\/label>)[\s\S])*from everyone in the channel[\s\S]*?<\/label>/)?.[0] || '';
assert.doesNotMatch(everyoneLabel, disabledInput, 'everyone switch stays disabled once auto-steer is on');
everyonePage.globalDraft.value.auto_steer_everyone = true;
let everyoneSaveStart = requests.length;
await everyonePage.saveGlobalDefaults();
let everyoneSaves = requests.slice(everyoneSaveStart).filter(request => request.method === 'PUT' && request.path === '/api/config');
assert.equal(everyoneSaves[0]?.body.discord.auto_steer_everyone, true, 'a changed everyone switch was not sent');
assert.equal(everyoneSaves[0]?.body.discord.auto_steer, true, 'the parent switch edit was not sent beside it');
assert.equal('live_updates' in everyoneSaves[0].body.discord, false, 'saving the everyone switch sent live updates');
// Another admin turns the sub-switch off; an unrelated edit must not undo it.
everyonePage.globalDraft.value.channels.push('400');
globalConfig.discord.auto_steer_everyone = false;
await everyonePage.fetchAll();
assert.equal(everyonePage.globalDraft.value.auto_steer_everyone, false, 'Refresh kept the stale everyone value');
everyoneSaveStart = requests.length;
await everyonePage.saveGlobalDefaults();
everyoneSaves = requests.slice(everyoneSaveStart).filter(request => request.method === 'PUT' && request.path === '/api/config');
assert.equal('auto_steer_everyone' in everyoneSaves[0].body.discord, false, 'saving the refreshed draft would undo the other admin’s everyone change');

// Rendered server and channel switches: inheritance, and disabled while the
// row's own auto-steer is off.
function everyoneChannel(name, config) {
  return { id: name, name, config, effective: { enabled: true } };
}
liveUpdatesGuilds = [
  { id: 'every-inherit', name: 'Everyone inherits', config: { auto_steer: true }, channels: [
    everyoneChannel('every-global', {}),
    everyoneChannel('every-on', { auto_steer_everyone: true }),
    everyoneChannel('every-no-steer', { auto_steer: false, auto_steer_everyone: true }),
  ] },
  { id: 'every-guild', name: 'Everyone guild on', config: { auto_steer: true, auto_steer_everyone: true }, channels: [
    everyoneChannel('every-guild-inherit', {}),
    everyoneChannel('every-off', { auto_steer_everyone: false }),
  ] },
  { id: 'every-steer-off', name: 'Auto-steer off guild', config: { auto_steer: false }, channels: [] },
];
await everyonePage.fetchAll();
for (const guild of liveUpdatesGuilds) everyonePage.toggleGuild(guild.id);
const everyoneHtml = await renderDiscordPage(everyonePage);
assert.match(everyoneHtml, />“Everyone” includes other Odin admins’ text messages in server channels\. Tools still run as the person who started the task/, 'the actor and eligible speakers must be visible, not just a tooltip');
const everyoneRows = [...everyoneHtml.matchAll(/<tr\b[^>]*>[\s\S]*?<\/tr>/g)].map(match => match[0]);
for (const [name, checked, disabled] of [
  ['every-global', false, false],
  ['every-on', true, false],
  ['every-no-steer', true, true],
  ['every-guild-inherit', true, false],
  ['every-off', false, false],
]) {
  const row = everyoneRows.find(row => row.includes(`>#${name}</td>`));
  assert.ok(row, `expanded channel #${name} did not render`);
  const switches = row.match(/<input\b[^>]*>/g);
  assert.equal(switches?.length, 6, `expected six switches for #${name}`);
  assert.ok(switches[5].includes(`aria-label="Include other Odin admins’ text messages in #${name}"`));
  assert.equal(/\schecked(?=\s|>)/.test(switches[5]), checked, `wrong everyone state for #${name}`);
  assert.equal(/\sdisabled(?=\s|>)/.test(switches[5]), disabled, `wrong everyone availability for #${name}`);
}
const guildHeaders = [...everyoneHtml.matchAll(/<label class="flex items-center gap-2 text-xs text-gray-400"[^>]*>\s*Everyone[\s\S]*?<\/label>/g)].map(match => match[0]);
assert.equal(guildHeaders.length, 3, 'every server header renders its Everyone switch');
assert.doesNotMatch(guildHeaders[0], disabledInput, 'Everyone is disabled on a server with auto-steer on');
assert.match(guildHeaders[2], disabledInput, 'Everyone is usable on a server with auto-steer off');
liveUpdatesGuilds = null;

guildRevision = 0;
guildSnapshotAtRequest = true;
const firstGuildFetch = defer('GET /api/discord/guilds');
const olderRefresh = discord.fetchGuilds({ showLoading: false });
await Promise.resolve();
guildRevision = 1;
await discord.fetchGuilds({ showLoading: false });
const newestGuildName = discord.guilds.value[0].name;
firstGuildFetch.resolve();
await olderRefresh;
guildSnapshotAtRequest = false;
assert.equal(discord.guilds.value[0].name, newestGuildName, 'older guild refresh overwrote newer guild/channel data');

console.warn = originalWarn;
console.log('config-save-boundaries: provider Advanced drafts and Discord global drafts survive unrelated saves');
