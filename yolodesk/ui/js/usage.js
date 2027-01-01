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
