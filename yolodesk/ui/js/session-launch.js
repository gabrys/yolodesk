function matchesPendingSession(session, pending) {
  if (!session.tmux_pane || session.runtime !== pending.runtime) return false;
  if (pending.action === 'resume') return session.session_id === pending.session_id;
  return session.launch_id === pending.id || session.tmux_pane === pending.tmux_pane;
}

function prunePendingSessions() {
  const now = Date.now();
  const liveReport = sessionReport?.reported_at && now - sessionReport.reported_at * 1000 < 120000;
  const active = liveReport ? sessionReport.sessions.filter(s => s.tmux_pane) : [];
  pendingSessions = pendingSessions.filter(p =>
    (!p.tmux_pane || now - p.created_at < PENDING_SESSION_TTL)
    && !active.some(s => matchesPendingSession(s, p))
  );
  closingSessions = closingSessions.filter(p => {
    if (!p.confirmed) return true;
    const row = sessionReport?.sessions?.find(s => isClosingSession(s, p));
    return row?.tmux_pane && now - p.at < PENDING_SESSION_TTL;
  });
  deletingSessions = deletingSessions.filter(p => !p.confirmed
    || (now - p.at < PENDING_SESSION_TTL && sessionReport?.sessions?.some(s => isClosingSession(s, p))));
}

function deletingSessionFor(session) {
  return session.session_id && deletingSessions.find(p => isClosingSession(session, p));
}

function isClosingSession(session, closing) {
  return session.runtime === closing.runtime && session.session_id === closing.session_id;
}

function sessionBusy(runtime, sessionId) {
  return Boolean(sessionId) && busySessions.has(`${runtime}/${sessionId}`);
}

function closingSessionFor(session) {
  return session.session_id && closingSessions.find(p => isClosingSession(session, p));
}

async function waitForPendingSession(pending) {
  for (let i = 0; i < 30 && activeTab === 'sessions'; i++) {
    await fetchSessions();
    const liveReport = sessionReport?.reported_at && Date.now() - sessionReport.reported_at * 1000 < 120000;
    const session = liveReport && sessionReport.sessions.find(s => matchesPendingSession(s, pending));
    if (session ? session.session_id : !pendingSessions.includes(pending)) return;
    await new Promise(resolve => setTimeout(resolve, 2000));
  }
}

