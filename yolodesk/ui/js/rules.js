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
const ICON_CHECKBOX = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2"/><path d="m8 12.5 3 3 5.5-6.5"/></svg>';
const ICON_PAPERCLIP = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m21 11.5-8.8 8.8a5.5 5.5 0 0 1-7.8-7.8l8.8-8.8a3.7 3.7 0 0 1 5.2 5.2l-8.8 8.8a1.8 1.8 0 0 1-2.6-2.6l8.1-8.1"/></svg>';
const ICON_ADD_FILE = '<svg viewBox="1 1 24 24" aria-hidden="true"><path d="m21 11.5-8.8 8.8a5.5 5.5 0 0 1-7.8-7.8l8.8-8.8a3.7 3.7 0 0 1 5.2 5.2l-8.8 8.8a1.8 1.8 0 0 1-2.6-2.6l8.1-8.1M21 17.3v6.4M17.8 20.5h6.4"/></svg>';
const ICON_FILE = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3H6v18h12V7zM14 3v4h4M9 12h6m-6 4h6"/></svg>';
const ICON_IMAGE = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.5"/><path d="m4 18 5-5 3 3 4-4 5 5"/></svg>';
const ICON_GRID ='<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>';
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

function renderRulesExportButton() {
  if (!filteredRules().length) return '';
  return `<button type="button" class="rules-nav-link" style="margin-left:auto" onclick="openRulesExport()" title="Choose rules to copy as JSONL">Export rules</button>`;
}

// Offers the rules the scope and bundled filters show, 12h ones included.
// Accepted scripts are not rules and stay out.
function openRulesExport() {
  const groups = groupRules(filteredRules());
  rulesExport = [['Tools', groups.tools], ['Paths', groups.paths], ['Domains', groups.domains],
    ['Commands', groups.commands], ['12h TTL', groups.ttl]].filter(([, rules]) => rules.length);
  const scope = ruleScopeFilter && document.querySelector('.rule-scope-filter')?.selectedOptions[0]?.textContent;
  const bundled = bundledRulesMode !== 'all' && BUNDLED_RULES_MODES.find(([m]) => m === bundledRulesMode)[1];
  const filters = [scope, bundled].filter(Boolean).join(', ');
  const dialog = document.getElementById('rules-export-dialog');
  dialog.innerHTML = `
    <h2 id="rules-export-title">Export rules</h2>
    ${filters ? `<p class="meta">Filtered by: ${esc(filters)}</p>` : ''}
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

const BUNDLED_RULES_MODE_KEY = 'yolodesk:show-bundled-rules';
const BUNDLED_RULES_MODES = [
  ['all', 'With bundled', 'Include the rules shipped with Yolodesk'],
  ['exclude', 'No bundled', 'Hide the rules shipped with Yolodesk'],
  ['only', 'Bundled only', 'Show just the rules shipped with Yolodesk'],
];
let bundledRulesMode = loadBundledRulesMode();

function loadBundledRulesMode() {
  const saved = prefGet(BUNDLED_RULES_MODE_KEY);
  if (saved === '0') return 'exclude'; // saved when this was a checkbox
  return BUNDLED_RULES_MODES.some(([m]) => m === saved) ? saved : 'all';
}

function setBundledRulesMode(mode) {
  bundledRulesMode = mode;
  prefSet(BUNDLED_RULES_MODE_KEY, mode);
  render();
}

function renderBundledRulesFilter() {
  if (bundledRulesMode === 'all' && !state.rules.some(r => r.bundled)) return '';
  return `<span class="sort-pills" role="group" aria-label="Filter by bundled rules">` +
    BUNDLED_RULES_MODES.map(([mode, label, tip]) =>
      `<button type="button" class="sort-btn${bundledRulesMode === mode ? ' active' : ''}" onclick="setBundledRulesMode('${mode}')" title="${esc(tip)}">${esc(label)}</button>`
    ).join('') + `</span>`;
}

function filteredRules() {
  return state.rules.filter(r => (bundledRulesMode === 'all' || Boolean(r.bundled) === (bundledRulesMode === 'only'))
    && (!ruleScopeFilter || ruleScopeKey(r) === ruleScopeFilter));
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
  const hideScripts = bundledRulesMode === 'only' || (ruleScopeFilter && ruleScopeFilter !== 'all');
  const scripts = hideScripts ? [] : [...(state.scripts || [])].sort((a, b) => b.created_at.localeCompare(a.created_at));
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
  ].filter(([, , n]) => n), undefined, undefined, scopeFilter + renderBundledRulesFilter() + renderRulesExportButton());
  return nav + html;
}
