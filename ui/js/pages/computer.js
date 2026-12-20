/** Private operator inspector and admin lifecycle controls. No direct input or automatic capture. */
import { computed, onMounted, onUnmounted, onActivated, onDeactivated, ref, watch } from 'vue';
import { api } from '../api.js';
import ComputerProvisioning from '../components/computer-provisioning.js';
import DiscordIdentity, { lookupDiscordIdentity } from '../discord-identity.js';

export default {
  components: { ComputerProvisioning, DiscordIdentity },
  template: `
    <div class="p-6 page-fade-in computer-page" role="region" aria-labelledby="computer-title">
      <header class="page-header mb-4">
        <div class="page-header-copy action-row">
          <h1 id="computer-title" class="text-xl font-semibold">Computer use</h1>
          <span class="badge" :class="adminReady && status.runtime_enabled ? 'badge-success' : 'badge-info'" role="status">{{ powerLabel }}</span>
        </div>
        <div class="page-header-actions" aria-label="Emergency session controls">
          <button class="btn btn-ghost btn-touch" @click="control('pause')" :disabled="pausing" aria-label="Pause and revoke agent input">
            <odin-icon name="pause" :size="15" />
            {{ pausing ? 'Pausing…' : 'Pause' }}
          </button>
          <button class="btn btn-danger btn-touch" @click="control('stop')" :disabled="stopping" aria-label="Stop computer session">
            <odin-icon name="error" :size="15" />
            {{ stopping ? 'Stopping…' : 'Stop' }}
          </button>
        </div>
      </header>
      <div v-if="error" class="hm-card border-red-900 error-state mb-4" role="alert">
        <span class="error-icon" aria-hidden="true"><odin-icon name="warning" :size="21" /></span>
        <p class="text-red-400">{{ error }}</p>
        <p v-if="remedy" class="text-amber-300">Operator action: {{ remedy }}</p>
      </div>
      <div class="space-y-4">
      <section class="hm-card computer-status-card" aria-labelledby="computer-status-title">
        <div class="computer-row">
          <div>
            <h2 id="computer-status-title" class="section-eyebrow">{{ adminReady ? 'Session' : checkedAt ? 'Last-known session (not current)' : 'Session status' }}</h2>
            <div class="action-row mt-2">
              <strong class="computer-state" :title="status.session_id">{{ sessionTitle }}</strong>
              <span v-if="status.session_id" class="badge" :class="adminReady && status.state === 'active' ? 'badge-success' : 'badge-warning'">{{ stateLabel(status.state) }}</span>
            </div>
            <div v-if="status.session_id" class="action-row mt-2 text-sm text-gray-300">
              <span :title="status.owner_id">{{ ownerLabel(status.owner_id) }}</span>
              <span v-if="elapsed" class="text-gray-400" :title="status.started_at">· Started {{ elapsed }} ago</span>
            </div>
          </div>
          <div v-if="adminReady && sessions.length > 1" class="computer-picker">
            <label for="computer-host-session" class="field-label">Host sessions</label>
            <select id="computer-host-session" class="hm-input w-full mt-1" :value="status.session_id || ''" @change="selectSession($event.target.value)" :disabled="loading || stopping || pausing || recovering || toggling">
              <option v-for="(session, index) in sessions" :key="session.session_id" :value="session.session_id" :title="session.owner_id + ' · ' + session.session_id">{{ index + 1 }}. {{ ownerLabel(session.owner_id) }} · {{ appLabel(session) }} · {{ stateLabel(session.state) }}</option>
            </select>
          </div>
        </div>
        <button v-if="hasSelection" class="btn btn-ghost btn-touch mt-2" @click="clearSelection" :disabled="stopping || pausing || recovering || toggling">Clear session selection</button>
        <p v-if="!adminReady" class="page-lede mt-3" role="status">{{ checkedAt ? 'Last checked ' + new Date(checkedAt).toLocaleString() + '. Refresh before relying on these details.' : 'Waiting for a successful status check.' }} Pause and Stop can only revoke access.</p>
        <dl class="computer-facts" aria-live="polite">
          <div><dt>Mouse &amp; keyboard</dt><dd :class="inputReady ? 'text-green-400' : 'text-amber-300'">{{ inputLabel }}</dd></div>
          <div><dt>Desktop</dt><dd>{{ desktopLabel }}</dd></div>
          <div><dt>Monitors</dt><dd>{{ monitorLabel }}</dd></div>
        </dl>
        <p v-if="inputReady" class="page-lede">Odin checks consent and the target before each action.</p>
        <p v-if="adminReady && status.backend?.input_blocker" class="page-lede text-amber-300">{{ blockerLabel }}</p>
        <p v-if="adminReady && status.state === 'paused'" class="page-lede">Input is revoked. Resuming requires renewed permission and a fresh view.</p>
        <p v-if="adminReady && status.state === 'unknown'" class="page-lede text-amber-300">Outcome unknown. Refresh status; do not replay the last action.</p>
        <p v-if="adminReady && (status.state === 'quarantined' || status.recovery?.complete === false)" class="text-sm text-amber-300 mt-2" role="status">Cleanup is not verified. Check Advanced before continuing.</p>
        <p v-if="status.backend?.native_backend === 'hyprland'" class="page-lede text-amber-300">Hyprland may leave keys or buttons held after a crash. See Advanced for release risks and recovery.</p>
        <div class="computer-row computer-divider">
          <div class="action-row">
            <button class="btn btn-ghost btn-touch" @click="refresh" :disabled="loading"><odin-icon name="refresh" :size="15" /> Refresh status</button>
            <button class="btn btn-ghost btn-touch" @click="observe" :disabled="observing || !adminReady || !status.available"><odin-icon name="eye" :size="15" /> {{ observing ? 'Capturing…' : 'View screenshot' }}</button>
            <button v-if="frameUrl" class="btn btn-ghost btn-touch" @click="clearFrame">Hide frame</button>
          </div>
          <p class="page-lede">Only View screenshot captures an image. Nothing is posted.</p>
        </div>
        <figure v-if="frameUrl" class="evidence-figure mt-3">
          <figcaption class="text-xs text-gray-500 mb-3">{{ freshness }} · Captured {{ frame.captured_at }} · Private evidence expires {{ frame.expires_at }}</figcaption>
          <img class="evidence-frame" :src="frameUrl" alt="Requested frame from the authorized application; read-only" />
        </figure>
        <p v-else-if="frameExpired" class="text-sm text-amber-400" role="status">Screenshot expired. Request another for a current view.</p>
      </section>
      <section class="hm-card" aria-labelledby="computer-settings-title">
        <h2 id="computer-settings-title" class="text-sm font-semibold">Settings</h2>
        <div class="computer-row mt-3">
          <div>
            <h3 class="text-sm font-semibold">Allow computer use</h3>
            <p class="page-lede">Turning this on doesn't start a session. Turning it off revokes access for all sessions.</p>
          </div>
          <button v-if="adminReady" class="computer-switch" role="switch" aria-label="Allow computer use" :aria-checked="switchOn" @click="setEnabled(!switchOn)" :disabled="toggling || stopping || pausing || recovering">
            {{ switchOn ? 'On' : 'Off' }}<span aria-hidden="true"></span>
          </button>
        </div>
        <p v-if="!adminReady" class="page-lede" role="status">{{ toggling ? 'Applying change and checking status…' : 'Refresh status as a host administrator to edit settings.' }}</p>
        <p v-else-if="configured !== status.runtime_enabled" class="text-sm text-amber-300" role="status">Saved setting: {{ enabledLabel(configured) }}. Running now: {{ enabledLabel(status.runtime_enabled) }}. Check the desktop setup.</p>
        <computer-provisioning v-if="adminReady || (checkedAt && !error)" :authorized="authorized" :locked="!adminReady" @saved="refresh" />
      </section>
      <details class="hm-card computer-disclosure computer-advanced">
      <summary>Advanced <span>Recovery, export &amp; diagnostics</span></summary>
      <div class="space-y-4 mt-3">
      <p class="page-lede">Host administrators can view, pause, stop, export and recover anyone's session. This page never sends mouse or keyboard input. Recovery can release held input.</p>
      <section v-if="status.backend?.native_backend === 'hyprland'" class="hm-card" aria-labelledby="hyprland-input-title">
        <h2 id="hyprland-input-title" class="text-sm font-semibold text-amber-300">Hyprland native input: best-effort</h2>
        <p class="page-lede">A hard guardian SIGKILL can leave owned input held. Releasing Odin's button may clobber the physical user's simultaneous same-button hold. Cooperative release acknowledgments are not receiver-side proof. These accepted residuals apply only to Hyprland.</p>
        <p class="page-lede">Native capture is limited to the explicitly consented output. There is no portal fallback. Recovery revokes input and capture, leaves the session paused, and requires renewed consent and a fresh observation.</p>
        <button class="btn btn-danger btn-touch mt-3" @click="releaseOwnedInput" :disabled="!adminReady || recovering || !status.session_id">{{ recovering ? 'Requesting owned release…' : 'Release owned input' }}</button>
        <p v-if="status.owned_input_recovery" class="page-lede" role="status">{{ status.owned_input_recovery.released ? 'Cooperative release acknowledged; receiver-side release is not verified.' : 'Release not confirmed. Inspect the desktop and use documented operator recovery; do not resume input.' }}</p>
      </section>
      <details class="computer-disclosure computer-diagnostics">
      <summary>Desktop diagnostics <span>Input, apps &amp; accessibility</span></summary>
      <section class="hm-card" aria-labelledby="computer-lifecycle-title">
        <h2 id="computer-lifecycle-title" class="text-sm font-semibold mb-3">Desktop status</h2>
        <dl class="detail-grid">
          <div><dt>Saved / running</dt><dd>{{ enabledLabel(configured) }} / {{ enabledLabel(status.runtime_enabled) }}</dd></div>
          <div><dt>Runtime generation</dt><dd>{{ status.generation ?? 'Unknown' }}</dd></div>
          <div><dt>Platform / environment</dt><dd>{{ status.backend?.platform || 'Unknown' }} / {{ status.backend?.environment || 'Unknown' }}</dd></div>
          <div><dt>Waiting for restart</dt><dd>{{ restartSettings }}</dd></div>
          <div><dt>Input support</dt><dd>{{ status.backend?.input_supported === true ? 'Supported' : status.backend?.input_supported === false ? 'Input unavailable' : 'Input capability is unknown' }}</dd></div>
          <div><dt>Readiness / blocker</dt><dd>{{ status.backend?.readiness || 'Unknown' }} / {{ status.backend?.input_blocker || 'None reported' }}</dd></div>
        </dl>
        <p v-if="['application_uid_mismatch', 'application_process_unreadable'].includes(status.backend?.input_blocker)" class="page-lede">Display capture access is not application inspection access. Provision the worker under the desktop user's identity, or explicitly configure runtime_sudo and its restricted worker permissions. This page does not elevate privileges.</p>
      </section>
      <section class="hm-card" aria-labelledby="computer-accessibility-title">
        <div class="section-card-header">
          <h2 id="computer-accessibility-title" class="text-sm font-semibold text-gray-300">Desktop accessibility (AT-SPI)</h2>
          <span class="badge badge-info" role="status" aria-live="polite">{{ accessibilityLabel }}</span>
        </div>
        <p class="page-lede">AT-SPI is Linux's accessibility interface. Enabling it lets Odin target UI elements by identity and replace field contents reliably when the application exposes editable elements.</p>
        <p class="page-lede">Without accessible elements, Odin can use pixels and coordinates. Field replacement uses the explicit pixel action (replace_field_pixels): click an observed field, select all, then type. It is less reliable and needs visual verification; identity-based replace_field never silently switches paths.</p>
        <p class="page-lede">Enabled is a session setting, not proof that a particular application exposes editable elements or that input is authorized. Fresh observations, application safety checks and consent still apply.</p>
        <p class="text-xs text-gray-500 mt-3">Read-only org.a11y.Status IsEnabled check for the configured runtime operator session, refreshed with status about every 5 seconds while this page is open. {{ accessibilityDetail }}</p>
        <p class="page-lede">This page does not enable or disable accessibility. Change it explicitly in your desktop's accessibility settings; that affects your whole user session, not just Odin.</p>
      </section>
      <section v-if="status.input_admission" class="hm-card text-break" aria-labelledby="computer-input-admission-title">
        <div class="section-card-header">
          <h2 id="computer-input-admission-title" class="text-sm font-semibold text-gray-300">Input eligibility evidence</h2>
          <span class="badge badge-info">{{ status.input_admission.state }}</span>
        </div>
        <div class="detail-stack text-sm text-gray-300">
          <p><strong>{{ status.input_admission.state }}</strong>: {{ status.input_admission.code }}</p>
          <p v-if="status.input_admission.compositor">Compositor: {{ status.input_admission.compositor.name }} {{ status.input_admission.compositor.version }} ({{ status.input_admission.compositor.backend }}). Build: {{ status.input_admission.compositor.build_id }}.</p>
          <p>{{ status.input_admission.reason }}</p>
          <p>Operator action: {{ status.input_admission.remedy }}</p>
          <p>Probe scope: {{ status.input_admission.probe_scope }}.</p>
        </div>
        <p v-if="status.input_admission.probe_scope === 'same_stack_disposable'" class="page-lede">Behavior was tested in a separate disposable compositor with the matched stack, not by abandoning held input on your desktop.</p>
        <p class="page-lede">Eligibility evidence does not replace current backend consent, source mapping or application checks. Opening this page runs no input probe.</p>
      </section>
      <section v-if="!attached" class="hm-card" aria-labelledby="computer-apps-title">
        <div class="section-card-header">
          <h2 id="computer-apps-title" class="text-sm font-semibold text-gray-300">Application profiles</h2>
        </div>
        <ul v-if="applicationProfiles.length" class="profile-list mb-3">
          <li v-for="profile in applicationProfiles" :key="profile.id" class="profile-list-item">
            <strong>{{ profile.label }}</strong>: {{ profile.input === 'supported' ? 'Input eligible' : 'Capture only' }}
            <span v-if="profile.input === 'capture_only'"> (application provenance unavailable)</span>
            <p v-if="profile.task_scope" class="page-lede">{{ profile.task_scope }}</p>
          </li>
        </ul>
        <p v-else class="page-lede">No application profiles reported for this backend.</p>
        <p class="page-lede">Profiles describe supported scope, not installation, focus, permission or task success. Input readiness is checked against a fresh observation.</p>
      </section>
      <section v-else class="hm-card text-break" aria-labelledby="computer-attached-title">
        <div class="section-card-header">
          <h2 id="computer-attached-title" class="text-sm font-semibold text-gray-300">Attached application</h2>
        </div>
        <p class="page-lede">Focus the application you want help with, then ask in chat. The X11 launch list limits opening apps, not working in open windows. Normal dialogs, file pickers, menus and document open/new/close/reopen are ordinary use. Stop detaches input and leaves applications open.</p>
        <p class="page-lede">Denied classes remain blocked: terminals, shells, authentication and password prompts, polkit, keyring, sudo and Odin control-plane windows. Session authorization, current target checks and input-release checks still apply.</p>
        <dl class="detail-grid mt-4 mb-3">
          <div><dt>Observed executable</dt><dd>{{ status.application_provenance?.exe_basename || 'Not observed' }}</dd></div>
          <div><dt>Observed WM_CLASS</dt><dd>{{ status.application_provenance?.wm_class || 'Not observed' }}</dd></div>
          <div><dt>Observed PID</dt><dd>{{ status.application_provenance?.pid ?? 'Not observed' }}</dd></div>
          <div><dt>Trusted executable metadata</dt><dd>{{ status.application_provenance?.trusted_executable === true ? 'Yes' : status.application_provenance?.trusted_executable === false ? 'No' : 'Unknown' }}</dd></div>
          <div v-if="status.application_provenance?.script_identity"><dt>Script identity evidence</dt><dd>{{ scriptIdentity }}</dd></div>
          <div><dt>Pointer</dt><dd>{{ status.backend?.pointer || 'unknown' }}</dd></div>
          <div><dt>Keyboard focus</dt><dd>{{ status.backend?.keyboard_focus || 'unknown' }}</dd></div>
          <div><dt>Widget focus</dt><dd>{{ status.backend?.widget_focus || 'unknown' }}</dd></div>
        </dl>
        <p class="page-lede">Provenance describes the last observed target, not application approval or task success. Untrusted executable metadata is evidence, not an application refusal. Focus within one window may be shared even with an independent pointer. Unknown capabilities are not proof of independence.</p>
        <p v-if="inputLimits" class="page-lede">Per-call input bounds: {{ inputLimits }}. These limits are not application restrictions.</p>
      </section>
      </details>
      <section v-if="status.recovery" class="hm-card" aria-labelledby="computer-recovery-title">
        <div class="section-card-header">
          <h2 id="computer-recovery-title" class="text-sm font-semibold text-gray-300">Recovery evidence</h2>
          <span class="badge" :class="status.recovery.complete ? 'badge-success' : 'badge-warning'">{{ status.recovery.complete ? 'Verified' : 'Review required' }}</span>
        </div>
        <p>{{ status.recovery.status }}: {{ status.recovery.reason }}. Cleanup {{ status.recovery.complete ? 'verified' : 'not verified' }}.</p>
        <p class="page-lede">Reconciliation inspects recorded workers and synthetic devices. A retained X11 controller can close only after exact-device all-up proof and owned-worker settlement, without restarting Odin. It never sends new input, terminates applications or replays actions.</p>
        <button v-if="status.state === 'quarantined'" class="btn btn-ghost btn-touch mt-3" @click="recover" :disabled="recovering || !adminReady">{{ recovering ? 'Checking recorded workload…' : 'Verify recorded workload absence' }}</button>
        <div v-if="status.state === 'quarantined' && status.session_id" class="mt-3">
          <p class="text-amber-300">Manual reconciliation is an operator attestation, not verified cleanup. Independently inspect the desktop: no held input, owned master devices or workers may remain. Known running workers also block this request. The failed action remains unknown and is never replayed.</p>
          <label class="block mt-2" for="computer-reconciliation-ack">Type ACKNOWLEDGE UNVERIFIED CLEANUP {{ status.session_id }}</label>
          <input id="computer-reconciliation-ack" v-model="reconciliationAck" class="hm-input w-full mt-2" autocomplete="off" :disabled="recovering || !adminReady">
          <button class="btn btn-ghost btn-touch mt-3" @click="reconcile" :disabled="recovering || !adminReady || reconciliationAck !== 'ACKNOWLEDGE UNVERIFIED CLEANUP ' + status.session_id">Acknowledge unverified cleanup</button>
        </div>
      </section>
      <section class="hm-card" aria-labelledby="computer-session-title">
        <div class="section-card-header">
          <h2 id="computer-session-title" class="text-sm font-semibold text-gray-300">Session details</h2>
        </div>
        <dl class="detail-grid">
          <div><dt>Owner</dt><dd><discord-identity v-if="status.owner_id" :user-id="status.owner_id" /><span v-else>—</span></dd></div>
          <div><dt>Session</dt><dd class="text-break">{{ status.session_id || '—' }}</dd></div>
          <div><dt>Started</dt><dd>{{ status.started_at || 'Not reported' }}</dd></div>
          <div><dt>Session generation</dt><dd>{{ status.session_generation ?? 'Unknown' }}</dd></div>
          <div v-if="status.release_proof_scope === 'recorded_synthetic_devices_only'"><dt>Cleanup proof</dt><dd>Recorded synthetic devices were all-up and owned workers settled. Physical input and application effects are not proven; the interrupted action remains unknown.</dd></div>
          <div v-if="!attached"><dt>Application</dt><dd>{{ status.app || '—' }}</dd></div>
          <div><dt>Last action / verification</dt><dd>{{ status.last_action || '—' }} / {{ status.last_verification || 'unavailable' }}</dd></div>
        </dl>
      </section>

      <section class="hm-card" aria-labelledby="computer-export-title">
        <form @submit.prevent="exportFile">
          <div class="section-card-header">
            <div>
              <h2 id="computer-export-title" class="text-sm font-semibold text-gray-300">Export a saved workspace file</h2>
              <p class="page-lede">Choose one exact filename, not a host path. Downloads are never executed.</p>
            </div>
          </div>
          <label class="field-label" for="computer-export-name">Filename</label>
          <div class="export-controls mt-2">
            <input id="computer-export-name" class="hm-input export-name" v-model="name" maxlength="100" required autocomplete="off" placeholder="drawing.png" />
            <button class="btn btn-primary btn-touch" type="submit" :disabled="exporting || !adminReady || !status.available">{{ exporting ? 'Preparing…' : 'Prepare export' }}</button>
          </div>
        </form>
        <div v-if="artifact" class="artifact-row mt-4">
          <button class="btn btn-ghost btn-touch" @click="download" :disabled="downloading || !adminReady"><odin-icon name="download" :size="15" /> Download {{ artifact.name }}</button>
          <span class="text-xs text-gray-500">Expires {{ artifact.expires_at }}</span>
        </div>
      </section>
      </div>
      </details>
      </div>
    </div>`,

  setup() {
    const status = ref({ state: 'unknown', available: false });
    const loading = ref(false), observing = ref(false), stopping = ref(false), pausing = ref(false);
    const exporting = ref(false), downloading = ref(false), error = ref('');
    const toggling = ref(false), adminReady = ref(false), recovering = ref(false);
    const checkedAt = ref(0), remedy = ref('');
    const reconciliationAck = ref('');
    // Empty string opts into the default. Null is a retired explicit selection,
    // which must not silently switch the emergency controls to the default.
    const selectedSession = ref('');
    const hasSelection = computed(() => selectedSession.value !== '');
    const frame = ref(null), frameUrl = ref(''), frameExpired = ref(false), now = ref(Date.now());
    const name = ref(''), artifact = ref(null);
    let generation = 0, timer = null, active = false, token = api.token, lastRefresh = 0;
    let statusRequest = null;
    let checkedToken = null, pollingSuspended = false;
    let emergencyTarget = null;
    const enabledLabel = value => value === true ? 'Enabled' : value === false ? 'Disabled' : 'Unknown';
    const attached = computed(() => status.value.backend?.environment === 'existing_session');
    const configured = computed(() => status.value.configured_enabled ?? status.value.enabled);
    // If the running state disagrees with the saved setting, always offer revocation first.
    const switchOn = computed(() => configured.value === true || status.value.runtime_enabled === true);
    const powerLabel = computed(() => !adminReady.value ? (loading.value ? 'Checking' : 'Unknown')
      : status.value.runtime_enabled === true ? 'On' : status.value.runtime_enabled === false ? 'Off' : 'Unknown');
    const sessions = computed(() => Array.isArray(status.value.sessions) ? status.value.sessions : []);
    const owners = computed(() => [...new Set([status.value.owner_id, ...sessions.value.map(s => s.owner_id)].filter(Boolean))]);
    const names = ref(new Map());
    // Resolve only when the roster changes, not at every status poll. Use the
    // same cached, admin-only lookup as the full identity in session details.
    watch(() => JSON.stringify(owners.value), (_, __, onCleanup) => {
      let retired = false;
      onCleanup(() => { retired = true; });
      names.value = new Map();
      for (const id of owners.value) {
        lookupDiscordIdentity(id).then(user => {
          if (!retired && user && String(user.id) === id) names.value.set(id, user.display_name || user.username);
        });
      }
    });
    const ownerLabel = id => names.value.get(id) || (id ? 'Operator ' + (owners.value.indexOf(id) + 1) : 'Unknown operator');
    const stateLabel = state => state === 'quarantined' ? 'Needs review' : state ? state[0].toUpperCase() + state.slice(1) : 'Unknown';
    function appLabel(session) {
      if (attached.value) return session.application_provenance?.exe_basename || session.application_provenance?.wm_class || 'Existing desktop';
      return applicationProfiles.value.find(p => p.id === session.app)?.label || session.app || 'Application unknown';
    }
    const sessionTitle = computed(() => {
      const s = status.value;
      if (s.session_id) return appLabel(s);
      if (!adminReady.value) return loading.value ? 'Checking status…' : 'Status unavailable';
      if (s.state === 'quarantined') return 'Cleanup needs review';
      return s.state === 'unavailable' && !s.error ? 'No active session' : 'Session unavailable';
    });
    const elapsed = computed(() => {
      const start = Date.parse(status.value.started_at || '');
      const minutes = Math.floor(((adminReady.value ? now.value : checkedAt.value) - start) / 60000);
      if (!Number.isFinite(minutes) || minutes < 0 || !adminReady.value) return '';
      if (minutes < 1) return 'less than a minute';
      if (minutes < 60) return minutes + ' min';
      if (minutes < 1440) return Math.floor(minutes / 60) + ' h ' + minutes % 60 + ' min';
      return Math.floor(minutes / 1440) + ' d ' + Math.floor(minutes % 1440 / 60) + ' h';
    });
    const desktopLabel = computed(() => {
      const backend = status.value.backend;
      const platform = backend?.native_backend === 'hyprland' ? 'Hyprland' : ({ x11: 'X11', wayland: 'Wayland' })[backend?.platform];
      const target = ({ existing_session: 'Existing', isolated: 'Isolated' })[backend?.environment];
      return [platform, target].filter(Boolean).join(' · ') || 'Unknown';
    });
    const monitorLabel = computed(() => {
      const count = status.value.monitor_count;
      if (!adminReady.value) return 'Unknown';
      return Number.isInteger(count) && count >= 0 ? count + ' granted' : 'Not reported';
    });
    const inputLabel = computed(() => {
      const s = status.value, b = s.backend;
      if (!adminReady.value) return 'Not current';
      if (s.runtime_enabled === false) return 'Off';
      if (s.state === 'paused') return 'Paused';
      if (!s.available || s.state !== 'active' || !s.session_id) return 'Inactive';
      if (b?.input_blocker || s.monitor_count === 0 || s.input_admission?.state === 'refused' || b?.input_supported === false) return 'Blocked';
      if (s.runtime_enabled !== true || b?.input_supported !== true || s.input_admission?.state === 'pending'
        || ['inactive', 'not_checked', 'no_input_target', 'observation_required'].includes(b.readiness)) return 'Not confirmed';
      return 'Available';
    });
    const inputReady = computed(() => inputLabel.value === 'Available');
    const blockerLabel = computed(() => {
      const reason = status.value.backend?.input_blocker;
      return ({ fresh_observation_required: 'Odin needs a fresh view of the desktop.', session_not_active: 'This session is not active.',
        application_uid_mismatch: 'The app and desktop worker run as different users.', application_process_unreadable: 'Odin cannot inspect the app process.'
      })[reason] || 'Input blocked: ' + String(reason).replaceAll('_', ' ') + '.';
    });
    const accessibilityFresh = computed(() => {
      const checked = Date.parse(status.value.accessibility?.checked_at || '');
      return adminReady.value && Number.isFinite(checked) && now.value - checked < 15000 && now.value >= checked - 5000;
    });
    const accessibilityLabel = computed(() => accessibilityFresh.value
      ? enabledLabel(status.value.accessibility?.enabled) : 'Unknown / not current');
    const accessibilityDetail = computed(() => {
      if (!accessibilityFresh.value) return 'No current property read; unknown does not mean disabled.';
      if (status.value.accessibility?.reason === 'property_read') return 'Last checked: ' + status.value.accessibility.checked_at;
      return 'Property unavailable for this target. Isolated sessions, an unbound operator identity, an inactive accessibility service or an inaccessible session bus may prevent this read. Unknown does not mean disabled.';
    });
    const inputLimits = computed(() => Object.entries(status.value.input_limits || {})
      .filter(([, value]) => typeof value === 'number' && Number.isFinite(value))
      .map(([key, value]) => `${key}: ${value}`).join(', '));
    const scriptIdentity = computed(() => {
      const script = status.value.application_provenance?.script_identity;
      if (typeof script === 'string') return script;
      if (!script || typeof script !== 'object') return 'Not observed';
      return `${script.interpreter_basename || 'Unknown interpreter'}; argv digest ${script.argv_digest || 'not recorded'}; ${script.verified === true ? 'verified' : 'not verified'}`;
    });
    const applicationProfiles = computed(() => Array.isArray(status.value.application_profiles)
      ? status.value.application_profiles.filter(p => p && typeof p.id === 'string' && typeof p.label === 'string'
        && ['supported', 'capture_only'].includes(p.input)).slice(0, 16) : []);
    const restartSettings = computed(() => {
      const value = status.value.restart_required;
      if (Array.isArray(value)) return value.length ? value.join(', ') : 'None reported';
      return value === true ? 'Pending; restart required' : value === false ? 'None reported' : 'Unknown';
    });
    const freshness = computed(() => {
      const captured = Date.parse(frame.value?.captured_at || '');
      return Number.isFinite(captured) && now.value < captured + Math.min(10000, frame.value?.fresh_for_ms || 0)
        ? 'Fresh frame' : 'Stale frame — observe again before acting';
    });
    function clearFrame() {
      if (frameUrl.value) URL.revokeObjectURL(frameUrl.value);
      frameUrl.value = ''; frame.value = null;
    }
    function invalidate() {
      generation++; clearFrame(); artifact.value = null;
      adminReady.value = false;
      statusRequest?.abort(); statusRequest = null; loading.value = false;
      reconciliationAck.value = '';
      observing.value = false; exporting.value = false; downloading.value = false;
    }
    function current(g, t) { return active && g === generation && t === api.token; }
    function statusPath() {
      return '/api/computer' + (selectedSession.value ? '?session_id=' + encodeURIComponent(selectedSession.value) : '');
    }
    function selectSession(sessionId) {
      if (!authorized() || stopping.value || pausing.value || recovering.value || toggling.value) return;
      const row = sessions.value.find(session => session.session_id === sessionId);
      if (!row) return;
      invalidate(); selectedSession.value = sessionId; bindEmergencyTarget(row); refresh();
    }
    function clearSelection() {
      if (!active || stopping.value || pausing.value || recovering.value || toggling.value) return;
      invalidate(); selectedSession.value = ''; emergencyTarget = null; refresh();
    }
    function retireSelection() {
      if (hasSelection.value) selectedSession.value = null;
      emergencyTarget = null;
    }
    function bindEmergencyTarget(value) {
      // This binding is only a Stop destination, not fresh status or permission.
      emergencyTarget = selectedSession.value && selectedSession.value === value.session_id
        && Number.isInteger(value.session_generation) && value.session_generation >= 0
        ? { token: api.token, selection: { session_id: value.session_id, generation: value.session_generation } } : null;
    }
    function authorized() {
      // Method-level fence: retained details and an old token never authorize
      // operations, even before the timer detects a token change or stale read.
      return active && adminReady.value && checkedToken === api.token
        && Date.now() - checkedAt.value < 15000;
    }
    function fail(e, phase = 'mutation') {
      invalidate();
      pollingSuspended = true; remedy.value = '';
      const code = e.status || (e.name === 'AuthError' ? 401 : 0);
      // Permission loss retires private data; transient failures preserve only
      // the last accepted snapshot, explicitly labelled historical.
      if ([401, 403, 404].includes(code)) {
        checkedAt.value = 0; checkedToken = null;
        retireSelection();
        status.value = { available: false, state: 'unknown' };
      } else if (!checkedAt.value) {
        status.value = { available: false, state: code === 503 ? 'unavailable' : 'unknown' };
      }
      error.value = code === 401 || code === 403 || code === 404
        ? 'Access unavailable or revoked. Authenticate as a host administrator, then refresh.'
        : code === 410 ? 'Evidence or artifact expired. Observe or prepare the export again.'
          : phase === 'read' ? 'Status refresh failed. Last-known details are not current. No mutation was requested by this read.'
            : phase === 'acknowledged' ? 'The mutation was acknowledged, but status refresh failed. Refresh status independently; do not replay the change.'
              : 'Request failed; outcome unknown. Refresh status. No action was replayed.';
      // Only typed API diagnostics may replace the fallback; Vue interpolation
      // treats the bounded message as text, never executable HTML.
      if (phase === 'mutation' && ![401, 403, 404].includes(code) && typeof e.data?.code === 'string'
          && /^[a-z_]{1,64}$/.test(e.data.code) && typeof e.data?.error === 'string') {
        error.value = e.data.error.slice(0, 512);
        if (e.data.outcome === 'not_applied' && e.data.next_action === 'repair_provisioning'
            && typeof e.data.remedy === 'string') {
          error.value = 'Not applied (preflight rejection). ' + error.value;
          remedy.value = e.data.remedy.slice(0, 1024);
        }
      }
    }
    async function refresh() {
      if (loading.value || toggling.value || stopping.value || pausing.value || recovering.value || !active) return;
      const g = generation, t = api.token; loading.value = true; lastRefresh = Date.now();
      const request = new AbortController(); statusRequest = request;
      try {
        const value = await api.get(statusPath(), { signal: request.signal });
        if (!current(g, t)) return;
        acceptStatus(value);
      } catch (e) { if (current(g, t)) fail(e, 'read'); }
      finally { if (statusRequest === request) { statusRequest = null; loading.value = false; } }
    }
    function acceptStatus(value, completed = '') {
      if (!value || typeof value !== 'object' || typeof value.state !== 'string'
          || typeof value.available !== 'boolean') throw new Error('Invalid status');
      if ((status.value.session_id && status.value.session_id !== value.session_id)
          || (status.value.generation != null && status.value.generation !== value.generation)
          || (status.value.session_generation != null && status.value.session_generation !== value.session_generation)) invalidate();
      status.value = value; checkedAt.value = Date.now(); checkedToken = api.token;
      bindEmergencyTarget(value);
      // A readback for one completed operation cannot reauthorize the UI while
      // a different lifecycle mutation is still unresolved (e.g. Stop during a
      // hung Enable). A later independent refresh must reconcile that outcome.
      adminReady.value = !(toggling.value && completed !== 'toggle')
        && !(stopping.value && completed !== 'stop') && !(pausing.value && completed !== 'pause')
        && !(recovering.value && completed !== 'recovery');
      error.value = ''; remedy.value = ''; pollingSuspended = !adminReady.value;
    }
    async function setEnabled(enabled) {
      if (!authorized() || toggling.value || stopping.value || pausing.value || recovering.value) return;
      invalidate(); const g = generation, t = api.token; toggling.value = true;
      let acknowledged = false;
      try {
        await api.post('/api/computer/enabled', { enabled });
        acknowledged = true;
        if (!current(g, t)) return;
        // The mutation acknowledgement is not evidence of backend readiness.
        const value = await api.get(statusPath());
        if (current(g, t)) acceptStatus(value, 'toggle');
      } catch (e) { if (current(g, t)) fail(e, acknowledged ? 'acknowledged' : 'mutation'); }
      finally { toggling.value = false; }
    }
    async function control(operation) {
      // Stop is independent of Pause, reads, and the authority to access data.
      // Send only the exact token-bound target; the server validates its generation.
      if (!active || !['pause', 'stop'].includes(operation)
          || (operation === 'stop' ? stopping.value : pausing.value)) return;
      let selection = {};
      if (hasSelection.value) {
        selection = operation === 'stop'
          ? (emergencyTarget?.token === api.token ? emergencyTarget.selection : null)
          : (authorized() ? exactSelection() : null);
        if (!selection) {
          error.value = `${operation === 'stop' ? 'Stop' : 'Pause'} was not sent: no current target for the selected session. Refresh status or explicitly clear the selection.`;
          remedy.value = '';
          return;
        }
      }
      invalidate(); const g = generation, t = api.token;
      const busy = operation === 'stop' ? stopping : pausing; busy.value = true;
      let acknowledged = false;
      try {
        await api.post('/api/computer/' + operation, selection);
        acknowledged = true;
        if (current(g, t)) {
          // Stop intentionally returns state only. Read current lifecycle/session
          // metadata separately rather than erasing it or treating old data as live.
          const latest = await api.get(statusPath());
          if (current(g, t)) acceptStatus(latest, operation);
        }
      } catch (e) {
        if (!current(g, t)) return;
        fail(e, acknowledged ? 'acknowledged' : 'mutation');
        if (operation === 'stop' && selection.session_id && !acknowledged) {
          if (e.status === 409 && e.data?.code === 'stale_generation') {
            emergencyTarget = null;
            error.value = 'Stop was not applied: the selected session generation changed. Refresh status before trying again.';
          } else if (e.status === 404) {
            error.value = 'Stop could not be confirmed: the selected session is unavailable or no longer authorized. No other session was targeted.';
          }
        }
      }
      finally { busy.value = false; }
    }
    async function releaseOwnedInput() {
      if (!authorized() || recovering.value || status.value.backend?.native_backend !== 'hyprland') return;
      const selected = { session_id: status.value.session_id, generation: status.value.session_generation };
      if (!selected.session_id || !Number.isInteger(selected.generation)) return;
      invalidate(); const g = generation, t = api.token; recovering.value = true;
      try {
        const value = await api.post('/api/computer/release_owned_input', selected);
        if (current(g, t)) acceptStatus(value, 'recovery');
      } catch (e) { if (current(g, t)) fail(e, 'mutation'); }
      finally { recovering.value = false; }
    }
    async function recover() {
      return recoveryRequest(false);
    }
    async function reconcile() {
      return recoveryRequest(true);
    }
    async function recoveryRequest(acknowledge) {
      if (!authorized() || recovering.value || toggling.value || stopping.value || pausing.value || status.value.state !== 'quarantined') return;
      const selected = { session_id: status.value.session_id, generation: status.value.session_generation };
      if (!selected.session_id || !Number.isInteger(selected.generation)) return;
      if (acknowledge) {
        if (reconciliationAck.value !== 'ACKNOWLEDGE UNVERIFIED CLEANUP ' + selected.session_id) return;
        selected.acknowledgment = reconciliationAck.value;
      }
      const route = !acknowledge ? 'recover'
        : status.value.recovery?.reason === 'legacy_runtime_identity_missing' ? 'acknowledge_legacy' : 'reconcile';
      invalidate(); const g = generation, t = api.token; recovering.value = true;
      let acknowledged = false;
      try {
        const value = await api.post('/api/computer/' + route, selected);
        acknowledged = true;
        if (current(g, t)) acceptStatus(value, 'recovery');
      } catch (e) { if (current(g, t)) fail(e, acknowledged ? 'acknowledged' : 'mutation'); }
      finally { recovering.value = false; }
    }
    // Observe and Export act on exactly the session picked in Host sessions,
    // never a substitute; null while that selection is not yet confirmed.
    function exactSelection() {
      if (!hasSelection.value) return {};
      return selectedSession.value && status.value.session_id === selectedSession.value
        && Number.isInteger(status.value.session_generation)
        ? { session_id: selectedSession.value, generation: status.value.session_generation } : null;
    }
    async function observe() {
      const selection = exactSelection();
      if (!authorized() || observing.value || !status.value.available || !selection) return;
      clearFrame(); frameExpired.value = false;
      const g = generation, t = api.token; observing.value = true;
      try {
        const value = await api.post('/api/computer/observe', selection);
        if (!current(g, t)) return;
        if (!/^[A-Za-z0-9_-]{8,128}$/.test(value.frame?.evidence_id || '')) throw new Error('Invalid evidence');
        const blob = await api.getBlob('/api/computer/evidence/' + value.frame.evidence_id);
        if (!current(g, t)) return;
        if (!['image/png', 'image/jpeg'].includes(blob.type) || blob.size > 2097152 || !Number.isFinite(Date.parse(value.frame.expires_at)) || Date.parse(value.frame.expires_at) <= Date.now()) throw new Error('Invalid evidence');
        frame.value = value.frame; frameUrl.value = URL.createObjectURL(blob); error.value = '';
      } catch (e) { if (current(g, t)) fail(e); }
      finally { if (g === generation) observing.value = false; }
    }
    async function exportFile() {
      const selection = exactSelection();
      if (!authorized() || exporting.value || !status.value.available || !selection) return;
      artifact.value = null; const g = generation, t = api.token; exporting.value = true;
      try {
        const value = await api.post('/api/computer/export', { name: name.value, ...selection });
        if (current(g, t)) { artifact.value = value; error.value = ''; }
      } catch (e) { if (current(g, t)) fail(e); }
      finally { if (g === generation) exporting.value = false; }
    }
    async function download() {
      if (!authorized() || downloading.value || !artifact.value) return;
      const g = generation, t = api.token, selected = artifact.value; downloading.value = true;
      try {
        if (!/^[A-Za-z0-9_-]{8,128}$/.test(selected?.artifact_id || '')) throw new Error('Invalid export');
        const blob = await api.getBlob('/api/computer/download/' + selected.artifact_id);
        if (!current(g, t)) return;
        const url = URL.createObjectURL(blob), link = document.createElement('a');
        link.href = url; link.download = selected.name; link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      } catch (e) { if (current(g, t)) fail(e); }
      finally { if (g === generation) downloading.value = false; }
    }
    function start() {
      if (active) return;
      if (token !== api.token) {
        retireSelection();
        token = api.token; invalidate(); checkedAt.value = 0; checkedToken = null;
        status.value = { state: 'unknown', available: false }; error.value = ''; remedy.value = '';
      }
      active = true; refresh();
      timer = setInterval(() => {
        now.value = Date.now();
        if (token !== api.token) { retireSelection(); token = api.token; invalidate(); checkedAt.value = 0; checkedToken = null; error.value = ''; remedy.value = ''; status.value = { state: 'unknown', available: false }; }
        if (adminReady.value && now.value - checkedAt.value >= 15000) invalidate();
        if (frame.value && Date.parse(frame.value.expires_at) <= now.value) { clearFrame(); frameExpired.value = true; }
        if (artifact.value && Date.parse(artifact.value.expires_at) <= now.value) artifact.value = null;
        if (!pollingSuspended && now.value - lastRefresh >= 5000) refresh();
      }, 500);
    }
    function cleanup() { active = false; clearInterval(timer); timer = null; invalidate(); adminReady.value = false; }
    onMounted(start); onActivated(start); onDeactivated(cleanup); onUnmounted(cleanup);
    return { status, checkedAt, remedy, loading, observing, stopping, pausing, exporting, downloading, error, frame, frameUrl, frameExpired, freshness, name, artifact, refresh, selectSession, hasSelection, clearSelection, control, observe, clearFrame, exportFile, download, toggling, adminReady, enabledLabel, restartSettings, setEnabled, recovering, recover, reconcile, releaseOwnedInput, reconciliationAck, applicationProfiles, attached, scriptIdentity, inputLimits, accessibilityLabel, accessibilityDetail,
      authorized, configured, switchOn, powerLabel, sessions, ownerLabel, stateLabel, appLabel, sessionTitle, elapsed, desktopLabel, monitorLabel, inputLabel, inputReady, blockerLabel };
  },
};
