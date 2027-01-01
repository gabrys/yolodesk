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