// options.selection: a closed session's open view that reopens in place (reopenClosedSession).
// options.draft: the message of a new session, given back to the form if the launch fails.
async function launchSession(action, options = {}) {
  const inPlace = action.action === 'resume' ? options.selection || null : null;
  const isDelete = action.action === 'delete_recent';
  const isStart = action.action === 'start';
  const isContinue = isStart && Boolean(action.metadata?.continued_from);
  const busyKey = !isDelete && !isStart ? `${action.runtime}/${action.session_id}` : null;
  if (isDelete) {
    if (deletingSessionFor(action)) return;
  } else if (isStart) {
    if (startingSession) return;
    startingSession = true;
  } else {
    if (busySessions.has(busyKey)) {
      if (inPlace) {
        inPlace.reopening = false;
        render();
      }
      return;
    }
    busySessions.add(busyKey);
  }
  sessionActionError = '';
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
  let pending = null;
  let closing = null;
  if (action.action === 'close' || action.action === 'delete_recent') {
    closing = { runtime: action.runtime, session_id: action.session_id, at: Date.now(), confirmed: false };
    const closeKey = `${action.runtime}/${action.session_id}`;
    if (action.action === 'close') {
      closingSessions.push(closing);
      recentlyClosedAt.set(closeKey, closing.at);
    } else {
      deletingSessions.push(closing);
      recentlyClosedAt.delete(closeKey);
    }
  } else {
    closingSessions = closingSessions.filter(p => !isClosingSession(action, p));
    if (action.session_id) recentlyClosedAt.delete(`${action.runtime}/${action.session_id}`);
    const existing = action.action === 'resume'
      ? sessionReport?.sessions?.find(s => s.runtime === action.runtime && s.session_id === action.session_id)
      : null;
    const metaTitle = typeof action.metadata?.title === 'string'
      ? action.metadata.title.trim().replace(/\s+/g, ' ').slice(0, 240)
      : '';
    const name = action.action === 'resume'
      ? (existing?.name || 'Untitled')
      : (metaTitle || promptTitle(action.prompt || '') || 'New session');
    pending = {
      id,
      action: action.action,
      runtime: action.runtime,
      cwd: action.action === 'resume' ? (existing?.cwd || '') : action.directory,
      metadata: action.action === 'resume' ? (existing?.metadata || {}) : (action.metadata || {}),
      hostname: action.action === 'resume' ? (existing?.hostname || null) : null,
      name,
      session_id: action.session_id || null,
      tmux_pane: null,
      created_at: Date.now(),
      pending: true,
    };
    pendingSessions.unshift(pending);
  }
  // The pending card now carries the prompt, so free the form for the next one.
  if (isStart) {
    if (!isContinue) setNewSessionDraft(null);
    fillNewSessionPrompt(null);
    // Drop focus so the keyboard (and on mobile the on-screen keyboard) gets out of the way.
    document.getElementById('new-session-prompt')?.blur();
  }
  if (action.action === 'resume' && !inPlace) {
    openSessionPane(pending, true, { returnToGrid: sessionGridOpen });
  } else {
    render();
  }
  const endpoint = '/api/ui/sessions/launch';
  try {
    const response = await fetch(endpoint, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, ...action }),
    });
    const request = await response.json();
    if (!response.ok) throw new Error(request.error);
    if (isStart) {
      // Accepted: the pending card tracks this launch, so the form can start another.
      startingSession = false;
      if (activeTab === 'sessions') render();
    }
    let result;
    for (let i = 0; i < 48; i++) {
      const status = await fetch(endpoint + '/' + request.id);
      result = await status.json();
      if (!status.ok || result.error) throw new Error(result.error);
      if (result.pane || result.closed || result.removed) break;
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    if (action.action === 'close' || action.action === 'delete_recent') {
      if (!(action.action === 'close' ? result?.closed : result?.removed)) {
        throw new Error('The agent did not confirm the session action.');
      }
      if (closing) closing.confirmed = true;
      await fetchSessions();
      return;
    }
    const pane = result?.pane;
    if (!pane) throw new Error('The agent did not confirm the launch. Check tmux before retrying.');
    pending.tmux_pane = pane;
    // The fork is running; bring back the prompt that was typed before it.
    if (isContinue && !pendingContinueFrom && !messageDraft(document.getElementById('new-session-prompt'))) {
      fillNewSessionPrompt(newSessionDraft);
    }
    if (inPlace) {
      reattachClosedSelection(inPlace, pane, pending.hostname, Boolean((action.prompt || '').trim()));
    } else if (selectedSession?.pending && selectedSession.pendingId === id) {
      activatePendingSessionSelection(selectedSession, pane, pending.hostname);
    }
    // The initial prompt starts work right away; show it until agent reports catch up.
    if (action.action === 'start' && ((action.prompt || '').trim() || action.metadata)) {
      markSessionPrompted(action.runtime, pane, '');
    }
    prunePendingSessions();
    waitForPendingSession(pending);
  } catch (error) {
    if (closing) {
      closingSessions = closingSessions.filter(p => p !== closing);
      deletingSessions = deletingSessions.filter(p => p !== closing);
      if (action.action === 'close') recentlyClosedAt.delete(`${action.runtime}/${action.session_id}`);
    }
    if (pending) {
      pendingSessions = pendingSessions.filter(p => p.id !== id);
      if (selectedSession?.pending && selectedSession.pendingId === id) {
        clearSessionSelection();
        restoreSessionsView();
        setSessionPath();
      }
    }
    // Give a failed prompt back unless a new one was typed meanwhile.
    if (isStart) {
      const draft = options.draft || null;
      if (!newSessionDraft) setNewSessionDraft(draft);
      if (!pendingContinueFrom && !messageDraft(document.getElementById('new-session-prompt'))) {
        fillNewSessionPrompt(draft);
      }
    }
    sessionActionError = error.message;
    // A closed view keeps its typed message and shows why reopening failed.
    if (inPlace && selectedSession === inPlace) {
      inPlace.reopening = false;
      const status = document.getElementById('session-preview-status');
      if (status) status.textContent = error.message;
    }
  } finally {
    if (isStart) startingSession = false;
    if (busyKey) busySessions.delete(busyKey);
    if (activeTab === 'sessions') render();
  }
}
function markSessionPrompted(runtime, pane, sessionId) {
  sessionPromptActivity.set(`${runtime}/${pane}`, { sessionId, at: Date.now(), reports: 0 });
}

