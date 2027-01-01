function renderProjectPill(project, extraClass = '') {
  if (!project) return '';
  const classes = ['pill', extraClass, 'project-pill', projectColorClass(project)].filter(Boolean).join(' ');
  return `<span class="${classes}" title="${esc(project)}">${esc(project)}</span>`;
}

// The session terminal's project pill is a button that shows that project's sessions.
function renderProjectFilterPill(project) {
  if (!project) return '';
  return `<button type="button" class="pill session-path project-pill ${projectColorClass(project)}" data-project="${esc(project)}"` +
    ` title="${esc(`Show ${project} sessions`)}" onclick="showProjectSessions(this.dataset.project)">${esc(project)}</button>`;
}

function showProjectSessions(project) {
  sessionProjectFilter = normalizeProjectKey(project);
  prefSet(SESSION_PROJECT_FILTER_KEY, sessionProjectFilter);
  closeSessionTerminal();
}

// Agent label of a session: the agent preset it was started with from New session,
// else its runtime's name.
function sessionAgentLabel(session) {
  const preset = session.metadata && (session.metadata.agent_preset || session.metadata.preset);
  return typeof preset === 'string' && Object.hasOwn(AGENT_PRESETS, preset) && AGENT_PRESETS[preset].runtime === session.runtime
    ? preset : sessionRuntimes[session.runtime];
}

function renderSessionIdentity(session, project, linkProject = false) {
  const agent = sessionAgentLabel(session);
  return `${linkProject ? renderProjectFilterPill(project) : renderProjectPill(project, 'session-path')}<span class="pill session-agent ${esc(agent)}">${esc(agent)}</span>`;
}

function renderSessionTitle(label, statusIcon = '') {
  const title = `<strong class="session-name" title="${esc(label)}">${esc(label)}</strong>`;
  return statusIcon ? `<span class="session-title-row">${statusIcon}${title}</span>` : title;
}

function renderSessionHeading(session, project, label, statusIcon = '') {
  return `<span class="session-identity">${renderSessionIdentity(session, project)}</span>${renderSessionTitle(label, statusIcon)}`;
}

function renderSessionTime(activity) {
  return `<time datetime="${new Date(activity).toISOString()}" title="${esc(fmtDateTime(activity))}">${esc(fmtHumanTime(activity))}</time>`;
}

// Delete mode: the checkbox button in the Closed Sessions header turns it on, cards
// then toggle selection, and "Delete (N)" deletes every selected session at once.
let sessionDeleteMode = false;
const sessionsToDelete = new Set();
// Delete mode left with nothing selected turns itself off after a while.
const SESSION_DELETE_IDLE_MS = 15000;
let sessionDeleteIdleTimer = null;

function armSessionDeleteIdleTimer() {
  clearTimeout(sessionDeleteIdleTimer);
  sessionDeleteIdleTimer = sessionDeleteMode && !sessionsToDelete.size
    ? setTimeout(() => setSessionDeleteMode(false), SESSION_DELETE_IDLE_MS)
    : null;
}

const CONTINUE_DEFAULT_PROMPT = 'Briefly summarize where the session left off and ask how to proceed.';
let openSessionOverflowKey = null;
let pendingContinueFrom = null;

function renderPendingContinueBanner() {
  const row = document.getElementById('new-session-continue-pill');
  const form = document.getElementById('new-session-form');
  const promptEl = document.getElementById('new-session-prompt');
  if (form) form.classList.toggle('has-continue', Boolean(pendingContinueFrom));
  if (promptEl) {
    if (pendingContinueFrom) {
      promptEl.placeholder = CONTINUE_DEFAULT_PROMPT;
    } else {
      const projectId = document.getElementById('new-session-project-id')?.value || '';
      const project = (Array.isArray(state.projects) ? state.projects : []).find(p => p.id === projectId);
      promptEl.placeholder = project ? `Work on ${project.name}` : 'Initial prompt';
    }
  }
  if (!row) return;
  if (!pendingContinueFrom) {
    row.hidden = true;
    row.replaceChildren();
    return;
  }
  const title = pendingContinueFrom.name || 'Untitled';
  const point = pendingContinueFrom.log_timestamp || pendingContinueFrom.forked_at || '';
  const tip = `${pendingContinueFrom.runtime} · ${pendingContinueFrom.session_id}${point ? ` · ${point}` : ''}`;
  row.innerHTML = `<span class="session-continue-pill" title="${esc(tip)}">
    <span>Continue session ${esc(title)}</span>
    <button type="button" onclick="cancelPendingContinue()" title="Remove continued session" aria-label="Remove continued session">×</button>
  </span>`;
  row.hidden = false;
}

