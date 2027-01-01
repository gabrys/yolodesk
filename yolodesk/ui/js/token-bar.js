// Token bars start in Approve mode; the label toggles a card's bar to Deny
// mode, where a click creates a deny rule with the reason typed below it.
const denyModes = new Set();  // token bar keys in Deny mode
const freeFormModes = new Set();  // token bar keys where the rule is typed instead of picked
const ruleScopes = new Map();  // token bar key -> scope chosen for the rule of this decision
let ruleTextTimer = null;

const RULE_SCOPES = [['all', 'Everywhere'], ['project', 'This project'], ['session', 'This session']];

function requestSessionId(req) {
  const context = req.context || {};
  const id = context.session_id || context.thread_id || context.conversation_id;
  return typeof id === 'string' ? id.trim().toLowerCase() : '';
}

function ruleScopeAvailable(req, scope) {
  return scope === 'all' || Boolean(scope === 'project' ? requestProjectName(req) : requestSessionId(req));
}

// The chosen scope, or the default: the project, else the session, else everywhere.
function ruleScope(req, subIndex = null) {
  const chosen = ruleScopes.get(tokenBarKey(req.id, subIndex));
  return [chosen, 'project', 'session', 'all'].find(scope => scope && ruleScopeAvailable(req, scope));
}

function decisionScope(reqId, subIndex = null) {
  const req = state.pending.find(r => r.id === reqId);
  return req ? ruleScope(req, subIndex) : 'all';
}

function setRuleScope(reqId, subIndex, scope) {
  ruleScopes.set(tokenBarKey(reqId, subIndex), scope);
  render();
}

function renderScopeBar(req, subIndex = null) {
  const current = ruleScope(req, subIndex);
  const session = sessionForRequest(req);
  const names = { all: 'All projects and sessions', project: requestProjectName(req), session: session?.name || requestSessionId(req) };
  const buttons = RULE_SCOPES.map(([scope, label]) => {
    const available = ruleScopeAvailable(req, scope);
    const tip = available ? names[scope] : `This request has no known ${scope}`;
    return `<button type="button" class="sort-btn${scope === current ? ' active' : ''}" aria-pressed="${scope === current}" ${available ? '' : 'disabled'}
      onclick="setRuleScope('${esc(req.id)}', ${subIndex === null ? 'null' : subIndex}, '${scope}')" title="${esc(tip)}">${label}</button>`;
  }).join('');
  return `<div class="scope-bar"><span>Applies to</span><span class="sort-pills" role="group" aria-label="Applies to">${buttons}</span></div>`;
}

// Choosing Deny or typing a rule is a decision in progress: stop the auto-decision.
function cancelAutoDecideFor(reqId, subIndex) {
  if (autoCurrent && autoCurrent.reqId === reqId && autoCurrent.subIndex === subIndex) {
    cancelAutoDecide(autoCurrent.key);
  }
}

function ruleTextId(reqId, subIndex = null) {
  return 'rule-text-' + tokenBarKey(reqId, subIndex);
}

function setFreeForm(reqId, subIndex, on) {
  const key = tokenBarKey(reqId, subIndex);
  if (on) {
    freeFormModes.add(key);
    cancelAutoDecideFor(reqId, subIndex);
  } else {
    freeFormModes.delete(key);
  }
  render();
  if (on) document.getElementById(ruleTextId(reqId, subIndex))?.focus();
}