// The first report after a prompt may come from a scan made before it (the
// agent sends a finished collection on its next tick), so only `working`
// takes over at once; other activity counts from the second newer report.
// A pane that never shows up expires after PROMPT_ACTIVITY_TTL.
function expirePromptActivity(report) {
  const now = Date.now();
  const newer = report.reported_at > latestSessionReportAt;
  if (newer) latestSessionReportAt = report.reported_at;
  for (const [key, entry] of sessionPromptActivity) {
    if (newer) entry.reports += 1;
    const row = newer && report.sessions.find(s => s.tmux_pane && `${s.runtime}/${s.tmux_pane}` === key
      && Object.hasOwn(SESSION_ACTIVITY_LABELS, s.activity));
    if (now - entry.at >= PROMPT_ACTIVITY_TTL || (row && (row.activity === 'working' || entry.reports > 1))) {
      sessionPromptActivity.delete(key);
    }
  }
}

async function fetchSessions() {
  try {
    const res = await fetch('/api/ui/sessions');
    if (!res.ok) throw new Error('Session list unavailable');
    sessionReport = await res.json();
    expirePromptActivity(sessionReport);
  } catch {
    sessionReport = { error: true };
  }
  prunePendingSessions();
  if (activeTab !== 'sessions') return;
  const route = sessionFromPath();
  const session = route && Date.now() - sessionReport.reported_at * 1000 < 120000
    && sessionReport.sessions.find(s => s.runtime === route.runtime && s.session_id === route.id && s.tmux_pane);
  const identified = selectedSession && !selectedSession.sessionId && selectedSession.pane && sessionReport.sessions?.find(s =>
    s.runtime === selectedSession.runtime && s.tmux_pane === selectedSession.pane && s.session_id
  );
  if (identified) {
    selectedSession.sessionId = identified.session_id;
    selectedSession.label = identified.name || selectedSession.label;
    setSessionPath(identified);
  } else if (session && selectedSession?.runtime === session.runtime && selectedSession.pane === session.tmux_pane
      && selectedSession.sessionId === session.session_id) {
    // Already open: reopening would rebuild the preview and wipe what is being typed.
    selectedSession.hostname ||= session.hostname || null;
  } else if (session && selectedSession?.pending && selectedSession.runtime === session.runtime
      && selectedSession.sessionId === session.session_id) {
    activatePendingSessionSelection(selectedSession, session.tmux_pane, session.hostname);
  } else if (session) {
    openSessionPane(session, false);
  } else if (!selectedSession && route) {
    const pendingRoute = pendingSessions.find(p =>
      p.action === 'resume' && p.runtime === route.runtime && p.session_id === route.id
    );
    if (pendingRoute) openSessionPane(pendingRoute, false);
  } else if (selectedSession?.pane && !selectedSession.pending && !selectedSession.closed
      && sessionReport.reported_at * 1000 > (selectedSession.openedAt || 0) + SESSION_CLOSED_GRACE
      && !selectionPaneLive(selectedSession)) {
    // A fresh report scanned well after the view opened no longer lists its pane.
    markSessionClosed(selectedSession);
    return;
  }
  render();
}