function clearPendingContinueFrom() {
  pendingContinueFrom = null;
  continueDraft = null;
  renderPendingContinueBanner();
}

// Text typed for the fork stays as the New session prompt; without any, the earlier prompt returns.
function cancelPendingContinue() {
  const typed = continueDraft;
  clearPendingContinueFrom();
  if (typed) setNewSessionDraft(typed);
  fillNewSessionPrompt(newSessionDraft);
}

function closeSessionOverflow() {
  if (!openSessionOverflowKey) return;
  openSessionOverflowKey = null;
  document.querySelectorAll('.session-overflow-menu:not([hidden])').forEach(menu => {
    menu.hidden = true;
    const btn = menu.previousElementSibling;
    if (btn) btn.setAttribute('aria-expanded', 'false');
  });
}

function toggleSessionOverflow(button, event) {
  if (event) event.stopPropagation();
  const key = button.dataset.overflowKey || '';
  const wasOpen = openSessionOverflowKey === key;
  closeSessionOverflow();
  if (wasOpen || !key) return;
  openSessionOverflowKey = key;
  const menu = button.nextElementSibling;
  if (menu) menu.hidden = false;
  button.setAttribute('aria-expanded', 'true');
}

document.addEventListener('click', event => {
  if (openSessionOverflowKey && !event.target.closest('.session-overflow')) {
    closeSessionOverflow();
  }
});

document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && openSessionOverflowKey) {
    closeSessionOverflow();
  }
});

function buildContinueSessionPrefix(meta) {
  const id = meta.session_id || '';
  const runtime = meta.runtime || '';
  const title = (meta.name || 'Untitled').trim();
  const runtimeLabel = {
    antigravity: 'Antigravity (agy)',
    claude: 'Claude Code',
    codex: 'Codex',
    copilot: 'GitHub Copilot CLI',
    pi: 'Pi',
  }[runtime] || runtime;
  return [
    `Continue the work from the ${runtimeLabel} session "${title}" (ID: ${id}).`,
    '',
    'First read its transcript, named below, to recover full context, decisions, and current state.',
    ...(meta.workspace ? [
      `Its git worktrees, if it made any, are in ${meta.workspace}. Do not work in them: if you need its unmerged commits, start your own branch from its branch. Uncommitted changes exist only there.`,
    ] : []),
  ].join('\n');
}

