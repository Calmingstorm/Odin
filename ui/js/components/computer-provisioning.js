/** Reviewed, restart-only desktop changes. Enable/revoke uses a separate API. */
import { computed, onActivated, onDeactivated, onMounted, onUnmounted, ref, watch } from 'vue';
import { api } from '../api.js';

const clone = value => JSON.parse(JSON.stringify(value));
const equal = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const setupGroup = key => key.startsWith('hyprland_') ? 'Hyprland'
  : key.startsWith('wayland_') ? 'Wayland'
    : ['display', 'xauthority', 'monitor_names', 'open_app_allowlist'].includes(key) ? 'X11' : 'General';

export default {
  props: { authorized: { type: Function, required: true }, locked: Boolean },
  emits: ['saved'],
  template: `
    <div class="computer-provisioning">
      <p v-if="error" class="text-sm text-red-400 mt-3" role="alert">{{ error }}</p>
      <details class="computer-disclosure computer-divider computer-setup">
      <summary>Desktop setup <span>{{ pending.length ? pending.length + ' waiting for restart' : 'Changes require restart' }}</span></summary>
      <p class="page-lede mb-3">Review changes before saving. Restart Odin separately to apply them. Toggling computer use won't apply them, grant permissions, create storage or attach to a desktop.</p>
      <p v-if="draft.platform === 'wayland' && draft.wayland_backend === 'hyprland'" class="text-sm text-amber-300 mb-3" role="note"><strong>Hyprland only: best-effort input.</strong> A hard guardian SIGKILL can leave input held. Releasing Odin's button can clobber the physical user's simultaneous same-button hold. Use Release owned input for recovery, then obtain a fresh observation. Native explicit-output capture only; there is no portal fallback. The operator must load the ABI-matched scope plugin once at setup. Saving or enabling never loads it or edits hyprland.conf.</p>
      <p v-if="message" class="text-sm text-amber-300 mb-3" role="status">{{ message }}</p>
      <p v-if="loading" class="page-lede" role="status">Loading settings…</p>
      <p v-if="ready && pending.length" class="page-lede mb-3">Waiting for restart: {{ pending.join(', ') }}</p>
      <p v-if="ready && effectiveUnknown" class="page-lede mb-3">Some startup values are unknown; absence of a pending flag does not prove those settings are active.</p>
      <form v-if="ready" @submit.prevent="openReview">
        <details v-for="group in groups" :key="group.label" class="computer-disclosure" :open="group.label === 'General'">
          <summary>{{ group.label }} <span>{{ group.entries.length }} {{ group.entries.length === 1 ? 'setting' : 'settings' }}</span></summary>
        <fieldset :disabled="locked || loading || saving || reviewing || uncertain" class="computer-provisioning-fields">
          <legend class="sr-only">{{ group.label }} settings</legend>
          <div v-for="field in group.entries" :key="field.path" class="computer-provisioning-field">
            <label class="field-label" :for="fieldId(field)">{{ field.label }}</label>
            <p class="page-lede" :id="fieldId(field) + '-help'">{{ field.description }}</p>
            <select v-if="field.enum?.length" class="hm-select" :id="fieldId(field)" :aria-describedby="fieldId(field) + '-help'" v-model="draft[field.key]">
              <option v-for="option in field.enum" :key="String(option)" :value="option">{{ option }}</option>
            </select>
            <input v-else-if="field.type === 'boolean'" type="checkbox" :id="fieldId(field)" :aria-describedby="fieldId(field) + '-help'" v-model="draft[field.key]" />
            <textarea v-else-if="field.type === 'array'" class="hm-input font-mono" rows="3" :id="fieldId(field)" :aria-describedby="fieldId(field) + '-help'" :value="draft[field.key]" @input="edit(field, $event.target.value)" :placeholder="field.key === 'open_app_allowlist' ? 'Empty disables launches' : 'One monitor name per line'"></textarea>
            <input v-else class="hm-input font-mono" :type="['integer', 'number'].includes(field.type) ? 'number' : 'text'" :id="fieldId(field)" :aria-describedby="fieldId(field) + '-help'" :min="field.constraints?.minimum" :max="field.constraints?.maximum" :step="field.type === 'integer' ? 1 : 'any'" :value="draft[field.key] ?? ''" @input="edit(field, $event.target.value)" autocomplete="off" />
            <p v-if="field.key === 'open_app_allowlist'" class="page-lede">Use * alone for all eligible apps (default), leave blank to disable launches, or enter up to 64 exact IDs like org.kde.krita.desktop, one per line.</p>
            <p v-if="validation[field.key]" class="text-sm text-red-400" role="alert">{{ validation[field.key] }}</p>
          </div>
        </fieldset>
        </details>
        <div class="action-row mt-4">
          <button class="btn btn-primary btn-touch" type="submit" :disabled="locked || !changes.length || invalid || loading || saving || reviewing || uncertain">Review {{ changes.length }} change{{ changes.length === 1 ? '' : 's' }}</button>
          <button class="btn btn-ghost btn-touch" type="button" @click="discard" :disabled="loading || saving || uncertain || !changes.length">Discard draft</button>
        </div>
      </form>
      <section v-if="reviewing" class="computer-provisioning-review mt-4" aria-labelledby="computer-provisioning-review-title">
        <h3 id="computer-provisioning-review-title" class="text-sm font-semibold">Review desktop changes</h3>
        <dl class="detail-grid mt-3">
          <div v-for="change in changes" :key="change.key">
            <dt>{{ change.label }}</dt>
            <dd><strong>Saved:</strong> {{ format(original[change.key]) }}</dd>
            <dd><strong>Desired:</strong> {{ format(change.value) }}</dd>
          </div>
        </dl>
        <p class="page-lede mt-3">Only the changes listed here will be saved. Nothing is enabled, stopped or restarted.</p>
        <div class="action-row mt-3">
          <button class="btn btn-primary btn-touch" type="button" @click="save" :disabled="locked || saving || loading || invalid || uncertain || !changes.length">{{ saving ? 'Saving and checking…' : 'Save reviewed changes' }}</button>
          <button class="btn btn-ghost btn-touch" type="button" @click="reviewing = false" :disabled="saving">Back to editing</button>
        </div>
      </section>
      <button class="btn btn-ghost btn-touch mt-3" type="button" @click="load" :disabled="locked || loading || saving || (changes.length > 0 && !uncertain)">{{ uncertain ? 'Reload saved values (discard draft)' : 'Reload desktop setup' }}</button>
      <p class="page-lede">Leaving this view discards unsaved changes.</p>
      </details>
    </div>`,
  setup(props, { emit }) {
    const fields = ref([]), original = ref({}), draft = ref({});
    const ready = ref(false), loading = ref(false), saving = ref(false), reviewing = ref(false);
    const uncertain = ref(false), error = ref(''), message = ref('');
    const groups = computed(() => ['General', 'X11', 'Wayland', 'Hyprland'].map(label => ({
      label, entries: fields.value.filter(field => setupGroup(field.key) === label),
    })).filter(group => group.entries.length));
    let active = false, generation = 0, loadedToken = null;
    const current = (g, token) => active && generation === g && api.token === token;
    const fieldId = field => 'computer-provisioning-' + field.key;
    const format = value => value === null ? 'Unset' : value === '' ? 'Empty' : JSON.stringify(value);
    const valueFor = field => {
      const value = draft.value[field.key];
      if (field.type === 'array') return String(value || '').split(/\r?\n/).map(item => item.trim()).filter(Boolean);
      if (['integer', 'number'].includes(field.type)) return value === '' || value == null ? null : Number(value);
      return value;
    };
    const changes = computed(() => fields.value.map(field => ({ ...field, value: valueFor(field) }))
      .filter(field => !equal(field.value, original.value[field.key])));
    const pending = computed(() => fields.value.filter(field => field.pending_restart).map(field => field.label));
    const effectiveUnknown = computed(() => fields.value.some(field => field.apply_state === 'unknown'));
    const validation = computed(() => {
      const result = {};
      for (const field of fields.value) {
        const value = valueFor(field), limits = field.constraints || {};
        if (['integer', 'number'].includes(field.type)) {
          if (value === null && !field.nullable) result[field.key] = 'A number is required.';
          else if (value !== null && (!Number.isFinite(value) || (field.type === 'integer' && !Number.isInteger(value))
            || (limits.minimum != null && value < limits.minimum) || (limits.maximum != null && value > limits.maximum))) result[field.key] = 'Enter a number within the allowed range.';
        }
        if (field.key === 'monitor_names' && (value.length > 16 || new Set(value).size !== value.length || value.some(name => !/^[A-Za-z0-9_.-]{1,64}$/.test(name)))) result[field.key] = 'Use up to 16 unique monitor names, one per line (letters, digits, dot, underscore or hyphen).';
        if (field.key === 'open_app_allowlist' && !equal(value, ['*']) && (value.length > 64 || new Set(value).size !== value.length
          || value.some(id => !/^[A-Za-z0-9][A-Za-z0-9._+-]{0,110}\.desktop$/.test(id)))) {
          result[field.key] = 'Use * alone, leave blank, or enter up to 64 unique desktop IDs ending in .desktop.';
        }
      }
      return result;
    });
    const invalid = computed(() => Object.keys(validation.value).length > 0);
    function edit(field, value) { draft.value[field.key] = value; message.value = ''; }
    function discard() {
      draft.value = Object.fromEntries(fields.value.map(field => [field.key,
        field.type === 'array' ? original.value[field.key].join('\n') : original.value[field.key]]));
      reviewing.value = false;
    }
    async function readSaved(g, token) {
      const [config, meta] = await Promise.all([api.get('/api/config'), api.get('/api/config/meta')]);
      if (!current(g, token)) return false;
      const records = (meta.fields || []).filter(field => /^computer\.[^.]+$/.test(field.path) && field.path !== 'computer.enabled'
        && field.sensitivity === 'public' && field.apply_mode === 'restart');
      if (!config.computer || !records.length) throw new Error('Provisioning metadata is unavailable. Reload before editing.');
      fields.value = records.map(field => ({ ...field, key: field.path.split('.')[1] }));
      original.value = Object.fromEntries(fields.value.map(field => [field.key, clone(config.computer[field.key])]));
      discard(); loadedToken = token; ready.value = true; uncertain.value = false;
      return true;
    }
    async function load() {
      if (!active || loading.value || saving.value || !props.authorized()) return;
      const g = ++generation, token = api.token;
      loading.value = true; ready.value = false; error.value = ''; message.value = ''; reviewing.value = false;
      try { await readSaved(g, token); }
      catch (e) { if (current(g, token)) { uncertain.value = true; error.value = e.message || 'Could not load desktop setup. No changes were sent.'; } }
      finally { if (current(g, token)) loading.value = false; }
    }
    function openReview() {
      if (ready.value && !loading.value && !saving.value && !uncertain.value && changes.value.length && !invalid.value) reviewing.value = true;
    }
    async function save() {
      if (!active || !ready.value || !reviewing.value || saving.value || loading.value || uncertain.value || invalid.value || !changes.value.length || !props.authorized()) return;
      if (loadedToken !== api.token) { cleanup(); start(); return; }
      // Never serialize the entire config or computer.enabled. Concurrent lifecycle
      // changes and other panels' drafts cannot hitch a ride on this save.
      const patch = { computer: Object.fromEntries(changes.value.map(field => [field.key, clone(field.value)])) };
      const g = generation, token = api.token;
      saving.value = true; error.value = ''; message.value = '';
      let acknowledged = false;
      try {
        await api.put('/api/config', patch);
        acknowledged = true;
        if (!current(g, token)) return;
        if (await readSaved(g, token)) {
          message.value = 'Desktop setup saved. Restart Odin separately to apply these changes.';
          emit('saved');
        }
      } catch (e) {
        if (current(g, token)) {
          uncertain.value = true; reviewing.value = false;
          error.value = acknowledged
            ? 'Provisioning was saved, but configuration refresh failed. Reload saved values before editing again.'
            : `Save failed or its outcome is unknown${e.status === 400 ? ': ' + e.message : '.'} Reload saved values before editing or retrying. No request was replayed.`;
        }
      } finally { if (current(g, token)) saving.value = false; }
    }
    function start() { if (!active) { active = true; load(); } }
    function cleanup() {
      active = false; generation++; ready.value = false; loading.value = false; saving.value = false;
      reviewing.value = false; loadedToken = null; fields.value = []; original.value = {}; draft.value = {}; error.value = ''; message.value = '';
    }
    // On reactivation the kept-alive panel may start before status reauthorizes
    // it. Load on that unlock only if no saved data (or draft) is already loaded.
    watch(() => props.locked, locked => { if (!locked && !ready.value) load(); });
    onMounted(start); onActivated(start); onDeactivated(cleanup); onUnmounted(cleanup);
    return { groups, original, draft, ready, loading, saving, reviewing, uncertain, error, message, pending, effectiveUnknown, changes, validation, invalid, fieldId, format, edit, discard, load, openReview, save };
  },
};
