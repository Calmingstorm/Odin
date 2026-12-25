/**
 * Odin Management UI — Logs Page (Redesigned)
 * Live log tail with timeline visualization, filter presets, time range filtering
 * + server-side search/history mode (Round 5)
 */
import { api, ws } from '../api.js';
import { computed, nextTick, onActivated, onDeactivated, onMounted, onUnmounted, ref, watch } from 'vue';
import { RE2JS } from 're2js';
import { useActiveClock } from '../active-clock.js';
import ToolOutput from '../tool-output.js';
import LogRecord from '../log-record.js';
import { appendLogEntry, groupLogEntries, parseLogEntry, serializeLogRecord } from '../log-records.js';
import { DiscordIdentity } from '../discord-identity.js';
import { counted } from '../utils.js';


const LOG_LEVELS = ['INFO', 'WARNING', 'ERROR'];
const WARNING_PLUS_FILTER = 'WARNING+';

const LOG_PRESETS = [
  { id: 'all', name: 'All Logs', icon: 'list', filters: {} },
  { id: 'errors', name: 'Errors Only', icon: 'error', filters: { level: 'ERROR' } },
  { id: 'warnings', name: 'Warnings+', icon: 'warning', filters: { levels: ['WARNING', 'ERROR'] } },
  { id: 'tools', name: 'Tool Activity', icon: 'wrench', filters: { hasToolName: true } },
  { id: 'recent-errors', name: 'Recent Errors', icon: 'flame', filters: { level: 'ERROR', timeRange: 'last_1h' } },
];

const TIME_RANGES = [
  { value: '', label: 'All Time' },
  { value: 'last_5m', label: 'Last 5 min', seconds: 300 },
  { value: 'last_15m', label: 'Last 15 min', seconds: 900 },
  { value: 'last_1h', label: 'Last 1 hour', seconds: 3600 },
  { value: 'last_4h', label: 'Last 4 hours', seconds: 14400 },
  { value: 'last_24h', label: 'Last 24 hours', seconds: 86400 },
];

const SEARCH_LIMITS = [50, 100, 200, 500];

