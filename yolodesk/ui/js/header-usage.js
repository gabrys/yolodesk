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
