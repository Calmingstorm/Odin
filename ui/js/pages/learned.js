/**
 * Learned Context page — view and manage reflector entries.
 */
import { api } from '../api.js';
import { toast } from '../toast.js';
import { confirmDialog } from '../confirm.js';
import { counted, formatTs } from '../utils.js';
import { computed, onMounted, ref } from 'vue';
import { DiscordIdentity } from '../discord-identity.js';


export default {
  components: { DiscordIdentity },
  template: `
    <div class="p-6 page-fade-in">
      <div class="flex items-center justify-between mb-4">
        <div>
          <h1 class="text-xl font-semibold">Learned Context</h1>
          <p class="text-xs text-gray-500 mt-1" v-if="meta">
            {{ counted(entries.length, 'entry', 'entries') }} | Last reflection: {{ formatTs(meta.last_reflection) }}
          </p>
        </div>
        <button @click="fetchEntries" class="btn btn-ghost text-xs" :disabled="loading">
          {{ loading ? 'Loading...' : 'Refresh' }}
        </button>
      </div>

      <section class="hm-card mb-4" aria-labelledby="automatic-learning-title">
        <div class="flex items-start justify-between gap-4">
          <div>
            <h2 id="automatic-learning-title" class="text-sm font-semibold text-gray-300">Automatic learning</h2>
            <p class="page-lede">When off, Odin neither creates automatic lessons nor adds stored learned entries to model context. Existing entries are retained.</p>
            <p v-if="configReady" class="text-xs text-gray-500 mt-2" role="status">Current state: {{ learningEnabled ? 'On' : 'Off' }}</p>
            <p v-else-if="configError" class="text-sm text-red-400 mt-2" role="alert">{{ configError }}</p>
            <p v-else class="text-xs text-gray-500 mt-2" role="status">Checking administrator configuration…</p>
          </div>
          <label v-if="configReady" class="flex items-center gap-2 shrink-0">
            <span class="text-xs text-gray-400">{{ learningEnabled ? 'On' : 'Off' }}</span>
            <span class="toggle-switch" :aria-busy="savingConfig ? 'true' : 'false'">
              <input type="checkbox" :checked="learningEnabled" :disabled="savingConfig"
                     aria-label="Automatic learning" @change="setLearningEnabled($event.target.checked)" />
              <span class="toggle-slider"></span>
            </span>
          </label>
        </div>
      </section>

      <div v-if="loading && entries.length === 0" class="space-y-2">
        <div v-for="n in 5" :key="n" class="skeleton skeleton-row"></div>
      </div>
      <div v-else-if="error" class="hm-card border-red-900 error-state">
        <p class="text-red-400">{{ error }}</p>
        <button @click="fetchEntries" class="btn btn-ghost text-xs">Retry</button>
      </div>
      <div v-else-if="entries.length === 0" class="hm-card empty-state">
        <span class="empty-state-icon"><odin-icon name="brain" :size="28" /></span>
        <span class="empty-state-text">No learned entries yet</span>
        <span class="empty-state-hint">Existing entries remain available whether automatic learning is on or off</span>
      </div>

      <div v-else class="space-y-2">
        <!-- Filter -->
        <div class="flex gap-2 mb-3 max-sm:flex-wrap">
          <button v-for="cat in categories" :key="cat"
                  @click="filterCat = filterCat === cat ? null : cat"
                  :class="['btn text-xs', filterCat === cat ? 'btn-primary' : 'btn-ghost']">
            {{ cat }} ({{ catCounts[cat] || 0 }})
          </button>
        </div>

        <!-- Entries -->
        <div v-for="entry in filtered" :key="entryUrl(entry)" class="hm-card learned-entry">
          <div class="flex items-start justify-between gap-4">
            <div class="flex-1 min-w-0">
              <div class="flex items-center gap-2 mb-1 flex-wrap">
                <span class="font-mono text-sm text-white text-break">{{ entry.key }}</span>
                <span :class="catBadge(entry.category)" class="badge text-xs whitespace-nowrap">{{ entry.category }}</span>
                <span v-if="entry.user_id && entry.user_id !== 'global'" class="text-xs text-gray-500 min-w-0">
                  user: <discord-identity :user-id="entry.user_id" />
                </span>
              </div>
              <div v-if="editing === entryUrl(entry)" class="mt-2">
                <textarea v-model="editContent" class="hm-input font-mono text-xs w-full" rows="3" :aria-label="'Edit learned entry ' + entry.key"></textarea>
                <div class="flex gap-2 mt-2">
                  <button @click="saveEdit(entry)" class="btn btn-primary text-xs">Save</button>
                  <button @click="editing = null" class="btn btn-ghost text-xs">Cancel</button>
                </div>
              </div>
              <p v-else class="text-sm text-gray-300 mt-1 text-break">{{ entry.content }}</p>
              <div class="text-xs text-gray-600 mt-1">
                Created: {{ formatTs(entry.created_at) }}
                <span v-if="entry.updated_at !== entry.created_at"> | Updated: {{ formatTs(entry.updated_at) }}</span>
              </div>
            </div>
            <div class="flex gap-1 shrink-0">
              <button @click="startEdit(entry)" class="icon-btn" title="Edit" aria-label="Edit entry"><odin-icon name="edit" :size="16" /></button>
              <button @click="deleteEntry(entry)" class="icon-btn icon-btn-danger" title="Delete" aria-label="Delete entry"><odin-icon name="trash" :size="16" /></button>
            </div>
          </div>
        </div>
      </div>
    </div>
  `,

  setup() {
    const entries = ref([]);
    const meta = ref(null);
    const loading = ref(true);
    const error = ref(null);
    const filterCat = ref(null);
    const editing = ref(null);
    const editContent = ref('');
    const learningEnabled = ref(false);
    const configReady = ref(false);
    const configError = ref(null);
    const savingConfig = ref(false);

    const categories = computed(() => {
      const cats = new Set(entries.value.map(e => e.category));
      return [...cats].sort();
    });

    const catCounts = computed(() => {
      const counts = {};
      entries.value.forEach(e => { counts[e.category] = (counts[e.category] || 0) + 1; });
      return counts;
    });

    const filtered = computed(() => {
      if (!filterCat.value) return entries.value;
      return entries.value.filter(e => e.category === filterCat.value);
    });

    function catBadge(cat) {
      if (cat === 'correction') return 'badge-warning';
      if (cat === 'operational') return 'badge-info';
      if (cat === 'preference') return 'badge-success';
      return 'badge-info';
    }

    function entryUrl(entry) {
      const owner = entry.user_id == null ? 'shared=1' : `user_id=${encodeURIComponent(entry.user_id)}`;
      return `/api/learned/${encodeURIComponent(entry.key)}?${owner}`;
    }

    function startEdit(entry) {
      editing.value = entryUrl(entry);
      editContent.value = entry.content;
    }

    async function saveEdit(entry) {
      try {
        await api.put(entryUrl(entry), { content: editContent.value });
        editing.value = null;
        toast.success('Entry updated');
        await fetchEntries();
      } catch (e) {
        toast.error(e.message || 'Failed to save entry');
      }
    }

    async function deleteEntry(entry) {
      const ok = await confirmDialog({
        title: 'Delete learned entry',
        message: `Delete "${entry.key}" (${entry.user_id == null ? 'shared' : 'user: ' + entry.user_id})? Odin will no longer apply this learned context.`,
        confirmLabel: 'Delete',
        danger: true,
      });
      if (!ok) return;
      try {
        await api.del(entryUrl(entry));
        toast.success('Entry deleted');
        await fetchEntries();
      } catch (e) {
        toast.error(e.message || 'Failed to delete entry');
      }
    }

    async function fetchEntries() {
      loading.value = true;
      error.value = null;
      try {
        const data = await api.get('/api/learned');
        entries.value = data.entries || [];
        meta.value = { last_reflection: data.last_reflection, count: data.count };
      } catch (e) {
        error.value = e.message;
      }
      loading.value = false;
    }

    async function fetchLearningConfig() {
      configReady.value = false;
      configError.value = null;
      try {
        const config = await api.get('/api/config');
        learningEnabled.value = config.learning?.enabled === true;
        configReady.value = true;
      } catch (e) {
        configError.value = e.status === 403
          ? 'Administrator access is required to change automatic learning.'
          : (e.message || 'Automatic learning state is unavailable.');
      }
    }

    async function setLearningEnabled(enabled) {
      if (!configReady.value || savingConfig.value) return;
      savingConfig.value = true;
      configError.value = null;
      try {
        await api.put('/api/config', { learning: { enabled } });
        await fetchLearningConfig();
        if (!configReady.value) return;
        toast.success(`Automatic learning ${learningEnabled.value ? 'enabled' : 'disabled'}`);
      } catch (e) {
        configReady.value = false;
        configError.value = e.status === 403
          ? 'Administrator access is required to change automatic learning.'
          : (e.message || 'Failed to change automatic learning.');
      } finally {
        savingConfig.value = false;
      }
    }

    onMounted(() => {
      fetchEntries();
      fetchLearningConfig();
    });

    return {
      entries, meta, loading, error, filterCat, editing, editContent,
      categories, catCounts, filtered,
      learningEnabled, configReady, configError, savingConfig,
      catBadge, counted, formatTs, entryUrl, startEdit, saveEdit, deleteEntry, fetchEntries,
      fetchLearningConfig, setLearningEnabled,
    };
  },
};
