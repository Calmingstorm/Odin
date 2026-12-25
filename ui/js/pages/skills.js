/**
 * Odin Management UI — Skills Page (Round 39 Redesign)
 * Card layout, improved code editor with line numbers + syntax highlighting,
 * skill status indicators, search/filter
 */
import { api } from '../api.js';
import { toast } from '../toast.js';
import { truncate, formatTs } from '../utils.js';
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import { createHostAccessMutationCoordinator } from '../host-access-state.js';
import { useRequestOwner } from '../request-owner.js';


// Python syntax highlighting (no external dependency)
export function highlightPython(code) {
  if (!code) return '';
  const keywords = new Set('def class return if elif else for while import from as try except finally raise with async await yield pass break continue and or not in is None True False self lambda'.split(' '));
  const builtins = new Set('print len range str int float list dict set tuple type isinstance hasattr getattr setattr super property staticmethod classmethod enumerate zip map filter sorted reversed any all min max sum abs round open format'.split(' '));
  const escape = text => text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  // Match original tokens once. Never run a source regex over generated HTML.
  const tokens = /("""[\s\S]*?"""|'''[\s\S]*?'''|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|#[^\n]*|@\w+|\b\d+\.?\d*\b|\b[A-Za-z_]\w*\b)/g;
  let html = '', end = 0;
  for (const match of code.matchAll(tokens)) {
    html += escape(code.slice(end, match.index));
    const token = match[0];
    const kind = /^["']/.test(token) ? 'str' : token.startsWith('#') ? 'cmt'
      : token.startsWith('@') ? 'dec' : /^\d/.test(token) ? 'num'
        : keywords.has(token) ? 'kw' : builtins.has(token) ? 'builtin' : '';
    html += kind ? `<span class="sk-${kind}">${escape(token)}</span>` : escape(token);
    end = match.index + token.length;
  }
  return html + escape(code.slice(end));
}

/** Generate line numbers HTML for code display */
function lineNumbers(code) {
  if (!code) return '1';
  const count = code.split('\n').length;
  return Array.from({ length: count }, (_, i) => i + 1).join('\n');
}

export default {
  template: `
    <div class="p-6 page-fade-in">
      <div class="flex items-center justify-between mb-4 flex-wrap gap-2">
        <h1 class="text-xl font-semibold">Skills</h1>
        <div class="flex gap-2 items-center">
          <button @click="showCreate" class="btn btn-primary text-xs">New Skill</button>
          <button @click="fetchSkills" class="btn btn-ghost text-xs" :disabled="loading">
            {{ loading ? 'Loading...' : 'Refresh' }}
          </button>
        </div>
      </div>

      <!-- Stats summary -->
      <div v-if="skills.length > 0 && !editing" class="grid grid-cols-2 md:grid-cols-4 gap-3 mb-4">
        <div class="sk-stat-card">
          <div class="sk-stat-value">{{ skills.length }}</div>
          <div class="sk-stat-label">Total Skills</div>
        </div>
        <div class="sk-stat-card">
          <div class="sk-stat-value">{{ enabledCount }}</div>
          <div class="sk-stat-label">Active Skills</div>
        </div>
        <div class="sk-stat-card">
          <div class="sk-stat-value">{{ totalExecutions.toLocaleString() }}</div>
          <div class="sk-stat-label">Total Runs</div>
        </div>
        <div class="sk-stat-card">
          <div class="sk-stat-value">{{ totalLines.toLocaleString() }}</div>
          <div class="sk-stat-label">Lines of Code</div>
        </div>
      </div>

      <!-- Search/filter (when not editing) -->
      <div v-if="skills.length > 0 && !editing" class="mb-4">
        <input v-model="search" type="text" class="hm-input sk-search" placeholder="Search skills by name or description..." />
      </div>

      <!-- Loading skeleton -->
      <div v-if="loading && skills.length === 0" class="space-y-3">
        <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
          <div v-for="n in 4" :key="n" class="hm-card text-center">
            <div class="skeleton skeleton-stat"></div>
            <div class="skeleton skeleton-text" style="width:60%;margin:0.25rem auto 0;"></div>
          </div>
        </div>
        <div v-for="n in 3" :key="n + 4" class="hm-card"><div class="skeleton skeleton-row"></div><div class="skeleton skeleton-text mt-2" style="width:70%"></div></div>
      </div>

      <!-- Error state -->
      <div v-else-if="error" class="hm-card border-red-900 error-state" role="alert">
        <span class="error-icon" aria-hidden="true"><odin-icon name="warning" :size="21" /></span>
        <p class="text-red-400">{{ error }}</p>
        <button @click="fetchSkills" class="btn btn-ghost text-xs">Retry</button>
      </div>

      <!-- Empty state -->
      <div v-else-if="skills.length === 0 && !editing" class="hm-card empty-state">
        <span class="empty-state-icon"><odin-icon name="puzzle" :size="23" /></span>
        <span class="empty-state-text">No skills loaded</span>
        <span class="empty-state-hint">Click "New Skill" to create a custom tool</span>
      </div>

      <!-- Skill cards -->
      <div v-else-if="!editing">
        <div class="sk-card-grid">
          <div v-for="s in displayedSkills" :key="s.name" class="sk-card" :class="{ 'sk-card-tested': testResults[s.name] }">
            <!-- Card header -->
            <div class="sk-card-header">
              <div class="sk-card-title-row">
                <span class="sk-card-icon"><odin-icon name="puzzle" :size="17" /></span>
                <span class="sk-card-name">{{ s.name }}</span>
                <span class="text-xs" :class="{ 'text-red-400': s.status === 'error' }">{{ s.status === 'error' ? 'Failed to load' : s.status === 'disabled' ? 'Disabled' : 'Enabled' }}</span>
                <button v-if="s.status !== 'error'" @click.stop="toggleSkill(s)"
                        class="btn btn-ghost text-xs" :disabled="skillPending.has(s.name)"
                        :aria-label="(s.status === 'disabled' ? 'Enable ' : 'Disable ') + s.name"
                        :aria-busy="skillPending.has(s.name)">
                  {{ s.status === 'disabled' ? 'Enable' : 'Disable' }}
                </button>
                <span v-if="s.execution_count > 0" class="sk-card-runs">{{ s.execution_count.toLocaleString() }} runs</span>
              </div>
              <div class="sk-card-actions">
                <button v-if="s.status !== 'error'" @click.stop="testSkill(s.name)"
                        class="sk-action-btn sk-action-test"
                        :disabled="s.status !== 'loaded' || skillPending.has(s.name) || testing === s.name"
                        :aria-label="'Test ' + s.name"
                        :aria-describedby="s.status === 'disabled' ? 'skill-disabled-' + s.name : undefined"
                        :title="s.status === 'disabled' ? 'Enable the skill before testing.' : testing === s.name ? 'Testing...' : 'Run test'">
                  <odin-icon :name="testing === s.name ? 'clock' : 'play'" :size="15" />
                </button>
                <button v-if="s.code" @click.stop="toggleCode(s.name)"
                        class="sk-action-btn sk-action-code"
                        :title="showCode[s.name] ? 'Hide code' : 'View code'"
                        :aria-label="(showCode[s.name] ? 'Hide code for ' : 'View code for ') + s.name">
                  <odin-icon :name="showCode[s.name] ? 'book' : 'file'" :size="15" />
                </button>
                <button v-if="s.status !== 'error'" @click.stop="editSkill(s)" :disabled="skillPending.has(s.name)" class="sk-action-btn sk-action-edit" title="Edit" aria-label="Edit skill"><odin-icon name="edit" :size="14" /></button>
                <button @click.stop="confirmDelete(s.name)" :disabled="skillPending.has(s.name)" class="sk-action-btn sk-action-delete" title="Delete" aria-label="Delete skill"><odin-icon name="trash" :size="14" /></button>
              </div>
            </div>

            <!-- Card body -->
            <div class="sk-card-body">
              <template v-if="s.status === 'error'">
                <pre class="text-red-400 text-xs whitespace-pre-wrap" role="alert">{{ skillLoadError(s) }}</pre>
                <p class="text-xs">Unavailable until the module loads successfully.</p>
              </template>
              <div v-else class="sk-card-desc">{{ s.description || 'No description' }}</div>
              <p v-if="s.status === 'disabled'" :id="'skill-disabled-' + s.name" class="text-xs">Enable the skill before testing.</p>
              <div v-if="s.status !== 'error'" class="sk-card-meta">
                <span class="sk-card-date">Loaded: {{ formatTs(s.loaded_at) }}</span>
                <span v-if="s.code" class="sk-card-lines">{{ countLines(s.code) }} lines</span>
              </div>
            </div>

            <!-- Test result -->
            <div v-if="s.status === 'loaded' && testResults[s.name]" class="sk-test-result"
                 :class="testResults[s.name].is_error ? 'sk-test-fail' : 'sk-test-pass'">
              <div class="sk-test-label">
                {{ testResults[s.name].is_error ? 'Test failed' : 'Test passed' }}
              </div>
              <div class="sk-test-output">{{ truncate(testResults[s.name].result, 500) }}</div>
            </div>

            <!-- Code preview with line numbers -->
            <div v-if="showCode[s.name] && s.code" class="sk-code-container">
              <div class="sk-code-header">
                <span class="sk-code-filename">{{ s.name }}.py</span>
                <button @click.stop="copyCode(s.code)" class="sk-code-copy" title="Copy code">
                  <odin-icon :name="copied === s.name ? 'success' : 'copy'" :size="15" />
                </button>
              </div>
              <div class="sk-code-wrap">
                <pre class="sk-line-numbers">{{ getLineNumbers(s.code) }}</pre>
                <pre class="sk-code-block"><code v-html="highlight(s.code)"></code></pre>
              </div>
            </div>
          </div>
        </div>

        <!-- Empty search -->
        <div v-if="displayedSkills.length === 0 && search" class="hm-card empty-state">
          <span class="empty-state-icon"><odin-icon name="search" :size="23" /></span>
          <span class="empty-state-text">No skills match "{{ search }}"</span>
          <span class="empty-state-hint">Try a different search term</span>
        </div>
      </div>

      <!-- Create/Edit form with enhanced editor -->
      <div v-if="editing" class="sk-editor-panel">
        <div class="sk-editor-header">
          <h2 class="sk-editor-title">
            {{ editMode === 'create' ? 'Create Skill' : 'Edit Skill: ' + editName }}
          </h2>
          <button @click="cancelEdit" class="btn btn-ghost text-xs">Cancel</button>
        </div>

        <div v-if="editMode === 'create'" class="mb-3">
          <label class="sk-field-label">Name
          <input v-model="editName" type="text" class="hm-input" placeholder="my_skill"
                 style="max-width:300px" />
          </label>
          <div class="sk-field-hint">Lowercase, alphanumeric + underscores, starts with letter</div>
        </div>

        <div class="mb-3">
          <span class="sk-field-label">Code</span>
          <div class="sk-editor-wrap">
            <div class="sk-editor-gutter">{{ editorLineNums }}</div>
            <textarea v-model="editCode" class="sk-editor-textarea" rows="24"
                      @keydown="handleEditorKey"
                      @scroll="syncScroll"
                      ref="editorRef"
                      placeholder="# Skill code here...&#10;&#10;SKILL_DEFINITION = {&#10;    'name': 'my_skill',&#10;    'description': 'What this skill does',&#10;    'input_schema': {&#10;        'type': 'object',&#10;        'properties': {},&#10;    },&#10;}&#10;&#10;async def execute(tool_input, context):&#10;    return 'result'"></textarea>
          </div>
          <div class="sk-editor-status">
            <span class="sk-editor-line-count">{{ editLineCount }} lines</span>
            <span class="sk-editor-char-count">{{ editCode.length.toLocaleString() }} chars</span>
          </div>
        </div>

        <!-- Validation preview -->
        <div v-if="editCode && editValidation" class="sk-validation-box"
             :class="editValidation.valid ? 'sk-validation-ok' : 'sk-validation-err'">
          <span>{{ editValidation.valid ? 'Valid Python structure' : editValidation.message }}</span>
        </div>

        <div v-if="editError" class="mb-3 p-2 rounded bg-red-950/30 border border-red-900/50">
          <div class="text-red-400 text-sm font-semibold mb-1">Error</div>
          <div class="text-red-300 text-sm whitespace-pre-wrap text-break">{{ editError }}</div>
        </div>
        <div v-if="editSuccess" class="mb-3 text-green-400 text-sm">{{ editSuccess }}</div>

        <div class="flex gap-2">
          <button @click="saveSkill" class="btn btn-primary text-xs" :disabled="saving">
            {{ saving ? 'Saving...' : (editMode === 'create' ? 'Create' : 'Save') }}
          </button>
          <button @click="cancelEdit" class="btn btn-ghost text-xs">Cancel</button>
        </div>
      </div>

      <!-- Delete confirmation -->
      <div v-if="deleteTarget" class="modal-overlay" v-modal-focus @click.self="deleteTarget = null" @keyup.escape="deleteTarget = null" tabindex="-1" role="dialog" aria-modal="true" aria-labelledby="skill-delete-title">
        <div class="modal-content">
          <h3 id="skill-delete-title" class="text-lg font-semibold mb-2">Delete Skill</h3>
          <p class="text-gray-400 text-sm mb-4">
            Delete skill <span class="font-mono font-semibold text-gray-200">{{ deleteTarget }}</span>? This cannot be undone.
          </p>
          <div class="flex gap-2 justify-end">
            <button @click="deleteTarget = null" class="btn btn-ghost">Cancel</button>
            <button @click="doDelete" class="btn btn-danger" :disabled="deleting">
              {{ deleting ? 'Deleting...' : 'Delete' }}
            </button>
          </div>
        </div>
      </div>
    </div>`,

  setup() {
    const skills = ref([]);
    const loading = ref(true);
    const error = ref(null);
    const showCode = ref({});
    const testResults = ref({});
    const testing = ref(null);
    const search = ref('');
    const copied = ref(null);

    // Editor state
    const editing = ref(false);
    const editMode = ref('create');
    const editName = ref('');
    const editCode = ref('');
    const editError = ref(null);
    const editSuccess = ref(null);
    const saving = ref(false);
    const editorRef = ref(null);

    // Delete state
    const deleteTarget = ref(null);
    const deleting = ref(false);
    const skillPending = ref(new Set());
    const beginRequest = useRequestOwner(() => { loading.value = false; });
    let active = true;
    onUnmounted(() => { active = false; });
    const mutationErrors = new Map();

    // Reuse keyed write/rollback and linearizable reads. Edits, toggles and
    // deletes share the coordinator; refreshes cannot publish pre-write state.
    const coordinator = createHostAccessMutationCoordinator({
      applyDefault: async () => {},
      applyUser: (name, desired) => desired.editCode !== undefined
        ? api.put(`/api/skills/${encodeURIComponent(name)}`, { code: desired.editCode })
        : api.post(`/api/skills/${encodeURIComponent(name)}/${desired.status === 'disabled' ? 'disable' : 'enable'}`),
      applyDelete: name => api.del(`/api/skills/${encodeURIComponent(name)}`),
      onUserConfirmed: (name, desired) => {
        if (!active) return;
        const { editCode, ...skill } = desired;
        if (editCode !== undefined) skill.code = editCode;
        skills.value = skills.value.map(s => s.name === name ? skill : s);
        delete testResults.value[name];
      },
      onUserRollback: (name, confirmed) => {
        if (active && confirmed) skills.value = skills.value.map(s => s.name === name ? confirmed : s);
      },
      onUserDeleted: name => {
        if (active) skills.value = skills.value.filter(s => s.name !== name);
      },
      onError: (e, { uid }) => {
        if (!active) return;
        const reason = e.data?.result || e.message || 'unknown error';
        mutationErrors.set(uid, reason);
        toast.error(`Failed to update skill: ${reason}`);
      },
    });

    async function mutateSkill(name, operation) {
      if (skillPending.value.has(name)) return false;
      skillPending.value = new Set([...skillPending.value, name]);
      mutationErrors.delete(name);
      try {
        await operation();
        return !mutationErrors.has(name);
      } finally {
        const pending = new Set(skillPending.value);
        pending.delete(name);
        skillPending.value = pending;
      }
    }

    async function toggleSkill(skill) {
      const current = skills.value.find(s => s.name === skill.name);
      if (!current || !['loaded', 'disabled'].includes(current.status)) return;
      await mutateSkill(current.name, () => coordinator.saveUser(current.name, {
        ...current, status: current.status === 'loaded' ? 'disabled' : 'loaded',
      }));
    }

    // Computed
    const enabledCount = computed(() => skills.value.filter(skill => skill.status === 'loaded').length);
    const totalExecutions = computed(() => skills.value.reduce((sum, s) => sum + (s.execution_count || 0), 0));
    const totalLines = computed(() => skills.value.reduce((sum, s) => sum + countLines(s.code), 0));

    const displayedSkills = computed(() => {
      if (!search.value) return skills.value;
      const q = search.value.toLowerCase();
      return skills.value.filter(s =>
        s.name.toLowerCase().includes(q) || (s.description || '').toLowerCase().includes(q)
      );
    });

    const editLineCount = computed(() => {
      if (!editCode.value) return 0;
      return editCode.value.split('\n').length;
    });

    const editorLineNums = computed(() => {
      const count = Math.max(editLineCount.value, 1);
      return Array.from({ length: count }, (_, i) => i + 1).join('\n');
    });

    /** Basic structural validation of skill code */
    const editValidation = computed(() => {
      const code = editCode.value.trim();
      if (!code) return null;
      if (!code.includes('SKILL_DEFINITION')) {
        return { valid: false, message: 'Missing SKILL_DEFINITION dict' };
      }
      if (!code.includes('async def execute')) {
        return { valid: false, message: 'Missing async def execute function' };
      }
      return { valid: true, message: '' };
    });

    function highlight(code) {
      return highlightPython(code);
    }

    function formatDate(iso) {
      if (!iso) return '\u2014';
      try {
        const d = new Date(iso);
        return d.toLocaleString();
      } catch { return iso; }
    }

    function countLines(code) {
      if (!code) return 0;
      return code.split('\n').length;
    }

    function skillLoadError(skill) {
      return (skill.diagnostics || []).filter(d => d.level === 'error').map(d => d.message).join('\n')
        || skill.error || skill.description || 'Module could not be loaded';
    }

    function getLineNumbers(code) {
      return lineNumbers(code);
    }

    function toggleCode(name) {
      showCode.value = { ...showCode.value, [name]: !showCode.value[name] };
    }

    async function copyCode(code) {
      try {
        await navigator.clipboard.writeText(code);
        const skill = skills.value.find(s => s.code === code);
        if (skill) {
          copied.value = skill.name;
          setTimeout(() => { copied.value = null; }, 2000);
        }
      } catch { /* clipboard not available */ }
    }

    /** Handle Tab key in editor for indentation */
    function handleEditorKey(e) {
      if (e.key === 'Tab') {
        e.preventDefault();
        const ta = e.target;
        const start = ta.selectionStart;
        const end = ta.selectionEnd;
        editCode.value = editCode.value.substring(0, start) + '    ' + editCode.value.substring(end);
        nextTick(() => {
          ta.selectionStart = ta.selectionEnd = start + 4;
        });
      }
    }

    /** Sync scroll between gutter and textarea */
    function syncScroll(e) {
      const gutter = e.target.previousElementSibling;
      if (gutter) gutter.scrollTop = e.target.scrollTop;
    }

    async function fetchSkills() {
      const owns = beginRequest();
      loading.value = true;
      error.value = null;
      try {
        // Fence failed GETs too: a pre-mutation failure is no more current than
        // a pre-mutation inventory. Let readSnapshot discard either outcome.
        const outcome = await coordinator.readSnapshot(async () => {
          try { return { snapshot: await api.get('/api/skills') }; }
          catch (failure) { return { failure }; }
        });
        if (!owns()) return;
        if (outcome.failure) throw outcome.failure;
        const snapshot = outcome.snapshot;
        skills.value = snapshot;
        coordinator.seed(null, Object.fromEntries(snapshot.map(s => [s.name, s])));
      } catch (e) {
        if (owns()) error.value = e.message;
      } finally {
        if (owns()) loading.value = false;
      }
    }

    async function testSkill(name) {
      if (skills.value.find(s => s.name === name)?.status !== 'loaded'
          || skillPending.value.has(name) || testing.value === name) return;
      await mutateSkill(name, async () => {
        testing.value = name;
        delete testResults.value[name];
        testResults.value = { ...testResults.value };
        try {
          const result = await api.post(`/api/skills/${encodeURIComponent(name)}/test`);
          if (active) testResults.value = { ...testResults.value, [name]: result };
        } catch (e) {
          if (active) testResults.value = { ...testResults.value, [name]: { result: e.message, is_error: true } };
        } finally {
          if (testing.value === name) testing.value = null;
        }
      });
    }

    function showCreate() {
      editing.value = true;
      editMode.value = 'create';
      editName.value = '';
      editCode.value = '';
      editError.value = null;
      editSuccess.value = null;
    }

    function editSkill(skill) {
      if (skill.status === 'error' || skillPending.value.has(skill.name)) return;
      editing.value = true;
      editMode.value = 'edit';
      editName.value = skill.name;
      editCode.value = skill.code || '';
      editError.value = null;
      editSuccess.value = null;
    }

    function cancelEdit() {
      editing.value = false;
      editError.value = null;
      editSuccess.value = null;
    }

    async function saveSkill() {
      if (saving.value) return;
      editError.value = null;
      editSuccess.value = null;
      const name = editName.value.trim();
      const code = editCode.value.trim();
      if (!name) { editError.value = 'Name is required'; return; }
      if (!code) { editError.value = 'Code is required'; return; }

      saving.value = true;
      try {
        if (editMode.value === 'create') {
          await api.post('/api/skills', { name, code });
          editSuccess.value = 'Skill created successfully';
        } else {
          const current = skills.value.find(s => s.name === name);
          if (!current || current.status === 'error') return;
          const saved = await mutateSkill(name, () => coordinator.saveUser(name, { ...current, code, editCode: code }));
          if (!saved) { editError.value = mutationErrors.get(name) || 'Skill is busy'; return; }
          editSuccess.value = 'Skill updated successfully';
        }
        await fetchSkills();
        setTimeout(() => { if (editSuccess.value) editing.value = false; }, 800);
      } catch (e) {
        editError.value = e.data?.result || e.message;
      } finally {
        saving.value = false;
      }
    }

    function confirmDelete(name) {
      if (skillPending.value.has(name)) return;
      deleteTarget.value = name;
    }

    async function doDelete() {
      if (!deleteTarget.value || deleting.value) return;
      const name = deleteTarget.value;
      deleting.value = true;
      try {
        const deleted = await mutateSkill(name, () => coordinator.deleteUser(name));
        if (deleted) {
          if (deleteTarget.value === name) deleteTarget.value = null;
          await fetchSkills();
        }
      } catch (e) {
        // Swallowing this closed the modal and refetched, leaving the item
        // still listed with zero feedback — indistinguishable from a UI bug.
        toast.error(`Failed to delete skill: ${e.message || 'unknown error'}`);
      }
      deleting.value = false;
    }

    onMounted(() => { fetchSkills(); });

    return {
      skills, loading, error, showCode, testResults, testing, search, copied,
      editing, editMode, editName, editCode, editError, editSuccess, saving,
      editorRef,
      deleteTarget, deleting, skillPending, toggleSkill,
      enabledCount, totalExecutions, totalLines, displayedSkills,
      editLineCount, editorLineNums, editValidation,
      highlight, truncate, formatTs, countLines, getLineNumbers,
      toggleCode, copyCode, handleEditorKey, syncScroll,
      fetchSkills, testSkill, showCreate, editSkill, cancelEdit, saveSkill, skillLoadError,
      confirmDelete, doDelete,
    };
  },
};
