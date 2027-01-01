function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

// Answers can arrive out of order. An older one must not replace a newer state: a new request
// would leave the queue for a moment, and its countdown would start again.
let stateFetches = 0;
let shownStateFetch = 0;

async function fetchState() {
  const number = ++stateFetches;
  const res = await fetch('/api/ui/state');
  if (!res.ok) throw new Error('Could not refresh approvals.');
  const fetched = await res.json();
  if (number < shownStateFetch) return;
  shownStateFetch = number;
  state = fetched;
  applyAgentPresets(state.agent_presets);
  render();
}

async function decide(id, decision, allowAlways = null, prefix = '', subIndex = null, reasonOverride = null, feedbackButton = null) {
  if (queueDeciding) return;
  const reasonEl = document.getElementById(reasonInputId(id, subIndex));
  // The reason box is a deny reason only; approvals never carry a comment.
  const reason = decision === 'denied' ? reasonOverride ?? (reasonEl ? reasonEl.value : '') : '';
  const errorLabel = document.getElementById('queue-decision-error');
  errorLabel.textContent = '';
  const feedbackUntil = performance.now() + 600;
  const actions = feedbackButton?.closest('.actions');
  const disabledControls = actions?.querySelectorAll('button:enabled, input:enabled');
  if (actions) {
    queueDeciding = true;
    autoCurrent = null;
    feedbackButton.textContent = decision === 'denied' ? 'Denied' : 'Accepted';
    actions.classList.add('is-deciding');
    disabledControls.forEach(control => control.disabled = true);
  }
  try {
    const response = await fetch('/api/ui/requests/' + encodeURIComponent(id) + '/decision', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ decision, reason, allow_always: allowAlways, prefix, sub_index: subIndex, scope: decisionScope(id, subIndex) }),
    });
    if (!response.ok) {
      const { error } = await response.json().catch(() => ({}));
      throw new Error(response.status === 400 && error ? error : 'Could not record the decision.');
    }
    await fetchState();
    if (actions) {
      await new Promise(resolve => setTimeout(resolve, Math.max(0, feedbackUntil - performance.now())));
    }
  } catch (error) {
    errorLabel.textContent = error.message;
  } finally {
    if (actions) {
      queueDeciding = false;
      actions.classList.remove('is-deciding');
      disabledControls.forEach(control => control.disabled = false);
      queueMarkup = null;
      render();
    }
  }
}

async function deleteRule(id) {
  if (editingRuleId === id) editingRuleId = null;
  await fetch('/api/ui/rules/' + encodeURIComponent(id), { method: 'DELETE' });
  await fetchState();
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && editingRuleId) {
    cancelEditRule();
  }
});

function startEditRule(id) {
  editingRuleId = id;
  render();
  const inp = document.getElementById('edit-val-' + id);
  if (inp && !inp.disabled) {
    inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
  }
}

function cancelEditRule() {
  editingRuleId = null;
  fetchState();
}

async function saveEditRule(id, kind) {
  const action = document.getElementById('edit-action-' + id).value;
  const val = document.getElementById('edit-val-' + id).value.trim();
  const body = { action };
  const reasonEl = document.getElementById('edit-reason-' + id);
  if (reasonEl && action !== 'allow') body.reason = reasonEl.value.trim();
  const modeEl = document.getElementById('edit-mode-' + id);
  if (modeEl) body.mode = modeEl.value;
  const scope = document.getElementById('edit-scope-' + id).value;
  body.project = scope.startsWith('project:') ? scope.slice('project:'.length) : '';
  body.session = scope.startsWith('session:') ? scope.slice('session:'.length) : '';
  if (kind === 'command_prefix' || kind === 'path_prefix' || kind === 'domain') {
    body.prefix = val;
  } else if (kind === 'exact') {
    const rule = state.rules.find(r => r.id === id);
    const key = (rule && rule.arguments && 'CommandLine' in rule.arguments) ? 'CommandLine' : 'command';
    body.arguments = { [key]: val };
  }
  // Bundled rules are read-only: editing one saves a copy as a user rule.
  const source = state.rules.find(r => r.id === id);
  const copy = Boolean(source && source.bundled);
  if (copy) Object.assign(body, { kind, tool: source.tool });
  await fetch('/api/ui/rules' + (copy ? '' : '/' + encodeURIComponent(id)), {
    method: copy ? 'POST' : 'PUT',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  });
  editingRuleId = null;
  await fetchState();
}
