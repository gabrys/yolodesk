function renderSessionsView(app) {
  if (!document.getElementById('session-tables')) {
    app.innerHTML = `<div id="sessions-nav"></div><div id="session-launch">
        <h2 id="new-session-title" class="panel-title session-new-title">New session</h2>
        <form id="new-session-form" class="card session-launch-form" aria-labelledby="new-session-title"
          onsubmit="submitNewSession(event)">
          <input type="hidden" id="new-session-project-id" name="project_id" value="">
          <div class="session-launch-options">
            <div class="session-launch-agents" role="group" aria-label="Agent"
              onchange="prefSet(NEW_SESSION_RUNTIME_KEY, event.target.value); updateFileButtons()">
              ${renderAgentPresetInputs()}
            </div>
          </div>
          <div id="new-session-agent-status" class="meta" role="status" hidden></div>
          <div id="new-session-continue-pill" class="session-continue-row" hidden></div>
          <div class="session-new-prompt-wrap prompt-scroll"><div class="prompt-content">
            <textarea id="new-session-prompt" class="session-prompt" name="prompt" aria-label="Initial prompt"
              placeholder="Initial prompt" maxlength="8000" rows="1" enterkeyhint="${PROMPT_ENTER_HINT}"
              onkeydown="handleSessionPromptKey(event)" oninput="handleNewSessionPromptInput(this)"></textarea>
            ${renderFileButton('new-session-prompt')}
            ${renderSendButton('Create session')}
            <button id="new-session-create-btn" type="submit" class="session-create-btn"
              title="Create session" aria-label="Create session">${ICON_SEND}</button>
          </div></div>
          ${renderMessageFiles('new-session-prompt')}
        </form>
        <output id="session-list-status" class="meta" role="status"></output>
        <div class="session-launch-controls">
          <h2 id="active-sessions-title" class="panel-title">Active sessions</h2>
          <button id="sessions-grid-open" type="button" class="ghost icon-btn session-grid-open"
            onclick="toggleSessionsGrid()" title="Preview all" aria-label="Preview all" aria-pressed="false">${ICON_GRID}</button>
        </div>
      </div>
      <section id="session-grid" aria-label="Active sessions preview" hidden>
        <div class="session-grid-body"></div>
      </section>
      <div id="session-tables"></div>
      <section id="session-terminal" aria-labelledby="session-terminal-title" hidden>
        <div class="session-terminal-bar">
          <button id="session-terminal-close" type="button" class="ghost" aria-label="Back to sessions" onclick="closeSessionTerminal()">‹</button>
          <div id="session-terminal-identity" class="session-identity"></div>
          <h2 id="session-terminal-title" class="panel-title"></h2>
          <div class="session-terminal-actions">
            <button id="session-copy-done-top" type="button" class="ghost" onclick="toggleSessionCopyMode()" title="Leave copy mode">Done</button>
            <button id="session-live-done" type="button" class="ghost" onclick="closeSessionLive()" title="Back to the preview">Done</button>
            <button id="session-attachments" type="button" class="ghost icon-btn" onclick="openAttachments()" hidden>${ICON_PAPERCLIP}<span></span></button>
            <button id="session-terminate" type="button" class="ghost" onclick="closeSelectedSession()" hidden>Close</button>
            <div id="session-terminal-overflow" class="session-overflow">
              <button type="button" class="ghost icon-btn session-overflow-toggle"
                data-overflow-key="terminal" aria-haspopup="menu" aria-expanded="false"
                aria-label="More session actions" title="More actions"
                onclick="toggleSessionOverflow(this, event)">${ICON_MORE}</button>
              <div class="session-overflow-menu" role="menu" hidden>
                <button id="session-copy-mode-item" type="button" role="menuitem" title="Select text to copy"
                  onclick="closeSessionOverflow(); toggleSessionCopyMode()">Select</button>
                <button id="session-live-item" type="button" role="menuitem" title="Type directly in the session's terminal"
                  onclick="closeSessionOverflow(); openSessionLive()">Terminal</button>
                <button id="session-fork-item" type="button" role="menuitem" onclick="forkSelectedSession()">Fork session</button>
              </div>
            </div>
          </div>
        </div>
        <div class="session-terminal-content"></div>
      </section>`;
    initNewSessionForm();
    promptResizeObserver.observe(document.getElementById('new-session-prompt'));
  }
  const overlayOpen = Boolean(selectedSession);
  document.getElementById('session-launch').hidden = overlayOpen;
  const awaitingRoute = sessionFromPath() && !selectedSession;
  const inactiveRoute = awaitingRoute && sessionReport?.reported_at;
  const routeStatus = awaitingRoute
    ? (inactiveRoute ? 'This session is not active in tmux.' : 'Waiting for the session list…') : '';
  const listStatus = document.getElementById('session-list-status');
  listStatus.textContent = sessionActionError || routeStatus;
  listStatus.classList.toggle('text-danger', Boolean(sessionActionError || inactiveRoute));
  renderNewSessionProjects();
  const gridToggle = document.getElementById('sessions-grid-open');
  gridToggle.setAttribute('aria-pressed', String(sessionGridOpen));
  gridToggle.title = sessionGridOpen ? 'Show session list' : 'Preview all';
  gridToggle.setAttribute('aria-label', gridToggle.title);
  const tables = document.getElementById('session-tables');
  tables.hidden = overlayOpen;
  const markup = renderSessions(sessionGridOpen);
  if (tables.sessionMarkup !== markup) {
    const focusedPane = document.activeElement?.closest('[data-tmux-pane]')?.dataset.tmuxPane;
    const focusedDeleteToggle = document.activeElement?.classList.contains('session-delete-toggle');
    const reviewsOpen = Boolean(tables.querySelector('.session-reviews')?.open);
    tables.innerHTML = markup;
    tables.sessionMarkup = markup;
    if (reviewsOpen) {
      const details = tables.querySelector('.session-reviews');
      if (details) details.open = true;
    }
    if (focusedPane) {
      tables.querySelector(`.session-open[data-tmux-pane="${CSS.escape(focusedPane)}"]`)?.focus();
    } else if (focusedDeleteToggle) {
      tables.querySelector('.session-delete-toggle')?.focus({ preventScroll: true });
    }
  }
  renderSessionsNav(overlayOpen);
  const grid = document.getElementById('session-grid');
  const showGrid = sessionGridOpen && !selectedSession;
  grid.hidden = !showGrid;
  if (showGrid) {
    renderSessionsGrid(grid);
  } else if (sessionGridState) {
    stopSessionsGrid();
    grid.querySelector('.session-grid-body').replaceChildren();
  }
  const terminal = document.getElementById('session-terminal');
  const opening = selectedSession && terminal.sessionSelection !== selectedSession;
  terminal.hidden = !selectedSession;
  const content = terminal.querySelector('.session-terminal-content');
  if (!selectedSession) {
    content.replaceChildren();
    terminal.sessionSelection = undefined;
    return;
  }
  const closeTermBtn = document.getElementById('session-terminal-close');
  const backLabel = selectedSession.returnToGrid ? 'Back to all sessions' : 'Back to sessions';
  closeTermBtn.setAttribute('aria-label', backLabel);
  closeTermBtn.title = backLabel;
  const { label, runtime, project, pane } = selectedSession;
  const closed = Boolean(selectedSession.closed);
  const reopening = Boolean(selectedSession.pending || selectedSession.reopening);
  const session = pane && !closed ? sessionReport?.sessions?.find(s => s.tmux_pane === pane && s.runtime === runtime) : null;
  const status = reopening ? 'pending' : (closed ? 'closed' : (session ? sessionActivityState(session) : ''));
  const statusLabel = reopening ? 'Reopening…' : (closed ? 'Closed' : SESSION_ACTIVITY_LABELS[status]);
  const title = document.getElementById('session-terminal-title');
  const heading = renderSessionTitle(label, renderSessionStatusIcon(status, statusLabel));
  if (title.sessionHeading !== heading) {
    title.innerHTML = heading;
    title.sessionHeading = heading;
  }
  const identity = document.getElementById('session-terminal-identity');
  const details = renderSessionIdentity(
    session || { runtime, metadata: selectedSession.metadata },
    (session ? sessionProjectName(session) : '') || project,
    true,
  );
  if (identity.sessionDetails !== details) {
    identity.innerHTML = details;
    identity.sessionDetails = details;
  }
  const sessionId = session?.session_id || selectedSession.sessionId;
  const closeRequested = Boolean(closingSessionFor({ runtime, session_id: sessionId }));
  const canClose = Boolean(pane && sessionId && (status !== 'working' || closeRequested));
  const termBusy = sessionBusy(runtime, sessionId);
  const terminateBtn = document.getElementById('session-terminate');
  // A session that ended outside the UI swaps Close for Reopen.
  const canReopen = Boolean(sessionId) && runtimeInstalled(runtime);
  terminateBtn.hidden = closed ? !canReopen : !canClose;
  terminateBtn.disabled = termBusy || reopening;
  terminateBtn.textContent = closed ? (reopening ? 'Reopening…' : 'Reopen') : (closeRequested ? 'Closing…' : 'Close');
  terminal.classList.toggle('session-closed', closed);
  const promptField = document.getElementById('session-input');
  if (promptField) {
    promptField.placeholder = closed ? (canReopen ? 'Session closed · type to reopen' : 'Session closed · its agent is not installed') : SESSION_INPUT_PLACEHOLDER;
    if (closed) promptField.disabled = reopening || !canReopen;
  }
  updateAttachmentsButton();
  document.getElementById('session-live-item').hidden = !canOpenSessionLive(selectedSession);
  const forkItem = document.getElementById('session-fork-item');
  forkItem.hidden = !sessionId;
  // As on the session cards: a running session forks, a closed one continues.
  forkItem.textContent = closed ? 'Continue' : 'Fork session';
  // Select and Terminal stay usable while the session is busy; only Fork waits.
  forkItem.disabled = termBusy;
  // Copy mode swaps the bar's actions and the prompt for its own buttons (see the CSS).
  terminal.classList.toggle('copy-mode', Boolean(selectedSession.copyMode));
  terminal.classList.toggle('live-mode', Boolean(selectedSession.live));
  if (opening) {
    terminal.sessionSelection = selectedSession;
    terminal.style.removeProperty('--preview-grid-width');
    content.innerHTML = `<p id="session-preview-status" class="session-terminal-status" role="status">${selectedSession.pending ? 'Reopening session…' : 'Loading terminal preview…'}</p>
        <p id="session-action-status" class="session-terminal-status" role="status"></p>
        <div id="session-preview" class="session-preview" aria-label="Terminal screen"></div>
        <div id="session-live" class="session-live"></div>
        <form class="session-input" onsubmit="submitSessionInput(event)">
          <div class="prompt-scroll"><div class="prompt-content">
          <textarea id="session-input" class="session-prompt" rows="1" aria-label="Terminal input"
            placeholder="${SESSION_INPUT_PLACEHOLDER}"
            onkeydown="handleSessionPromptKey(event)" oninput="resizeSessionInput(this)"
            maxlength="1024" autocomplete="off" autocapitalize="off" spellcheck="false" enterkeyhint="${PROMPT_ENTER_HINT}" disabled></textarea>
          ${renderFileButton('session-input')}
          ${renderSendButton('Send')}
          <div class="session-keys">
            <button type="button" class="session-key-wide" onclick="sendSessionInput({ key: 'TabOnly' })" title="Tab" aria-label="Send Tab">Tab</button>
            <button type="button" class="session-key-glyph" onclick="sendSessionInput({ text: '' })" title="Enter" aria-label="Send Enter"><svg class="key-glyph" viewBox="0 0 10 12" aria-hidden="true"><path d="M8.5 0.75V8.5H1.5M4.5 5.5L1.5 8.5L4.5 11.5"/></svg></button>
            <button type="button" class="session-key-wide" onclick="sendSessionInput({ key: 'Escape' })" title="Escape (Shift+Esc)" aria-label="Send Escape">Esc</button>
            <button type="button" onclick="sendSessionInput({ key: 'Up' })" title="Up (Shift+↑)" aria-label="Send Up">↑</button>
            <button type="button" onclick="sendSessionInput({ key: 'Down' })" title="Down (Shift+↓)" aria-label="Send Down">↓</button>
            <button type="button" onclick="sendSessionInput({ key: 'BSpace' })" title="16× Backspace (Shift+Backspace)" aria-label="Send 16 backspaces">⌫</button>
          </div>
          <button type="button" class="session-reopen-key" onclick="reopenClosedSession('')">Reopen</button>
          </div></div>
          <div class="session-copy-actions">
            <button type="button" class="ghost" onclick="selectAllSessionCopy()">Select all</button>
            <button type="button" class="ghost" onclick="copySessionCopy(this)" title="Copy the selection, or everything when nothing is selected">Copy</button>
            <button type="button" class="ghost" onclick="toggleSessionCopyMode()" title="Leave copy mode">Done</button>
          </div>
        </form>
        ${renderMessageFiles('session-input')}`;
    updateFileButtons();
    promptResizeObserver.observe(document.getElementById('session-input'));
    const draft = takeSessionDraft(selectedSession);
    if (draft) fillMessage(document.getElementById('session-input'), draft);
    document.getElementById('session-terminal-close').focus({ preventScroll: true });
  }
}

