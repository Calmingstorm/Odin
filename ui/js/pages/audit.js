/**
 * Odin Management UI — Audit Page
 * Searchable tool execution audit log with filters and pagination
 */
import { api } from '../api.js';
import { formatTs, truncateBlock } from '../utils.js';
import { computed, onMounted, ref } from 'vue';
import { DiscordIdentity } from '../discord-identity.js';


export default {
  components: { DiscordIdentity },
  template: `
    <div class="p-6 page-fade-in">
      <div class="flex items-center justify-between mb-4 flex-wrap gap-2">
        <h1 class="text-xl font-semibold">Audit Log</h1>
        <div class="flex items-center gap-2">
          <button @click="verifyIntegrity" class="btn btn-ghost text-xs" :disabled="verifying">
            {{ verifying ? 'Verifying...' : 'Verify integrity' }}
          </button>
          <button @click="fetchAudit" class="btn btn-ghost text-xs" :disabled="loading">
            {{ loading ? 'Loading...' : 'Refresh' }}
          </button>
        </div>
      </div>

      <!-- Tamper-evidence result (audit 7.2): the HMAC chain verifier has
           existed since v3.49.0 with no operator surface. Every state is
           rendered honestly — disabled signing and the permanent
           pre-enablement unsigned prefix are facts, not alarms. -->
      <div v-if="verifyError" class="hm-card mb-4 border-red-900">
        <p class="text-red-400 text-sm text-break">Verification failed: {{ verifyError }}</p>
      </div>
      <div v-else-if="verifyResult && verifyResult.not_enabled" class="hm-card mb-4">
        <p class="text-xs text-gray-400">Tamper-evidence is not enabled — no signing key is configured, so the chain cannot be verified.</p>
      </div>
      <div v-else-if="verifyResult" class="hm-card mb-4 text-break" :class="verifyResult.valid ? 'audit-verify-ok' : 'border-red-900'">
        <p v-if="verifyResult.valid" class="text-sm audit-verify-valid">
          Chain valid — {{ verifyResult.verified }} signed entr{{ verifyResult.verified === 1 ? 'y' : 'ies' }} verified across {{ (verifyResult.segments || []).length }} retained file{{ (verifyResult.segments || []).length === 1 ? '' : 's' }}.
        </p>
        <p v-else class="text-sm text-red-400">
          Chain INVALID — problem in {{ verifyResult.first_bad_file }}{{ verifyResult.first_bad ? ' at line ' + verifyResult.first_bad : '' }}.
        </p>
        <p v-if="verifyResult.unsigned_prefix > 0" class="text-xs text-gray-500 mt-1">
          {{ verifyResult.unsigned_prefix.toLocaleString() }} older entries predate signing and are permanently unsigned — expected, not tampering.
        </p>
        <ul v-if="verifyResult.segments && verifyResult.segments.length" class="text-xs mt-2 space-y-1">
          <li v-for="seg in verifyResult.segments" :key="seg.file" :class="segmentOk(seg) ? 'text-gray-400' : 'text-red-400'">
            <span class="font-mono">{{ seg.file }}</span>{{ seg.position === 0 ? ' (current)' : '' }}: {{ segmentText(seg) }}
          </li>
        </ul>
        <p class="text-xs text-gray-500 mt-1">
          Each file is verified on its own from its first entry. Files already removed by rotation, or deleted by hand from the oldest end, cannot be detected.
        </p>
      </div>

      <!-- Filters -->
      <div class="hm-card mb-4">
        <div class="grid grid-cols-1 md:grid-cols-4 gap-3">
          <div>
            <label class="text-gray-400 text-xs block mb-1">Tool
            <input v-model="filters.tool" type="text" class="hm-input"
                   placeholder="e.g. run_command" @keyup.enter="fetchAudit" />
            </label>
          </div>
          <div>
            <label class="text-gray-400 text-xs block mb-1">User
            <input v-model="filters.user" type="text" class="hm-input"
                   placeholder="User ID or name" @keyup.enter="fetchAudit" />
            </label>
          </div>
          <div>
            <label class="text-gray-400 text-xs block mb-1">Keyword
            <input v-model="filters.keyword" type="text" class="hm-input"
                   placeholder="Search in output..." @keyup.enter="fetchAudit" />
            </label>
          </div>
          <div>
            <label class="text-gray-400 text-xs block mb-1">Date
            <input v-model="filters.date" type="date" class="hm-input" @change="fetchAudit" />
            </label>
          </div>
        </div>
        <div class="flex gap-2 mt-3">
          <button @click="fetchAudit" class="btn btn-primary text-xs">Search</button>
          <button @click="clearFilters" class="btn btn-ghost text-xs">Clear Filters</button>
          <div class="flex-1"></div>
          <div class="flex items-center gap-2">
            <label class="text-gray-400 text-xs">Limit:
            <select v-model="filters.limit" class="hm-input" style="width:auto;min-width:70px;" @change="fetchAudit">
              <option :value="25">25</option>
              <option :value="50">50</option>
              <option :value="100">100</option>
              <option :value="200">200</option>
            </select>
            </label>
          </div>
        </div>
      </div>

      <!-- Results -->
      <div v-if="loading && entries.length === 0" class="space-y-2">
        <div v-for="n in 5" :key="n" class="skeleton skeleton-row"></div>
      </div>
      <div v-else-if="error" class="hm-card border-red-900 error-state" role="alert">
        <span class="error-icon" aria-hidden="true"><odin-icon name="warning" :size="21" /></span>
        <p class="text-red-400">{{ error }}</p>
        <button @click="fetchAudit" class="btn btn-ghost text-xs">Retry</button>
      </div>
      <div v-else-if="entries.length === 0" class="hm-card empty-state">
        <span class="empty-state-icon"><odin-icon name="file" :size="23" /></span>
        <span class="empty-state-text">No audit entries found</span>
        <span class="empty-state-hint">Try adjusting your filters or wait for tool executions to appear</span>
      </div>
      <div v-else>
        <div class="text-xs text-gray-500 mb-2">Showing {{ entries.length }} entries</div>
        <div class="table-responsive">
        <table class="hm-table">
          <thead>
            <tr>
              <th>Timestamp</th>
              <th>Tool</th>
              <th class="mobile-hide">User</th>
              <th class="mobile-hide">Host</th>
              <th class="mobile-hide">Duration</th>
              <th>Status</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="(e, i) in entries" :key="i">
            <tr @click="toggleExpand(i)" @keydown.enter="toggleExpand(i)" @keydown.space.prevent="toggleExpand(i)"
                role="button" tabindex="0" :aria-expanded="expandedIdx === i" style="cursor:pointer;"
                :class="expandedIdx === i ? 'bg-gray-800/50' : ''">
              <td class="text-xs text-gray-400 font-mono whitespace-nowrap">{{ formatTs(e.timestamp) }}</td>
              <td class="font-mono text-xs">{{ entryLabel(e) }}</td>
              <td class="text-xs text-gray-400 mobile-hide"><discord-identity v-if="e.user_id" :user-id="e.user_id" :fallback-label="entryUser(e)" />{{ !e.user_id ? (entryUser(e) || '—') : '' }}</td>
              <td class="text-xs text-gray-400 font-mono mobile-hide">{{ entryHost(e) || '—' }}</td>
              <td class="text-xs text-gray-400 mobile-hide">
                {{ e.duration ? (e.duration < 1 ? (e.duration * 1000).toFixed(0) + 'ms' : e.duration.toFixed(1) + 's')
                   : e.execution_time_ms != null ? (e.execution_time_ms < 1000 ? e.execution_time_ms + 'ms' : (e.execution_time_ms / 1000).toFixed(1) + 's')
                   : '—' }}
              </td>
              <td>
                <span v-if="e.error" class="badge badge-danger">error</span>
                <span v-if="e.failure && e.failure.class" class="badge badge-warning" :title="e.failure.subclass">{{ e.failure.class }}</span>
                <span v-if="!e.error" class="badge badge-success">ok</span>
              </td>
            </tr>
            <!-- Inline expanded detail: renders directly under the clicked row -->
            <tr v-if="expandedIdx === i">
              <td colspan="6" class="!p-0">
                <div class="m-2 hm-card">
          <div class="flex items-center justify-between mb-2">
            <span class="text-sm font-medium font-mono">{{ entryLabel(entries[expandedIdx]) }}</span>
            <button @click="expandedIdx = null" class="btn btn-ghost text-xs">Close</button>
          </div>

          <div v-if="entries[expandedIdx].input || entries[expandedIdx].tool_input" class="mb-3">
            <div class="text-gray-400 text-xs mb-1">Input</div>
            <pre class="p-2 rounded bg-gray-900 text-xs text-gray-300 overflow-x-auto font-mono max-h-40 overflow-y-auto">{{ formatDetail(entries[expandedIdx].input || entries[expandedIdx].tool_input) }}</pre>
          </div>

          <div v-if="entryOutput(entries[expandedIdx])">
            <div class="text-gray-400 text-xs mb-1">Output</div>
            <pre class="p-2 rounded bg-gray-900 text-xs text-gray-300 overflow-x-auto font-mono max-h-60 overflow-y-auto whitespace-pre-wrap break-all">{{ truncateBlock(formatDetail(entryOutput(entries[expandedIdx])), 5000) }}</pre>
          </div>

          <div v-if="entries[expandedIdx].error" class="mt-2">
            <div class="text-red-400 text-xs mb-1">Error</div>
            <pre class="p-2 rounded bg-red-950/30 text-xs text-red-300 overflow-x-auto font-mono">{{ entries[expandedIdx].error }}</pre>
          </div>

          <div v-if="entries[expandedIdx].failure" class="mt-2 text-xs text-gray-500">
            Failure class: <span class="badge badge-warning">{{ entries[expandedIdx].failure.class }}</span>
            <span class="ml-1">{{ entries[expandedIdx].failure.subclass }}</span>
            <span class="ml-1 text-gray-600">rule {{ entries[expandedIdx].failure.matched_rule || '\u2014' }},
              confidence {{ entries[expandedIdx].failure.confidence }}</span>
          </div>
                </div>
              </td>
            </tr>
            </template>
          </tbody>
        </table>
        </div>

      </div>
    </div>`,

  setup() {
    const entries = ref([]);
    const loading = ref(true);
    const error = ref(null);
    const expandedIdx = ref(null);

    const filters = ref({
      tool: '',
      user: '',
      keyword: '',
      date: '',
      limit: 50,
    });

    function formatDetail(obj) {
      if (!obj) return '';
      if (typeof obj === 'string') return obj;
      try {
        return JSON.stringify(obj, null, 2);
      } catch {
        return String(obj);
      }
    }

    function toggleExpand(idx) {
      expandedIdx.value = expandedIdx.value === idx ? null : idx;
    }

    function clearFilters() {
      filters.value = { tool: '', user: '', keyword: '', date: '', limit: 50 };
      fetchAudit();
    }

    // Rapid filter changes fire overlapping requests; without ownership the
    // OLDER response can land last and render rows that do not match the
    // current filters (audit 6.2). Only the newest request may commit.
    let fetchEpoch = 0;

    const verifying = ref(false);
    const verifyResult = ref(null);
    const verifyError = ref(null);

    async function verifyIntegrity() {
      verifying.value = true;
      verifyError.value = null;
      try {
        verifyResult.value = await api.get('/api/audit/verify');
      } catch (e) {
        // 409 carries the verifier's structured verdict. Availability is
        // independent of validity: a broken chain commonly has a diagnostic
        // error string and must never be softened into "not enabled" copy.
        if (e.status === 409 && e.data && typeof e.data === 'object') {
          verifyResult.value = e.data.availability === 'not_enabled'
            ? { ...e.data, not_enabled: true }
            : e.data;
        } else {
          verifyResult.value = null;
          verifyError.value = e.message || 'verification request failed';
        }
      }
      verifying.value = false;
    }

    function segmentOk(seg) {
      return seg.status === 'verified' || seg.status === 'unsigned';
    }

    function segmentText(seg) {
      const n = (value) => Number(value || 0).toLocaleString();
      if (seg.status === 'verified') {
        if (!seg.total) return 'no entries yet';
        const prefix = seg.unsigned_prefix > 0 ? `; ${n(seg.unsigned_prefix)} older entries predate signing` : '';
        return `verified — ${n(seg.verified)} signed entries${prefix}`;
      }
      if (seg.status === 'unsigned') return 'no signatures — written before signing was enabled, so it cannot be verified';
      if (seg.status === 'unreadable') return `could not be read (${seg.error || 'error'})`;
      if (seg.status === 'missing') return 'missing — newer and older files exist, but this one does not';
      const before = `${n(seg.verified)} entries verified before it; later lines not checked`;
      if (seg.reason === 'hmac_mismatch') return `break at line ${seg.first_bad} — entry altered, reordered, or signed with a different key; ${before}`;
      if (seg.reason === 'signing_gap') return 'no signatures although older files are signed — signing was switched off for this period, or signatures were removed';
      if (seg.reason === 'unsigned_after_signed') return `break at line ${seg.first_bad} — unsigned entry after signed ones (signing was switched off, or a line was inserted); ${before}`;
      return `break at line ${seg.first_bad} — not a valid audit entry; ${before}`;
    }

    // Read the fields the audit logger writes (result_summary, detail, user_name,
    // tool_input.host, method + path); keep the older names as fallbacks.
    function entryLabel(e) {
      if (e.tool_name || e.tool) return e.tool_name || e.tool;
      if (e.type === 'web_action' && e.method && e.path) return `${e.method} ${e.path}`;
      return '—';
    }

    function entryUser(e) {
      return e.user_name || e.user || e.actor || '';
    }

    function entryHost(e) {
      if (e.host) return e.host;
      const input = e.tool_input;
      return input && typeof input === 'object' && typeof input.host === 'string' ? input.host : '';
    }

    function entryOutput(e) {
      return e.result_summary || e.detail || e.output || e.result || '';
    }

    async function fetchAudit() {
      const epoch = ++fetchEpoch;
      loading.value = true;
      error.value = null;
      expandedIdx.value = null;
      try {
        const params = new URLSearchParams();
        if (filters.value.tool) params.set('tool', filters.value.tool);
        if (filters.value.user) params.set('user', filters.value.user);
        if (filters.value.keyword) params.set('q', filters.value.keyword);
        if (filters.value.date) params.set('date', filters.value.date);
        params.set('limit', String(filters.value.limit));
        const qs = params.toString();
        const data = await api.get(`/api/audit${qs ? '?' + qs : ''}`);
        if (epoch !== fetchEpoch) return; // a newer request owns the view
        entries.value = Array.isArray(data) ? data : [];
      } catch (e) {
        if (epoch !== fetchEpoch) return;
        error.value = e.message;
      }
      if (epoch === fetchEpoch) loading.value = false;
    }

    onMounted(() => { fetchAudit(); });

    return {
      entries, loading, error, expandedIdx, filters,
      formatTs, formatDetail, truncateBlock, toggleExpand, clearFilters, fetchAudit,
      entryLabel, entryUser, entryHost, entryOutput,
      verifying, verifyResult, verifyError, verifyIntegrity, segmentOk, segmentText,
    };
  },
};