// Tells whether the typed rule covers the shown request; the server knows how rules match.
async function checkRuleText() {
  const input = document.querySelector('#queue-content textarea.rule-text');
  if (!input) return;
  const text = input.value;
  let matches;
  try {
    const response = await fetch('/api/ui/requests/' + encodeURIComponent(input.dataset.req) + '/rule-check', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ prefix: text, sub_index: input.dataset.sub === '' ? null : Number(input.dataset.sub) }),
    });
    if (!response.ok) return;
    ({ matches } = await response.json());
  } catch (e) {
    return;  // saving checks the rule again
  }
  // The card may have been rendered again meanwhile, or the text changed.
  const shown = document.getElementById(input.id);
  if (!shown || shown.value !== text) return;
  shown.classList.toggle('invalid', !matches);
  const box = shown.closest('.prefix-builder');
  box.querySelector('.rule-save').disabled = !matches;
  const status = box.querySelector('.rule-match');
  status.textContent = matches ? 'Matches this request' : 'Does not match this request';
  status.className = 'rule-match ' + (matches ? 'status-approved' : 'status-denied');
}

function tokenBarKey(reqId, subIndex = null) {
  return subIndex === null ? reqId : `${reqId}-sub-${subIndex}`;
}

function ruleReasonInputId(reqId, subIndex = null) {
  return 'rule-reason-' + tokenBarKey(reqId, subIndex);
}

function tokenPreviewIdle(deny) {
  return deny
    ? 'Type the reason, then click a token to deny always up to that prefix'
    : 'Hover & click a token to allow always up to that prefix';
}

function highlightTokens(reqId, idx) {
  const bar = document.getElementById('tokens-' + reqId);
  const preview = document.getElementById('preview-' + reqId);
  if (!bar) return;
  const deny = denyModes.has(reqId);
  const btns = bar.querySelectorAll('.token-btn');
  btns.forEach((b, i) => b.classList.toggle('lit', idx >= 0 && i <= idx));
  if (preview) {
    if (idx >= 0 && btns[idx]) {
      preview.textContent = (deny ? 'Click to deny always: ' : 'Click to allow always: ') + btns[idx].dataset.prefix;
    } else {
      preview.textContent = tokenPreviewIdle(deny);
    }
  }
}

function toggleTokenMode(reqId, subIndex = null) {
  const key = tokenBarKey(reqId, subIndex);
  if (denyModes.has(key)) {
    denyModes.delete(key);
  } else {
    denyModes.add(key);
    cancelAutoDecideFor(reqId, subIndex);
  }
  queueMarkup = null;
  render();
  const input = document.getElementById(ruleReasonInputId(reqId, subIndex));
  if (input) input.focus();
}

function saveRuleText(reqId, subIndex = null) {
  const text = document.getElementById(ruleTextId(reqId, subIndex)).value.trim();
  if (text) createRule(text, reqId, subIndex);
}

// Decides the request with a new rule: allow, or deny with the reason typed below.
function createRule(prefix, reqId, subIndex = null) {
  if (!denyModes.has(tokenBarKey(reqId, subIndex))) {
    decide(reqId, 'approved', 'prefix', prefix, subIndex);
    return;
  }
  const input = document.getElementById(ruleReasonInputId(reqId, subIndex));
  const reason = input ? input.value.trim() : '';
  if (!reason) {
    if (input) { input.classList.add('invalid'); input.focus(); }
    return;
  }
  decide(reqId, 'denied', 'prefix', prefix, subIndex, reason);
}

