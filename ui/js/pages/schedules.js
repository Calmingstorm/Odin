/**
 * Odin Management UI — Schedules Page
 * View/create/delete scheduled tasks with execution history and failure tracking
 */
import { api } from '../api.js';
import { toast } from '../toast.js';
import { confirmDialog } from '../confirm.js';
import { formatTs, formatAge, formatDuration, pieces } from '../utils.js';
import { computed, onActivated, onDeactivated, onMounted, onUnmounted, ref, watch } from 'vue';
import { useRequestOwner } from '../request-owner.js';
import {
  analyzeLocalDateTime, browserTimeZone, enforceExclusiveTiming, formatInZone, timeZoneNames,
} from '../schedule-time.js';

const AVAILABILITY_POLL_MS = 5000;

// Each field moves to a new line as a unit. Within a field only a comma
// permits a break, never the hyphen in a range or the slash in a step.
function cronFields(cron) {
  return String(cron).trim().split(/\s+/).map(field => field.split(/(?<=,)/));
}

export function normalizeScheduleAvailability(status) {
  const available = status?.available === true;
  const reason = typeof status?.reason === 'string' ? status.reason : 'provider_error';
  return { available, reason, epoch: Number.isInteger(status?.epoch) ? status.epoch : null };
}

export function scheduleAvailabilityMessage(status) {
  if (status.available) return '';
  switch (status.reason) {
    case 'unavailable': return 'Scheduling is not configured.';
    case 'connecting': return 'Scheduling is connecting.';
    case 'disconnected': return 'Scheduling is disconnected.';
    case 'provider_error': return 'Scheduling status provider failed.';
    default: return 'Scheduling is unavailable.';
  }
}

export function availabilityFromApiError(error) {
  if (error?.status !== 503 || !error?.data?.connection) return null;
  return normalizeScheduleAvailability(error.data.connection);
}

export function scheduleActionRequiresConnection(action) {
  return !action?.web_chat && (action?.action ?? action) !== 'webhook';
}

export function scheduleActionAvailable(status, action) {
  return !scheduleActionRequiresConnection(action) || status?.available === true;
}

function blankForm() {
  return {
    description: '',
    action: 'reminder',
    channel_id: '',
    cron: '',
    cron_timezone: browserTimeZone(),
    run_at: '',
    message: '',
    tool_name: '',
    tool_input_str: '',
    steps_str: '',
    report_format: '',
    webhook_url: '',
    webhook_method: 'POST',
    webhook_headers_str: '',
    webhook_body: '',
    webhook_expected_status_str: '',
  };
}

export function resolveScheduleRearmInstant(analysis, occurrence = null) {
  if (analysis?.state === 'ok') return analysis.instant.toISOString();
  if (analysis?.state === 'ambiguous') {
    if (occurrence === null || occurrence === undefined || occurrence === '') {
      throw new Error('Choose which occurrence of this repeated local time to use.');
    }
    const choice = analysis.options[Number(occurrence)];
    if (!choice?.instant) throw new Error('Choose a valid occurrence of this local time.');
    return choice.instant.toISOString();
  }
  if (analysis?.state === 'nonexistent') {
    throw new Error('That local time does not exist because clocks skip it. Choose another time.');
  }
  throw new Error('Enter a valid new one-time run time.');
}