export default {
  components: { ToolOutput, LogRecord, DiscordIdentity },
  template: `
    <div class="p-6 page-fade-in flex flex-col"
         style="height: calc(100vh - var(--hm-topbar-h) - var(--hm-section-tabs-h));">
      <div class="flex items-center justify-between mb-3 flex-wrap gap-2">
        <div>
          <h1 class="text-xl font-semibold">Logs</h1>
          <p class="text-xs text-gray-500 mt-0.5" v-if="mode === 'live' && logs.length > 0">
            {{ filteredLogs.length.toLocaleString() }} / {{ counted(logs.length, 'entry', 'entries') }}
          </p>
          <p class="text-xs text-gray-500 mt-0.5" v-if="mode === 'search' && searchResults.length > 0">
            {{ counted(searchResults.length, 'result') }}
          </p>
        </div>
        <div class="flex gap-2 items-center">
          <!-- Mode toggle -->
          <div class="flex rounded overflow-hidden border border-gray-700">
            <button @click="mode = 'live'" class="px-3 py-1 text-xs"
                    :class="mode === 'live' ? 'bg-blue-600 text-white' : 'bg-gray-800 text-gray-400 hover:bg-gray-700'">
              Live Tail
            </button>
            <button @click="switchToSearch" class="px-3 py-1 text-xs"
                    :class="mode === 'search' ? 'bg-blue-600 text-white' : 'bg-gray-800 text-gray-400 hover:bg-gray-700'">
              Search History
            </button>
          </div>
          <template v-if="mode === 'live'">
            <button @click="togglePause" class="btn text-xs" :class="paused ? 'btn-primary' : 'btn-ghost'">
              {{ paused ? 'Resume' : 'Pause' }}
            </button>
            <button @click="clearLogs" class="btn btn-ghost text-xs">Clear</button>
          </template>
          <button @click="exportLogs" class="btn btn-ghost text-xs">Export</button>
        </div>
      </div>

      <!-- ===== LIVE MODE ===== -->
      <template v-if="mode === 'live'">
        <!-- Filter presets bar -->
        <div class="logs-filter-bar mb-2">
          <div class="flex gap-1.5 flex-wrap items-center">
            <button v-for="preset in logPresets" :key="preset.id"
                    @click="applyLogPreset(preset)"
                    class="sess-preset-chip"
                    :class="{ 'sess-preset-active': activeLogPreset === preset.id }">
              <span class="sess-preset-icon"><odin-icon :name="preset.icon" :size="15" /></span>
              <span>{{ preset.name }}</span>
            </button>
          </div>
        </div>

        <!-- Filters row -->
        <div class="flex gap-2 mb-2 flex-wrap items-center">
          <!-- Level chips -->
          <div class="flex gap-1">
            <button v-for="lvl in levels" :key="lvl"
                    @click="toggleLevel(lvl)"
                    class="log-chip"
                    :class="[levelChipClass(lvl), { 'log-chip-active': levelFilter === lvl }]">
              {{ lvl }}
            </button>
            <button v-if="levelFilter" @click="levelFilter = ''" class="log-chip log-chip-clear">ALL</button>
          </div>

          <!-- Time range -->
          <select v-model="timeRange" class="hm-select text-xs">
            <option v-for="tr in timeRanges" :key="tr.value" :value="tr.value">{{ tr.label }}</option>
          </select>

          <div class="log-filter-field">
            <div class="log-filter-row">
              <input v-model="textFilter" type="text" class="hm-input flex-1 log-filter-input"
                     :placeholder="useRegex ? 'Regex pattern...' : 'Filter logs...'"
                     :class="{ 'border-red-700': regexError }" />
              <button @click="useRegex = !useRegex" class="btn text-xs"
                      :class="useRegex ? 'btn-primary' : 'btn-ghost'"
                      title="Toggle regex filtering">.*</button>
            </div>
            <div v-if="regexError" class="text-red-400 text-xs mt-0.5 phone-wrap">{{ regexError }}</div>
            <div v-if="useRegex" class="text-gray-500 text-xs mt-0.5">Linear-time RE2 syntax. Lookaround and backreferences are not supported.</div>
          </div>

          <label class="flex items-center gap-1.5 text-xs text-gray-400 select-none cursor-pointer flex-shrink-0">
            <input type="checkbox" v-model="autoScroll" @change="onAutoScrollToggle" class="rounded" />
            Auto-scroll
          </label>
          <label class="flex items-center gap-1.5 text-xs text-gray-400 select-none cursor-pointer">
            <input type="checkbox" v-model="groupByTurn" class="rounded" />
            Group by turn / agent
          </label>
        </div>

        <!-- Custom preset save bar -->
        <div class="flex gap-2 items-center mb-2 flex-wrap">
          <button v-if="hasActiveLogFilters" @click="showSaveLogPreset = !showSaveLogPreset"
                  class="btn btn-ghost text-xs">Save as preset</button>
          <template v-if="showSaveLogPreset">
            <input v-model="newLogPresetName" type="text" class="hm-input text-xs"
                   placeholder="Preset name..." style="max-width: 180px;" />
            <button @click="saveLogCustomPreset" class="btn btn-primary text-xs"
                    :disabled="!newLogPresetName.trim()">Save</button>
          </template>
          <!-- Custom presets -->
          <button v-for="cp in customLogPresets" :key="cp.id"
                  @click="applyCustomLogPreset(cp)"
                  class="sess-preset-chip sess-preset-custom"
                  :class="{ 'sess-preset-active': activeLogPreset === cp.id }">
            <odin-icon name="sparkles" :size="14" />
            <span>{{ cp.name }}</span>
            <span class="sess-preset-remove" @click.stop="removeLogCustomPreset(cp.id)">&times;</span>
          </button>
        </div>

        <!-- Timeline visualization -->
        <div v-if="logs.length > 0" class="logs-timeline mb-2">
          <div class="logs-timeline-header">
            <span class="text-xs text-gray-500">Activity Timeline</span>
            <span class="text-xs text-gray-600">{{ timelineSpanLabel }}</span>
          </div>
          <div class="logs-timeline-chart">
            <div v-for="(bucket, bi) in timelineBuckets" :key="bi"
                 class="logs-timeline-bar-wrap"
                 :title="bucket.label + ': ' + bucket.total + ' entries'"
                 @click="jumpToTimelineBucket(bucket)">
              <div class="logs-timeline-bar">
                <div v-if="bucket.errors > 0" class="logs-timeline-segment logs-tl-error"
                     :style="{ height: segmentHeight(bucket.errors, timelineMax) }"></div>
                <div v-if="bucket.warnings > 0" class="logs-timeline-segment logs-tl-warning"
                     :style="{ height: segmentHeight(bucket.warnings, timelineMax) }"></div>
                <div v-if="bucket.info > 0" class="logs-timeline-segment logs-tl-info"
                     :style="{ height: segmentHeight(bucket.info, timelineMax) }"></div>
              </div>
              <span class="logs-timeline-label" v-if="bi % timelineLabelSkip === 0">{{ bucket.shortLabel }}</span>
            </div>
          </div>
        </div>

        <!-- Status bar -->
        <div class="flex items-center gap-3 mb-2 text-xs text-gray-500 flex-wrap">
          <div class="flex items-center gap-1.5">
            <span class="ws-indicator" :class="'ws-' + wsState"></span>
            {{ wsStateLabel }}
          </div>
          <span class="font-mono">{{ filteredLogs.length.toLocaleString() }} / {{ counted(logs.length, 'record') }}</span>
          <span v-if="paused" class="badge badge-warning">Paused ({{ pauseBuffer.length }} buffered)</span>
          <span v-if="pauseDropped" class="badge badge-warning">{{ pauseDropped }} paused records dropped (retention limit)</span>
          <span v-if="timeRange" class="badge badge-info">{{ timeRangeLabel }}</span>
          <span v-if="copiedIndex !== null" class="text-green-400">Copied!</span>
        </div>

        <!-- Log output -->
        <div class="relative flex-1" style="min-height:200px;">
          <div ref="logContainer" @scroll="onScroll"
               @wheel="onUserScrollIntent" @touchmove="onUserScrollIntent"
               @pointerdown="onPointerDown" @keydown="onUserScrollKey"
               tabindex="0" role="region" aria-label="Log output"
               class="absolute inset-0 overflow-y-auto bg-gray-950 border border-gray-800 rounded p-3 font-mono text-xs">
            <div v-if="filteredLogs.length === 0" class="empty-state" style="padding:2rem 0;">
              <span class="empty-state-icon"><odin-icon :name="logs.length === 0 ? 'file' : 'search'" :size="23" /></span>
              <span class="empty-state-text">{{ logs.length === 0 ? 'Waiting for log entries...' : 'No entries match the current filter' }}</span>
            </div>
            <template v-if="groupByTurn">
              <section v-for="group in groupedLogs" :key="group.key" class="mb-3 min-w-0" data-log-group>
                <h2 class="text-sm font-semibold text-gray-300 break-all">{{ group.title }} · {{ counted(group.count, 'record') }}</h2>
                <section v-for="section in group.sections" :key="section.key" class="pl-3 border-l border-gray-700 min-w-0" data-log-agent>
                  <h3 class="text-xs text-gray-400 mt-2 break-all">{{ section.title }}<span v-if="section.parentId"> · parent {{ section.parentId }}</span><span v-if="section.rootId"> · root {{ section.rootId }}</span></h3>
                  <log-record v-for="entry in section.entries" :key="entry.id" :entry="entry" @copy="copyLine" />
                </section>
              </section>
            </template>
            <template v-else>
              <log-record v-for="entry in filteredLogs" :key="entry.id" :entry="entry" @copy="copyLine" />
            </template>
          </div>

          <!-- Jump to bottom -->
          <button v-if="showJumpBottom" @click="jumpToBottom"
                  class="log-jump-btn">
            <odin-icon name="download" :size="14" /> Jump to bottom
          </button>
        </div>
      </template>

      <!-- ===== SEARCH HISTORY MODE ===== -->
      <template v-if="mode === 'search'">
        <!-- Stats bar -->
        <div v-if="searchStats" class="flex gap-4 mb-3 flex-wrap">
          <div class="bg-gray-800 rounded px-3 py-2 text-center min-w-[100px]">
            <div class="text-lg font-semibold">{{ (searchStats.total || 0).toLocaleString() }}</div>
            <div class="text-xs text-gray-500">Total entries</div>
          </div>
          <div class="bg-gray-800 rounded px-3 py-2 text-center min-w-[100px]">
            <div class="text-lg font-semibold text-red-400">{{ (searchStats.errors || 0).toLocaleString() }}</div>
            <div class="text-xs text-gray-500">Errors</div>
          </div>
          <div class="bg-gray-800 rounded px-3 py-2 text-center min-w-[100px]">
            <div class="text-lg font-semibold text-blue-400">{{ (searchStats.tool_count || 0).toLocaleString() }}</div>
            <div class="text-xs text-gray-500">Unique tools</div>
          </div>
          <div class="bg-gray-800 rounded px-3 py-2 text-center min-w-[100px]">
            <div class="text-lg font-semibold text-purple-400">{{ (searchStats.web_actions || 0).toLocaleString() }}</div>
            <div class="text-xs text-gray-500">Web actions</div>
          </div>
        </div>

        <!-- Search filters -->
        <div class="bg-gray-800 rounded p-3 mb-3">
          <div class="flex gap-3 flex-wrap items-end">
            <!-- Level -->
            <div class="flex flex-col gap-1">
              <label class="text-xs text-gray-500">Level
              <select v-model="searchLevel" class="hm-select text-xs" style="min-width:100px;">
                <option value="all">All</option>
                <option value="error">Errors only</option>
                <option value="info">Info only</option>
              </select>
              </label>
            </div>

            <!-- Tool name -->
            <div class="flex flex-col gap-1">
              <label class="text-xs text-gray-500">Tool
              <select v-model="searchTool" class="hm-select text-xs" style="min-width:140px;">
                <option value="">Any tool</option>
                <option v-for="t in (searchStats ? searchStats.tools || [] : [])" :key="t" :value="t">{{ t }}</option>
              </select>
              </label>
            </div>

            <!-- Time range quick select -->
            <div class="flex flex-col gap-1">
              <label class="text-xs text-gray-500">Time range
              <select v-model="searchTimePreset" @change="applySearchTimePreset" class="hm-select text-xs" style="min-width:130px;">
                <option value="">Custom / All</option>
                <option value="last_5m">Last 5 min</option>
                <option value="last_15m">Last 15 min</option>
                <option value="last_1h">Last 1 hour</option>
                <option value="last_4h">Last 4 hours</option>
                <option value="last_24h">Last 24 hours</option>
                <option value="last_7d">Last 7 days</option>
              </select>
              </label>
            </div>

            <!-- Start time -->
            <div class="flex flex-col gap-1">
              <label class="text-xs text-gray-500">From
              <input v-model="searchStart" type="datetime-local" class="hm-input text-xs" style="min-width:170px;" />
              </label>
            </div>

            <!-- End time -->
            <div class="flex flex-col gap-1">
              <label class="text-xs text-gray-500">To
              <input v-model="searchEnd" type="datetime-local" class="hm-input text-xs" style="min-width:170px;" />
              </label>
            </div>

            <!-- Keyword -->
            <div class="flex flex-col gap-1 flex-1" style="min-width:150px;">
              <label class="text-xs text-gray-500">Keyword
              <input v-model="searchKeyword" type="text" class="hm-input text-xs"
                     placeholder="Search text..."
                     @keyup.enter="runSearch" />
              </label>
            </div>

            <!-- Limit -->
            <div class="flex flex-col gap-1">
              <label class="text-xs text-gray-500">Limit
              <select v-model.number="searchLimit" class="hm-select text-xs" style="min-width:80px;">
                <option v-for="l in searchLimits" :key="l" :value="l">{{ l }}</option>
              </select>
              </label>
            </div>

            <!-- Search button -->
            <button @click="runSearch" class="btn btn-primary text-xs self-end"
                    :disabled="searching">
              {{ searching ? 'Searching...' : 'Search' }}
            </button>

            <!-- Clear filters -->
            <button @click="clearSearchFilters" class="btn btn-ghost text-xs self-end">Clear</button>
          </div>
        </div>

        <!-- Search error -->
        <div v-if="searchError" class="bg-red-900/30 border border-red-800 rounded p-3 mb-3 text-sm text-red-300 phone-wrap">
          {{ searchError }}
        </div>

        <!-- Search results -->
        <div class="relative flex-1" style="min-height:200px;">
          <div class="absolute inset-0 overflow-y-auto bg-gray-950 border border-gray-800 rounded p-3 font-mono text-xs">
            <!-- Loading -->
            <div v-if="searching" class="empty-state" style="padding:2rem 0;">
              <span class="empty-state-icon"><odin-icon name="clock" :size="23" /></span>
              <span class="empty-state-text">Searching...</span>
            </div>

            <!-- No results -->
            <div v-else-if="searchResults.length === 0 && searchRan" class="empty-state" style="padding:2rem 0;">
              <span class="empty-state-icon"><odin-icon name="search" :size="23" /></span>
              <span class="empty-state-text">No entries match the search criteria</span>
            </div>

            <!-- Prompt to search -->
            <div v-else-if="searchResults.length === 0 && !searchRan" class="empty-state" style="padding:2rem 0;">
              <span class="empty-state-icon"><odin-icon name="chart" :size="23" /></span>
              <span class="empty-state-text">Set filters and click Search to query log history</span>
            </div>

            <!-- Results list -->
            <template v-else>
              <div v-for="(entry, i) in searchResults" :key="i"
                   class="log-line py-0.5 leading-relaxed whitespace-pre-wrap break-all cursor-pointer"
                   :class="searchLogLineClass(entry)"
                   @click="toggleSearchExpand(i)">
                <span class="log-ts text-gray-600">{{ formatSearchTs(entry) }}</span>
                <span class="log-level mx-1" :class="entry.error ? 'text-red-500 font-semibold' : 'text-blue-500'">
                  {{ entry.error ? 'ERROR' : 'INFO' }}
                </span>
                <span v-if="entry.tool_name" class="logs-tool-badge">{{ entry.tool_name }}</span>
                <span v-if="entry.type === 'web_action'" class="logs-tool-badge" style="background:rgba(139,92,246,.18);color:#a78bfa;">
                  {{ entry.method }} {{ entry.path }}
                </span>
                <span v-if="entry.user_name" class="text-gray-500 mr-1">[{{ entry.user_name }}]</span>
                <span>{{ searchEntryText(entry) }}</span>

                <!-- Expanded detail -->
                <div v-if="expandedSearch === i" class="mt-2 ml-4 p-2 bg-gray-900 border border-gray-700 rounded text-xs"
                     @click.stop>
                  <div class="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-1 mb-2" style="max-width:500px;">
                    <span class="text-gray-500">Timestamp:</span>
                    <span>{{ entry.timestamp || 'N/A' }}</span>
                    <template v-if="entry.user_id">
                      <span class="text-gray-500">User:</span>
                      <span>{{ entry.user_name || '' }} <discord-identity :user-id="entry.user_id" /></span>
                    </template>
                    <template v-if="entry.channel_id">
                      <span class="text-gray-500">Channel:</span>
                      <span>{{ entry.channel_id }}</span>
                    </template>
                    <template v-if="entry.execution_time_ms !== undefined">
                      <span class="text-gray-500">Duration:</span>
                      <span>{{ entry.execution_time_ms }}ms</span>
                    </template>
                  </div>
                  <div v-if="entry.tool_input" class="mb-2">
                    <div class="text-gray-500 mb-1">Input:</div>
                    <tool-output :value="entry.tool_input" />
                  </div>
                  <div v-if="entry.result_summary">
                    <div class="text-gray-500 mb-1">Result:</div>
                    <tool-output :value="entry.result_summary" />
                  </div>
                  <div v-if="entry.error" class="mt-2">
                    <div class="text-red-400 mb-1">Error:</div>
                    <tool-output :value="entry.error" />
                  </div>
                </div>
              </div>
            </template>
          </div>
        </div>
      </template>
    </div>`,

  setup() {
    // ===== SHARED =====
    const mode = ref('live');

    // ===== LIVE MODE STATE =====
    const logs = ref([]);
    let nextLogId = 0;
    const groupByTurn = ref(false);
    const paused = ref(false);
    const autoScroll = ref(true);
    const levelFilter = ref('');
    const textFilter = ref('');
    const useRegex = ref(false);
    const subscribed = ref(false);
    const wsState = ref(ws.state || 'disconnected');
    const wsStateLabel = computed(() => {
      switch (wsState.value) {
        case 'connected': return 'Live';
        case 'connecting': return 'Connecting\u2026';
        case 'reconnecting': return 'Reconnecting\u2026';
        default: return 'Disconnected';
      }
    });
    const logContainer = ref(null);
    const showJumpBottom = ref(false);
    const copiedIndex = ref(null);
    const MAX_LOGS = 2000;
    const levels = LOG_LEVELS;
    const logPresets = LOG_PRESETS;
    const timeRanges = TIME_RANGES;

    // Filter presets state
    const activeLogPreset = ref('all');
    const timeRange = ref('');
    const toolOnly = ref(false);
    const customLogPresets = ref([]);
    const showSaveLogPreset = ref(false);
    const newLogPresetName = ref('');

    // Buffer entries while paused
    const pauseBuffer = ref([]);
    const pauseDropped = ref(0);
    const clock = useActiveClock();

    // Load custom presets
    function loadCustomLogPresets() {
      try {
        const saved = localStorage.getItem('odin-log-presets');
        if (saved) customLogPresets.value = JSON.parse(saved);
      } catch { /* ignore */ }
    }

    function saveCustomLogPresetsToStorage() {
      try {
        localStorage.setItem('odin-log-presets', JSON.stringify(customLogPresets.value));
      } catch { /* ignore */ }
    }

    const hasActiveLogFilters = computed(() =>
      levelFilter.value !== '' || textFilter.value.trim() !== '' ||
      timeRange.value !== '' || toolOnly.value
    );

    const timeRangeLabel = computed(() => {
      const tr = TIME_RANGES.find(t => t.value === timeRange.value);
      return tr ? tr.label : '';
    });

    const compiledRegex = computed(() => {
      if (!useRegex.value || !textFilter.value) return null;
      try {
        if (textFilter.value.length > 512) throw new Error('Regex is limited to 512 characters');
        return RE2JS.compile(textFilter.value, RE2JS.CASE_INSENSITIVE);
      } catch (error) { return { error: error.message }; }
    });
    const regexError = computed(() => {
      if (!useRegex.value || !textFilter.value) return null;
      return compiledRegex.value?.error || null;
    });

    // Timeline: bucket logs by time intervals
    const TIMELINE_BUCKETS = 24;
    const timelineBuckets = computed(() => {
      if (filteredLogs.value.length === 0) return [];
      const buckets = [];
      const now = new Date(clock.value);
      const spanMs = 3600 * 1000; // 1 hour per bucket

      for (let i = TIMELINE_BUCKETS - 1; i >= 0; i--) {
        const start = new Date(now.getTime() - (i + 1) * spanMs);
        const end = new Date(now.getTime() - i * spanMs);
        buckets.push({
          start, end,
          label: formatBucketLabel(start, end),
          shortLabel: end.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
          total: 0, info: 0, warnings: 0, errors: 0,
        });
      }

      // Bucket the rows the list actually shows. Counting unfiltered logs while
      // rendering filteredLogs meant a bar could show a count the list could
      // not produce, and jumpToTimelineBucket then found no matching row and
      // silently did nothing.
      for (const entry of filteredLogs.value) {
        if (!entry._time) continue;
        const t = entry._time.getTime();
        for (const b of buckets) {
          if (t >= b.start.getTime() && t < b.end.getTime()) {
            b.total++;
            if (entry.level === 'ERROR') b.errors++;
            else if (entry.level === 'WARNING') b.warnings++;
            else b.info++;
            break;
          }
        }
      }
      return buckets;
    });

    const timelineMax = computed(() => {
      let max = 1;
      for (const b of timelineBuckets.value) {
        if (b.total > max) max = b.total;
      }
      return max;
    });

    const timelineSpanLabel = computed(() => {
      if (timelineBuckets.value.length === 0) return '';
      // State a FACT about the rows on screen rather than a duration. The
      // earlier wording ("Since this tab opened") was still untrue — it
      // measured the oldest RETAINED, FILTERED entry, which moves when a
      // filter changes, when logs are cleared, and when the 2000-row cap
      // evicts. A duration would also need a ticking clock: Date.now() inside
      // a computed has no reactive dependency, so it freezes while idle.
      const times = filteredLogs.value
        .map(e => e._time && e._time.getTime())
        .filter(Boolean);
      if (times.length === 0) return '';
      const oldest = new Date(Math.min(...times));
      const shown = filteredLogs.value.length;
      return `${shown} shown, oldest ${oldest.toLocaleTimeString()}`;
    });

    const timelineLabelSkip = computed(() => {
      return TIMELINE_BUCKETS <= 12 ? 1 : Math.ceil(TIMELINE_BUCKETS / 8);
    });

    function formatBucketLabel(start, end) {
      const fmt = { hour: '2-digit', minute: '2-digit' };
      return start.toLocaleTimeString([], fmt) + ' - ' + end.toLocaleTimeString([], fmt);
    }

    function segmentHeight(count, max) {
      if (!max || !count) return '0px';
      const pct = Math.max(2, (count / max) * 100);
      return pct + '%';
    }

    function jumpToTimelineBucket(bucket) {
      const idx = filteredLogs.value.findIndex(e =>
        e._time && e._time.getTime() >= bucket.start.getTime() && e._time.getTime() < bucket.end.getTime()
      );
      if (idx >= 0 && logContainer.value) {
        const line = logContainer.value.querySelector('[data-log-id="' + filteredLogs.value[idx].id + '"]');
        if (line) {
          line.scrollIntoView({ behavior: 'smooth', block: 'center' });
          autoScroll.value = false;
        }
      }
    }

    const filteredLogs = computed(() => {
      let result = logs.value;

      if (toolOnly.value) {
        // Live log entries are normalized by parseLogEntry as `tool`, not
        // `tool_name` (the raw audit record keeps the latter spelling).
        result = result.filter(e => Boolean(e.tool));
      }

      if (levelFilter.value) {
        if (levelFilter.value === WARNING_PLUS_FILTER) {
          const severity = { INFO: 0, WARNING: 1, ERROR: 2, CRITICAL: 3 };
          result = result.filter(e => severity[e.level || 'INFO'] >= severity.WARNING);
        } else {
          result = result.filter(e => (e.level || 'INFO') === levelFilter.value);
        }
      }

      if (timeRange.value) {
        const tr = TIME_RANGES.find(t => t.value === timeRange.value);
        if (tr && tr.seconds) {
          const cutoff = new Date(clock.value - tr.seconds * 1000);
          result = result.filter(e => e._time && e._time >= cutoff);
        }
      }

      if (textFilter.value && !regexError.value) {
        if (useRegex.value) {
          try {
            const re = compiledRegex.value;
            result = result.filter(e => {
              const text = e.searchText;
              const tool = (e.tool || '');
              return re.test(text) || re.test(tool);
            });
          } catch { /* invalid regex, skip filtering */ }
        } else {
          const q = textFilter.value.toLowerCase();
          result = result.filter(e => {
            const text = e.searchText.toLowerCase();
            const tool = (e.tool || '').toLowerCase();
            return text.includes(q) || tool.includes(q);
          });
        }
      }
      return result;
    });

    const groupedLogs = computed(() => groupLogEntries(filteredLogs.value));

    function onLog(data) {
      const entry = parseLogEntry(data, ++nextLogId);
      if (paused.value) {
        if (pauseBuffer.value.length >= MAX_LOGS) pauseDropped.value++;
        // Bound raw pending records, not coalesced rows. Merging here could
        // retain unbounded events inside one row and obscure how much was lost.
        pauseBuffer.value.push(entry);
        if (pauseBuffer.value.length > MAX_LOGS) pauseBuffer.value.shift();
        return;
      }
      addEntry(entry);
    }

    function addEntry(entry) {
      appendLogEntry(logs.value, entry, MAX_LOGS);
      if (autoScroll.value) {
        nextTick(() => scrollToBottom());
      }
    }

    // Live lines scroll INSTANT; only the explicit Jump control animates.
    // Repeated smooth animations under a busy stream chase each other, and
    // their intermediate frames used to read as "user scrolled away".
    function scrollToBottom(smooth = false) {
      const el = logContainer.value;
      if (el) {
        el.scrollTo({ top: el.scrollHeight, behavior: smooth ? 'smooth' : 'instant' });
      }
    }

    function jumpToBottom() {
      autoScroll.value = true;
      showJumpBottom.value = false;
      nextTick(() => scrollToBottom(true));
    }

    // Auto-scroll is disarmed ONLY by explicit user intent (wheel, touch,
    // scrollbar drag, navigation keys) — never by a scroll EVENT, because
    // programmatic scrolls emit those too and used to uncheck the box mid
    // animation (Aaron's repro: enable auto-scroll, scroll the page, watch it
    // silently disable itself). onScroll now only reports position.
    const _SCROLL_KEYS = new Set([
      'PageUp', 'PageDown', 'ArrowUp', 'ArrowDown', 'Home', 'End', ' ',
    ]);

    function onScroll() {
      const el = logContainer.value;
      if (!el) return;
      const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
      // While auto-scroll is armed, intermediate frames must not flash the
      // jump button; an armed view is by definition heading to the bottom.
      showJumpBottom.value = !autoScroll.value && !atBottom && logs.value.length > 0;
      // During a scrollbar drag the user OWNS every scroll event, so this is
      // the one path where a scroll event legitimately signals intent.
      if (draggingScrollbar.value) _disarmIfAwayFromBottom();
    }

    function _disarmIfAwayFromBottom() {
      const cur = logContainer.value;
      if (!cur || !autoScroll.value) return;
      if (cur.scrollHeight - cur.scrollTop - cur.clientHeight >= 40) {
        autoScroll.value = false;
        showJumpBottom.value = logs.value.length > 0;
      }
    }

    function onUserScrollIntent() {
      if (!autoScroll.value) return;
      // rAF: wheel/touch/key events fire BEFORE the browser applies their
      // scroll, so position must be read on the next frame.
      requestAnimationFrame(_disarmIfAwayFromBottom);
    }

    function onUserScrollKey(e) {
      if (_SCROLL_KEYS.has(e.key)) onUserScrollIntent();
    }

    // A scrollbar-thumb DRAG moves long after mousedown, so a single
    // next-frame check misses it entirely and the next incoming line yanks
    // the operator back to the bottom. Intent is owned for the whole drag:
    // every scroll during it is the user's, until pointer release.
    const draggingScrollbar = ref(false);

    function onPointerDown() {
      if (!autoScroll.value) return;
      draggingScrollbar.value = true;
      requestAnimationFrame(_disarmIfAwayFromBottom);
    }

    function onPointerUp() {
      if (!draggingScrollbar.value) return;
      draggingScrollbar.value = false;
      _disarmIfAwayFromBottom();
    }

    // Re-arming the checkbox snaps to the bottom immediately, so the option
    // takes visible effect without waiting for the next incoming line.
    function onAutoScrollToggle() {
      if (autoScroll.value) {
        showJumpBottom.value = false;
        nextTick(() => scrollToBottom());
      }
    }

    function togglePause() {
      paused.value = !paused.value;
      if (!paused.value && pauseBuffer.value.length > 0) {
        for (const entry of pauseBuffer.value) {
          addEntry(entry);
        }
        pauseBuffer.value = [];
      }
    }

    function clearLogs() {
      pauseDropped.value = 0;
      logs.value = [];
      pauseBuffer.value = [];
      showJumpBottom.value = false;
    }

    function exportLogs() {
      let text;
      if (mode.value === 'search') {
        text = searchResults.value.map(e => {
          const level = e.error ? 'ERROR' : 'INFO';
          const tool = e.tool_name ? `[${e.tool_name}] ` : '';
          return `${e.timestamp || ''} ${level} ${tool}${e.result_summary || e.message || ''}`;
        }).join('\n');
      } else {
        text = filteredLogs.value.map(serializeLogRecord).join('\n\n');
      }
      const blob = new Blob([text], { type: 'text/plain' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `odin-logs-${new Date().toISOString().slice(0, 19).replace(/:/g, '-')}.txt`;
      a.click();
      URL.revokeObjectURL(url);
    }

    function copyLine(entry) {
      const line = serializeLogRecord(entry);
      navigator.clipboard.writeText(line).then(() => {
        copiedIndex.value = entry.id;
        setTimeout(() => { copiedIndex.value = null; }, 1500);
      }).catch(() => {});
    }

    function toggleLevel(lvl) {
      levelFilter.value = levelFilter.value === lvl ? '' : lvl;
      activeLogPreset.value = 'all';
      toolOnly.value = false;
    }

    function logLineClass(entry) {
      if (entry.level === 'ERROR') return 'log-line-error';
      if (entry.level === 'WARNING') return 'log-line-warning';
      return 'text-gray-300';
    }

    function levelClass(level) {
      if (level === 'ERROR') return 'text-red-500 font-semibold';
      if (level === 'WARNING') return 'text-yellow-500';
      return 'text-blue-500';
    }

    function levelChipClass(lvl) {
      if (lvl === 'ERROR') return 'log-chip-error';
      if (lvl === 'WARNING') return 'log-chip-warning';
      return 'log-chip-info';
    }

    // Preset management
    function applyLogPreset(preset) {
      activeLogPreset.value = preset.id;
      const f = preset.filters;
      levelFilter.value = f.level || '';
      timeRange.value = f.timeRange || '';
      textFilter.value = f.text || '';
      toolOnly.value = Boolean(f.hasToolName);
      if (f.levels) {
        // This is a threshold, not a single-level selection: include WARNING
        // and all levels above it (currently ERROR).
        levelFilter.value = f.levels.includes('WARNING') && f.levels.includes('ERROR')
          ? WARNING_PLUS_FILTER
          : f.levels[0] || '';
      }
    }

    function applyCustomLogPreset(cp) {
      activeLogPreset.value = cp.id;
      levelFilter.value = cp.filters.level || '';
      timeRange.value = cp.filters.timeRange || '';
      textFilter.value = cp.filters.text || '';
      toolOnly.value = Boolean(cp.filters.hasToolName);
    }

    function saveLogCustomPreset() {
      if (!newLogPresetName.value.trim()) return;
      const preset = {
        id: 'custom-' + Date.now(),
        name: newLogPresetName.value.trim(),
        filters: {
          level: levelFilter.value,
          timeRange: timeRange.value,
          text: textFilter.value,
          hasToolName: toolOnly.value || undefined,
        },
      };
      customLogPresets.value = [...customLogPresets.value, preset];
      saveCustomLogPresetsToStorage();
      showSaveLogPreset.value = false;
      newLogPresetName.value = '';
    }

    function removeLogCustomPreset(id) {
      customLogPresets.value = customLogPresets.value.filter(p => p.id !== id);
      saveCustomLogPresetsToStorage();
      if (activeLogPreset.value === id) {
        activeLogPreset.value = 'all';
        // "All Logs" is an actual unfiltered state, not merely a label.
        timeRange.value = '';
        toolOnly.value = false;
        levelFilter.value = '';
        textFilter.value = '';
      }
    }

    // ===== SEARCH HISTORY MODE =====
    const searchLevel = ref('all');
    const searchTool = ref('');
    const searchKeyword = ref('');
    const searchStart = ref('');
    const searchEnd = ref('');
    const searchTimePreset = ref('');
    const searchLimit = ref(100);
    const searchLimits = SEARCH_LIMITS;
    const searching = ref(false);
    const searchRan = ref(false);
    const searchError = ref('');
    const searchResults = ref([]);
    const searchStats = ref(null);
    const expandedSearch = ref(null);

    function switchToSearch() {
      mode.value = 'search';
      if (!searchStats.value) loadSearchStats();
    }

    async function loadSearchStats() {
      try {
        searchStats.value = await api.get('/api/logs/stats');
      } catch { /* ignore */ }
    }

    function applySearchTimePreset() {
      const preset = searchTimePreset.value;
      if (!preset) {
        searchStart.value = '';
        searchEnd.value = '';
        return;
      }
      const secondsMap = {
        last_5m: 300, last_15m: 900, last_1h: 3600,
        last_4h: 14400, last_24h: 86400, last_7d: 604800,
      };
      const secs = secondsMap[preset];
      if (secs) {
        const start = new Date(Date.now() - secs * 1000);
        searchStart.value = toLocalDatetime(start);
        searchEnd.value = '';
      }
    }

    function toLocalDatetime(d) {
      const pad = n => String(n).padStart(2, '0');
      return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
    }

    function localToISO(localStr) {
      if (!localStr) return '';
      const d = new Date(localStr);
      return isNaN(d.getTime()) ? '' : d.toISOString();
    }

    // Search ownership: keyboard submission (Enter) bypasses the disabled
    // Search button, so runSearch must refuse duplicate submissions itself,
    // and every response must be discarded unless it still belongs to the
    // latest request — otherwise an older, slower response can overwrite a
    // newer one's results, error, or spinner state.
    let searchRequestEpoch = 0;

    async function runSearch() {
      if (searching.value) return;
      const epoch = ++searchRequestEpoch;
      searching.value = true;
      searchError.value = '';
      searchRan.value = true;
      expandedSearch.value = null;
      try {
        const params = new URLSearchParams();
        if (searchLevel.value && searchLevel.value !== 'all') params.set('level', searchLevel.value);
        if (searchTool.value) params.set('tool', searchTool.value);
        if (searchKeyword.value) params.set('q', searchKeyword.value);
        const startISO = localToISO(searchStart.value);
        const endISO = localToISO(searchEnd.value);
        if (startISO) params.set('start', startISO);
        if (endISO) params.set('end', endISO);
        params.set('limit', String(searchLimit.value));
        const resp = await api.get(`/api/logs/search?${params.toString()}`);
        if (epoch !== searchRequestEpoch) return;
        searchResults.value = resp.entries || [];
      } catch (e) {
        if (epoch !== searchRequestEpoch) return;
        searchError.value = e.message || 'Search failed';
        searchResults.value = [];
      } finally {
        if (epoch === searchRequestEpoch) searching.value = false;
      }
    }

    function clearSearchFilters() {
      // Retire whatever is airborne: a late response must not resurrect
      // results into the cleared view, and the spinner is owned here.
      searchRequestEpoch++;
      searchLevel.value = 'all';
      searchTool.value = '';
      searchKeyword.value = '';
      searchStart.value = '';
      searchEnd.value = '';
      searchTimePreset.value = '';
      searchLimit.value = 100;
      searchResults.value = [];
      searchRan.value = false;
      searchError.value = '';
      expandedSearch.value = null;
      searching.value = false;
    }

    function toggleSearchExpand(i) {
      expandedSearch.value = expandedSearch.value === i ? null : i;
    }

    function formatSearchTs(entry) {
      if (!entry.timestamp) return '';
      try {
        return new Date(entry.timestamp).toLocaleString();
      } catch {
        return entry.timestamp;
      }
    }

    function searchEntryText(entry) {
      if (entry.type === 'web_action') {
        return `${entry.status || ''} (${entry.execution_time_ms || 0}ms)`;
      }
      return (entry.result_summary || '').slice(0, 200);
    }

    function searchLogLineClass(entry) {
      if (entry.error) return 'log-line-error';
      return 'text-gray-300';
    }

    function formatJson(obj) {
      try {
        return JSON.stringify(obj, null, 2);
      } catch {
        return String(obj);
      }
    }

    // The tab host uses <keep-alive>, so subscription ownership follows
    // activation rather than mount/unmount. Hidden Logs tabs must not retain
    // a live state listener.
    let unsubState = null;
    let logStreamActive = false;

    function activateLogStream() {
      if (logStreamActive) return;
      logStreamActive = true;
      ws.subscribe('logs', onLog);
      subscribed.value = ws.connected;
      wsState.value = ws.state || 'disconnected';
      unsubState = ws.onState((state) => {
        wsState.value = state;
        subscribed.value = state === 'connected';
      });
    }

    function deactivateLogStream() {
      if (!logStreamActive) return;
      logStreamActive = false;
      ws.unsubscribe('logs', onLog);
      if (unsubState) { unsubState(); unsubState = null; }
    }

    // A scrollbar drag routinely ENDS outside the log element (and outside
    // the window), so release is observed globally — otherwise intent stays
    // latched and the next drag's state is wrong.
    onMounted(() => {
      loadCustomLogPresets();
      window.addEventListener('pointerup', onPointerUp);
      window.addEventListener('pointercancel', onPointerUp);
    });
    onActivated(activateLogStream);
    onDeactivated(deactivateLogStream);
    onUnmounted(() => {
      deactivateLogStream();
      window.removeEventListener('pointerup', onPointerUp);
      window.removeEventListener('pointercancel', onPointerUp);
    });

    return {
      mode, counted,
      // Live mode
      logs, paused, autoScroll, levelFilter, textFilter, useRegex, groupByTurn, groupedLogs,
      subscribed, wsState, wsStateLabel, logContainer, filteredLogs, pauseBuffer, pauseDropped,
      showJumpBottom, copiedIndex, regexError, levels,
      logPresets, timeRanges, timeRange,
      toolOnly,
      activeLogPreset, customLogPresets,
      showSaveLogPreset, newLogPresetName,
      hasActiveLogFilters, timeRangeLabel,
      timelineBuckets, timelineMax, timelineSpanLabel, timelineLabelSkip,
      togglePause, clearLogs, exportLogs, logLineClass, levelClass,
      levelChipClass, toggleLevel, copyLine, jumpToBottom, onScroll,
      onUserScrollIntent, onUserScrollKey, onAutoScrollToggle,
      onPointerDown,
      applyLogPreset, applyCustomLogPreset,
      saveLogCustomPreset, removeLogCustomPreset,
      segmentHeight, jumpToTimelineBucket,
      // Search mode
      searchLevel, searchTool, searchKeyword, searchStart, searchEnd,
      searchTimePreset, searchLimit, searchLimits,
      searching, searchRan, searchError, searchResults, searchStats,
      expandedSearch,
      switchToSearch, runSearch, clearSearchFilters, toggleSearchExpand,
      formatSearchTs, searchEntryText, searchLogLineClass, formatJson,
      applySearchTimePreset,
    };
  },
};