function startContinueOrForkSession(session, mode) {
  if (!session || !session.session_id) return;
  const projects = Array.isArray(state.projects) ? state.projects : [];
  const sessProjectName = sessionProjectName(session);
  const matchedProject = sessProjectName
    ? projects.find(p => normalizeProjectKey(p.name) === normalizeProjectKey(sessProjectName))
    : null;
  const activeFilter = activeSessionProjectFilter();
  const currentProject = activeFilter
    ? projects.find(p => normalizeProjectKey(p.name) === activeFilter)
    : null;
  const targetProject = matchedProject || currentProject || (projects.length === 1 ? projects[0] : null);
  if (!targetProject) {
    sessionActionError = 'Pick a saved project in the filter to continue this session.';
    render();
    window.scrollTo({ top: 0, behavior: 'smooth' });
    return;
  }
  sessionActionError = '';
  const forkedAt = new Date().toISOString();
  const logTimestamp = session.updated_at ? new Date(session.updated_at * 1000).toISOString() : null;
  pendingContinueFrom = {
    runtime: session.runtime,
    session_id: session.session_id,
    name: (session.name || 'Untitled').trim().slice(0, 200),
    fork_mode: mode,
    forked_at: forkedAt,
    ...(logTimestamp ? { log_timestamp: logTimestamp } : {}),
    ...(typeof session.metadata?.workspace === 'string' ? { workspace: session.metadata.workspace } : {}),
  };
  const targetKey = normalizeProjectKey(targetProject.name);
  if (activeSessionProjectFilter() !== targetKey) {
    setSessionProjectFilter(targetKey);
  }
  renderPendingContinueBanner();
  continueDraft = null;
  fillNewSessionPrompt(null);
  document.getElementById('new-session-prompt')?.focus({ preventScroll: true });
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function continueOrForkSession(button, event) {
  if (event) event.stopPropagation();
  closeSessionOverflow();
  const { sessionId, runtime, forkMode } = button.dataset;
  const mode = forkMode === 'fork' ? 'fork' : 'continue';
  const session = sessionReport?.sessions?.find(
    s => s.runtime === runtime && s.session_id === sessionId
      && (mode === 'fork' ? Boolean(s.tmux_pane) : !s.tmux_pane)
  );
  if (!session) return;
  startContinueOrForkSession(session, mode);
}

function renderSessionCardActions(s, mode, primaryBtnHtml, disabled) {
  const label = mode === 'fork' ? 'Fork session' : 'Continue';
  const disabledAttr = disabled ? 'disabled' : '';
  const overflowKey = `${mode}/${s.runtime}/${s.session_id}`;
  const menuOpen = openSessionOverflowKey === overflowKey;
  const inlineBtn = `<button type="button" class="ghost session-continue-inline"
    data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}" data-fork-mode="${mode}"
    onclick="continueOrForkSession(this, event)" ${disabledAttr}>${label}</button>`;
  const deleteItem = mode === 'continue' ? `<button type="button" role="menuitem" class="text-danger"
        data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}"
        onclick="closeSessionOverflow(); launchSession({action: 'delete_recent', runtime: this.dataset.runtime, session_id: this.dataset.sessionId})">Delete</button>` : '';
  const overflowMenu = `<div class="session-overflow${deleteItem ? ' session-overflow-wide' : ''}">
    <button type="button" class="ghost icon-btn session-overflow-toggle"
      data-overflow-key="${esc(overflowKey)}" aria-haspopup="menu" aria-expanded="${menuOpen}"
      aria-label="More session actions" title="More actions"
      onclick="toggleSessionOverflow(this, event)" ${disabledAttr}>${ICON_MORE}</button>
    <div class="session-overflow-menu" role="menu"${menuOpen ? '' : ' hidden'}>
      <button type="button" role="menuitem" class="session-continue-item"
        data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}" data-fork-mode="${mode}"
        onclick="continueOrForkSession(this, event)">${label}</button>
      ${deleteItem}
    </div>
  </div>`;
  return `<div class="session-action session-card-actions">${inlineBtn}${primaryBtnHtml}${overflowMenu}</div>`;
}

function setSessionDeleteMode(on) {
  closeSessionOverflow();
  sessionDeleteMode = on;
  sessionsToDelete.clear();
  armSessionDeleteIdleTimer();
  render();
}

function toggleSessionForDelete(button) {
  const key = `${button.dataset.runtime}/${button.dataset.sessionId}`;
  if (!sessionsToDelete.delete(key)) sessionsToDelete.add(key);
  armSessionDeleteIdleTimer();
  render();
}

async function deleteSelectedSessions() {
  const sessions = [...sessionsToDelete].map(key => {
    const slash = key.indexOf('/');
    return { runtime: key.slice(0, slash), session_id: key.slice(slash + 1) };
  });
  if (!sessions.length) return;
  setSessionDeleteMode(false);
  const marks = sessions.map(s => ({ ...s, at: Date.now(), confirmed: false }));
  deletingSessions.push(...marks);
  for (const s of sessions) recentlyClosedAt.delete(`${s.runtime}/${s.session_id}`);
  sessionActionError = '';
  render();
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
  const endpoint = '/api/ui/sessions/launch';
  let failed = sessions;
  try {
    const response = await fetch(endpoint, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, action: 'delete_recent_many', sessions }),
    });
    const request = await response.json();
    if (!response.ok) throw new Error(request.error);
    let result;
    for (let i = 0; i < 48; i++) {
      const status = await fetch(endpoint + '/' + request.id);
      result = await status.json();
      if (!status.ok || result.error) throw new Error(result.error);
      if (result.removed) break;
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    if (!result?.removed) throw new Error('The agent did not confirm the deletion.');
    failed = result.failed || [];
    if (failed.length) sessionActionError = `Could not delete ${failed.length} of ${sessions.length} sessions.`;
  } catch (error) {
    sessionActionError = error.message;
  }
  const isFailed = mark => failed.some(f => isClosingSession(f, mark));
  for (const mark of marks) mark.confirmed = !isFailed(mark);
  deletingSessions = deletingSessions.filter(p => !marks.includes(p) || p.confirmed);
  await fetchSessions();
}

