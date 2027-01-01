// Scripts from `yscript review` and ordinary commands are accepted for 12h; other
// long Python scripts, and calls whose code may change later, once.
function acceptedOnce(target) {
  return target.tool !== 'yscript' && Boolean(target.python_script != null || target.one_time);
}

function renderApproveActions(req, target, subIndex = null) {
  const id = esc(req.id);
  const subArg = subIndex === null ? 'null' : subIndex;
  const submitted = target.tool === 'yscript';
  const once = acceptedOnce(target);
  const where = submitted || once ? '' : { project: ' in project', session: ' in session' }[ruleScope(req, subIndex)] || '';
  const allowAlways = target.python_script != null ? 'null' : "'exact'";
  const title = submitted ? 'Let agents run this script without arguments for 12h, or until Yolodesk restarts'
    : once ? 'Accept this call once' : `Accept exact call for 12h${where}`;
  return `<button class="approve" onclick="decide('${id}','approved',${allowAlways},'',${subArg},null,this)" title="${title}">Accept${where}${once ? '' : ' (12h)'}</button>`;
}

function askRule(target) {
  return (target.ask_rule_id && state.rules.find(r => r.id === target.ask_rule_id)) || null;
}

// When the reviewer suggests denial, pre-fill only the actionable deny reason;
// otherwise the reason of the ask rule that queued the call.
function suggestedReason(target) {
  const r = target && target.review;
  if (r && r.status === 'done' && r.decision === 'denied') return r.deny_reason ?? r.summary ?? '';
  return (target && (target.ask_reason || askRule(target)?.reason)) || '';
}

async function startReview(id, subIndex = null) {
  await fetch('/api/ui/requests/' + encodeURIComponent(id) + '/review', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(subIndex === null ? {} : { sub_index: subIndex }),
  });
}

// Why a call was queued although a broader rule may allow it.
function renderAskRule(target) {
  if (target.ask_reason) return `<div class="ask-rule">${actionBadge('ask-deny')} Asking because of the working directory. ${esc(target.ask_reason)}</div>`;
  const rule = askRule(target);
  if (!rule) return '';
  return `<div class="ask-rule">${actionBadge(rule.action)} Asking because of rule <a href="#rule-${esc(rule.id)}" class="rule-jump-link" onclick="jumpToRule('${esc(rule.id)}');return false;" title="Jump to rule">${esc(ruleDisplayLabel(rule))}</a></div>`;
}

