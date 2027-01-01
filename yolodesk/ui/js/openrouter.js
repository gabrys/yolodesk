// Accounts > OpenRouter: the API key (kept in the VM), the weekly budget and the or-... presets.
let openrouterSettings = null;
let openrouterEditing = null;  // name of the preset in the form, null for a new one
let openrouterMsg = '';
let openrouterMsgError = false;
let openrouterKeySaving = false;
let openrouterModelSuggestions = [];
let openrouterModelSuggestionIndex = -1;

async function fetchOpenrouter() {
  try {
    const res = await fetch('/api/ui/openrouter', { cache: 'no-store' });
    if (res.ok) openrouterSettings = await res.json();
  } catch (e) { /* ignore */ }
  updateOpenrouterCard();
}

// Sends a change; true when it was saved.
async function sendOpenrouter(method, path, body, message) {
  openrouterMsg = '';
  openrouterMsgError = false;
  let ok = false;
  try {
    const res = await fetch(path, {
      method,
      headers: { 'Content-Type': 'application/json' },
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    const data = await res.json();
    ok = res.ok;
    openrouterMsg = ok ? message : data.error || 'Could not save.';
  } catch (e) {
    openrouterMsg = String(e);
  }
  openrouterMsgError = !ok;
  await fetchOpenrouter();
  return ok;
}

async function saveOpenrouterKey(remove = false) {
  const input = document.getElementById('or-key');
  const key = remove ? '' : input.value.trim();
  if (openrouterKeySaving || !remove && !key) return;
  if (remove && !window.confirm('Remove the OpenRouter key from the VM?')) return;
  openrouterKeySaving = true;
  document.getElementById('or-key-save').disabled = true;
  const saved = await sendOpenrouter('PUT', '/api/ui/vm/openrouter-key', { name: 'default', key },
    remove ? 'Key removed.' : 'Key saved. The presets appear in New session within a minute.');
  openrouterKeySaving = false;
  if (saved) input.value = '';
  await fetchVmAuth();
}

function saveOpenrouterBudget() {
  const input = document.getElementById('or-budget');
  sendOpenrouter('PUT', '/api/ui/openrouter/budget', { weekly_budget_usd: input.valueAsNumber || 0 }, 'Budget saved.');
}

async function saveOpenrouterPreset() {
  const name = document.getElementById('or-preset-name').value;
  const model = document.getElementById('or-preset-model').value;
  const body = { name: name.trim() || openrouterPresetName(model), model };
  if (openrouterEditing) body.previous = openrouterEditing;
  if (await sendOpenrouter('POST', '/api/ui/openrouter/presets', body, 'Preset saved.')) editOpenrouterPreset(null);
}

// ~moonshotai/kimi-latest -> or-kimi
function openrouterPresetName(model) {
  const name = model.trim().split('/').pop().toLowerCase().replace(/-latest$/, '').replace(/[^a-z0-9._-]+/g, '-');
  return name ? 'or-' + name : '';
}

function openrouterModelMatches(query) {
  const needle = query.trim().toLowerCase();
  return (openrouterSettings?.models || []).filter(model => !needle || model.toLowerCase().includes(needle));
}

function closeOpenrouterModelSuggestions() {
  openrouterModelSuggestions = [];
  openrouterModelSuggestionIndex = -1;
  const input = document.getElementById('or-preset-model');
  const list = document.getElementById('or-model-suggestions');
  if (list) {
    list.hidden = true;
    list.replaceChildren();
  }
  if (input) {
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
  }
}

function renderOpenrouterModelSuggestions() {
  const input = document.getElementById('or-preset-model');
  const list = document.getElementById('or-model-suggestions');
  if (!input || !list) return;
  openrouterModelSuggestions = openrouterModelMatches(input.value);
  if (!openrouterModelSuggestions.length) {
    closeOpenrouterModelSuggestions();
    return;
  }
  list.innerHTML = openrouterModelSuggestions.map((model, index) => {
    const active = index === openrouterModelSuggestionIndex;
    return `<li id="or-model-opt-${index}" role="option" class="${active ? 'active' : ''}"
      aria-selected="${active}" title="${esc(model)}" onmousedown="event.preventDefault()"
      onclick="applyOpenrouterModelSuggestion(${index})">${esc(model)}</li>`;
  }).join('');
  list.hidden = false;
  input.setAttribute('aria-expanded', 'true');
  if (openrouterModelSuggestionIndex >= 0) {
    const activeId = `or-model-opt-${openrouterModelSuggestionIndex}`;
    input.setAttribute('aria-activedescendant', activeId);
    document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' });
  } else {
    input.removeAttribute('aria-activedescendant');
  }
}

function applyOpenrouterModelSuggestion(index) {
  const model = openrouterModelSuggestions[index];
  const input = document.getElementById('or-preset-model');
  if (model == null || !input) return;
  input.value = model;
  closeOpenrouterModelSuggestions();
  input.focus();
  input.setSelectionRange(model.length, model.length);
}

function handleOpenrouterModelKey(event) {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    if (!openrouterModelSuggestions.length) renderOpenrouterModelSuggestions();
    if (!openrouterModelSuggestions.length) return;
    event.preventDefault();
    const direction = event.key === 'ArrowDown' ? 1 : -1;
    const current = openrouterModelSuggestionIndex;
    openrouterModelSuggestionIndex = current < 0
      ? (direction > 0 ? 0 : openrouterModelSuggestions.length - 1)
      : (current + direction + openrouterModelSuggestions.length) % openrouterModelSuggestions.length;
    renderOpenrouterModelSuggestions();
  } else if (event.key === 'Enter' && openrouterModelSuggestionIndex >= 0) {
    event.preventDefault();
    applyOpenrouterModelSuggestion(openrouterModelSuggestionIndex);
  } else if (event.key === 'Escape' && openrouterModelSuggestions.length) {
    event.preventDefault();
    closeOpenrouterModelSuggestions();
  }
}

function editOpenrouterPreset(name) {
  const preset = (openrouterSettings?.presets || []).find(p => p.name === name);
  openrouterEditing = preset ? name : null;
  document.getElementById('or-preset-name').value = preset ? preset.name : '';
  document.getElementById('or-preset-model').value = preset ? preset.model : '';
  updateOpenrouterCard();
}

async function deleteOpenrouterPreset(name) {
  if (!window.confirm(`Delete the preset ${name}?`)) return;
  if (openrouterEditing === name) editOpenrouterPreset(null);
  await sendOpenrouter('DELETE', '/api/ui/openrouter/presets/' + encodeURIComponent(name), null, 'Preset deleted.');
}

// Leaves the inputs alone: they may be in use.
function updateOpenrouterCard() {
  const note = document.getElementById('setup-agent-openrouter')?.closest('label').querySelector('.setup-agent-note');
  if (note) note.textContent = vmSetupAgentNote(VM_SETUP_AGENTS.find(agent => agent.id === 'openrouter'));
  const card = document.getElementById('vm-or-details');
  if (card) card.hidden = !vmStatus?.setup_openrouter;
  const list = document.getElementById('or-presets');
  if (!list) return;
  const info = vmAuth?.openrouter;
  const signedIn = Boolean(info?.authenticated);
  const ready = Boolean(vmAuth?.vm_ready);
  document.getElementById('or-dot').className = 'vm-auth-dot ' + (signedIn ? 'ok' : ready ? 'off' : 'idle');
  document.getElementById('or-current').textContent = signedIn ? info.detail
    : !vmAuth ? '' : !ready ? 'VM not running' : 'No API key';
  document.getElementById('or-key-save').disabled = !ready || openrouterKeySaving;
  document.getElementById('or-key-remove').hidden = !signedIn;
  const s = openrouterSettings;
  const budget = document.getElementById('or-budget');
  if (s && document.activeElement !== budget) budget.value = s.weekly_budget_usd;
  const presets = s?.presets || [];
  list.innerHTML = presets.map(p => `<div class="or-preset"><span class="pill ${esc(p.name)}">${esc(p.name)}</span>
    <span class="meta">${esc(p.model)}</span>
    <button type="button" class="ghost" data-name="${esc(p.name)}" onclick="editOpenrouterPreset(this.dataset.name)">Edit</button>
    <button type="button" class="ghost" data-name="${esc(p.name)}" onclick="deleteOpenrouterPreset(this.dataset.name)">Delete</button>
  </div>`).join('') || '<span class="meta">No presets.</span>';
  if (document.activeElement === document.getElementById('or-preset-model')) renderOpenrouterModelSuggestions();
  document.getElementById('or-preset-save').textContent = openrouterEditing ? 'Save' : 'Add preset';
  document.getElementById('or-preset-cancel').hidden = !openrouterEditing;
  const msg = document.getElementById('or-msg');
  msg.textContent = openrouterMsg;
  msg.className = 'vm-msg' + (openrouterMsgError ? ' err' : '');
}