function renderSessionDeleteControls(sessions) {
  const deletable = new Set(sessions.filter(canDeleteClosedSession).map(s => `${s.runtime}/${s.session_id}`));
  for (const key of sessionsToDelete) if (!deletable.has(key)) sessionsToDelete.delete(key);
  // With nothing to delete, an invisible stand-in keeps the header as tall as with the button.
  if (!sessionDeleteMode && !deletable.size) {
    return `<button type="button" class="ghost icon-btn session-delete-toggle" style="visibility:hidden"
    disabled tabindex="-1" aria-hidden="true">${ICON_CHECKBOX}</button>`;
  }
  // The checkbox button enters delete mode and turns into a red trash, which deletes the
  // selected sessions, or leaves delete mode when nothing is selected.
  const count = sessionsToDelete.size;
  const [cls, action, label] = !sessionDeleteMode
    ? ['ghost', 'setSessionDeleteMode(true)', 'Select sessions to delete']
    : count
      ? ['del-btn', 'deleteSelectedSessions()', `Delete ${count} selected session${count === 1 ? '' : 's'}`]
      : ['del-btn', 'setSessionDeleteMode(false)', 'Cancel deleting'];
  return `<button type="button" class="${cls} icon-btn session-delete-toggle" onclick="${action}"
    title="${esc(label)}" aria-label="${esc(label)}">${sessionDeleteMode ? ICON_TRASH : ICON_CHECKBOX}</button>`;
}

function canDeleteClosedSession(s) {
  if (!s.session_id || s.pending || deletingSessionFor(s)) return false;
  const closing = closingSessionFor(s);
  return Date.now() - sessionReport.reported_at * 1000 < 120000 && !(closing && !closing.confirmed);
}

const SESSION_ACTIVITY_LABELS = {
  waiting_for_approval: 'Waiting for approval',
  working: 'Working',
  ready: 'Ready',
  waiting_for_input: 'Waiting for input',
};

// A request belongs to a session when the agent's conversation id in its context matches.
function requestMatchesSession(request, session) {
  const context = request.context || {};
  const runtime = { 'claude-code': 'claude', agy: 'antigravity' }[context.runtime] || context.runtime;
  const id = context.session_id || context.thread_id || context.conversation_id;
  return Boolean(session.session_id) && runtime === session.runtime
    && typeof id === 'string' && id.toLowerCase() === session.session_id;
}

// The live tmux session a request comes from, if the latest session report knows it.
function sessionForRequest(request) {
  return sessionReport?.sessions?.find(s => s.tmux_pane && requestMatchesSession(request, s));
}

// The server records the session's project when the request arrives.
function requestProjectName(request) {
  return typeof request.project === 'string' ? request.project : '';
}

function renderRequestSession(session) {
  if (!session) return '';
  const name = session.name || 'Untitled';
  return `<button type="button" class="ghost request-session" data-tmux-pane="${esc(session.tmux_pane)}"
    data-runtime="${esc(session.runtime)}" onclick="openRequestSession(this)"
    title="Open terminal: ${esc(name)}">${esc(name)}</button>`;
}

