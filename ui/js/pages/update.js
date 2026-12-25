import { api } from '../api.js';
import { confirmDialog } from '../confirm.js';
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';

const ACTIVE = ['checking', 'downloading', 'installing', 'restarting', 'rolling_back'];
const FINAL_PROBLEMS = ['failed', 'rolled_back', 'interrupted'];
const STEPS = {
  package: [
    ['checking', 'Check the release'],
    ['downloading', "Download it and check it against GitHub's SHA-256"],
    ['installing', 'Install it with apt'],
    ['restarting', 'Restart Odin and confirm he stays up'],
  ],
  git: [
    ['installing', 'Fetch the release and install its dependencies'],
    ['restarting', 'Restart Odin'],
  ],
};
const INSTALL_LABELS = {
  git: 'Git checkout', package: '.deb package', docker: 'Docker', other: 'Other',
};
const POLL_MS = 2000;
const GIVE_UP_MS = 20 * 60 * 1000;
const RECENT_MS = 24 * 60 * 60 * 1000;

function asTag(version) {
  const text = String(version || '').replace(/^v/, '');
  return text ? `v${text}` : '';
}

function hasId(id) {
  return typeof id === 'string' && id.trim() !== '';
}

export default {
  setup() {
    const current = ref('');
    const latest = ref('');
    const updateAvailable = ref(false);
    const changelog = ref('');
    const releaseUrl = ref('');
    const installType = ref('');
    const canApply = ref(false);
    const applyBlocker = ref('');
    const manual = ref(null);
    const checking = ref(false);
    const applying = ref(false);
    const error = ref(null);
    const checkDone = ref(false);
    const progress = ref(null);
    const unreachable = ref(false);
    const gaveUp = ref(false);
    const statusUnknown = ref(false);
    const lookingForId = ref(false);
    const sessionLost = ref(false);
    const refused = ref(false);
    let followId = null;
    let timer = null;
    let unconfirmedSince = null;
    let sawUnmatchedStatus = false;
    let stopped = false;

    const installLabel = computed(() => INSTALL_LABELS[installType.value] || '');
    const updating = computed(() => !statusUnknown.value && (lookingForId.value
      || ACTIVE.includes(progress.value?.state)));
    const finishedOk = computed(() => !!progress.value && progress.value.state === 'done');
    const steps = computed(() => STEPS[installType.value] || STEPS.package);
    const stepIndex = computed(() => {
      const state = progress.value?.state;
      if (state === 'rolling_back') return steps.value.length;
      return steps.value.findIndex(step => step[0] === state);
    });
    const progressTitle = computed(() => {
      const record = progress.value || {};
      const target = asTag(record.target);
      if (statusUnknown.value) return target ? `Last reported status for ${target}` : 'Last reported update status';
      switch (record.state) {
        case 'done': return `Updated to ${target}`;
        case 'rolled_back': return `Update failed; Odin ${asTag(record.previous)} was put back`;
        case 'failed': return 'Update failed';
        case 'interrupted': return 'Update interrupted';
        case 'rolling_back': return `Putting Odin ${asTag(record.previous)} back`;
        default: return target ? `Updating to ${target}` : 'Updating';
      }
    });
    const progressMessage = computed(() => progress.value?.message || '');
    const logText = computed(() => (progress.value?.log_tail || []).join('\n'));
    const progressProblem = computed(
      () => !!progress.value && FINAL_PROBLEMS.includes(progress.value.state));
    const showManual = computed(() => !!manual.value && !finishedOk.value && (gaveUp.value || statusUnknown.value || (
      !updating.value && (progressProblem.value || refused.value
                          || (updateAvailable.value && !canApply.value)))));
    const manualText = computed(() => (manual.value?.commands || []).join('\n'));

    function stepMark(index) {
      if (index < stepIndex.value) return '✓';
      if (index === stepIndex.value) return '…';
      return '·';
    }

    function stepClass(index) {
      if (index < stepIndex.value) return 'text-green-400';
      if (index === stepIndex.value) return 'text-gray-100';
      return 'text-gray-500';
    }

    function schedule() {
      if (stopped) return;
      clearTimeout(timer);
      timer = setTimeout(pollOnce, POLL_MS);
    }

    function waitForStatus(unmatched) {
      // A reachable server isn't proof that the transaction is still visible.
      // Outages and unmatched reports share the same deadline until a match.
      const now = Date.now();
      unconfirmedSince ??= now;
      sawUnmatchedStatus ||= unmatched;
      if (now - unconfirmedSince >= GIVE_UP_MS) {
        statusUnknown.value = sawUnmatchedStatus;
        gaveUp.value = !sawUnmatchedStatus;
        return;
      }
      schedule();
    }

    async function pollOnce() {
      if (stopped || statusUnknown.value || gaveUp.value) return;
      clearTimeout(timer);
      try {
        const data = await api.get('/api/update/status');
        if (stopped || statusUnknown.value) return;
        unreachable.value = false;
        if (data.install_type) installType.value = data.install_type;
        if (data.current) current.value = data.current;
        const record = data.update;
        const state = record?.state;
        const active = ACTIVE.includes(state);
        const problem = FINAL_PROBLEMS.includes(state);
        if (!followId && active) {
          if (hasId(record.id)) followId = record.id;
          else lookingForId.value = true;
        }
        if (followId) {
          if (record?.id !== followId || !(active || problem || state === 'done')) {
            waitForStatus(true);
            return;
          }
          lookingForId.value = false;
          unconfirmedSince = null;
          sawUnmatchedStatus = false;
          progress.value = record;
          if (data.manual) manual.value = data.manual;
          if (state === 'done') timer = setTimeout(() => location.reload(), 2500);
          else if (active) schedule();
        } else if (lookingForId.value) {
          waitForStatus(true);
        } else {
          // A finished update from before this visit: only recent problems show.
          const finished = Date.parse(record?.finished_at || '');
          if (problem && finished && Date.now() - finished < RECENT_MS) {
            progress.value = record;
            if (data.manual) manual.value = data.manual;
          }
        }
      } catch (e) {
        if (stopped || statusUnknown.value) return;
        if (e?.name === 'AuthError') {
          sessionLost.value = true;
          return;
        }
        if (e?.name === 'ApiError' && ![502, 503, 504].includes(e.status)) {
          error.value = e.message;
          return;
        }
        // Odin is down while he restarts, or a proxy answers for him.
        unreachable.value = true;
        waitForStatus(false);
      }
    }

    async function checkUpdate(force = false) {
      checking.value = true;
      error.value = null;
      checkDone.value = false;
      try {
        const data = await api.get(force ? '/api/update/check?refresh=1' : '/api/update/check');
        current.value = data.current || '';
        latest.value = data.latest || '';
        updateAvailable.value = data.update_available || false;
        changelog.value = data.changelog || '';
        releaseUrl.value = data.release_url || '';
        installType.value = data.install_type || installType.value;
        canApply.value = !!data.can_apply;
        applyBlocker.value = data.apply_blocker || '';
        if (data.manual && !progressProblem.value) manual.value = data.manual;
        if (data.error) error.value = data.error;
        checkDone.value = true;
      } catch (e) {
        error.value = e.message;
        const data = e?.data || {};
        if (data.current) current.value = data.current;
        if (data.install_type) installType.value = data.install_type;
      } finally {
        checking.value = false;
      }
    }

    async function applyUpdate() {
      const ok = await confirmDialog({
        title: 'Update & restart',
        message: 'Update Odin and restart? Active tasks will be interrupted.',
        confirmLabel: 'Update & Restart',
        danger: true,
      });
      if (ok) await startUpdate();
    }

    async function startUpdate() {
      if (applying.value || updating.value || statusUnknown.value) return;
      applying.value = true;
      error.value = null;
      gaveUp.value = false;
      refused.value = false;
      try {
        const data = await api.post('/api/update/apply', { version: 'latest' });
        if (stopped) return;
        if (!hasId(data.request_id)) {
          clearTimeout(timer);
          statusUnknown.value = true;
          return;
        }
        followId = data.request_id;
        unconfirmedSince = null;
        sawUnmatchedStatus = false;
        progress.value = {
          state: installType.value === 'git' ? 'installing' : 'checking',
          target: data.version || latest.value,
          previous: current.value,
          message: data.message || '',
        };
        schedule();
      } catch (e) {
        error.value = e.message;
        if (e?.data?.manual) {
          manual.value = e.data.manual;
          refused.value = true;
        }
      } finally {
        applying.value = false;
      }
    }

    async function load() {
      await pollOnce();
      await checkUpdate();
    }

    onMounted(load);
    onBeforeUnmount(() => {
      stopped = true;
      clearTimeout(timer);
    });

    return { current, latest, updateAvailable, changelog, releaseUrl, installLabel, canApply,
             applyBlocker, manual, manualText, checking, applying, error, checkDone, progress,
             updating, finishedOk, steps, stepMark, stepClass, progressTitle, progressMessage,
             progressProblem, logText, showManual, unreachable, gaveUp, statusUnknown, lookingForId, sessionLost,
             checkUpdate, applyUpdate, startUpdate, pollOnce };
  },
  template: `
  <div class="p-6 space-y-6 max-w-2xl">
    <div>
      <h2 class="text-lg font-semibold mb-1">Updates</h2>
      <p class="text-gray-400 text-sm">Check for new Odin releases and install them.</p>
    </div>

    <!-- Current version -->
    <div class="hm-card">
      <div class="flex items-center justify-between gap-4">
        <div>
          <span class="text-gray-400 text-sm">Current version</span>
          <p class="text-lg font-mono font-semibold">{{ current || '...' }}</p>
          <p v-if="installLabel" class="text-gray-500 text-xs mt-1">Installed as: {{ installLabel }}</p>
        </div>
        <button @click="checkUpdate(true)" :disabled="checking || updating" class="btn btn-ghost">
          <span v-if="checking" class="spinner" style="width:14px;height:14px;border-width:2px;"></span>
          {{ checking ? 'Checking...' : 'Check for updates' }}
        </button>
      </div>
    </div>

    <!-- Update in progress, or how it ended -->
    <div v-if="progress" class="hm-card" :class="progressProblem ? 'border-red-500/30' : (finishedOk ? 'border-green-500/30' : 'border-blue-500/30')">
      <div class="flex items-center gap-2 mb-3">
        <span v-if="updating || finishedOk" class="spinner" style="width:14px;height:14px;border-width:2px;"></span>
        <span class="font-medium">{{ progressTitle }}</span>
      </div>
      <ol v-if="updating" class="space-y-1 text-sm mb-3">
        <li v-for="(step, index) in steps" :key="step[0]" class="flex items-center gap-2" :class="stepClass(index)">
          <span class="w-4 text-center">{{ stepMark(index) }}</span>
          <span>{{ step[1] }}</span>
        </li>
      </ol>
      <p v-if="progressMessage" class="text-sm text-gray-300 text-break">{{ progressMessage }}</p>
      <p v-if="finishedOk" class="text-sm text-green-400 mt-2">This page reloads into the new version.</p>
      <p v-if="unreachable && !gaveUp && !statusUnknown" class="text-sm text-gray-400 mt-2">Odin is restarting. This page keeps checking and continues when he is back.</p>
      <p v-if="gaveUp" class="text-sm text-red-400 mt-2">Odin has not answered for 20 minutes. Check the machine, or update by hand with the commands below.</p>
      <p v-if="sessionLost" class="text-sm text-yellow-400 mt-2">Your session ended while Odin restarted. Log in again to see how the update finished.</p>
      <pre v-if="logText && !finishedOk" class="mt-3 p-2 rounded bg-gray-900 text-xs text-gray-300 overflow-x-auto font-mono max-h-60 overflow-y-auto whitespace-pre-wrap text-break">{{ logText }}</pre>
    </div>

    <div v-if="lookingForId && !statusUnknown" class="hm-card border-blue-500/30">
      <p class="text-gray-300 text-sm">An update was reported without a request ID. Waiting for identifiable status.</p>
    </div>
    <div v-if="statusUnknown" class="hm-card border-yellow-500/30">
      <p class="text-yellow-400 text-sm">Could not confirm how this update finished. Check Odin's version and update status before trying again.</p>
    </div>

    <!-- Update available -->
    <div v-if="checkDone && updateAvailable && !updating && !finishedOk && !statusUnknown" class="hm-card border-blue-500/30">
      <div class="flex items-center gap-2 mb-3">
        <span class="w-2 h-2 bg-blue-400 rounded-full"></span>
        <span class="font-medium">Update available: {{ latest }}</span>
      </div>
      <div v-if="changelog" class="bg-gray-900 rounded-lg p-4 text-sm text-gray-300 mb-4 max-h-64 overflow-y-auto whitespace-pre-wrap">{{ changelog }}</div>
      <button v-if="canApply" @click="applyUpdate" :disabled="applying" class="btn btn-primary">
        <span v-if="applying" class="spinner" style="width:14px;height:14px;border-width:2px;"></span>
        {{ applying ? 'Starting...' : 'Update & Restart' }}
      </button>
      <p v-else-if="applyBlocker" class="text-sm text-gray-400 text-break">{{ applyBlocker }}</p>
    </div>

    <!-- Manual steps -->
    <div v-if="showManual" class="hm-card">
      <p class="text-sm text-gray-300 mb-2">{{ manual.note }}</p>
      <pre class="p-2 rounded bg-gray-900 text-xs text-gray-300 overflow-x-auto font-mono whitespace-pre-wrap text-break">{{ manualText }}</pre>
      <a v-if="releaseUrl" :href="releaseUrl" target="_blank" rel="noopener noreferrer" class="text-sm text-blue-400 mt-2 inline-block">Release notes on GitHub</a>
    </div>

    <!-- No update -->
    <div v-if="checkDone && !updateAvailable && !error && !progressProblem && !statusUnknown" class="hm-card">
      <div class="flex items-center gap-2">
        <span class="w-2 h-2 bg-green-400 rounded-full"></span>
        <span class="text-gray-300">You're running the latest version.</span>
      </div>
    </div>

    <!-- Error -->
    <div v-if="error" class="hm-card border-red-500/30">
      <p class="text-red-400 text-sm text-break">{{ error }}</p>
    </div>
  </div>
  `,
};
