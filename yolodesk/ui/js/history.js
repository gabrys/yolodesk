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