function openRequestSession(button) {
  const { tmuxPane, runtime } = button.dataset;
  const session = sessionReport?.sessions?.find(s => s.tmux_pane === tmuxPane && s.runtime === runtime);
  if (!session) return;
  const fromGrid = activeTab === 'sessions' && sessionGridOpen;
  if (activeTab !== 'sessions') setTab('sessions');
  openSessionPane(session, true, { returnToGrid: fromGrid });
}

function sessionActivityState(session) {
  const awaitingApproval = state.pending.some(request =>
    request.status === 'pending' && requestMatchesSession(request, session));
  if (awaitingApproval) return 'waiting_for_approval';
  const prompted = sessionPromptActivity.get(`${session.runtime}/${session.tmux_pane}`);
  if (prompted && Date.now() - prompted.at < PROMPT_ACTIVITY_TTL
      && (!prompted.sessionId || prompted.sessionId === session.session_id)) return 'working';
  return Object.hasOwn(SESSION_ACTIVITY_LABELS, session.activity) ? session.activity : 'ready';
}

function renderSessionStatusIcon(kind, label) {
  if (!kind || !label) return '';
  const icon = kind === 'working'
    ? '<span class="session-status-icon" aria-hidden="true"><span></span><span></span><span></span></span>'
    : '<span class="session-status-icon" aria-hidden="true"></span>';
  return `<span class="session-status-bullet session-activity--${esc(kind)}" title="${esc(label)}" aria-hidden="true">${icon}</span>`;
}

function renderSessionActivityLabel(label) {
  return label ? `<span class="pill session-activity">${esc(label)}</span>` : '';
}

// Unlike activity labels, these stay visible on mobile: Starting/Reopening/Deleting
// cards have no other way to say what is happening.
function renderSessionPendingLabel(label) {
  return `<span class="pill session-pending-label">${esc(label)}</span>`;
}

