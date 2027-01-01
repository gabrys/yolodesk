// `initial` until the first fetch: an empty list then says nothing about what exists.
let state = { pending: [], history: [], rules: [], projects: [], initial: true };
let activeTab = 'sessions';
let editingRuleId = null;
let historyRuleFilter = null;
let highlightedRuleId = null;
let highlightTimer = null;
let queueMarkup = null;
let queueDeciding = false;
const reasonDrafts = new Map();
const seededReasons = new Map();  // reason input id -> reviewer reason already pre-filled

function reasonInputId(requestId, subIndex = null) {
  return 'reason-' + requestId + (subIndex === null ? '' : '-sub-' + subIndex);
}

document.getElementById('queue-content').addEventListener('input', event => {
  if (event.target.matches('textarea.rule-text')) {
    reasonDrafts.set(event.target.id, event.target.value);
    clearTimeout(ruleTextTimer);
    ruleTextTimer = setTimeout(checkRuleText, 200);
  }
  if (event.target.matches('input.reason')) {
    reasonDrafts.set(event.target.id, event.target.value);
    cancelAutoDecideForInput(event.target.id);
  }
});

document.getElementById('queue-content').addEventListener('keydown', event => {
  if (event.key !== 'Enter' || event.isComposing || event.keyCode === 229 || event.repeat
      || !event.target.matches('.actions input.reason')) return;
  event.preventDefault();
  event.target.closest('.actions').querySelector('button.deny').click();
});

const TAB_PATHS = { live: '/rules', history: '/history', usage: '/ai-usage', sessions: '/sessions', projects: '/projects', vm: '/vm', setup: '/setup' };

// Verdict box for the queue's Review button.
function renderVerdict(decision, reason, stage, extra = '', explanation = '', headExtra = '') {
  const ok = decision === 'approved';
  return `
    <div class="test-result ${ok ? 'approved' : 'denied'}">
      <div class="verdict-head"><span><strong class="status-${esc(decision)}">${ok ? 'LOOKS GOOD' : 'REQUEST CHANGES'}</strong>
        <span class="pill">${esc(stage || '')}</span></span>${headExtra}</div>
      ${explanation ? `<div><strong>Script:</strong> ${esc(explanation)}</div>` : ''}
      ${reason ? `<div>${esc(reason)}</div>` : ''}
      ${extra}
    </div>`;
}

function tabFromPath() {
  if (sessionFromPath()) return 'sessions';
  // The root URL opens Sessions, and /sessions remains its direct link.
  return Object.keys(TAB_PATHS).find(t => TAB_PATHS[t] === location.pathname) || 'sessions';
}

// Switches tabs and keeps the URL in sync; `push` is false when the URL
// already says where we are (page load, back/forward).
function setTab(tab, push = true) {
  if (activeTab === 'sessions' && tab !== 'sessions') rememberOpenSession();
  if (activeTab === 'setup' && tab !== 'setup') {
    if (projectFormOpen) closeProjectForm();
  }
  clearSessionSelection();
  stopSessionsGrid();
  if (tab !== 'projects') {
    clearProjectRepoSuggestions();
    if (repoPush) closeRepoPush();
  }
  if (tab !== 'sessions') closeSessionOverflow();
  if (tab !== 'vm') closeVmTerminal();
  // Grid or list is a remembered view, not a place: it has no URL or history entry of its own.
  sessionGridOpen = tab === 'sessions' && prefGet(SESSION_GRID_PREF_KEY) === '1';
  activeTab = tab;
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  if (push && location.pathname !== TAB_PATHS[tab]) history.pushState({ tab }, '', TAB_PATHS[tab]);
  render();
  if (tab === 'usage') fetchUsage();
  if (tab === 'sessions') fetchSessions();
  if (tab === 'vm' || tab === 'setup') fetchVmStatus();
}

document.querySelectorAll('.tab').forEach(btn => {
  btn.onclick = () => {
    historyRuleFilter = null;
    // Coming back from another tab reopens the session left open; a click while
    // already on Sessions still leads to the list.
    const returning = btn.dataset.tab === 'sessions' && activeTab !== 'sessions';
    // A click while the list or grid is already showing drops its project filter.
    if (btn.dataset.tab === 'sessions' && activeTab === 'sessions' && !selectedSession) {
      sessionProjectFilter = '';
      prefSet(SESSION_PROJECT_FILTER_KEY, '');
    }
    setTab(btn.dataset.tab);
    if (returning) reopenRememberedSession();
  };
});

window.addEventListener('popstate', () => {
  historyRuleFilter = null;
  setTab(tabFromPath(), false);
});

let usage = null;
async function fetchUsage() {
  try {
    const res = await fetch('/api/ui/usage');
    usage = await res.json();
  } catch (e) {
    usage = { error: String(e), interval: usage ? usage.interval : 15 };
  }
  renderHeaderUsage();
  renderNewSessionAgentPresets();
  updateFileButtons();
  if (activeTab === 'usage') render();
}

// Header strip: one meter per model group, side by side, with the name and
// percentage inside it. Each meter shows the group's window furthest ahead
// of its expected usage; the full table lives in the AI usage tab.
let headerUsageMarkup = null;

// Colour of a usage percentage, shared by the header and the AI usage tab:
// red from 80% used, amber when ahead of the expected (even) pace.
function usageColorClass(used, expected) {
  if (used >= 80) return 'text-danger';
  return expected != null && used > expected ? 'text-warn' : '';
}

// Usage groups a model draws on: provider-wide ("*") ones and those listing a
// model the id names, whole words only; a listed name without a version covers
// every version (groups_for_model in reviewers.py).
// A group from an agent too old to list its models counts as provider-wide.
function groupsForModel(groups, model) {
  const slug = '-' + String(model || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') + '-';
  const unversioned = slug.replace(/-[0-9]+(?=-)/g, '');
  return groups.filter(g => ('models' in g ? g.models || [] : ['*'])
    .some(m => m === '*' || slug.includes(`-${m}-`) || unversioned.includes(`-${m}-`)));
}

// Names of the AGENT_PRESETS that draw on usage group `group` of provider `key`.
function agentPresetsOfGroup(key, provider, group) {
  return Object.entries(AGENT_PRESETS)
    .filter(([, a]) => a.provider === key && groupsForModel(provider.groups || [], a.model).includes(group))
    .map(([name]) => name);
}


function huMeter(key, name, w, fallback, tip, group = '', score = null) {
  // Hovering shows this model group's AI usage rows in a popover.
  const paceClass = usagePaceClass(score);
  const open = `<button type="button" class="hu-meter u-${esc(key)}${paceClass ? ' ' + paceClass : ''}" data-provider="${esc(key)}" data-group="${esc(group)}" aria-label="${esc(tip)}" onclick="historyRuleFilter = null; setTab('usage')">`;
  if (!w || w.used_percent == null) {
    return open + `<span class="hu-text"><span class="hu-label"><span class="hu-name">${esc(name)}</span></span><span class="hu-used u-dim">n/a</span></span></button>`;
  }
  const clamp = v => Math.max(0, Math.min(100, v));
  const used = clamp(w.used_percent);
  const pace = w.expected_percent == null ? null : clamp(w.expected_percent);
  const onTime = pace == null ? used : Math.min(used, pace);
  return open +
    `<span class="hu-fill" style="width:${onTime}%"></span>` +
    (used > onTime ? `<span class="hu-over" style="left:${onTime}%;width:${used - onTime}%"></span>` : '') +
    (pace != null ? `<span class="hu-mark" style="left:${pace}%"></span>` : '') +
    `<span class="hu-text"><span class="hu-label"><span class="hu-name">${esc(name)}</span>${fallback ? `<small>${esc(fallback)}</small>` : ''}</span>` +
    `<span class="hu-used ${usageColorClass(w.used_percent, w.expected_percent)}">${w.used_percent}%</span></span></button>`;
}

function renderHeaderUsage() {
  const el = document.getElementById('header-usage');
  const data = usage && usage.data;
  const items = [];
  for (const [key, p] of Object.entries((data && data.providers) || {})) {
    const presetNames = Object.keys(AGENT_PRESETS)
      .filter(name => AGENT_PRESETS[name].provider === key);
    if ((presetNames.length || key === 'openrouter') && !presetNames.some(agentPresetAvailable)) continue;
    if (p.error) {
      items.push(huMeter(key, p.name, null, '', p.name + ': ' + p.error));
      continue;
    }
    const groups = (p.groups || []).filter(g => (g.windows || []).length);
    for (const g of groups) {
      // Named after the one agent preset drawing on it, else after the group.
      const presets = agentPresetsOfGroup(key, p, g);
      const name = presets.length === 1 ? presets[0]
        : groups.length === 1 || g.name === 'All models' ? p.name : g.name.replace(/ +models$/i, '');
      const tip = [groups.length === 1 ? p.name : `${p.name} · ${g.name}`].concat(g.windows.map(w => {
        if (w.used_percent == null) return `${w.label}: unavailable`;
        let t = `${w.label}: ${w.used_percent}% used`;
        if (w.budget_usd != null) t += ` (${fmtUsageBudget(w)})`;
        if (w.expected_percent != null) t += `, pace ${w.expected_percent}%`;
        if (w.reset) t += `, resets ${fmtIn(w.reset)} (${fmtWhen(w.reset)})`;
        return t;
      }));
      // Used% minus pace in points, the worse of 5h/7d (ai_usage UsageGroup.score).
      const score = typeof g.score === 'number' ? g.score : null;
      if (score != null) tip.push(`Pace: ${score > 0 ? '+' : ''}${Math.round(score)} pts`);
      // The window furthest ahead of its expected usage, labelled 5h/7d.
      const over = x => x.used_percent == null ? -Infinity : x.used_percent - (x.expected_percent ?? x.used_percent);
      const w = g.windows.reduce((a, b) => (over(b) > over(a) ? b : a));
      items.push(huMeter(key, name, w, { Weekly: '7d', Monthly: '30d' }[w.label] || w.label, tip.join('\n'), g.name, score));
    }
  }
  const markup = items.join('');
  if (markup === headerUsageMarkup) return;
  headerUsageMarkup = markup;
  el.innerHTML = markup;
  el.style.setProperty('--hu-n', items.length || 1);
  el.hidden = !markup;
  document.getElementById('header-usage-fallback').hidden = Boolean(markup);
  if (huPopKey) showUsagePopover(huPopKey, huPopGroup);  // keep an open popover fresh
}

// Popover under a header meter with that model group's rows from the AI
// usage tab (same markup); a provider-level error shows the whole provider.
let huPopKey = null;
let huPopGroup = '';
let huPopAnchor = null;
function showUsagePopover(key, group, anchor = huPopAnchor) {
  const pop = document.getElementById('hu-pop');
  const p = usage && usage.data && usage.data.providers && usage.data.providers[key];
  if (!p || !anchor || !anchor.isConnected) {
    anchor = [...document.querySelectorAll('#header-usage .hu-meter')]
      .find(m => m.dataset.provider === key && m.dataset.group === group);
    if (!p || !anchor) { hideUsagePopover(); return; }
  }
  huPopKey = key;
  huPopGroup = group;
  huPopAnchor = anchor;
  const shown = group ? { ...p, groups: (p.groups || []).filter(g => g.name === group) } : p;
  const markup = `<div class="u-grid">${usageProvider(key, shown)}</div>`;
  if (pop.innerHTML !== markup) pop.innerHTML = markup;
  pop.hidden = false;
  const r = anchor.getBoundingClientRect();
  const width = pop.offsetWidth;
  pop.style.top = `${Math.round(r.bottom + 8)}px`;
  pop.style.left = `${Math.round(Math.max(8, Math.min(r.left, window.innerWidth - width - 8)))}px`;
}

function hideUsagePopover() {
  huPopKey = null;
  huPopGroup = '';
  huPopAnchor = null;
  document.getElementById('hu-pop').hidden = true;
}

// Only a real mouse hovers: touch browsers fake mouseover on tap, which would
// pop the table up instead of acting as the click (open the AI usage tab).
document.getElementById('header-usage').addEventListener('pointerover', e => {
  if (e.pointerType !== 'mouse') return;
  const meter = e.target.closest('.hu-meter');
  if (meter && meter !== huPopAnchor) showUsagePopover(meter.dataset.provider, meter.dataset.group, meter);
});
document.getElementById('header-usage').addEventListener('pointerout', e => {
  if (e.pointerType !== 'mouse') return;
  const to = e.relatedTarget;
  if (!to || !to.closest || !to.closest('.hu-meter')) hideUsagePopover();
});

// Where a decision came from (decision.labels, set by the server). Records
// without labels (decided before they existed) show none.
const DECISION_LABEL_INFO = {
  'rule': ['rule', 'An existing rule matched'],
  'prior': ['prior accept', 'An earlier Accept (12h) of this exact call matched'],
  'ai-review': ['AI review', 'Decided with an AI review of the script'],
  'click': ['click', 'The operator clicked'],
  'lazy': ['lazy', 'No operator reaction: applied automatically after 30s'],
  'new-12h': ['+ 12h', 'This decision accepted this exact call for 12h (linked below)'],
  'new-rule': ['+ rule', 'This decision created a permanent rule (linked below)'],
};

const GENERATED_REASONS = ['All subcommands matched allow rules', 'All subcommands approved', 'Approved in UI', 'Denied in UI'];
function isGeneratedReason(reason) {
  reason = reason || '';
  return GENERATED_REASONS.includes(reason) || reason.startsWith('Matched rule (')
    || reason.startsWith('Auto-accepted for 12h after') || reason.startsWith('Auto-accepted once after') || reason.startsWith('Auto-accepted after review');
}

function renderDecisionLabels(req) {
  const labels = (req.decision && req.decision.labels) || [];
  return labels.map(l => {
    const [text, tip] = DECISION_LABEL_INFO[l] || [l, ''];
    return ` <span class="pill dl dl-${esc(l)}" title="${esc(tip)}">${esc(text)}</span>`;
  }).join('');
}

// How long the agent waited for the decision (omitted for instant rule matches).
function fmtWaited(req) {
  const d = req.decision || {};
  const ms = Date.parse(d.decided_at) - Date.parse(req.created_at);
  if (isNaN(ms) || ms < 1000) return '';
  const s = Math.round(ms / 1000);
  const text = s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`;
  return `<span title="Time from request to decision">waited ${text}</span>`;
}

function fmtReset(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  if (isNaN(d)) return null;
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtIn(iso) {
  const ms = Date.parse(iso) - Date.now();
  if (isNaN(ms)) return null;
  if (ms <= 0) return 'now';
  const mins = Math.round(ms / 60000);
  const d = Math.floor(mins / 1440), h = Math.floor(mins % 1440 / 60), m = mins % 60;
  return 'in ' + (d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`);
}

function fmtTime24(d, withSeconds = false) {
  const p = n => String(n).padStart(2, '0');
  const base = `${p(d.getHours())}:${p(d.getMinutes())}`;
  return withSeconds ? `${base}:${p(d.getSeconds())}` : base;
}

function fmtWhen(iso) {
  const d = new Date(iso);
  const time = fmtTime24(d);
  if (d.toDateString() === new Date().toDateString()) return time;
  // Beyond a full week a bare weekday is ambiguous: show the date.
  if (d - Date.now() > 7 * 864e5)
    return d.toLocaleDateString([], { day: 'numeric', month: 'short' }) + ' ' + time;
  return d.toLocaleDateString([], { weekday: 'short' }) + ' ' + time;
}

// Bar: usage in the provider's color (red where it runs ahead of the
// elapsed share of the window), elapsed time shaded, a tick at the pace mark.
function usageBar(used, expected) {
  const clamp = v => Math.max(0, Math.min(100, v));
  used = clamp(used);
  const mark = expected == null ? null : clamp(expected);
  const onTime = mark == null ? used : Math.min(used, mark);
  let html = '';
  if (mark != null) html += `<span class="u-elapsed" style="width:${mark}%"></span>`;
  html += `<span class="u-fill" style="width:${onTime}%"></span>`;
  if (used > onTime) html += `<span class="u-over" style="left:${onTime}%;width:${used - onTime}%"></span>`;
  if (mark != null) html += `<span class="u-mark" style="left:${mark}%"></span>`;
  return `<div class="u-track">${html}</div>`;
}

// The AI usage tab and the header popover show bars (usage vs pace) for short
// windows and charts (usage over the window) for 7d+ windows.
const USAGE_LONG_WINDOW_MS = 7 * 24 * 60 * 60 * 1000;

function isLongUsageWindow(item) {
  const h = item && item.history;
  const start = Date.parse(h && h.start), end = Date.parse(h && h.end);
  if (!isNaN(start) && !isNaN(end) && end > start) {
    return (end - start) >= USAGE_LONG_WINDOW_MS;
  }
  const label = String((item && item.label) || '').trim().toLowerCase();
  if (label === 'weekly' || label === 'monthly') return true;
  const d = label.match(/^(\d+(?:\.\d+)?)\s*d$/);
  if (d) return parseFloat(d[1]) >= 7;
  const w = label.match(/^(\d+(?:\.\d+)?)\s*w$/);
  if (w) return parseFloat(w[1]) >= 1;
  return false;
}

// Usage over the window from the server's `history` ({start, end, points:
// [[%, minutes since start], ...] as steps}). X: window start → end,
// nothing right of now; Y: 0–100 % of the quota. A window that has not
// started (0 %, no reset) has no time scale: an empty chart at the start of
// its window (all of it still ahead), with the pace line.
const USAGE_CHART_NS = 'vector-effect="non-scaling-stroke"';
const USAGE_CHART_GRID = [25, 50, 75].map(y => `<line class="u-ch-grid" ${USAGE_CHART_NS} x1="0" x2="100" y1="${y}" y2="${y}"/>`).join('');

function usageChart(item) {
  const h = item.history;
  const start = Date.parse(h && h.start), end = Date.parse(h && h.end);
  if (!h || isNaN(start) || isNaN(end) || end <= start || !Array.isArray(h.points) || !h.points.length) {
    if (item.used_percent !== 0 || item.reset || item.reset_text) return `<span class="u-dim">no history</span>`;
    return `<svg class="u-chart" viewBox="0 0 100 100" preserveAspectRatio="none" role="img" aria-label="${esc(`${item.label}: not started, 0% used`)}">` +
      `<title>Not started: 0% used; the dashed line is the even pace</title>` +
      `<rect class="u-ch-future" x="0" y="0" width="100" height="100"/>${USAGE_CHART_GRID}` +
      `<line class="u-ch-pace" ${USAGE_CHART_NS} x1="0" y1="100" x2="100" y2="0"/></svg>`;
  }
  const clamp = v => Math.max(0, Math.min(100, v));
  const xOf = ms => clamp((ms - start) / (end - start) * 100);
  // Steps: each value holds until the next point.
  const pts = [];
  for (const [v, m] of h.points) {
    const x = xOf(start + m * 60000);
    if (pts.length) pts.push([x, pts[pts.length - 1][1]]);
    pts.push([x, clamp(v)]);
  }
  const line = pts.map(([x, y]) => `${x.toFixed(2)},${(100 - y).toFixed(2)}`).join(' ');
  const nowX = xOf(Date.now());
  const lastX = pts[pts.length - 1][0];
  const used = item.used_percent;
  const ns = USAGE_CHART_NS;
  return `<svg class="u-chart" viewBox="0 0 100 100" preserveAspectRatio="none" role="img" aria-label="${esc(`${item.label}: usage over the window`)}">` +
    `<title>${esc(used)}% used now; the dashed line is the even pace</title>` +
    `<rect class="u-ch-future" x="${nowX.toFixed(2)}" y="0" width="${(100 - nowX).toFixed(2)}" height="100"/>` +
    USAGE_CHART_GRID +
    `<line class="u-ch-pace" ${ns} x1="0" y1="100" x2="100" y2="0"/>` +
    `<polygon class="u-ch-area" points="${pts[0][0].toFixed(2)},100 ${line} ${lastX.toFixed(2)},100"/>` +
    `<polyline class="u-ch-line" ${ns} points="${line}"/></svg>`;
}

// OpenRouter: this week's spending against the budget set in Accounts.
function fmtUsageBudget(item) {
  return `$${Number(item.spent_usd).toFixed(2)} of $${Number(item.budget_usd).toFixed(2)}`;
}

// One grid row of a usage window; `first` marks the first row of a model group.
function usageCells(item, first) {
  const cell = (cls, html, attrs = '') => `<div class="u-cell ${cls}${first ? ' u-first' : ''}"${attrs}>${html}</div>`;
  const used = item.used_percent;
  const label = cell('u-c-window', esc(item.label));
  if (used == null) return label + cell('u-c-rest u-dim', 'unavailable');
  const exp = item.expected_percent;
  let reset;
  if (item.reset) reset = `${esc(fmtIn(item.reset))}<span class="u-when">${esc(fmtWhen(item.reset))}</span>`;
  else if (item.reset_text) reset = esc(item.reset_text);
  else reset = `<span class="u-dim">${used === 0 ? 'not started' : 'unknown'}</span>`;
  if (item.budget_usd != null) reset += `<span class="u-when">${esc(fmtUsageBudget(item))}</span>`;
  return label +
    (isLongUsageWindow(item) ? cell('u-c-bar u-chart-cell', usageChart(item))
      : cell('u-c-bar', usageBar(used, exp))) +
    cell(`u-c-used u-used ${usageColorClass(used, exp)}`, used + '%') +
    cell('u-c-pace u-dim', exp == null ? '–' : exp + '%') +
    cell('u-c-resets', reset, item.reset ? ` title="${esc(fmtReset(item.reset))}"` : '');
}

function usageProvider(key, p) {
  const groups = p.groups || [];
  // Used-up windows: flag them next to the provider name.
  const exhausted = [];
  for (const g of groups) for (const w of g.windows) {
    if (w.used_percent == null || w.used_percent < 99) continue;
    let t = 'exhausted, resets ' + (w.reset ? fmtWhen(w.reset) : w.reset_text || '?');
    if (groups.length > 1 && g.name !== 'All models') t = g.name + ': ' + t;
    if (!exhausted.includes(t)) exhausted.push(t);
  }
  const alerts = exhausted.map(t => `<span class="u-alert">${esc(t)}</span>`).join(' ');
  let body;
  if (p.error) {
    body = `<div class="u-cell u-c-full u-dim" title="${esc(p.error)}"><span class="u-clip">Unavailable: ${esc(p.error)}</span></div>`;
  } else {
    // Every provider gets the same columns so all cards line up. A lone
    // group named after the provider itself (Codex) covers all its models.
    const modelName = g => groups.length === 1 && [key, p.name.toLowerCase()].includes(g.name.toLowerCase())
      ? 'All models' : g.name;
    body = '<div class="u-cell u-th u-c-model">Models</div><div class="u-cell u-th u-c-window">Window</div>' +
      '<div class="u-cell u-th u-c-bar">Usage</div>' +
      '<div class="u-cell u-th u-c-used">Used</div>' +
      '<div class="u-cell u-th u-c-pace" title="Elapsed share of the window">Pace</div>' +
      '<div class="u-cell u-th u-c-resets">Resets</div>' +
      groups.map(g =>
        `<div class="u-cell u-group-row">${esc(modelName(g))}</div>` +
        g.windows.map((w, i) =>
          (i === 0 ? `<div class="u-cell u-c-model u-first" style="grid-row: span ${g.windows.length}">${esc(modelName(g))}</div>` : '') +
          usageCells(w, i === 0)).join('')).join('');
  }
  return `<section class="u-provider u-${esc(key)}${p.error ? ' u-off' : ''}">` +
    `<h2 class="panel-title"><span><span class="u-dot"></span>${esc(p.name)}</span><span>${alerts}</span></h2>` +
    `<div class="card u-card">${body}</div></section>`;
}

function renderUsage() {
  const u = usage || {};
  const status = [`refreshes every ${u.interval || 15}s`];
  if (u.loading) status.push('refreshing…');
  else if (u.updated_at) status.push('updated ' + fmtTime24(new Date(u.updated_at), true));
  let body;
  // Providers without data, mostly not logged in, go last.
  const providers = Object.entries((u.data && u.data.providers) || {}).sort(([, a], [, b]) => Boolean(a.error) - Boolean(b.error));
  if (u.data) body = '<div class="u-grid">' + providers.map(([k, p]) => usageProvider(k, p)).join('') + '</div>';
  else if (u.error && !u.loading) body = `<div class="empty text-danger">Unavailable: ${esc(u.error)}</div>`;
  else body = '';
  return `<h2 class="panel-title u-heading"><span>AI usage</span><span class="u-status">${esc(status.join(' · '))}</span></h2>${body}`;
}

const FAVICON_SHIELD = "M16 2 4 6v9c0 7.5 5.1 13.4 12 15 6.9-1.6 12-7.5 12-15V6z";
let faviconColor;
function setFavicon(pending) {
  const dot = document.getElementById('status-dot');
  const offline = !dot.hidden && !dot.classList.contains('online');
  const color = offline ? '%23f85149' : pending ? '%23d29922' : '%23238636';
  if (color === faviconColor) return;
  faviconColor = color;
  const glyph = offline || pending
    ? "<path d='M16 9v8' stroke='%230d1117' stroke-width='3.4' stroke-linecap='round'/><circle cx='16' cy='22.5' r='2' fill='%230d1117'/>"
    : "<path d='m10 16 4 4 8-8' fill='none' stroke='%23fff' stroke-width='3.2' stroke-linecap='round' stroke-linejoin='round'/>";
  const svg = "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><path d='" + FAVICON_SHIELD +
    "' fill='" + color + "'/>" + glyph + "</svg>";
  document.getElementById('favicon').href = 'data:image/svg+xml,' + svg;
}

const HISTORY_FILTERS_STORAGE_KEY = 'yolodesk:history-filters';
const HISTORY_STATUS_MODES = [
  ['all', 'All', 'All statuses'],
  ['approved', 'Approved', 'Approved requests'],
  ['denied', 'Denied', 'Denied requests'],
  ['other', 'Other', 'Expired or cancelled requests'],
];
const HISTORY_SOURCE_MODES = [
  ['all', 'All', 'All decision sources'],
  ['non-rule', 'Non-rule', 'Exclude automatic rule and 12h matches'],
  ['lazy', 'Lazy', 'Auto-decided after 30s idle'],
  ['click', 'Manual', 'Decided manually by clicking'],
  ['ai-review', 'AI review', 'Python scripts with AI review'],
  ['rule', 'Rule', 'Matched a permanent rule or 12h acceptance'],
];

function defaultHistoryFilters() {
  return { status: 'all', source: 'all' };
}

function loadHistoryFilters() {
  const filters = defaultHistoryFilters();
  try {
    const raw = JSON.parse(prefGet(HISTORY_FILTERS_STORAGE_KEY) || '{}');
    if (raw && typeof raw === 'object') {
      if (HISTORY_STATUS_MODES.some(([m]) => m === raw.status)) filters.status = raw.status;
      if (HISTORY_SOURCE_MODES.some(([m]) => m === raw.source)) filters.source = raw.source;
    }
  } catch (e) {}
  return filters;
}

let historyFilters = loadHistoryFilters();

function saveHistoryFilters() {
  prefSet(HISTORY_FILTERS_STORAGE_KEY, JSON.stringify(historyFilters));
}

function setHistoryFilter(key, value) {
  historyFilters[key] = value;
  saveHistoryFilters();
  render();
}

function openRuleHistory(ruleId) {
  historyFilters = defaultHistoryFilters();
  saveHistoryFilters();
  historyRuleFilter = ruleId;
  setTab('history');
}

function clearHistoryRuleFilter() {
  historyRuleFilter = null;
  render();
}

function clearHistoryFilter() {
  historyRuleFilter = null;
  historyFilters = defaultHistoryFilters();
  saveHistoryFilters();
  render();
}

function jumpToRule(ruleId) {
  historyRuleFilter = null;
  ruleScopeFilter = '';
  if (state.rules.some(r => r.id === ruleId && r.bundled)) showBundledRules = true;
  highlightedRuleId = ruleId;
  setTab('live');
  const el = document.getElementById('rule-' + ruleId);
  if (el) {
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
  if (highlightTimer) clearTimeout(highlightTimer);
  highlightTimer = setTimeout(() => {
    highlightedRuleId = null;
    const cur = document.getElementById('rule-' + ruleId);
    if (cur) cur.classList.remove('rule-highlight');
  }, 2400);
}

function jumpToScript(id) {
  openScripts.add('script-' + id);
  jumpToRule('script-' + id);
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function fetchState() {
  const res = await fetch('/api/ui/state');
  if (!res.ok) throw new Error('Could not refresh approvals.');
  state = await res.json();
  applyAgentPresets(state.agent_presets);
  render();
}

async function decide(id, decision, allowAlways = null, prefix = '', subIndex = null, reasonOverride = null, feedbackButton = null) {
  if (queueDeciding) return;
  const reasonEl = document.getElementById(reasonInputId(id, subIndex));
  // The reason box is a deny reason only; approvals never carry a comment.
  const reason = decision === 'denied' ? reasonOverride ?? (reasonEl ? reasonEl.value : '') : '';
  const errorLabel = document.getElementById('queue-decision-error');
  errorLabel.textContent = '';
  const feedbackUntil = performance.now() + 600;
  const actions = feedbackButton?.closest('.actions');
  const disabledControls = actions?.querySelectorAll('button:enabled, input:enabled');
  if (actions) {
    queueDeciding = true;
    autoCurrent = null;
    feedbackButton.textContent = decision === 'denied' ? 'Denied' : 'Accepted';
    actions.classList.add('is-deciding');
    disabledControls.forEach(control => control.disabled = true);
  }
  try {
    const response = await fetch('/api/ui/requests/' + encodeURIComponent(id) + '/decision', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ decision, reason, allow_always: allowAlways, prefix, sub_index: subIndex, scope: decisionScope(id, subIndex) }),
    });
    if (!response.ok) {
      const { error } = await response.json().catch(() => ({}));
      throw new Error(response.status === 400 && error ? error : 'Could not record the decision.');
    }
    await fetchState();
    if (actions) {
      await new Promise(resolve => setTimeout(resolve, Math.max(0, feedbackUntil - performance.now())));
    }
  } catch (error) {
    errorLabel.textContent = error.message;
  } finally {
    if (actions) {
      queueDeciding = false;
      actions.classList.remove('is-deciding');
      disabledControls.forEach(control => control.disabled = false);
      queueMarkup = null;
      render();
    }
  }
}

async function deleteRule(id) {
  if (editingRuleId === id) editingRuleId = null;
  await fetch('/api/ui/rules/' + encodeURIComponent(id), { method: 'DELETE' });
  await fetchState();
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && editingRuleId) {
    cancelEditRule();
  }
});

function startEditRule(id) {
  editingRuleId = id;
  render();
  const inp = document.getElementById('edit-val-' + id);
  if (inp && !inp.disabled) {
    inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
  }
}

function cancelEditRule() {
  editingRuleId = null;
  fetchState();
}

async function saveEditRule(id, kind) {
  const action = document.getElementById('edit-action-' + id).value;
  const val = document.getElementById('edit-val-' + id).value.trim();
  const body = { action };
  const reasonEl = document.getElementById('edit-reason-' + id);
  if (reasonEl && action !== 'allow') body.reason = reasonEl.value.trim();
  const modeEl = document.getElementById('edit-mode-' + id);
  if (modeEl) body.mode = modeEl.value;
  const scope = document.getElementById('edit-scope-' + id).value;
  body.project = scope.startsWith('project:') ? scope.slice('project:'.length) : '';
  body.session = scope.startsWith('session:') ? scope.slice('session:'.length) : '';
  if (kind === 'command_prefix' || kind === 'path_prefix' || kind === 'domain') {
    body.prefix = val;
  } else if (kind === 'exact') {
    const rule = state.rules.find(r => r.id === id);
    const key = (rule && rule.arguments && 'CommandLine' in rule.arguments) ? 'CommandLine' : 'command';
    body.arguments = { [key]: val };
  }
  // Bundled rules are read-only: editing one saves a copy as a user rule.
  const source = state.rules.find(r => r.id === id);
  const copy = Boolean(source && source.bundled);
  if (copy) Object.assign(body, { kind, tool: source.tool });
  await fetch('/api/ui/rules' + (copy ? '' : '/' + encodeURIComponent(id)), {
    method: copy ? 'POST' : 'PUT',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  });
  editingRuleId = null;
  await fetchState();
}

// Expanded full-command boxes stay open across periodic re-renders.
const openScripts = new Set();

function isPython(target) {
  return !!target && target.python_script != null;
}

// Tool label for the card head: inline `python3 -c` scripts show as Python.
// Canonical tool names (`run`, `read`, `edit`, `ask`, ...) keep the raw
// agent-specific tool name in the tooltip when it differs.
const SHELL_TOOL_NAMES = ['run', 'Bash', 'run_command'];
function toolLabel(req, target = req) {
  if (isPython(target)) return `<span class="pill python">Python</span>`;
  const shown = SHELL_TOOL_NAMES.includes(req.tool) ? 'run' : req.tool;
  const raw = req.raw_tool || (shown !== req.tool ? req.tool : '');
  const tip = raw && raw !== shown ? ` title="${esc(raw)}"` : '';
  return `<span${tip}>${esc(shown)}</span>`;
}

// Keep the full source in the DOM; CSS limits the visible preview.
function renderPythonScript(script) {
  return `<pre class="py-script">${markParents(esc(script))}</pre>`;
}

const PATH_ARG_KEYS = ['Path', 'file_path', 'path', 'TargetFile', 'DirectoryPath', 'SearchPath'];

function extractPathArg(args) {
  if (!args) return null;
  for (const key of PATH_ARG_KEYS) {
    const val = args[key];
    if (typeof val === 'string' && val.trim()) return val;
  }
  return null;
}

function callSummary(req) {
  const args = req.arguments || {};
  if (typeof args.command === 'string') {
    const label = req.tool === 'apply_patch' ? 'Copy patch' : 'Copy command';
    return { text: args.command, copyText: args.command, copyLabel: label };
  }
  if (typeof args.CommandLine === 'string') {
    return { text: args.CommandLine, copyText: args.CommandLine, copyLabel: 'Copy command' };
  }
  if (req.tool === 'web_search' || req.tool === 'search_web') {
    const doms = args.domain || (Array.isArray(args.allowed_domains) && args.allowed_domains.length ? args.allowed_domains.join(', ') : '');
    const d = doms ? `[${doms}] ` : '';
    const q = String(args.query || '');
    return { text: `${d}${q}`, copyText: q || `${d}${q}`, copyLabel: 'Copy query' };
  }
  if (req.tool === 'web_fetch') {
    const u = args.url || args.Url;
    if (typeof u === 'string' && u) return { text: u, copyText: u, copyLabel: 'Copy URL' };
  }
  if (req.tool === 'webrun') {
    const parts = [];
    for (const [op, items] of Object.entries(args)) {
      if (!Array.isArray(items)) continue;
      for (const it of items) {
        const o = it || {};
        const what = o.q != null ? o.q : (o.ref_id != null ? o.ref_id : JSON.stringify(o));
        parts.push(`${op}: ${what}${o.pattern != null ? ` [${o.pattern}]` : ''}`);
      }
    }
    const d = (req.domains || []).length ? `[${req.domains.join(', ')}${req.domains_unresolved ? ', ?' : ''}] ` : '';
    const text = d + parts.join('\n');
    return { text, copyText: text, copyLabel: 'Copy call' };
  }
  const p = extractPathArg(args);
  if (p !== null) {
    const s = args.StartLine;
    const e = args.EndLine;
    const pat = args.pattern || args.Query || args.Pattern;
    let text = (s || e) ? `${p} (L${s || 1}-${e || ''})` : p;
    if (typeof pat === 'string' && pat) text += ` [${pat}]`;
    return { text, copyText: p, copyLabel: 'Copy path' };
  }
  const json = JSON.stringify(args, null, 2);
  return { text: json, copyText: json, copyLabel: 'Copy args' };
}

function formatArgs(req) {
  return callSummary(req).text;
}

// In an escaped command, links `<(yscript get ID)` to the script in Rules, where it is
// listed for as long as it is accepted.
function linkScripts(html) {
  return html.replace(/&lt;\(yscript get ([0-9a-f]{6})\)/g, (text, id) => (state.scripts || []).some(s => s.id === id)
    ? `<a href="#rule-script-${id}" onclick="jumpToScript('${id}');return false;" title="Show the script in Rules">${text}</a>` : text);
}

// Marks `..` in the paths of escaped text, as it can lead out of the directory that a path
// seems to name. Ranges such as `main..topic` stay plain.
function markParents(html) {
  return html.replace(/(?<![\w.~^@*-])\.\.(?![\w.])/g, '<span class="parent-dir">..</span>');
}

// Body of a card: the script for Python, otherwise the formatted call.
// `meta` (history: wait and time) goes right-aligned on the copy-button line.
function renderCallBody(req, target, key, meta = '') {
  const info = target === req
    ? callSummary(req)
    : { text: target.command, copyText: target.command, copyLabel: 'Copy command' };
  // Use the full text for copying, including when the history preview is clipped.
  const command = `<pre class="call-cmd">${markParents(linkScripts(esc(info.text)))}</pre>`;
  // Inline code is part of the command; the code of a submitted script is not, so show both.
  const python = isPython(target);
  const body = (!python || target.script_id ? command : '') + (python ? renderPythonScript(target.python_script) : '');
  const buttons = [python
    ? copyBtn(key + '-py', 'Copy script', target.python_script)
    : copyBtn(key + '-cmd', info.copyLabel, info.copyText)];
  if (target !== req) buttons.push(copyBtn(key + '-full', 'Copy full command', formatArgs(req)));
  return body + `<div class="copy-bar">${buttons.join('')}${meta ? `<div class="meta copy-meta">${meta}</div>` : ''}</div>`;
}

// Texts behind the copy buttons, by key, so they stay out of the HTML attributes.
const copyTexts = new Map();

function copyBtn(key, label, text) {
  copyTexts.set(key, String(text));
  return `<button class="ghost copy-btn" onclick="copyText('${esc(key)}', this)">${esc(label)}</button>`;
}

async function copyText(key, btn) {
  await writeClipboard(copyTexts.get(key) || '');
  showButtonDone(btn, 'Copied');
}

// Confirms an action on its own button for a moment.
function showButtonDone(btn, doneLabel) {
  const label = btn.textContent;
  btn.textContent = doneLabel;
  btn.disabled = true;
  setTimeout(() => { btn.textContent = label; btn.disabled = false; }, 1200);
}

async function writeClipboard(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (e) {
    const ta = document.createElement('textarea');
    ta.value = text;
    // Outside an open modal dialog nothing can be selected.
    (document.querySelector('dialog[open]') || document.body).appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
  }
}

// Token bars start in Approve mode; the label toggles a card's bar to Deny
// mode, where a click creates a deny rule with the reason typed below it.
const denyModes = new Set();  // token bar keys in Deny mode
const freeFormModes = new Set();  // token bar keys where the rule is typed instead of picked
const ruleScopes = new Map();  // token bar key -> scope chosen for the rule of this decision
let ruleTextTimer = null;

const RULE_SCOPES = [['all', 'Everywhere'], ['project', 'This project'], ['session', 'This session']];

function requestSessionId(req) {
  const context = req.context || {};
  const id = context.session_id || context.thread_id || context.conversation_id;
  return typeof id === 'string' ? id.trim().toLowerCase() : '';
}

function ruleScopeAvailable(req, scope) {
  return scope === 'all' || Boolean(scope === 'project' ? requestProjectName(req) : requestSessionId(req));
}

// The chosen scope, or the default: the project, else the session, else everywhere.
function ruleScope(req, subIndex = null) {
  const chosen = ruleScopes.get(tokenBarKey(req.id, subIndex));
  return [chosen, 'project', 'session', 'all'].find(scope => scope && ruleScopeAvailable(req, scope));
}

function decisionScope(reqId, subIndex = null) {
  const req = state.pending.find(r => r.id === reqId);
  return req ? ruleScope(req, subIndex) : 'all';
}

function setRuleScope(reqId, subIndex, scope) {
  ruleScopes.set(tokenBarKey(reqId, subIndex), scope);
  render();
}

function renderScopeBar(req, subIndex = null) {
  const current = ruleScope(req, subIndex);
  const session = sessionForRequest(req);
  const names = { all: 'All projects and sessions', project: requestProjectName(req), session: session?.name || requestSessionId(req) };
  const buttons = RULE_SCOPES.map(([scope, label]) => {
    const available = ruleScopeAvailable(req, scope);
    const tip = available ? names[scope] : `This request has no known ${scope}`;
    return `<button type="button" class="sort-btn${scope === current ? ' active' : ''}" aria-pressed="${scope === current}" ${available ? '' : 'disabled'}
      onclick="setRuleScope('${esc(req.id)}', ${subIndex === null ? 'null' : subIndex}, '${scope}')" title="${esc(tip)}">${label}</button>`;
  }).join('');
  return `<div class="scope-bar"><span>Applies to</span><span class="sort-pills" role="group" aria-label="Applies to">${buttons}</span></div>`;
}

// Choosing Deny or typing a rule is a decision in progress: stop the auto-decision.
function cancelAutoDecideFor(reqId, subIndex) {
  if (autoCurrent && autoCurrent.reqId === reqId && autoCurrent.subIndex === subIndex) {
    cancelAutoDecide(autoCurrent.key);
  }
}

function ruleTextId(reqId, subIndex = null) {
  return 'rule-text-' + tokenBarKey(reqId, subIndex);
}

function setFreeForm(reqId, subIndex, on) {
  const key = tokenBarKey(reqId, subIndex);
  if (on) {
    freeFormModes.add(key);
    cancelAutoDecideFor(reqId, subIndex);
  } else {
    freeFormModes.delete(key);
  }
  render();
  if (on) document.getElementById(ruleTextId(reqId, subIndex))?.focus();
}

// Tells whether the typed rule covers the shown request; the server knows how rules match.
async function checkRuleText() {
  const input = document.querySelector('#queue-content textarea.rule-text');
  if (!input) return;
  const text = input.value;
  let matches;
  try {
    const response = await fetch('/api/ui/requests/' + encodeURIComponent(input.dataset.req) + '/rule-check', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ prefix: text, sub_index: input.dataset.sub === '' ? null : Number(input.dataset.sub) }),
    });
    if (!response.ok) return;
    ({ matches } = await response.json());
  } catch (e) {
    return;  // saving checks the rule again
  }
  // The card may have been rendered again meanwhile, or the text changed.
  const shown = document.getElementById(input.id);
  if (!shown || shown.value !== text) return;
  shown.classList.toggle('invalid', !matches);
  const box = shown.closest('.prefix-builder');
  box.querySelector('.rule-save').disabled = !matches;
  const status = box.querySelector('.rule-match');
  status.textContent = matches ? 'Matches this request' : 'Does not match this request';
  status.className = 'rule-match ' + (matches ? 'status-approved' : 'status-denied');
}

function tokenBarKey(reqId, subIndex = null) {
  return subIndex === null ? reqId : `${reqId}-sub-${subIndex}`;
}

function ruleReasonInputId(reqId, subIndex = null) {
  return 'rule-reason-' + tokenBarKey(reqId, subIndex);
}

function tokenPreviewIdle(deny) {
  return deny
    ? 'Type the reason, then click a token to deny always up to that prefix'
    : 'Hover & click a token to allow always up to that prefix';
}

function highlightTokens(reqId, idx) {
  const bar = document.getElementById('tokens-' + reqId);
  const preview = document.getElementById('preview-' + reqId);
  if (!bar) return;
  const deny = denyModes.has(reqId);
  const btns = bar.querySelectorAll('.token-btn');
  btns.forEach((b, i) => b.classList.toggle('lit', idx >= 0 && i <= idx));
  if (preview) {
    if (idx >= 0 && btns[idx]) {
      preview.textContent = (deny ? 'Click to deny always: ' : 'Click to allow always: ') + btns[idx].dataset.prefix;
    } else {
      preview.textContent = tokenPreviewIdle(deny);
    }
  }
}

function toggleTokenMode(reqId, subIndex = null) {
  const key = tokenBarKey(reqId, subIndex);
  if (denyModes.has(key)) {
    denyModes.delete(key);
  } else {
    denyModes.add(key);
    cancelAutoDecideFor(reqId, subIndex);
  }
  queueMarkup = null;
  render();
  const input = document.getElementById(ruleReasonInputId(reqId, subIndex));
  if (input) input.focus();
}

function saveRuleText(reqId, subIndex = null) {
  const text = document.getElementById(ruleTextId(reqId, subIndex)).value.trim();
  if (text) createRule(text, reqId, subIndex);
}

// Decides the request with a new rule: allow, or deny with the reason typed below.
function createRule(prefix, reqId, subIndex = null) {
  if (!denyModes.has(tokenBarKey(reqId, subIndex))) {
    decide(reqId, 'approved', 'prefix', prefix, subIndex);
    return;
  }
  const input = document.getElementById(ruleReasonInputId(reqId, subIndex));
  const reason = input ? input.value.trim() : '';
  if (!reason) {
    if (input) { input.classList.add('invalid'); input.focus(); }
    return;
  }
  decide(reqId, 'denied', 'prefix', prefix, subIndex, reason);
}

function renderTokenBar(reqId, tokens, prefixes, ruleText, subIndex = null, approveLabel = 'Approve:') {
  if (!tokens.length || tokens.length !== prefixes.length) return '';
  const domKey = tokenBarKey(reqId, subIndex);
  const deny = denyModes.has(domKey);
  const free = freeFormModes.has(domKey);
  const subArg = subIndex === null ? 'null' : subIndex;
  const modeBtn = (on, label, tip) =>
    `<button type="button" class="sort-btn${free === on ? ' active' : ''}" aria-pressed="${free === on}" onclick="setFreeForm('${esc(reqId)}', ${subArg}, ${on})" title="${tip}">${label}</button>`;
  const buttons = tokens.map((tok, i) =>
    `<button class="token-btn" data-prefix="${esc(prefixes[i])}"
      onmouseenter="highlightTokens('${esc(domKey)}', ${i})"
      onclick="createRule(this.dataset.prefix, '${esc(reqId)}', ${subArg})"
    >${markParents(esc(tok))}</button>`
  ).join('');
  const reasonRow = deny
    ? `<div class="rule-reason-row"><input class="reason" id="${esc(ruleReasonInputId(reqId, subIndex))}" placeholder="Deny reason, told to the agent (required)..." oninput="this.classList.remove('invalid')" /></div>`
    : '';
  const editor = free
    ? `<textarea class="rule-text" id="${esc(ruleTextId(reqId, subIndex))}" data-req="${esc(reqId)}" data-sub="${subIndex === null ? '' : subIndex}" data-suggested="${esc(ruleText || '')}" rows="2" spellcheck="false" autocapitalize="off" autocomplete="off" aria-label="Rule"></textarea>
      <div class="rule-text-actions"><button type="button" class="rule-save ${deny ? 'deny' : 'always'}" onclick="saveRuleText('${esc(reqId)}', ${subArg})">Save rule &amp; ${deny ? 'deny' : 'accept'}</button><span class="rule-match" role="status"></span></div>`
    : `<div class="token-bar" id="tokens-${esc(domKey)}">${buttons}</div>`;
  const hint = free ? 'Type any rule; * matches anything' : tokenPreviewIdle(deny);
  return `
    <div class="prefix-builder${deny ? ' deny-mode' : ''}" onmouseleave="highlightTokens('${esc(domKey)}', -1)">
      <div class="prefix-label">
        <button class="mode-toggle" onclick="toggleTokenMode('${esc(reqId)}', ${subArg})" title="Switch between creating allow and deny rules">${esc(deny ? 'Deny:' : approveLabel)}</button>
        <span id="preview-${esc(domKey)}" class="prefix-preview">${esc(hint)}</span>
        <span class="sort-pills" role="group" aria-label="How to write the rule">${modeBtn(false, 'Prefix', 'Pick how much of the call the rule covers')}${modeBtn(true, 'Free-form', 'Type the rule')}</span>
      </div>
      ${editor}
      ${reasonRow}
    </div>`;
}

function renderReviewBtn(reqId, target, subIndex = null) {
  if (!target || !target.python_script) return '';
  const st = target.review && target.review.status;
  const label = st === 'running' ? 'Reviewing...' : (st === 'done' ? 'Re-review' : 'Review');
  const disabled = st === 'running' ? 'disabled' : '';
  const subArg = subIndex === null ? 'null' : subIndex;
  return `<button class="review-btn" ${disabled} onclick="startReview('${esc(reqId)}', ${subArg})">${label}</button>`;
}

function reviewBy(review) {
  const agent = review?.agent;
  if (agent === 'gpt') return ' by agy (GPT)';
  if (agent === 'claude') return ' by agy (Claude)';
  if (agent === 'gemini') return ' by agy (Gemini)';
  if (agent === 'claude-code') return ' by Claude Code';
  if (agent === 'codex') return ' by Codex';
  if (agent === 'copilot') return ' by Copilot';
  const paid = { 'or-gpt': 'GPT', 'or-claude': 'Claude', 'or-kimi': 'Kimi' }[agent];
  if (paid) return ` by OpenRouter (${paid})`;
  return agent ? ` by ${agent}` : '';
}

function renderReviewBox(review, autoHtml = '') {
  if (!review) return '';
  const by = reviewBy(review);
  if (review.status === 'running') {
    return `<div class="review-box" title="${esc(review.agent_reason || '')}">⏳ Reviewing${esc(by)}...</div>`;
  }
  if (!review.decision) return `<div class="review-box">🔎 ${esc(review.summary || review.status)}</div>`;
  return renderVerdict(review.decision, review.deny_reason ?? (review.explanation ? '' : review.summary), 'review' + by,
    review.agent_reason ? `<div class="meta">${esc(review.agent_reason)}</div>` : '', review.explanation, autoHtml);
}

// Auto-decision: only the request currently shown in the queue is decided
// automatically, and only while the operator is away. Any mouse or keyboard
// activity over the page stops the countdown; once there has been none for
// AUTO_IDLE_MS, a countdown of AUTO_DECIDE_MS starts. When it fires and the
// next request takes its place, that one gets its own countdown, so a long
// queue is decided one request at a time. Python scripts are auto-decided
// only after a review (its verdict is applied); requests queued by an ask-deny rule
// are denied with that rule's reason; other requests, including those queued by
// an ask-allow rule, are accepted for 12h (exact call). Typing a reason cancels the shown request's
// auto-decision for good.
// The Android app (User-Agent token "yolodesk-app/<version>") defaults
// auto-decide to off: its WebView may run in the background, unseen.
// When the app exposes window.YolodeskPrefs (on-device SharedPreferences bridge),
// preferences are persisted natively; otherwise localStorage is used.
const IN_APP = /\byolodesk-app\//.test(navigator.userAgent);
const AUTO_DECIDE_STORAGE_KEY = 'yolodesk:auto-decide';
const NEW_SESSION_RUNTIME_KEY = 'yolodesk:new-session-runtime';
const NEW_SESSION_DRAFT_KEY = 'yolodesk:new-session-draft';
// Agent presets of the New session launcher: name -> {provider, runtime, model}
// (ApprovalHub.agent_presets in approvals.py). applyAgentPresets keeps them up to date.
const AGENT_PRESETS = __YOLODESK_AGENT_PRESETS__;
const DEFAULT_AGENT_PRESET = 'copilot';
const AUTO_IDLE_MS = 10000;
const AUTO_DECIDE_MS = 30000;
const autoCancelled = new Set();
const autoFired = new Set();
let autoCurrent = null;  // {key, reqId, subIndex, decision, allowAlways, verb, review, deadline|null}
let lastActivity = Date.now();

function prefGet(key) {
  try {
    if (window.YolodeskPrefs && typeof window.YolodeskPrefs.getItem === 'function') {
      return window.YolodeskPrefs.getItem(key);
    }
  } catch (e) {}
  try {
    return localStorage.getItem(key);
  } catch (e) {}
  return null;
}

function prefSet(key, value) {
  try {
    if (window.YolodeskPrefs && typeof window.YolodeskPrefs.setItem === 'function') {
      window.YolodeskPrefs.setItem(key, String(value));
      return;
    }
  } catch (e) {}
  try {
    localStorage.setItem(key, String(value));
  } catch (e) {}
}

function loadAutoDecidePref() {
  const saved = prefGet(AUTO_DECIDE_STORAGE_KEY);
  if (saved === '1') return true;
  if (saved === '0') return false;
  return !IN_APP;
}

function saveAutoDecidePref(enabled) {
  prefSet(AUTO_DECIDE_STORAGE_KEY, enabled ? '1' : '0');
}

let autoDecideEnabled = loadAutoDecidePref();
const autoDecideToggle = document.getElementById('auto-decide-toggle');
if (autoDecideToggle) {
  autoDecideToggle.checked = autoDecideEnabled;
  autoDecideToggle.addEventListener('change', () => {
    autoDecideEnabled = autoDecideToggle.checked;
    saveAutoDecidePref(autoDecideEnabled);
    if (!autoDecideEnabled) autoCurrent = null;
    noteActivity();
    queueMarkup = null;
    render();
  });
}

function noteActivity() {
  lastActivity = Date.now();
  if (autoCurrent && autoCurrent.deadline !== null) {
    autoCurrent.deadline = null;
    updateAutoCounts();
  }
}
for (const ev of ['mousemove', 'mousedown', 'wheel', 'keydown', 'touchstart']) {
  document.addEventListener(ev, noteActivity, { capture: true, passive: true });
}

// Keyboard shortcut: Shift+A (outside text fields) presses Accept on the
// shown request, i.e. 12h for plain requests, once for Python scripts.
document.addEventListener('keydown', e => {
  if (e.code !== 'KeyA' || !e.shiftKey || e.ctrlKey || e.metaKey || e.altKey || e.repeat) return;
  if (document.querySelector('dialog[open]')) return; // the request is behind it
  if (e.target.closest && e.target.closest('input, textarea, select, [contenteditable]')) return;
  const accept = document.querySelector('#queue-content button.approve');
  if (!accept) return;
  e.preventDefault();
  accept.click();
});

function autoAction(req, target, subIndex) {
  if (!autoDecideEnabled || req.status !== 'pending') return null;
  const base = req.id + '#' + (subIndex === null ? '' : subIndex);
  // An ask-deny rule wants a person's consent: without one, the call is denied. So is a call
  // whose rule is gone; only an ask-allow rule leaves it to the defaults below.
  if (target.ask_rule_id && askRule(target)?.action !== 'ask-allow') {
    return { key: base + '@ask', reqId: req.id, subIndex, review: null,
             decision: 'denied', allowAlways: null, verb: 'Auto-deny' };
  }
  if (target.python_script != null) {
    const r = target.review;
    if (!(r && r.status === 'done' && r.decision)) return null;
    const approved = r.decision === 'approved';
    return { key: base + '@' + r.finished_at, reqId: req.id, subIndex, review: r,
             decision: approved ? 'approved' : 'denied', allowAlways: null,
             verb: approved ? 'Auto-accept' : 'Auto-deny' };
  }
  return { key: base, reqId: req.id, subIndex, review: null, once: Boolean(target.one_time),
           decision: 'approved', allowAlways: 'exact', verb: 'Auto-accept' };
}

function renderAutoDecide(action) {
  if (!action) return '';
  if (autoCancelled.has(action.key)) return '<span class="auto-decide u-dim">Auto-decision cancelled</span>';
  return `<span class="auto-decide ${action.decision === 'approved' ? 'status-approved' : 'status-denied'}">` +
    `<span class="auto-count"></span></span>`;
}

// Called by render() with the card now shown; keeps the running countdown
// while the same card stays shown. A newly shown card starts without one;
// autoDecideTick() starts it once the operator has been idle long enough.
function syncAutoCurrent(card) {
  const a = card && card.auto;
  if (!a || autoCancelled.has(a.key) || autoFired.has(a.key)) {
    autoCurrent = null;
    return;
  }
  const deadline = autoCurrent && autoCurrent.key === a.key ? autoCurrent.deadline : null;
  autoCurrent = { ...a, deadline };
}

function cancelAutoDecide(key) {
  autoCancelled.add(key);
  if (autoCurrent && autoCurrent.key === key) autoCurrent = null;
  queueMarkup = null;  // force the queue to re-render without the countdown
  render();
}

// Typing in the shown card's reason box cancels its auto-decision.
function cancelAutoDecideForInput(inputId) {
  if (autoCurrent && reasonInputId(autoCurrent.reqId, autoCurrent.subIndex) === inputId) {
    cancelAutoDecide(autoCurrent.key);
  }
}

// Tab title: pending count with the running auto-action countdown, then the
// host name, e.g. "3 requests (12s) · myhost"; just "myhost" when idle.
const APP_TITLE = document.title || 'yolodesk';
let titlePending = 0;
function updateTitle(now = Date.now()) {
  let title = APP_TITLE;
  if (titlePending) {
    let lead = `${titlePending} ${titlePending === 1 ? 'request' : 'requests'}`;
    if (autoCurrent && autoCurrent.deadline !== null) {
      lead += ` (${Math.max(0, Math.ceil((autoCurrent.deadline - now) / 1000))}s)`;
    }
    title = `${lead} · ${title}`;
  }
  if (document.title !== title) document.title = title;
}

function updateAutoCounts(now = Date.now()) {
  updateTitle(now);
  for (const el of document.querySelectorAll('.auto-count')) {
    if (!autoCurrent || autoCurrent.deadline === null) { el.textContent = ''; continue; }
    const left = Math.max(0, Math.ceil((autoCurrent.deadline - now) / 1000));
    el.textContent = `${autoCurrent.verb} in ${left}s`;
  }
}

async function autoDecideTick() {
  if (!autoDecideEnabled) return;
  const now = Date.now();
  const a = autoCurrent;
  if (a && a.deadline === null && now - lastActivity >= AUTO_IDLE_MS) a.deadline = now + AUTO_DECIDE_MS;
  updateAutoCounts(now);
  if (!a || a.deadline === null || now < a.deadline || autoFired.has(a.key)) return;
  autoFired.add(a.key);
  autoCurrent = null;
  const inputId = reasonInputId(a.reqId, a.subIndex);
  const input = document.getElementById(inputId);
  const typed = input ? input.value : (reasonDrafts.get(inputId) || '');
  const by = reviewBy(a.review);
  let reason;
  // An empty reason lets the server use the ask rule's.
  if (!a.review && a.decision === 'denied') reason = typed;
  else if (!a.review) reason = `Auto-accepted ${a.once ? 'once' : 'for 12h'} after ${AUTO_DECIDE_MS / 1000}s`;
  else if (a.decision === 'approved') reason = `Auto-accepted after review${by}`;
  else reason = typed || a.review.deny_reason || a.review.summary || `Auto-denied after review${by}`;
  try {
    await fetch('/api/ui/requests/' + encodeURIComponent(a.reqId) + '/decision', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ decision: a.decision, reason, allow_always: a.allowAlways, prefix: '', sub_index: a.subIndex, lazy: true, scope: decisionScope(a.reqId, a.subIndex) }),
    });
  } catch (e) {}
  await fetchState();
}
setInterval(autoDecideTick, 500);

// Scripts from `yscript review` and ordinary commands are accepted for 12h; other
// long Python scripts, and calls whose code may change later, once.
function acceptedOnce(target) {
  return target.tool !== 'yscript' && Boolean(target.python_script != null || target.one_time);
}

function renderApproveActions(req, target, subIndex = null) {
  const id = esc(req.id);
  const subArg = subIndex === null ? 'null' : subIndex;
  const submitted = target.tool === 'yscript';
  const once = acceptedOnce(target);
  const where = submitted || once ? '' : { project: ' in project', session: ' in session' }[ruleScope(req, subIndex)] || '';
  const allowAlways = target.python_script != null ? 'null' : "'exact'";
  const title = submitted ? 'Let agents run this script without arguments for 12h, or until Yolodesk restarts'
    : once ? 'Accept this call once' : `Accept exact call for 12h${where}`;
  return `<button class="approve" onclick="decide('${id}','approved',${allowAlways},'',${subArg},null,this)" title="${title}">Accept${where}${once ? '' : ' (12h)'}</button>`;
}

function askRule(target) {
  return (target.ask_rule_id && state.rules.find(r => r.id === target.ask_rule_id)) || null;
}

// When the reviewer suggests denial, pre-fill only the actionable deny reason;
// otherwise the reason of the ask rule that queued the call.
function suggestedReason(target) {
  const r = target && target.review;
  if (r && r.status === 'done' && r.decision === 'denied') return r.deny_reason ?? r.summary ?? '';
  return (target && (target.ask_reason || askRule(target)?.reason)) || '';
}

async function startReview(id, subIndex = null) {
  await fetch('/api/ui/requests/' + encodeURIComponent(id) + '/review', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(subIndex === null ? {} : { sub_index: subIndex }),
  });
}

// Why a call was queued although a broader rule may allow it.
function renderAskRule(target) {
  if (target.ask_reason) return `<div class="ask-rule">${actionBadge('ask-deny')} Asking because of the working directory. ${esc(target.ask_reason)}</div>`;
  const rule = askRule(target);
  if (!rule) return '';
  return `<div class="ask-rule">${actionBadge(rule.action)} Asking because of rule <a href="#rule-${esc(rule.id)}" class="rule-jump-link" onclick="jumpToRule('${esc(rule.id)}');return false;" title="Jump to rule">${esc(ruleDisplayLabel(rule))}</a></div>`;
}

// One entry per decision the user has to make: {key, inputId, html}.
function renderQueue() {
  const cards = [];
  for (const req of state.pending) {
    const liveSession = sessionForRequest(req);
    const sessionLink = renderRequestSession(liveSession);
    const projectPill = renderProjectPill(requestProjectName(req));
    const stalePill = req.status && req.status !== 'pending'
      ? ` <span class="pill status-${esc(req.status)}">${esc(req.status)}</span>`
      : '';
    const subs = (req.subcommands || []).filter(sc => sc.status === 'pending');
    if (subs.length) {
      for (const sc of subs) {
        const tokenBar = sc.python_script != null ? '' : renderTokenBar(req.id, sc.command_tokens || [], sc.command_prefixes || [], sc.rule_text, sc.index);
        const scopeBar = tokenBar || !acceptedOnce(sc) ? renderScopeBar(req, sc.index) : '';
        const approveAction = renderApproveActions(req, sc, sc.index);
        const auto = autoAction(req, sc, sc.index);
        cards.push({ key: req.id + '#' + sc.index, inputId: reasonInputId(req.id, sc.index), ruleReasonId: ruleReasonInputId(req.id, sc.index), ruleTextId: ruleTextId(req.id, sc.index), barKey: tokenBarKey(req.id, sc.index), auto, html: `
          <div class="card queue-request">
            <div class="card-head">
              <div>${projectPill}${sessionLink} ${toolLabel(req, sc)} <span class="pill">step ${sc.index + 1}/${req.subcommands.length}</span>${stalePill}</div>
              <div class="meta">${renderAutoDecide(auto)}<span class="req-time" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span></div>
            </div>
            <div class="queue-request-details" tabindex="0" role="region" aria-label="Request details">
              ${renderAskRule(sc)}
              ${renderCallBody(req, sc, 'q-' + req.id + '-' + sc.index)}
              <details class="full-cmd-box" ${openScripts.has('full-' + req.id) ? 'open' : ''} ontoggle="if (this.open) openScripts.add('full-${esc(req.id)}'); else openScripts.delete('full-${esc(req.id)}')"><summary>Full command</summary><pre>${markParents(esc(formatArgs(req)))}</pre></details>
              ${renderReviewBox(sc.review)}
              ${scopeBar}
              ${tokenBar}
            </div>
            <div class="actions">
              ${approveAction}
              ${renderReviewBtn(req.id, sc, sc.index)}
              <input class="reason" id="${esc(reasonInputId(req.id, sc.index))}" data-suggested="${esc(suggestedReason(sc))}" placeholder="Optional deny reason…" />
              <button class="deny" onclick="decide('${esc(req.id)}','denied',null,'',${sc.index},null,this)">Deny</button>
              <span class="req-time-foot" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span>
            </div>
          </div>` });
      }
      continue;
    }
    const tokenBarLabel = req.path_mode ? `Approve (${req.path_mode}):` : 'Approve:';
    const tokenBar = req.python_script != null ? '' : renderTokenBar(req.id, req.command_tokens || [], req.command_prefixes || [], req.rule_text, null, tokenBarLabel);
    const approveAction = renderApproveActions(req, req);
    const domainBtn = (req.domains || []).map(dom =>
      `<button class="always" onclick="decide('${esc(req.id)}','approved','domain','${esc(dom)}')">Allow domain: ${esc(dom)}</button>`
    ).join('');
    const allowToolBtn = (tokenBar || domainBtn || req.python_script != null)
      ? ''
      : `<button class="always" onclick="decide('${esc(req.id)}','approved','tool')" title="Allow always: ${esc(req.tool)}">Allow</button>`;
    // Decisions on submitted scripts create no rule.
    const scopeBar = req.tool !== 'yscript' && (tokenBar || domainBtn || allowToolBtn || !acceptedOnce(req))
      ? renderScopeBar(req) : '';
    const auto = autoAction(req, req, null);
    cards.push({ key: req.id, inputId: reasonInputId(req.id), ruleReasonId: ruleReasonInputId(req.id), ruleTextId: ruleTextId(req.id), barKey: tokenBarKey(req.id), auto, html: `
      <div class="card queue-request">
        <div class="card-head">
          <div>${projectPill}${sessionLink} ${toolLabel(req)}${stalePill}</div>
          <div class="meta">${renderAutoDecide(auto)}<span class="req-time" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span></div>
        </div>
        <div class="queue-request-details" tabindex="0" role="region" aria-label="Request details">
          ${renderAskRule(req)}
          ${renderCallBody(req, req, 'q-' + req.id)}
          ${renderReviewBox(req.review)}
          ${scopeBar}
          ${tokenBar}
        </div>
        <div class="actions">
          ${approveAction}
          ${domainBtn}
          ${renderReviewBtn(req.id, req)}
          ${allowToolBtn}
          <input class="reason" id="reason-${esc(req.id)}" data-suggested="${esc(suggestedReason(req))}" placeholder="Optional deny reason…" />
          <button class="deny" onclick="decide('${esc(req.id)}','denied',null,'',null,null,this)">Deny</button>
          <span class="req-time-foot" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span>
        </div>
      </div>` });
  }
  return cards;
}

// The queue shows one card at a time. queueKey follows the shown card while
// the list changes; when it disappears (decided), the card that took its
// place is shown, clamped to the end of the list.
let queueKey = null;
let queueIndex = 0;

function currentQueueIndex(cards) {
  const found = cards.findIndex(c => c.key === queueKey);
  queueIndex = found >= 0 ? found : Math.min(queueIndex, Math.max(cards.length - 1, 0));
  queueKey = cards.length ? cards[queueIndex].key : null;
  return queueIndex;
}

function queueStep(delta) {
  if (queueDeciding) return;
  const cards = renderQueue();
  if (!cards.length) return;
  const idx = Math.min(Math.max(currentQueueIndex(cards) + delta, 0), cards.length - 1);
  queueIndex = idx;
  queueKey = cards[idx].key;
  render();
}

function exactRuleSummary(r) {
  const args = r.arguments || {};
  return args.command || args.CommandLine || extractPathArg(args) || args.url || args.Url || args.query || `${r.tool} ${JSON.stringify(args)}`;
}

function formatCommandRule(r) {
  if (r.kind === 'tool') return '*';
  if (r.kind === 'command_prefix' || r.kind === 'path_prefix' || r.kind === 'domain') return (r.prefix || '').trim();
  return exactRuleSummary(r);
}

function ruleDisplayLabel(r) {
  if (!r) return '';
  if (r.kind === 'tool') return r.tool;
  return formatCommandRule(r) || r.tool || r.id;
}

const ICON_PENCIL = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m15 5 4 4M4 20l4-1L20 7a2.8 2.8 0 0 0-4-4L4 15z"/></svg>';
const ICON_COPY = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4V4h11v1"/></svg>';
const ICON_TRASH = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 14h10l1-14M10 11v6m4-6v6"/></svg>';
const ICON_CHECK = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>';
const ICON_PAPERCLIP = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m21 11.5-8.8 8.8a5.5 5.5 0 0 1-7.8-7.8l8.8-8.8a3.7 3.7 0 0 1 5.2 5.2l-8.8 8.8a1.8 1.8 0 0 1-2.6-2.6l8.1-8.1"/></svg>';
const ICON_GRID = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>';
const ICON_MORE = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="5" r="1.5" fill="currentColor"/><circle cx="12" cy="12" r="1.5" fill="currentColor"/><circle cx="12" cy="19" r="1.5" fill="currentColor"/></svg>';

function actionBadge(action) {
  if (action === 'deny') {
    return `<span class="action-icon" title="deny" style="display:inline-flex;align-items:center;justify-content:center;font-size:13px">⛔</span>`;
  }
  if (action === 'ask-deny' || action === 'ask-allow') {
    const [title, color] = action === 'ask-deny' ? ['ask, deny by default', '#d29922'] : ['ask, allow by default', '#3fb950'];
    return `<span class="action-icon" title="${title}" style="display:inline-flex;align-items:center;justify-content:center"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="${color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 6a3 3 0 1 1 4.2 2.7C8.3 9.1 8 9.6 8 10.5M8 13.5v.01"/></svg></span>`;
  }
  return `<span class="action-icon" title="allow" style="display:inline-flex;align-items:center;justify-content:center"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="#3fb950" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M3 8.5l3.5 3.5L13 4.5"/></svg></span>`;
}

function bundledBadge() {
  return '<span class="rule-bundled" title="Shipped with Yolodesk and changed only by updates. Copy and edit it to add your own rule.">bundled</span>';
}

function hitsLink(r) {
  const total = Number(r.hits || 0);
  const recent = Number(r.hits_3d || 0);
  const tip = `Hits: ${recent} in last 3 days / ${total} total · Show history for this rule`;
  return `<a href="#history" class="pill hits-pill hits-link" onclick="openRuleHistory('${esc(r.id)}');return false;" title="${esc(tip)}">${recent}/${total}</a>`;
}

function pathModeOf(r) {
  if (r.mode === 'ro' || r.mode === 'rw') return r.mode;
  const rwTools = new Set(['edit', 'write', 'edit_file', 'write_file', 'write_to_file', 'replace_file_content', 'multi_replace_file_content', 'Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'apply_patch']);
  return rwTools.has(r.tool) ? 'rw' : 'ro';
}

// Names the project or session a rule is limited to; most rules apply everywhere and show nothing.
function ruleScopeBadge(r) {
  if (r.session) return `<span class="pill rule-scope" title="Only in session ${esc(r.session)}. Removed with the session, or after 3 days without a match.">session: ${esc(ruleSessionName(r))}</span>`;
  return renderProjectPill(r.project, 'rule-scope');
}

function ruleSessionName(r) {
  return sessionReport?.sessions?.find(s => s.session_id === r.session)?.name || r.session.slice(0, 8);
}

function renderRuleScopeSelect(r) {
  const names = new Map([r.project, ...(state.projects || []).map(p => p.name)].filter(Boolean)
    .map(name => [normalizeProjectKey(name), name]));
  if (r.project) names.set(normalizeProjectKey(r.project), r.project);
  const options = [
    ['', 'Everywhere'],
    ...[...names.values()].sort((a, b) => a.localeCompare(b)).map(name => ['project:' + name, 'Project ' + name]),
    ...(r.session ? [['session:' + r.session, 'Session ' + ruleSessionName(r)]] : []),
  ];
  const current = r.session ? 'session:' + r.session : r.project ? 'project:' + r.project : '';
  return `<label class="scope-bar">Applies to <select class="action-sel" id="edit-scope-${esc(r.id)}">` + options.map(([value, label]) =>
    `<option value="${esc(value)}" ${value === current ? 'selected' : ''}>${esc(label)}</option>`).join('') + `</select></label>`;
}

function renderRuleCard(r, editable = false) {
  if (editable && editingRuleId === r.id) {
    const curVal = (r.kind === 'command_prefix' || r.kind === 'path_prefix' || r.kind === 'domain')
      ? (r.prefix || '')
      : r.kind === 'exact'
        ? ((r.arguments && (r.arguments.command || r.arguments.CommandLine)) || '')
        : '*';
    const disabled = r.kind === 'tool' ? 'disabled' : '';
    const curMode = pathModeOf(r);
    const modeSel = r.kind === 'path_prefix'
      ? `<select class="action-sel" id="edit-mode-${esc(r.id)}"><option value="ro" ${curMode === 'ro' ? 'selected' : ''}>ro</option><option value="rw" ${curMode === 'rw' ? 'selected' : ''}>rw</option></select>`
      : '';
    return `
      <div class="card">
        <div class="actions" style="margin-top:0">
          <select class="action-sel" id="edit-action-${esc(r.id)}" onchange="document.getElementById('edit-reason-${esc(r.id)}').hidden = this.value === 'allow'">
            <option value="allow" ${r.action === 'allow' ? 'selected' : ''}>allow</option>
            <option value="ask-deny" ${r.action === 'ask-deny' ? 'selected' : ''}>ask, deny by default</option>
            <option value="ask-allow" ${r.action === 'ask-allow' ? 'selected' : ''}>ask, allow by default</option>
            <option value="deny" ${r.action === 'deny' ? 'selected' : ''}>deny</option>
          </select>
          ${modeSel}
          <input class="reason" id="edit-val-${esc(r.id)}" value="${esc(curVal)}" ${disabled} onkeydown="if(event.key==='Enter')saveEditRule('${esc(r.id)}','${esc(r.kind)}')" />
          <button class="approve" onclick="saveEditRule('${esc(r.id)}','${esc(r.kind)}')">${r.bundled ? 'Save copy' : 'Save'}</button>
          <button class="ghost" onclick="cancelEditRule()">Cancel</button>
        </div>
        ${renderRuleScopeSelect(r)}
        <div class="rule-reason-row">
          <input class="reason" id="edit-reason-${esc(r.id)}" value="${esc(r.reason || '')}" placeholder="Deny reason, told to the agent..." ${r.action === 'allow' ? 'hidden' : ''} onkeydown="if(event.key==='Enter')saveEditRule('${esc(r.id)}','${esc(r.kind)}')" />
        </div>
      </div>`;
  }
  const desc = editable
    ? formatCommandRule(r)
    : (r.kind === 'tool' ? r.tool : `${r.tool} ${JSON.stringify(r.arguments || {})}`);
  const editBtn = editable
    ? `<button class="ghost icon-btn" onclick="startEditRule('${esc(r.id)}')" ${r.bundled
      ? `title="Copy and edit" aria-label="Copy and edit">${ICON_COPY}` : `title="Edit" aria-label="Edit">${ICON_PENCIL}`}</button>`
    : '';
  const modeBadge = r.kind === 'path_prefix'
    ? `<span class="pill mode-${esc(pathModeOf(r))}">${esc(pathModeOf(r))}</span> `
    : '';
  const hitsBadge = hitsLink(r);
  const hl = highlightedRuleId === r.id ? ' rule-highlight' : '';
  const added = fmtRuleAdded(r.created_at);
  const titleAttr = added ? ` title="${esc(added)}"` : '';
  return `
    <div class="card rule-card rule-row${hl}" id="rule-${esc(r.id)}"${titleAttr}>
      <div class="card-head">
        <div class="btn-group">${ruleScopeBadge(r)}${r.bundled ? bundledBadge() + hitsBadge + editBtn : `${ruleAddedBadge(r)}${hitsBadge}${editBtn}<button class="del-btn icon-btn" onclick="deleteRule('${esc(r.id)}')" title="Delete" aria-label="Delete">${ICON_TRASH}</button>`}</div>
        <div>${actionBadge(r.action)} ${modeBadge}<code class="rule-code">${esc(desc)}</code></div>
      </div>
      ${r.action !== 'allow' && r.reason ? `<div class="rule-reason-text">${esc(r.reason)}</div>` : ''}
    </div>`;
}

function formatTtlLeft(iso) {
  if (!iso) return '';
  const ms = Date.parse(iso) - Date.now();
  if (ms <= 0) return 'expired';
  const mins = Math.ceil(ms / 60000);
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return h ? `${h}h ${m}m` : `${m}m`;
}

function fmtDateTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return String(iso);
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${fmtTime24(d, true)}`;
}

function fmtHumanTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return String(iso);
  const time = fmtTime24(d);
  const now = new Date();
  if (d.toDateString() === now.toDateString()) return time;
  const opts = d.getFullYear() === now.getFullYear()
    ? { month: 'short', day: 'numeric' }
    : { year: 'numeric', month: 'short', day: 'numeric' };
  return `${d.toLocaleDateString([], opts)}, ${time}`;
}

function fmtRuleAdded(iso) {
  const exact = fmtDateTime(iso);
  return exact ? `Added ${exact}` : '';
}

function ruleAddedBadge(r) {
  const when = fmtHumanTime(r.created_at);
  return when ? `<span class="rule-added">${esc(when)}</span>` : '';
}

const RULE_SORT_STORAGE_KEY = 'yolodesk:rule-sort-mode';
const RULE_SORT_MODES = [
  ['alpha', 'A–Z', 'Sort alphabetically'],
  ['hits3d', 'Hits 3d', 'Sort by matches in the last 3 days'],
  ['hits', 'Hits', 'Sort by total match count (most matched first)'],
  ['newest', 'Newest', 'Sort by date added (newest first)'],
];

function loadRuleSortMode() {
  const saved = prefGet(RULE_SORT_STORAGE_KEY);
  if (RULE_SORT_MODES.some(([m]) => m === saved)) return saved;
  return 'alpha';
}

let ruleSortMode = loadRuleSortMode();

function setRuleSort(mode) {
  ruleSortMode = mode;
  prefSet(RULE_SORT_STORAGE_KEY, mode);
  render();
}

function renderRuleSortBar() {
  return `<span class="sort-pills" role="group" aria-label="Sort rules">` +
    RULE_SORT_MODES.map(([mode, label, tip]) =>
      `<button type="button" class="sort-btn${ruleSortMode === mode ? ' active' : ''}" onclick="setRuleSort('${mode}')" title="${esc(tip)}">${esc(label)}</button>`
    ).join('') + `</span>`;
}

function sortRules(list, labelFn) {
  return [...list].sort((a, b) => {
    if (ruleSortMode === 'hits' || ruleSortMode === 'hits3d') {
      const total = Number(b.hits || 0) - Number(a.hits || 0);
      const recent = Number(b.hits_3d || 0) - Number(a.hits_3d || 0);
      const diff = ruleSortMode === 'hits' ? (total || recent) : (recent || total);
      if (diff) return diff;
    } else if (ruleSortMode === 'newest') {
      const tb = Date.parse(b.created_at || '') || 0;
      const ta = Date.parse(a.created_at || '') || 0;
      if (tb !== ta) return tb - ta;
    }
    return labelFn(a).localeCompare(labelFn(b));
  });
}

function ttlRuleDesc(r) {
  return exactRuleSummary(r);
}

function jumpToRuleSection(id) {
  const el = document.getElementById(id);
  if (!el) return;
  const header = document.querySelector('header');
  const nav = document.querySelector('.rules-nav');
  el.style.scrollMarginTop = `${(header?.offsetHeight || 0) + (nav?.offsetHeight || 0) + 8}px`;
  el.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

// Keeps --header-h in step with the sticky header, which grows when it wraps on narrow screens.
function trackHeaderHeight() {
  const header = document.querySelector('header');
  if (!header) return;
  const update = () => document.documentElement.style.setProperty('--header-h', `${header.offsetHeight}px`);
  update();
  if (window.ResizeObserver) new ResizeObserver(update).observe(header);
  else window.addEventListener('resize', update);
}
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', trackHeaderHeight);
else trackHeaderHeight();

// lead goes in a row of its own, above the section links.
function renderRulesNav(sections, extra = '', ariaLabel = 'Rule sections', lead = '') {
  if (sections.length < 2 && !extra && !lead) return '';
  return `<nav class="rules-nav" aria-label="${esc(ariaLabel)}">` + (lead && `<div class="rules-nav-row">${lead}</div>`) +
    sections.map(([id, label]) =>
      `<button type="button" class="rules-nav-link" onclick="jumpToRuleSection('${id}')">${esc(label)}</button>`
    ).join('') + extra + `</nav>`;
}

async function revokeScript(id) {
  await fetch('/api/ui/scripts/' + encodeURIComponent(id), { method: 'DELETE' });
  await fetchState();
}

// The open export dialog: the rule groups shown when it was opened, as [label, rules].
let rulesExport = [];

// Every Yolodesk has the bundled rules already.
function exportableRules() {
  return filteredRules().filter(r => !r.bundled);
}

function renderRulesExportButton() {
  if (!exportableRules().length) return '';
  return `<button type="button" class="rules-nav-link" style="margin-left:auto" onclick="openRulesExport()" title="Choose rules to copy as JSONL">Export rules</button>`;
}

// Offers the rules the scope filter shows, 12h ones included, except bundled ones.
// Accepted scripts are not rules and stay out.
function openRulesExport() {
  const groups = groupRules(exportableRules());
  rulesExport = [['Tools', groups.tools], ['Paths', groups.paths], ['Domains', groups.domains],
    ['Commands', groups.commands], ['12h TTL', groups.ttl]].filter(([, rules]) => rules.length);
  const scope = ruleScopeFilter && document.querySelector('.rule-scope-filter')?.selectedOptions[0]?.textContent;
  const dialog = document.getElementById('rules-export-dialog');
  dialog.innerHTML = `
    <h2 id="rules-export-title">Export rules</h2>
    ${scope ? `<p class="meta">Filtered by: ${esc(scope)}</p>` : ''}
    <div class="rules-export-groups">${rulesExport.map(([label, rules]) => `
      <label><input type="checkbox" checked onchange="updateRulesExport()"><span>${esc(label)}</span><span class="meta">${rules.length}</span></label>`).join('')}
    </div>
    <div class="vm-actions">
      <button type="button" class="approve" onclick="copyRulesExport()"></button>
      <button type="button" class="ghost" onclick="this.closest('dialog').close()">Close</button>
    </div>`;
  updateRulesExport();
  dialog.showModal();
}

function selectedExportRules() {
  const boxes = document.querySelectorAll('#rules-export-dialog input');
  return rulesExport.flatMap(([, rules], i) => boxes[i].checked ? rules : []);
}

function updateRulesExport() {
  const count = selectedExportRules().length;
  const button = document.querySelector('#rules-export-dialog .approve');
  button.textContent = `Copy ${countOf(count, 'rule')}`;
  button.disabled = !count;
}

async function copyRulesExport() {
  // JSONL, one rule per line. Hit timestamps are of no use elsewhere.
  await writeClipboard(selectedExportRules().map(({ recent_hits, ...rule }) => JSON.stringify(rule) + '\n').join(''));
  const button = document.querySelector('#rules-export-dialog .approve');
  button.textContent = 'Copied';
  button.disabled = true;
  setTimeout(updateRulesExport, 1200);
}

function renderAcceptedScripts(scripts) {
  return `<section id="rules-scripts"><h2 class="panel-title"><span>Accepted scripts (12h or until restart)</span></h2>` + scripts.map(s => {
    const key = 'script-' + s.id;
    return `
      <div class="card rule-card rule-row${highlightedRuleId === key ? ' rule-highlight' : ''}" id="rule-${esc(key)}">
        <div class="card-head">
          <div class="btn-group">${ruleAddedBadge(s)}<span class="pill hits-pill" title="Times fetched to run">${Number(s.runs || 0)}</span><button class="del-btn icon-btn" onclick="revokeScript('${esc(s.id)}')" title="Revoke" aria-label="Revoke">${ICON_TRASH}</button></div>
          <div class="ttl-row"><span class="pill">${esc(formatTtlLeft(s.expires_at))}</span> <code class="rule-code">${esc(s.name)} · ${esc(s.id)}</code></div>
        </div>
        <details class="full-cmd-box" ${openScripts.has(key) ? 'open' : ''} ontoggle="if (this.open) openScripts.add('${esc(key)}'); else openScripts.delete('${esc(key)}')"><summary>Script</summary>${renderPythonScript(s.code)}</details>
      </div>`;
  }).join('') + `</section>`;
}

// Rules tab filter: '' (all rules), 'all' (rules for everywhere), 'session', or 'project:<key>'.
let ruleScopeFilter = '';

function ruleScopeKey(r) {
  return r.session ? 'session' : r.project ? 'project:' + normalizeProjectKey(r.project) : 'all';
}

function setRuleScopeFilter(value) {
  ruleScopeFilter = value;
  render();
}

function renderRuleScopeFilter() {
  const projects = new Map(state.rules.filter(r => r.project && !r.session).map(r => [ruleScopeKey(r), r.project]));
  const sessions = state.rules.some(r => r.session);
  const options = [['', 'All rules'], ['all', 'Everywhere'],
    ...[...projects].sort((a, b) => a[1].localeCompare(b[1])), ...(sessions ? [['session', 'Sessions']] : [])];
  if (!options.some(([value]) => value === ruleScopeFilter)) ruleScopeFilter = '';
  if (options.length === 2) {
    ruleScopeFilter = '';
    return '';
  }
  return `<select class="action-sel rule-scope-filter" aria-label="Show rules that apply to" onchange="setRuleScopeFilter(this.value)">` + options.map(([value, label]) =>
    `<option value="${esc(value)}" ${value === ruleScopeFilter ? 'selected' : ''}>${esc(label)}</option>`).join('') + `</select>`;
}

const SHOW_BUNDLED_RULES_KEY = 'yolodesk:show-bundled-rules';
let showBundledRules = prefGet(SHOW_BUNDLED_RULES_KEY) !== '0';

function setShowBundledRules(show) {
  showBundledRules = show;
  prefSet(SHOW_BUNDLED_RULES_KEY, show ? '1' : '0');
  render();
}

function renderBundledRulesToggle() {
  if (!state.rules.some(r => r.bundled)) return '';
  return `<label class="auto-toggle" title="Show the rules shipped with Yolodesk"><input type="checkbox" id="show-bundled-rules" onchange="setShowBundledRules(this.checked)" ${showBundledRules ? 'checked' : ''}>Bundled</label>`;
}

function filteredRules() {
  return state.rules.filter(r => (showBundledRules || !r.bundled) && (!ruleScopeFilter || ruleScopeKey(r) === ruleScopeFilter));
}

// The sections of the Rules tab.
function groupRules(rules) {
  const ttlRules = sortRules(
    rules.filter(r => r.expires_at || r.kind === 'exact'),
    ttlRuleDesc,
  );
  const permRules = rules.filter(r => !(r.expires_at || r.kind === 'exact'));

  const isPathRule = r => r.kind === 'path_prefix';
  const isDomainRule = r => r.kind === 'domain';
  const isCommandRule = r => r.tool === 'run' || r.tool === 'run_command' || r.tool === 'Bash' || r.kind === 'command_prefix';
  const pathRules = sortRules(permRules.filter(isPathRule), formatCommandRule);
  const domainRules = sortRules(permRules.filter(isDomainRule), formatCommandRule);
  const cmdRules = sortRules(
    permRules.filter(r => !isPathRule(r) && !isDomainRule(r) && isCommandRule(r)),
    formatCommandRule,
  );
  const toolPills = sortRules(
    permRules.filter(r => !isPathRule(r) && !isDomainRule(r) && !isCommandRule(r)),
    r => r.tool || '',
  );
  return { tools: toolPills, paths: pathRules, domains: domainRules, commands: cmdRules, ttl: ttlRules };
}

function renderRules() {
  const scopeFilter = renderRuleScopeFilter();
  const rules = filteredRules();
  const scripts = ruleScopeFilter && ruleScopeFilter !== 'all' ? [] : [...(state.scripts || [])].sort((a, b) => b.created_at.localeCompare(a.created_at));
  if (!state.rules.length && !scripts.length) {
    return '<div class="empty">No saved rules yet. Approve a prefix, domain, or tool on any request to create one.</div>';
  }
  const { tools: toolPills, paths: pathRules, domains: domainRules, commands: cmdRules, ttl: ttlRules } = groupRules(rules);

  let html = '';
  const sortBar = renderRuleSortBar();
  if (toolPills.length) {
    html += `<section id="rules-tools"><h2 class="panel-title"><span>Tools</span>${sortBar}</h2><div class="chip-row">` + toolPills.map(r => {
      const added = fmtRuleAdded(r.created_at);
      const titleAttr = added ? ` title="${esc(added)}"` : '';
      return `
      <span class="rule-chip${highlightedRuleId === r.id ? ' rule-highlight' : ''}" id="rule-${esc(r.id)}" style="flex-grow:${(r.tool || '').length + 18}"${titleAttr}>
        ${actionBadge(r.action)}
        <code class="rule-code">${esc(r.tool)}</code>
        ${ruleScopeBadge(r)}
        ${r.bundled ? bundledBadge() + hitsLink(r) : `${hitsLink(r)}
        <button class="del-btn icon-btn" onclick="deleteRule('${esc(r.id)}')" title="Delete" aria-label="Delete">${ICON_TRASH}</button>`}
      </span>`;
    }).join('') + `</div></section>`;
  }
  if (pathRules.length) {
    html += `<section id="rules-paths"><h2 class="panel-title"><span>Paths</span>${sortBar}</h2>` + pathRules.map(r => renderRuleCard(r, true)).join('') + `</section>`;
  }
  if (domainRules.length) {
    html += `<section id="rules-domains"><h2 class="panel-title"><span>Domains</span>${sortBar}</h2>` + domainRules.map(r => renderRuleCard(r, true)).join('') + `</section>`;
  }
  if (cmdRules.length) {
    html += `<section id="rules-commands"><h2 class="panel-title"><span>Commands</span>${sortBar}</h2>` + cmdRules.map(r => renderRuleCard(r, true)).join('') + `</section>`;
  }
  if (ttlRules.length) {
    html += `<section id="rules-ttl"><h2 class="panel-title"><span>Approved (12h TTL)</span>${sortBar}</h2>` + ttlRules.map(r => {
      const desc = ttlRuleDesc(r);
      const ttl = formatTtlLeft(r.expires_at);
      const added = fmtRuleAdded(r.created_at);
      const cardTitle = added ? ` title="${esc(added)}"` : '';
      const codeTitle = added ? `${desc}\n\n${added}` : desc;
      return `
        <div class="card rule-card rule-row${highlightedRuleId === r.id ? ' rule-highlight' : ''}" id="rule-${esc(r.id)}"${cardTitle}>
          <div class="card-head">
            <div class="btn-group">${ruleScopeBadge(r)}${ruleAddedBadge(r)}${hitsLink(r)}<button class="del-btn icon-btn" onclick="deleteRule('${esc(r.id)}')" title="Delete" aria-label="Delete">${ICON_TRASH}</button></div>
            <div class="ttl-row"><span class="pill">${esc(ttl)}</span> <code class="rule-code" title="${esc(codeTitle)}">${esc(desc)}</code></div>
          </div>
        </div>`;
    }).join('') + `</section>`;
  }
  if (scripts.length) html += renderAcceptedScripts(scripts);
  if (!html) html = '<div class="empty">No rules match the filters.</div>';
  const nav = renderRulesNav([
    ['rules-tools', 'Tools', toolPills.length],
    ['rules-paths', 'Paths', pathRules.length],
    ['rules-domains', 'Domains', domainRules.length],
    ['rules-commands', 'Commands', cmdRules.length],
    ['rules-ttl', '12h TTL', ttlRules.length],
    ['rules-scripts', 'Scripts', scripts.length],
  ].filter(([, , n]) => n), undefined, undefined, scopeFilter + renderBundledRulesToggle() + renderRulesExportButton());
  return nav + html;
}

let sessionReport;
let latestSessionReportAt = 0;
// Panes just sent a prompt, shown as working until agent reports catch up:
// `${runtime}/${pane}` -> { sessionId, at, reports }.
const sessionPromptActivity = new Map();
const PROMPT_ACTIVITY_TTL = 2 * 60 * 1000;
let selectedSession;
let sessionGridOpen = false;
// The Sessions tab remembers whether it shows the preview or the session cards.
const SESSION_GRID_PREF_KEY = 'yolodesk.sessions.grid';
let sessionGridState = null;
let sessionPreviewRevision = 0;
// A start is blocked only until the agent accepts it; resume and close are blocked
// per session (runtime/session_id) until they finish, so other sessions stay usable.
let startingSession = false;
const busySessions = new Set();
let pendingSessions = [];
// Sessions being closed show under Closed Sessions right away, until a report lists them without a pane.
let closingSessions = [];
const recentlyClosedAt = new Map();
// Closed sessions being deleted stay greyed out until a report no longer lists them.
let deletingSessions = [];
let sessionActionError = '';
const PENDING_SESSION_TTL = 5 * 60 * 1000;
// The agent reports up to 30 closed sessions (RECENT_LIMIT in local_sessions.py).
const CLOSED_SESSION_LIMIT = 30;
const sessionRuntimes = { codex: 'codex', claude: 'claude-code', antigravity: 'antigravity', copilot: 'copilot', pi: 'pi' };

function sessionFromPath() {
  const parts = location.pathname.split('/');
  const [, section, runtime, id] = parts;
  if (parts.length !== 4 || section !== 'sessions' || !Object.hasOwn(sessionRuntimes, runtime)
      || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id)) return null;
  return { runtime, id };
}

function setSessionPath(session) {
  const path = session?.session_id
    ? `${TAB_PATHS.sessions}/${session.runtime}/${session.session_id}` : TAB_PATHS.sessions;
  if (location.pathname !== path) history.pushState({ tab: 'sessions' }, '', path);
}

function isReviewPath(path) {
  return typeof path === 'string' && path.split('/').some(part => part.startsWith('yolodesk-review-'));
}

function isReviewSession(session) {
  const dirs = session.directories?.length ? session.directories : String(session.cwd || '').split(', ');
  return dirs.some(isReviewPath);
}

function sessionProjectName(session) {
  const meta = session?.metadata;
  if (!meta || typeof meta !== 'object') return '';
  return typeof meta.project === 'string' ? meta.project.trim() : '';
}

const PROJECT_COLOR_COUNT = 10;
const SESSION_PROJECT_FILTER_KEY = 'yolodesk.sessions.projectFilter';
let sessionProjectFilter = prefGet(SESSION_PROJECT_FILTER_KEY) || '';

function normalizeProjectKey(name) {
  return String(name || '').trim().toLowerCase();
}

// Names matching no project look like tiles with no project.
function projectColorClass(name) {
  const key = normalizeProjectKey(name);
  if (!key) return '';
  const project = (state.projects || []).find(p => normalizeProjectKey(p.name) === key);
  return project ? `project-color-${project.color}` : '';
}

function leastUsedProjectColors() {
  const uses = new Array(PROJECT_COLOR_COUNT).fill(0);
  for (const p of state.projects || []) uses[p.color] += 1;
  const least = Math.min(...uses);
  return uses.flatMap((n, i) => (n === least ? [i] : []));
}

// A random palette color, preferring those the fewest other projects use. Keep in step with
// random_unused_project_color in yolodesk_server/projects.py, which picks it for saved projects without one.
function randomUnusedProjectColor() {
  const candidates = leastUsedProjectColors();
  return candidates[Math.floor(Math.random() * candidates.length)];
}

// Card classes that color the card's left edge with its project's color.
function projectEdgeClass(name) {
  const color = projectColorClass(name);
  return color ? ` project-edge ${color}` : '';
}

function sessionProjectFilterOptions() {
  const projects = [];
  const seen = new Set();
  const addProject = name => {
    const trimmed = String(name || '').trim();
    const key = trimmed.toLowerCase();
    if (!key || seen.has(key)) return;
    seen.add(key);
    projects.push({ key, name: trimmed });
  };
  for (const p of (Array.isArray(state.projects) ? state.projects : [])) {
    addProject(p.name);
  }
  const allSessions = [
    ...pendingSessions,
    ...(Array.isArray(sessionReport?.sessions) ? sessionReport.sessions.filter(s => !isReviewSession(s)) : []),
  ];
  for (const s of allSessions) {
    const name = sessionProjectName(s);
    if (name) addProject(name);
  }
  projects.sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base' }));
  return { projects };
}

function activeSessionProjectFilter() {
  if (!sessionProjectFilter) return '';
  const { projects } = sessionProjectFilterOptions();
  const key = normalizeProjectKey(sessionProjectFilter);
  return projects.some(p => p.key === key) ? key : '';
}

function matchesSessionProjectFilter(session) {
  const filter = activeSessionProjectFilter();
  if (!filter) return true;
  const key = normalizeProjectKey(sessionProjectName(session));
  return key === filter;
}

// Shared by the session list and the preview, so both say the same.
function renderNoActiveSessions() {
  return activeSessionProjectFilter() ? 'No active sessions for this project.' : 'No active sessions.';
}

function setSessionProjectFilter(value) {
  const next = value && value === activeSessionProjectFilter() ? '' : (value || '');
  sessionProjectFilter = next;
  prefSet(SESSION_PROJECT_FILTER_KEY, next);
  render();
}

function renderSessionProjectFilterButtons() {
  const { projects } = sessionProjectFilterOptions();
  if (!projects.length) return '';
  const active = activeSessionProjectFilter();
  // Active (live and starting) sessions per project, counted regardless of the filter.
  const activeCounts = new Map();
  for (const s of [...pendingSessions, ...getActiveLiveSessions(false)]) {
    const key = normalizeProjectKey(sessionProjectName(s));
    if (key) activeCounts.set(key, (activeCounts.get(key) || 0) + 1);
  }
  const countLabel = key => {
    const n = activeCounts.get(key) || 0;
    return n ? ` <span class="session-project-filter-count">(${n})</span>` : '';
  };
  const buttons = [
    `<button type="button" class="session-project-filter-btn" aria-pressed="${active === ''}" data-filter-key="" onclick="setSessionProjectFilter('')">All</button>`,
    ...projects.map(p =>
      `<button type="button" class="session-project-filter-btn project-pill ${projectColorClass(p.name)}" aria-pressed="${active === p.key}" data-filter-key="${esc(p.key)}" data-project-key="${esc(p.key)}" onclick="setSessionProjectFilter(this.dataset.projectKey)">${esc(p.name)}${countLabel(p.key)}</button>`
    ),
  ];
  return buttons.join('');
}

// The sticky nav bar (as on Rules), holding only the project filter that
// applies to every section of the page, New session included.
function renderSessionsNav(hidden) {
  const nav = document.getElementById('sessions-nav');
  if (!nav) return;
  nav.hidden = hidden;
  const buttons = renderSessionProjectFilterButtons();
  const filter = buttons
    ? `<span class="session-project-filter" role="group" aria-label="Filter sessions by project">${buttons}</span>` : '';
  const markup = renderRulesNav([], filter, 'Session project filter');
  if (nav.navMarkup === markup) return;
  const focusedFilter = nav.contains(document.activeElement)
    ? document.activeElement.closest('.session-project-filter-btn')?.dataset.filterKey
    : undefined;
  nav.innerHTML = markup;
  nav.navMarkup = markup;
  if (focusedFilter !== undefined) {
    nav.querySelector(`.session-project-filter-btn[data-filter-key="${CSS.escape(focusedFilter)}"]`)?.focus({ preventScroll: true });
  }
}

// The project is the one picked in the sticky filter bar; the form has no picker of its own.
// Hidden unless the filter names a saved project (projects are created on the Projects tab):
// the filter also lists names from running sessions that cannot be launched in.
function renderNewSessionProjects() {
  const input = document.getElementById('new-session-project-id');
  if (!input) return;
  const projects = Array.isArray(state.projects) ? state.projects : [];
  const activeFilter = activeSessionProjectFilter();
  const project = activeFilter ? projects.find(p => normalizeProjectKey(p.name) === activeFilter) : null;
  document.getElementById('new-session-title').hidden = !project;
  const form = document.getElementById('new-session-form');
  form.hidden = !project;
  input.value = project ? project.id : '';
  if (!project) return;
  form.className = ['card', 'session-launch-form', projectColorClass(project.name), pendingContinueFrom ? 'has-continue' : ''].filter(Boolean).join(' ');
  document.getElementById('new-session-prompt').placeholder = pendingContinueFrom
    ? CONTINUE_DEFAULT_PROMPT
    : `Work on ${project.name}`;
}

// False when no host has the agent, for example when it is left out in the VM settings.
// True until that is known.
function runtimeInstalled(runtime) {
  return !Array.isArray(usage?.runtimes) || usage.runtimes.includes(runtime);
}

// Usage of an agent preset from the groups its model draws on: the worst pace score
// and, when a window is used up, the latest reset among the used-up ones.
// null without usage data for its provider. `unavailable` when the provider lists
// quota groups but none for the preset's model: its plan does not offer the model
// (Claude on free Antigravity).
function agentPresetAvailable(name) {
  const preset = AGENT_PRESETS[name];
  const providers = usage && usage.data && usage.data.providers;
  // A local model is offered only while its server runs.
  if (preset?.provider === 'local') return Boolean(usage?.local_models?.includes(preset.model));
  if (preset && !runtimeInstalled(preset.runtime)) return false;
  // Keep choices visible until AI usage reports whether a provider is signed in.
  if (!preset || !providers) return true;
  const provider = providers[preset.provider];
  return Boolean(provider && !provider.error);
}

function agentPresetUsage(name) {
  const preset = AGENT_PRESETS[name];
  const p = preset && usage && usage.data && usage.data.providers && usage.data.providers[preset.provider];
  if (!p || p.error) return null;
  const groups = groupsForModel(p.groups || [], preset.model);
  if (preset.model && (p.groups || []).length && !groups.length) {
    return { score: null, exhausted: true, unavailable: true, reset: null };
  }
  let score = null, exhausted = false, reset = null;
  for (const g of groups) {
    if (typeof g.score === 'number' && (score === null || g.score > score)) score = g.score;
    for (const w of g.windows || []) {
      if (typeof w.used_percent !== 'number' || w.used_percent < 99) continue;
      exhausted = true;
      if (w.reset && (!reset || Date.parse(w.reset) > Date.parse(reset))) reset = w.reset;
    }
  }
  return { score, exhausted, reset };
}

// Colour class of a pace score (header meters, New session agent presets), with the
// summary line's thresholds: blue below -15 points, green to -3, none to +3,
// amber to +20, red above.
function usagePaceClass(score) {
  if (score == null || (score > -3 && score <= 3)) return '';
  if (score < -15) return 'pace-roomy';
  if (score <= -3) return 'pace-ok';
  return score <= 20 ? 'pace-ahead' : 'pace-far-ahead';
}

// The OpenRouter presets can be edited in Accounts, also from another browser.
function applyAgentPresets(presets) {
  if (!presets || JSON.stringify(presets) === JSON.stringify(AGENT_PRESETS)) return;
  for (const name of Object.keys(AGENT_PRESETS)) delete AGENT_PRESETS[name];
  Object.assign(AGENT_PRESETS, presets);
  const agents = document.querySelector('#new-session-form .session-launch-agents');
  if (agents) agents.innerHTML = renderAgentPresetInputs();
  renderNewSessionAgentPresets();
  renderHeaderUsage();
  if (activeTab === 'vm') fetchOpenrouter();
}

function renderAgentPresetInputs() {
  return Object.keys(AGENT_PRESETS).map(name => `<label><input type="radio" name="runtime" value="${esc(name)}"${
    name === DEFAULT_AGENT_PRESET ? ' checked' : ''}><span>${esc(name)}</span></label>`).join('');
}

function isLocalPreset(name) {
  return AGENT_PRESETS[name]?.provider === 'local';
}

// Hides agents that are not installed or have no successful AI usage data, frames usage, and disables
// used-up presets (unless all are). Selects the saved preset or the freest one.
function renderNewSessionAgentPresets() {
  const form = document.getElementById('new-session-form');
  if (!form) return;
  const inputs = [...form.querySelectorAll('input[name="runtime"]')];
  const states = new Map(inputs.map(input => [input, agentPresetUsage(input.value)]));
  const someFree = inputs.some(input =>
    agentPresetAvailable(input.value) && !states.get(input)?.exhausted
  );
  let availableCount = 0;
  for (const input of inputs) {
    const available = agentPresetAvailable(input.value);
    if (available) availableCount++;
    const state = states.get(input);
    const label = input.closest('label');
    label.hidden = !available;
    label.className = !state ? '' : state.exhausted ? 'agent-preset-exhausted' : usagePaceClass(state.score);
    input.disabled = !available || Boolean(state?.exhausted && someFree);
    const openrouter = AGENT_PRESETS[input.value]?.provider === 'openrouter';
    label.title = isLocalPreset(input.value) ? 'Runs on the VM, no usage limit'
      : openrouter && state?.exhausted ? 'Weekly OpenRouter budget used up; change it in Accounts'
      : openrouter ? `${AGENT_PRESETS[input.value].model.replace('openrouter/', '')}, paid per use`
      : !state ? ''
      : state.unavailable ? 'Not offered by your plan'
      : state.exhausted ? 'Usage limit reached' + (state.reset ? `, resets ${fmtIn(state.reset)} (${fmtWhen(state.reset)})` : '')
      : state.score == null ? '' : `Pace: ${state.score > 0 ? '+' : ''}${Math.round(state.score)} pts`;
  }
  const status = document.getElementById('new-session-agent-status');
  const createButton = document.getElementById('new-session-create-btn');
  const usageKnown = Boolean(usage?.data?.providers || Array.isArray(usage?.runtimes));
  if (status) {
    status.hidden = !usageKnown || availableCount > 0;
    status.textContent = availableCount > 0 ? '' : 'No agent is ready yet';
  }
  if (createButton) createButton.disabled = usageKnown && availableCount === 0;
  let saved = prefGet(NEW_SESSION_RUNTIME_KEY);
  if (saved === 'claude') saved = 'claude-code';  // saved before agent presets were named
  const availableInputs = inputs.filter(input => !input.closest('label').hidden);
  const wanted = availableInputs.find(input => input.value === saved)
    || availableInputs.find(input => input.value === DEFAULT_AGENT_PRESET);
  // OpenRouter is paid per use and a local model is weaker, so they are picked by
  // themselves only when nothing else is left.
  const cost = input => isLocalPreset(input.value) ? 1e9
    : AGENT_PRESETS[input.value]?.provider === 'openrouter' ? 1e8 : states.get(input)?.score ?? 0;
  const pick = wanted && !wanted.disabled ? wanted : availableInputs.filter(input => !input.disabled)
    .sort((a, b) => cost(a) - cost(b))[0];
  if (pick) pick.checked = true;
}

function initNewSessionForm() {
  renderNewSessionAgentPresets();
  updateFileButtons();
  renderNewSessionProjects();
  renderPendingContinueBanner();
  fillNewSessionPrompt(pendingContinueFrom ? continueDraft : newSessionDraft);
}

// Unsent New session prompt, kept across tabs and page reloads. Fork in… / Continue in…
// neither shows nor replaces it: text typed there is kept apart, with pendingContinueFrom.
let newSessionDraft = prefGet(NEW_SESSION_DRAFT_KEY) || '';
let continueDraft = '';

function setNewSessionDraft(text) {
  newSessionDraft = text;
  prefSet(NEW_SESSION_DRAFT_KEY, text);
}

function fillNewSessionPrompt(text) {
  const field = document.getElementById('new-session-prompt');
  if (!field) return;
  field.value = text;
  resizeSessionInput(field);
}

function handleNewSessionPromptInput(field) {
  resizeSessionInput(field);
  if (pendingContinueFrom) continueDraft = field.value;
  else setNewSessionDraft(field.value);
}

function submitNewSession(event) {
  event.preventDefault();
  const form = event.currentTarget;
  if (startingSession || document.getElementById('new-session-prompt').readOnly) return;
  if (!sessionReport?.reported_at || Date.now() - sessionReport.reported_at * 1000 >= 120000) {
    sessionActionError = 'The yolodesk agent is not reporting; cannot start a session.';
    render();
    return;
  }
  const data = new FormData(form);
  const projectId = String(data.get('project_id') || '').trim();
  const projects = Array.isArray(state.projects) ? state.projects : [];
  const project = projects.find(p => p.id === projectId);
  if (!project) {
    sessionActionError = 'Pick a saved project in the filter.';
    render();
    return;
  }
  const requestedPreset = String(data.get('runtime') || '');
  const presetName = Object.hasOwn(AGENT_PRESETS, requestedPreset) ? requestedPreset : DEFAULT_AGENT_PRESET;
  if (!agentPresetAvailable(presetName)) {
    sessionActionError = 'Log in to the selected agent before starting a session.';
    render();
    return;
  }
  const preset = AGENT_PRESETS[presetName];
  // search() ignores the state of the global pattern; the file may have been added for another agent.
  if (preset.runtime === 'antigravity' && String(data.get('prompt') || '').search(FILE_LINK) >= 0) {
    sessionActionError = `${NO_FILES_AT_START}. Remove the file or pick another agent.`;
    render();
    return;
  }
  // The session's metadata file keeps the agent preset, so its pill and requests name it.
  const metadata = {
    project: project.name,
    directories: sortRepos(project.repos).map(repoDirectory),
    agent_preset: presetName,
  };
  let prompt = String(data.get('prompt') || '');
  if (pendingContinueFrom) {
    metadata.continued_from = pendingContinueFrom;
    const customPrompt = prompt.replace(FILE_LINK, '[$1]').trim().replace(/\s+/g, ' ');
    const title = (customPrompt || (pendingContinueFrom.name || '').trim()).slice(0, 240);
    if (title) metadata.title = title;
    const prefix = buildContinueSessionPrefix(pendingContinueFrom);
    const suffix = prompt.trim() || CONTINUE_DEFAULT_PROMPT;
    prompt = `${prefix}\n\n${suffix}`.slice(0, 8000);
    clearPendingContinueFrom();
  }
  launchSession({ action: 'start', runtime: preset.runtime, model: preset.model || undefined, directory: '~',
    prompt, metadata });
}

function matchesPendingSession(session, pending) {
  if (!session.tmux_pane || session.runtime !== pending.runtime) return false;
  if (pending.action === 'resume') return session.session_id === pending.session_id;
  return session.launch_id === pending.id || session.tmux_pane === pending.tmux_pane;
}

function prunePendingSessions() {
  const now = Date.now();
  const liveReport = sessionReport?.reported_at && now - sessionReport.reported_at * 1000 < 120000;
  const active = liveReport ? sessionReport.sessions.filter(s => s.tmux_pane) : [];
  pendingSessions = pendingSessions.filter(p =>
    (!p.tmux_pane || now - p.created_at < PENDING_SESSION_TTL)
    && !active.some(s => matchesPendingSession(s, p))
  );
  closingSessions = closingSessions.filter(p => {
    if (!p.confirmed) return true;
    const row = sessionReport?.sessions?.find(s => isClosingSession(s, p));
    return row?.tmux_pane && now - p.at < PENDING_SESSION_TTL;
  });
  deletingSessions = deletingSessions.filter(p => !p.confirmed
    || (now - p.at < PENDING_SESSION_TTL && sessionReport?.sessions?.some(s => isClosingSession(s, p))));
}

function deletingSessionFor(session) {
  return session.session_id && deletingSessions.find(p => isClosingSession(session, p));
}

function isClosingSession(session, closing) {
  return session.runtime === closing.runtime && session.session_id === closing.session_id;
}

function sessionBusy(runtime, sessionId) {
  return Boolean(sessionId) && busySessions.has(`${runtime}/${sessionId}`);
}

function closingSessionFor(session) {
  return session.session_id && closingSessions.find(p => isClosingSession(session, p));
}

async function waitForPendingSession(pending) {
  for (let i = 0; i < 30 && activeTab === 'sessions'; i++) {
    await fetchSessions();
    const liveReport = sessionReport?.reported_at && Date.now() - sessionReport.reported_at * 1000 < 120000;
    const session = liveReport && sessionReport.sessions.find(s => matchesPendingSession(s, pending));
    if (session ? session.session_id : !pendingSessions.includes(pending)) return;
    await new Promise(resolve => setTimeout(resolve, 2000));
  }
}

// options.selection: a closed session's open view that reopens in place (reopenClosedSession).
async function launchSession(action, options = {}) {
  const inPlace = action.action === 'resume' ? options.selection || null : null;
  const isDelete = action.action === 'delete_recent';
  const isStart = action.action === 'start';
  const isContinue = isStart && Boolean(action.metadata?.continued_from);
  const busyKey = !isDelete && !isStart ? `${action.runtime}/${action.session_id}` : null;
  if (isDelete) {
    if (deletingSessionFor(action)) return;
  } else if (isStart) {
    if (startingSession) return;
    startingSession = true;
  } else {
    if (busySessions.has(busyKey)) {
      if (inPlace) {
        inPlace.reopening = false;
        render();
      }
      return;
    }
    busySessions.add(busyKey);
  }
  sessionActionError = '';
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
  let pending = null;
  let closing = null;
  if (action.action === 'close' || action.action === 'delete_recent') {
    closing = { runtime: action.runtime, session_id: action.session_id, at: Date.now(), confirmed: false };
    const closeKey = `${action.runtime}/${action.session_id}`;
    if (action.action === 'close') {
      closingSessions.push(closing);
      recentlyClosedAt.set(closeKey, closing.at);
    } else {
      deletingSessions.push(closing);
      recentlyClosedAt.delete(closeKey);
    }
  } else {
    closingSessions = closingSessions.filter(p => !isClosingSession(action, p));
    if (action.session_id) recentlyClosedAt.delete(`${action.runtime}/${action.session_id}`);
    const existing = action.action === 'resume'
      ? sessionReport?.sessions?.find(s => s.runtime === action.runtime && s.session_id === action.session_id)
      : null;
    const metaTitle = typeof action.metadata?.title === 'string'
      ? action.metadata.title.trim().replace(/\s+/g, ' ').slice(0, 240)
      : '';
    const name = action.action === 'resume'
      ? (existing?.name || 'Untitled')
      : (metaTitle || (action.prompt || '').replace(FILE_LINK, '[$1]').trim().replace(/\s+/g, ' ').slice(0, 240) || 'New session');
    pending = {
      id,
      action: action.action,
      runtime: action.runtime,
      cwd: action.action === 'resume' ? (existing?.cwd || '') : action.directory,
      metadata: action.action === 'resume' ? (existing?.metadata || {}) : (action.metadata || {}),
      hostname: action.action === 'resume' ? (existing?.hostname || null) : null,
      name,
      session_id: action.session_id || null,
      tmux_pane: null,
      created_at: Date.now(),
      pending: true,
    };
    pendingSessions.unshift(pending);
  }
  // The pending card now carries the prompt, so free the form for the next one.
  if (isStart) {
    if (!isContinue) setNewSessionDraft('');
    fillNewSessionPrompt('');
    // Drop focus so the keyboard (and on mobile the on-screen keyboard) gets out of the way.
    document.getElementById('new-session-prompt')?.blur();
  }
  if (action.action === 'resume' && !inPlace) {
    openSessionPane(pending, true, { returnToGrid: sessionGridOpen });
  } else {
    render();
  }
  const endpoint = '/api/ui/sessions/launch';
  try {
    const response = await fetch(endpoint, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, ...action }),
    });
    const request = await response.json();
    if (!response.ok) throw new Error(request.error);
    if (isStart) {
      // Accepted: the pending card tracks this launch, so the form can start another.
      startingSession = false;
      if (activeTab === 'sessions') render();
    }
    let result;
    for (let i = 0; i < 48; i++) {
      const status = await fetch(endpoint + '/' + request.id);
      result = await status.json();
      if (!status.ok || result.error) throw new Error(result.error);
      if (result.pane || result.closed || result.removed) break;
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    if (action.action === 'close' || action.action === 'delete_recent') {
      if (!(action.action === 'close' ? result?.closed : result?.removed)) {
        throw new Error('The agent did not confirm the session action.');
      }
      if (closing) closing.confirmed = true;
      await fetchSessions();
      return;
    }
    const pane = result?.pane;
    if (!pane) throw new Error('The agent did not confirm the launch. Check tmux before retrying.');
    pending.tmux_pane = pane;
    // The fork is running; bring back the prompt that was typed before it.
    if (isContinue && !pendingContinueFrom && !document.getElementById('new-session-prompt')?.value) {
      fillNewSessionPrompt(newSessionDraft);
    }
    if (inPlace) {
      reattachClosedSelection(inPlace, pane, pending.hostname, Boolean((action.prompt || '').trim()));
    } else if (selectedSession?.pending && selectedSession.pendingId === id) {
      activatePendingSessionSelection(selectedSession, pane, pending.hostname);
    }
    // The initial prompt starts work right away; show it until agent reports catch up.
    if (action.action === 'start' && ((action.prompt || '').trim() || action.metadata)) {
      markSessionPrompted(action.runtime, pane, '');
    }
    prunePendingSessions();
    waitForPendingSession(pending);
  } catch (error) {
    if (closing) {
      closingSessions = closingSessions.filter(p => p !== closing);
      deletingSessions = deletingSessions.filter(p => p !== closing);
      if (action.action === 'close') recentlyClosedAt.delete(`${action.runtime}/${action.session_id}`);
    }
    if (pending) {
      pendingSessions = pendingSessions.filter(p => p.id !== id);
      if (selectedSession?.pending && selectedSession.pendingId === id) {
        clearSessionSelection();
        restoreSessionsView();
        setSessionPath();
      }
    }
    // Give a failed prompt back unless a new one was typed meanwhile.
    if (isStart) {
      if (!newSessionDraft) setNewSessionDraft(action.prompt || '');
      if (!pendingContinueFrom && !document.getElementById('new-session-prompt')?.value) {
        fillNewSessionPrompt(action.prompt || '');
      }
    }
    sessionActionError = error.message;
    // A closed view keeps its typed message and shows why reopening failed.
    if (inPlace && selectedSession === inPlace) {
      inPlace.reopening = false;
      const status = document.getElementById('session-preview-status');
      if (status) status.textContent = error.message;
    }
  } finally {
    if (isStart) startingSession = false;
    if (busyKey) busySessions.delete(busyKey);
    if (activeTab === 'sessions') render();
  }
}
function markSessionPrompted(runtime, pane, sessionId) {
  sessionPromptActivity.set(`${runtime}/${pane}`, { sessionId, at: Date.now(), reports: 0 });
}

// The first report after a prompt may come from a scan made before it (the
// agent sends a finished collection on its next tick), so only `working`
// takes over at once; other activity counts from the second newer report.
// A pane that never shows up expires after PROMPT_ACTIVITY_TTL.
function expirePromptActivity(report) {
  const now = Date.now();
  const newer = report.reported_at > latestSessionReportAt;
  if (newer) latestSessionReportAt = report.reported_at;
  for (const [key, entry] of sessionPromptActivity) {
    if (newer) entry.reports += 1;
    const row = newer && report.sessions.find(s => s.tmux_pane && `${s.runtime}/${s.tmux_pane}` === key
      && Object.hasOwn(SESSION_ACTIVITY_LABELS, s.activity));
    if (now - entry.at >= PROMPT_ACTIVITY_TTL || (row && (row.activity === 'working' || entry.reports > 1))) {
      sessionPromptActivity.delete(key);
    }
  }
}

async function fetchSessions() {
  try {
    const res = await fetch('/api/ui/sessions');
    if (!res.ok) throw new Error('Session list unavailable');
    sessionReport = await res.json();
    expirePromptActivity(sessionReport);
  } catch {
    sessionReport = { error: true };
  }
  prunePendingSessions();
  if (activeTab !== 'sessions') return;
  const route = sessionFromPath();
  const session = route && Date.now() - sessionReport.reported_at * 1000 < 120000
    && sessionReport.sessions.find(s => s.runtime === route.runtime && s.session_id === route.id && s.tmux_pane);
  const identified = selectedSession && !selectedSession.sessionId && selectedSession.pane && sessionReport.sessions?.find(s =>
    s.runtime === selectedSession.runtime && s.tmux_pane === selectedSession.pane && s.session_id
  );
  if (identified) {
    selectedSession.sessionId = identified.session_id;
    selectedSession.label = identified.name || selectedSession.label;
    setSessionPath(identified);
  } else if (session && selectedSession?.runtime === session.runtime && selectedSession.pane === session.tmux_pane
      && selectedSession.sessionId === session.session_id) {
    // Already open: reopening would rebuild the preview and wipe what is being typed.
    selectedSession.hostname ||= session.hostname || null;
  } else if (session && selectedSession?.pending && selectedSession.runtime === session.runtime
      && selectedSession.sessionId === session.session_id) {
    activatePendingSessionSelection(selectedSession, session.tmux_pane, session.hostname);
  } else if (session) {
    openSessionPane(session, false);
  } else if (!selectedSession && route) {
    const pendingRoute = pendingSessions.find(p =>
      p.action === 'resume' && p.runtime === route.runtime && p.session_id === route.id
    );
    if (pendingRoute) openSessionPane(pendingRoute, false);
  } else if (selectedSession?.pane && !selectedSession.pending && !selectedSession.closed
      && sessionReport.reported_at * 1000 > (selectedSession.openedAt || 0) + SESSION_CLOSED_GRACE
      && !selectionPaneLive(selectedSession)) {
    // A fresh report scanned well after the view opened no longer lists its pane.
    markSessionClosed(selectedSession);
    return;
  }
  render();
}

function getActiveLiveSessions(applyProjectFilter = true) {
  if (!sessionReport || sessionReport.error || !sessionReport.reported_at) return [];
  const liveReport = Date.now() - sessionReport.reported_at * 1000 < 120000;
  if (!liveReport) return [];
  const ready = s => sessionActivityState(s) === 'ready' ? 1 : 0;
  return sessionReport.sessions
    .filter(s => !isReviewSession(s) && s.tmux_pane && !closingSessionFor(s)
      && (!applyProjectFilter || matchesSessionProjectFilter(s)))
    .sort((a, b) => ready(a) - ready(b) || b.updated_at - a.updated_at);
}

// With the preview on, it shows the live and starting sessions, so they get no cards here.
function renderSessions(gridOpen = false) {
  if (!sessionReport) return '<div class="empty">Loading sessions…</div>';
  if (sessionReport.error) return '<div class="empty">Session list unavailable.</div>';
  if (!sessionReport.reported_at) return '<div class="empty">Waiting for the agent to report sessions.</div>';
  if (!sessionReport.sessions.length && !pendingSessions.length) return '<div class="empty">No local sessions found.</div>';
  prunePendingSessions();
  const filter = activeSessionProjectFilter();
  const regular = sessionReport.sessions.filter(s => !isReviewSession(s));
  const reviews = sessionReport.sessions.filter(s => isReviewSession(s) && matchesSessionProjectFilter(s))
    .sort((a, b) => b.updated_at - a.updated_at);
  const realActive = getActiveLiveSessions();
  const active = [...pendingSessions.filter(matchesSessionProjectFilter), ...realActive];
  const closingAt = s => closingSessionFor(s)?.at || 0;
  const closedSortAt = s => Math.max(
    s.updated_at * 1000,
    s.session_id ? (recentlyClosedAt.get(`${s.runtime}/${s.session_id}`) || 0) : 0,
  );
  const recent = regular.filter(s => closingSessionFor(s) || (!s.tmux_pane && s.status !== 'Archived'
    && !['', 'untitled'].includes(s.name.trim().toLowerCase())))
    .filter(s => !pendingSessions.some(p =>
      p.action === 'resume' && p.runtime === s.runtime && p.session_id === s.session_id
    ))
    .filter(matchesSessionProjectFilter)
    .sort((a, b) => (closingAt(b) - closingAt(a)) || (closedSortAt(b) - closedSortAt(a))).slice(0, CLOSED_SESSION_LIMIT);
  const emptyActive = renderNoActiveSessions();
  const emptyRecent = filter ? 'No closed sessions for this project.' : 'No closed sessions.';
  const activeSection = gridOpen ? '' : renderSessionSection('', active, true, emptyActive);
  return activeSection
    + renderSessionSection('Closed Sessions', recent, false, emptyRecent, renderSessionDeleteControls(recent))
    + (reviews.length ? renderReviewSessionsSection(reviews) : '');
}

function stopSessionPreview(selection) {
  if (!selection) return;
  selection.controller.abort();
  selection.resizeObserver?.disconnect();
  clearTimeout(selection.previewTimer);
  selection.terminal?.dispose();
  selection.terminal = undefined;
}

// Unsent terminal input per session, kept until the page reloads.
const sessionDrafts = new Map();

// A session just started has no ID yet, so its draft may be filed under its pane.
function sessionDraftKeys({ runtime, sessionId, hostname, pane }) {
  return [sessionId && `${runtime}/${sessionId}`, pane && `${runtime}/${hostname || ''}/${pane}`].filter(Boolean);
}

function saveSessionDraft(selection) {
  // The field belongs to the selection only once its view has been rendered.
  if (!selection || document.getElementById('session-terminal')?.sessionSelection !== selection) return;
  const text = document.getElementById('session-input')?.value;
  const [key] = sessionDraftKeys(selection);
  // Text already on its way must not come back as a draft and get sent twice.
  if (text && key && !selection.submittingText) sessionDrafts.set(key, text);
}

function takeSessionDraft(selection) {
  let draft = '';
  for (const key of sessionDraftKeys(selection)) {
    draft ||= sessionDrafts.get(key) || '';
    sessionDrafts.delete(key);
  }
  return draft;
}

function clearSessionSelection() {
  saveSessionDraft(selectedSession);
  stopSessionPreview(selectedSession);
  selectedSession = undefined;
  document.getElementById('attachments-dialog').close();
  syncQueueCollapsed();
}

// The session open when the Sessions tab was last left, or null if the list was showing.
let rememberedSession = null;

function rememberOpenSession() {
  if (!selectedSession) {
    rememberedSession = null;
    return;
  }
  const { runtime, pane, hostname, sessionId, returnToGrid, openedAt } = selectedSession;
  rememberedSession = { runtime, pane, hostname, sessionId, returnToGrid, openedAt };
}

// Reopens the remembered session if it is still active or reopening; otherwise the list stays.
function reopenRememberedSession() {
  const left = rememberedSession;
  rememberedSession = null;
  if (!left) return;
  const session = sessionReport?.sessions?.find(s => s.runtime === left.runtime && s.tmux_pane && !closingSessionFor(s)
      && (left.sessionId ? s.session_id === left.sessionId
        : s.tmux_pane === left.pane && (!left.hostname || s.hostname === left.hostname)))
    || (left.sessionId && pendingSessions.find(p =>
      p.action === 'resume' && p.runtime === left.runtime && p.session_id === left.sessionId));
  if (!session) return;
  openSessionPane(session, true, { returnToGrid: left.returnToGrid });
  // Same pane as before: keep its age, so a session that ended meanwhile shows as closed at once.
  if (left.pane && selectedSession.pane === left.pane) selectedSession.openedAt = left.openedAt;
}

// Cards carry only some fields; the reported session adds the hostname, so a pane opened
// from a card matches the one the session poll later finds for its URL.
function reportedSession(runtime, pane, sessionId) {
  return sessionReport?.sessions?.find(s => s.runtime === runtime && s.tmux_pane === pane
    && (!sessionId || s.session_id === sessionId));
}

function selectActiveSession(row) {
  const { tmuxPane, runtime, project, sessionId } = row.dataset;
  openSessionPane({ tmux_pane: tmuxPane, name: row.closest('.session-card').querySelector('.session-name').textContent,
    runtime, project: project || '', session_id: sessionId,
    hostname: reportedSession(runtime, tmuxPane, sessionId)?.hostname });
}

function selectGridSession(button) {
  const { tmuxPane, runtime, project, sessionId } = button.dataset;
  const name = button.closest('.session-grid-tile').querySelector('.session-name').textContent;
  openSessionPane({ tmux_pane: tmuxPane, name, runtime, project: project || '', session_id: sessionId,
    hostname: reportedSession(runtime, tmuxPane, sessionId)?.hostname }, true, { returnToGrid: true });
}

function stopSessionsGrid() {
  const gridState = sessionGridState;
  sessionGridState = null;
  if (!gridState) return;
  gridState.controller.abort();
  clearTimeout(gridState.timer);
  for (const tile of gridState.tiles.values()) {
    tile.resizeObserver?.disconnect();
    tile.terminal?.dispose();
    tile.terminal = undefined;
  }
  gridState.tiles.clear();
}

// Switches between the preview and the session cards in place: no URL change, no history entry.
function toggleSessionsGrid() {
  sessionGridOpen = !sessionGridOpen;
  prefSet(SESSION_GRID_PREF_KEY, sessionGridOpen ? '1' : '');
  if (!sessionGridOpen) stopSessionsGrid();
  render();
}

// Leaving a session's terminal shows the Sessions tab in its remembered view.
function restoreSessionsView() {
  sessionGridOpen = prefGet(SESSION_GRID_PREF_KEY) === '1';
}

// xterm defaults to Unicode 6 widths, which give emoji such as ❌ and ✅ one column where
// tmux and the applications in it use two, shifting the rest of the row. The graphemes addon
// also widens sequences such as ⚠️, which addon-unicode11 leaves at one. Its API is proposed.
function createTerminal(options) {
  const terminal = new window.Terminal({ ...options, allowProposedApi: true });
  if (window.UnicodeGraphemesAddon) {
    terminal.loadAddon(new window.UnicodeGraphemesAddon.UnicodeGraphemesAddon());
  }
  return terminal;
}

const GRID_TILE_MAX_FONT = 12;
const GRID_TILE_FONT_FAMILY = 'ui-monospace, SFMono-Regular, Menlo, Consolas, "DejaVu Sans Mono", "Liberation Mono", monospace';
let gridCellRatioProbe = 0;

// A cell's width per pixel of font size, measured once from the grid's font the way xterm
// measures it, so a tile's first paint already picks the font it keeps.
function gridCellRatio() {
  if (gridCellRatioProbe) return gridCellRatioProbe;
  const probe = document.createElement('span');
  probe.style.cssText = 'position:absolute;visibility:hidden;white-space:pre;left:-9999px;top:0;'
    + `font-size:${GRID_TILE_MAX_FONT}px;font-kerning:none;font-variant-ligatures:none`;
  probe.style.fontFamily = GRID_TILE_FONT_FAMILY;
  probe.textContent = 'W'.repeat(32);
  document.body.appendChild(probe);
  const width = probe.getBoundingClientRect().width;
  probe.remove();
  if (width > 0) gridCellRatioProbe = width / 32 / GRID_TILE_MAX_FONT;
  return gridCellRatioProbe || 0.61;
}

// `cellRatio` is a cell's width per pixel of font size: probed until the tile's terminal
// has been measured, then exact, so a tile sized to its terminal keeps the full font.
function gridTileFontSize(host, cols, cellRatio = gridCellRatio()) {
  const style = getComputedStyle(host);
  const width = host.getBoundingClientRect().width - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  if (!(width > 0) || !(cols > 0)) return 10;
  return Math.max(8, Math.min(GRID_TILE_MAX_FONT, Math.floor((width / cols) / cellRatio + 1e-6)));
}

// Measure the drawn terminal and cap the grid's columns at the width that fits the widest
// tile's terminal exactly at full font size.
function fitGridTileWidth(tile) {
  const screen = tile.previewEl.querySelector('.xterm-screen');
  const screenWidth = screen ? screen.getBoundingClientRect().width : 0;
  if (!(screenWidth > 0) || !tile.frame || !tile.fontSize) return;
  tile.cellRatio = screenWidth / tile.frame.cols / tile.fontSize;
  const style = getComputedStyle(tile.previewEl);
  const contentWidth = tile.previewEl.getBoundingClientRect().width
    - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  const chrome = tile.el.getBoundingClientRect().width - contentWidth;
  const fitWidth = Math.ceil(tile.cellRatio * tile.frame.cols * GRID_TILE_MAX_FONT + chrome);
  tile.fitWidth = fitWidth;
  const body = tile.el.parentElement;
  if (!body || !sessionGridState) return;
  const widest = Math.max(...[...sessionGridState.tiles.values()].map(t => t.fitWidth || 0));
  body.style.setProperty('--grid-col-max', widest + 'px');
}

function gridTileVisibleRows(host, fontSize) {
  const style = getComputedStyle(host);
  const height = host.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
  if (!(height > 0)) return 24;
  return Math.max(4, Math.floor(height / (fontSize * 1.2)));
}

function paintGridTileScreen(gridState, tile, frame, force = false) {
  if (sessionGridState !== gridState || !frame) return;
  const host = tile.previewEl;
  const fontSize = gridTileFontSize(host, frame.cols, tile.cellRatio);
  const visibleRows = gridTileVisibleRows(host, fontSize);
  const previous = tile.frame;
  tile.frame = frame;
  if (!force && tile.terminal && previous?.screen === frame.screen
      && previous.cols === frame.cols && previous.rows === frame.rows
      && tile.fontSize === fontSize && tile.visibleRows === visibleRows) {
    return;
  }
  tile.fontSize = fontSize;
  tile.visibleRows = visibleRows;
  const lines = compactSessionRows(frame, visibleRows);
  const rows = lines.length;
  if (!tile.terminal) {
    tile.terminal = createTerminal({
      cols: frame.cols, rows, fontSize,
      theme: { background: '#0d1117', foreground: '#e6edf3' },
      disableStdin: true, convertEol: true, scrollback: 0, cursorInactiveStyle: 'none',
      fontFamily: GRID_TILE_FONT_FAMILY,
    });
    tile.terminal.open(host);
    tile.terminal.textarea.tabIndex = -1;
    tile.terminal.textarea.inert = true;
    tile.terminal.textarea.style.pointerEvents = 'none';
    if (window.ResizeObserver) {
      tile.resizeObserver = new ResizeObserver(() => {
        if (sessionGridState !== gridState || !tile.frame) return;
        const nextFont = gridTileFontSize(host, tile.frame.cols, tile.cellRatio);
        const nextRows = gridTileVisibleRows(host, nextFont);
        if (nextFont !== tile.fontSize || nextRows !== tile.visibleRows) {
          paintGridTileScreen(gridState, tile, tile.frame, true);
        }
      });
      tile.resizeObserver.observe(host);
    }
  } else if (tile.terminal.options.fontSize !== fontSize) {
    tile.terminal.options.fontSize = fontSize;
  }
  tile.terminal.resize(frame.cols, rows);
  tile.terminal.write('\x1bc\x1b[?25l' + lines.join('\n'), () => {
    if (sessionGridState !== gridState) return;
    host.scrollTop = host.scrollHeight;
    const firstMeasure = tile.cellRatio === undefined;
    fitGridTileWidth(tile);
    // The first exact measurement can change the font the probe picked: repaint now rather
    // than on the next poll, so the text does not jump wider seconds later.
    if (firstMeasure && tile.cellRatio !== undefined
        && gridTileFontSize(host, frame.cols, tile.cellRatio) !== tile.fontSize) {
      paintGridTileScreen(gridState, tile, tile.frame, true);
    }
  });
}

async function fetchGridTilePreview(gridState, tile) {
  if (sessionGridState !== gridState || !gridState.tiles.has(tile.pane)) return;
  try {
    if (!window.Terminal) throw new Error('The terminal renderer is unavailable.');
    const query = new URLSearchParams({ pane: tile.pane });
    if (tile.session?.hostname) query.set('hostname', tile.session.hostname);
    const response = await fetch('/api/ui/sessions/preview?' + query, {
      signal: gridState.controller.signal,
      cache: 'no-store',
    });
    const frame = await response.json();
    if (sessionGridState !== gridState || !gridState.tiles.has(tile.pane)) return;
    if (!response.ok) throw new Error(frame.error || 'Terminal preview unavailable.');
    tile.statusEl.textContent = '';
    paintGridTileScreen(gridState, tile, frame);
  } catch (error) {
    if (sessionGridState !== gridState || !gridState.tiles.has(tile.pane) || error.name === 'AbortError') return;
    if (!tile.frame) tile.statusEl.textContent = error.message;
  }
}

async function pollSessionGridPreviews(gridState) {
  if (sessionGridState !== gridState || gridState.polling) return;
  clearTimeout(gridState.timer);
  gridState.polling = true;
  const panes = [...gridState.order];
  let index = 0;
  const concurrency = Math.min(3, panes.length);
  try {
    await Promise.all(Array.from({ length: concurrency }, async () => {
      while (sessionGridState === gridState && index < panes.length) {
        const tile = gridState.tiles.get(panes[index++]);
        if (tile && !tile.pending) await fetchGridTilePreview(gridState, tile);
      }
    }));
  } finally {
    gridState.polling = false;
    if (sessionGridState === gridState) {
      gridState.timer = setTimeout(() => pollSessionGridPreviews(gridState), 3000);
    }
  }
}

function updateGridTileHeader(tile, session) {
  const pendingLabel = session.pending ? (session.action === 'resume' ? 'Reopening…' : 'Starting…') : '';
  const statusKind = pendingLabel ? 'pending' : sessionActivityState(session);
  const statusLabel = pendingLabel || SESSION_ACTIVITY_LABELS[statusKind] || '';
  const name = session.name || 'Untitled';
  const project = sessionProjectName(session);
  const heading = `${renderSessionTitle(name, renderSessionStatusIcon(statusKind, statusLabel))}<span class="session-identity">${renderSessionIdentity(session, project)}</span>`
    + (pendingLabel ? '' : renderGridTileOverflow(session, statusKind));
  if (tile.headMarkup !== heading) {
    tile.headEl.innerHTML = heading;
    tile.headMarkup = heading;
  }
  tile.el.className = `card rule-card session-grid-tile${pendingLabel ? ' session-grid-tile--pending' : ''}${projectEdgeClass(project)}`;
  tile.el.setAttribute('aria-busy', String(Boolean(pendingLabel)));
  tile.openBtn.hidden = Boolean(pendingLabel);
  if (pendingLabel) {
    tile.statusEl.textContent = pendingLabel;
    return;
  }
  tile.openBtn.setAttribute('aria-label', `Open ${name}`);
  tile.openBtn.dataset.tmuxPane = session.tmux_pane;
  tile.openBtn.dataset.runtime = session.runtime;
  tile.openBtn.dataset.project = project;
  tile.openBtn.dataset.sessionId = session.session_id || '';
}

// The tile header's ⋮ menu: the same actions as the session's card in the list view.
function renderGridTileOverflow(s, statusKind) {
  if (!s.session_id) return '';
  const closeRequested = Boolean(closingSessionFor(s));
  const busy = sessionBusy(s.runtime, s.session_id);
  const disabledAttr = busy ? ' disabled' : '';
  const overflowKey = `grid/${s.runtime}/${s.session_id}`;
  const menuOpen = openSessionOverflowKey === overflowKey;
  const data = `data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}"`;
  const closeItem = statusKind !== 'working' || closeRequested
    ? `<button type="button" role="menuitem" ${data} data-pane="${esc(s.tmux_pane)}"
        onclick="closeSessionOverflow(); launchSession({action: 'close', runtime: this.dataset.runtime, session_id: this.dataset.sessionId, pane: this.dataset.pane})"
        ${disabledAttr}>${closeRequested ? 'Closing…' : 'Close'}</button>`
    : '';
  return `<div class="session-overflow">
    <button type="button" class="ghost icon-btn session-overflow-toggle"
      data-overflow-key="${esc(overflowKey)}" aria-haspopup="menu" aria-expanded="${menuOpen}"
      aria-label="More session actions" title="More actions"
      onclick="toggleSessionOverflow(this, event)">${ICON_MORE}</button>
    <div class="session-overflow-menu" role="menu"${menuOpen ? '' : ' hidden'}>
      <button type="button" role="menuitem" ${data} data-fork-mode="fork"
        onclick="continueOrForkSession(this, event)"${disabledAttr}>Fork in…</button>
      ${closeItem}
    </div>
  </div>`;
}

// Sessions still starting or reopening get a greyed tile shaped like the terminal panel
// they will become (header plus an empty terminal with its status); once the agent reports the session, that tile turns into its preview in place.
function gridTileKey(session) {
  return session.pending ? `pending:${session.id}` : session.tmux_pane;
}

function renderSessionsGrid(gridEl) {
  const body = gridEl.querySelector('.session-grid-body');
  const liveSessions = getActiveLiveSessions();
  const startingSessions = pendingSessions.filter(p => matchesSessionProjectFilter(p)
    && !liveSessions.some(s => matchesPendingSession(s, p)));
  if (!sessionGridState) {
    sessionGridState = { controller: new AbortController(), timer: null, tiles: new Map(), order: [], polling: false };
    body.replaceChildren();
  }
  const gridState = sessionGridState;
  const byKey = new Map([...startingSessions, ...liveSessions].map(s => [gridTileKey(s), s]));
  let added = false;
  // A session that just came up takes over the tile that stood in for its launch.
  for (const s of liveSessions) {
    if (gridState.tiles.has(s.tmux_pane)) continue;
    const handoff = [...gridState.tiles.entries()]
      .find(([key, tile]) => tile.pending && !byKey.has(key) && matchesPendingSession(s, tile.session));
    if (!handoff) continue;
    const [oldKey, tile] = handoff;
    gridState.tiles.delete(oldKey);
    gridState.tiles.set(s.tmux_pane, tile);
    gridState.order = gridState.order.map(key => key === oldKey ? s.tmux_pane : key);
    tile.pane = s.tmux_pane;
    tile.pending = false;
    tile.statusEl.textContent = 'Loading preview…';
    added = true;
  }
  // Put new tiles first, like the session list; existing ones keep their relative order while watching.
  const nextOrder = [
    ...[...byKey.keys()].filter(key => !gridState.order.includes(key)),
    ...gridState.order.filter(key => byKey.has(key)),
  ];
  for (const [key, tile] of [...gridState.tiles.entries()]) {
    if (!byKey.has(key)) {
      tile.resizeObserver?.disconnect();
      tile.terminal?.dispose();
      tile.el.remove();
      gridState.tiles.delete(key);
    }
  }
  gridState.order = nextOrder;
  const emptyEl = body.querySelector('.session-grid-empty');
  if (!nextOrder.length) {
    body.dataset.count = '0';
    const msg = !sessionReport ? 'Loading sessions…'
      : sessionReport.error ? 'Session list unavailable.'
      : renderNoActiveSessions();
    if (emptyEl?.emptyMarkup !== msg) {
      body.innerHTML = `<div class="empty session-grid-empty">${msg}</div>`;
      body.firstElementChild.emptyMarkup = msg;
    }
    return;
  }
  emptyEl?.remove();
  body.dataset.count = String(nextOrder.length);
  for (const [index, key] of nextOrder.entries()) {
    const session = byKey.get(key);
    let tile = gridState.tiles.get(key);
    if (!tile) {
      added ||= !session.pending;
      const article = document.createElement('article');
      article.className = 'card rule-card session-grid-tile';
      article.innerHTML = `<button type="button" class="session-open" onclick="selectGridSession(this)"></button>
        <div class="session-grid-tile-head"></div>
        <div class="session-grid-tile-body">
          <p class="session-grid-status" role="status">Loading preview…</p>
          <div class="session-grid-preview" aria-hidden="true"></div>
        </div>`;
      tile = {
        pane: session.pending ? null : key,
        pending: Boolean(session.pending),
        session,
        el: article,
        openBtn: article.querySelector('.session-open'),
        headEl: article.querySelector('.session-grid-tile-head'),
        statusEl: article.querySelector('.session-grid-status'),
        previewEl: article.querySelector('.session-grid-preview'),
        terminal: undefined,
        frame: undefined,
        resizeObserver: undefined,
        fontSize: undefined,
        cellRatio: undefined,
        visibleRows: undefined,
        headMarkup: '',
      };
      gridState.tiles.set(key, tile);
      body.insertBefore(article, body.children[index] || null);
    }
    tile.session = session;
    updateGridTileHeader(tile, session);
  }
  if (added && !gridState.polling) {
    pollSessionGridPreviews(gridState);
  }
}

function openSessionPane(session, navigate = true, options = {}) {
  const pane = session.tmux_pane || null;
  const { name, runtime, session_id: sessionId } = session;
  const hostname = session.hostname || null;
  const project = session.project ?? sessionProjectName(session);
  const returnToGrid = Boolean(options.returnToGrid);
  const pending = Boolean(session.pending && !pane);
  if (navigate) setSessionPath(session);
  if (selectedSession?.pane === pane && selectedSession.hostname === hostname
      && selectedSession.runtime === runtime && selectedSession.sessionId === sessionId
      && Boolean(selectedSession.pending) === pending) return;
  sessionPreviewRevision++;
  sessionGridOpen = false;
  closeSessionOverflow();
  stopSessionsGrid();
  clearSessionSelection();
  const selection = selectedSession = {
    pane,
    hostname,
    label: name || 'Untitled',
    runtime,
    project,
    metadata: session.metadata || {},
    sessionId,
    returnToGrid,
    pending,
    pendingId: pending ? (session.id || null) : null,
    controller: new AbortController(),
    pendingKeys: [],
    openedAt: Date.now(),
  };
  render();
  if (!pending) refreshSessionPreview(selection);
}

// A session opened while still reopening attaches to its tmux pane in place once the launch confirms.
function activatePendingSessionSelection(selection, pane, hostname = null) {
  if (!selection || selectedSession !== selection || !selection.pending || !pane) return;
  selection.pane = pane;
  selection.hostname ||= hostname || null;
  selection.pending = false;
  selection.pendingId = null;
  selection.openedAt = Date.now();
  render();
  const statusEl = document.getElementById('session-preview-status');
  if (statusEl && !selection.frame) statusEl.textContent = 'Loading terminal preview…';
  refreshSessionPreview(selection);
}

async function refreshSessionPreview(selection) {
  if (selectedSession !== selection) return;
  const status = document.getElementById('session-preview-status');
  const revision = selection.inputRevision;
  try {
    if (selection.sending) return;
    if (!window.Terminal) throw new Error('The terminal renderer is unavailable.');
    const query = new URLSearchParams({ pane: selection.pane });
    if (selection.hostname) query.set('hostname', selection.hostname);
    const response = await fetch('/api/ui/sessions/preview?' + query, {
      signal: selection.controller.signal,
      cache: 'no-store',
    });
    const frame = await response.json();
    if (selectedSession !== selection || revision !== selection.inputRevision) return;
    // Gone from the server and from the agent's fresh report: the session ended outside the UI.
    // A 404 alone can be brief (a restart in between), so the report has to agree.
    if (response.status === 404 && !selectionPaneLive(selection)
        && Date.now() - (selection.openedAt || 0) > SESSION_CLOSED_GRACE) {
      markSessionClosed(selection);
      return;
    }
    if (!response.ok) throw new Error(frame.error || 'Terminal preview unavailable.');
    renderSessionFrame(selection, frame);
    status.textContent = '';
  } catch (error) {
    if (selectedSession !== selection || revision !== selection.inputRevision) return;
    status.textContent = error.message;
  } finally {
    if (selectedSession === selection && !selection.closed) {
      selection.previewTimer = setTimeout(() => refreshSessionPreview(selection), 3000);
    }
  }
}

function compactSessionRows(frame, visibleRows) {
  const lines = frame.screen.replace(/\n$/, '').split('\n').slice(-frame.rows);
  const minimumGap = 4;
  const resetCodes = /\x1b\[(?:0|39|49|39;49)?m/g;
  let start = 0;
  let length = 0;
  let longestStart = 0;
  let longestLength = 0;
  for (let i = 0; i < lines.length; i++) {
    // Default-color reset codes can accompany blank rows. Other styles
    // may draw visible backgrounds even when there are no characters.
    if (lines[i].replace(resetCodes, '').trim() === '') {
      if (!length) start = i;
      length++;
      if (length >= longestLength) {
        longestStart = start;
        longestLength = length;
      }
    } else {
      length = 0;
    }
  }
  const gap = visibleRows == null ? 3 : Math.max(1, visibleRows - (lines.length - longestLength));
  if (longestLength >= minimumGap && longestLength > gap) {
    const lastBlank = longestStart + gap - 1;
    const removed = lines.splice(lastBlank, longestLength - gap);
    // Retain formatting resets so the following content keeps its colors.
    lines[lastBlank] = removed.flatMap(line => line.match(resetCodes) || []).join('') + lines[lastBlank];
  }
  return lines;
}

function observeSessionViewport(selection, host) {
  selection.resizeObserver = new ResizeObserver(() => {
    if (selectedSession !== selection) return;
    const screen = host.querySelector('.xterm-screen');
    const rowHeight = screen.getBoundingClientRect().height / selection.terminal.rows;
    if (!(rowHeight > 0)) return;
    const style = getComputedStyle(host);
    const clientHeight = host.clientHeight;
    const followBottom = host.scrollHeight - (selection.previewHeight ?? clientHeight) - host.scrollTop <= 2;
    selection.previewHeight = clientHeight;
    const height = clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
    const rows = Math.max(1, Math.floor(height / rowHeight));
    if (rows === selection.visibleRows) return;
    selection.visibleRows = rows;
    requestSessionPaint(selection, followBottom);
  });
  selection.resizeObserver.observe(host);
}

// Copy mode hides the terminal behind a frozen text snapshot; hold paints until it ends.
function requestSessionPaint(selection, scrollToBottom) {
  if (selection.terminal && selection.copyMode) {
    selection.paintPending = true;
    selection.pendingScrollToBottom ||= scrollToBottom;
    return;
  }
  selection.paintPending = false;
  selection.pendingScrollToBottom = false;
  paintSessionScreen(selection, selection.frame, scrollToBottom);
}

// xterm's default stack starts with Courier aliases that resolve to uneven fonts on some systems.
const SESSION_PREVIEW_FONT = 'ui-monospace, SFMono-Regular, Menlo, Consolas, "DejaVu Sans Mono", "Liberation Mono", monospace';

// xterm's rows are positioned spans that native selection copies poorly, and every
// refresh redraws them; copy mode swaps in a read-only textarea holding the screen's text.
function toggleSessionCopyMode() {
  const selection = selectedSession;
  if (!selection?.terminal) return;
  const host = document.getElementById('session-preview');
  selection.copyMode = !selection.copyMode;
  // Input sent now would only show up after Done, so the prompt and its keys wait too.
  const input = document.getElementById('session-input');
  input.disabled = selection.copyMode || !selection.frame?.target;
  if (selection.copyMode) {
    const buffer = selection.terminal.buffer.active;
    const lines = [];
    for (let i = 0; i < buffer.length; i++) lines.push(buffer.getLine(i)?.translateToString(true) ?? '');
    while (lines.length && !lines[lines.length - 1]) lines.pop();
    const trimmed = buffer.length - lines.length;
    const field = document.createElement('textarea');
    field.id = 'session-copy';
    field.className = 'session-copy';
    field.readOnly = true;
    field.wrap = 'off';
    field.spellcheck = false;
    field.setAttribute('aria-label', 'Terminal text');
    field.value = lines.join('\n');
    // Match xterm's cells, so the text keeps its size and wrapping.
    const screen = host.querySelector('.xterm-screen')?.getBoundingClientRect();
    const { scrollTop, scrollLeft } = host;
    host.hidden = true;
    host.after(field);
    render();
    if (screen?.width && screen.height) {
      const context = document.createElement('canvas').getContext('2d');
      context.font = `100px ${SESSION_PREVIEW_FONT}`;
      const advance = context.measureText('W').width / 100;
      const fontSize = screen.width / selection.terminal.cols / advance;
      const lineHeight = screen.height / selection.terminal.rows;
      field.style.fontSize = fontSize + 'px';
      field.style.lineHeight = lineHeight + 'px';
      // Chrome on Android enlarges the textarea's text by the system font size even with
      // text-size-adjust: none, but leaves xterm's rows alone; measure and undo it.
      // The computed style shows the enlarged sizes; failing that, the content's height does.
      const style = getComputedStyle(field);
      let fontScale = parseFloat(style.fontSize) / fontSize;
      let lineScale = parseFloat(style.lineHeight) / lineHeight;
      const padding = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
      const contentHeight = field.scrollHeight - padding;
      const off = scale => !(scale > 0.99 && scale < 1.01);
      if (!off(fontScale) && !off(lineScale) && contentHeight > field.clientHeight - padding) {
        fontScale = lineScale = contentHeight / (lines.length * lineHeight);
      }
      if (off(fontScale) && fontScale > 0) field.style.fontSize = (fontSize / fontScale) + 'px';
      if (off(lineScale) && lineScale > 0) field.style.lineHeight = (lineHeight / lineScale) + 'px';
      // Reserve the trimmed trailing blank rows as bottom padding so scrollHeight matches xterm
      // and scrollTop is not clamped upward when scrolled to the bottom.
      if (trimmed > 0) {
        field.style.paddingBottom = (parseFloat(style.paddingBottom) + trimmed * lineHeight) + 'px';
      }
    }
    field.scrollTop = scrollTop;
    field.scrollLeft = scrollLeft;
  } else {
    const copy = document.getElementById('session-copy');
    const scrollTop = copy?.scrollTop;
    const scrollLeft = copy?.scrollLeft;
    copy?.remove();
    host.hidden = false;
    render();
    if (scrollTop != null) host.scrollTop = scrollTop;
    if (scrollLeft != null) host.scrollLeft = scrollLeft;
    if (selection.paintPending) requestSessionPaint(selection, selection.pendingScrollToBottom);
  }
}

function selectAllSessionCopy() {
  const field = document.getElementById('session-copy');
  if (!field) return;
  field.focus({ preventScroll: true });
  field.setSelectionRange(0, field.value.length);
}

// Copies the selection, or the whole snapshot when nothing is selected. A textarea
// keeps its selection range after the tap moves focus to the button.
async function copySessionCopy(btn) {
  const field = document.getElementById('session-copy');
  if (!field) return;
  const { selectionStart: start, selectionEnd: end, value } = field;
  await writeClipboard(start !== end ? value.slice(start, end) : value);
  showButtonDone(btn, 'Copied');
}

function renderSessionFrame(selection, frame, scrollToBottom = false) {
  const host = document.getElementById('session-preview');
  const previous = selection.frame;
  selection.frame = frame;
  if (frame.attachments) {
    selection.attachments = frame.attachments;
    updateAttachmentsButton();
  }
  const field = document.getElementById('session-input');
  field.disabled = !frame.target || Boolean(selection.copyMode);
  if (!selection.paintPending && previous?.screen === frame.screen
      && previous.cols === frame.cols && previous.rows === frame.rows) {
    if (scrollToBottom) host.scrollTop = host.scrollHeight;
    return;
  }
  requestSessionPaint(selection, scrollToBottom || !previous);
}

function openSessionPreviewLink(event, uri) {
  let url;
  try {
    url = new URL(uri);
  } catch {
    return;
  }
  // Some agents link the paths of local files.
  const attachment = url.protocol === 'file:' && sessionAttachments().find(
    file => url.pathname.endsWith('/attachments/' + encodeURIComponent(file.name)));
  if (!attachment && url.protocol !== 'https:' && url.protocol !== 'http:') return;
  event.preventDefault();
  event.stopPropagation();
  if (attachment) openAttachment(attachment.name);
  else if (IN_APP) window.location.assign(url.href);
  else window.open(url.href, '_blank', 'noopener,noreferrer');
}

// Files the open session shares with the user; the agent lists them with each terminal frame.
function sessionAttachments() {
  return selectedSession?.attachments?.files || [];
}

function updateAttachmentsButton() {
  const button = document.getElementById('session-attachments');
  if (!button) return;
  const count = sessionAttachments().length;
  button.hidden = !count;
  button.querySelector('span').textContent = count;
  button.title = `Attachments (${count})`;
  button.setAttribute('aria-label', button.title);
}

// Links `attachments/NAME`, alone or at the end of a longer path, when the session has that file.
const ATTACHMENT_PATH = /(?:[~\p{L}\p{N}_.\/-]*\/)?attachments\/([\p{L}\p{N}_.-]*[\p{L}\p{N}_-])/gu;

function attachmentLinks(terminal, y) {
  const line = terminal.buffer.active.getLine(y - 1);
  if (!line) return [];
  let text = '';
  const columns = [];  // of each UTF-16 unit of the text, as wide characters take two cells
  for (let x = 0; x < line.length; x++) {
    const cell = line.getCell(x);
    if (!cell.getWidth()) continue;
    const chars = cell.getChars() || ' ';
    for (let i = 0; i < chars.length; i++) columns.push(x + 1);
    text += chars;
  }
  const names = new Set(sessionAttachments().map(file => file.name));
  return [...text.matchAll(ATTACHMENT_PATH)].filter(match => names.has(match[1])).map(match => ({
    text: match[0],
    range: { start: { x: columns[match.index], y }, end: { x: columns[match.index + match[0].length - 1], y } },
    activate: () => openAttachment(match[1]),
  }));
}

// The file shown in the dialog: its request, and the object URL of its content.
let attachmentView = null;

function endAttachmentView() {
  attachmentView?.controller.abort();
  if (attachmentView?.url) URL.revokeObjectURL(attachmentView.url);
  attachmentView = null;
}

function showAttachmentDialog(title, body, actions = '') {
  const dialog = document.getElementById('attachments-dialog');
  dialog.innerHTML = `
    <h2 id=\"attachments-title\">${esc(title)}</h2>
    <div class=\"attachment-body\">${body}</div>
    <div class=\"vm-actions\">${actions}
      <button type=\"button\" class=\"ghost\" onclick="this.closest('dialog').close()">Close</button>
    </div>`;
  if (!dialog.open) dialog.showModal();
  return dialog;
}

function fmtFileSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  return bytes < 1024 * 1024 ? `${Math.round(bytes / 1024)} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function openAttachments() {
  endAttachmentView();
  const items = sessionAttachments().map(file => `
    <button type=\"button\" class=\"attachment-item\" data-name=\"${esc(file.name)}\" onclick=\"openAttachment(this.dataset.name)\">
      <span>${esc(file.name)}</span>
      <small>${fmtFileSize(file.size)} · ${esc(fmtHumanTime(file.modified * 1000))}</small>
    </button>`).join('');
  showAttachmentDialog('Attachments', items || `<p class=\"meta\">No attachments.</p>`);
}

async function openAttachment(name) {
  const attachments = selectedSession?.attachments;
  if (!attachments) return;
  endAttachmentView();
  const view = attachmentView = { controller: new AbortController(), url: null };
  const dialog = showAttachmentDialog(name, `<p class=\"meta\" role=\"status\">Loading…</p>`,
    `<button type=\"button\" class=\"ghost\" onclick=\"openAttachments()\">All files</button>`);
  const body = dialog.querySelector('.attachment-body');
  const showText = (tag, className, text) => {
    const element = document.createElement(tag);
    element.className = className;
    element.textContent = text;
    body.replaceChildren(element);
  };
  try {
    const query = new URLSearchParams({ session_id: attachments.session_id, hostname: attachments.hostname, name });
    const response = await fetch('/api/ui/sessions/attachment?' + query, { signal: view.controller.signal });
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      throw new Error(result.error || `Could not open the file (HTTP ${response.status}).`);
    }
    const blob = await response.blob();
    const text = blob.type.startsWith('text/') ? await blob.text() : null;
    if (attachmentView !== view) return;
    view.url = URL.createObjectURL(blob);
    if (text !== null) {
      showText('pre', '', text);
    } else if (blob.type.startsWith('image/')) {
      // An image element never runs the scripts of an SVG.
      const image = document.createElement('img');
      image.alt = name;
      image.onerror = () => showText('p', 'dialog-error', 'This image cannot be displayed.');
      image.src = view.url;
      body.replaceChildren(image);
    } else {
      showText('p', 'meta', IN_APP ? 'This file has no preview. Open Yolodesk in a browser to download it.'
        : 'This file has no preview, but you can download it.');
    }
    if (!IN_APP) {
      const link = document.createElement('a');
      link.href = view.url;
      link.download = name;
      link.textContent = 'Download';
      dialog.querySelector('.vm-actions').prepend(link);
    }
  } catch (error) {
    if (attachmentView === view) showText('p', 'dialog-error', error.message);
  }
}

function paintSessionScreen(selection, frame, scrollToBottom = false) {
  const host = document.getElementById('session-preview');
  const lines = compactSessionRows(frame, selection.visibleRows);
  const rows = lines.length;
  const oldCols = selection.terminal?.cols;
  if (!selection.terminal) {
    selection.terminal = createTerminal({
      cols: frame.cols, rows, theme: { background: '#0d1117', foreground: '#e6edf3' },
      disableStdin: true, convertEol: true, scrollback: 0, cursorInactiveStyle: 'none',
      fontFamily: SESSION_PREVIEW_FONT,
      linkHandler: { activate: openSessionPreviewLink, allowNonHttpProtocols: true },
    });
    if (window.WebLinksAddon) {
      selection.terminal.loadAddon(new window.WebLinksAddon.WebLinksAddon(openSessionPreviewLink));
    }
    selection.terminal.registerLinkProvider({
      provideLinks: (y, callback) => callback(attachmentLinks(selection.terminal, y)),
    });
    // Without scrollback xterm turns wheel events into arrow keys and cancels
    // them, so the surrounding preview could only scroll from its padding.
    selection.terminal.attachCustomWheelEventHandler(() => false);
    selection.terminal.open(host);
    selection.terminal.textarea.tabIndex = -1;
    // xterm keeps its input textarea transparent over the cursor cell and focuses it on
    // mousedown; on a phone that opens the keyboard and moves the selection into it.
    // Touch selection goes through copy mode, so the textarea is unused.
    if (window.matchMedia('(pointer: coarse)').matches) {
      selection.terminal.textarea.inert = true;
      selection.terminal.textarea.style.pointerEvents = 'none';
    }
    // xterm's touch handlers cancel touchmove and its selection is mouse-only;
    // keep touches native so the preview scrolls.
    for (const type of ['touchstart', 'touchmove']) {
      host.addEventListener(type, event => event.stopPropagation(), { capture: true, passive: true });
    }
    // A long press fires contextmenu; xterm's right-click handler would then focus and
    // select its hidden textarea (moved under the finger with z-index 1000).
    host.addEventListener('contextmenu', event => {
      if (event.pointerType === 'touch' || event.sourceCapabilities?.firesTouchEvents) event.stopPropagation();
    }, { capture: true });
    observeSessionViewport(selection, host);
  }
  const terminal = selection.terminal;
  const followBottom = scrollToBottom || host.scrollHeight - host.clientHeight - host.scrollTop <= 2;
  terminal.resize(frame.cols, rows);
  terminal.write('\x1bc\x1b[?25l' + lines.join('\n'), () => {
    if (selectedSession !== selection) return;
    const screen = host.querySelector('.xterm-screen');
    if (screen && oldCols !== frame.cols) {
      const gridWidth = screen.getBoundingClientRect().width * 100 / frame.cols;
      const scrollbarWidth = host.offsetWidth - host.clientWidth;
      host.closest('#session-terminal').style.setProperty(
        '--preview-grid-width', Math.ceil(gridWidth + scrollbarWidth) + 'px',
      );
    }
    if (followBottom) host.scrollTop = host.scrollHeight;
  });
}

function submitSessionInput(event) {
  event.preventDefault();
  const field = document.getElementById('session-input');
  if (field.readOnly) return;
  const text = field.value;
  if (selectedSession?.closed) {
    reopenClosedSession(text);
    return;
  }
  sendSessionInput({ text });
}

// A pane opened this recently may be missing from reports scanned before it started.
const SESSION_CLOSED_GRACE = 15000;

// The selected session's pane is live while a fresh agent report lists it.
function selectionPaneLive(selection) {
  return Boolean(sessionReport?.reported_at && Date.now() - sessionReport.reported_at * 1000 < 120000
    && sessionReport.sessions?.some(s => s.runtime === selection.runtime && s.tmux_pane === selection.pane));
}

// The open session ended outside the UI (exited, its tmux or VM restarted): keep its last
// screen, stop polling the dead pane, and let the prompt reopen it.
function markSessionClosed(selection) {
  if (!selection || selection.closed || selection.pending || !selection.pane) return;
  selection.closed = true;
  selection.reopening = false;
  clearTimeout(selection.previewTimer);
  selection.pendingKeys.length = 0;
  const status = document.getElementById('session-preview-status');
  if (selectedSession === selection && status) status.textContent = '';
  if (selectedSession === selection) render();
}

async function reopenClosedSession(text) {
  const selection = selectedSession;
  if (!selection?.closed || selection.reopening || !selection.sessionId) return;
  selection.reopening = true;
  const status = document.getElementById('session-preview-status');
  if (status) status.textContent = '';
  render();
  const prompt = text.trim() ? text : '';
  selection.submittingText = Boolean(prompt);
  await launchSession(
    { action: 'resume', runtime: selection.runtime, session_id: selection.sessionId, ...(prompt ? { prompt } : {}) },
    { selection },
  );
  selection.submittingText = false;
}

// The reopened session attaches to this view in place, keeping its last screen until the new one paints.
function reattachClosedSelection(selection, pane, hostname, prompted) {
  if (selectedSession !== selection) return;
  selection.pane = pane;
  selection.hostname = hostname || selection.hostname || null;
  selection.closed = false;
  selection.reopening = false;
  selection.openedAt = Date.now();
  selection.frame = undefined;
  const field = document.getElementById('session-input');
  if (field) {
    field.value = '';
    resizeSessionInput(field);
  }
  if (prompted) markSessionPrompted(selection.runtime, pane, selection.sessionId || '');
  render();
  refreshSessionPreview(selection);
}

function resizeSessionInput(field) {
  // An empty field's scrollHeight counts its wrapped placeholder (hidden on phones, squeezed by the keys).
  if (!field.value) {
    field.style.height = '';
    return;
  }
  field.style.height = 'auto';
  const border = field.offsetHeight - field.clientHeight;
  field.style.height = (field.scrollHeight + border) + 'px';
}

// An uploaded file in a message; the agent replaces the ID with its path in the session attachments.
const FILE_LINK = /\[(image|file)\]\([0-9a-f]{10}\)/g;
const IMAGE_MAX_SIDE = 2000;
const FILE_MAX_BYTES = 10 * 1024 * 1024;

function renderFileButton(fieldId) {
  return `<button type="button" class="session-file-btn" data-field="${fieldId}" onclick="pickFile(this.dataset.field)"
    title="Add a file" aria-label="Add a file">${ICON_PAPERCLIP}</button>`;
}

// Files go to the directory of their session, named after an ID that Antigravity picks only after starting.
const NO_FILES_AT_START = 'Antigravity can take files only once the session has started';

function newSessionTakesFiles() {
  const preset = document.querySelector('#new-session-form input[name="runtime"]:checked')?.value;
  return !Object.hasOwn(AGENT_PRESETS, preset || '') || AGENT_PRESETS[preset].runtime !== 'antigravity';
}

function updateFileButtons() {
  for (const button of document.querySelectorAll('.session-file-btn')) {
    const field = document.getElementById(button.dataset.field);
    const tooEarly = button.dataset.field === 'new-session-prompt' && !newSessionTakesFiles();
    button.disabled = Boolean(!field || field.readOnly || tooEarly);
    button.title = tooEarly ? NO_FILES_AT_START : 'Add a file';
    button.classList.toggle('uploading', Boolean(field?.uploadingFile));
  }
}

function pickFile(fieldId) {
  const picker = document.createElement('input');
  picker.type = 'file';
  picker.onchange = () => {
    if (picker.files[0]) addFile(document.getElementById(fieldId), picker.files[0]);
  };
  picker.click();
}

// Redrawing drops EXIF data, such as the location, and makes the image small enough for the models.
// null for other files and for images that this browser cannot read; they are sent unchanged.
async function prepareImage(file) {
  let bitmap;
  try {
    // SVG is text, which the agents read better than its rendering.
    if (!file.type.startsWith('image/') || file.type === 'image/svg+xml') return null;
    bitmap = await createImageBitmap(file);
  } catch {
    return null;
  }
  const scale = Math.min(1, IMAGE_MAX_SIDE / Math.max(bitmap.width, bitmap.height));
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(bitmap.width * scale));
  canvas.height = Math.max(1, Math.round(bitmap.height * scale));
  const context = canvas.getContext('2d');
  context.imageSmoothingQuality = 'high';
  context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  bitmap.close();
  const encode = (type, quality) => new Promise(resolve => canvas.toBlob(resolve, type, quality));
  const lossless = ['image/png', 'image/gif', 'image/webp'].includes(file.type);
  let blob = lossless ? await encode('image/png') : null;
  if (!blob || blob.size > FILE_MAX_BYTES) blob = await encode('image/jpeg', 0.9);
  return blob;
}

function insertFileLink(field, link) {
  const { selectionStart: start, selectionEnd: end, value } = field;
  const text = (/\S$/.test(value.slice(0, start)) ? ' ' : '') + link + (/^\S/.test(value.slice(end)) ? ' ' : '');
  if (value.length - (end - start) + text.length > field.maxLength) {
    throw new Error('There is no room for a file in this message.');
  }
  field.setRangeText(text, start, end, 'end');
  field.dispatchEvent(new Event('input'));
}

async function addFile(field, file) {
  if (!field || field.disabled || field.readOnly) return;
  const showError = message => {
    if (field.id === 'new-session-prompt') {
      sessionActionError = message;
      render();
    } else {
      document.getElementById('session-share-status').textContent = message;
    }
  };
  showError('');
  // Read-only also keeps the message from being sent without the file.
  field.readOnly = true;
  field.uploadingFile = true;
  updateFileButtons();
  let error = '';
  try {
    const image = await prepareImage(file);
    const body = image || file;
    if (!body.size) throw new Error('The file is empty.');
    if (body.size > FILE_MAX_BYTES) throw new Error('The file is larger than 10 MB.');
    const name = image ? file.name.replace(/\.[^.]*$/, '') + (image.type === 'image/png' ? '.png' : '.jpg') : file.name;
    const response = await fetch('/api/ui/files?name=' + encodeURIComponent(name), {
      method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body,
    });
    // A proxy may refuse a large body with a page of its own.
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || `Could not upload the file (HTTP ${response.status}).`);
    if (field.isConnected) insertFileLink(field, `[${image ? 'image' : 'file'}](${result.id})`);
  } catch (exc) {
    error = exc.message;
  }
  field.readOnly = false;
  field.uploadingFile = false;
  updateFileButtons();
  if (!field.isConnected) return;
  if (error) showError(error);
  field.focus({ preventScroll: true });
}

function handleSessionPromptKey(event) {
  if (event.key !== 'Enter' || event.isComposing || event.keyCode === 229 || event.ctrlKey || event.metaKey) return;
  event.preventDefault();
  const field = event.currentTarget;
  if (field.readOnly) return;
  if (event.shiftKey || event.altKey) {
    if (field.value.length - (field.selectionEnd - field.selectionStart) >= field.maxLength) return;
    field.setRangeText('\n', field.selectionStart, field.selectionEnd, 'end');
    // setRangeText fires no input event; the field's own handler resizes it and keeps drafts.
    field.dispatchEvent(new Event('input'));
  } else if (!event.repeat) {
    field.form.requestSubmit();
  }
}

async function sendSessionInput(action) {
  const selection = selectedSession;
  if (!selection?.frame?.target || selection.copyMode || selection.closed) return;
  const { key } = action;
  if (selection.sending) {
    if (key && selection.pendingKeys.length < 8) selection.pendingKeys.push(key);
    return;
  }
  const field = document.getElementById('session-input');
  const status = document.getElementById('session-preview-status');
  selection.sending = true;
  selection.submittingText = Boolean(action.text);
  selection.inputRevision = (selection.inputRevision || 0) + 1;
  field.readOnly = true;
  try {
    const response = await fetch('/api/ui/sessions/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        pane: selection.pane,
        target: selection.frame.target,
        ...(selection.hostname ? { hostname: selection.hostname } : {}),
        ...action,
      }),
      signal: selection.controller.signal,
    });
    const result = await response.json();
    if (selectedSession !== selection) return;
    if (!response.ok) throw new Error(result.error);
    if (!key) {
      if (action.text?.trim()) {
        markSessionPrompted(selection.runtime, selection.pane, selection.sessionId || '');
      }
      field.value = '';
      resizeSessionInput(field);
    }
    status.textContent = '';
    renderSessionFrame(selection, result, true);
  } catch (error) {
    selection.pendingKeys.length = 0;
    if (selectedSession === selection) status.textContent = error.message;
  } finally {
    selection.sending = false;
    selection.submittingText = false;
    field.readOnly = false;
    if (selectedSession === selection && selection.pendingKeys.length) {
      sendSessionInput({ key: selection.pendingKeys.shift() });
    }
  }
}

async function openSessionTtyd(event) {
  event.preventDefault();
  const selection = selectedSession;
  if (!selection || !selection.pane || selection.sharing) return;
  const tab = IN_APP ? null : window.open('about:blank', '_blank');
  let opened = false;
  selection.sharing = true;
  const statusLabel = document.getElementById('session-share-status');
  statusLabel.textContent = 'Starting ttyd…';
  const signal = selection.controller.signal;
  try {
    if (tab) {
      tab.opener = null;
      tab.document.title = 'ttyd';
      tab.document.body.textContent = 'Starting ttyd…';
      const referrer = tab.document.createElement('meta');
      referrer.name = 'referrer';
      referrer.content = 'no-referrer';
      tab.document.head.append(referrer);
    }
    const response = await fetch('/api/ui/sessions/share', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        pane: selection.pane,
        ...(selection.hostname ? { hostname: selection.hostname } : {}),
      }),
      signal,
    });
    const request = await response.json();
    if (!response.ok) throw new Error(request.error || 'Could not request a terminal share.');
    for (let attempt = 0; attempt < 40 && selectedSession === selection; attempt++) {
      const status = await fetch('/api/ui/sessions/share/' + encodeURIComponent(request.id), { signal });
      const result = await status.json();
      if (selectedSession !== selection) return;
      if (!status.ok || result.error) throw new Error(result.error || 'Could not get the terminal URL.');
      if (result.url) {
        if (IN_APP) {
          statusLabel.textContent = '';
          window.location.assign(result.url);
        } else if (tab && !tab.closed) {
          tab.location.replace(result.url);
          opened = true;
          statusLabel.textContent = '';
        } else {
          const link = document.createElement('a');
          link.href = result.url;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          link.textContent = 'Open ttyd in a new tab ↗';
          statusLabel.replaceChildren(link);
        }
        return;
      }
      await new Promise(resolve => setTimeout(resolve, 2000));
    }
    throw new Error('Timed out waiting for the terminal.');
  } catch (error) {
    if (selectedSession === selection) statusLabel.textContent = error.message;
  } finally {
    if (!opened) tab?.close();
    selection.sharing = false;
  }
}

function renderProjectPill(project, extraClass = '') {
  if (!project) return '';
  const classes = ['pill', extraClass, 'project-pill', projectColorClass(project)].filter(Boolean).join(' ');
  return `<span class="${classes}" title="${esc(project)}">${esc(project)}</span>`;
}

// The session terminal's project pill is a button that shows that project's sessions.
function renderProjectFilterPill(project) {
  if (!project) return '';
  return `<button type="button" class="pill session-path project-pill ${projectColorClass(project)}" data-project="${esc(project)}"` +
    ` title="${esc(`Show ${project} sessions`)}" onclick="showProjectSessions(this.dataset.project)">${esc(project)}</button>`;
}

function showProjectSessions(project) {
  sessionProjectFilter = normalizeProjectKey(project);
  prefSet(SESSION_PROJECT_FILTER_KEY, sessionProjectFilter);
  closeSessionTerminal();
}

// Agent label of a session: the agent preset it was started with from New session,
// else its runtime's name.
function sessionAgentLabel(session) {
  const preset = session.metadata && (session.metadata.agent_preset || session.metadata.preset);
  return typeof preset === 'string' && Object.hasOwn(AGENT_PRESETS, preset) && AGENT_PRESETS[preset].runtime === session.runtime
    ? preset : sessionRuntimes[session.runtime];
}

function renderSessionIdentity(session, project, linkProject = false) {
  const agent = sessionAgentLabel(session);
  return `${linkProject ? renderProjectFilterPill(project) : renderProjectPill(project, 'session-path')}<span class="pill session-agent ${esc(agent)}">${esc(agent)}</span>`;
}

function renderSessionTitle(label, statusIcon = '') {
  const title = `<strong class="session-name" title="${esc(label)}">${esc(label)}</strong>`;
  return statusIcon ? `<span class="session-title-row">${statusIcon}${title}</span>` : title;
}

function renderSessionHeading(session, project, label, statusIcon = '') {
  return `<span class="session-identity">${renderSessionIdentity(session, project)}</span>${renderSessionTitle(label, statusIcon)}`;
}

function renderSessionTime(activity) {
  return `<time datetime="${new Date(activity).toISOString()}" title="${esc(fmtDateTime(activity))}">${esc(fmtHumanTime(activity))}</time>`;
}

// Delete mode: the trash button in the Closed Sessions header turns it on, cards
// then toggle selection, and "Delete (N)" deletes every selected session at once.
let sessionDeleteMode = false;
const sessionsToDelete = new Set();
// Delete mode left with nothing selected turns itself off after a while.
const SESSION_DELETE_IDLE_MS = 15000;
let sessionDeleteIdleTimer = null;

function armSessionDeleteIdleTimer() {
  clearTimeout(sessionDeleteIdleTimer);
  sessionDeleteIdleTimer = sessionDeleteMode && !sessionsToDelete.size
    ? setTimeout(() => setSessionDeleteMode(false), SESSION_DELETE_IDLE_MS)
    : null;
}

const CONTINUE_DEFAULT_PROMPT = 'Briefly summarize where the session left off and ask how to proceed.';
let openSessionOverflowKey = null;
let pendingContinueFrom = null;

function renderPendingContinueBanner() {
  const row = document.getElementById('new-session-continue-pill');
  const form = document.getElementById('new-session-form');
  const promptEl = document.getElementById('new-session-prompt');
  if (form) form.classList.toggle('has-continue', Boolean(pendingContinueFrom));
  if (promptEl) {
    if (pendingContinueFrom) {
      promptEl.placeholder = CONTINUE_DEFAULT_PROMPT;
    } else {
      const projectId = document.getElementById('new-session-project-id')?.value || '';
      const project = (Array.isArray(state.projects) ? state.projects : []).find(p => p.id === projectId);
      promptEl.placeholder = project ? `Work on ${project.name}` : 'Initial prompt';
    }
  }
  if (!row) return;
  if (!pendingContinueFrom) {
    row.hidden = true;
    row.replaceChildren();
    return;
  }
  const title = pendingContinueFrom.name || 'Untitled';
  const point = pendingContinueFrom.log_timestamp || pendingContinueFrom.forked_at || '';
  const tip = `${pendingContinueFrom.runtime} · ${pendingContinueFrom.session_id}${point ? ` · ${point}` : ''}`;
  row.innerHTML = `<span class="session-continue-pill" title="${esc(tip)}">
    <span>Continue session ${esc(title)}</span>
    <button type="button" onclick="cancelPendingContinue()" title="Remove continued session" aria-label="Remove continued session">×</button>
  </span>`;
  row.hidden = false;
}

function clearPendingContinueFrom() {
  pendingContinueFrom = null;
  continueDraft = '';
  renderPendingContinueBanner();
}

// Text typed for the fork stays as the New session prompt; without any, the earlier prompt returns.
function cancelPendingContinue() {
  const typed = continueDraft;
  clearPendingContinueFrom();
  if (typed) setNewSessionDraft(typed);
  fillNewSessionPrompt(newSessionDraft);
}

function closeSessionOverflow() {
  if (!openSessionOverflowKey) return;
  openSessionOverflowKey = null;
  document.querySelectorAll('.session-overflow-menu:not([hidden])').forEach(menu => {
    menu.hidden = true;
    const btn = menu.previousElementSibling;
    if (btn) btn.setAttribute('aria-expanded', 'false');
  });
}

function toggleSessionOverflow(button, event) {
  if (event) event.stopPropagation();
  const key = button.dataset.overflowKey || '';
  const wasOpen = openSessionOverflowKey === key;
  closeSessionOverflow();
  if (wasOpen || !key) return;
  openSessionOverflowKey = key;
  const menu = button.nextElementSibling;
  if (menu) menu.hidden = false;
  button.setAttribute('aria-expanded', 'true');
}

document.addEventListener('click', event => {
  if (openSessionOverflowKey && !event.target.closest('.session-overflow')) {
    closeSessionOverflow();
  }
});

document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && openSessionOverflowKey) {
    closeSessionOverflow();
  }
});

function buildContinueSessionPrefix(meta) {
  const id = meta.session_id || '';
  const runtime = meta.runtime || '';
  const title = (meta.name || 'Untitled').trim();
  const runtimeLabel = {
    antigravity: 'Antigravity (agy)',
    claude: 'Claude Code',
    codex: 'Codex',
    copilot: 'GitHub Copilot CLI',
    pi: 'Pi',
  }[runtime] || runtime;
  return [
    `Continue the work from the ${runtimeLabel} session "${title}" (ID: ${id}).`,
    '',
    'Locate and read its local session transcript to recover full context, decisions, and current state.',
    ...(meta.workspace ? [
      `Its git worktrees, if it made any, are in ${meta.workspace}. Do not work in them: if you need its unmerged commits, start your own branch from its branch. Uncommitted changes exist only there.`,
    ] : []),
  ].join('\n');
}

function startContinueOrForkSession(session, mode) {
  if (!session || !session.session_id) return;
  const projects = Array.isArray(state.projects) ? state.projects : [];
  const sessProjectName = sessionProjectName(session);
  const matchedProject = sessProjectName
    ? projects.find(p => normalizeProjectKey(p.name) === normalizeProjectKey(sessProjectName))
    : null;
  const activeFilter = activeSessionProjectFilter();
  const currentProject = activeFilter
    ? projects.find(p => normalizeProjectKey(p.name) === activeFilter)
    : null;
  const targetProject = matchedProject || currentProject || (projects.length === 1 ? projects[0] : null);
  if (!targetProject) {
    sessionActionError = 'Pick a saved project in the filter to continue this session.';
    render();
    window.scrollTo({ top: 0, behavior: 'smooth' });
    return;
  }
  sessionActionError = '';
  const forkedAt = new Date().toISOString();
  const logTimestamp = session.updated_at ? new Date(session.updated_at * 1000).toISOString() : null;
  pendingContinueFrom = {
    runtime: session.runtime,
    session_id: session.session_id,
    name: (session.name || 'Untitled').trim().slice(0, 200),
    fork_mode: mode,
    forked_at: forkedAt,
    ...(logTimestamp ? { log_timestamp: logTimestamp } : {}),
    ...(typeof session.metadata?.workspace === 'string' ? { workspace: session.metadata.workspace } : {}),
  };
  const targetKey = normalizeProjectKey(targetProject.name);
  if (activeSessionProjectFilter() !== targetKey) {
    setSessionProjectFilter(targetKey);
  }
  renderPendingContinueBanner();
  continueDraft = '';
  fillNewSessionPrompt('');
  document.getElementById('new-session-prompt')?.focus({ preventScroll: true });
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function continueOrForkSession(button, event) {
  if (event) event.stopPropagation();
  closeSessionOverflow();
  const { sessionId, runtime, forkMode } = button.dataset;
  const mode = forkMode === 'fork' ? 'fork' : 'continue';
  const session = sessionReport?.sessions?.find(
    s => s.runtime === runtime && s.session_id === sessionId
      && (mode === 'fork' ? Boolean(s.tmux_pane) : !s.tmux_pane)
  );
  if (!session) return;
  startContinueOrForkSession(session, mode);
}

function renderSessionCardActions(s, mode, primaryBtnHtml, disabled) {
  const label = mode === 'fork' ? 'Fork in…' : 'Continue in…';
  const disabledAttr = disabled ? 'disabled' : '';
  const overflowKey = `${mode}/${s.runtime}/${s.session_id}`;
  const menuOpen = openSessionOverflowKey === overflowKey;
  const inlineBtn = `<button type="button" class="ghost session-continue-inline"
    data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}" data-fork-mode="${mode}"
    onclick="continueOrForkSession(this, event)" ${disabledAttr}>${label}</button>`;
  const overflowMenu = `<div class="session-overflow">
    <button type="button" class="ghost icon-btn session-overflow-toggle"
      data-overflow-key="${esc(overflowKey)}" aria-haspopup="menu" aria-expanded="${menuOpen}"
      aria-label="More session actions" title="More actions"
      onclick="toggleSessionOverflow(this, event)" ${disabledAttr}>${ICON_MORE}</button>
    <div class="session-overflow-menu" role="menu"${menuOpen ? '' : ' hidden'}>
      <button type="button" role="menuitem"
        data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}" data-fork-mode="${mode}"
        onclick="continueOrForkSession(this, event)">${label}</button>
    </div>
  </div>`;
  return `<div class="session-action session-card-actions">${inlineBtn}${primaryBtnHtml}${overflowMenu}</div>`;
}

function setSessionDeleteMode(on) {
  closeSessionOverflow();
  sessionDeleteMode = on;
  sessionsToDelete.clear();
  armSessionDeleteIdleTimer();
  render();
}

function toggleSessionForDelete(button) {
  const key = `${button.dataset.runtime}/${button.dataset.sessionId}`;
  if (!sessionsToDelete.delete(key)) sessionsToDelete.add(key);
  armSessionDeleteIdleTimer();
  render();
}

async function deleteSelectedSessions() {
  const sessions = [...sessionsToDelete].map(key => {
    const slash = key.indexOf('/');
    return { runtime: key.slice(0, slash), session_id: key.slice(slash + 1) };
  });
  if (!sessions.length) return;
  setSessionDeleteMode(false);
  const marks = sessions.map(s => ({ ...s, at: Date.now(), confirmed: false }));
  deletingSessions.push(...marks);
  for (const s of sessions) recentlyClosedAt.delete(`${s.runtime}/${s.session_id}`);
  sessionActionError = '';
  render();
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
  const endpoint = '/api/ui/sessions/launch';
  let failed = sessions;
  try {
    const response = await fetch(endpoint, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, action: 'delete_recent_many', sessions }),
    });
    const request = await response.json();
    if (!response.ok) throw new Error(request.error);
    let result;
    for (let i = 0; i < 48; i++) {
      const status = await fetch(endpoint + '/' + request.id);
      result = await status.json();
      if (!status.ok || result.error) throw new Error(result.error);
      if (result.removed) break;
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    if (!result?.removed) throw new Error('The agent did not confirm the deletion.');
    failed = result.failed || [];
    if (failed.length) sessionActionError = `Could not delete ${failed.length} of ${sessions.length} sessions.`;
  } catch (error) {
    sessionActionError = error.message;
  }
  const isFailed = mark => failed.some(f => isClosingSession(f, mark));
  for (const mark of marks) mark.confirmed = !isFailed(mark);
  deletingSessions = deletingSessions.filter(p => !marks.includes(p) || p.confirmed);
  await fetchSessions();
}

function renderSessionDeleteControls(sessions) {
  const deletable = new Set(sessions.filter(canDeleteClosedSession).map(s => `${s.runtime}/${s.session_id}`));
  for (const key of sessionsToDelete) if (!deletable.has(key)) sessionsToDelete.delete(key);
  // With nothing to delete, an invisible stand-in keeps the header as tall as with the button.
  if (!sessionDeleteMode && !deletable.size) {
    return `<button type="button" class="ghost icon-btn session-delete-toggle" style="visibility:hidden"
    disabled tabindex="-1" aria-hidden="true">${ICON_TRASH}</button>`;
  }
  // The trash button enters delete mode and turns red; clicked again it deletes the
  // selected sessions, or leaves delete mode when nothing is selected.
  const count = sessionsToDelete.size;
  const [cls, action, label] = !sessionDeleteMode
    ? ['ghost', 'setSessionDeleteMode(true)', 'Select sessions to delete']
    : count
      ? ['del-btn', 'deleteSelectedSessions()', `Delete ${count} selected session${count === 1 ? '' : 's'}`]
      : ['del-btn', 'setSessionDeleteMode(false)', 'Cancel deleting'];
  return `<button type="button" class="${cls} icon-btn session-delete-toggle" onclick="${action}"
    title="${esc(label)}" aria-label="${esc(label)}">${ICON_TRASH}</button>`;
}

function canDeleteClosedSession(s) {
  if (!s.session_id || s.pending || deletingSessionFor(s)) return false;
  const closing = closingSessionFor(s);
  return Date.now() - sessionReport.reported_at * 1000 < 120000 && !(closing && !closing.confirmed);
}

const SESSION_ACTIVITY_LABELS = {
  waiting_for_approval: 'Waiting for approval',
  working: 'Working',
  ready: 'Ready',
  waiting_for_input: 'Waiting for input',
};

// A request belongs to a session when the agent's conversation id in its context matches.
function requestMatchesSession(request, session) {
  const context = request.context || {};
  const runtime = { 'claude-code': 'claude', agy: 'antigravity' }[context.runtime] || context.runtime;
  const id = context.session_id || context.thread_id || context.conversation_id;
  return Boolean(session.session_id) && runtime === session.runtime
    && typeof id === 'string' && id.toLowerCase() === session.session_id;
}

// The live tmux session a request comes from, if the latest session report knows it.
function sessionForRequest(request) {
  return sessionReport?.sessions?.find(s => s.tmux_pane && requestMatchesSession(request, s));
}

// The server records the session's project when the request arrives.
function requestProjectName(request) {
  return typeof request.project === 'string' ? request.project : '';
}

function renderRequestSession(session) {
  if (!session) return '';
  const name = session.name || 'Untitled';
  return `<button type="button" class="ghost request-session" data-tmux-pane="${esc(session.tmux_pane)}"
    data-runtime="${esc(session.runtime)}" onclick="openRequestSession(this)"
    title="Open terminal: ${esc(name)}">${esc(name)}</button>`;
}

function openRequestSession(button) {
  const { tmuxPane, runtime } = button.dataset;
  const session = sessionReport?.sessions?.find(s => s.tmux_pane === tmuxPane && s.runtime === runtime);
  if (!session) return;
  const fromGrid = activeTab === 'sessions' && sessionGridOpen;
  if (activeTab !== 'sessions') setTab('sessions');
  openSessionPane(session, true, { returnToGrid: fromGrid });
}

function sessionActivityState(session) {
  const awaitingApproval = state.pending.some(request =>
    request.status === 'pending' && requestMatchesSession(request, session));
  if (awaitingApproval) return 'waiting_for_approval';
  const prompted = sessionPromptActivity.get(`${session.runtime}/${session.tmux_pane}`);
  if (prompted && Date.now() - prompted.at < PROMPT_ACTIVITY_TTL
      && (!prompted.sessionId || prompted.sessionId === session.session_id)) return 'working';
  return Object.hasOwn(SESSION_ACTIVITY_LABELS, session.activity) ? session.activity : 'ready';
}

function renderSessionStatusIcon(kind, label) {
  if (!kind || !label) return '';
  const icon = kind === 'working'
    ? '<span class="session-status-icon" aria-hidden="true"><span></span><span></span><span></span></span>'
    : '<span class="session-status-icon" aria-hidden="true"></span>';
  return `<span class="session-status-bullet session-activity--${esc(kind)}" title="${esc(label)}" aria-hidden="true">${icon}</span>`;
}

function renderSessionActivityLabel(label) {
  return label ? `<span class="pill session-activity">${esc(label)}</span>` : '';
}

// Unlike activity labels, these stay visible on mobile: Starting/Reopening/Deleting
// cards have no other way to say what is happening.
function renderSessionPendingLabel(label) {
  return `<span class="pill session-pending-label">${esc(label)}</span>`;
}

// emptyHtml is markup (callers escape any text in it), so it can hold a link.
function renderSessionSection(title, sessions, interactive, emptyHtml, headerExtra = '') {
  const cards = sessions.map(s => {
    const project = sessionProjectName(s);
    const edge = projectEdgeClass(project);
    if (s.pending) {
      const status = s.action === 'resume' ? 'Reopening…' : 'Starting…';
      return `<article class="card session-card session-pending-card${edge}" aria-busy="true">
        <span class="session-description">${renderSessionHeading(s, project, s.name || 'Untitled', renderSessionStatusIcon('pending', status))}
        </span><span class="meta session-meta">${renderSessionPendingLabel(status)}</span></article>`;
    }
    const activity = s.updated_at * 1000;
    if (!interactive && deletingSessionFor(s)) {
      return `<article class="card session-card session-pending-card${edge}" aria-busy="true">
        <span class="session-description">${renderSessionHeading(s, project, s.name || 'Untitled')}
        </span><span class="meta session-meta">${renderSessionTime(activity)}</span>
        <span class="session-action session-terminal-actions">${renderSessionPendingLabel('Deleting…')}</span></article>`;
    }
    const closing = !interactive && closingSessionFor(s);
    const closingPending = Boolean(closing && !closing.confirmed);
    const statusKind = interactive ? sessionActivityState(s) : '';
    const statusLabel = interactive ? (SESSION_ACTIVITY_LABELS[statusKind] || '') : '';
    const statusPill = renderSessionActivityLabel(statusLabel);
    const contents = `<span class="session-description">${renderSessionHeading(s, project, s.name || 'Untitled', renderSessionStatusIcon(statusKind, statusLabel))}
    </span><span class="meta session-meta">
      ${statusPill}
      ${renderSessionTime(activity)}
    </span>`;
    if (!interactive) {
      const canManage = canDeleteClosedSession(s);
      if (sessionDeleteMode && canManage) {
        const marked = sessionsToDelete.has(`${s.runtime}/${s.session_id}`);
        return `<article class="card session-card session-delete-card${marked ? ' session-delete-marked' : ''}${edge}">
          <button type="button" class="session-open" aria-label="Mark ${esc(s.name || 'Untitled')} for deletion"
            aria-pressed="${marked}" data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}"
            onclick="toggleSessionForDelete(this)"></button>${contents}
          <span class="session-action session-delete-check" aria-hidden="true"><span class="session-delete-sizer">Reopen</span><span class="session-checkbox">${marked ? ICON_CHECK : ''}</span></span></article>`;
      }
      let closedActions = '';
      if (canManage && !sessionDeleteMode) {
        const busy = sessionBusy(s.runtime, s.session_id);
        const canReopen = runtimeInstalled(s.runtime) && Boolean(s.directories?.length || s.cwd);
        const reopenBtn = canReopen
          ? `<button type="button" class="ghost" data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}"
              onclick="launchSession({action: 'resume', runtime: this.dataset.runtime, session_id: this.dataset.sessionId})"
              ${busy ? 'disabled' : ''}>Reopen</button>`
          : '';
        closedActions = renderSessionCardActions(s, 'continue', reopenBtn, busy);
      } else if (closingPending) {
        // Closing… takes the slot the Reopen button gets once the close is confirmed.
        closedActions = `<span class="session-action session-terminal-actions">${renderSessionPendingLabel('Closing…')}</span>`;
      }
      return `<article class="card session-card${edge}">${contents}${closedActions}</article>`;
    }
    const selected = Boolean(selectedSession?.pane) && selectedSession.pane === s.tmux_pane;
    const closeRequested = Boolean(closingSessionFor(s));
    const activeBusy = sessionBusy(s.runtime, s.session_id);
    const closeButton = s.session_id && (statusKind !== 'working' || closeRequested) ? `<button type="button" class="ghost"
      data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}" data-pane="${esc(s.tmux_pane)}"
      onclick="launchSession({action: 'close', runtime: this.dataset.runtime, session_id: this.dataset.sessionId, pane: this.dataset.pane})"
      ${activeBusy ? 'disabled' : ''}>${closeRequested ? 'Closing…' : 'Close'}</button>` : '';
    const activeActions = s.session_id
      ? renderSessionCardActions(s, 'fork', closeButton, activeBusy)
      : '';
    return `<article class="card rule-card session-card session-active-card${edge}">
      <button type="button" class="session-open" aria-label="Open ${esc(s.name || 'Untitled')}"
      data-tmux-pane="${esc(s.tmux_pane)}" data-runtime="${esc(s.runtime)}" data-project="${esc(project)}"
      data-session-id="${esc(s.session_id || '')}" aria-pressed="${selected}"
      onclick="selectActiveSession(this)"></button>${contents}${activeActions}</article>`;
  }).join('');
  const header = interactive ? ''
    : headerExtra ? `<div class="session-launch-controls"><h2 class="panel-title">${esc(title)}</h2>${headerExtra}</div>`
    : `<h2 class="panel-title">${esc(title)}</h2>`;
  return `<section class="session-section" ${interactive ? 'aria-labelledby="active-sessions-title"' : 'id="sessions-closed"'}>
    ${header}
    ${cards || `<div class="empty">${emptyHtml}</div>`}</section>`;
}

function renderReviewSessionsSection(reviews) {
  const cards = reviews.map(s => {
    const activity = s.updated_at * 1000;
    return `<article class="card session-card${projectEdgeClass(sessionProjectName(s))}"><span class="session-description">${renderSessionHeading(s, sessionProjectName(s), s.name || 'Untitled')}
      </span><span class="meta session-meta">
        <time datetime="${new Date(activity).toISOString()}" title="${esc(fmtDateTime(activity))}">${esc(fmtHumanTime(activity))}</time>
      </span></article>`;
  }).join('');
  return `<details id="sessions-reviews" class="session-section session-reviews">
    <summary class="panel-title">AI reviews (${reviews.length})</summary>
    ${cards}</details>`;
}

function renderSessionsView(app) {
  if (!document.getElementById('session-tables')) {
    app.innerHTML = `<div id="sessions-nav"></div><div id="session-launch">
        <h2 id="new-session-title" class="panel-title session-new-title">New session</h2>
        <form id="new-session-form" class="card session-launch-form" aria-labelledby="new-session-title"
          onsubmit="submitNewSession(event)">
          <input type="hidden" id="new-session-project-id" name="project_id" value="">
          <div class="session-launch-options">
            <div class="session-launch-agents" role="group" aria-label="Agent"
              onchange="prefSet(NEW_SESSION_RUNTIME_KEY, event.target.value); updateFileButtons()">
              ${renderAgentPresetInputs()}
            </div>
          </div>
          <div id="new-session-agent-status" class="meta" role="status" hidden></div>
          <div id="new-session-continue-pill" class="session-continue-row" hidden></div>
          <div class="session-new-prompt-wrap">
            <textarea id="new-session-prompt" class="session-prompt" name="prompt" aria-label="Initial prompt"
              placeholder="Initial prompt" maxlength="8000" rows="1" enterkeyhint="send"
              onkeydown="handleSessionPromptKey(event)" oninput="handleNewSessionPromptInput(this)"></textarea>
            ${renderFileButton('new-session-prompt')}
            <button id="new-session-create-btn" type="submit" class="session-create-btn">Create</button>
          </div>
        </form>
        <output id="session-list-status" class="meta" role="status"></output>
        <div class="session-launch-controls">
          <h2 id="active-sessions-title" class="panel-title">Active sessions</h2>
          <button id="sessions-grid-open" type="button" class="ghost icon-btn session-grid-open"
            onclick="toggleSessionsGrid()" title="Preview all" aria-label="Preview all" aria-pressed="false">${ICON_GRID}</button>
        </div>
      </div>
      <section id="session-grid" aria-label="Active sessions preview" hidden>
        <div class="session-grid-body"></div>
      </section>
      <div id="session-tables"></div>
      <section id="session-terminal" aria-labelledby="session-terminal-title" hidden>
        <div class="session-terminal-bar">
          <button id="session-terminal-close" type="button" class="ghost" aria-label="Back to sessions" onclick="closeSessionTerminal()">‹</button>
          <div id="session-terminal-identity" class="session-identity"></div>
          <h2 id="session-terminal-title" class="panel-title"></h2>
          <div class="session-terminal-actions">
            <button id="session-copy-done-top" type="button" class="ghost" onclick="toggleSessionCopyMode()" title="Leave copy mode">Done</button>
            <button id="session-attachments" type="button" class="ghost icon-btn" onclick="openAttachments()" hidden>${ICON_PAPERCLIP}<span></span></button>
            <button id="session-terminate" type="button" class="ghost" onclick="closeSelectedSession()" hidden>Close</button>
            <div id="session-terminal-overflow" class="session-overflow">
              <button type="button" class="ghost icon-btn session-overflow-toggle"
                data-overflow-key="terminal" aria-haspopup="menu" aria-expanded="false"
                aria-label="More session actions" title="More actions"
                onclick="toggleSessionOverflow(this, event)">${ICON_MORE}</button>
              <div class="session-overflow-menu" role="menu" hidden>
                <button id="session-copy-mode-item" type="button" role="menuitem" title="Select text to copy"
                  onclick="closeSessionOverflow(); toggleSessionCopyMode()">Select</button>
                <button id="session-ttyd" type="button" role="menuitem"
                  onclick="closeSessionOverflow(); openSessionTtyd(event)">Start ttyd <span aria-hidden="true">↗</span></button>
                <button id="session-fork-item" type="button" role="menuitem" onclick="forkSelectedSession()">Fork in…</button>
              </div>
            </div>
          </div>
        </div>
        <div class="session-terminal-content"></div>
      </section>`;
    initNewSessionForm();
  }
  const overlayOpen = Boolean(selectedSession);
  document.getElementById('session-launch').hidden = overlayOpen;
  const awaitingRoute = sessionFromPath() && !selectedSession;
  const inactiveRoute = awaitingRoute && sessionReport?.reported_at;
  const routeStatus = awaitingRoute
    ? (inactiveRoute ? 'This session is not active in tmux.' : 'Waiting for the session list…') : '';
  const listStatus = document.getElementById('session-list-status');
  listStatus.textContent = sessionActionError || routeStatus;
  listStatus.classList.toggle('text-danger', Boolean(sessionActionError || inactiveRoute));
  renderNewSessionProjects();
  const gridToggle = document.getElementById('sessions-grid-open');
  gridToggle.setAttribute('aria-pressed', String(sessionGridOpen));
  gridToggle.title = sessionGridOpen ? 'Show session list' : 'Preview all';
  gridToggle.setAttribute('aria-label', gridToggle.title);
  const tables = document.getElementById('session-tables');
  tables.hidden = overlayOpen;
  const markup = renderSessions(sessionGridOpen);
  if (tables.sessionMarkup !== markup) {
    const focusedPane = document.activeElement?.closest('[data-tmux-pane]')?.dataset.tmuxPane;
    const focusedDeleteToggle = document.activeElement?.classList.contains('session-delete-toggle');
    const reviewsOpen = Boolean(tables.querySelector('.session-reviews')?.open);
    tables.innerHTML = markup;
    tables.sessionMarkup = markup;
    if (reviewsOpen) {
      const details = tables.querySelector('.session-reviews');
      if (details) details.open = true;
    }
    if (focusedPane) {
      tables.querySelector(`.session-open[data-tmux-pane="${CSS.escape(focusedPane)}"]`)?.focus();
    } else if (focusedDeleteToggle) {
      tables.querySelector('.session-delete-toggle')?.focus({ preventScroll: true });
    }
  }
  renderSessionsNav(overlayOpen);
  const grid = document.getElementById('session-grid');
  const showGrid = sessionGridOpen && !selectedSession;
  grid.hidden = !showGrid;
  if (showGrid) {
    renderSessionsGrid(grid);
  } else if (sessionGridState) {
    stopSessionsGrid();
    grid.querySelector('.session-grid-body').replaceChildren();
  }
  const terminal = document.getElementById('session-terminal');
  const opening = selectedSession && terminal.sessionSelection !== selectedSession;
  terminal.hidden = !selectedSession;
  const content = terminal.querySelector('.session-terminal-content');
  if (!selectedSession) {
    content.replaceChildren();
    terminal.sessionSelection = undefined;
    return;
  }
  const closeTermBtn = document.getElementById('session-terminal-close');
  const backLabel = selectedSession.returnToGrid ? 'Back to all sessions' : 'Back to sessions';
  closeTermBtn.setAttribute('aria-label', backLabel);
  closeTermBtn.title = backLabel;
  const { label, runtime, project, pane } = selectedSession;
  const closed = Boolean(selectedSession.closed);
  const reopening = Boolean(selectedSession.pending || selectedSession.reopening);
  const session = pane && !closed ? sessionReport?.sessions?.find(s => s.tmux_pane === pane && s.runtime === runtime) : null;
  const status = reopening ? 'pending' : (closed ? 'closed' : (session ? sessionActivityState(session) : ''));
  const statusLabel = reopening ? 'Reopening…' : (closed ? 'Closed' : SESSION_ACTIVITY_LABELS[status]);
  const title = document.getElementById('session-terminal-title');
  const heading = renderSessionTitle(label, renderSessionStatusIcon(status, statusLabel));
  if (title.sessionHeading !== heading) {
    title.innerHTML = heading;
    title.sessionHeading = heading;
  }
  const identity = document.getElementById('session-terminal-identity');
  const details = renderSessionIdentity(
    session || { runtime, metadata: selectedSession.metadata },
    (session ? sessionProjectName(session) : '') || project,
    true,
  );
  if (identity.sessionDetails !== details) {
    identity.innerHTML = details;
    identity.sessionDetails = details;
  }
  const sessionId = session?.session_id || selectedSession.sessionId;
  const closeRequested = Boolean(closingSessionFor({ runtime, session_id: sessionId }));
  const canClose = Boolean(pane && sessionId && (status !== 'working' || closeRequested));
  const termBusy = sessionBusy(runtime, sessionId);
  const terminateBtn = document.getElementById('session-terminate');
  // A session that ended outside the UI swaps Close for Reopen.
  const canReopen = Boolean(sessionId) && runtimeInstalled(runtime);
  terminateBtn.hidden = closed ? !canReopen : !canClose;
  terminateBtn.disabled = termBusy || reopening;
  terminateBtn.textContent = closed ? (reopening ? 'Reopening…' : 'Reopen') : (closeRequested ? 'Closing…' : 'Close');
  terminal.classList.toggle('session-closed', closed);
  const promptField = document.getElementById('session-input');
  if (promptField) {
    promptField.placeholder = closed ? (canReopen ? 'Session closed · type to reopen' : 'Session closed · its agent is not installed') : '↲ to send · Shift+↲ for a new line';
    if (closed) promptField.disabled = reopening || !canReopen;
  }
  updateAttachmentsButton();
  const ttydBtn = document.getElementById('session-ttyd');
  // A closed session has no pane for ttyd to attach to; reopening brings the item back.
  ttydBtn.hidden = closed;
  ttydBtn.disabled = !pane || closed;
  const forkItem = document.getElementById('session-fork-item');
  forkItem.hidden = !sessionId;
  // As on the session cards: a running session forks, a closed one continues.
  forkItem.textContent = closed ? 'Continue in…' : 'Fork in…';
  // Select and ttyd stay usable while the session is busy; only Fork waits.
  forkItem.disabled = termBusy;
  // Copy mode swaps the bar's actions and the prompt for its own buttons (see the CSS).
  terminal.classList.toggle('copy-mode', Boolean(selectedSession.copyMode));
  if (opening) {
    terminal.sessionSelection = selectedSession;
    terminal.style.removeProperty('--preview-grid-width');
    content.innerHTML = `<p id="session-preview-status" class="session-terminal-status" role="status">${selectedSession.pending ? 'Reopening session…' : 'Loading terminal preview…'}</p>
        <p id="session-share-status" class="session-terminal-status" role="status"></p>
        <div id="session-preview" class="session-preview" aria-label="Terminal screen"></div>
        <form class="session-input" onsubmit="submitSessionInput(event)">
          <textarea id="session-input" class="session-prompt" rows="1" aria-label="Terminal input"
            placeholder="↲ to send · Shift+↲ for a new line"
            onkeydown="handleSessionPromptKey(event)" oninput="resizeSessionInput(this)"
            maxlength="1024" autocomplete="off" autocapitalize="off" spellcheck="false" enterkeyhint="send" disabled></textarea>
          ${renderFileButton('session-input')}
          <div class="session-keys">
            <button type="button" class="session-key-wide" onclick="sendSessionInput({ key: 'TabOnly' })" title="Tab" aria-label="Send Tab">Tab</button>
            <button type="button" class="session-key-glyph" onclick="sendSessionInput({ text: '' })" title="Enter" aria-label="Send Enter"><svg class="key-glyph" viewBox="0 0 10 12" aria-hidden="true"><path d="M8.5 0.75V8.5H1.5M4.5 5.5L1.5 8.5L4.5 11.5"/></svg></button>
            <button type="button" class="session-key-wide" onclick="sendSessionInput({ key: 'Escape' })" title="Escape (Shift+Esc)" aria-label="Send Escape">Esc</button>
            <button type="button" onclick="sendSessionInput({ key: 'Up' })" title="Up (Shift+↑)" aria-label="Send Up">↑</button>
            <button type="button" onclick="sendSessionInput({ key: 'Down' })" title="Down (Shift+↓)" aria-label="Send Down">↓</button>
            <button type="button" onclick="sendSessionInput({ key: 'BSpace' })" title="16× Backspace (Shift+Backspace)" aria-label="Send 16 backspaces">⌫</button>
          </div>
          <button type="button" class="session-reopen-key" onclick="reopenClosedSession('')">Reopen</button>
          <div class="session-copy-actions">
            <button type="button" class="ghost" onclick="selectAllSessionCopy()">Select all</button>
            <button type="button" class="ghost" onclick="copySessionCopy(this)" title="Copy the selection, or everything when nothing is selected">Copy</button>
            <button type="button" class="ghost" onclick="toggleSessionCopyMode()" title="Leave copy mode">Done</button>
          </div>
        </form>`;
    updateFileButtons();
    const draft = takeSessionDraft(selectedSession);
    if (draft) {
      const field = document.getElementById('session-input');
      field.value = draft;
      resizeSessionInput(field);
    }
    document.getElementById('session-terminal-close').focus({ preventScroll: true });
  }
}

function forkSelectedSession() {
  if (!selectedSession) return;
  const { runtime, pane, hostname, closed } = selectedSession;
  const mode = closed ? 'continue' : 'fork';
  const session = pane && !closed ? sessionReport?.sessions?.find(
    s => s.tmux_pane === pane && s.runtime === runtime && (!hostname || s.hostname === hostname)
  ) : null;
  const sessionId = session?.session_id || selectedSession.sessionId;
  if (!sessionId || sessionBusy(runtime, sessionId)) return;
  closeSessionOverflow();
  const fallback = {
    runtime,
    session_id: sessionId,
    name: selectedSession.label,
    metadata: selectedSession.project ? { project: selectedSession.project } : {},
    tmux_pane: closed ? null : pane,
  };
  clearSessionSelection();
  restoreSessionsView();
  setSessionPath();
  render();
  startContinueOrForkSession(session || fallback, mode);
}

function closeSelectedSession() {
  if (selectedSession?.closed) {
    reopenClosedSession(document.getElementById('session-input')?.value || '');
    return;
  }
  if (!selectedSession?.pane) return;
  closeSessionOverflow();
  const { runtime, pane } = selectedSession;
  const session = sessionReport?.sessions?.find(s => s.tmux_pane === pane && s.runtime === runtime);
  const sessionId = session?.session_id || selectedSession.sessionId;
  if (!sessionId || sessionBusy(runtime, sessionId)) return;
  clearSessionSelection();
  restoreSessionsView();
  setSessionPath();
  launchSession({ action: 'close', runtime, session_id: sessionId, pane });
}

function closeSessionTerminal() {
  closeSessionOverflow();
  const pane = selectedSession.pane;
  clearSessionSelection();
  restoreSessionsView();
  setSessionPath();
  render();
  if (!pane) return;
  const scope = sessionGridOpen ? '#session-grid ' : '';
  document.querySelector(`${scope}.session-open[data-tmux-pane="${CSS.escape(pane)}"]`)?.focus({ preventScroll: Boolean(scope) });
}

const tmuxShortcutKeys = new Map([
  ['Escape', 'Escape'], ['ArrowUp', 'Up'], ['ArrowDown', 'Down'],
  ['ArrowLeft', 'Left'], ['ArrowRight', 'Right'], ['Backspace', 'BSpace'],
]);
// The agent flag that says a key can be sent; keys not listed are arrows.

document.addEventListener('keydown', event => {
  if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.altKey || event.metaKey
      || activeTab !== 'sessions') return;
  // Escape closes only the dialog over the session.
  if (!selectedSession || document.querySelector('dialog[open]')) return;
  if (!event.shiftKey && event.key === 'Escape') {
    event.preventDefault();
    closeSessionTerminal();
  } else if (event.shiftKey && event.target.closest?.('#session-terminal')) {
    const key = tmuxShortcutKeys.get(event.key);
    if (!key) return;
    // Terminal shortcuts apply only to an empty prompt, so editing keeps native keys.
    if (event.target.id === 'session-input' && event.target.value) return;
    // Each Shift+Backspace erases a whole chunk in tmux; holding it must not repeat that.
    if (key === 'BSpace' && event.repeat) return;
    event.preventDefault();
    sendSessionInput({ key });
  }
}, true);

let queueCollapsedManual = false;
let suppressQueueClickUntil = 0;

// Any text field outside the approval panel (terminal input, new-session
// prompt, directory, …) counts as typing: an arriving request then only
// shows the bar instead of covering the field.
const NON_TEXT_INPUT_TYPES = new Set(['button', 'checkbox', 'color', 'file', 'hidden', 'image', 'radio', 'range', 'reset', 'submit']);
function isTypingField(el) {
  if (!el || el.nodeType !== 1 || el.closest('#queue-panel, .xterm')) return false;
  if (el.matches('textarea')) return !el.readOnly && !el.disabled;
  if (el.matches('input')) return !NON_TEXT_INPUT_TYPES.has(el.type) && !el.readOnly && !el.disabled;
  return el.isContentEditable;
}

function syncQueueCollapsed(focusedOverride) {
  const body = document.body;
  const hasQueue = body.classList.contains('has-queue');
  const focused = Boolean(focusedOverride ?? isTypingField(document.activeElement));
  const collapsed = hasQueue && (focused || queueCollapsedManual);
  body.classList.toggle('queue-collapsed', collapsed);
  const queueContent = document.getElementById('queue-content');
  if (queueContent) queueContent.inert = collapsed;
  document.getElementById('queue-toggle').setAttribute('aria-expanded', String(!collapsed));
  document.getElementById('queue-title').title = hasQueue ? (collapsed ? 'Show request' : 'Hide request') : '';
}

function toggleQueueCollapse() {
  const body = document.body;
  if (!body.classList.contains('has-queue')) return;
  if (body.classList.contains('queue-collapsed') || Date.now() < suppressQueueClickUntil) {
    queueCollapsedManual = false;
    if (isTypingField(document.activeElement)) document.activeElement.blur();
    syncQueueCollapsed(false);
    return;
  }
  queueCollapsedManual = true;
  syncQueueCollapsed();
}

document.getElementById('queue-panel').addEventListener('click', event => {
  if (event.target.closest('.queue-controls')) return;
  if (event.target.closest('#queue-title') || document.body.classList.contains('queue-collapsed')) {
    toggleQueueCollapse();
  }
});
document.getElementById('queue-toggle').addEventListener('keydown', event => {
  if (event.key !== 'Enter' && event.key !== ' ') return;
  event.preventDefault();
  toggleQueueCollapse();
});
document.addEventListener('focusin', event => {
  if (isTypingField(event.target)) syncQueueCollapsed(true);
});
document.addEventListener('focusout', event => {
  // Moving between fields (e.g. directory → prompt) keeps the bar collapsed.
  if (isTypingField(event.target) && !isTypingField(event.relatedTarget)) {
    if (document.body.classList.contains('has-queue')) suppressQueueClickUntil = Date.now() + 300;
    syncQueueCollapsed(false);
  }
});
document.getElementById('queue-content').addEventListener('click', event => {
  if (Date.now() < suppressQueueClickUntil) {
    event.preventDefault();
    event.stopPropagation();
  }
}, true);

function renderApprovalQueue(pendingCount) {
  if (queueDeciding) return;
  const queueContent = document.getElementById('queue-content');
  queueContent.hidden = pendingCount === 0;
  document.body.classList.toggle('has-queue', pendingCount > 0);
  document.getElementById('queue-collapse').hidden = pendingCount === 0;
  if (pendingCount === 0) queueCollapsedManual = false;
  syncQueueCollapsed();
  document.getElementById('queue-label').textContent = pendingCount ? 'Approval Request' : 'Nothing to review';
  const cards = renderQueue();
  const idx = currentQueueIndex(cards);
  const nav = document.getElementById('queue-nav');
  nav.hidden = cards.length === 0;
  document.getElementById('queue-pos').textContent = cards.length ? (idx + 1) + '/' + cards.length : '';
  document.getElementById('queue-prev').disabled = idx <= 0;
  document.getElementById('queue-next').disabled = idx >= cards.length - 1;
  const markup = cards.length ? cards[idx].html : '';
  syncAutoCurrent(cards[idx]);
  // Drafts of cards that are only hidden (not decided) must survive.
  const liveInputIds = new Set(cards.flatMap(c => [c.inputId, c.ruleReasonId, c.ruleTextId]));
  const liveBars = new Set(cards.map(c => c.barKey));
  for (const kept of [denyModes, freeFormModes, ruleScopes]) {
    for (const key of kept.keys()) {
      if (!liveBars.has(key)) kept.delete(key);
    }
  }
  if (markup !== queueMarkup) {
    const focused = document.activeElement;
    const drafts = 'input.reason, textarea.rule-text';
    const selection = queueContent.contains(focused) && focused.matches(drafts)
      ? {id: focused.id, start: focused.selectionStart, end: focused.selectionEnd, direction: focused.selectionDirection}
      : null;
    for (const input of queueContent.querySelectorAll(drafts)) {
      reasonDrafts.set(input.id, input.value);
    }
    const sameCard = queueContent.dataset.key === (queueKey || '');
    const details = queueContent.querySelector('.queue-request-details');
    const scrollTop = sameCard ? details?.scrollTop || 0 : 0;
    queueContent.innerHTML = markup;
    updateAutoCounts();
    queueContent.dataset.key = queueKey || '';
    const remaining = liveInputIds;
    for (const input of queueContent.querySelectorAll(drafts)) {
      let value = reasonDrafts.get(input.id) ?? '';
      // Pre-fill the reviewer's deny reason once per review result unless the
      // user already typed something; afterwards it is an ordinary draft.
      const suggested = input.dataset.suggested || '';
      if (suggested && seededReasons.get(input.id) !== suggested) {
        seededReasons.set(input.id, suggested);
        if (!value) value = suggested;
      }
      input.value = value;
    }
    for (const key of reasonDrafts.keys()) {
      if (!remaining.has(key)) reasonDrafts.delete(key);
    }
    for (const key of seededReasons.keys()) {
      if (!remaining.has(key)) seededReasons.delete(key);
    }
    if (selection) {
      const input = document.getElementById(selection.id);
      if (input) {
        input.focus({preventScroll: true});
        input.setSelectionRange(selection.start, selection.end, selection.direction);
      }
    }
    const nextDetails = queueContent.querySelector('.queue-request-details');
    if (nextDetails) {
      nextDetails.scrollTop = scrollTop;
      if (sameCard && details && focused === details) nextDetails.focus({preventScroll: true});
    }
    queueMarkup = markup;
    checkRuleText();
  }
}

let projectFormOpen = false;
let editingProjectId = null;
let projectFormRepos = [];
// Those of them to create on GitHub on Save.
let projectFormNewRepos = new Set();
let projectFormSaving = false;
// Whether the field for another repository is open; without any repository it always shows.
let projectRepoInputOpen = false;
let knownHosts = [];
// Hosts whose agent reported within the last couple of minutes (green dot).
let activeHosts = [];
let defaultKnownHost = '';
// The managed VM's host: the only one repositories can be cloned on.
let vmKnownHost = '';
let projectHostMenuOpen = false;
let projectHostActiveIndex = -1;
let projectRepoSuggestions = [];
let projectRepoSuggestionIndex = -1;

function sortRepos(repos) {
  return (Array.isArray(repos) ? repos : []).slice()
    .sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
}

function projectFormOnVm() {
  const host = vmKnownHost || (vmStatus?.state === 'ready' ? vmStatus.hostname : '');
  return Boolean(host) && document.getElementById('project-host-select')?.value === host;
}

// GitHub names are case-insensitive.
function hasRepo(repos, repo) {
  return repos.some(r => r.toLowerCase() === repo.toLowerCase());
}

function findVmRepo(repo) {
  return (vmRepos?.repos || []).find(r => r.repo.toLowerCase() === repo.toLowerCase());
}

function repoDirectory(repo) {
  return '~/git/' + repo;
}

const REPO_NAME_RE = /^(?!\.{1,2}[/])[A-Za-z0-9._-]+[/](?!\.{1,2}$)[A-Za-z0-9._-]+$/;
const REPO_STATE_LABELS = { cloned: 'cloned', cloning: 'cloning…', failed: 'clone failed', pending: 'not cloned' };

// Repositories matching the typed text: the VM's own first, then the rest of the GitHub account.
function matchProjectRepos(rawValue) {
  const onVm = projectFormOnVm();
  const typed = String(rawValue || '').trim();
  const q = typed.toLowerCase();
  const added = vmRepos?.repos || [];
  const known = new Set(added.map(r => r.repo.toLowerCase()));
  const items = added.map(r => ({
    repo: r.repo, hint: onVm ? REPO_STATE_LABELS[r.state] || '' : repoDirectory(r.repo),
  }));
  if (vmStatus?.state === 'ready') {
    for (const repo of vmGithubRepos) {
      if (known.has(repo.toLowerCase())) continue;
      known.add(repo.toLowerCase());
      items.push({ repo, hint: onVm ? '' : repoDirectory(repo) });
    }
  }
  const found = items
    .filter(item => item.repo.toLowerCase().includes(q) && !hasRepo(projectFormRepos, item.repo))
    .slice(0, 30);
  const login = vmAuth?.gh?.login;
  const name = typed.includes('/') || !login ? typed : login + '/' + typed;
  // Offered only once the account's repositories are known, so an existing one is not offered as new.
  if (onVm && typed && vmGithubReposLoaded && vmStatus?.state === 'ready'
      && REPO_NAME_RE.test(name) && !known.has(name.toLowerCase())) {
    found.push({ repo: name, create: true, hint: 'create private repository' });
  }
  return found;
}

// The host, the VM's repositories or the GitHub list changed under the open form.
function updateProjectRepoField() {
  const input = document.getElementById('project-repo-input');
  if (!input) return;
  renderProjectFormRepos();
  if (document.activeElement === input && projectRepoSuggestionIndex < 0) showProjectRepoSuggestions();
}

function setProjectFormError(message) {
  const errEl = document.getElementById('project-form-error');
  if (errEl) errEl.textContent = message;
}

// Adds a repository to the form. Cloning or creating it waits for Save.
function addProjectRepo(repo, create = false) {
  if (!hasRepo(projectFormRepos, repo)) {
    projectFormRepos = sortRepos([...projectFormRepos, repo]);
    if (create) projectFormNewRepos.add(repo);
  }
  projectRepoInputOpen = false;
  const nameInput = document.getElementById('project-name-input');
  if (!editingProjectId && nameInput && !nameInput.value.trim()) nameInput.value = repo.split('/')[1];
  setProjectFormError('');
  renderProjectFormRepos();
}

// Creates and clones the form's repositories the VM does not have; returns an error message, or ''.
async function saveProjectFormRepos() {
  if (!projectFormOnVm()) {
    // Other hosts are expected to have their clones already.
    return projectFormNewRepos.size
      ? 'Repositories can only be created in the VM. Pick its host or remove the new ones.' : '';
  }
  const post = async (action, body) => {
    const res = await fetch('/api/ui/vm/repos/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', ...body }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || 'Could not add the repository.');
    applyVmRepos(data);
    return data;
  };
  try {
    for (const repo of [...projectFormNewRepos]) {
      const { created } = await post('create', { repo });
      vmGithubReposLoaded = false;
      // Created and cloning: saving again after a later error must not create it twice.
      projectFormNewRepos.delete(repo);
      projectFormRepos = projectFormRepos.map(r => r === repo ? created : r);
    }
    const missing = projectFormRepos.filter(repo => !findVmRepo(repo));
    if (missing.length) await post('add', { repos: missing });
    // The directory is named as on the VM's list, whatever case was typed here.
    projectFormRepos = projectFormRepos.map(repo => findVmRepo(repo)?.repo || repo);
  } catch (error) {
    return error?.message || String(error);
  }
  return '';
}

function clearProjectRepoSuggestions() {
  projectRepoSuggestions = [];
  projectRepoSuggestionIndex = -1;
  renderProjectRepoSuggestions();
}

function renderProjectRepoSuggestions() {
  const list = document.getElementById('project-repo-suggestions');
  const input = document.getElementById('project-repo-input');
  if (!list || !input) return;
  if (!projectRepoSuggestions.length) {
    list.hidden = true;
    list.replaceChildren();
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
    return;
  }
  list.innerHTML = projectRepoSuggestions.map((item, index) => {
    const active = index === projectRepoSuggestionIndex;
    return `<li id="project-repo-opt-${index}" role="option" class="${active ? 'active' : ''}"
      aria-selected="${active}" onmousedown="event.preventDefault()"
      onclick="applyProjectRepoSuggestion(${index})">${esc(item.repo)}<span class="repo-state">${esc(item.hint)}</span></li>`;
  }).join('');
  list.hidden = false;
  input.setAttribute('aria-expanded', 'true');
  if (projectRepoSuggestionIndex >= 0) {
    const activeId = `project-repo-opt-${projectRepoSuggestionIndex}`;
    input.setAttribute('aria-activedescendant', activeId);
    document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' });
  } else {
    input.removeAttribute('aria-activedescendant');
  }
}

function showProjectRepoSuggestions() {
  const input = document.getElementById('project-repo-input');
  if (!projectFormOpen || !input) return;
  projectRepoSuggestions = matchProjectRepos(input.value);
  projectRepoSuggestionIndex = -1;
  renderProjectRepoSuggestions();
}

function applyProjectRepoSuggestion(index) {
  const item = projectRepoSuggestions[index];
  const input = document.getElementById('project-repo-input');
  if (!item || !input) return;
  addProjectRepo(item.repo, item.create);
  input.value = '';
  clearProjectRepoSuggestions();
  document.getElementById('project-repo-more')?.focus();
}

function handleProjectRepoFocus() {
  ensureGithubReposLoaded();
  showProjectRepoSuggestions();
}

function handleProjectRepoKey(event) {
  if (event.isComposing || event.keyCode === 229) return;
  const input = event.currentTarget;
  const count = projectRepoSuggestions.length;
  if (event.key === 'ArrowDown') {
    if (!count) {
      showProjectRepoSuggestions();
      return;
    }
    event.preventDefault();
    projectRepoSuggestionIndex = (projectRepoSuggestionIndex + 1) % count;
    renderProjectRepoSuggestions();
  } else if (event.key === 'ArrowUp') {
    if (!count) return;
    event.preventDefault();
    projectRepoSuggestionIndex = projectRepoSuggestionIndex <= 0 ? count - 1 : projectRepoSuggestionIndex - 1;
    renderProjectRepoSuggestions();
  } else if (event.key === 'Tab' && count) {
    // Tab completes typed text; it neither picks from the untyped list nor creates a repository.
    if (projectRepoSuggestionIndex < 0 && (!input.value.trim() || projectRepoSuggestions[0].create)) return;
    event.preventDefault();
    applyProjectRepoSuggestion(Math.max(0, projectRepoSuggestionIndex));
  } else if (event.key === 'Enter') {
    event.preventDefault();
    if (count && projectRepoSuggestionIndex >= 0) {
      applyProjectRepoSuggestion(projectRepoSuggestionIndex);
    } else if (input.value.trim()) {
      addProjectRepoFromInput();
    }
  } else if (event.key === 'Escape' && count) {
    event.preventDefault();
    clearProjectRepoSuggestions();
  }
}

function renderProjectFormRepos() {
  const list = document.getElementById('project-repo-list');
  if (!list) return;
  const onVm = projectFormOnVm();
  list.innerHTML = projectFormRepos.map((repo, index) => {
    const added = onVm ? findVmRepo(repo) : null;
    const status = projectFormNewRepos.has(repo) ? 'create on save'
      : (added && vmRepos.vm_ready && REPO_STATE_LABELS[added.state]) || '';
    const failed = added?.state === 'failed';
    return `
    <span class="project-dir-chip" title="${esc([repoDirectory(repo), failed && added.error].filter(Boolean).join(' · '))}">
      <span>${esc(repo)}</span>
      ${status ? `<span class="repo-state${failed ? ' failed' : ''}">${esc(status)}</span>` : ''}
      <button type="button" onclick="removeProjectRepo(${index})" title="Remove from project" aria-label="Remove ${esc(repo)}">×</button>
    </span>`;
  }).join('');
  const inputShown = projectRepoInputOpen || !projectFormRepos.length;
  document.getElementById('project-repo-add-row').hidden = !inputShown;
  document.getElementById('project-repo-more').hidden = inputShown;
}

function openProjectRepoInput() {
  projectRepoInputOpen = true;
  renderProjectFormRepos();
  document.getElementById('project-repo-input')?.focus();
}

// Returns false, with a message in the form, when the text does not name a repository.
function addProjectRepoFromInput() {
  const input = document.getElementById('project-repo-input');
  const typed = input?.value.trim();
  if (!typed) return true;
  const key = typed.toLowerCase();
  const known = matchProjectRepos(typed).filter(item => !item.create);
  const named = known.filter(item => item.repo.split('/')[1].toLowerCase() === key);
  const repo = known.find(item => item.repo.toLowerCase() === key)?.repo
    || (named.length === 1 ? named[0].repo : REPO_NAME_RE.test(typed) ? typed : '');
  if (!repo) {
    setProjectFormError('Enter a repository as owner/name.');
    return false;
  }
  addProjectRepo(repo);
  input.value = '';
  clearProjectRepoSuggestions();
  document.getElementById('project-repo-more')?.focus();
  return true;
}

function removeProjectRepo(index) {
  const [repo] = projectFormRepos.splice(index, 1);
  projectFormNewRepos.delete(repo);
  renderProjectFormRepos();
}

const PROJECT_COLOR_NAMES = ['Green', 'Teal', 'Blue', 'Indigo', 'Purple', 'Pink', 'Red', 'Orange', 'Amber', 'Lime'];

// A new project starts on a random color.
let projectFormDefaultColor = null;

function renderProjectColorPicker(project) {
  const chosen = project ? project.color : projectFormDefaultColor;
  const lotteryColors = project ? null : new Set(leastUsedProjectColors());
  const swatch = (i, label) => {
    const lotteryClass = lotteryColors && !lotteryColors.has(i) ? ' not-in-random-draw' : '';
    return `<label class="project-color-option${lotteryClass}" title="${esc(label)}"><input type="radio" name="color" value="${i}"${chosen === i ? ' checked' : ''}><span class="project-color-swatch project-color-${i}" aria-label="${esc(label)}"></span></label>`;
  };
  return `
        <div class="project-field">
          <span class="project-field-label">Color</span>
          <div class="project-color-picker" role="radiogroup" aria-label="Project color">
            ${PROJECT_COLOR_NAMES.map((label, i) => swatch(i, label)).join('')}
          </div>
        </div>`;
}

function projectHostChoices(selected) {
  const vmHost = vmKnownHost || (vmStatus?.state === 'ready' ? vmStatus.hostname : '');
  return Array.from(new Set([
    ...(Array.isArray(knownHosts) ? knownHosts : []),
    ...(vmHost ? [vmHost] : []),
    ...(selected ? [selected] : []),
  ])).sort().sort((a, b) => activeHosts.includes(b) - activeHosts.includes(a));
}

// With a single host there is nothing to pick, so the project form hides the field.
function isOnlyProjectHost(hostname) {
  return Boolean(hostname) && projectHostChoices(hostname).length === 1;
}

function renderProjectHostButtonContent(selected) {
  if (!selected) {
    return '<span class="project-host-placeholder">Select host…</span>';
  }
  const online = activeHosts.includes(selected);
  return `<i class="project-host-dot${online ? ' online' : ''}" aria-hidden="true"></i><span>${esc(selected)}</span>`;
}

function renderProjectHostMenuItems(selected) {
  const options = projectHostChoices(selected);
  if (!options.length) {
    return '<li class="project-host-empty" role="presentation">No hosts available</li>';
  }
  return options.map((h, index) => {
    const isSelected = selected === h;
    const isActive = index === projectHostActiveIndex;
    const online = activeHosts.includes(h);
    const cls = [isSelected ? 'selected' : '', isActive ? 'active' : ''].filter(Boolean).join(' ');
    return `<li id="project-host-opt-${index}" role="option" class="${cls}" aria-selected="${isSelected}"
      data-host="${esc(h)}" onmousedown="event.preventDefault()"
      onclick="selectProjectHost(this.dataset.host)">
      <span class="project-host-item-main"><i class="project-host-dot${online ? ' online' : ''}" aria-hidden="true"></i><span>${esc(h)}</span></span>
      <span class="project-host-check" aria-hidden="true">${isSelected ? '✓' : ''}</span>
    </li>`;
  }).join('');
}

function syncProjectHostPicker(selected) {
  const field = document.getElementById('project-host-field');
  if (field) field.hidden = isOnlyProjectHost(selected);
  const valEl = document.getElementById('project-host-val');
  const menu = document.getElementById('project-host-menu');
  const btn = document.getElementById('project-host-btn');
  if (valEl) valEl.innerHTML = renderProjectHostButtonContent(selected);
  if (menu) menu.innerHTML = renderProjectHostMenuItems(selected);
  if (btn && projectHostMenuOpen && projectHostActiveIndex >= 0) {
    const activeId = `project-host-opt-${projectHostActiveIndex}`;
    btn.setAttribute('aria-activedescendant', activeId);
    document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' });
  } else if (btn) {
    btn.removeAttribute('aria-activedescendant');
  }
}

function closeProjectHostMenu() {
  projectHostMenuOpen = false;
  projectHostActiveIndex = -1;
  const combo = document.getElementById('project-host-combo');
  const menu = document.getElementById('project-host-menu');
  const btn = document.getElementById('project-host-btn');
  if (combo) combo.classList.remove('open');
  if (menu) menu.hidden = true;
  if (btn) {
    btn.setAttribute('aria-expanded', 'false');
    btn.removeAttribute('aria-activedescendant');
  }
}

function openProjectHostMenu() {
  const combo = document.getElementById('project-host-combo');
  const menu = document.getElementById('project-host-menu');
  const btn = document.getElementById('project-host-btn');
  const hidden = document.getElementById('project-host-select');
  if (!combo || !menu || !btn || !hidden) return;
  const current = hidden.value;
  const options = projectHostChoices(current);
  projectHostMenuOpen = true;
  projectHostActiveIndex = options.length ? Math.max(0, options.indexOf(current)) : -1;
  syncProjectHostPicker(current);
  combo.classList.add('open');
  menu.hidden = false;
  btn.setAttribute('aria-expanded', 'true');
}

function toggleProjectHostMenu() {
  if (projectHostMenuOpen) {
    closeProjectHostMenu();
  } else {
    openProjectHostMenu();
  }
}

function selectProjectHost(hostname) {
  const hidden = document.getElementById('project-host-select');
  if (!hidden) return;
  const changed = hidden.value !== hostname;
  hidden.value = hostname;
  closeProjectHostMenu();
  syncProjectHostPicker(hostname);
  if (changed) {
    clearProjectRepoSuggestions();
    updateProjectRepoField();
  }
  document.getElementById('project-host-btn')?.focus();
}

function handleProjectHostKey(event) {
  const hidden = document.getElementById('project-host-select');
  const current = hidden?.value || '';
  const options = projectHostChoices(current);
  if (event.key === 'ArrowDown') {
    event.preventDefault();
    if (!projectHostMenuOpen) {
      openProjectHostMenu();
    } else if (options.length) {
      projectHostActiveIndex = (projectHostActiveIndex + 1) % options.length;
      syncProjectHostPicker(current);
    }
    return;
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault();
    if (!projectHostMenuOpen) {
      openProjectHostMenu();
    } else if (options.length) {
      projectHostActiveIndex = (projectHostActiveIndex - 1 + options.length) % options.length;
      syncProjectHostPicker(current);
    }
    return;
  }
  if (event.key === 'Enter' || event.key === ' ') {
    if (projectHostMenuOpen) {
      event.preventDefault();
      if (projectHostActiveIndex >= 0 && projectHostActiveIndex < options.length) {
        selectProjectHost(options[projectHostActiveIndex]);
      } else {
        closeProjectHostMenu();
      }
    }
    return;
  }
  if (event.key === 'Escape' && projectHostMenuOpen) {
    event.preventDefault();
    event.stopPropagation();
    closeProjectHostMenu();
    return;
  }
  if (event.key === 'Tab' && projectHostMenuOpen) {
    closeProjectHostMenu();
  }
}

document.addEventListener('click', event => {
  if (projectHostMenuOpen && !event.target.closest?.('#project-host-combo')) {
    closeProjectHostMenu();
  }
});

async function fetchKnownHosts() {
  try {
    const res = await fetch('/api/ui/hosts', { cache: 'no-store' });
    if (!res.ok) return;
    const data = await res.json();
    knownHosts = Array.isArray(data.hosts) ? data.hosts : [];
    activeHosts = Array.isArray(data.active) ? data.active : [];
    defaultKnownHost = typeof data.default === 'string' ? data.default : '';
    vmKnownHost = typeof data.vm === 'string' ? data.vm : '';
    if (!vmAgentReported && vmStatus?.state === 'ready' && data.measured?.includes(vmKnownHost)) {
      vmAgentReported = true;
      fetchUsage();  // New session, where the setup ends, then starts with the right agents.
      if (activeTab === 'setup') updateVmOnboarding();
    }
    if (activeTab === 'projects') renderProjectsList();
    const hidden = document.getElementById('project-host-select');
    if (hidden) {
      let current = hidden.value;
      if (!current && !editingProjectId && defaultKnownHost) {
        current = defaultKnownHost;
        hidden.value = current;
      }
      syncProjectHostPicker(current);
      updateProjectRepoField();
    }
  } catch (e) { /* ignore */ }
}

function renderProjectFormMarkup(project = null) {
  const title = project ? 'Edit project' : 'New project';
  const inSetup = !project && activeTab === 'setup';
  const nameValue = project ? project.name : '';
  const vmHost = vmKnownHost || (vmStatus?.state === 'ready' ? vmStatus.hostname : '');
  const hostValue = project?.hostname || (!project ? (inSetup ? vmHost || defaultKnownHost : defaultKnownHost) : '') || '';
  const projectAttr = project ? ` data-project-id="${esc(project.id)}"` : '';
  return `
    <div class="card project-card-editing">
      <form id="project-form" class="project-form"${projectAttr} onsubmit="submitProjectForm(event)">
        ${inSetup ? '' : `<div class="project-card-head">
          <span>${esc(title)}</span>
          <button type="button" class="ghost" onclick="closeProjectForm()" aria-label="Close project form">×</button>
        </div>`}
        <label>
          <span>Project name</span>
          <input id="project-name-input" type="text" name="name" value="${esc(nameValue)}"
            placeholder="Project name" required maxlength="240" autocomplete="off">
        </label>
        <div id="project-host-field" class="project-field" ${isOnlyProjectHost(hostValue) ? 'hidden' : ''}>
          <span id="project-host-label" class="project-field-label">Host</span>
          <div id="project-host-combo" class="project-host-combo">
            <input id="project-host-select" type="hidden" name="hostname" value="${esc(hostValue)}">
            <button id="project-host-btn" type="button" class="project-host-btn"
              aria-haspopup="listbox" aria-expanded="false" aria-labelledby="project-host-label project-host-btn"
              aria-controls="project-host-menu"
              onclick="toggleProjectHostMenu()" onkeydown="handleProjectHostKey(event)">
              <span id="project-host-val" class="project-host-val">${renderProjectHostButtonContent(hostValue)}</span>
              <svg class="project-host-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6l4 4 4-4"/></svg>
            </button>
            <ul id="project-host-menu" class="project-host-menu" role="listbox" aria-labelledby="project-host-label" hidden>
              ${renderProjectHostMenuItems(hostValue)}
            </ul>
          </div>
        </div>
        ${renderProjectColorPicker(project)}
        <div class="project-field">
          <label for="project-repo-input">Git repositories</label>
          <div class="project-repo-row">
            <div id="project-repo-list" class="project-dir-list"></div>
            <button id="project-repo-more" type="button" class="ghost" onclick="openProjectRepoInput()"
              aria-label="Add another repository" hidden>+ Add</button>
          </div>
          <div id="project-repo-add-row" class="project-dir-add-row">
            <div class="session-directory-custom">
              <input id="project-repo-input" type="text" name="repo"
                aria-label="Git repository" aria-autocomplete="list"
                aria-controls="project-repo-suggestions" aria-expanded="false"
                placeholder="owner/repository" maxlength="200"
                autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false"
                oninput="showProjectRepoSuggestions()" onkeydown="handleProjectRepoKey(event)"
                onfocus="handleProjectRepoFocus()" onblur="clearProjectRepoSuggestions()">
              <ul id="project-repo-suggestions" class="session-dir-suggestions" role="listbox" hidden></ul>
            </div>
            <button type="button" class="ghost" onclick="addProjectRepoFromInput()">Add</button>
          </div>
        </div>
        <p id="project-form-error" class="project-form-error" role="status"></p>
        <div class="project-form-actions">
          <button id="project-save-btn" type="submit" class="approve" ${projectFormSaving ? 'disabled' : ''}>${inSetup ? 'Create project' : 'Save'}</button>
          ${inSetup
            ? ''
            : '<button type="button" class="ghost" onclick="closeProjectForm()">Cancel</button>'}
        </div>
      </form>
    </div>`;
}

function renderProjectForm() {
  const host = document.getElementById('projects-form-host');
  if (!host) return;
  if (!projectFormOpen || editingProjectId) {
    host.innerHTML = '';
    return;
  }
  host.innerHTML = renderProjectFormMarkup(null);
  renderProjectFormRepos();
}

function openProjectForm(projectId = null) {
  clearProjectRepoSuggestions();
  projectHostMenuOpen = false;
  projectHostActiveIndex = -1;
  if (projectId) {
    const project = (state.projects || []).find(p => p.id === projectId);
    if (!project) return;
    editingProjectId = project.id;
    projectFormRepos = sortRepos(project.repos);
  } else {
    editingProjectId = null;
    projectFormRepos = [];
    projectFormDefaultColor = randomUnusedProjectColor();
  }
  projectFormNewRepos.clear();
  projectRepoInputOpen = false;
  projectFormOpen = true;
  projectFormSaving = false;
  renderProjectForm();
  renderProjectsList(true);
  updateProjectRepoField();
  fetchKnownHosts();
  fetchVmRepos();
  ensureGithubReposLoaded();
  document.getElementById('project-name-input')?.focus();
}

function closeProjectForm() {
  clearProjectRepoSuggestions();
  projectHostMenuOpen = false;
  projectHostActiveIndex = -1;
  projectFormOpen = false;
  editingProjectId = null;
  projectFormRepos = [];
  projectFormNewRepos.clear();
  projectFormSaving = false;
  renderProjectForm();
  renderProjectsList(true);
}

function selectedProjectFormColor() {
  const value = document.querySelector('#project-form input[name="color"]:checked')?.value;
  return value ? Number(value) : null;
}

async function submitProjectForm(event) {
  event.preventDefault();
  if (projectFormSaving) return;
  const nameInput = document.getElementById('project-name-input');
  const repoInput = document.getElementById('project-repo-input');
  const errEl = document.getElementById('project-form-error');
  // Typed but not added yet. A repository also names a project that has no name.
  if (!addProjectRepoFromInput()) {
    repoInput?.focus();
    return;
  }
  const name = String(nameInput?.value || '').trim();
  if (!name) {
    if (errEl) errEl.textContent = 'Project name is required.';
    nameInput?.focus();
    return;
  }
  const color = selectedProjectFormColor();
  if (color === null) {
    if (errEl) errEl.textContent = 'Pick a project color.';
    document.querySelector('#project-form input[name="color"]')?.focus();
    return;
  }
  const hostname = String(document.getElementById('project-host-select')?.value || '').trim();
  if (!hostname) {
    if (errEl) errEl.textContent = 'Pick a host.';
    document.getElementById('project-host-btn')?.focus();
    return;
  }

  projectFormSaving = true;
  const saveBtn = document.getElementById('project-save-btn');
  if (saveBtn) saveBtn.disabled = true;
  if (errEl) errEl.textContent = '';

  const isEdit = Boolean(editingProjectId);
  const url = isEdit ? '/api/ui/projects/' + encodeURIComponent(editingProjectId) : '/api/ui/projects';
  try {
    const repoError = await saveProjectFormRepos();
    if (repoError) {
      if (errEl) errEl.textContent = repoError;
      return;
    }
    const res = await fetch(url, {
      method: isEdit ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, repos: projectFormRepos, color, hostname }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      if (errEl) errEl.textContent = data.error || 'Could not save project.';
      return;
    }
    closeProjectForm();
    await fetchState();
    if (activeTab === 'setup') {
      // Sessions then opens on the new project, with its New session form.
      sessionProjectFilter = normalizeProjectKey(name);
      prefSet(SESSION_PROJECT_FILTER_KEY, sessionProjectFilter);
      completeVmOnboarding();
    }
  } catch (error) {
    if (errEl) errEl.textContent = String(error);
  } finally {
    projectFormSaving = false;
    const btn = document.getElementById('project-save-btn');
    if (btn) btn.disabled = false;
  }
}

async function deleteProject(id) {
  const project = (state.projects || []).find(p => p.id === id);
  if (!window.confirm('Delete project?\n\n' + (project ? project.name : id))) return;
  const res = await fetch('/api/ui/projects/' + encodeURIComponent(id), { method: 'DELETE' });
  if (res.ok) {
    if (editingProjectId === id) {
      closeProjectForm();
    } else if (projectFormOpen && editingProjectId) {
      document.querySelector(`.project-card[data-project-id="${CSS.escape(id)}"]`)?.remove();
    }
    await fetchState();
  }
}

// Clicking a project tile (anywhere but its buttons) opens the session list filtered to it.
function projectCardActivate(event, card) {
  if (event.type === 'keydown' && event.key !== 'Enter' && event.key !== ' ') return;
  if (event.target !== card && event.target.closest('button, a, input, select, textarea')) return;
  event.preventDefault();
  sessionProjectFilter = normalizeProjectKey(card.dataset.projectName);
  prefSet(SESSION_PROJECT_FILTER_KEY, sessionProjectFilter);
  setTab('sessions');
}

// A repository on a project tile; one that is not cloned also shows why, with a retry.
function renderProjectCardRepo(repo, hostname) {
  const item = vmKnownHost && hostname === vmKnownHost ? findVmRepo(repo) : null;
  const state = item ? renderVmRepoState(item) : '';
  const dir = repoDirectory(repo);
  if (!state) return `<span class="pill" title="${esc(dir)}">${esc(repo)}</span>`;
  return `<span class="pill project-dir-chip" title="${esc([dir, item.error].filter(Boolean).join(' · '))}">
    <span>${esc(repo)}</span>${state}</span>`;
}

function renderProjectsList(force = false) {
  const list = document.getElementById('projects-list');
  if (!list) return;
  const projects = (Array.isArray(state.projects) ? state.projects : []).slice()
    .sort((a, b) => String(a.name || '').localeCompare(String(b.name || ''), undefined, { sensitivity: 'base' }));
  if (projectFormOpen && editingProjectId) {
    if (!projects.some(p => p.id === editingProjectId)) {
      projectFormOpen = false;
      editingProjectId = null;
      projectFormRepos = [];
      projectFormSaving = false;
    } else if (!force && document.getElementById('project-form')?.dataset.projectId === editingProjectId) {
      return;
    }
  }
  if (!projects.length) {
    list.innerHTML = '<div class="empty">No projects yet.</div>';
    return;
  }
  list.innerHTML = projects.map(p => {
    if (projectFormOpen && editingProjectId === p.id) {
      return renderProjectFormMarkup(p);
    }
    const dirs = sortRepos(p.repos);
    const dirsHtml = dirs.length
      ? `<div class="project-card-dirs">${dirs.map(d => renderProjectCardRepo(d, p.hostname)).join('')}</div>`
      : '<div class="project-card-dirs-empty">No repositories</div>';
    const hostPill = p.hostname
      ? `<span class="pill" title="Host">${esc(p.hostname)}</span>`
      : '';
    return `
      <div class="card project-card${projectEdgeClass(p.name)}" data-project-id="${esc(p.id)}" data-project-name="${esc(p.name)}"
        role="link" tabindex="0" title="Show ${esc(p.name)} sessions"
        onclick="projectCardActivate(event, this)" onkeydown="projectCardActivate(event, this)">
        <div class="project-card-head">
          <div class="project-card-name">${esc(p.name)}</div>
          ${hostPill}
          <button type="button" class="ghost project-edit-btn" onclick="openProjectForm('${esc(p.id)}')" title="Edit project" aria-label="Edit ${esc(p.name)}">Edit</button>
          <button type="button" class="ghost project-delete-btn" onclick="deleteProject('${esc(p.id)}')" title="Delete project" aria-label="Delete ${esc(p.name)}"><svg class="session-trash-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 14h10l1-14M10 11v6m4-6v6"/></svg></button>
        </div>
        ${dirsHtml}
      </div>`;
  }).join('');
  if (projectFormOpen && editingProjectId) {
    renderProjectFormRepos();
  }
}

function renderProjectsView(app) {
  let root = document.getElementById('projects-view');
  if (!root || root.parentElement !== app) {
    app.innerHTML = `
      <div id="projects-view">
        <div class="projects-header">
          <h2 class="panel-title"><span>Projects</span></h2>
          <button id="new-project-btn" type="button" class="ghost" onclick="openProjectForm()">New project</button>
        </div>
        <div id="projects-form-host"></div>
        <div id="projects-list"></div>
        <section id="vm-repos-card" aria-labelledby="vm-repos-title" hidden>
          <h2 id="vm-repos-title" class="panel-title">Repositories</h2>
          <div id="vm-repos-list" class="card"></div>
          <p id="vm-repos-note" class="meta" hidden></p>
          <p id="vm-repos-msg" class="vm-msg" role="status"></p>
        </section>
      </div>`;
    renderProjectForm();
    fetchKnownHosts();
    fetchVmStatus();
    fetchVmRepos();
    updateVmReposCard();
  }
  renderProjectsList();
}

let vmStatus = null;
let vmAuth = null;
let vmLogin = null;
let vmRepos = null;
let vmGithubRepos = [];
let vmGithubReposLoaded = false;
let vmGithubReposLoading = false;
let vmReposMsg = '';
let vmReposMsgError = false;
let vmPane = null; // 'log' | 'terminal' | null
let vmPrevActiveOp = false;
// The log was opened by an operation, not the user. It stays open while the VM tab is shown, and
// entering the tab after the operation closes it.
let vmLogsAuto = false;
let vmTabEntered = false; // Until the first status after entering the VM tab.
let vmLogsExpanded = false;
let vmSettingsDirty = false;
let vmSettingsSignature = '';
let vmGitDirty = false;
let vmBusy = false;
// "start" / "stop" right after a click: the power button shows Starting / Stopping, disabled.
let vmPowerPending = null;
const VM_POWER_PENDING_MS = 4000;
let vmMessage = '';
let vmMessageError = false;
let vmAuthMessage = '';
let vmAuthMessageError = false;
let vmTerm = null;
let vmTermWs = null;
let vmTermMode = null;
const VM_SETUP_AGENTS = [
  { id: 'copilot', label: 'Copilot' },
  { id: 'codex', label: 'Codex' },
  { id: 'antigravity', label: 'Antigravity' },
  { id: 'claude', label: 'Claude' },
  // Models for Pi, which is always installed.
  { id: 'maple', label: 'Maple', note: 'Local model, 5.5 GB download', pi: true, minRamGb: 8 },
  { id: 'minicpm', label: 'MiniCPM5', note: 'Smarter but slower local model, 9.1 GB download', pi: true, minRamGb: 16 },
  // Installs nothing: turns on the or-... presets and reviewers, and the card in Accounts.
  { id: 'openrouter', label: 'OpenRouter', note: 'Cloud models, needs an API key', pi: true },
  { id: 'nope', label: 'Nope', note: 'Minimal model that always refuses', pi: true },
];
const VM_SETUP_DEFAULT_RAM_GB = 8;
let vmSetupRamGb = VM_SETUP_DEFAULT_RAM_GB;
let vmSetupRamChosen = false;
const VM_SIZE_FIELDS = [
  { id: 'cpus', label: 'CPUs', unit: '', min: 1, max: 64, step: 1 },
  { id: 'system_disk_gb', label: 'System disk', unit: ' GB', min: 80, max: 1024, step: 10, disk: 'system_disk_exists' },
  { id: 'data_disk_gb', label: 'Data disk', unit: ' GB', min: 10, max: 4096, step: 10, disk: 'data_disk_exists' },
];
let vmSetupSizes = { cpus: 4, system_disk_gb: 80, data_disk_gb: 120 };
let vmSetupAccountsDone = sessionStorage.getItem('vmSetupAccountsDone') === 'true';
let vmSetupAgents = new Set(VM_SETUP_AGENTS.filter(agent => !agent.pi).map(agent => agent.id));
let vmOnboardingState = '';
// The running VM's agent has sent its first full report: its host, and the agents installed and
// signed in there. Kept while the VM runs, so that a late report does not hide a form being filled.
let vmAgentReported = false;
let vmSetupRenderSignature = '';

function setVmSetupRam(value) {
  vmSetupRamGb = Number(value);
  vmSetupRamChosen = true;
  vmSettingsDirty = true;
  const output = document.getElementById('setup-ram-value');
  const overHalfHost = vmSetupRamOverHalfHost();
  if (output) {
    output.textContent = `${vmSetupRamGb} GB${overHalfHost ? ' · >50% host RAM' : ''}`;
    output.classList.toggle('setup-ram-warning', overHalfHost);
  }
  document.getElementById('setup-ram')?.classList.toggle('setup-ram-warning', overHalfHost);
  for (const agent of VM_SETUP_AGENTS) {
    const input = document.getElementById(`setup-agent-${agent.id}`);
    if (!input) continue;
    input.disabled = !vmSetupAgentFits(agent);
    input.checked = vmSetupAgentChosen(agent);
    const note = input.closest('label').querySelector('.setup-agent-note');
    if (note) note.textContent = vmSetupAgentNote(agent);
  }
}

// 8 GB, but at most 40% of the host's memory.
function vmSetupDefaultRam() {
  const hostRamGb = Number(vmStatus?.host_ram?.total_gb);
  if (!Number.isFinite(hostRamGb) || hostRamGb <= 0) return VM_SETUP_DEFAULT_RAM_GB;
  return Math.max(1, Math.min(VM_SETUP_DEFAULT_RAM_GB, Math.floor(hostRamGb * 0.4)));
}

function vmSetupAgentNote(agent) {
  if (agent.id === 'openrouter' && vmAuth?.openrouter?.authenticated) return vmAuth.openrouter.detail;
  return vmSetupAgentFits(agent) ? agent.note : `Needs ${agent.minRamGb} GB of memory, VM has ${vmSetupRamGb} GB`;
}

function vmSetupAgentHtml(agent) {
  return `
          <label class="setup-agent-option">
            <input type="checkbox" id="setup-agent-${agent.id}"
              ${vmSetupAgentChosen(agent) ? 'checked' : ''} ${vmSetupAgentFits(agent) ? '' : 'disabled'}
              onchange="setVmSetupAgent('${agent.id}', this.checked)">
            <span>${esc(agent.label)}${agent.note ? `<span class="setup-agent-note">${esc(vmSetupAgentNote(agent))}</span>` : ''}</span>
          </label>`;
}

// An agent that needs more memory is greyed out; its choice returns with the memory.
function vmSetupAgentFits(agent) {
  return vmSetupRamGb >= (agent.minRamGb || 0);
}

function vmSetupAgentChosen(agent) {
  return vmSetupAgents.has(agent.id) && vmSetupAgentFits(agent);
}

function vmSetupRamMax() {
  const hostRamGb = Number(vmStatus?.host_ram?.total_gb);
  return Number.isFinite(hostRamGb) && hostRamGb > 0
    ? Math.max(1, Math.min(32, Math.floor(hostRamGb)))
    : 32;
}

function vmSetupRamOverHalfHost() {
  const hostRamGb = Number(vmStatus?.host_ram?.total_gb);
  return Number.isFinite(hostRamGb) && hostRamGb > 0 && vmSetupRamGb > hostRamGb / 2;
}

function setVmSetupAgent(agent, enabled) {
  vmSettingsDirty = true;
  if (enabled) vmSetupAgents.add(agent);
  else vmSetupAgents.delete(agent);
}

function setVmSetupSize(id, value) {
  vmSettingsDirty = true;
  vmSetupSizes[id] = Number(value);
  const output = document.getElementById(`setup-${id}-value`);
  if (output) output.textContent = vmSetupSizeText(VM_SIZE_FIELDS.find(field => field.id === id));
}

function vmSetupSizeText(field) {
  return `${vmSetupSizes[field.id]}${field.unit}`;
}

// The host's CPUs, but at most what the server accepts.
function vmSetupCpuMax() {
  const limit = VM_SIZE_FIELDS.find(field => field.id === 'cpus').max;
  return Math.min(limit, vmStatus?.host_cpus || limit);
}

function vmSizeSliderHtml(field) {
  const value = vmSetupSizes[field.id];
  const min = vmStatus?.[field.disk] ? vmStatus.settings[field.id] : field.min;
  // A saved number of CPUs may be above the host's.
  const max = field.id === 'cpus' ? Math.max(vmSetupCpuMax(), value) : field.max;
  return `
      <label class="setup-slider-label" for="setup-${field.id}">
        <strong>${field.label}</strong><output id="setup-${field.id}-value">${vmSetupSizeText(field)}</output>
      </label>
      <input id="setup-${field.id}" class="setup-slider" type="range" min="${min}" max="${max}" step="${field.step}"
        value="${value}" oninput="setVmSetupSize('${field.id}', this.value)">`;
}

function vmSetupSettings() {
  return {
    ...vmSetupSizes,
    ram_gb: vmSetupRamGb,
    install_agents: VM_SETUP_AGENTS.filter(vmSetupAgentChosen).map(agent => agent.id),
  };
}

// Size and agents of the VM, in the first-use setup and in the VM tab. Disks can only grow.
function vmOptionsHtml(ramMaxGb) {
  const ramOverHalfHost = vmSetupRamOverHalfHost();
  return `
    <div class="setup-options">
      <label class="setup-slider-label" for="setup-ram">
        <strong>VM memory</strong><output id="setup-ram-value" class="${ramOverHalfHost ? 'setup-ram-warning' : ''}">${vmSetupRamGb} GB${ramOverHalfHost ? ' · >50% host RAM' : ''}</output>
      </label>
      <input id="setup-ram" class="setup-slider${ramOverHalfHost ? ' setup-ram-warning' : ''}" type="range" min="1" max="${ramMaxGb}" step="1"
        value="${vmSetupRamGb}" oninput="setVmSetupRam(this.value)">
      ${VM_SIZE_FIELDS.map(vmSizeSliderHtml).join('')}
      <p class="meta setup-disk-note">Disks are sparse: the size is a limit, not reserved up front. They take space on the host only as the VM writes data.</p>
      <fieldset class="setup-agent-options">
        <legend>Coding agents</legend>
        ${VM_SETUP_AGENTS.filter(agent => !agent.pi).map(vmSetupAgentHtml).join('')}
        <div class="setup-pi" role="group" aria-label="Pi">
          <label class="setup-agent-option"><input type="checkbox" id="setup-pi" checked disabled><span>Pi</span></label>
          ${VM_SETUP_AGENTS.filter(agent => agent.pi).map(vmSetupAgentHtml).join('')}
        </div>
      </fieldset>
    </div>`;
}

function maybeStartVmOnboarding() {
  if (!vmStatus?.state) return;
  const persistedState = ['active', 'dismissed', 'complete'].includes(vmStatus.onboarding_state)
    ? vmStatus.onboarding_state
    : '';
  if (persistedState) vmOnboardingState = persistedState;
  else if (vmOnboardingState === 'active') vmOnboardingState = 'active';
  else vmOnboardingState = '';
  if (!vmOnboardingState && !vmStatus.system_disk_exists) vmOnboardingState = 'active';
  if (vmOnboardingState === 'active' && activeTab !== 'setup') {
    setTab('setup');
  }
}

async function finishVmOnboarding(state) {
  if (state === 'active' && activeTab !== 'setup') setTab('setup');
  try {
    const res = await fetch('/api/ui/vm/onboarding', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', state }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmAuthMessage = data.error || 'Could not save setup status.';
      vmAuthMessageError = true;
      updateVmOnboarding();
      return;
    }
    vmStatus = data;
    vmOnboardingState = data.onboarding_state || '';
    if (state === 'active') updateVmOnboarding();
    else setTab('sessions');
  } catch (e) {
    vmAuthMessage = `Could not save setup status: ${e}`;
    vmAuthMessageError = true;
    updateVmOnboarding();
  }
}

function updateActiveVmUi() {
  if (activeTab === 'vm') updateVmView();
  else if (activeTab === 'setup') {
    updateVmOnboarding();
    updateVmLoginBox();
  }
}

function completeVmOnboarding() {
  finishVmOnboarding('complete');
}

function resumeVmOnboarding() {
  vmSetupAccountsDone = false;
  sessionStorage.removeItem('vmSetupAccountsDone');
  finishVmOnboarding('active');
}

function returnToSessions() {
  setTab('sessions');
}

async function startVmOnboardingGithubLogin() {
  await startVmLogin('gh');
  const box = document.getElementById('vm-login-box');
  if (box && !box.hidden) box.scrollIntoView({ behavior: 'smooth', block: 'center' });
}

// The first project has its own card so polling doesn't wipe what is being typed.
function updateSetupProjectCard(ready) {
  const projectCard = document.getElementById('setup-project');
  if (!projectCard) return;
  if (ready && !projectFormOpen && !state.initial && !state.projects?.length) openProjectForm();
  projectCard.hidden = !ready || !projectFormOpen;
}

function finishVmSetupAccounts() {
  vmSetupAccountsDone = true;
  sessionStorage.setItem('vmSetupAccountsDone', 'true');
  updateVmOnboarding();
}

function updateVmOnboarding() {
  const card = document.getElementById('setup-onboarding');
  if (!card) return;
  if (vmStatus?.state && vmStatus.state !== 'ready') vmAgentReported = false;
  const ghReady = Boolean(vmStatus?.github_auth_saved || vmAuth?.gh?.authenticated);
  const accountsStep = vmOnboardingState === 'active' && vmStatus?.state === 'ready'
    && ghReady && !vmSetupAccountsDone;
  const projectStep = vmOnboardingState === 'active' && vmStatus?.state === 'ready'
    && ghReady && vmSetupAccountsDone && !state.initial && !state.projects?.length;
  const accountsCard = document.getElementById('vm-auth-card');
  if (accountsCard) accountsCard.hidden = !accountsStep;
  placeVmLoginBox();
  updateSetupProjectCard(projectStep);
  const renderCard = content => {
    if (vmSetupRenderSignature === content) return;
    vmSetupRenderSignature = content;
    card.innerHTML = content;
    const logOutput = card.querySelector('.setup-logs');
    if (logOutput) logOutput.scrollTop = logOutput.scrollHeight;
  };
  // Until the first answer the page does not know whether the setup is under way.
  if (!vmStatus) {
    renderCard('<h2>Preparing setup…</h2><p class="meta">Checking the Yolodesk VM.</p>');
    return;
  }
  if (vmOnboardingState !== 'active') {
    const title = vmOnboardingState === 'complete' ? 'Setup complete' : 'Setup not started';
    const detail = vmOnboardingState === 'complete'
      ? 'Your Yolodesk VM and GitHub authorization are ready.'
      : 'Start the guided setup to build the VM and authorize GitHub.';
    renderCard(`
      <h2>${title}</h2>
      <p class="meta">${detail}</p>
      <div class="setup-actions">
        ${vmOnboardingState === 'complete' ? '' : '<button type="button" class="approve" onclick="resumeVmOnboarding()">Start setup</button>'}
        <button type="button" class="ghost" onclick="returnToSessions()">Go to Sessions</button>
      </div>`);
    return;
  }
  const s = vmStatus;
  if (!s?.state) {
    renderCard('<h2>Preparing setup…</h2><p class="meta">Checking the Yolodesk VM.</p>');
    return;
  }
  const baseReady = Boolean(s.base_exists);
  const vmReady = s?.state === 'ready';
  const busyState = ['building', 'booting', 'provisioning', 'stopping'].includes(s?.state);
  const ghLoginPending = vmLogin?.provider === 'gh'
    && ['starting', 'waiting_user', 'success'].includes(vmLogin.state);
  const header = `
    <div class="vm-head">
      <strong>First-use setup</strong>
      <button type="button" class="ghost" onclick="finishVmOnboarding('dismissed')">Skip for now</button>
    </div>`;
  const logText = Array.isArray(s.logs) && s.logs.length
    ? esc(s.logs.join(String.fromCharCode(10)))
    : '';
  const logs = logText
    ? `<section class="setup-log-panel"><strong>VM setup log</strong><pre class="setup-logs">${logText}</pre></section>`
    : '';
  const progressLogs = logs || '<section class="setup-log-panel"><strong>VM setup log</strong><pre class="setup-logs">Waiting for log output…</pre></section>';
  const error = s.error
    ? `<p class="vm-msg err">${esc(s.error)}</p>`
    : vmAuthMessage && (!ghReady || vmAuthMessageError)
    ? `<p class="vm-msg${vmAuthMessageError ? ' err' : ''}">${esc(vmAuthMessage)}</p>`
    : '';
  const kvmError = s.kvm_available === false
    ? '<p class="vm-msg err">KVM is unavailable. The Yolodesk host must provide /dev/kvm to create a VM.</p>'
    : '';
  const ramMaxGb = vmSetupRamMax();
  if (!vmSetupRamChosen) vmSetupRamGb = vmSetupDefaultRam();
  vmSetupRamGb = Math.min(vmSetupRamGb, ramMaxGb);
  vmSetupSizes.cpus = Math.min(vmSetupSizes.cpus, vmSetupCpuMax());
  const setupOptions = vmOptionsHtml(ramMaxGb);

  if (vmReady && !ghReady) {
    const authControl = ghLoginPending
      ? `<p class="meta">${vmLogin.state === 'success' ? 'Finishing GitHub authorization…' : 'Complete sign-in in the GitHub page.'}</p>`
      : '<button type="button" class="approve" onclick="startVmOnboardingGithubLogin()">Connect GitHub</button>';
    renderCard(`
      ${header}
      <h2>Connect GitHub</h2>
      <p class="meta">Your VM is running. Authorize GitHub in it for gh, Git and Copilot.</p>
      ${authControl}
      ${error}`);
    return;
  }

  if (vmReady && ghReady && !vmSetupAccountsDone) {
    renderCard(`
      ${header}
      <h2>Configure accounts</h2>
      <p class="meta">Add the accounts you want to use now, or leave them for later in VM &gt; Accounts.</p>`);
    return;
  }

  if (vmReady && ghReady && vmSetupAccountsDone && !state.initial && !state.projects?.length) {
    renderCard(`
      ${header}
      <h2>Create your first project</h2>
      <p class="meta">Sessions are started in a project. Pick the GitHub repository to clone into the VM for it.</p>`);
    return;
  }

  if (vmReady && !vmAgentReported) {
    renderCard(`
      ${header}
      <h2>Checking the coding agents</h2>
      <p class="meta">GitHub is connected. Waiting for the first full report from the VM, usually about a minute…</p>
      ${logs}`);
    fetchKnownHosts();  // asked again on every poll
    return;
  }

  if (vmReady) {
    renderCard(`
      ${header}
      ${state.projects?.length && !projectFormOpen ? `<h2>Yolodesk is ready</h2>
      <p class="meta">The VM is running and GitHub is connected.</p>
      <div class="setup-actions"><button type="button" class="approve" onclick="completeVmOnboarding()">Finish setup</button></div>`
      : `<h2>Create your first project</h2>
      <p class="meta">Sessions are started in a project. Pick the GitHub repository to clone into the VM for it.</p>`}
      ${vmAuthMessage && vmAuthMessageError ? `<p class="vm-msg err">${esc(vmAuthMessage)}</p>` : ''}`);
    return;
  }

  if (busyState) {
    const progress = s.state === 'building'
      ? 'Building the VM image… It will start automatically when the build finishes.'
      : s.state === 'provisioning'
      ? 'Installing the selected tools and preparing the VM…'
      : 'Starting the VM…';
    renderCard(`
      ${header}
      <h2>Preparing your VM</h2>
      <p class="meta">${progress}</p>
      ${error}
      ${progressLogs}`);
    return;
  }

  if (baseReady) {
    const canChooseFirstUseOptions = vmOnboardingState === 'active' && !s.system_disk_exists;
    renderCard(`
      ${header}
      <h2>Start your VM</h2>
      <p class="meta">${canChooseFirstUseOptions
        ? 'The VM image is ready. Choose resources and coding tools before its first start.'
        : `The VM image is ready.${ghReady ? '' : ' You will connect GitHub once the VM is running.'}`}</p>
      ${canChooseFirstUseOptions ? setupOptions : ''}
      ${kvmError}
      ${error}
      <button type="button" class="approve" onclick="runVmAction('start')" ${s.kvm_available && !vmBusy ? '' : 'disabled'}>Start VM</button>
      ${logs}`);
    return;
  }

  const canBuild = !busyState && Boolean(s.kvm_available) && !vmBusy;
  renderCard(`
    ${header}
    <h2>Configure your VM</h2>
    <p class="meta">Choose the resources and coding tools. Yolodesk builds and starts the VM${ghReady ? '' : ', then you connect GitHub'}.</p>
    ${kvmError}
    ${setupOptions}
    <button type="button" class="approve" onclick="runVmAction('build')" ${canBuild ? '' : 'disabled'}>Build &amp; start VM</button>
    ${error}
    ${logs}
  `);
}

function closeVmTerminal() {
  if (vmTermWs) {
    try { vmTermWs.close(); } catch (e) {}
    vmTermWs = null;
  }
  if (vmTerm) {
    try { vmTerm.dispose(); } catch (e) {}
    vmTerm = null;
  }
  vmTermMode = null;
  if (vmPane === 'terminal') vmPane = null;
  const host = document.getElementById('vm-term-host');
  if (host) {
    host.hidden = true;
    host.replaceChildren();
  }
  updateActiveVmUi();
}

function openVmTerminal(mode = 'shell') {
  if (!vmStatus || vmStatus.state !== 'ready') return;
  closeVmTerminal();
  const host = document.getElementById('vm-term-host');
  if (!host || !window.Terminal) return;
  vmPane = 'terminal';
  host.hidden = false;
  host.replaceChildren();
  const cols = Math.max(40, Math.min(140, Math.floor((host.clientWidth - 16) / 7.8) || 80));
  const rows = 24;
  const term = createTerminal({
    cols,
    rows,
    cursorBlink: true,
    convertEol: false,
    fontSize: 13,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
    theme: { background: '#0d1117', foreground: '#e6edf3' },
  });
  if (window.WebLinksAddon?.WebLinksAddon) {
    term.loadAddon(new window.WebLinksAddon.WebLinksAddon());
  }
  term.open(host);
  vmTerm = term;
  vmTermMode = mode;
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const qs = new URLSearchParams({ name: 'default', mode, cols: String(cols), rows: String(rows) });
  const ws = new WebSocket(`${proto}//${location.host}/api/ui/vm/terminal?${qs}`);
  vmTermWs = ws;
  updateActiveVmUi();

  ws.onopen = () => {
    term.focus();
  };
  ws.onmessage = event => {
    if (vmTerm === term && typeof event.data === 'string') {
      term.write(event.data);
    }
  };
  ws.onclose = () => {
    if (vmTerm === term) {
      term.write('\r\n\x1b[90m[Disconnected]\x1b[0m\r\n');
      vmTermWs = null;
      if (activeTab === 'vm') updateVmView();
    }
  };
  term.onData(data => {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'input', data }));
    }
  });
}

async function fetchVmLoginStatus() {
  try {
    const res = await fetch('/api/ui/vm/login/status?name=default', { cache: 'no-store' });
    if (res.ok) {
      const prevState = vmLogin?.state;
      vmLogin = await res.json();
      if (prevState !== 'success' && vmLogin.state === 'success') {
        fetchVmAuth();
        fetchVmStatus();
      }
    }
  } catch (e) { /* ignore */ }
  if (activeTab === 'vm' || activeTab === 'setup') updateVmLoginBox();
  if (activeTab === 'setup') updateVmOnboarding();
}

async function startVmLogin(provider) {
  try {
    const res = await fetch('/api/ui/vm/login/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', provider }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmAuthMessage = data.error || 'Could not start login.';
      vmAuthMessageError = true;
      updateVmAuthCard();
      updateVmOnboarding();
      return;
    }
    vmLogin = data;
    updateVmLoginBox();
    updateVmOnboarding();
  } catch (e) {
    vmAuthMessage = String(e);
    vmAuthMessageError = true;
    updateVmAuthCard();
    updateVmOnboarding();
  }
}

async function submitVmLogin(overrideValue = null) {
  const input = document.getElementById('vm-login-input');
  const value = overrideValue !== null ? overrideValue : String(input?.value || '');
  try {
    const res = await fetch('/api/ui/vm/login/submit', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', value }),
    });
    const data = await res.json();
    if (res.ok) {
      vmLogin = data;
      if (overrideValue === null && input) input.value = '';
      updateVmLoginBox();
      updateVmOnboarding();
      setTimeout(fetchVmAuth, 1500);
    }
  } catch (e) { /* ignore */ }
}

async function cancelVmLogin() {
  try {
    const res = await fetch('/api/ui/vm/login/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default' }),
    });
    if (res.ok) {
      vmLogin = await res.json();
      updateVmLoginBox();
      updateVmOnboarding();
    }
  } catch (e) { /* ignore */ }
}

async function copyVmText(text, btn) {
  await writeClipboard(text);
  showButtonDone(btn, 'Copied');
}

// Puts the login box under the account being signed in, or in its default place when that account
// is not listed. Moves it only when needed: moving takes the focus away from the code input.
function placeVmLoginBox() {
  const box = document.getElementById('vm-login-box');
  const card = document.getElementById('vm-auth-card');
  if (!box || !card) return;
  const item = card.hidden ? null
    : [...card.querySelectorAll('.vm-auth-item')].find(el => el.dataset.id === vmLogin?.provider);
  const setup = activeTab === 'setup';
  const parent = item || (setup ? card.parentElement : card);
  if (box.parentElement !== parent) {
    if (!item && setup) card.after(box);
    else parent.append(box);
  }
  box.classList.toggle('inline', Boolean(item));
  box.classList.toggle('card', setup && !item);
}

function updateVmLoginBox() {
  const box = document.getElementById('vm-login-box');
  if (!box) return;
  const l = vmLogin;
  const setupGithubComplete = activeTab === 'setup' && l?.provider === 'gh'
    && (vmStatus?.github_auth_saved || vmAuth?.gh?.authenticated);
  // After a successful login the account list shows the result; the code and link are used up.
  if (!l || l.state === 'idle' || l.state === 'success' || setupGithubComplete) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  placeVmLoginBox();
  const headEl = document.getElementById('vm-login-head');
  const actionsEl = document.getElementById('vm-login-actions');
  const inputRow = document.getElementById('vm-login-input-row');
  const logsEl = document.getElementById('vm-login-logs');
  const stateCls = l.state === 'success' ? 'vm-state-ready'
    : (l.state === 'failed' ? 'vm-state-error'
    : (l.active ? 'vm-state-booting' : ''));
  if (headEl) {
    headEl.innerHTML = `
      <div>
        <strong>Login: ${esc(l.provider || '')}</strong>
        <span class="pill ${esc(stateCls)}">${esc(l.state)}</span>
        ${l.error ? `<span class="vm-msg err" style="margin-left:8px">${esc(l.error)}</span>` : ''}
      </div>
      ${l.active ? '<button type="button" class="deny" onclick="cancelVmLogin()">Cancel</button>' : ''}`;
  }
  if (actionsEl) {
    const parts = [];
    if (l.active && l.code) {
      parts.push(`<span class="vm-login-code">${esc(l.code)}</span>`);
      parts.push(`<button type="button" class="ghost" onclick="copyVmText(${esc(JSON.stringify(l.code))}, this)">Copy code</button>`);
    }
    if (l.active && l.url) {
      parts.push(`<a class="vm-login-link" href="${esc(l.url)}" target="_blank" rel="noopener">Open Login Page ↗</a>`);
      parts.push(`<button type="button" class="ghost" onclick="copyVmText(${esc(JSON.stringify(l.url))}, this)">Copy URL</button>`);
    } else if (l.active) {
      parts.push('<span class="meta">Waiting for login URL from CLI…</span>');
    }
    // Polling must not replace a button that shows "Copied".
    const markup = parts.join('');
    if (actionsEl.renderedMarkup !== markup) {
      actionsEl.innerHTML = markup;
      actionsEl.renderedMarkup = markup;
    }
  }
  if (inputRow) {
    const needsCodeInput = l.provider === 'agy' || l.provider === 'claude';
    inputRow.hidden = !l.active || !needsCodeInput;
    const sendEnterBtn = document.getElementById('vm-login-send-enter');
    if (sendEnterBtn) sendEnterBtn.hidden = !l.active || !needsCodeInput;
  }
  if (logsEl) {
    const atBottom = logsEl.scrollHeight - logsEl.scrollTop - logsEl.clientHeight < 24;
    const text = Array.isArray(l.logs) && l.logs.length ? l.logs.join('\n') : 'No login logs yet.';
    if (logsEl.textContent !== text) {
      logsEl.textContent = text;
      if (atBottom) logsEl.scrollTop = logsEl.scrollHeight;
    }
  }
}

const vmUsagePending = auth => Object.values(auth || {}).some(info => info?.usage_pending);
let vmAuthTimer = null;

async function fetchVmAuth() {
  clearTimeout(vmAuthTimer);
  const wasPending = vmUsagePending(vmAuth);
  try {
    const res = await fetch('/api/ui/vm/auth', { cache: 'no-store' });
    if (res.ok) {
      vmAuth = await res.json();
    }
  } catch (e) { /* ignore */ }
  if (activeTab === 'vm' || activeTab === 'setup') {
    updateVmAuthCard();
    // A new login shows as signed in once the AI usage of its agent is measured.
    clearTimeout(vmAuthTimer);
    if (vmUsagePending(vmAuth)) vmAuthTimer = setTimeout(fetchVmAuth, 3000);
  }
  if (wasPending && !vmUsagePending(vmAuth)) fetchUsage();
  updateVmOnboarding();
}

// Accounts > OpenRouter: the API key (kept in the VM), the weekly budget and the or-... presets.
let openrouterSettings = null;
let openrouterEditing = null;  // name of the preset in the form, null for a new one
let openrouterMsg = '';
let openrouterMsgError = false;
let openrouterKeySaving = false;
let openrouterModelSuggestions = [];
let openrouterModelSuggestionIndex = -1;

async function fetchOpenrouter() {
  try {
    const res = await fetch('/api/ui/openrouter', { cache: 'no-store' });
    if (res.ok) openrouterSettings = await res.json();
  } catch (e) { /* ignore */ }
  updateOpenrouterCard();
}

// Sends a change; true when it was saved.
async function sendOpenrouter(method, path, body, message) {
  openrouterMsg = '';
  openrouterMsgError = false;
  let ok = false;
  try {
    const res = await fetch(path, {
      method,
      headers: { 'Content-Type': 'application/json' },
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    const data = await res.json();
    ok = res.ok;
    openrouterMsg = ok ? message : data.error || 'Could not save.';
  } catch (e) {
    openrouterMsg = String(e);
  }
  openrouterMsgError = !ok;
  await fetchOpenrouter();
  return ok;
}

async function saveOpenrouterKey(remove = false) {
  const input = document.getElementById('or-key');
  const key = remove ? '' : input.value.trim();
  if (openrouterKeySaving || !remove && !key) return;
  if (remove && !window.confirm('Remove the OpenRouter key from the VM?')) return;
  openrouterKeySaving = true;
  document.getElementById('or-key-save').disabled = true;
  const saved = await sendOpenrouter('PUT', '/api/ui/vm/openrouter-key', { name: 'default', key },
    remove ? 'Key removed.' : 'Key saved. The presets appear in New session within a minute.');
  openrouterKeySaving = false;
  if (saved) input.value = '';
  await fetchVmAuth();
}

function saveOpenrouterBudget() {
  const input = document.getElementById('or-budget');
  sendOpenrouter('PUT', '/api/ui/openrouter/budget', { weekly_budget_usd: input.valueAsNumber || 0 }, 'Budget saved.');
}

async function saveOpenrouterPreset() {
  const name = document.getElementById('or-preset-name').value;
  const model = document.getElementById('or-preset-model').value;
  const body = { name: name.trim() || openrouterPresetName(model), model };
  if (openrouterEditing) body.previous = openrouterEditing;
  if (await sendOpenrouter('POST', '/api/ui/openrouter/presets', body, 'Preset saved.')) editOpenrouterPreset(null);
}

// ~moonshotai/kimi-latest -> or-kimi
function openrouterPresetName(model) {
  const name = model.trim().split('/').pop().toLowerCase().replace(/-latest$/, '').replace(/[^a-z0-9._-]+/g, '-');
  return name ? 'or-' + name : '';
}

function openrouterModelMatches(query) {
  const needle = query.trim().toLowerCase();
  return (openrouterSettings?.models || []).filter(model => !needle || model.toLowerCase().includes(needle));
}

function closeOpenrouterModelSuggestions() {
  openrouterModelSuggestions = [];
  openrouterModelSuggestionIndex = -1;
  const input = document.getElementById('or-preset-model');
  const list = document.getElementById('or-model-suggestions');
  if (list) {
    list.hidden = true;
    list.replaceChildren();
  }
  if (input) {
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
  }
}

function renderOpenrouterModelSuggestions() {
  const input = document.getElementById('or-preset-model');
  const list = document.getElementById('or-model-suggestions');
  if (!input || !list) return;
  openrouterModelSuggestions = openrouterModelMatches(input.value);
  if (!openrouterModelSuggestions.length) {
    closeOpenrouterModelSuggestions();
    return;
  }
  list.innerHTML = openrouterModelSuggestions.map((model, index) => {
    const active = index === openrouterModelSuggestionIndex;
    return `<li id="or-model-opt-${index}" role="option" class="${active ? 'active' : ''}"
      aria-selected="${active}" title="${esc(model)}" onmousedown="event.preventDefault()"
      onclick="applyOpenrouterModelSuggestion(${index})">${esc(model)}</li>`;
  }).join('');
  list.hidden = false;
  input.setAttribute('aria-expanded', 'true');
  if (openrouterModelSuggestionIndex >= 0) {
    const activeId = `or-model-opt-${openrouterModelSuggestionIndex}`;
    input.setAttribute('aria-activedescendant', activeId);
    document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' });
  } else {
    input.removeAttribute('aria-activedescendant');
  }
}

function applyOpenrouterModelSuggestion(index) {
  const model = openrouterModelSuggestions[index];
  const input = document.getElementById('or-preset-model');
  if (model == null || !input) return;
  input.value = model;
  closeOpenrouterModelSuggestions();
  input.focus();
  input.setSelectionRange(model.length, model.length);
}

function handleOpenrouterModelKey(event) {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    if (!openrouterModelSuggestions.length) renderOpenrouterModelSuggestions();
    if (!openrouterModelSuggestions.length) return;
    event.preventDefault();
    const direction = event.key === 'ArrowDown' ? 1 : -1;
    const current = openrouterModelSuggestionIndex;
    openrouterModelSuggestionIndex = current < 0
      ? (direction > 0 ? 0 : openrouterModelSuggestions.length - 1)
      : (current + direction + openrouterModelSuggestions.length) % openrouterModelSuggestions.length;
    renderOpenrouterModelSuggestions();
  } else if (event.key === 'Enter' && openrouterModelSuggestionIndex >= 0) {
    event.preventDefault();
    applyOpenrouterModelSuggestion(openrouterModelSuggestionIndex);
  } else if (event.key === 'Escape' && openrouterModelSuggestions.length) {
    event.preventDefault();
    closeOpenrouterModelSuggestions();
  }
}

function editOpenrouterPreset(name) {
  const preset = (openrouterSettings?.presets || []).find(p => p.name === name);
  openrouterEditing = preset ? name : null;
  document.getElementById('or-preset-name').value = preset ? preset.name : '';
  document.getElementById('or-preset-model').value = preset ? preset.model : '';
  updateOpenrouterCard();
}

async function deleteOpenrouterPreset(name) {
  if (!window.confirm(`Delete the preset ${name}?`)) return;
  if (openrouterEditing === name) editOpenrouterPreset(null);
  await sendOpenrouter('DELETE', '/api/ui/openrouter/presets/' + encodeURIComponent(name), null, 'Preset deleted.');
}

// Leaves the inputs alone: they may be in use.
function updateOpenrouterCard() {
  const note = document.getElementById('setup-agent-openrouter')?.closest('label').querySelector('.setup-agent-note');
  if (note) note.textContent = vmSetupAgentNote(VM_SETUP_AGENTS.find(agent => agent.id === 'openrouter'));
  const card = document.getElementById('vm-or-details');
  if (card) card.hidden = !vmStatus?.setup_openrouter;
  const list = document.getElementById('or-presets');
  if (!list) return;
  const info = vmAuth?.openrouter;
  const signedIn = Boolean(info?.authenticated);
  const ready = Boolean(vmAuth?.vm_ready);
  document.getElementById('or-dot').className = 'vm-auth-dot ' + (signedIn ? 'ok' : ready ? 'off' : 'idle');
  document.getElementById('or-current').textContent = signedIn ? info.detail
    : !vmAuth ? '' : !ready ? 'VM not running' : 'No API key';
  document.getElementById('or-key-save').disabled = !ready || openrouterKeySaving;
  document.getElementById('or-key-remove').hidden = !signedIn;
  const s = openrouterSettings;
  const budget = document.getElementById('or-budget');
  if (s && document.activeElement !== budget) budget.value = s.weekly_budget_usd;
  const presets = s?.presets || [];
  list.innerHTML = presets.map(p => `<div class="or-preset"><span class="pill ${esc(p.name)}">${esc(p.name)}</span>
    <span class="meta">${esc(p.model)}</span>
    <button type="button" class="ghost" data-name="${esc(p.name)}" onclick="editOpenrouterPreset(this.dataset.name)">Edit</button>
    <button type="button" class="ghost" data-name="${esc(p.name)}" onclick="deleteOpenrouterPreset(this.dataset.name)">Delete</button>
  </div>`).join('') || '<span class="meta">No presets.</span>';
  if (document.activeElement === document.getElementById('or-preset-model')) renderOpenrouterModelSuggestions();
  document.getElementById('or-preset-save').textContent = openrouterEditing ? 'Save' : 'Add preset';
  document.getElementById('or-preset-cancel').hidden = !openrouterEditing;
  const msg = document.getElementById('or-msg');
  msg.textContent = openrouterMsg;
  msg.className = 'vm-msg' + (openrouterMsgError ? ' err' : '');
}

async function saveVmGitConfig(btn) {
  const nameEl = document.getElementById('vm-git-name');
  const emailEl = document.getElementById('vm-git-email');
  vmAuthMessage = '';
  vmAuthMessageError = false;
  try {
    const res = await fetch('/api/ui/vm/git', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', git_name: nameEl?.value || '', git_email: emailEl?.value || '' }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmAuthMessage = data.error || 'Could not save Git config.';
      vmAuthMessageError = true;
    } else {
      vmGitDirty = false;
      if (vmAuth) vmAuth.git = data.git;
      showButtonDone(btn, 'Saved');
    }
  } catch (e) {
    vmAuthMessage = String(e);
    vmAuthMessageError = true;
  }
  updateVmAuthCard();
}

function vmAuthEntryHtml(id, label, info, note, open) {
  const detail = info?.detail || '';
  if (!info?.authenticated) {
    const ghSavedForVm = id === 'gh' && Boolean(vmStatus?.github_auth_saved);
    const state = ghSavedForVm
      ? 'Saved for VM'
      : detail.startsWith('Check failed') ? 'Check failed' : 'Signed out';
    const statusTitle = ghSavedForVm
      ? 'GitHub credentials are saved and will be restored to the VM.'
      : detail;
    return `
      <div class="vm-auth-row" title="${esc(statusTitle)}">
        <span class="vm-auth-dot ${ghSavedForVm ? 'idle' : 'off'}" aria-hidden="true"></span>
        <strong>${esc(label)}</strong>
        <span class="vm-auth-state ${ghSavedForVm ? '' : 'off'}">${esc(state)}</span>
        <button type="button" class="approve" onclick="startVmLogin('${esc(id)}')">Authorize</button>
      </div>`;
  }
  if (info.usage_pending) {
    return `
      <div class="vm-auth-row" title="Waiting for the first AI usage of this account">
        <span class="vm-auth-dot idle" aria-hidden="true"></span>
        <strong>${esc(label)}</strong>
        <span class="vm-auth-state">Checking AI usage…</span>
      </div>`;
  }
  const account = (info.login || detail).replace(/^Logged in using (an )?/, '');
  const shown = ['', 'OK', 'Credentials found', 'Logged in'].includes(account) ? 'Signed in' : account;
  const main = `
    <span class="vm-auth-dot ok" aria-hidden="true"></span>
    <strong>${esc(label)}</strong>
    <span class="vm-auth-account" title="${esc(shown)}">${esc(shown)}</span>`;
  return `
    <details data-id="${esc(id)}" ${open ? 'open' : ''}>
      <summary class="vm-auth-row">${main}</summary>
      <div class="vm-auth-more">
        ${note ? `<span class="meta">${esc(note)}</span>` : ''}
        <button type="button" class="ghost" onclick="startVmLogin('${esc(id)}')">Sign in again</button>
      </div>
    </details>`;
}

function updateVmAuthCard() {
  updateOpenrouterCard();
  const listEl = document.getElementById('vm-auth-list');
  const nameEl = document.getElementById('vm-git-name');
  const emailEl = document.getElementById('vm-git-email');
  const msgEl = document.getElementById('vm-auth-msg');
  if (!listEl) return;
  const a = vmAuth;
  if (!a) {
    listEl.innerHTML = '<span class="meta">Loading auth status…</span>';
    return;
  }
  // vmAuth can be older than vmStatus: it is not fetched again when the VM stops.
  const vmRunning = a.vm_ready && (!vmStatus?.state || vmStatus.state === 'ready');
  // Only the running VM can tell which agents are installed; `installed` is missing when the check failed.
  const items = !vmRunning ? [] : [
    { id: 'gh', label: 'GitHub', info: a.gh, note: 'Used by gh, git and Copilot.' },
    { id: 'agy', label: 'Antigravity', info: a.agy, note: "Signs out first; if you don't finish, Antigravity stays signed out." },
    { id: 'claude', label: 'Claude Code', info: a.claude },
    { id: 'codex', label: 'Codex', info: a.codex },
  ].filter(({ info }) => info?.installed !== false);
  const open = new Set([...listEl.querySelectorAll('details[open]')].map(el => el.dataset.id));
  // The items stay in the page while the same accounts are listed: one may hold the login box.
  const ids = items.map(({ id }) => id).join(' ');
  if (listEl.dataset.ids !== ids) {
    const box = listEl.querySelector('#vm-login-box');
    if (box) listEl.after(box);
    listEl.innerHTML = items.map(({ id }) =>
      `<div class="vm-auth-item" data-id="${esc(id)}"><div class="vm-auth-entry"></div></div>`).join('');
    listEl.dataset.ids = ids;
  }
  const entries = listEl.querySelectorAll('.vm-auth-entry');
  items.forEach(({ id, label, info, note }, i) => {
    entries[i].innerHTML = vmAuthEntryHtml(id, label, info, note, open.has(id));
  });
  placeVmLoginBox();
  const gitDot = document.getElementById('vm-git-dot');
  const gitText = document.getElementById('vm-git-current');
  const gitSet = Boolean(a.git?.name && a.git?.email);
  if (gitDot) gitDot.className = 'vm-auth-dot ' + (gitSet ? 'ok' : 'off');
  if (gitText) {
    const name = a.git?.name || '';
    const email = a.git?.email || '';
    const nameEl = document.getElementById('vm-git-current-name');
    const emailEl = document.getElementById('vm-git-current-email');
    if (nameEl) nameEl.textContent = name || (!email ? 'Not set' : '');
    if (emailEl) emailEl.textContent = email;
    gitText.title = name || (!email ? 'Not set' : '');
  }
  if (nameEl && !vmGitDirty) nameEl.value = a.git?.name || '';
  if (emailEl && !vmGitDirty) emailEl.value = a.git?.email || '';
  if (msgEl) {
    msgEl.textContent = vmAuthMessage;
    msgEl.className = 'vm-msg' + (vmAuthMessage ? (vmAuthMessageError ? ' err' : ' ok') : '');
  }
}

async function fetchVmRepos() {
  try {
    const res = await fetch('/api/ui/vm/repos?name=default', { cache: 'no-store' });
    if (res.ok) applyVmRepos(await res.json());
  } catch (e) { /* ignore */ }
}

let vmReposPollTimer = null;

// Shows new repository states and keeps checking while something is being cloned.
function applyVmRepos(data) {
  vmRepos = data;
  clearTimeout(vmReposPollTimer);
  vmReposPollTimer = null;
  if (['projects', 'setup'].includes(activeTab) && (data.repos || []).some(r => r.state === 'cloning')) {
    vmReposPollTimer = setTimeout(fetchVmRepos, 3000);
  }
  updateVmReposCard();
  updateProjectRepoField();
  if (activeTab === 'projects') renderProjectsList();
}

async function retryVmRepos() {
  vmReposMsg = '';
  vmReposMsgError = false;
  try {
    const res = await fetch('/api/ui/vm/repos/sync', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default' }),
    });
    const data = await res.json();
    if (res.ok) {
      applyVmRepos(data);
      return;
    }
    vmReposMsg = data.error || 'Could not clone repositories.';
  } catch (e) {
    vmReposMsg = String(e);
  }
  vmReposMsgError = true;
  updateVmReposCard();
}

async function ensureGithubReposLoaded() {
  if (vmGithubReposLoaded || vmGithubReposLoading || vmStatus?.state !== 'ready') return;
  vmGithubReposLoading = true;
  try {
    const res = await fetch('/api/ui/vm/repos/github?name=default', { cache: 'no-store' });
    if (res.ok) {
      const data = await res.json();
      vmGithubRepos = Array.isArray(data.repos)
        ? data.repos.map(r => r.repo).filter(Boolean).sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }))
        : [];
      vmGithubReposLoaded = true;
      updateProjectRepoField();
    }
  } catch (e) { /* ignore */ } finally {
    vmGithubReposLoading = false;
  }
}

async function saveVmReposList(nextRepos) {
  vmReposMsg = '';
  vmReposMsgError = false;
  const sorted = Array.from(new Set(nextRepos)).sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
  try {
    const res = await fetch('/api/ui/vm/repos', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', repos: sorted }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmReposMsg = data.error || 'Could not save repositories.';
      vmReposMsgError = true;
    } else {
      applyVmRepos(data);
    }
  } catch (e) {
    vmReposMsg = String(e);
    vmReposMsgError = true;
  }
  updateVmReposCard();
}

function removeVmRepo(repo) {
  const current = (vmRepos?.repos || []).map(r => r.repo).filter(r => r !== repo);
  saveVmReposList(current);
}

// The state of a repository that is not cloned, with a retry when nothing is cloning it; '' otherwise.
function renderVmRepoState(item) {
  const label = REPO_STATE_LABELS[item.state];
  if (!vmRepos?.vm_ready || !label || item.state === 'cloned') return '';
  return `<span class="repo-state${item.state === 'failed' ? ' failed' : ''}">${esc(label)}</span>`
    + (item.state === 'cloning' ? ''
      : `<button type="button" onclick="retryVmRepos()" title="Clone again" aria-label="Clone ${esc(item.repo)} again">↻</button>`);
}

function countOf(n, noun) {
  return `${n} ${noun}${n === 1 ? '' : 's'}`;
}

// How the checkout of a clone differs from the default branch on GitHub.
function renderRepoCheckout(checkout) {
  if (!checkout) return '';
  const { ahead, behind, changed, target, supported } = checkout;
  if (!supported) return `not on ${esc(target)}`;
  const parts = [];
  if (ahead) parts.push(`<span class="repo-ahead">${countOf(ahead, 'commit')} ahead</span>`);
  if (behind) parts.push(`<span title="As of the last fetch">${behind} behind</span>`);
  if (!ahead && !behind) parts.push('<span title="As of the last fetch">up to date</span>');
  if (changed) parts.push(`<span>${changed} uncommitted</span>`);
  return parts.join('<span aria-hidden="true"> · </span>');
}

// The VM's repositories, on the Projects tab.
function updateVmReposCard() {
  const card = document.getElementById('vm-repos-card');
  if (!card) return;
  card.hidden = !vmRepos;
  const msgEl = document.getElementById('vm-repos-msg');
  msgEl.textContent = vmReposMsg;
  msgEl.className = 'vm-msg' + (vmReposMsg ? (vmReposMsgError ? ' err' : ' ok') : '');
  const items = (vmRepos?.repos || []).slice()
    .sort((a, b) => String(a.repo || '').localeCompare(String(b.repo || ''), undefined, { sensitivity: 'base' }));
  const html = items.map(item => {
    const name = esc(JSON.stringify(item.repo));
    return `
    <div class="repo-row" title="${esc(['~/git/' + item.repo, item.error].filter(Boolean).join(' · '))}">
      <div class="repo-row-main">
        <span class="repo-row-name">${esc(item.repo)}</span>
        <span class="repo-row-status">${renderVmRepoState(item) || renderRepoCheckout(item.checkout)}</span>
      </div>
      ${item.checkout?.supported ? `<button type="button" class="ghost" onclick="pullRepo(${name})" aria-label="Pull ${esc(item.repo)}" ${reposPulling.has(item.repo) ? 'disabled' : ''}>${reposPulling.has(item.repo) ? 'Pulling…' : 'Pull'}</button>` : ''}
      ${item.checkout?.ahead ? `<button type="button" class="ghost" onclick="openRepoPush(${name})" aria-label="Push ${esc(item.repo)}">Push…</button>` : ''}
      <button type="button" class="repo-row-remove" onclick="removeVmRepo(${name})" title="Remove from the list; ~/git/${esc(item.repo)} is kept" aria-label="Remove ${esc(item.repo)}">×</button>
    </div>`;
  }).join('');
  // Polling must not take the focus away from a button.
  const listEl = document.getElementById('vm-repos-list');
  if (listEl.dataset.html !== html) {
    listEl.dataset.html = html;
    listEl.innerHTML = html;
  }
  const note = document.getElementById('vm-repos-note');
  note.textContent = !items.length ? 'No repositories yet. Add them in a project.'
    : vmRepos.vm_ready ? '' : 'Start the VM to see the state of the clones.';
  note.hidden = !note.textContent;
}

// Repositories being pulled from the list.
const reposPulling = new Set();

async function pullRepo(repo) {
  reposPulling.add(repo);
  vmReposMsg = '';
  updateVmReposCard();
  try {
    applyVmRepos(await postRepoAction('pull', { repo }));
    vmReposMsg = `Pulled ${repo}.`;
    vmReposMsgError = false;
  } catch (e) {
    vmReposMsg = `Could not pull ${repo}: ${e.message}`;
    vmReposMsgError = true;
  }
  reposPulling.delete(repo);
  updateVmReposCard();
}

// The open push dialog: { repo, review, error, busy }, where busy is 'review', 'push' or ''.
let repoPush = null;

function renderRepoPush() {
  const dialog = document.getElementById('repo-push-dialog');
  if (!repoPush) {
    if (dialog.open) dialog.close();
    return;
  }
  const { repo, review, error, busy } = repoPush;
  let body = '';
  if (review) {
    const { ahead, behind, changed, target, commits } = review;
    body = (ahead ? `<ul class="repo-push-commits">${commits.map(c => `
          <li><code>${esc(c.sha)}</code><span>${esc(c.subject)}<small>${esc(c.author)}, ${esc(fmtHumanTime(c.date))}</small></span></li>`).join('')}
        </ul>` : '<p>There are no commits to push.</p>')
      + (ahead > commits.length ? `<p class="meta">and ${ahead - commits.length} older</p>` : '')
      + (changed ? `<p class="meta">${countOf(changed, 'uncommitted file')} will not be pushed.</p>` : '')
      + (behind ? `<p class="dialog-error">origin/${esc(target)} has ${countOf(behind, 'commit')} that this checkout lacks. Rebase or merge first.</p>` : '');
  }
  if (busy === 'review') body = '<p class="meta" role="status">Fetching from GitHub…</p>';
  const canPush = review?.ahead && !review.behind && !busy && !error;
  dialog.innerHTML = `
    <h2 id="repo-push-title">Push ${esc(repo)}</h2>
    ${body}
    ${error ? `<p class="dialog-error" role="alert">${esc(error)}</p>` : ''}
    <div class="vm-actions">
      ${review && !error ? `<button type="button" class="approve" onclick="pushRepo()" ${canPush ? '' : 'disabled'}>${busy === 'push' ? 'Pushing…' : `Push to ${esc(review.target)}`}</button>` : ''}
      ${error || review?.behind ? '<button type="button" class="ghost" onclick="reviewRepoPush()">Check again</button>' : ''}
      <button type="button" class="ghost" onclick="closeRepoPush()">${busy === 'push' ? 'Close' : 'Cancel'}</button>
    </div>`;
  if (!dialog.open) dialog.showModal();
}

function openRepoPush(repo) {
  vmReposMsg = '';
  updateVmReposCard();
  repoPush = { repo, review: null, error: '', busy: '' };
  reviewRepoPush();
}

function closeRepoPush() {
  repoPush = null;
  renderRepoPush();
}

async function postRepoAction(action, body) {
  const res = await fetch('/api/ui/vm/repos/' + action, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: 'default', ...body }),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

// Fetches from GitHub and lists the commits, so that only what is shown gets pushed.
async function reviewRepoPush() {
  const current = repoPush;
  Object.assign(current, { review: null, error: '', busy: 'review' });
  renderRepoPush();
  try {
    current.review = await postRepoAction('review', { repo: current.repo });
  } catch (e) {
    current.error = e.message;
  }
  current.busy = '';
  if (repoPush === current) renderRepoPush();
  fetchVmRepos();
}

async function pushRepo() {
  const current = repoPush;
  const { repo, review } = current;
  current.busy = 'push';
  renderRepoPush();
  let failed = '';
  try {
    applyVmRepos(await postRepoAction('push', { repo, head: review.head, target: review.target }));
  } catch (e) {
    failed = e.message;
  }
  if (repoPush === current && failed) {
    Object.assign(current, { error: failed, busy: '' });
    renderRepoPush();
    return;
  }
  // The dialog may have been closed, or opened for another repository, in the meantime.
  if (repoPush === current) closeRepoPush();
  vmReposMsg = failed ? `Could not push ${repo}: ${failed}`
    : `Pushed ${countOf(review.ahead, 'commit')} of ${repo} to ${review.target}.`;
  vmReposMsgError = Boolean(failed);
  updateVmReposCard();
}

async function fetchVmStatus() {
  const prevState = vmStatus?.state;
  try {
    const res = await fetch('/api/ui/vm', { cache: 'no-store' });
    const data = await res.json();
    if (!res.ok) {
      vmStatus = { error: data.error || 'VM status unavailable.' };
    } else {
      vmStatus = data;
      if (prevState !== 'ready' && data.state === 'ready') {
        vmGithubReposLoaded = false;
        fetchVmAuth();
        fetchVmRepos();
        ensureGithubReposLoaded();
      }
    }
  } catch (e) {
    vmStatus = { error: String(e) };
  }
  maybeStartVmOnboarding();
  if (activeTab === 'vm') {
    updateVmView();
    updateVmAuthCard();
    if (vmStatus.state) vmTabEntered = false;
  }
  else if (activeTab === 'setup') updateVmOnboarding();
}

// Shows the saved settings, unless they are being changed.
function updateVmSettings() {
  const root = document.getElementById('vm-settings');
  if (!root || vmSettingsDirty) return;
  const s = vmStatus;
  const inSetup = vmOnboardingState === 'active' && !s.system_disk_exists;
  const signature = JSON.stringify([
    inSetup, s.settings, s.system_disk_exists, s.data_disk_exists, s.host_ram?.total_gb, s.host_cpus,
  ]);
  if (signature === vmSettingsSignature) return;
  vmSettingsSignature = signature;
  if (inSetup) {
    root.innerHTML = '<p class="meta">Choose the size and agents in the first-use setup.</p>';
    return;
  }
  const { ram_gb, install_agents, ...sizes } = s.settings;
  vmSetupRamGb = ram_gb;
  vmSetupSizes = sizes;
  vmSetupRamChosen = true;
  vmSetupAgents = new Set(install_agents);
  root.innerHTML = `
    ${vmOptionsHtml(Math.max(vmSetupRamMax(), vmSetupRamGb))}
    <p class="meta">Changes apply when the VM next starts. Disks can only be made bigger. Agents you clear are uninstalled then, but keep their logins and sessions in case you add them back.</p>
    <div class="vm-actions"><button type="button" class="approve" onclick="saveVmSettings()">Save settings</button></div>`;
}

async function saveVmSettings() {
  if (vmBusy) return;
  vmBusy = true;
  vmMessage = '';
  vmMessageError = false;
  updateActiveVmUi();
  try {
    const res = await fetch('/api/ui/vm/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ settings: vmSetupSettings() }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmMessage = data.error || 'Could not save the settings.';
      vmMessageError = true;
    } else {
      vmStatus = data;
      vmSettingsDirty = false;
      vmMessage = ['stopped', 'error'].includes(data.state)
        ? 'Settings saved.' : 'Settings saved. Restart the VM to apply them.';
      vmMessageError = false;
    }
  } catch (e) {
    vmMessage = String(e);
    vmMessageError = true;
  } finally {
    vmBusy = false;
    if (activeTab === 'vm') updateVmView();
  }
}

function openVmLogsForOperation() {
  if (vmPane === 'log') return;
  vmPane = 'log';
  vmLogsAuto = true;
}

function toggleVmLogs(forceOpen = null) {
  const open = forceOpen !== null ? Boolean(forceOpen) : vmPane !== 'log';
  vmLogsAuto = false;
  if (open) vmPane = 'log';
  else if (vmPane === 'log') vmPane = null;
  if (vmPane !== 'log') vmLogsExpanded = false;
  if (activeTab === 'vm') updateVmView();
}

function toggleVmPane(pane) {
  if (pane === 'terminal') {
    if (vmPane === 'terminal') {
      vmPane = null;
    } else if (vmTerm) {
      vmPane = 'terminal';
      vmLogsExpanded = false;
    } else {
      vmLogsExpanded = false;
      openVmTerminal('shell');
      return;
    }
    if (activeTab === 'vm') updateVmView();
  } else {
    toggleVmLogs();
  }
}

function toggleVmLogsExpand() {
  vmLogsExpanded = !vmLogsExpanded;
  vmLogsAuto = false;
  if (vmLogsExpanded) vmPane = 'log';
  if (activeTab === 'vm') updateVmView();
}

async function runVmAction(action) {
  if (vmBusy) return;
  if (action === 'reset-system' && !window.confirm('Reset system disk (system.qcow2)?\n\nPersistent /home data (data.qcow2) will be preserved, but ad-hoc OS packages will be cleared.')) {
    return;
  }
  if (action === 'reset-data' && !window.confirm('Reset user data disk (data.qcow2)?\n\nAll files in /home/flynn will be deleted. Saved SSH keys, Git config, and AI/GitHub authorizations in Yolodesk will be backed up and restored on next start.')) {
    return;
  }
  vmBusy = true;
  const isPower = action === 'start' || action === 'stop';
  const clickedAt = Date.now();
  if (isPower) vmPowerPending = action;
  openVmLogsForOperation();
  vmMessage = '';
  vmMessageError = false;
  updateActiveVmUi();
  try {
    const payload = { name: 'default' };
    if (activeTab === 'setup' && vmOnboardingState === 'active'
        && (action === 'build' || (action === 'start' && !vmStatus?.system_disk_exists))) {
      payload.settings = vmSetupSettings();
      if (action === 'build') payload.start_after_build = true;
    }
    const res = await fetch('/api/ui/vm/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      vmMessage = data.error || 'Action failed.';
      vmMessageError = true;
    } else {
      vmStatus = data;
      vmMessage = '';
    }
  } catch (e) {
    vmMessage = String(e);
    vmMessageError = true;
  } finally {
    vmBusy = false;
    if (isPower) {
      if (vmMessageError) {
        vmPowerPending = null;
      } else {
        setTimeout(() => {
          vmPowerPending = null;
          updateActiveVmUi();
        }, Math.max(0, VM_POWER_PENDING_MS - (Date.now() - clickedAt)));
      }
    }
    updateActiveVmUi();
  }
}

let resettingAll = false;

function openResetAll() {
  const dialog = document.getElementById('reset-all-dialog');
  dialog.innerHTML = `
    <h2 id="reset-all-title">Reset all data?</h2>
    <p>This cannot be undone. It deletes:</p>
    <ul>
      <li>the VM with all its files, including <strong>commits that are not pushed</strong></li>
      <li>projects, sessions and VM settings</li>
      <li>saved logins, keys and the Git identity</li>
      <li>your rules, the log and the AI usage history</li>
    </ul>
    <p class="meta">The downloaded VM base image is kept. Access already granted to agents is not revoked at GitHub or the AI providers.</p>
    <p id="reset-all-msg" class="dialog-error" role="alert"></p>
    <div class="vm-actions">
      <button id="reset-all-btn" type="button" class="deny" onclick="resetAll()">Delete everything</button>
      <button type="button" class="ghost" autofocus onclick="document.getElementById('reset-all-dialog').close()">Cancel</button>
    </div>`;
  dialog.showModal();
}

async function resetAll() {
  if (resettingAll) return;
  resettingAll = true;
  document.getElementById('reset-all-btn').disabled = true;
  try {
    const res = await fetch('/api/ui/reset-all', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
    if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
  } catch (e) {
    resettingAll = false;
    document.getElementById('reset-all-msg').textContent = e.message;
    document.getElementById('reset-all-btn').disabled = false;
    return;
  }
  document.getElementById('reset-all-dialog').innerHTML = `
    <h2 id="reset-all-title">Resetting…</h2>
    <p role="status">Yolodesk is deleting its data and restarting. The setup opens when it is done.</p>
    <p class="meta">If you run the server by hand rather than with Docker or systemd, start it again now.</p>`;
  // Until it has restarted, the server answers 503 or not at all.
  for (;;) {
    await new Promise(resolve => setTimeout(resolve, 1000));
    try {
      if ((await fetch('/api/status', { cache: 'no-store' })).ok) break;
    } catch (e) { /* not back yet */ }
  }
  try {
    localStorage.clear();
    sessionStorage.clear();
  } catch (e) { /* storage is off */ }
  location.replace('/setup');
}

async function toggleVmAutostart(enabled) {
  try {
    const res = await fetch('/api/ui/vm/autostart', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', autostart: Boolean(enabled) }),
    });
    const data = await res.json();
    if (res.ok) {
      vmStatus = data;
      updateVmView();
    } else {
      vmMessage = data.error || 'Could not update auto-start.';
      vmMessageError = true;
      updateVmView();
    }
  } catch (e) {
    vmMessage = String(e);
    vmMessageError = true;
    updateVmView();
  }
}

function fmtVmUptime(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${s % 60}s`;
  return `${s}s`;
}

function updateVmView() {
  const statusEl = document.getElementById('vm-status-card');
  const logsEl = document.getElementById('vm-logs');
  const msgEl = document.getElementById('vm-msg');
  if (!statusEl) return;
  const s = vmStatus;
  if (!s) {
    statusEl.innerHTML = '<div class="meta">Loading VM status…</div>';
    return;
  }
  if (!s.state && s.error) {
    statusEl.innerHTML = `<div class="vm-msg err">${esc(s.error)}</div>`;
    return;
  }
  const st = s.state || 'stopped';
  const activeOp = st === 'building' || st === 'booting' || st === 'provisioning' || st === 'stopping' || st === 'error';
  if (activeOp && !vmPrevActiveOp) {
    openVmLogsForOperation();
  } else if (!activeOp && vmLogsAuto && vmTabEntered && !vmBusy && !vmPowerPending) {
    if (vmPane === 'log') vmPane = null;
    vmLogsAuto = false;
  }
  vmPrevActiveOp = activeOp;
  const canBuild = (st === 'stopped' || st === 'error') && Boolean(s.kvm_available) && !vmBusy;
  const canStart = (st === 'stopped' || st === 'error') && Boolean(s.kvm_available) && Boolean(s.base_exists) && !vmBusy;
  const canStop = (st === 'booting' || st === 'provisioning' || st === 'ready') && !vmBusy;
  // One power button: Stop while the VM is up, Start otherwise. Ignoring the second click of a
  // double-click keeps it from stopping a VM that the first click has just started.
  const showStop = st === 'booting' || st === 'provisioning' || st === 'ready';
  const powerBtn = vmPowerPending === 'start'
    ? '<button type="button" class="approve" disabled>Starting</button>'
    : vmPowerPending === 'stop' || st === 'stopping'
    ? '<button type="button" class="deny" disabled>Stopping</button>'
    : showStop
    ? `<button type="button" class="deny" onclick="if (event.detail < 2) runVmAction('stop')" ${canStop ? '' : 'disabled'}>Stop</button>`
    : `<button type="button" class="approve" onclick="if (event.detail < 2) runVmAction('start')" ${canStart ? '' : 'disabled'}>Start</button>`;
  const canRestart = st === 'ready' && !vmBusy;
  const canReset = st !== 'building' && st !== 'stopping' && Boolean(s.system_disk_exists) && !vmBusy;
  const canResetData = st !== 'building' && st !== 'stopping' && Boolean(s.data_disk_exists) && !vmBusy;
  const stStats = s.stats;
  let statsHtml = '';
  const has = v => v !== null && v !== undefined;
  const gb = v => Number(v).toFixed(1);
  const gauge = (label, pct, sub) => {
      const p = Math.max(0, Math.min(100, Number(pct) || 0));
      const lvl = p >= 90 ? ' crit' : p >= 75 ? ' warn' : '';
      return `<div class="vm-gauge${lvl}" role="meter" aria-label="${esc(label)}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${p}">
        <div class="vm-gauge-top"><span class="vm-gauge-label">${esc(label)}</span><span class="vm-gauge-val">${Math.round(p)}<small>%</small></span></div>
        <div class="vm-gauge-track"><div class="vm-gauge-fill" style="width:${p}%"></div></div>
        <div class="vm-gauge-sub">${esc(sub)}</div>
      </div>`;
    };
  const hd = s.host_disk;
  const hr = s.host_ram;
  const hostGauges = [];
  if (hr && has(hr.pct)) {
    hostGauges.push(gauge('host RAM', hr.pct, `${gb(hr.used_gb)} / ${gb(hr.total_gb)} GiB · ${gb(hr.free_gb)} avail`));
  }
  if (hd && has(hd.pct)) {
    hostGauges.push(gauge('host disk (qcow2)', hd.pct, `${gb(hd.used_gb)} / ${gb(hd.total_gb)} GiB · ${gb(hd.free_gb)} free`));
  }
  if (st === 'ready' && stStats) {
    const diskSub = (used, total) => has(used) && has(total) ? `${gb(used)} / ${gb(total)} GiB` : '';
    const gauges = [
      gauge('CPU', stStats.cpu_pct, `load ${Number(stStats.load_1m || 0).toFixed(2)}${stStats.ncpu ? ` · ${stStats.ncpu} cores` : ''}`),
      gauge('RAM', stStats.ram_pct, `${gb(stStats.ram_used_mb / 1024)} / ${gb(stStats.ram_total_mb / 1024)} GiB`),
    ];
    if (has(stStats.disk_sys_pct)) gauges.push(gauge('fs:/', stStats.disk_sys_pct, diskSub(stStats.disk_sys_used_gb, stStats.disk_sys_total_gb)));
    if (has(stStats.disk_data_pct)) gauges.push(gauge('fs:/persist', stStats.disk_data_pct, diskSub(stStats.disk_data_used_gb, stStats.disk_data_total_gb)));
    gauges.push(...hostGauges);
    const textCell = (label, value, cls) => `<div class="vm-gauge vm-gauge-text${cls}">
        <div class="vm-gauge-top"><span class="vm-gauge-label">${esc(label)}</span><span class="vm-gauge-val">${esc(value)}</span></div>
      </div>`;
    gauges.push(textCell('processes', String(stStats.procs), ' first'));
    gauges.push(textCell('uptime', fmtVmUptime(stStats.uptime_sec), ''));
    statsHtml = `<div class="vm-gauges">${gauges.join('')}</div>`;
  } else if (hostGauges.length) {
    statsHtml = `<div class="vm-gauges">${hostGauges.join('')}</div>`;
  }
  statusEl.innerHTML = `
    <div class="vm-head">
      <div>
        <strong>${esc(s.hostname || 'vm:default')}</strong>
        <span class="pill vm-state-${esc(st)}">${esc(st)}</span>
      </div>
      <label class="auto-toggle" title="Automatically start this VM when Yolodesk starts">
        <input type="checkbox" id="vm-autostart-toggle" onchange="toggleVmAutostart(this.checked)" ${s.autostart ? 'checked' : ''}>
        <span>Auto-start</span>
      </label>
    </div>
    ${s.kvm_available ? '' : '<div class="vm-msg err">KVM unavailable — cannot build or start the VM.</div>'}
    ${statsHtml}
    ${s.error ? `<div class="vm-msg err">${esc(s.error)}</div>` : ''}
    <div class="vm-actions">
      ${powerBtn}
      <button type="button" class="ghost" onclick="runVmAction('restart')" ${canRestart ? '' : 'disabled'}>Restart</button>
      <button type="button" class="ghost" onclick="runVmAction('build')" ${canBuild ? '' : 'disabled'}>${s.base_exists ? 'Rebuild base' : 'Build base'}</button>
      <button type="button" class="ghost" onclick="runVmAction('reset-system')" ${canReset ? '' : 'disabled'}>Reset system disk</button>
      <button type="button" class="ghost" onclick="runVmAction('reset-data')" ${canResetData ? '' : 'disabled'}>Reset data disk</button>
      <span class="vm-pane-toggle" role="group" aria-label="Log / Terminal">
        <button type="button" class="ghost${vmPane === 'log' ? ' active' : ''}" aria-pressed="${vmPane === 'log'}" onclick="toggleVmPane('log')">Log</button>
        <button type="button" class="ghost vm-term-open-btn${vmPane === 'terminal' ? ' active' : ''}" aria-pressed="${vmPane === 'terminal'}" onclick="toggleVmPane('terminal')" ${st === 'ready' || vmTerm ? '' : 'disabled'}>Terminal</button>
      </span>
    </div>`;
  const termBtns = document.querySelectorAll('.vm-term-open-btn');
  termBtns.forEach(btn => { btn.disabled = st !== 'ready' && !vmTerm; });
  const authCard = document.getElementById('vm-auth-card');
  if (authCard) authCard.classList.toggle('vm-card-dim', st !== 'ready');
  updateVmSettings();
  if (msgEl) {
    msgEl.textContent = vmMessage;
    msgEl.className = 'vm-msg' + (vmMessage ? (vmMessageError ? ' err' : ' ok') : '');
  }
  const logsWrap = document.getElementById('vm-logs-wrap');
  const expandBtn = document.getElementById('vm-logs-expand-btn');
  const showLogs = vmPane === 'log';
  const termHost = document.getElementById('vm-term-host');
  if (termHost) {
    const showTerm = vmPane === 'terminal' && Boolean(vmTerm);
    const wasHidden = termHost.hidden;
    termHost.hidden = !showTerm;
    if (showTerm && wasHidden) vmTerm.focus();
  }
  if (logsWrap) {
    logsWrap.hidden = !showLogs;
    logsWrap.classList.toggle('expanded', showLogs && vmLogsExpanded);
  }
  if (expandBtn) {
    expandBtn.hidden = vmLogsExpanded;
  }
  const closeBtn = document.getElementById('vm-logs-close-btn');
  if (closeBtn) closeBtn.hidden = !vmLogsExpanded;
  if (logsEl && showLogs) {
    const atBottom = logsEl.scrollHeight - logsEl.scrollTop - logsEl.clientHeight < 24;
    const text = Array.isArray(s.logs) && s.logs.length ? s.logs.join('\n') : 'No logs yet.';
    const textEl = document.getElementById('vm-logs-text') || logsEl;
    if (textEl.textContent !== text) {
      textEl.textContent = text;
      if (atBottom) logsEl.scrollTop = logsEl.scrollHeight;
    }
  }
}

function vmAuthCardContentHtml(setup = false) {
  return `
    <div class="vm-head">
      <strong>Accounts</strong>
      <div class="setup-actions">
        <button type="button" class="ghost" onclick="fetchVmAuth()">Refresh</button>
        ${setup ? '<button type="button" class="approve" onclick="finishVmSetupAccounts()">Done</button>' : ''}
      </div>
    </div>
    <div id="vm-auth-list" class="vm-auth-list"></div>
    <details id="vm-or-details" class="vm-auth-list" hidden ontoggle="if (this.open) fetchOpenrouter()">
      <summary class="vm-auth-row">
        <span id="or-dot" class="vm-auth-dot idle" aria-hidden="true"></span>
        <strong>OpenRouter</strong>
        <span id="or-current" class="vm-auth-account"></span>
      </summary>
      <div class="or-settings">
        <div class="vm-row">
          <input id="or-key" type="password" aria-label="OpenRouter API key" placeholder="Paste API key (sk-or-…)" autocomplete="off" onkeydown="if(event.key==='Enter'){event.preventDefault();saveOpenrouterKey();}">
          <button id="or-key-save" type="button" class="approve" onclick="saveOpenrouterKey()">Save key</button>
          <button id="or-key-remove" type="button" class="ghost" onclick="saveOpenrouterKey(true)" hidden>Remove key</button>
        </div>
        <div class="vm-row">
          <label for="or-budget">Weekly budget, USD</label>
          <input id="or-budget" class="or-budget" type="number" min="0.01" step="any" inputmode="decimal">
          <button type="button" class="ghost" onclick="saveOpenrouterBudget()">Save budget</button>
        </div>
        <span class="meta">The budget only sets the AI usage scale and does not stop running sessions. For a hard limit, set one on the key in OpenRouter.</span>
        <div id="or-presets"></div>
        <div class="vm-row">
          <div class="or-model-picker">
            <input id="or-preset-model" type="text" role="combobox" aria-autocomplete="list"
              aria-controls="or-model-suggestions" aria-expanded="false" aria-haspopup="listbox"
              aria-label="OpenRouter model" placeholder="Model, e.g. ~moonshotai/kimi-latest"
              autocomplete="off" autocapitalize="off" spellcheck="false"
              oninput="openrouterModelSuggestionIndex = -1; renderOpenrouterModelSuggestions()"
              onfocus="renderOpenrouterModelSuggestions()" onblur="closeOpenrouterModelSuggestions()"
              onkeydown="handleOpenrouterModelKey(event)">
            <ul id="or-model-suggestions" class="or-model-suggestions" role="listbox" hidden></ul>
          </div>
          <input id="or-preset-name" type="text" aria-label="Preset name" placeholder="Name: or-…" autocomplete="off" spellcheck="false">
          <button id="or-preset-save" type="button" class="approve" onclick="saveOpenrouterPreset()">Add preset</button>
          <button id="or-preset-cancel" type="button" class="ghost" onclick="editOpenrouterPreset(null)" hidden>Cancel</button>
        </div>
        <p id="or-msg" class="vm-msg" role="status"></p>
      </div>
    </details>
    <details id="vm-git-details" class="vm-auth-list">
      <summary class="vm-auth-row">
        <span id="vm-git-dot" class="vm-auth-dot idle" aria-hidden="true"></span>
        <strong>Git identity</strong>
        <span id="vm-git-current" class="vm-auth-account"><span id="vm-git-current-name"></span><span id="vm-git-current-email" class="vm-git-current-email"></span></span>
      </summary>
      <div class="vm-auth-more vm-row">
        <input id="vm-git-name" type="text" aria-label="Git user.name" placeholder="Git user.name" oninput="vmGitDirty = true">
        <input id="vm-git-email" type="email" aria-label="Git user.email" placeholder="Git user.email" oninput="vmGitDirty = true">
        <button type="button" class="approve" onclick="saveVmGitConfig(this)">Save</button>
      </div>
    </details>
    <p id="vm-auth-msg" class="vm-msg" role="status"></p>`;
}

function renderSetupView(app) {
  let root = document.getElementById('setup-page');
  if (!root || root.parentElement !== app) {
    vmSetupRenderSignature = '';
    app.innerHTML = `
      <section id="setup-page" class="setup-page">
        <div class="setup-intro">
          <div class="meta">YOLODESK · FIRST USE</div>
          <h2>Welcome to Yolodesk</h2>
          <p>Prepare your isolated coding environment and connect it to GitHub.</p>
        </div>
        <div id="setup-onboarding" class="card setup-onboarding-card"></div>
        <div id="vm-auth-card" class="card" hidden>${vmAuthCardContentHtml(true)}</div>
        <div id="vm-login-box" class="card vm-login-box" hidden>
          <div id="vm-login-head" class="vm-head"></div>
          <div id="vm-login-actions" class="vm-actions" style="margin-top:0; align-items:center"></div>
          <div id="vm-login-input-row" class="vm-row">
            <input id="vm-login-input" type="text" placeholder="Paste authorization code from browser" autocomplete="off" onkeydown="if(event.key==='Enter'){event.preventDefault();submitVmLogin();}">
            <button type="button" class="approve" onclick="submitVmLogin()">Submit</button>
          </div>
          <details class="vm-login-log">
            <summary class="meta">Console output</summary>
            <div class="vm-row">
              <button id="vm-login-send-enter" type="button" class="ghost" onclick="submitVmLogin('')" hidden>Send Enter</button>
            </div>
            <pre id="vm-login-logs" class="vm-logs" style="max-height:200px">No login logs yet.</pre>
          </details>
        </div>
        <div id="setup-project" hidden><div id="projects-form-host"></div></div>
      </section>`;
    fetchVmStatus();
    fetchVmAuth();
    fetchVmLoginStatus();
  }
  updateVmOnboarding();
  updateVmAuthCard();
  updateVmLoginBox();
}

function renderVmView(app) {
  let root = document.getElementById('vm-view');
  if (!root || root.parentElement !== app) {
    vmTabEntered = true;
    vmSettingsDirty = false;
    vmSettingsSignature = '';
    vmGitDirty = false;
    openrouterEditing = null;
    app.innerHTML = `
      <div id="vm-view" class="layout">
        <div class="card">
          <div id="vm-status-card"></div>
          <div id="vm-term-host" class="vm-term-host" hidden></div>
          <div id="vm-logs-wrap" class="vm-logs-inline" hidden>
            <div class="vm-logs-inline-head">
              <button id="vm-logs-expand-btn" type="button" class="ghost" onclick="toggleVmLogsExpand()">Open <span aria-hidden="true">↗</span></button>
              <button id="vm-logs-close-btn" type="button" class="ghost" onclick="toggleVmLogsExpand()" aria-label="Close" title="Close" hidden>✕</button>
            </div>
            <pre id="vm-logs" class="vm-logs"><span id="vm-logs-text">No logs yet.</span></pre>
          </div>
        </div>
        <div id="vm-auth-card" class="card">
          ${vmAuthCardContentHtml()}
          <div id="vm-login-box" class="vm-login-box" hidden>
            <div id="vm-login-head" class="vm-head"></div>
            <div id="vm-login-actions" class="vm-actions" style="margin-top:0; align-items:center"></div>
            <div id="vm-login-input-row" class="vm-row">
              <input id="vm-login-input" type="text" placeholder="Paste authorization code from browser" autocomplete="off" onkeydown="if(event.key==='Enter'){event.preventDefault();submitVmLogin();}">
              <button type="button" class="approve" onclick="submitVmLogin()">Submit</button>
            </div>
            <details class="vm-login-log">
              <summary class="meta">Console output</summary>
              <div class="vm-row">
                <button id="vm-login-send-enter" type="button" class="ghost" onclick="submitVmLogin('')" hidden>Send Enter</button>
              </div>
              <pre id="vm-login-logs" class="vm-logs" style="max-height:200px">No login logs yet.</pre>
            </details>
          </div>
        </div>
        <div class="card">
          <div class="vm-head"><strong>VM settings</strong></div>
          <div id="vm-settings"></div>
          <p id="vm-msg" class="vm-msg" role="status"></p>
        </div>
        <div class="card">
          <div class="vm-head"><strong>Start over</strong></div>
          <p class="meta">Deletes the VM and everything saved in Yolodesk, then opens the first-use setup.</p>
          <div class="vm-actions"><button type="button" class="deny" onclick="openResetAll()">Reset all data</button></div>
        </div>
        ${IN_APP ? '' : '<p class="app-download"><a href="/download/yolodesk.apk">Download the Android app</a></p>'}
      </div>`;
    fetchVmStatus();
    fetchVmAuth();
    fetchVmLoginStatus();
    fetchOpenrouter();
  }
  updateVmView();
  updateVmAuthCard();
  updateVmLoginBox();
}

function render() {
  document.body.classList.toggle('session-terminal-open', activeTab === 'sessions' && Boolean(selectedSession));
  document.body.classList.toggle('setup-onboarding', activeTab === 'setup');
  const pendingCount = state.pending.reduce((acc, req) => {
    const subs = (req.subcommands || []).filter(sc => sc.status === 'pending');
    return acc + (subs.length ? subs.length : 1);
  }, 0);
  titlePending = pendingCount;
  updateTitle();
  setFavicon(pendingCount > 0);
  renderApprovalQueue(pendingCount);

  const app = document.getElementById('app');
  if (activeTab === 'live') {
    if (!editingRuleId || !document.getElementById('edit-val-' + editingRuleId)) {
      app.innerHTML = '<div class="layout">' + renderRules() + '</div>';
    }
  } else if (activeTab === 'usage') {
    app.innerHTML = renderUsage();
  } else if (activeTab === 'sessions') {
    renderSessionsView(app);
  } else if (activeTab === 'projects') {
    renderProjectsView(app);
  } else if (activeTab === 'vm') {
    renderVmView(app);
  } else if (activeTab === 'setup') {
    renderSetupView(app);
  } else {
    const hasFilter = Boolean(
      historyRuleFilter
      || historyFilters.status !== 'all'
      || historyFilters.source !== 'all'
    );
    const items = state.history.filter(req => {
      const d = req.decision || {};
      const labels = Array.isArray(d.labels) ? d.labels : [];
      if (historyRuleFilter) {
        const hitRule = d.rule_id === historyRuleFilter || req.ask_rule_id === historyRuleFilter
          || (Array.isArray(d.rule_ids) && d.rule_ids.includes(historyRuleFilter))
          || (Array.isArray(req.subcommands) && req.subcommands.some(sc => sc.rule_id === historyRuleFilter || sc.ask_rule_id === historyRuleFilter));
        if (!hitRule) return false;
      }
      if (historyFilters.status === 'approved' && req.status !== 'approved') return false;
      if (historyFilters.status === 'denied' && req.status !== 'denied') return false;
      if (historyFilters.status === 'other' && (req.status === 'approved' || req.status === 'denied')) return false;
      if (historyFilters.source === 'non-rule' && (labels.includes('rule') || labels.includes('prior'))) return false;
      if (historyFilters.source === 'lazy' && !labels.includes('lazy')) return false;
      if (historyFilters.source === 'click' && !labels.includes('click')) return false;
      if (historyFilters.source === 'ai-review' && !labels.includes('ai-review') && !isPython(req)) return false;
      if (historyFilters.source === 'rule' && !labels.includes('rule') && !labels.includes('prior')) return false;
      return true;
    });

    const renderFilterPills = (key, ariaLabel, modes) =>
      `<span class="sort-pills" role="group" aria-label="${esc(ariaLabel)}">` +
      modes.map(([mode, label, tip = '']) =>
        `<button type="button" class="sort-btn${historyFilters[key] === mode ? ' active' : ''}" onclick="setHistoryFilter('${key}','${mode}')"${tip ? ` title="${esc(tip)}"` : ''}>${esc(label)}</button>`
      ).join('') + `</span>`;

    let filterBar = '';
    if (state.history.length || hasFilter) {
      const statusPills = renderFilterPills('status', 'Filter by status', HISTORY_STATUS_MODES);
      const sourcePills = renderFilterPills('source', 'Filter by decision source', HISTORY_SOURCE_MODES);
      const countText = hasFilter ? `${items.length}/${state.history.length}` : `${state.history.length}`;
      const clearBtn = hasFilter ? `<button type="button" class="ghost filter-clear" onclick="clearHistoryFilter()">Clear</button>` : '';
      let ruleRow = '';
      if (historyRuleFilter) {
        const ruleObj = state.rules.find(r => r.id === historyRuleFilter);
        const label = ruleObj ? ruleDisplayLabel(ruleObj) : historyRuleFilter;
        ruleRow = `<div class="filter-row"><span>Rule: <code class="rule-code">${esc(label)}</code></span><button type="button" class="ghost filter-clear" onclick="clearHistoryRuleFilter()" title="Remove rule filter" aria-label="Remove rule filter">×</button></div>`;
      }
      filterBar = `<div class="filter-bar"><div class="filter-row">${statusPills}${sourcePills}<span class="filter-meta"><span>${countText}</span>${clearBtn}</span></div>${ruleRow}</div>`;
    }
    if (!items.length) {
      app.innerHTML = filterBar + `<div class="empty">${hasFilter ? 'No history entries match the active filters.' : 'No decisions yet.'}</div>`;
      return;
    }
    app.innerHTML = filterBar + items.map(req => {
      // The session's agent preset when it was started from New session, else the runtime.
      const rt = req.agent_preset || req.preset || (req.context && req.context.runtime) || 'agent';
      const projectPill = renderProjectPill(requestProjectName(req));
      const d = req.decision || {};
      // Generated reasons ("Matched rule (...)", "Approved in UI", ...) are
      // never shown: the labels say where a decision came from.
      const reason = isGeneratedReason(d.reason) ? '' : (d.reason || '');
      const ruleIds = [];
      if (d.rule_id) ruleIds.push(d.rule_id);
      if (Array.isArray(d.rule_ids)) {
        for (const id of d.rule_ids) if (id && !ruleIds.includes(id)) ruleIds.push(id);
      }
      if (Array.isArray(req.subcommands)) {
        for (const sc of req.subcommands) if (sc.rule_id && !ruleIds.includes(sc.rule_id)) ruleIds.push(sc.rule_id);
      }
      const ruleLinks = ruleIds.map(rid => {
        const ruleObj = state.rules.find(r => r.id === rid);
        if (!ruleObj) return '';
        const lbl = ruleDisplayLabel(ruleObj) || rid;
        const link = `<a href="#rule-${esc(rid)}" class="rule-jump-link" onclick="jumpToRule('${esc(rid)}');return false;" title="Jump to rule: ${esc(lbl)}">↳ ${esc(lbl)}</a>`;
        return ruleObj.bundled ? `<span class="log-rule">${link}${bundledBadge()}</span>` : link;
      }).filter(Boolean).join(' ');
      return `
        <div class="card log-card">
          <div class="card-head">
            <div>${projectPill ? projectPill + ' ' : ''}<span class="pill ${esc(rt)}">${esc(rt)}</span> ${toolLabel(req)} <span class="status-${esc(req.status)}">${esc(req.status)}</span>${renderDecisionLabels(req)}</div>
            <div class="meta">${ruleLinks}<span>${esc(reason)}</span></div>
          </div>
          ${renderCallBody(req, req, 'h-' + req.id, `${fmtWaited(req)}<span title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span>`)}
        </div>`;
    }).join('');
  }
}

setTab(tabFromPath(), false);
if (activeTab !== 'vm' && activeTab !== 'projects' && activeTab !== 'setup') fetchVmStatus();
fetchState();
// Header dot: green while GET /api/status answers OK, red otherwise.
let statusChecking = false;
async function checkStatus() {
  if (statusChecking) return;
  statusChecking = true;
  let online = false;
  try {
    const res = await fetch('/api/status', { cache: 'no-store', signal: AbortSignal.timeout(2500) });
    online = res.ok && (await res.json()).status === 'OK';
  } catch (e) { /* offline */ }
  statusChecking = false;
  const dot = document.getElementById('status-dot');
  const label = online ? `${APP_TITLE} is online` : `${APP_TITLE} is offline`;
  dot.classList.toggle('online', online);
  dot.title = label;
  dot.setAttribute('aria-label', label);
  dot.hidden = false;
  setFavicon(titlePending > 0);
}
checkStatus();
setInterval(checkStatus, 3000);

const ev = new EventSource('/api/ui/events');
ev.onmessage = () => fetchState();
ev.onerror = () => checkStatus();
ev.onopen = () => checkStatus();
setInterval(fetchState, 5000);
// The agent reports at most every 15 s; polling often only picks up
// a finished refresh sooner.
// The usage tab polls every 3s; elsewhere every 15s for the header strip.
let usageTick = 0;
setInterval(() => { if (activeTab === 'usage' || ++usageTick % 5 === 0) fetchUsage(); }, 3000);
fetchUsage();
setInterval(() => { if (activeTab === 'sessions') fetchSessions(); }, 10000);
// Sessions commit to the clones at any time.
setInterval(() => { if (activeTab === 'projects' && !document.hidden && vmStatus?.state === 'ready') fetchVmRepos(); }, 15000);
setInterval(() => {
  if (activeTab === 'vm' || activeTab === 'projects' || activeTab === 'setup') {
    fetchVmStatus();
    if (vmLogin?.active) fetchVmLoginStatus();
  }
}, 2000);

new ResizeObserver(([entry]) => {
  document.body.style.setProperty('--header-height', entry.target.offsetHeight + 'px');
}).observe(document.querySelector('header'));
