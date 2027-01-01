const PROJECT_COLOR_COUNT = 10;
const SESSION_PROJECT_FILTER_KEY = 'yolodesk.sessions.projectFilter';
let sessionProjectFilter = prefGet(SESSION_PROJECT_FILTER_KEY) || '';

function normalizeProjectKey(name) {
  return String(name || '').trim().toLowerCase();
}

// Names matching no project look like tiles with no project.
function projectColorClass(name) {
  const key = normalizeProjectKey(name);
  if (!key) return '';
  const project = (state.projects || []).find(p => normalizeProjectKey(p.name) === key);
  return project ? `project-color-${project.color}` : '';
}

function leastUsedProjectColors() {
  const uses = new Array(PROJECT_COLOR_COUNT).fill(0);
  for (const p of state.projects || []) uses[p.color] += 1;
  const least = Math.min(...uses);
  return uses.flatMap((n, i) => (n === least ? [i] : []));
}

// A random palette color, preferring those the fewest other projects use. Keep in step with
// random_unused_project_color in yolodesk_server/projects.py, which picks it for saved projects without one.
function randomUnusedProjectColor() {
  const candidates = leastUsedProjectColors();
  return candidates[Math.floor(Math.random() * candidates.length)];
}

// Card classes that color the card's left edge with its project's color.
function projectEdgeClass(name) {
  const color = projectColorClass(name);
  return color ? ` project-edge ${color}` : '';
}

function sessionProjectFilterOptions() {
  const projects = [];
  const seen = new Set();
  const addProject = name => {
    const trimmed = String(name || '').trim();
    const key = trimmed.toLowerCase();
    if (!key || seen.has(key)) return;
    seen.add(key);
    projects.push({ key, name: trimmed });
  };
  for (const p of (Array.isArray(state.projects) ? state.projects : [])) {
    addProject(p.name);
  }
  const allSessions = [
    ...pendingSessions,
    ...(Array.isArray(sessionReport?.sessions) ? sessionReport.sessions.filter(s => !isReviewSession(s)) : []),
  ];
  for (const s of allSessions) {
    const name = sessionProjectName(s);
    if (name) addProject(name);
  }
  projects.sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base' }));
  return { projects };
}

function activeSessionProjectFilter() {
  if (!sessionProjectFilter) return '';
  const { projects } = sessionProjectFilterOptions();
  const key = normalizeProjectKey(sessionProjectFilter);
  return projects.some(p => p.key === key) ? key : '';
}

function matchesSessionProjectFilter(session) {
  const filter = activeSessionProjectFilter();
  if (!filter) return true;
  const key = normalizeProjectKey(sessionProjectName(session));
  return key === filter;
}

// Shared by the session list and the preview, so both say the same.
function renderNoActiveSessions() {
  return activeSessionProjectFilter() ? 'No active sessions for this project.' : 'No active sessions.';
}

function setSessionProjectFilter(value) {
  const next = value && value === activeSessionProjectFilter() ? '' : (value || '');
  sessionProjectFilter = next;
  prefSet(SESSION_PROJECT_FILTER_KEY, next);
  render();
}

function renderSessionProjectFilterButtons() {
  const { projects } = sessionProjectFilterOptions();
  if (!projects.length) return '';
  const active = activeSessionProjectFilter();
  // Active (live and starting) sessions per project, counted regardless of the filter.
  const activeCounts = new Map();
  for (const s of [...pendingSessions, ...getActiveLiveSessions(false)]) {
    const key = normalizeProjectKey(sessionProjectName(s));
    if (key) activeCounts.set(key, (activeCounts.get(key) || 0) + 1);
  }
  const countLabel = key => {
    const n = activeCounts.get(key) || 0;
    return n ? ` <span class="session-project-filter-count">(${n})</span>` : '';
  };
  const buttons = [
    `<button type="button" class="session-project-filter-btn" aria-pressed="${active === ''}" data-filter-key="" onclick="setSessionProjectFilter('')">All</button>`,
    ...projects.map(p =>
      `<button type="button" class="session-project-filter-btn project-pill ${projectColorClass(p.name)}" aria-pressed="${active === p.key}" data-filter-key="${esc(p.key)}" data-project-key="${esc(p.key)}" onclick="setSessionProjectFilter(this.dataset.projectKey)">${esc(p.name)}${countLabel(p.key)}</button>`
    ),
  ];
  return buttons.join('');
}