// emptyHtml is markup (callers escape any text in it), so it can hold a link.
function renderSessionSection(title, sessions, interactive, emptyHtml, headerExtra = '') {
  const cards = sessions.map(s => {
    const project = sessionProjectName(s);
    const edge = projectEdgeClass(project);
    if (s.pending) {
      const status = s.action === 'resume' ? 'Reopening…' : 'Starting…';
      return `<article class="card session-card session-pending-card${edge}" aria-busy="true">
        <span class="session-description">${renderSessionHeading(s, project, s.name || 'Untitled', renderSessionStatusIcon('pending', status))}
        </span><span class="meta session-meta">${renderSessionPendingLabel(status)}</span></article>`;
    }
    const activity = s.updated_at * 1000;
    if (!interactive && deletingSessionFor(s)) {
      return `<article class="card session-card session-pending-card${edge}" aria-busy="true">
        <span class="session-description">${renderSessionHeading(s, project, s.name || 'Untitled')}
        </span><span class="meta session-meta">${renderSessionTime(activity)}</span>
        <span class="session-action session-terminal-actions">${renderSessionPendingLabel('Deleting…')}</span></article>`;
    }
    const closing = !interactive && closingSessionFor(s);
    const closingPending = Boolean(closing && !closing.confirmed);
    const statusKind = interactive ? sessionActivityState(s) : '';
    const statusLabel = interactive ? (SESSION_ACTIVITY_LABELS[statusKind] || '') : '';
    const statusPill = renderSessionActivityLabel(statusLabel);
    const contents = `<span class="session-description">${renderSessionHeading(s, project, s.name || 'Untitled', renderSessionStatusIcon(statusKind, statusLabel))}
    </span><span class="meta session-meta">
      ${statusPill}
      ${renderSessionTime(activity)}
    </span>`;
    if (!interactive) {
      const canManage = canDeleteClosedSession(s);
      if (sessionDeleteMode && canManage) {
        const marked = sessionsToDelete.has(`${s.runtime}/${s.session_id}`);
        return `<article class="card session-card session-delete-card${marked ? ' session-delete-marked' : ''}${edge}">
          <button type="button" class="session-open" aria-label="Mark ${esc(s.name || 'Untitled')} for deletion"
            aria-pressed="${marked}" data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}"
            onclick="toggleSessionForDelete(this)"></button>${contents}
          <span class="session-action session-delete-check" aria-hidden="true"><span class="session-delete-sizer">Reopen</span><span class="session-checkbox">${marked ? ICON_CHECK : ''}</span></span></article>`;
      }
      let closedActions = '';
      if (canManage && !sessionDeleteMode) {
        const busy = sessionBusy(s.runtime, s.session_id);
        const canReopen = runtimeInstalled(s.runtime) && Boolean(s.directories?.length || s.cwd);
        const reopenBtn = canReopen
          ? `<button type="button" class="ghost" data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}"
              onclick="launchSession({action: 'resume', runtime: this.dataset.runtime, session_id: this.dataset.sessionId})"
              ${busy ? 'disabled' : ''}>Reopen</button>`
          : '';
        closedActions = renderSessionCardActions(s, 'continue', reopenBtn, busy);
      } else if (closingPending) {
        // Closing… takes the slot the Reopen button gets once the close is confirmed.
        closedActions = `<span class="session-action session-terminal-actions">${renderSessionPendingLabel('Closing…')}</span>`;
      }
      return `<article class="card session-card${edge}">${contents}${closedActions}</article>`;
    }
    const selected = Boolean(selectedSession?.pane) && selectedSession.pane === s.tmux_pane;
    const closeRequested = Boolean(closingSessionFor(s));
    const activeBusy = sessionBusy(s.runtime, s.session_id);
    const closeButton = s.session_id && (statusKind !== 'working' || closeRequested) ? `<button type="button" class="ghost"
      data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}" data-pane="${esc(s.tmux_pane)}"
      onclick="launchSession({action: 'close', runtime: this.dataset.runtime, session_id: this.dataset.sessionId, pane: this.dataset.pane})"
      ${activeBusy ? 'disabled' : ''}>${closeRequested ? 'Closing…' : 'Close'}</button>` : '';
    const activeActions = s.session_id
      ? renderSessionCardActions(s, 'fork', closeButton, activeBusy)
      : '';
    return `<article class="card rule-card session-card session-active-card${edge}">
      <button type="button" class="session-open" aria-label="Open ${esc(s.name || 'Untitled')}"
      data-tmux-pane="${esc(s.tmux_pane)}" data-runtime="${esc(s.runtime)}" data-project="${esc(project)}"
      data-session-id="${esc(s.session_id || '')}" aria-pressed="${selected}"
      onclick="selectActiveSession(this)"></button>${contents}${activeActions}</article>`;
  }).join('');
  const header = interactive ? ''
    : headerExtra ? `<div class="session-launch-controls"><h2 class="panel-title">${esc(title)}</h2>${headerExtra}</div>`
    : `<h2 class="panel-title">${esc(title)}</h2>`;
  return `<section class="session-section" ${interactive ? 'aria-labelledby="active-sessions-title"' : 'id="sessions-closed"'}>
    ${header}
    ${cards || `<div class="empty">${emptyHtml}</div>`}</section>`;
}

function renderReviewSessionsSection(reviews) {
  const cards = reviews.map(s => {
    const activity = s.updated_at * 1000;
    return `<article class="card session-card${projectEdgeClass(sessionProjectName(s))}"><span class="session-description">${renderSessionHeading(s, sessionProjectName(s), s.name || 'Untitled')}
      </span><span class="meta session-meta">
        <time datetime="${new Date(activity).toISOString()}" title="${esc(fmtDateTime(activity))}">${esc(fmtHumanTime(activity))}</time>
      </span></article>`;
  }).join('');
  return `<details id="sessions-reviews" class="session-section session-reviews">
    <summary class="panel-title">AI reviews (${reviews.length})</summary>
    ${cards}</details>`;
}