function renderTokenBar(reqId, tokens, prefixes, ruleText, subIndex = null, approveLabel = 'Approve:') {
  if (!tokens.length || tokens.length !== prefixes.length) return '';
  const domKey = tokenBarKey(reqId, subIndex);
  const deny = denyModes.has(domKey);
  const free = freeFormModes.has(domKey);
  const subArg = subIndex === null ? 'null' : subIndex;
  const modeBtn = (on, label, tip) =>
    `<button type="button" class="sort-btn${free === on ? ' active' : ''}" aria-pressed="${free === on}" onclick="setFreeForm('${esc(reqId)}', ${subArg}, ${on})" title="${tip}">${label}</button>`;
  const buttons = tokens.map((tok, i) =>
    `<button class="token-btn" data-prefix="${esc(prefixes[i])}"
      onmouseenter="highlightTokens('${esc(domKey)}', ${i})"
      onclick="createRule(this.dataset.prefix, '${esc(reqId)}', ${subArg})"
    >${markParents(esc(tok))}</button>`
  ).join('');
  const reasonRow = deny
    ? `<div class="rule-reason-row"><input class="reason" id="${esc(ruleReasonInputId(reqId, subIndex))}" placeholder="Deny reason, told to the agent (required)..." oninput="this.classList.remove('invalid')" /></div>`
    : '';
  const editor = free
    ? `<textarea class="rule-text" id="${esc(ruleTextId(reqId, subIndex))}" data-req="${esc(reqId)}" data-sub="${subIndex === null ? '' : subIndex}" data-suggested="${esc(ruleText || '')}" rows="2" spellcheck="false" autocapitalize="off" autocomplete="off" aria-label="Rule"></textarea>
      <div class="rule-text-actions"><button type="button" class="rule-save ${deny ? 'deny' : 'always'}" onclick="saveRuleText('${esc(reqId)}', ${subArg})">Save rule &amp; ${deny ? 'deny' : 'accept'}</button><span class="rule-match" role="status"></span></div>`
    : `<div class="token-bar" id="tokens-${esc(domKey)}">${buttons}</div>`;
  const hint = free ? 'Type any rule; * matches anything' : tokenPreviewIdle(deny);
  return `
    <div class="prefix-builder${deny ? ' deny-mode' : ''}" onmouseleave="highlightTokens('${esc(domKey)}', -1)">
      <div class="prefix-label">
        <button class="mode-toggle" onclick="toggleTokenMode('${esc(reqId)}', ${subArg})" title="Switch between creating allow and deny rules">${esc(deny ? 'Deny:' : approveLabel)}</button>
        <span id="preview-${esc(domKey)}" class="prefix-preview">${esc(hint)}</span>
        <span class="sort-pills" role="group" aria-label="How to write the rule">${modeBtn(false, 'Prefix', 'Pick how much of the call the rule covers')}${modeBtn(true, 'Free-form', 'Type the rule')}</span>
      </div>
      ${editor}
      ${reasonRow}
    </div>`;
}

function renderReviewBtn(reqId, target, subIndex = null) {
  if (!target || !target.python_script) return '';
  const st = target.review && target.review.status;
  const label = st === 'running' ? 'Reviewing...' : (st === 'done' ? 'Re-review' : 'Review');
  const disabled = st === 'running' ? 'disabled' : '';
  const subArg = subIndex === null ? 'null' : subIndex;
  return `<button class="review-btn" ${disabled} onclick="startReview('${esc(reqId)}', ${subArg})">${label}</button>`;
}

function reviewBy(review) {
  const agent = review?.agent;
  if (agent === 'gpt') return ' by agy (GPT)';
  if (agent === 'claude') return ' by agy (Claude)';
  if (agent === 'gemini') return ' by agy (Gemini)';
  if (agent === 'claude-code') return ' by Claude Code';
  if (agent === 'codex') return ' by Codex';
  if (agent === 'copilot') return ' by Copilot';
  const paid = { 'or-gpt': 'GPT', 'or-claude': 'Claude', 'or-kimi': 'Kimi' }[agent];
  if (paid) return ` by OpenRouter (${paid})`;
  return agent ? ` by ${agent}` : '';
}

function renderReviewBox(review, autoHtml = '') {
  if (!review) return '';
  const by = reviewBy(review);
  if (review.status === 'running') {
    return `<div class="review-box" title="${esc(review.agent_reason || '')}">⏳ Reviewing${esc(by)}...</div>`;
  }
  if (!review.decision) return `<div class="review-box">🔎 ${esc(review.summary || review.status)}</div>`;
  const confidence = review.confidence ? ` · ${review.confidence} confidence` : '';
  return renderVerdict(review.decision, review.deny_reason ?? (review.explanation ? '' : review.summary), 'review' + by + confidence,
    review.agent_reason ? `<div class="meta">${esc(review.agent_reason)}</div>` : '', review.explanation, autoHtml);
}
