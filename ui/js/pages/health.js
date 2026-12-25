/**
 * Odin Management UI — Health Dashboard Page
 * All component health at a glance: Codex, SSH hosts, DB, knowledge, etc.
 */
import { api } from '../api.js';
import { counted, formatTime } from '../utils.js';
import { computed, onActivated, onDeactivated, onMounted, onUnmounted, ref } from 'vue';
import { useRequestOwner } from '../request-owner.js';


const STATUS_COLORS = {
  ok: 'text-green-400',
  degraded: 'text-yellow-400',
  down: 'text-red-400',
  unconfigured: 'text-gray-500',
};

const STATUS_ICONS = { ok: 'success', degraded: 'warning', down: 'error', unconfigured: 'minus' };

const OVERALL_COLORS = {
  healthy: 'text-green-400',
  degraded: 'text-yellow-400',
  unhealthy: 'text-red-400',
};

/** Names as people write them; any other component is shown in title case. */
const COMPONENT_NAMES = { compat: 'OpenAI-compatible', mcp: 'MCP Servers', ssh_hosts: 'SSH Hosts' };

export default {
  template: `
    <div class="p-6 page-fade-in" role="region" aria-label="Health Dashboard">
      <!-- Loading skeleton -->
      <div v-if="loading" class="space-y-4" role="status" aria-label="Loading health data">
        <div class="hm-card" style="padding:1.5rem;">
          <div class="skeleton skeleton-text" style="width:200px;"></div>
          <div class="skeleton skeleton-text" style="width:300px;"></div>
        </div>
        <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
          <div v-for="n in 8" :key="n" class="hm-card" style="padding:1rem;">
            <div class="skeleton skeleton-text" style="width:80%;"></div>
            <div class="skeleton skeleton-text" style="width:60%;"></div>
          </div>
        </div>
      </div>

      <!-- Error state -->
      <!-- Full-page error ONLY when there is nothing to show. A failed
           background refresh must not replace data we already have:
           one 502 during a restart used to blank a page that had been
           rendering fine, until the next poll a full interval later. -->
      <div v-else-if="error && !hasData" class="hm-card border-red-900 error-state" role="alert">
        <span class="error-icon" aria-hidden="true"><odin-icon name="warning" :size="21" /></span>
        <p class="text-red-400">{{ error }}</p>
        <button @click="retry" class="btn btn-ghost text-xs">Retry</button>
      </div>

      <div v-else>
        <div v-if="error && hasData" class="hm-card border-amber-900 mb-3" role="status" aria-live="polite">
          <p class="text-amber-400 text-sm text-break">Last refresh failed: {{ error }} — showing the most recent data.</p>
        </div>
        <!-- Overall status banner -->
        <div class="hm-card mb-4" style="padding:1.25rem 1.5rem;">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.75rem;">
            <div style="display:flex;align-items:center;gap:0.75rem;">
              <span :class="overallColor" aria-hidden="true"><odin-icon :name="overallIcon" :size="26" /></span>
              <div>
                <div class="text-lg font-semibold" :class="overallColor">{{ overallLabel }}</div>
                <div class="text-xs text-gray-400">
                  {{ data.healthy_count }} healthy, {{ data.degraded_count }} degraded, {{ data.down_count }} down, {{ data.unconfigured_count }} unconfigured
                </div>
              </div>
            </div>
            <div style="display:flex;align-items:center;gap:0.75rem;">
              <span class="text-xs text-gray-500">Updated {{ formatTime(data.checked_at) }}</span>
              <button @click="fetchHealth" class="btn btn-ghost text-xs" :disabled="refreshing">
                <odin-icon name="refresh" :size="14" :class="{ 'animate-spin': refreshing }" />
                {{ refreshing ? 'Refreshing...' : 'Refresh' }}
              </button>
            </div>
          </div>
        </div>

        <!-- Component cards grid -->
        <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3 mb-4">
          <div v-for="c in components" :key="c.name"
               class="hm-card health-card"
               :class="'health-card-' + c.status">
            <div class="health-card-header">
              <span class="health-card-icon" :class="statusColor(c.status)"><odin-icon :name="statusIcon(c.status)" :size="18" /></span>
              <span class="health-card-name">{{ formatName(c.name) }}</span>
              <span class="badge" :class="badgeClass(c.status)">{{ c.status }}</span>
            </div>
            <div class="health-card-detail">{{ c.detail }}</div>

            <!-- SSH hosts expanded view -->
            <div v-if="c.name === 'ssh_hosts' && c.metadata && c.metadata.hosts && c.metadata.hosts.length > 0"
                 class="health-card-meta">
              <div class="text-xs text-gray-500 mb-1">Configured hosts:</div>
              <div v-for="h in c.metadata.hosts" :key="h.alias" class="health-host-item">
                <span class="inline-flex items-center gap-1.5 text-xs">
                  <span class="health-host-dot"
                        :class="h.pool_connected === true ? 'dot-connected' : (h.pool_connected === false ? 'dot-idle' : 'dot-unknown')"></span>
                  <span class="text-break">{{ h.alias }}</span>
                </span>
                <span class="text-xs text-gray-500 text-break">{{ h.ssh_user }}@{{ h.address }}</span>
                <span class="text-xs text-gray-600">({{ h.os }})</span>
              </div>
              <div v-if="c.metadata.pool_enabled" class="text-xs text-gray-500 mt-1">
                Pool: {{ c.metadata.active_connections || 0 }} active,
                {{ c.metadata.total_reused || 0 }} reused,
                {{ c.metadata.total_opened || 0 }} opened
              </div>
            </div>

            <!-- Codex metadata -->
            <div v-if="c.name === 'codex' && c.metadata" class="health-card-meta">
              <div class="health-meta-row">
                <span class="text-xs text-gray-500">Model:</span>
                <span class="text-xs">{{ c.metadata.model || 'unknown' }}</span>
              </div>
              <div class="health-meta-row">
                <span class="text-xs text-gray-500">Circuit:</span>
                <span class="text-xs" :class="circuitColor(c.metadata.circuit_breaker)">{{ c.metadata.circuit_breaker }}</span>
              </div>
              <div class="health-meta-row">
                <span class="text-xs text-gray-500">Pool:</span>
                <span class="text-xs">{{ c.metadata.http_pool_active_connections || 0 }}/{{ c.metadata.http_pool_max_connections || 0 }} connections</span>
              </div>
              <div class="health-meta-row">
                <span class="text-xs text-gray-500">Requests:</span>
                <span class="text-xs">{{ c.metadata.http_pool_total_requests || 0 }} total</span>
              </div>
            </div>

            <!-- Knowledge metadata -->
            <div v-if="c.name === 'knowledge' && c.metadata" class="health-card-meta">
              <div class="health-meta-row">
                <span class="text-xs text-gray-500">Chunks:</span>
                <span class="text-xs">{{ c.metadata.chunks || 0 }}</span>
              </div>
              <div class="health-meta-row">
                <span class="text-xs text-gray-500">Vector search:</span>
                <span class="text-xs" :class="c.metadata.vector_search ? 'text-green-400' : 'text-yellow-400'">
                  {{ c.metadata.vector_search ? 'enabled' : 'full-text only' }}
                </span>
              </div>
            </div>

            <!-- Sessions metadata -->
            <div v-if="c.name === 'sessions' && c.metadata" class="health-card-meta">
              <div class="health-meta-row">
                <span class="text-xs text-gray-500">Active:</span>
                <span class="text-xs">{{ counted(c.metadata.count, 'session') }}</span>
              </div>
              <div class="health-meta-row">
                <span class="text-xs text-gray-500">Tokens:</span>
                <span class="text-xs">{{ formatNumber(c.metadata.total_tokens || 0) }}</span>
              </div>
              <div v-if="c.metadata.over_budget > 0" class="health-meta-row">
                <span class="text-xs text-yellow-400">{{ c.metadata.over_budget }} over budget</span>
              </div>
            </div>

            <!-- Generic count metadata for scheduler/loops/agents -->
            <div v-if="(c.name === 'scheduler' || c.name === 'loops' || c.name === 'agents') && c.metadata" class="health-card-meta">
              <div v-for="(val, key) in c.metadata" :key="key" class="health-meta-row">
                <span class="text-xs text-gray-500">{{ formatName(key) }}:</span>
                <span class="text-xs">{{ val }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>`,

  setup() {
    const data = ref({});
    const loading = ref(true);
    const error = ref(null);
    // Set only after a response actually arrives. The initial value of
    // `data` is a placeholder shape in some pages, so its truthiness cannot
    // distinguish "never loaded" from "loaded and now stale".
    const hasData = ref(false);
    const refreshing = ref(false);

    const components = computed(() => data.value.components || []);

    const overallColor = computed(() => OVERALL_COLORS[data.value.overall] || 'text-gray-400');
    const overallIcon = computed(() => {
      if (data.value.overall === 'healthy') return 'success';
      if (data.value.overall === 'degraded') return 'warning';
      if (data.value.overall === 'unhealthy') return 'error';
      return 'minus';
    });
    const overallLabel = computed(() => {
      const o = data.value.overall;
      if (o === 'healthy') return 'All Systems Healthy';
      if (o === 'degraded') return 'Some Systems Degraded';
      if (o === 'unhealthy') return 'System Issues Detected';
      return 'Unknown';
    });

    function statusColor(status) { return STATUS_COLORS[status] || 'text-gray-400'; }
    function statusIcon(status) { return STATUS_ICONS[status] || 'info'; }
    function badgeClass(status) {
      if (status === 'ok') return 'badge-success';
      if (status === 'degraded') return 'badge-warning';
      if (status === 'down') return 'badge-danger';
      return 'badge-info';
    }
    function circuitColor(state) {
      if (state === 'closed') return 'text-green-400';
      if (state === 'half_open') return 'text-yellow-400';
      if (state === 'open') return 'text-red-400';
      return 'text-gray-400';
    }

    function formatName(name) {
      return COMPONENT_NAMES[name] || name.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
    }

    function formatTime(ts) {
      if (!ts) return '\u2014';
      try {
        const d = new Date(ts);
        return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
      } catch { return ts; }
    }

    function formatNumber(n) {
      if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M';
      if (n >= 1000) return (n / 1000).toFixed(1) + 'K';
      return String(n);
    }

    const ownHealth = useRequestOwner(() => { loading.value = false; refreshing.value = false; });
    async function fetchHealth() {
      const current = ownHealth();
      refreshing.value = true;
      try {
        const next = await api.get('/api/health/components');
        if (!current()) return;
        data.value = next;
        error.value = null;
        hasData.value = true;
      } catch (e) {
        if (!current()) return;
        error.value = e.message;
      } finally {
        if (current()) {
        loading.value = false;
        refreshing.value = false;
        }
      }
    }

    function retry() {
      loading.value = true;
      error.value = null;
      fetchHealth();
    }

    let interval = null;
    let armed = false;

    function arm() {
      if (armed) return;
      armed = true;
      // Vue fires BOTH onMounted and onActivated on the initial keep-alive
      // mount, so arming must be idempotent — otherwise the websocket
      // handler is registered twice and unsubscribe() (which removes one
      // occurrence) leaves a live copy behind on every visit.
      // Tabs live inside <keep-alive> (tabbed-page.js), so switching away
      // DEACTIVATES this component without unmounting it. Anything armed in
      // onMounted would keep running invisibly until a top-level route change.
      // Same pattern as loops.js/agents.js/logs.js.
      fetchHealth();
      if (!interval) interval = setInterval(fetchHealth, 30000);
    }

    function disarm() {
      if (!armed) return;
      armed = false;
      if (interval) { clearInterval(interval); interval = null; }
    }

    onMounted(arm);
    onActivated(arm);
    onDeactivated(disarm);
    onUnmounted(disarm);

    return {
      data, hasData, loading, error, refreshing, components,
      overallColor, overallIcon, overallLabel,
      statusColor, statusIcon, badgeClass, circuitColor,
      counted, formatName, formatTime, formatNumber,
      fetchHealth, retry,
    };
  },
};
