// Active sessions are listed from the last one started or reopened. tmux numbers panes in the
// order they open, so unlike the status or the last activity, this never changes while they run.
function sessionPaneNumber(session) {
  return Number(session.tmux_pane.split('%')[1]) || 0;
}

function getActiveLiveSessions(applyProjectFilter = true) {
  if (!sessionReport || sessionReport.error || !sessionReport.reported_at) return [];
  const liveReport = Date.now() - sessionReport.reported_at * 1000 < 120000;
  if (!liveReport) return [];
  return sessionReport.sessions
    .filter(s => !isReviewSession(s) && s.tmux_pane && !closingSessionFor(s)
      && (!applyProjectFilter || matchesSessionProjectFilter(s)))
    .sort((a, b) => sessionPaneNumber(b) - sessionPaneNumber(a));
}

// With the preview on, it shows the live and starting sessions, so they get no cards here.
function renderSessions(gridOpen = false) {
  if (!sessionReport) return '<div class="empty">Loading sessions…</div>';
  if (sessionReport.error) return '<div class="empty">Session list unavailable.</div>';
  if (!sessionReport.reported_at) return '<div class="empty">Waiting for the agent to report sessions.</div>';
  if (!sessionReport.sessions.length && !pendingSessions.length) return '<div class="empty">No local sessions found.</div>';
  prunePendingSessions();
  const filter = activeSessionProjectFilter();
  const regular = sessionReport.sessions.filter(s => !isReviewSession(s));
  const reviews = sessionReport.sessions.filter(s => isReviewSession(s) && matchesSessionProjectFilter(s))
    .sort((a, b) => b.updated_at - a.updated_at);
  const realActive = getActiveLiveSessions();
  const active = [...pendingSessions.filter(matchesSessionProjectFilter), ...realActive];
  const closingAt = s => closingSessionFor(s)?.at || 0;
  const closedSortAt = s => Math.max(
    s.updated_at * 1000,
    s.session_id ? (recentlyClosedAt.get(`${s.runtime}/${s.session_id}`) || 0) : 0,
  );
  const recent = regular.filter(s => closingSessionFor(s) || (!s.tmux_pane && s.status !== 'Archived'
    && !['', 'untitled'].includes(s.name.trim().toLowerCase())))
    .filter(s => !pendingSessions.some(p =>
      p.action === 'resume' && p.runtime === s.runtime && p.session_id === s.session_id
    ))
    .filter(matchesSessionProjectFilter)
    .sort((a, b) => (closingAt(b) - closingAt(a)) || (closedSortAt(b) - closedSortAt(a))).slice(0, CLOSED_SESSION_LIMIT);
  const emptyActive = renderNoActiveSessions();
  const emptyRecent = filter ? 'No closed sessions for this project.' : 'No closed sessions.';
  const activeSection = gridOpen ? '' : renderSessionSection('', active, true, emptyActive);
  return activeSection
    + renderSessionSection('Closed Sessions', recent, false, emptyRecent, renderSessionDeleteControls(recent))
    + (reviews.length ? renderReviewSessionsSection(reviews) : '');
}

function stopSessionPreview(selection) {
  if (!selection) return;
  selection.controller.abort();
  selection.resizeObserver?.disconnect();
  clearTimeout(selection.previewTimer);
  selection.terminal?.dispose();
  selection.terminal = undefined;
  stopSessionLive(selection);
}

// Unsent terminal input per session, kept until the page reloads.
const sessionDrafts = new Map();

// A session just started has no ID yet, so its draft may be filed under its pane.
function sessionDraftKeys({ runtime, sessionId, hostname, pane }) {
  return [sessionId && `${runtime}/${sessionId}`, pane && `${runtime}/${hostname || ''}/${pane}`].filter(Boolean);
}

function saveSessionDraft(selection) {
  // The field belongs to the selection only once its view has been rendered.
  if (!selection || document.getElementById('session-terminal')?.sessionSelection !== selection) return;
  const draft = messageDraft(document.getElementById('session-input'));
  const [key] = sessionDraftKeys(selection);
  // A message already on its way must not come back as a draft and get sent twice.
  if (draft && key && !selection.submittingText) sessionDrafts.set(key, draft);
}