function forkSelectedSession() {
  if (!selectedSession) return;
  const { runtime, pane, hostname, closed } = selectedSession;
  const mode = closed ? 'continue' : 'fork';
  const session = pane && !closed ? sessionReport?.sessions?.find(
    s => s.tmux_pane === pane && s.runtime === runtime && (!hostname || s.hostname === hostname)
  ) : null;
  const sessionId = session?.session_id || selectedSession.sessionId;
  if (!sessionId || sessionBusy(runtime, sessionId)) return;
  closeSessionOverflow();
  const fallback = {
    runtime,
    session_id: sessionId,
    name: selectedSession.label,
    metadata: selectedSession.project ? { project: selectedSession.project } : {},
    tmux_pane: closed ? null : pane,
  };
  clearSessionSelection();
  restoreSessionsView();
  setSessionPath();
  render();
  startContinueOrForkSession(session || fallback, mode);
}

function closeSelectedSession() {
  if (selectedSession?.closed) {
    const field = document.getElementById('session-input');
    // Not while a file is uploading: the message would go without it.
    if (field?.readOnly) return;
    const text = field ? sessionInputMessage(field) : '';
    if (text !== null) reopenClosedSession(text);
    return;
  }
  if (!selectedSession?.pane) return;
  closeSessionOverflow();
  const { runtime, pane } = selectedSession;
  const session = sessionReport?.sessions?.find(s => s.tmux_pane === pane && s.runtime === runtime);
  const sessionId = session?.session_id || selectedSession.sessionId;
  if (!sessionId || sessionBusy(runtime, sessionId)) return;
  clearSessionSelection();
  restoreSessionsView();
  setSessionPath();
  launchSession({ action: 'close', runtime, session_id: sessionId, pane });
}

