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
      || historyFilters.confidence !== 'all'
      || !historyFilters.bundled
    );
    const bundledIds = new Set(state.rules.filter(r => r.bundled).map(r => r.id));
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
      if (historyFilters.confidence !== 'all'
          && ![req, ...(req.subcommands || [])].some(t => t.review?.confidence === historyFilters.confidence)) return false;
      if (!historyFilters.bundled && decidedByBundledRules(req, bundledIds)) return false;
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
      const confidencePills = renderFilterPills('confidence', 'Filter by AI review confidence', HISTORY_CONFIDENCE_MODES);
      const bundledToggle = `<label class="auto-toggle" title="Show requests decided only by rules shipped with Yolodesk"><input type="checkbox" id="history-bundled" onchange="setHistoryFilter('bundled', this.checked)" ${historyFilters.bundled ? 'checked' : ''}>Bundled</label>`;
      const countText = hasFilter ? `${items.length}/${state.history.length}` : `${state.history.length}`;
      const clearBtn = hasFilter ? `<button type="button" class="ghost filter-clear" onclick="clearHistoryFilter()">Clear</button>` : '';
      let ruleRow = '';
      if (historyRuleFilter) {
        const ruleObj = state.rules.find(r => r.id === historyRuleFilter);
        const label = ruleObj ? ruleDisplayLabel(ruleObj) : historyRuleFilter;
        ruleRow = `<div class="filter-row"><span>Rule: <code class="rule-code">${esc(label)}</code></span><button type="button" class="ghost filter-clear" onclick="clearHistoryRuleFilter()" title="Remove rule filter" aria-label="Remove rule filter">×</button></div>`;
      }
      filterBar = `<div class="filter-bar"><div class="filter-row">${statusPills}${sourcePills}${confidencePills}${bundledToggle}<span class="filter-meta"><span>${countText}</span>${clearBtn}</span></div>${ruleRow}</div>`;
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
      const ruleLinks = appliedRuleIds(req).map(rid => {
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
