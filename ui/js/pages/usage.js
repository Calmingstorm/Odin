/* Persistent Usage & Activity. No content, user, actor, or channel leaderboards. */
import { api } from '../api.js';
import { fmtNum, pieces } from '../utils.js';
import { computed, onActivated, onDeactivated, onMounted, onUnmounted, ref } from 'vue';

export function fmtDuration(ms) {
  const value = Number(ms);
  if (!Number.isFinite(value) || value <= 0) return '—';
  if (value < 1000) return `${Math.round(value)} ms`;
  if (value < 60000) return `${(value / 1000).toFixed(1)} s`;
  if (value < 3600000) return `${(value / 60000).toFixed(1)} min`;
  return `${(value / 3600000).toFixed(1)} h`;
}

function tokenLabel(bucket) {
  if (!bucket) return '0';
  return `${bucket.approximate ? '~' : ''}${fmtNum(bucket.total || 0)}`;
}

function reasoningTokenLabel(value, unknownGenerations = 0) {
  if (value == null) return 'Unknown';
  const total = fmtNum(value);
  return Number(unknownGenerations) > 0 ? `${total} known (partial)` : total;
}

export default {
  template: `
    <div class="p-6 page-fade-in" role="region" aria-label="Usage and Activity">
      <div class="flex flex-wrap items-center justify-between gap-3 mb-4">
        <div>
          <h2 class="text-lg font-semibold text-slate-200">Usage &amp; Activity</h2>
          <p class="text-xs text-slate-500 mt-1">Persistent statistics from settled trajectories and the read-only audit index.</p>
        </div>
        <div class="flex gap-1" aria-label="Statistics range">
          <button v-for="r in ranges" :key="r.key" class="btn text-xs"
                  :class="range === r.key ? 'btn-primary' : 'btn-ghost'"
                  @click="selectRange(r.key)">{{ r.label }}</button>
        </div>
      </div>

      <div v-if="loading" class="usage-summary space-y-4" role="status" aria-label="Loading usage data">
        <div class="usage-totals gap-3">
          <div v-for="n in 6" :key="n" class="hm-card"><div class="skeleton skeleton-stat"></div></div>
        </div>
      </div>

      <div v-else-if="error && !hasData" class="hm-card border-red-900 error-state" role="alert">
        <span class="error-icon" aria-hidden="true"><odin-icon name="warning" :size="21" /></span>
        <p class="text-red-400">{{ error }}</p>
        <button @click="retry" class="btn btn-ghost text-xs">Retry</button>
      </div>

      <div v-else>
        <div v-if="error && hasData" class="hm-card border-amber-900 mb-3" role="status" aria-live="polite">
          <p class="text-amber-400 text-sm text-break">Last refresh failed: {{ error }} — showing the last successful response.</p>
        </div>
        <div v-if="data.coverage && !data.coverage.backfill_complete" class="hm-card border-amber-900 mb-3" role="status">
          <p class="text-amber-300 text-sm">Historical indexing is still running. Recent data appears first; all-time totals are incomplete.</p>
          <p class="text-xs text-slate-500 mt-1">{{ data.coverage.sources_complete }} / {{ data.coverage.sources_indexed }} sources complete · {{ data.coverage.malformed_rows_skipped }} malformed rows skipped</p>
        </div>
        <div v-if="isStale" class="hm-card border-amber-900 mb-3 text-sm text-amber-300" role="status">
          Statistics are stale. Last successful receipt was more than 30 seconds ago.
        </div>

        <section class="usage-summary" aria-labelledby="usage-work-heading">
          <h3 id="usage-work-heading" class="text-sm font-semibold text-slate-300 mb-2">How much work happened</h3>
          <div class="usage-totals gap-3 mb-5">
            <div class="hm-card stat-card text-center"><div class="text-2xl font-bold text-white">{{ fmtNum(work.settled_turns) }}</div><div class="text-xs text-slate-400 mt-1">Settled turns</div></div>
            <div class="hm-card stat-card text-center"><div class="text-2xl font-bold text-white">{{ fmtNum(work.accepted_generations) }}</div><div class="text-xs text-slate-400 mt-1">Accepted generations</div></div>
            <div class="hm-card stat-card text-center"><div class="text-2xl font-bold text-white">{{ tokenLabel(work.input_tokens) }}</div><div class="text-xs text-slate-400 mt-1">Input processed</div></div>
            <div class="hm-card stat-card text-center"><div class="text-2xl font-bold text-white">{{ tokenLabel(work.output_tokens) }}</div><div class="text-xs text-slate-400 mt-1">Output generated</div></div>
            <div class="hm-card stat-card text-center"><div class="text-2xl font-bold text-white">{{ reasoningTokenLabel(work.reasoning_tokens, work.reasoning_unknown_generations) }}</div><div class="text-xs text-slate-400 mt-1">Reasoning tokens (subset of output)</div></div>
            <div class="hm-card stat-card text-center"><div class="text-2xl font-bold text-white" :title="work.recorded_processing_ms == null ? 'Not recorded' : null">{{ fmtDuration(work.recorded_processing_ms) }}</div><div class="text-xs text-slate-400 mt-1">Recorded processing</div></div>
          </div>
          <div class="hm-card mb-5 text-xs text-slate-400" v-if="work.input_tokens">
            Input provenance: {{ fmtNum(work.input_tokens.provider_reported) }} provider-reported ·
            {{ fmtNum(work.input_tokens.estimated) }} current estimates ·
            {{ fmtNum(work.input_tokens.legacy_estimated) }} legacy estimates ·
            {{ work.input_tokens.provider_reported_percent }}% reported coverage.
            Recorded processing is summed operation time, not wall-clock uptime. A dash means timing was not recorded; unavailable samples are excluded.
          </div>
        </section>

        <div v-if="!work.settled_turns" class="hm-card text-center py-8 text-slate-500 mb-5">
          No settled usage history in this range.
        </div>

        <section v-if="(data.activity_over_time || []).length" class="hm-card min-w-0 mb-4" aria-labelledby="usage-time-heading">
          <h3 id="usage-time-heading" class="text-sm font-semibold text-slate-300 mb-3">Activity over time</h3>
          <div class="usage-activity-scroll w-full min-w-0 max-w-full overflow-x-auto">
            <div class="usage-activity-track flex items-end gap-1 h-28 min-w-full" :style="activityTrackStyle" role="img" aria-label="Daily settled turns by surface">
              <div v-for="row in data.activity_over_time" :key="row.bucket + ':' + row.surface"
                   class="flex-1 min-w-0 bg-amber-700/70 rounded-t" :style="activityBar(row.count)"
                   :title="row.bucket + ' · ' + row.surface + ': ' + row.count"></div>
            </div>
          </div>
          <p class="text-xs text-slate-500 mt-2">Daily settled work units by recorded surface. Hover a bar for its value.</p>
        </section>

        <div class="grid grid-cols-1 2xl:grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-4 mb-4">
          <section class="hm-card" aria-labelledby="usage-kind-heading">
            <h3 id="usage-kind-heading" class="text-sm font-semibold text-slate-300 mb-3">What kind of work</h3>
            <div class="table-responsive"><table class="metrics-table w-full text-sm">
              <thead><tr class="text-left text-slate-400"><th>Surface</th><th>Outcome</th><th class="text-right">Turns</th><th class="text-right">Processing</th></tr></thead>
              <tbody><tr v-for="row in data.activity || []" :key="row.surface + ':' + row.outcome" class="border-t border-slate-700">
                <td class="py-2">{{ row.surface }}</td><td>{{ row.outcome }}</td><td class="text-right">{{ fmtNum(row.count) }}</td><td class="text-right whitespace-nowrap" :title="row.duration_ms == null ? 'Not recorded' : null">{{ fmtDuration(row.duration_ms) }}</td>
              </tr><tr v-if="!(data.activity || []).length"><td colspan="4" class="py-4 text-center text-slate-500">No activity yet</td></tr></tbody>
            </table></div>
          </section>

          <section class="hm-card" aria-labelledby="usage-serve-heading">
            <h3 id="usage-serve-heading" class="text-sm font-semibold text-slate-300 mb-3">What served it</h3>
            <div class="table-responsive"><table class="metrics-table w-full text-sm">
              <thead><tr class="text-left text-slate-400"><th>Provider / model</th><th>Effort</th><th class="text-right">Generations</th><th class="text-right">Input</th><th class="text-right">Output</th><th class="text-right">Reasoning*</th><th class="text-right">Processing</th></tr></thead>
              <tbody><tr v-for="row in data.serving || []" :key="row.provider + ':' + row.model + ':' + row.effort" class="border-t border-slate-700">
                <td class="py-2">
                  <span class="text-slate-500"><template v-for="(part, n) in pieces(row.provider)" :key="n">{{ part }}<wbr /></template></span><br>
                  <span class="font-mono text-xs"><template v-for="(part, n) in pieces(row.model)" :key="n">{{ part }}<wbr /></template></span>
                </td>
                <td>{{ row.effort || 'n/a' }}</td>
                <td class="text-right">{{ fmtNum(row.generations) }}</td>
                <td class="text-right">{{ fmtNum(row.input_tokens) }}</td>
                <td class="text-right">{{ fmtNum(row.output_tokens) }}</td>
                <td class="text-right">{{ reasoningTokenLabel(row.reasoning_tokens, Number(row.generations) - Number(row.reasoning_generations_reported || 0)) }}</td>
                <td class="text-right whitespace-nowrap" :title="row.duration_ms == null ? 'Not recorded' : null">{{ fmtDuration(row.duration_ms) }}</td>
              </tr><tr v-if="!(data.serving || []).length"><td colspan="7" class="py-4 text-center text-slate-500">No generations yet</td></tr></tbody>
            </table></div>
          </section>
        </div>

        <section class="hm-card mb-4" aria-labelledby="usage-tools-heading">
          <h3 id="usage-tools-heading" class="text-sm font-semibold text-slate-300 mb-3">What tools Odin used</h3>
          <div class="table-responsive"><table class="metrics-table w-full text-sm">
            <thead><tr class="text-left text-slate-400"><th>Tool</th><th class="text-right">Executions</th><th class="text-right">Errors</th><th class="text-right">Error rate</th><th class="text-right">Average time</th></tr></thead>
            <tbody><tr v-for="row in data.tools || []" :key="row.tool_name" class="border-t border-slate-700">
              <td class="py-2 font-mono text-xs"><template v-for="(part, n) in pieces(row.tool_name)" :key="n">{{ part }}<wbr /></template></td><td class="text-right">{{ fmtNum(row.executions) }}</td><td class="text-right">{{ fmtNum(row.errors) }}</td><td class="text-right">{{ row.error_rate_percent }}%</td><td class="text-right whitespace-nowrap" :title="row.avg_duration_ms == null ? 'Not recorded' : null">{{ fmtDuration(row.avg_duration_ms) }}</td>
            </tr><tr v-if="!(data.tools || []).length"><td colspan="5" class="py-4 text-center text-slate-500">No audited tool executions yet</td></tr></tbody>
          </table></div>
        </section>

        <section class="hm-card" aria-labelledby="usage-auto-heading">
          <h3 id="usage-auto-heading" class="text-sm font-semibold text-slate-300 mb-3">Automation</h3>
          <div class="flex flex-wrap gap-2"><span v-for="row in data.automation || []" :key="row.state" class="status-badge status-info">{{ row.state }}: {{ fmtNum(row.count) }} · recoveries {{ fmtNum(row.recovery_attempts) }}</span><span v-if="!(data.automation || []).length" class="text-sm text-slate-500">No agent outcomes yet</span></div>
        </section>

        <section class="hm-card mt-4" aria-labelledby="usage-cost-heading">
          <h3 id="usage-cost-heading" class="text-sm font-semibold text-slate-300">Provider-reported actual cost</h3>
          <p class="text-xl text-white mt-2">{{ formatActualCost(data.cost?.actual_spend_usd) }}</p>
          <p class="text-xs text-slate-500 mt-1">{{ data.cost?.note || 'No provider-reported cost in this range.' }}</p>
          <div v-if="(data.upstream_cache || []).length" class="mt-3 space-y-1 text-xs text-slate-400">
            <div v-for="row in data.upstream_cache" :key="row.model + ':' + row.upstream_provider">
              {{ row.model }} via {{ row.upstream_provider }} · {{ row.cached_percent }}% cached · {{ fmtNum(row.samples) }} measured generations
            </div>
          </div>
        </section>
      </div>
    </div>
  `,

  setup() {
    const loading = ref(true);
    const error = ref(null);
    const hasData = ref(false);
    const data = ref({ available: true, coverage: {}, work: {}, activity: [], serving: [], tools: [], automation: [] });
    const range = ref('7d');
    const receivedAt = ref(0);
    const clock = ref(Date.now());
    let timer = null;
    let clockTimer = null;
    let armed = false;
    let requestEpoch = 0;
    const ranges = [
      { key: '24h', label: '24 hours' },
      { key: '7d', label: '7 days' },
      { key: '30d', label: '30 days' },
      { key: 'all', label: 'All time' },
    ];
    const work = computed(() => data.value.work || {});
    const formatActualCost = (value) => value == null ? 'Not reported' : `$${Number(value).toFixed(6)}`;
    const activityMax = computed(() => Math.max(1, ...(data.value.activity_over_time || []).map((row) => Number(row.count || 0))));
    // Keep each daily/surface value legible without letting hundreds of bars
    // establish the page's intrinsic width. A five-pixel slot leaves one
    // pixel for the bar beside the existing four-pixel gap; the track, not
    // every flex item, owns that minimum and scrolls inside its card.
    const activityTrackStyle = computed(() => ({
      minWidth: `max(100%, ${(data.value.activity_over_time || []).length * 5}px)`,
    }));
    const activityBar = (count) => ({ height: `${Math.max(4, Math.round(Number(count || 0) / activityMax.value * 100))}%` });
    const isStale = computed(() => hasData.value && clock.value - receivedAt.value > 30000);

    async function fetchData() {
      const epoch = ++requestEpoch;
      const requestedRange = range.value;
      try {
        const response = await api.get(`/api/usage?range=${encodeURIComponent(requestedRange)}`);
        if (epoch !== requestEpoch || requestedRange !== range.value) return;
        data.value = response;
        receivedAt.value = Date.now();
        clock.value = receivedAt.value;
        hasData.value = true;
        error.value = null;
      } catch (e) {
        if (epoch === requestEpoch) error.value = e.message;
      } finally {
        if (epoch === requestEpoch) loading.value = false;
      }
    }
    function selectRange(value) { range.value = value; loading.value = !hasData.value; fetchData(); }
    function retry() { loading.value = true; fetchData(); }
    function arm() {
      if (armed) return;
      armed = true;
      fetchData();
      timer = setInterval(fetchData, 15000);
      clockTimer = setInterval(() => { clock.value = Date.now(); }, 1000);
    }
    function disarm() {
      if (!armed) return;
      armed = false;
      requestEpoch += 1;
      if (timer) clearInterval(timer);
      if (clockTimer) clearInterval(clockTimer);
      timer = null;
      clockTimer = null;
    }
    onMounted(arm); onActivated(arm); onDeactivated(disarm); onUnmounted(disarm);
    return { data, work, loading, error, hasData, range, ranges, isStale, fmtNum, pieces, fmtDuration, tokenLabel, reasoningTokenLabel, formatActualCost, activityTrackStyle, activityBar, selectRange, retry };
  },
};