function closeSessionTerminal() {
  closeSessionOverflow();
  const pane = selectedSession.pane;
  clearSessionSelection();
  restoreSessionsView();
  setSessionPath();
  render();
  if (!pane) return;
  const scope = sessionGridOpen ? '#session-grid ' : '';
  document.querySelector(`${scope}.session-open[data-tmux-pane="${CSS.escape(pane)}"]`)?.focus({ preventScroll: Boolean(scope) });
}

const tmuxShortcutKeys = new Map([
  ['Escape', 'Escape'], ['ArrowUp', 'Up'], ['ArrowDown', 'Down'],
  ['ArrowLeft', 'Left'], ['ArrowRight', 'Right'], ['Backspace', 'BSpace'],
]);
// The agent flag that says a key can be sent; keys not listed are arrows.

document.addEventListener('keydown', event => {
  if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.altKey || event.metaKey
      || activeTab !== 'sessions') return;
  // Escape closes only the dialog over the session.
  if (!selectedSession || document.querySelector('dialog[open]')) return;
  // The open terminal gets every key itself.
  if (selectedSession.live) return;
  if (!event.shiftKey && event.key === 'Escape') {
    event.preventDefault();
    closeSessionTerminal();
  } else if (event.shiftKey && event.target.closest?.('#session-terminal')) {
    const key = tmuxShortcutKeys.get(event.key);
    if (!key) return;
    // Terminal shortcuts apply only to an empty prompt, so editing keeps native keys.
    if (event.target.id === 'session-input' && event.target.value) return;
    // Each Shift+Backspace erases a whole chunk in tmux; holding it must not repeat that.
    if (key === 'BSpace' && event.repeat) return;
    event.preventDefault();
    sendSessionInput({ key });
  }
}, true);
