// Real Sessions page: Select all follows the rows on screen, and a bulk clear
// confirms and posts exactly the sessions it names, disclosing hidden ones (#791).
import assert from 'node:assert/strict';

const storage = () => ({ getItem: () => null, setItem() {}, removeItem() {} });
globalThis.localStorage = storage();
globalThis.sessionStorage = storage();
globalThis.document = { createElement: () => ({}), querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {} };
globalThis.window = { matchMedia: () => ({ matches: false }), setInterval, clearInterval,
  setTimeout, clearTimeout, location: { hash: '#sessions' } };
globalThis.location = { protocol: 'http:', host: 'example.test', hash: '#sessions' };
const { default: page } = await import('../ui/js/pages/sessions.js');

function freshPage(rows) {
  const warn = console.warn;
  console.warn = () => {};
  const state = page.setup();
  console.warn = warn;
  state.sessions.value = rows.map(row => ({ message_count: 3, last_active: Date.now() / 1000, ...row }));
  return state;
}
const selectedIds = state => [...state.selected.value].sort();
const json = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
});

// The reported case: equal counts under two filters made the header claim rows it did not hold.
{
  const state = freshPage([
    { channel_id: 'web-1', source: 'web' },
    { channel_id: 'dc-1', source: 'discord' },
  ]);
  state.applyPreset('web');
  state.toggleSelectAll();
  assert.deepEqual(selectedIds(state), ['web-1']);
  assert.equal(state.allSelected.value, true);
  state.applyPreset('discord');
  assert.equal(state.allSelected.value, false, 'no visible row is selected');
  state.toggleSelectAll();
  assert.deepEqual(selectedIds(state), ['dc-1'], 'an unchecked header selects the visible rows');
  assert.equal(state.allSelected.value, true);
}

// Every visible row selected plus hidden ones: the header is checked and clears everything.
{
  const state = freshPage([
    { channel_id: 'web-1', source: 'web' },
    { channel_id: 'web-2', source: 'web' },
    { channel_id: 'dc-1', source: 'discord' },
  ]);
  state.toggleSelectAll();
  assert.deepEqual(selectedIds(state), ['dc-1', 'web-1', 'web-2']);
  state.applyPreset('discord');
  assert.equal(state.allSelected.value, true);
  state.toggleSelectAll();
  assert.deepEqual(selectedIds(state), []);
}

// A selection kept across filters is cleared only as confirmed: the dialog names hidden
// sessions, and the request posts the IDs fixed when it opened, once.
{
  const state = freshPage([
    { channel_id: 'web-1', source: 'web' },
    { channel_id: 'web-2', source: 'web' },
    { channel_id: 'dc-1', source: 'discord' },
  ]);
  state.applyPreset('web');
  state.toggleSelect('web-1');
  state.applyPreset('discord');
  state.toggleSelect('dc-1');
  assert.equal(state.allSelected.value, true);
  state.expandedId.value = 'web-1';

  state.confirmBulkClear();
  assert.equal(state.bulkClearing.value, true);
  assert.deepEqual([...state.bulkTargets.value].sort(), ['dc-1', 'web-1']);
  assert.equal(state.bulkHiddenCount.value, 1, 'web-1 is hidden by Discord Only');

  // The visible list changes while the dialog is open (as Recently Active ages rows out).
  state.applyPreset('web');
  assert.equal(state.bulkHiddenCount.value, 1, 'now dc-1 is the hidden one');
  state.selected.value = new Set([...state.selected.value, 'web-2']);

  const posts = [];
  globalThis.fetch = async (path, opts = {}) => {
    if ((opts.method || 'GET') === 'POST') {
      posts.push({ path, body: JSON.parse(opts.body) });
      return json({ status: 'cleared', count: 2 });
    }
    return json([{ channel_id: 'web-2', source: 'web', message_count: 3, last_active: 0 }]);
  };
  await Promise.all([state.doBulkClear(), state.doBulkClear()]);

  assert.equal(posts.length, 1, 'a second confirm while clearing posts nothing');
  assert.equal(posts[0].path, '/api/sessions/clear-bulk');
  assert.deepEqual([...posts[0].body.channel_ids].sort(), ['dc-1', 'web-1']);
  assert.deepEqual(selectedIds(state), ['web-2'], 'only the cleared IDs leave the selection');
  assert.equal(state.expandedId.value, null);
  assert.equal(state.bulkClearing.value, false);
  assert.equal(state.clearing.value, false);
}

assert.match(page.template, /Clear <strong>\{\{ bulkTargets\.length \}\}<\/strong> selected session\(s\)\?/);
assert.match(page.template, /<template v-if="bulkHiddenCount > 0">/);
console.log('Session selection header and bulk clear checks passed.');
