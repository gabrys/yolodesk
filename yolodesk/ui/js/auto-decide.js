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
  if (target.appeal) return null;  // only a person decides an appeal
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