export default {
  template: `
    <div class="p-6 page-fade-in">
      <div class="flex items-start justify-between mb-4 flex-wrap gap-3">
        <div>
          <h1 class="text-xl font-semibold">Schedules</h1>
          <p class="page-lede">Create, inspect, and run recurring or one-time automation.</p>
        </div>
        <div class="flex gap-2">
          <button @click="showCreate = !showCreate" class="btn btn-primary text-xs">
            {{ showCreate ? 'Cancel' : 'New Schedule' }}
          </button>
          <button @click="fetchSchedules" class="btn btn-ghost text-xs" :disabled="loading">
            {{ loading ? 'Loading...' : 'Refresh' }}
          </button>
        </div>
      </div>

      <div v-if="!schedulingAvailable" class="hm-card border-yellow-900 mb-4 text-xs text-yellow-300" role="status">
        {{ schedulingAvailabilityMessage }} Discord-delivered actions cannot be created, run, or resumed. Outbound HTTP webhooks remain available.
      </div>

      <!-- Create form -->
      <div v-if="showCreate" class="hm-card form-panel mb-4">
        <h2 class="text-sm font-medium mb-3">Create Schedule</h2>

        <div class="mb-3">
          <label class="text-gray-400 text-xs block mb-1">Description
          <input v-model="form.description" type="text" class="hm-input"
                 placeholder="e.g. Daily disk check" />
          </label>
        </div>

        <div class="grid grid-cols-1 md:grid-cols-2 gap-3 mb-3">
          <div>
            <label class="text-gray-400 text-xs block mb-1">Action Type
            <select v-model="form.action" class="hm-input">
              <option value="reminder">Reminder</option>
              <option value="check">Check (tool call)</option>
              <option value="workflow">Workflow (multi-step)</option>
              <option value="digest">Digest</option>
              <option value="webhook">Outbound HTTP webhook</option>
            </select>
            </label>
          </div>
          <div v-if="form.action !== 'webhook'">
            <label class="text-gray-400 text-xs block mb-1">Channel ID
            <input v-model="form.channel_id" type="text" class="hm-input"
                   placeholder="Discord channel ID" />
            </label>
          </div>
        </div>

        <p class="text-xs text-gray-500 mb-2">Choose one timing mode. Entering a Cron expression clears One-Time, and entering a One-Time value clears Cron.</p>
        <div class="grid grid-cols-1 md:grid-cols-2 gap-3 mb-3">
          <div>
            <span class="text-gray-400 text-xs block mb-1">Cron Expression</span>
            <div class="flex gap-2">
              <input v-model="form.cron" type="text" class="hm-input"
                     placeholder="e.g. 0 */6 * * *" @input="onCronInput($event.target.value)" />
              <button @click="validateCron" class="btn btn-ghost text-xs whitespace-nowrap"
                      :disabled="!form.cron.trim() || validatingCron">
                {{ validatingCron ? '...' : 'Validate' }}
              </button>
            </div>
            <!-- Cron helper -->
            <div v-if="cronResult" class="mt-2 text-xs">
              <div v-if="cronResult.valid" class="text-green-400">
                Valid. Next runs on the {{ cronResult.zone }} clock:
                <div v-for="(run, i) in cronResult.next_runs" :key="i" class="text-gray-400 ml-2">
                  {{ formatInZone(run, cronResult.zone) }} ({{ formatFuture(run) }})
                </div>
              </div>
              <div v-else class="text-red-400">{{ cronResult.error }}</div>
            </div>
            <!-- Quick cron presets -->
            <div class="flex flex-wrap gap-1 mt-2">
              <button v-for="p in cronPresets" :key="p.expr"
                      @click="form.cron = p.expr; onCronInput()"
                      class="cron-preset-btn">
                {{ p.label }}
              </button>
            </div>
            <label class="text-gray-400 text-xs block mt-2">Time zone of the cron expression
            <input v-model="form.cron_timezone" type="text" class="hm-input" placeholder="UTC"
                   list="schedule-time-zones" autocomplete="off" spellcheck="false"
                   @input="onZoneInput($event.target.value)" />
            </label>
            <datalist id="schedule-time-zones">
              <option v-for="zone in timeZones" :key="zone" :value="zone"></option>
            </datalist>
            <p class="text-xs text-gray-500 mt-1">
              {{ form.cron_timezone.trim() ? 'Clear it to use UTC.' : 'Empty: the expression runs on the UTC clock.' }}
            </p>
          </div>
          <div>
            <label class="text-gray-400 text-xs block mb-1">One-Time (your local time)
            <input v-model="form.run_at" type="datetime-local" step="1" class="hm-input" @input="onRunAtInput($event.target.value)" />
            </label>
            <p v-if="runAtAnalysis.state === 'nonexistent'" class="text-xs text-red-400 mt-1" role="alert">
              That local time does not exist — clocks skip it when daylight saving begins. Choose another time.
            </p>
            <div v-else-if="runAtAnalysis.state === 'ambiguous'" class="mt-1">
              <p class="text-xs text-amber-400" role="alert">
                That local time happens twice when daylight saving ends. Choose which one:
              </p>
              <select v-model="runAtOccurrence" class="hm-select text-xs mt-1">
                <option :value="null">Choose an occurrence…</option>
                <option v-for="(opt, i) in runAtAnalysis.options" :key="opt.iso" :value="i">
                  {{ opt.offset }} — {{ opt.iso }}
                </option>
              </select>
            </div>
            <p v-else-if="runAtAnalysis.state === 'invalid'" class="text-xs text-red-400 mt-1" role="alert">
              That is not a valid date and time.
            </p>
            <p v-if="runAtUtcPreview" class="text-xs text-gray-500 mt-1">
              Fires at {{ runAtUtcPreview }}
            </p>
          </div>
        </div>

        <div v-if="form.action === 'reminder'" class="mb-3">
          <label class="text-gray-400 text-xs block mb-1">Message
          <input v-model="form.message" type="text" class="hm-input"
                 placeholder="Reminder message..." />
          </label>
        </div>

        <div v-if="form.action === 'check'" class="grid grid-cols-1 md:grid-cols-2 gap-3 mb-3">
          <div>
            <label class="text-gray-400 text-xs block mb-1">Tool Name
            <input v-model="form.tool_name" type="text" class="hm-input"
                   placeholder="e.g. run_command" />
            </label>
          </div>
          <div>
            <label class="text-gray-400 text-xs block mb-1">Tool Input (JSON)
            <input v-model="form.tool_input_str" type="text" class="hm-input"
                   placeholder='e.g. {"host":"server1"}' />
            </label>
          </div>
          <div>
            <label class="text-gray-400 text-xs block mb-1">Report Format
            <select v-model="form.report_format" class="hm-input">
              <option value="">Plain text</option>
              <option value="paginated_embed_v1">Paginated embeds (paginated_embed_v1)</option>
            </select>
            </label>
            <p class="text-xs text-gray-500 mt-1">
              Requires the command to emit the generic paginated JSON contract.
            </p>
          </div>
        </div>

        <div v-if="form.action === 'workflow'" class="mb-3">
          <label class="text-gray-400 text-xs block mb-1">Workflow Steps (JSON array)
            <textarea v-model="form.steps_str" class="hm-input font-mono" rows="6"
              placeholder='[{"tool_name":"run_command","tool_input":{"host":"server1","command":"uptime"},"on_failure":"abort"}]'></textarea>
          </label>
          <p class="text-xs text-gray-500">Each step requires tool_name and a tool_input object. Optional: description, condition, on_failure (abort or continue).</p>
        </div>

        <div v-if="form.action === 'webhook'" class="mb-3">
          <div class="grid grid-cols-1 md:grid-cols-2 gap-3 mb-3">
            <div>
              <label class="text-gray-400 text-xs block mb-1">URL
              <input v-model="form.webhook_url" type="url" class="hm-input"
                     placeholder="https://example.com/hook" />
              </label>
            </div>
            <div>
              <label class="text-gray-400 text-xs block mb-1">HTTP Method
              <select v-model="form.webhook_method" class="hm-input">
                <option value="POST">POST</option>
                <option value="PUT">PUT</option>
                <option value="PATCH">PATCH</option>
                <option value="GET">GET</option>
                <option value="DELETE">DELETE</option>
              </select>
              </label>
            </div>
          </div>
          <div class="grid grid-cols-1 md:grid-cols-2 gap-3 mb-3">
            <div>
              <label class="text-gray-400 text-xs block mb-1">Headers (JSON object)
              <input v-model="form.webhook_headers_str" type="text" class="hm-input"
                     placeholder='e.g. {"Content-Type":"application/json"}' />
              </label>
            </div>
            <div>
              <label class="text-gray-400 text-xs block mb-1">Expected Status Codes
              <input v-model="form.webhook_expected_status_str" type="text" class="hm-input"
                     placeholder="e.g. 200, 201, 204" />
              </label>
            </div>
          </div>
          <div>
            <label class="text-gray-400 text-xs block mb-1">Request Body
            <textarea v-model="form.webhook_body" class="hm-input" rows="3"
                      placeholder="Optional text or JSON body"></textarea>
            </label>
          </div>
        </div>

        <div v-if="createError" class="mb-3 text-red-400 text-sm">{{ createError }}</div>

        <button @click="doCreate" class="btn btn-primary text-xs" :disabled="creating || !selectedActionAvailable">
          {{ creating ? 'Creating...' : 'Create' }}
        </button>
      </div>

      <!-- Schedule list -->
      <div v-if="loading && schedules.length === 0" class="space-y-2">
        <div v-for="n in 4" :key="n" class="skeleton skeleton-row"></div>
      </div>
      <div v-else-if="error" class="hm-card border-red-900 error-state" role="alert">
        <span class="error-icon" aria-hidden="true"><odin-icon name="warning" :size="22" /></span>
        <p class="text-red-400">{{ error }}</p>
        <button @click="fetchSchedules" class="btn btn-ghost text-xs">Retry</button>
      </div>
      <div v-else-if="schedules.length === 0 && !showCreate" class="hm-card empty-state">
        <span class="empty-state-icon"><odin-icon name="calendar" :size="23" /></span>
        <span class="empty-state-text">No scheduled tasks</span>
        <span class="empty-state-hint">Click "New Schedule" to set up automated checks or reminders</span>
      </div>
      <div v-else-if="schedules.length > 0">
        <!-- Summary cards -->
        <div class="grid grid-cols-2 md:grid-cols-4 gap-3 mb-4">
          <div class="hm-card text-center">
            <div class="text-2xl font-bold">{{ schedules.length }}</div>
            <div class="text-gray-400 text-xs">Total</div>
          </div>
          <div class="hm-card text-center">
            <div class="text-2xl font-bold">{{ cronCount }}</div>
            <div class="text-gray-400 text-xs">Recurring</div>
          </div>
          <div class="hm-card text-center">
            <div class="text-2xl font-bold">{{ oneTimeCount }}</div>
            <div class="text-gray-400 text-xs">One-Time</div>
          </div>
          <div v-if="webhookCount > 0" class="hm-card text-center">
            <div class="text-2xl font-bold">{{ webhookCount }}</div>
            <div class="text-gray-400 text-xs">Webhook</div>
          </div>
          <div v-if="pausedCount > 0" class="hm-card text-center">
            <div class="text-2xl font-bold text-yellow-400">{{ pausedCount }}</div>
            <div class="text-gray-400 text-xs">Paused</div>
          </div>
          <div v-if="failingCount > 0" class="hm-card text-center">
            <div class="text-2xl font-bold text-red-400">{{ failingCount }}</div>
            <div class="text-gray-400 text-xs">Failing</div>
          </div>
        </div>

        <div class="table-responsive">
        <table class="hm-table">
          <thead>
            <tr>
              <th></th>
              <th>Description</th>
              <th>Type</th>
              <th class="mobile-hide">Schedule</th>
              <th class="mobile-hide">Last Run</th>
              <th class="mobile-hide">Status</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="s in schedules" :key="s.id">
            <tr :class="{ 'opacity-50': s.paused }">
              <td class="text-center" style="width:40px;">
                <button class="row-expander" @click="toggleExpand(s.id)" :aria-expanded="expandedId === s.id" :aria-label="(expandedId === s.id ? 'Collapse ' : 'Expand ') + s.description">
                  <odin-icon :name="expandedId === s.id ? 'chevronUp' : 'chevronDown'" :size="15" />
                </button>
              </td>
              <td class="text-sm">
                <template v-for="(part, n) in pieces(s.description)" :key="n">{{ part }}<wbr /></template>
                <span v-if="s.consecutive_failures > 0" class="ml-1 inline-block max-w-full text-red-400 text-xs font-mono">
                  ({{ s.consecutive_failures }} fail{{ s.consecutive_failures > 1 ? 's' : '' }})
                </span>
              </td>
              <td>
                <span v-if="s.paused" class="badge badge-danger mr-1">paused</span>
                <span v-if="s.inert_reason" class="badge badge-danger mr-1">inert</span>
                <span v-if="s.retry_at" class="badge badge-warning mr-1">retrying</span>
                <span v-if="s.trigger" class="badge badge-warning">webhook</span>
                <span v-else-if="s.one_time" class="badge badge-info sm:whitespace-nowrap">one-time</span>
                <span v-else class="badge badge-success">cron</span>
              </td>
              <td class="text-sm text-gray-400 font-mono mobile-hide">
                <template v-if="s.cron">
                  <template v-for="(field, i) in cronFields(s.cron)" :key="i">
                    {{ i ? ' ' : '' }}<span class="inline-block max-w-full">
                      <span v-for="(part, j) in field" :key="j" class="inline-block whitespace-nowrap">{{ part }}</span>
                    </span>
                  </template>
                  <div class="text-xs text-gray-500"><template v-for="(part, n) in pieces(s.timezone || 'UTC')" :key="n">{{ part }}<wbr /></template></div>
                </template>
                <span v-else-if="s.run_at" class="break-keep">{{ formatTs(s.run_at) }}</span>
                <span v-else-if="s.trigger">{{ s.trigger.source || 'webhook' }}</span>
                <span v-else>-</span>
              </td>
              <td class="text-sm mobile-hide">
                <span v-if="s.last_run" class="text-gray-300">{{ formatAge(s.last_run) }}</span>
                <span v-else class="text-gray-600">never</span>
              </td>
              <td class="text-sm mobile-hide">
                <span v-if="s.last_error" class="text-red-400" :title="s.last_error">failed</span>
                <span v-else-if="s.last_run" class="text-green-400">ok</span>
                <span v-else class="text-gray-600">-</span>
              </td>
              <!-- Prefer one line, but let the buttons stack if a localized timestamp needs the room. -->
              <td class="whitespace-nowrap" :class="s.consecutive_failures > 0 ? 'sm:w-[18rem]' : 'sm:w-[14rem]'">
                <div class="flex gap-1 sm:flex-wrap max-sm:flex-col">
                  <button @click="doTogglePause(s)" class="btn btn-ghost text-xs"
                          :disabled="togglingId === s.id || (s.paused && !actionAvailable(s))"
                          :title="s.paused ? 'Resume this schedule' : 'Pause this schedule'">
                    {{ togglingId === s.id ? '...' : (s.paused ? 'Resume' : 'Pause') }}
                  </button>
                  <button @click="doRunNow(s)" class="btn btn-ghost text-xs"
                          :disabled="runningId === s.id || !actionAvailable(s)"
                          title="Trigger this schedule immediately">
                    {{ runningId === s.id ? '...' : 'Run' }}
                  </button>
                  <button v-if="s.consecutive_failures > 0"
                          @click="doResetFailures(s.id)" class="btn btn-ghost text-xs"
                          :disabled="resettingId === s.id"
                          title="Reset failure counters and pending retries">
                    {{ resettingId === s.id ? '...' : 'Reset' }}
                  </button>
                  <button @click="doDelete(s.id)" class="btn btn-danger text-xs"
                          :disabled="deletingId === s.id">
                    {{ deletingId === s.id ? '...' : 'Delete' }}
                  </button>
                </div>
              </td>
            </tr>
            <!-- Expanded detail row -->
            <tr v-if="expandedId === s.id">
              <td :colspan="7" class="p-0">
                <div class="p-4" style="background: rgba(255,255,255,0.02);">
                  <!-- Failure detail -->
                  <div v-if="s.inert_reason" class="mb-3 p-2 rounded" style="background: rgba(245,158,11,0.1);">
                    <div class="text-xs text-yellow-400 font-medium mb-1">Schedule is inert</div>
                    <div class="text-xs text-yellow-200 text-break">{{ s.inert_reason }}</div>
                    <div v-if="s.one_time" class="mt-3 p-2 rounded" style="background: rgba(0,0,0,0.15);">
                      <label class="text-xs text-gray-300 block mb-1">New one-time run time (your local time)
                        <input type="datetime-local" step="1" class="hm-input mt-1"
                               :value="rearmRunAt[s.id] || ''"
                               @input="setRearmRunAt(s.id, $event.target.value)" />
                      </label>
                      <p v-if="rearmAnalysis(s).state === 'nonexistent'" class="text-xs text-red-400" role="alert">
                        That local time does not exist. Choose another time.
                      </p>
                      <div v-else-if="rearmAnalysis(s).state === 'ambiguous'" class="mt-1">
                        <label class="text-xs text-amber-300">This local time happens twice. Choose an occurrence:
                          <select class="hm-select text-xs mt-1"
                                  :value="rearmOccurrences[s.id] ?? ''"
                                  @change="setRearmOccurrence(s.id, $event.target.value)">
                            <option value="">Choose an occurrence…</option>
                            <option v-for="(option, i) in rearmAnalysis(s).options" :key="option.iso" :value="i">
                              {{ option.offset }} — {{ option.iso }}
                            </option>
                          </select>
                        </label>
                      </div>
                      <button @click="doRearmSchedule(s)" class="btn btn-primary text-xs mt-2"
                              :disabled="rearmingId === s.id">
                        {{ rearmingId === s.id ? '...' : 'Set new run time and re-arm' }}
                      </button>
                    </div>
                  </div>
                  <div v-if="s.last_error" class="mb-3 p-2 rounded" style="background: rgba(239,68,68,0.1);">
                    <div class="text-xs text-red-400 font-medium mb-1">Last Error</div>
                    <div class="text-xs text-red-300 font-mono text-break">{{ s.last_error }}</div>
                    <div class="text-xs text-gray-500 mt-1">
                      {{ s.last_error_at ? formatAge(s.last_error_at) : '' }}
                      <span v-if="s.retry_at"> · Next retry: {{ formatFuture(s.retry_at) }}</span>
                      <span v-if="s.retry_count > 0"> · Retry {{ s.retry_count }}/{{ s.max_retries }}</span>
                    </div>
                  </div>

                  <!-- Schedule details: every cell is label-above-value so the
                       band stays uniform whether the value is text or the
                       report select (audit 4.5 — mixed inline/stacked cells
                       made the first detail row ragged). -->
                  <div class="sched-detail-grid mb-3 text-xs">
                    <div><span class="sched-detail-label">ID</span><span class="font-mono">{{ s.id }}</span></div>
                    <div><span class="sched-detail-label">Action</span><span>{{ s.action }}</span></div>
                    <div v-if="s.action === 'check'">
                      <label class="sched-detail-label" :for="'report-format-' + s.id">Report</label>
                      <select :id="'report-format-' + s.id"
                              :value="s.report_format || ''"
                              @change="doUpdateReportFormat(s, $event.target.value)"
                              class="hm-input text-xs"
                              :disabled="reportUpdatingId === s.id">
                        <option value="">Plain text</option>
                        <option value="paginated_embed_v1">Paginated embeds</option>
                      </select>
                    </div>
                    <div v-else><span class="sched-detail-label">Report</span><span>plain text</span></div>
                    <div><span class="sched-detail-label">Next run</span>
                      <span v-if="s.next_run">{{ formatFuture(s.next_run) }}</span>
                      <span v-else>{{ s.cron || s.one_time ? 'none' : 'on trigger' }}</span>
                    </div>
                    <div v-if="s.cron" class="text-break"><span class="sched-detail-label">Time zone</span><span>{{ s.timezone || 'UTC' }}</span></div>
                    <div><span class="sched-detail-label">Created</span><span>{{ formatTs(s.created_at) }}</span></div>
                  </div>

                  <!-- Execution history -->
                  <div class="text-xs font-medium text-gray-400 mb-2">Execution History</div>
                  <div v-if="historyLoading" class="text-xs text-gray-500">Loading...</div>
                  <div v-else-if="historyError" class="text-xs text-red-400" role="alert">{{ historyError }}</div>
                  <div v-else-if="history.length === 0" class="text-xs text-gray-600">No execution history yet.</div>
                  <table v-else class="hm-table text-xs">
                    <thead>
                      <tr>
                        <th>Time</th>
                        <th>Status</th>
                        <th>Duration</th>
                        <th>Error</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="(h, i) in history" :key="i">
                        <td>{{ formatAge(h.timestamp) }}</td>
                        <td>
                          <span v-if="h.status === 'success'" class="text-green-400">success</span>
                          <span v-else class="text-red-400">failure</span>
                        </td>
                        <td class="font-mono">{{ formatMs(h.duration_ms) }}</td>
                        <td class="text-red-300 font-mono text-break" style="max-width:300px;">
                          {{ h.error || '-' }}
                        </td>
                      </tr>
                    </tbody>
                  </table>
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
    const schedules = ref([]);
    const loading = ref(true);
    const error = ref(null);
    const schedulingAvailability = ref(normalizeScheduleAvailability(null));
    const schedulingAvailable = computed(() => schedulingAvailability.value.available);
    const schedulingAvailabilityMessage = computed(
      () => scheduleAvailabilityMessage(schedulingAvailability.value)
    );
    let availabilityPollTimer = null;

    // Create form
    const showCreate = ref(false);
    const form = ref(blankForm());
    const timeZones = timeZoneNames();
    const creating = ref(false);
    const createError = ref(null);
    const selectedActionAvailable = computed(
      () => scheduleActionAvailable(schedulingAvailability.value, form.value.action)
    );

    function actionAvailable(action) {
      return scheduleActionAvailable(schedulingAvailability.value, action);
    }
    // Echo the submitted instant back in the operator's own locale, so the
    // local-vs-UTC translation is visible BEFORE clicking Create rather than
    // discovered afterwards in the list.
    // Which occurrence the operator picked when a local time happens twice.
    // NULL until they actually pick: defaulting to 0 made "choose one" a
    // fiction — Create succeeded without the selector ever being touched.
    const runAtOccurrence = ref(null);
    const runAtAnalysis = computed(() => analyzeLocalDateTime(form.value.run_at));
    // A choice belongs to the wall clock it was made for. Without this, picking
    // an occurrence for one ambiguous date silently carried into another.
    watch(() => form.value.run_at, () => { runAtOccurrence.value = null; });
    const runAtChosen = computed(() => {
      const a = runAtAnalysis.value;
      if (a.state === 'ok') return a.instant;
      if (a.state === 'ambiguous' && runAtOccurrence.value !== null) {
        return a.options[runAtOccurrence.value]?.instant || null;
      }
      return null;
    });
    const runAtUtcPreview = computed(() => {
      const instant = runAtChosen.value;
      if (!instant) return '';
      return `${instant.toLocaleString()} local — ${instant.toISOString()} UTC`;
    });

    // Cron validation
    const cronResult = ref(null);
    const validatingCron = ref(false);
    // A preview belongs to the expression and the zone it was asked for: once
    // either changes, the one on screen goes and a late answer is not shown.
    let cronCheck = 0;
    function clearCronResult() {
      cronCheck += 1;
      cronResult.value = null;
      validatingCron.value = false;
    }
    const cronPresets = [
      { label: 'Every hour', expr: '0 * * * *' },
      { label: 'Every 6h', expr: '0 */6 * * *' },
      { label: 'Daily 9am', expr: '0 9 * * *' },
      { label: 'Weekly Mon', expr: '0 9 * * 1' },
      { label: 'Every 30m', expr: '*/30 * * * *' },
    ];

    // Action states
    const runningId = ref(null);
    const deletingId = ref(null);
    const togglingId = ref(null);
    const resettingId = ref(null);
    const reportUpdatingId = ref(null);
    const rearmingId = ref(null);
    const rearmRunAt = ref({});
    const rearmOccurrences = ref({});

    // Expanded row
    const expandedId = ref(null);
    const history = ref([]);
    const historyLoading = ref(false);
    const historyError = ref('');
    // Monotonic token — see sessions.js: comparing only expandedId cannot
    // distinguish two requests for the SAME schedule.
    let historyRequest = 0;

    const cronCount = computed(() => schedules.value.filter(s => s.cron && !s.one_time).length);
    const oneTimeCount = computed(() => schedules.value.filter(s => s.one_time).length);
    const webhookCount = computed(() => schedules.value.filter(s => s.trigger).length);
    const pausedCount = computed(() => schedules.value.filter(s => s.paused).length);
    const failingCount = computed(() => schedules.value.filter(s => s.consecutive_failures > 0).length);

    function formatFuture(ts) {
      if (!ts) return '-';
      const now = Date.now();
      const t = new Date(ts).getTime();
      const diff = (t - now) / 1000;
      if (diff < 0) return 'overdue';
      if (diff < 60) return 'in < 1 min';
      if (diff < 3600) return `in ${Math.floor(diff / 60)} min`;
      if (diff < 86400) {
        const h = Math.floor(diff / 3600);
        const m = Math.floor((diff % 3600) / 60);
        return m > 0 ? `in ${h}h ${m}m` : `in ${h}h`;
      }
      const d = Math.floor(diff / 86400);
      return `in ${d} day${d !== 1 ? 's' : ''}`;
    }

    function formatMs(ms) {
      if (ms == null) return '-';
      if (ms < 1000) return `${ms}ms`;
      if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
      return formatDuration(ms / 1000);
    }

    function onCronInput(value = form.value.cron) {
      // Native @input may run before Vue's v-model listener. Assign the event
      // value explicitly so exclusivity never depends on listener ordering.
      form.value.cron = value;
      enforceExclusiveTiming(form.value, 'cron');
      clearCronResult();
    }

    function onZoneInput(value = form.value.cron_timezone) {
      form.value.cron_timezone = value;
      clearCronResult();
    }

    function onRunAtInput(value = form.value.run_at) {
      form.value.run_at = value;
      enforceExclusiveTiming(form.value, 'run_at');
      clearCronResult();
    }

    function rearmAnalysis(schedule) {
      return analyzeLocalDateTime(rearmRunAt.value[schedule.id] || '');
    }

    function setRearmRunAt(scheduleId, value) {
      rearmRunAt.value[scheduleId] = value;
      delete rearmOccurrences.value[scheduleId];
    }

    function setRearmOccurrence(scheduleId, value) {
      rearmOccurrences.value[scheduleId] = value === '' ? null : Number(value);
    }

    async function doRearmSchedule(schedule) {
      let runAt;
      try {
        runAt = resolveScheduleRearmInstant(
          rearmAnalysis(schedule), rearmOccurrences.value[schedule.id],
        );
      } catch (e) {
        toast.error(e.message);
        return;
      }
      rearmingId.value = schedule.id;
      try {
        // A replacement run_at atomically clears quarantine and re-arms.
        // Do not also send paused=false: that is not necessary for recovery.
        const result = await api.put(
          `/api/schedules/${encodeURIComponent(schedule.id)}`, { run_at: runAt },
        );
        if (result?.inert_reason || result?.paused) {
          toast.error(`Schedule remains paused and inert: ${result.inert_reason || 'the server kept it paused'}`);
        } else {
          toast.success('Schedule re-armed for the new run time');
          delete rearmRunAt.value[schedule.id];
          delete rearmOccurrences.value[schedule.id];
        }
        await fetchSchedules();
      } catch (e) {
        captureAvailabilityError(e);
        toast.error(e.message || 'Failed to re-arm schedule');
      } finally {
        rearmingId.value = null;
      }
    }

    async function validateCron() {
      const expression = form.value.cron.trim();
      if (!expression) return;
      const zone = form.value.cron_timezone.trim();
      const check = ++cronCheck;
      validatingCron.value = true;
      let result;
      try {
        result = await api.post('/api/schedules/validate-cron',
          zone ? { expression, cron_timezone: zone } : { expression });
      } catch (e) {
        result = { valid: false, error: e.message };
      }
      if (check !== cronCheck) return;
      cronResult.value = { ...result, zone: zone || 'UTC' };
      validatingCron.value = false;
    }

    const ownSchedules = useRequestOwner(() => { loading.value = false; });
    async function fetchSchedules() {
      const current = ownSchedules();
      loading.value = true;
      error.value = null;
      try {
        const next = await api.get('/api/schedules');
        if (!current()) return;
        schedules.value = next;
      } catch (e) {
        if (!current()) return;
        error.value = e.message;
      }
      if (current()) loading.value = false;
    }

    const ownAvailability = useRequestOwner();
    async function fetchSchedulingAvailability() {
      const current = ownAvailability();
      try {
        const next = await api.get('/api/schedules/status');
        if (!current()) return;
        schedulingAvailability.value = normalizeScheduleAvailability(next);
      } catch (e) {
        if (!current()) return;
        schedulingAvailability.value = availabilityFromApiError(e)
          || normalizeScheduleAvailability(null);
      }
    }

    function captureAvailabilityError(e) {
      const availability = availabilityFromApiError(e);
      if (availability) schedulingAvailability.value = availability;
    }

    async function toggleExpand(scheduleId) {
      if (expandedId.value === scheduleId) {
        expandedId.value = null;
        history.value = [];
        return;
      }
      expandedId.value = scheduleId;
      historyLoading.value = true;
      history.value = [];
      const token = ++historyRequest;
      try {
        const loaded = await api.get(
          `/api/schedules/${encodeURIComponent(scheduleId)}/history?limit=10`
        );
        if (token !== historyRequest || expandedId.value !== scheduleId) return;
        history.value = loaded;
        historyError.value = '';
      } catch (e) {
        if (token !== historyRequest || expandedId.value !== scheduleId) return;
        history.value = [];
        // Without this the row rendered "No execution history yet", which is
        // indistinguishable from a schedule that genuinely never ran.
        historyError.value = e.message || 'Failed to load execution history';
      }
      if (token !== historyRequest) return;
      historyLoading.value = false;
    }

    async function doCreate() {
      createError.value = null;
      if (!actionAvailable(form.value.action)) {
        createError.value = scheduleAvailabilityMessage(schedulingAvailability.value);
        return;
      }
      const f = form.value;
      if (!f.description.trim()) { createError.value = 'Description is required'; return; }
      if (f.action !== 'webhook' && !f.channel_id.trim()) { createError.value = 'Channel ID is required'; return; }
      if (!f.cron.trim() && !f.run_at.trim()) { createError.value = 'Cron expression or run_at time is required'; return; }
      if (f.cron.trim() && f.run_at.trim()) { createError.value = 'Choose either Cron or One-Time, not both'; return; }

      const payload = {
        description: f.description.trim(),
        action: f.action,
        channel_id: f.channel_id.trim(),
      };
      if (f.cron.trim()) {
        payload.cron = f.cron.trim();
        // Without a zone the server runs the expression on UTC.
        if (f.cron_timezone.trim()) payload.cron_timezone = f.cron_timezone.trim();
      }
      if (f.run_at.trim()) {
        // The field is datetime-local, i.e. the operator's WALL CLOCK. Send an
        // explicit instant: a naive string was stamped UTC server-side, so
        // someone at UTC-5 typing 09:00 got a job that fired at 04:00 local
        // and a list row showing a time they never entered. The analysis also
        // refuses times the clocks skip and makes a repeated hour an explicit
        // choice rather than a silent one.
        const analysis = runAtAnalysis.value;
        if (analysis.state === 'nonexistent') {
          createError.value = 'That local time does not exist (daylight saving gap)';
          return;
        }
        if (analysis.state === 'invalid') {
          createError.value = 'One-time run time is not a valid date';
          return;
        }
        const chosen = runAtChosen.value;
        if (analysis.state === 'ambiguous' && runAtOccurrence.value === null) {
          createError.value =
            'That local time happens twice — choose which occurrence to use';
          return;
        }
        if (!chosen) {
          createError.value = 'One-time run time could not be resolved';
          return;
        }
        payload.run_at = chosen.toISOString();
      }
      if (f.action === 'reminder' && f.message.trim()) payload.message = f.message.trim();
      if (f.action === 'check') {
        if (f.tool_name.trim()) payload.tool_name = f.tool_name.trim();
        if (f.report_format) payload.report_format = f.report_format;
        if (f.tool_input_str.trim()) {
          try {
            payload.tool_input = JSON.parse(f.tool_input_str.trim());
          } catch {
            createError.value = 'Tool input must be valid JSON';
            return;
          }
        }
      }
      if (f.action === 'workflow') {
        try {
          const steps = JSON.parse(f.steps_str);
          if (!Array.isArray(steps) || !steps.length || steps.some(step =>
            !step || typeof step !== 'object' || typeof step.tool_name !== 'string' || !step.tool_name.trim()
            || !step.tool_input || typeof step.tool_input !== 'object' || Array.isArray(step.tool_input)
            || (step.condition != null && typeof step.condition !== 'string')
            || (step.on_failure != null && !['abort', 'continue'].includes(step.on_failure)))) {
            throw new Error('invalid steps');
          }
          payload.steps = steps;
        } catch {
          createError.value = 'Workflow steps must be a non-empty JSON array with tool_name and tool_input objects; on_failure is abort or continue';
          return;
        }
      }
      if (f.action === 'webhook') {
        if (!f.webhook_url.trim()) { createError.value = 'Webhook URL is required'; return; }
        const webhookConfig = {
          url: f.webhook_url.trim(),
          method: f.webhook_method,
        };
        if (f.webhook_headers_str.trim()) {
          try {
            const headers = JSON.parse(f.webhook_headers_str.trim());
            if (!headers || Array.isArray(headers) || typeof headers !== 'object') {
              throw new Error('not an object');
            }
            webhookConfig.headers = headers;
          } catch {
            createError.value = 'Webhook headers must be a valid JSON object';
            return;
          }
        }
        if (f.webhook_body) webhookConfig.body = f.webhook_body;
        if (f.webhook_expected_status_str.trim()) {
          const codes = f.webhook_expected_status_str.split(',').map(value => Number(value.trim()));
          if (codes.some(code => !Number.isInteger(code) || code < 100 || code > 599)) {
            createError.value = 'Expected status codes must be comma-separated HTTP codes';
            return;
          }
          webhookConfig.expected_status_codes = codes;
        }
        payload.webhook_config = webhookConfig;
      }

      creating.value = true;
      try {
        await api.post('/api/schedules', payload);
        toast.success('Schedule created');
        form.value = blankForm();
        clearCronResult();
        showCreate.value = false;
        await fetchSchedules();
      } catch (e) {
        captureAvailabilityError(e);
        createError.value = e.message;
      }
      creating.value = false;
    }

    async function doRunNow(schedule) {
      if (!actionAvailable(schedule)) {
        toast.error(scheduleAvailabilityMessage(schedulingAvailability.value));
        return;
      }
      const scheduleId = schedule.id;
      runningId.value = scheduleId;
      try {
        const result = await api.post(`/api/schedules/${encodeURIComponent(scheduleId)}/run`);
        if (result.status === 'failure') {
          toast.error(`Execution failed: ${result.error || 'unknown error'}`);
        } else {
          const msg = result.warning ? `Executed (${result.warning})` : 'Executed successfully';
          toast.success(msg);
        }
        await fetchSchedules();
      } catch (e) {
        captureAvailabilityError(e);
        toast.error(e.message || 'Failed to trigger');
      }
      runningId.value = null;
    }

    async function doTogglePause(schedule) {
      if (schedule.paused && !actionAvailable(schedule)) {
        toast.error(scheduleAvailabilityMessage(schedulingAvailability.value));
        return;
      }
      togglingId.value = schedule.id;
      const newState = !schedule.paused;
      try {
        const result = await api.put(`/api/schedules/${encodeURIComponent(schedule.id)}`, { paused: newState });
        if (!newState && result?.inert_reason) {
          toast.error(`Schedule remains paused and inert: ${result.inert_reason}`);
        } else {
          toast.success(newState ? 'Schedule paused' : 'Schedule resumed');
        }
        await fetchSchedules();
      } catch (e) {
        captureAvailabilityError(e);
        toast.error(e.message || 'Failed to update schedule');
      }
      togglingId.value = null;
    }

    // Arrow-keying through the report-format select fires @change once per
    // step; each used to be its own PUT + toast + refetch (audit 6.3). The
    // commit is debounced per schedule so one request carries the final
    // choice; the select still disables while that request is in flight.
    const reportFormatTimers = new Map();

    function doUpdateReportFormat(schedule, reportFormat) {
      const prior = reportFormatTimers.get(schedule.id);
      if (prior) clearTimeout(prior.timer);
      const entry = {
        run: () => commitReportFormat(schedule, reportFormat),
        timer: null,
      };
      entry.timer = setTimeout(() => {
        reportFormatTimers.delete(schedule.id);
        entry.run();
      }, 500);
      reportFormatTimers.set(schedule.id, entry);
    }

    async function commitReportFormat(schedule, reportFormat) {
      reportUpdatingId.value = schedule.id;
      try {
        await api.put(`/api/schedules/${encodeURIComponent(schedule.id)}`, {
          report_format: reportFormat,
        });
        toast.success(reportFormat ? 'Structured report enabled' : 'Plain-text report enabled');
      } catch (e) {
        toast.error(`Update failed: ${e.message}`);
      } finally {
        await fetchSchedules();
        reportUpdatingId.value = null;
      }
    }

    // Commit, never drop, a choice still inside its quiet window when the
    // operator leaves the page.
    function flushReportFormatTimers() {
      for (const [id, entry] of [...reportFormatTimers]) {
        clearTimeout(entry.timer);
        reportFormatTimers.delete(id);
        entry.run();
      }
    }

    async function doResetFailures(scheduleId) {
      resettingId.value = scheduleId;
      try {
        await api.post(`/api/schedules/${encodeURIComponent(scheduleId)}/reset-failures`);
        toast.success('Failure counters reset');
        await fetchSchedules();
      } catch (e) {
        toast.error(e.message || 'Failed to reset');
      }
      resettingId.value = null;
    }

    async function doDelete(scheduleId) {
      const sched = schedules.value.find(s => s.id === scheduleId);
      const ok = await confirmDialog({
        title: 'Delete schedule',
        message: `Delete "${sched?.description || scheduleId}"? This cannot be undone.`,
        confirmLabel: 'Delete',
        danger: true,
      });
      if (!ok) return;
      deletingId.value = scheduleId;
      try {
        await api.del(`/api/schedules/${encodeURIComponent(scheduleId)}`);
        toast.success('Schedule deleted');
        await fetchSchedules();
      } catch (e) {
        toast.error(e.message || 'Failed to delete schedule');
      }
      deletingId.value = null;
    }

    let armed = false;
    function arm() {
      if (armed) return;
      armed = true;
      fetchSchedules();
      fetchSchedulingAvailability();
      availabilityPollTimer = setInterval(fetchSchedulingAvailability, AVAILABILITY_POLL_MS);
    }
    function disarm() {
      armed = false;
      flushReportFormatTimers();
      if (availabilityPollTimer) clearInterval(availabilityPollTimer);
      availabilityPollTimer = null;
    }
    onMounted(arm);
    onActivated(arm);
    onDeactivated(disarm);
    onUnmounted(disarm);

    return {
      schedules, loading, error, schedulingAvailable, schedulingAvailabilityMessage,
      selectedActionAvailable, actionAvailable, pieces, cronFields,
      showCreate, form, creating, createError, runAtUtcPreview,
      runAtAnalysis, runAtOccurrence,
      cronResult, validatingCron, cronPresets, timeZones,
      runningId, deletingId, togglingId, resettingId, reportUpdatingId, flushReportFormatTimers,
      rearmingId, rearmRunAt, rearmOccurrences, rearmAnalysis,
      expandedId, history, historyLoading, historyError,
      cronCount, oneTimeCount, webhookCount, pausedCount, failingCount,
      formatTs, formatInZone, formatAge, formatFuture, formatMs, formatDuration,
      onCronInput, onZoneInput, onRunAtInput, validateCron, toggleExpand,
      fetchSchedules, fetchSchedulingAvailability, doCreate, doRunNow, doTogglePause, doUpdateReportFormat, doResetFailures, doDelete,
      setRearmRunAt, setRearmOccurrence, doRearmSchedule,
    };
  },
};
