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
const HISTORY_CONFIDENCE_MODES = [
  ['all', 'Any', 'With or without an AI review'],
  ['high', 'AI high', 'The AI reviewer had high confidence in its verdict'],
  ['low', 'AI low', 'The AI reviewer had low confidence in its verdict'],
];
const HISTORY_BUNDLED_MODES = [
  ['all', 'With bundled', 'Include requests decided only by rules shipped with Yolodesk'],
  ['exclude', 'No bundled', 'Hide requests decided only by rules shipped with Yolodesk'],
  ['only', 'Bundled only', 'Show just the requests decided only by rules shipped with Yolodesk'],
];

function defaultHistoryFilters() {
  return { status: 'all', source: 'all', confidence: 'all', bundled: 'all' };
}

// Rules that decided a request or parts of it.
function appliedRuleIds(req) {
  const d = req.decision || {};
  return [...new Set([d.rule_id, ...(d.rule_ids || []), ...(req.subcommands || []).map(sc => sc.rule_id)].filter(Boolean))];
}

// Whether bundled rules alone decided a request, without the user's rules or clicks.
function decidedByBundledRules(req, bundledIds) {
  const labels = req.decision?.labels || [];
  const ids = appliedRuleIds(req);
  return labels.length > 0 && labels.every(l => l === 'rule') && ids.length > 0 && ids.every(id => bundledIds.has(id));
}

function loadHistoryFilters() {
  const filters = defaultHistoryFilters();
  try {
    const raw = JSON.parse(prefGet(HISTORY_FILTERS_STORAGE_KEY) || '{}');
    if (raw && typeof raw === 'object') {
      if (HISTORY_STATUS_MODES.some(([m]) => m === raw.status)) filters.status = raw.status;
      if (HISTORY_SOURCE_MODES.some(([m]) => m === raw.source)) filters.source = raw.source;
      if (HISTORY_CONFIDENCE_MODES.some(([m]) => m === raw.confidence)) filters.confidence = raw.confidence;
      if (HISTORY_BUNDLED_MODES.some(([m]) => m === raw.bundled)) filters.bundled = raw.bundled;
      else if (raw.bundled === false) filters.bundled = 'exclude'; // saved when this was a checkbox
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
  // Reset the bundled filter if it hides the target.
  const bundled = state.rules.some(r => r.id === ruleId && r.bundled);
  if (bundledRulesMode === (bundled ? 'exclude' : 'only')) bundledRulesMode = 'all';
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