// One entry per decision the user has to make: {key, inputId, html}.
function renderQueue() {
  const cards = [];
  for (const req of state.pending) {
    const liveSession = sessionForRequest(req);
    const sessionLink = renderRequestSession(liveSession);
    const projectPill = renderProjectPill(requestProjectName(req));
    const stalePill = req.status && req.status !== 'pending'
      ? ` <span class="pill status-${esc(req.status)}">${esc(req.status)}</span>`
      : '';
    const subs = (req.subcommands || []).filter(sc => sc.status === 'pending');
    if (subs.length) {
      for (const sc of subs) {
        const tokenBar = sc.python_script != null ? '' : renderTokenBar(req.id, sc.command_tokens || [], sc.command_prefixes || [], sc.rule_text, sc.index);
        const scopeBar = tokenBar || !acceptedOnce(sc) ? renderScopeBar(req, sc.index) : '';
        const approveAction = renderApproveActions(req, sc, sc.index);
        const auto = autoAction(req, sc, sc.index);
        cards.push({ key: req.id + '#' + sc.index, inputId: reasonInputId(req.id, sc.index), ruleReasonId: ruleReasonInputId(req.id, sc.index), ruleTextId: ruleTextId(req.id, sc.index), barKey: tokenBarKey(req.id, sc.index), auto, html: `
          <div class="card queue-request">
            <div class="card-head">
              <div>${projectPill}${sessionLink} ${toolLabel(req, sc)} <span class="pill">step ${sc.index + 1}/${req.subcommands.length}</span>${stalePill}</div>
              <div class="meta">${renderAutoDecide(auto)}<span class="req-time" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span></div>
            </div>
            <div class="queue-request-details" tabindex="0" role="region" aria-label="Request details">
              ${renderAskRule(sc)}
              ${renderCallBody(req, sc, 'q-' + req.id + '-' + sc.index)}
              <details class="full-cmd-box" ${openScripts.has('full-' + req.id) ? 'open' : ''} ontoggle="if (this.open) openScripts.add('full-${esc(req.id)}'); else openScripts.delete('full-${esc(req.id)}')"><summary>Full command</summary><pre>${markParents(esc(formatArgs(req)))}</pre></details>
              ${renderReviewBox(sc.review)}
              ${scopeBar}
              ${tokenBar}
            </div>
            <div class="actions">
              ${approveAction}
              ${renderReviewBtn(req.id, sc, sc.index)}
              <input class="reason" id="${esc(reasonInputId(req.id, sc.index))}" data-suggested="${esc(suggestedReason(sc))}" placeholder="Optional deny reason…" />
              <button class="deny" onclick="decide('${esc(req.id)}','denied',null,'',${sc.index},null,this)">Deny</button>
              <span class="req-time-foot" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span>
            </div>
          </div>` });
      }
      continue;
    }
    const tokenBarLabel = req.path_mode ? `Approve (${req.path_mode}):` : 'Approve:';
    const tokenBar = req.python_script != null ? '' : renderTokenBar(req.id, req.command_tokens || [], req.command_prefixes || [], req.rule_text, null, tokenBarLabel);
    const approveAction = renderApproveActions(req, req);
    const domainBtn = (req.domains || []).map(dom =>
      `<button class="always" onclick="decide('${esc(req.id)}','approved','domain','${esc(dom)}')">Allow domain: ${esc(dom)}</button>`
    ).join('');
    const allowToolBtn = (tokenBar || domainBtn || req.python_script != null)
      ? ''
      : `<button class="always" onclick="decide('${esc(req.id)}','approved','tool')" title="Allow always: ${esc(req.tool)}">Allow</button>`;
    // Decisions on submitted scripts create no rule.
    const scopeBar = req.tool !== 'yscript' && (tokenBar || domainBtn || allowToolBtn || !acceptedOnce(req))
      ? renderScopeBar(req) : '';
    const auto = autoAction(req, req, null);
    cards.push({ key: req.id, inputId: reasonInputId(req.id), ruleReasonId: ruleReasonInputId(req.id), ruleTextId: ruleTextId(req.id), barKey: tokenBarKey(req.id), auto, html: `
      <div class="card queue-request">
        <div class="card-head">
          <div>${projectPill}${sessionLink} ${toolLabel(req)}${stalePill}</div>
          <div class="meta">${renderAutoDecide(auto)}<span class="req-time" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span></div>
        </div>
        <div class="queue-request-details" tabindex="0" role="region" aria-label="Request details">
          ${renderAskRule(req)}
          ${renderCallBody(req, req, 'q-' + req.id)}
          ${renderReviewBox(req.review)}
          ${scopeBar}
          ${tokenBar}
        </div>
        <div class="actions">
          ${approveAction}
          ${domainBtn}
          ${renderReviewBtn(req.id, req)}
          ${allowToolBtn}
          <input class="reason" id="reason-${esc(req.id)}" data-suggested="${esc(suggestedReason(req))}" placeholder="Optional deny reason…" />
          <button class="deny" onclick="decide('${esc(req.id)}','denied',null,'',null,null,this)">Deny</button>
          <span class="req-time-foot" title="${esc(fmtDateTime(req.created_at))}">${esc(fmtHumanTime(req.created_at))}</span>
        </div>
      </div>` });
  }
  return cards;
}

// The queue shows one card at a time. queueKey follows the shown card while
// the list changes; when it disappears (decided), the card that took its
// place is shown, clamped to the end of the list.
let queueKey = null;
let queueIndex = 0;

function currentQueueIndex(cards) {
  const found = cards.findIndex(c => c.key === queueKey);
  queueIndex = found >= 0 ? found : Math.min(queueIndex, Math.max(cards.length - 1, 0));
  queueKey = cards.length ? cards[queueIndex].key : null;
  return queueIndex;
}

function queueStep(delta) {
  if (queueDeciding) return;
  const cards = renderQueue();
  if (!cards.length) return;
  const idx = Math.min(Math.max(currentQueueIndex(cards) + delta, 0), cards.length - 1);
  queueIndex = idx;
  queueKey = cards[idx].key;
  render();
}