// The sticky nav bar (as on Rules), holding only the project filter that
// applies to every section of the page, New session included.
function renderSessionsNav(hidden) {
  const nav = document.getElementById('sessions-nav');
  if (!nav) return;
  nav.hidden = hidden;
  const buttons = renderSessionProjectFilterButtons();
  const filter = buttons
    ? `<span class="session-project-filter" role="group" aria-label="Filter sessions by project">${buttons}</span>` : '';
  const markup = renderRulesNav([], filter, 'Session project filter');
  if (nav.navMarkup === markup) return;
  const focusedFilter = nav.contains(document.activeElement)
    ? document.activeElement.closest('.session-project-filter-btn')?.dataset.filterKey
    : undefined;
  nav.innerHTML = markup;
  nav.navMarkup = markup;
  if (focusedFilter !== undefined) {
    nav.querySelector(`.session-project-filter-btn[data-filter-key="${CSS.escape(focusedFilter)}"]`)?.focus({ preventScroll: true });
  }
}

// The project is the one picked in the sticky filter bar; the form has no picker of its own.
// Hidden unless the filter names a saved project (projects are created on the Projects tab):
// the filter also lists names from running sessions that cannot be launched in.
function renderNewSessionProjects() {
  const input = document.getElementById('new-session-project-id');
  if (!input) return;
  const projects = Array.isArray(state.projects) ? state.projects : [];
  const activeFilter = activeSessionProjectFilter();
  const project = activeFilter ? projects.find(p => normalizeProjectKey(p.name) === activeFilter) : null;
  document.getElementById('new-session-title').hidden = !project;
  const form = document.getElementById('new-session-form');
  form.hidden = !project;
  input.value = project ? project.id : '';
  if (!project) return;
  form.className = ['card', 'session-launch-form', projectColorClass(project.name), pendingContinueFrom ? 'has-continue' : ''].filter(Boolean).join(' ');
  document.getElementById('new-session-prompt').placeholder = pendingContinueFrom
    ? CONTINUE_DEFAULT_PROMPT
    : `Work on ${project.name}`;
}

// False when no host has the agent, for example when it is left out in the VM settings.
// True until that is known.
function runtimeInstalled(runtime) {
  return !Array.isArray(usage?.runtimes) || usage.runtimes.includes(runtime);
}

// Usage of an agent preset from the groups its model draws on: the worst pace score
// and, when a window is used up, the latest reset among the used-up ones.
// null without usage data for its provider. `unavailable` when the plan does not offer the
// preset's model (Claude on free Antigravity): the agent's list of models lacks it or,
// without a list, no quota group covers it.
function agentPresetAvailable(name) {
  const preset = AGENT_PRESETS[name];
  const providers = usage && usage.data && usage.data.providers;
  // A local model is offered only while its server runs.
  if (preset?.provider === 'local') return Boolean(usage?.local_models?.includes(preset.model));
  if (preset && !runtimeInstalled(preset.runtime)) return false;
  // Keep choices visible until AI usage reports whether a provider is signed in.
  if (!preset || !providers) return true;
  const provider = providers[preset.provider];
  return Boolean(provider && !provider.error);
}

function agentPresetUsage(name) {
  const preset = AGENT_PRESETS[name];
  const p = preset && usage && usage.data && usage.data.providers && usage.data.providers[preset.provider];
  if (!p || p.error) return null;
  const groups = groupsForModel(p.groups || [], preset.model);
  const offered = p.models ? p.models.includes(preset.model) : !p.groups?.length || groups.length > 0;
  if (preset.model && !offered) {
    return { score: null, exhausted: true, unavailable: true, reset: null };
  }
  let score = null, exhausted = false, reset = null;
  for (const g of groups) {
    if (typeof g.score === 'number' && (score === null || g.score > score)) score = g.score;
    for (const w of g.windows || []) {
      if (typeof w.used_percent !== 'number' || w.used_percent < 99) continue;
      exhausted = true;
      if (w.reset && (!reset || Date.parse(w.reset) > Date.parse(reset))) reset = w.reset;
    }
  }
  return { score, exhausted, reset };
}

