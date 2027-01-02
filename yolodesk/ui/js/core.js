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
    if (repoDialog) closeRepoDialog();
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
