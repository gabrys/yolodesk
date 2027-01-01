// Where a decision came from (decision.labels, set by the server). Records
// without labels (decided before they existed) show none.
const DECISION_LABEL_INFO = {
  'rule': ['rule', 'An existing rule matched'],
  'prior': ['prior accept', 'An earlier Accept (12h) of this exact call matched'],
  'ai-review': ['AI review', 'Decided with an AI review of the script'],
  'click': ['click', 'The operator clicked'],
  'auto': ['auto', 'The verdict of the AI review was applied at once'],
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

// What the AI reviewer said about each script of a request, e.g. ": accept (high)",
// to compare with the decision.
function reviewVerdicts(req) {
  const verdicts = [req, ...(req.subcommands || [])].map(t => t.review).filter(r => r?.decision)
    .map(r => (r.decision === 'approved' ? 'accept' : 'reject') + (r.confidence ? ` (${r.confidence})` : ''));
  return verdicts.length ? ': ' + verdicts.join(', ') : '';
}

function renderDecisionLabels(req) {
  const labels = (req.decision && req.decision.labels) || [];
  return labels.map(l => {
    let [text, tip] = DECISION_LABEL_INFO[l] || [l, ''];
    if (l === 'ai-review') {
      text += reviewVerdicts(req);
      tip += '; its verdict and confidence';
    }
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