// Colour class of a pace score (header meters, New session agent presets), with the
// summary line's thresholds: blue below -15 points, green to -3, none to +3,
// amber to +20, red above.
function usagePaceClass(score) {
  if (score == null || (score > -3 && score <= 3)) return '';
  if (score < -15) return 'pace-roomy';
  if (score <= -3) return 'pace-ok';
  return score <= 20 ? 'pace-ahead' : 'pace-far-ahead';
}

// The OpenRouter presets can be edited in Accounts, also from another browser.
function applyAgentPresets(presets) {
  if (!presets || JSON.stringify(presets) === JSON.stringify(AGENT_PRESETS)) return;
  for (const name of Object.keys(AGENT_PRESETS)) delete AGENT_PRESETS[name];
  Object.assign(AGENT_PRESETS, presets);
  const agents = document.querySelector('#new-session-form .session-launch-agents');
  if (agents) agents.innerHTML = renderAgentPresetInputs();
  renderNewSessionAgentPresets();
  renderHeaderUsage();
  if (activeTab === 'vm') fetchOpenrouter();
}

function renderAgentPresetInputs() {
  return Object.keys(AGENT_PRESETS).map(name => `<label><input type="radio" name="runtime" value="${esc(name)}"${
    name === DEFAULT_AGENT_PRESET ? ' checked' : ''}><span>${esc(name)}</span></label>`).join('');
}

function isLocalPreset(name) {
  return AGENT_PRESETS[name]?.provider === 'local';
}

// Hides agents that are not installed or have no successful AI usage data, frames usage, and disables
// used-up presets (unless all are). Selects the saved preset or the freest one.
function renderNewSessionAgentPresets() {
  const form = document.getElementById('new-session-form');
  if (!form) return;
  const inputs = [...form.querySelectorAll('input[name="runtime"]')];
  const states = new Map(inputs.map(input => [input, agentPresetUsage(input.value)]));
  const someFree = inputs.some(input =>
    agentPresetAvailable(input.value) && !states.get(input)?.exhausted
  );
  let availableCount = 0;
  for (const input of inputs) {
    const available = agentPresetAvailable(input.value);
    if (available) availableCount++;
    const state = states.get(input);
    const label = input.closest('label');
    label.hidden = !available;
    label.className = !state ? '' : state.exhausted ? 'agent-preset-exhausted' : usagePaceClass(state.score);
    input.disabled = !available || Boolean(state?.exhausted && someFree);
    const openrouter = AGENT_PRESETS[input.value]?.provider === 'openrouter';
    label.title = isLocalPreset(input.value) ? 'Runs on the VM, no usage limit'
      : openrouter && state?.exhausted ? 'Weekly OpenRouter budget used up; change it in Accounts'
      : openrouter ? `${AGENT_PRESETS[input.value].model.replace('openrouter/', '')}, paid per use`
      : !state ? ''
      : state.unavailable ? 'Not offered by your plan'
      : state.exhausted ? 'Usage limit reached' + (state.reset ? `, resets ${fmtIn(state.reset)} (${fmtWhen(state.reset)})` : '')
      : state.score == null ? '' : `Pace: ${state.score > 0 ? '+' : ''}${Math.round(state.score)} pts`;
  }
  const status = document.getElementById('new-session-agent-status');
  const createButton = document.getElementById('new-session-create-btn');
  const usageKnown = Boolean(usage?.data?.providers || Array.isArray(usage?.runtimes));
  if (status) {
    status.hidden = !usageKnown || availableCount > 0;
    status.textContent = availableCount > 0 ? '' : 'No agent is ready yet';
  }
  if (createButton) createButton.disabled = usageKnown && availableCount === 0;
  let saved = prefGet(NEW_SESSION_RUNTIME_KEY);
  if (saved === 'claude') saved = 'claude-code';  // saved before agent presets were named
  const availableInputs = inputs.filter(input => !input.closest('label').hidden);
  const wanted = availableInputs.find(input => input.value === saved)
    || availableInputs.find(input => input.value === DEFAULT_AGENT_PRESET);
  // OpenRouter is paid per use and a local model is weaker, so they are picked by
  // themselves only when nothing else is left.
  const cost = input => isLocalPreset(input.value) ? 1e9
    : AGENT_PRESETS[input.value]?.provider === 'openrouter' ? 1e8 : states.get(input)?.score ?? 0;
  const pick = wanted && !wanted.disabled ? wanted : availableInputs.filter(input => !input.disabled)
    .sort((a, b) => cost(a) - cost(b))[0];
  if (pick) pick.checked = true;
}