function takeSessionDraft(selection) {
  let draft = null;
  for (const key of sessionDraftKeys(selection)) {
    draft ||= sessionDrafts.get(key) || null;
    sessionDrafts.delete(key);
  }
  return draft;
}

function clearSessionSelection() {
  saveSessionDraft(selectedSession);
  stopSessionPreview(selectedSession);
  selectedSession = undefined;
  document.getElementById('attachments-dialog').close();
  syncQueueCollapsed();
}

// The session open when the Sessions tab was last left, or null if the list was showing.
let rememberedSession = null;

function rememberOpenSession() {
  if (!selectedSession) {
    rememberedSession = null;
    return;
  }
  const { runtime, pane, hostname, sessionId, returnToGrid, openedAt } = selectedSession;
  rememberedSession = { runtime, pane, hostname, sessionId, returnToGrid, openedAt };
}

// Reopens the remembered session if it is still active or reopening; otherwise the list stays.
function reopenRememberedSession() {
  const left = rememberedSession;
  rememberedSession = null;
  if (!left) return;
  const session = sessionReport?.sessions?.find(s => s.runtime === left.runtime && s.tmux_pane && !closingSessionFor(s)
      && (left.sessionId ? s.session_id === left.sessionId
        : s.tmux_pane === left.pane && (!left.hostname || s.hostname === left.hostname)))
    || (left.sessionId && pendingSessions.find(p =>
      p.action === 'resume' && p.runtime === left.runtime && p.session_id === left.sessionId));
  if (!session) return;
  openSessionPane(session, true, { returnToGrid: left.returnToGrid });
  // Same pane as before: keep its age, so a session that ended meanwhile shows as closed at once.
  if (left.pane && selectedSession.pane === left.pane) selectedSession.openedAt = left.openedAt;
}

// Cards carry only some fields; the reported session adds the hostname, so a pane opened
// from a card matches the one the session poll later finds for its URL.
function reportedSession(runtime, pane, sessionId) {
  return sessionReport?.sessions?.find(s => s.runtime === runtime && s.tmux_pane === pane
    && (!sessionId || s.session_id === sessionId));
}

function selectActiveSession(row) {
  const { tmuxPane, runtime, project, sessionId } = row.dataset;
  openSessionPane({ tmux_pane: tmuxPane, name: row.closest('.session-card').querySelector('.session-name').textContent,
    runtime, project: project || '', session_id: sessionId,
    hostname: reportedSession(runtime, tmuxPane, sessionId)?.hostname });
}

function selectGridSession(button) {
  const { tmuxPane, runtime, project, sessionId } = button.dataset;
  const name = button.closest('.session-grid-tile').querySelector('.session-name').textContent;
  openSessionPane({ tmux_pane: tmuxPane, name, runtime, project: project || '', session_id: sessionId,
    hostname: reportedSession(runtime, tmuxPane, sessionId)?.hostname }, true, { returnToGrid: true });
}

function stopSessionsGrid() {
  const gridState = sessionGridState;
  sessionGridState = null;
  if (!gridState) return;
  gridState.controller.abort();
  clearTimeout(gridState.timer);
  for (const tile of gridState.tiles.values()) {
    tile.resizeObserver?.disconnect();
    tile.terminal?.dispose();
    tile.terminal = undefined;
  }
  gridState.tiles.clear();
}

// Switches between the preview and the session cards in place: no URL change, no history entry.
function toggleSessionsGrid() {
  sessionGridOpen = !sessionGridOpen;
  prefSet(SESSION_GRID_PREF_KEY, sessionGridOpen ? '1' : '');
  if (!sessionGridOpen) stopSessionsGrid();
  render();
}

// Leaving a session's terminal shows the Sessions tab in its remembered view.
function restoreSessionsView() {
  sessionGridOpen = prefGet(SESSION_GRID_PREF_KEY) === '1';
}
