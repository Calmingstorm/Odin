/**
 * Odin Management UI — Shared Formatting Utilities
 *
 * Single source of truth for timestamp, duration, and text formatting.
 * Previously each page carried its own copy of these helpers with subtly
 * different output formats; import from here instead.
 */

/** Coerce a timestamp (unix seconds, unix ms, or ISO string) to a Date. */
export function toDate(ts) {
  if (ts instanceof Date) return ts;
  if (typeof ts === 'string') {
    const d = new Date(ts);
    return isNaN(d.getTime()) ? null : d;
  }
  if (typeof ts === 'number' && isFinite(ts)) {
    // Unix seconds are ~1.7e9 in 2026; ms are ~1.7e12. Anything below
    // 1e12 is treated as seconds.
    return new Date(ts < 1e12 ? ts * 1000 : ts);
  }
  return null;
}

const timestamp = new Intl.DateTimeFormat(undefined, {
  month: 'short', day: 'numeric',
  hour: '2-digit', minute: '2-digit', second: '2-digit',
});

/** Keep each half of a local timestamp together, including any day period. */
export function formatTs(ts) {
  const d = toDate(ts);
  if (!d || isNaN(d.getTime())) return '—';
  const parts = timestamp.formatToParts(d);
  const isDate = part => part.type === 'month' || part.type === 'day';
  const dateFirst = isDate(parts.find(part => part.type !== 'literal'));
  const boundary = parts.findIndex(part => part.type !== 'literal' && isDate(part) !== dateFirst);
  // The separating literal may contain punctuation or words (Finnish ". klo ").
  // Leave just its last space breakable, or add a zero-width break if it has none.
  return parts.map(({ value }, i) => {
    const joined = value.replace(/\s/g, '\u00a0');
    if (i !== boundary - 1) return joined;
    const space = joined.lastIndexOf('\u00a0');
    return space < 0 ? joined + '\u200b' : joined.slice(0, space) + ' ' + joined.slice(space + 1);
  }).join('');
}

/** Time of day only: "02:14:55 PM" (locale-dependent). */
export function formatTime(ts) {
  const d = toDate(ts);
  if (!d) return '—';
  return d.toLocaleTimeString();
}

/** Relative age: "12s ago", "5m ago", "3h ago", "2d ago". */
export function formatAge(ts) {
  const d = toDate(ts);
  if (!d) return '—';
  const sec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
  if (sec < 60) return `${sec}s ago`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m ago`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ago`;
  return `${Math.floor(sec / 86400)}d ago`;
}

/** Server-computed elapsed age: "less than 1 min ago", "5 min ago". */
export function formatAgeSeconds(seconds) {
  if (seconds == null || !isFinite(seconds)) return '—';
  const sec = Math.max(0, Math.floor(Number(seconds)));
  if (sec < 60) return 'less than 1 min ago';
  if (sec < 3600) return `${Math.floor(sec / 60)} min ago`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} hr ago`;
  return `${Math.floor(sec / 86400)} day ago`;
}

/** Duration in seconds: "45s", "2m 30s", "1h 12m". */
export function formatDuration(seconds) {
  if (seconds == null || !isFinite(seconds)) return '—';
  const sec = Math.max(0, Math.round(seconds));
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) {
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return s ? `${m}m ${s}s` : `${m}m`;
  }
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return m ? `${h}h ${m}m` : `${h}h`;
}

/** Shorten a text for a preview. It ends after a whole word, unless one long word fills the space. */
export function truncate(str, n = 200) {
  const s = String(str ?? '');
  if (s.length <= n) return s;
  const cut = s.slice(0, n);
  const wordEnd = /\s/.test(s[n]) ? n : cut.search(/\s\S*$/);
  return (wordEnd > n / 2 ? cut.slice(0, wordEnd) : cut).replace(/[\s.,;:]+$/, '') + '…';
}

/** What an audit entry is about: its tool, or the request of a web action. While a host is being added, its address holds a code: left out. */
export function auditLabel(entry) {
  if (entry.tool_name || entry.tool) return entry.tool_name || entry.tool;
  if (entry.type === 'web_action' && entry.method && entry.path) return `${entry.method} ${entry.path.replace(/(\/hosts\/candidates\/)[^/]+/, '$1…')}`;
  return entry.type ? entry.type.replace(/_/g, ' ') : '—';
}

/** Text in pieces that a narrow column may put on separate lines: words stay whole, names and paths break after "_" and "/", and more than 20 letters in a row break where they have to. */
export function pieces(text) {
  return (String(text ?? '').match(/\s+|[^\s_/]+[_/]*|[_/]+/g) || []).flatMap(part => (part.length > 20 ? part.match(/[^]{1,8}/gu) : part));
}

/** Escape HTML entities for safe interpolation into v-html content. */
export function escapeHtml(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/** Locale-grouped number: 1234567  to  "1,234,567". */
export function fmtNum(n) {
  if (n == null || !isFinite(n)) return '—';
  return Number(n).toLocaleString();
}

/** A number with its noun: "1 entry", "1,204 entries". */
export function counted(n, one, many = one + 's') {
  const value = Number(n) || 0;
  return `${value.toLocaleString()} ${value === 1 ? one : many}`;
}

/** Compact token count: 1500  to  "1.5k", 950  to  "950". */
export function formatTokens(n) {
  if (n == null || !isFinite(n)) return '—';
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}