function initNewSessionForm() {
  renderNewSessionAgentPresets();
  updateFileButtons();
  renderNewSessionProjects();
  renderPendingContinueBanner();
  fillNewSessionPrompt(pendingContinueFrom ? continueDraft : newSessionDraft);
}

// Unsent New session prompt, kept across tabs and page reloads. Fork session / Continue
// neither shows nor replaces it: text typed there is kept apart, with pendingContinueFrom.
// Both are { text, files } or null; see messageDraft().
let newSessionDraft = loadNewSessionDraft();
let continueDraft = null;

function loadNewSessionDraft() {
  const text = prefGet(NEW_SESSION_DRAFT_KEY) || '';
  let files = [];
  try {
    files = JSON.parse(prefGet(NEW_SESSION_DRAFT_FILES_KEY) || '[]');
  } catch (e) {}
  return text || files.length ? { text, files } : null;
}

function setNewSessionDraft(draft) {
  newSessionDraft = draft;
  prefSet(NEW_SESSION_DRAFT_KEY, draft?.text || '');
  prefSet(NEW_SESSION_DRAFT_FILES_KEY, JSON.stringify(draft?.files || []));
}

function fillNewSessionPrompt(draft) {
  const field = document.getElementById('new-session-prompt');
  if (field) fillMessage(field, draft);
}

function handleNewSessionPromptInput(field) {
  resizeSessionInput(field);
  if (pendingContinueFrom) continueDraft = messageDraft(field);
  else setNewSessionDraft(messageDraft(field));
}

function submitNewSession(event) {
  event.preventDefault();
  const form = event.currentTarget;
  if (startingSession || document.getElementById('new-session-prompt').readOnly) return;
  if (!sessionReport?.reported_at || Date.now() - sessionReport.reported_at * 1000 >= 120000) {
    sessionActionError = 'The yolodesk agent is not reporting; cannot start a session.';
    render();
    return;
  }
  const data = new FormData(form);
  const projectId = String(data.get('project_id') || '').trim();
  const projects = Array.isArray(state.projects) ? state.projects : [];
  const project = projects.find(p => p.id === projectId);
  if (!project) {
    sessionActionError = 'Pick a saved project in the filter.';
    render();
    return;
  }
  const requestedPreset = String(data.get('runtime') || '');
  const presetName = Object.hasOwn(AGENT_PRESETS, requestedPreset) ? requestedPreset : DEFAULT_AGENT_PRESET;
  if (!agentPresetAvailable(presetName)) {
    sessionActionError = 'Log in to the selected agent before starting a session.';
    render();
    return;
  }
  const preset = AGENT_PRESETS[presetName];
  // The session's metadata file keeps the agent preset, so its pill and requests name it.
  const metadata = {
    project: project.name,
    directories: sortRepos(project.repos).map(repoDirectory),
    agent_preset: presetName,
  };
  const field = document.getElementById('new-session-prompt');
  const files = field.messageFiles || [];
  let text = field.value;
  if (pendingContinueFrom) {
    metadata.continued_from = pendingContinueFrom;
    const title = promptTitle(text) || (pendingContinueFrom.name || '').trim().slice(0, 240);
    if (title) metadata.title = title;
    // Files alone are a message too, so they replace the default prompt.
    const suffix = text.trim() || (files.length ? '' : CONTINUE_DEFAULT_PROMPT);
    text = `${buildContinueSessionPrefix(pendingContinueFrom)}\n\n${suffix}`.trim();
  }
  const prompt = composeMessage(text, files);
  if (prompt.length > field.maxLength) {
    sessionActionError = `The prompt is ${prompt.length - field.maxLength} characters too long.`;
    render();
    return;
  }
  if (pendingContinueFrom) clearPendingContinueFrom();
  launchSession({ action: 'start', runtime: preset.runtime, model: preset.model || undefined, directory: '~',
    prompt, metadata }, { draft: { text, files } });
}
