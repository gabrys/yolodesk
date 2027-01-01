let sessionReport;
let latestSessionReportAt = 0;
// Panes just sent a prompt or Enter, shown as working until agent reports catch up:
// `${runtime}/${pane}` -> { sessionId, at, reports }.
const sessionPromptActivity = new Map();
const PROMPT_ACTIVITY_TTL = 2 * 60 * 1000;
let selectedSession;
let sessionGridOpen = false;
// The Sessions tab remembers whether it shows the preview or the session cards.
const SESSION_GRID_PREF_KEY = 'yolodesk.sessions.grid';
let sessionGridState = null;
let sessionPreviewRevision = 0;
// A start is blocked only until the agent accepts it; resume and close are blocked
// per session (runtime/session_id) until they finish, so other sessions stay usable.
let startingSession = false;
const busySessions = new Set();
let pendingSessions = [];
// Sessions being closed show under Closed Sessions right away, until a report lists them without a pane.
let closingSessions = [];
const recentlyClosedAt = new Map();
// Closed sessions being deleted stay greyed out until a report no longer lists them.
let deletingSessions = [];
let sessionActionError = '';
const PENDING_SESSION_TTL = 5 * 60 * 1000;
// The agent reports up to 30 closed sessions (RECENT_LIMIT in local_sessions.py).
const CLOSED_SESSION_LIMIT = 30;
const sessionRuntimes = { codex: 'codex', claude: 'claude-code', antigravity: 'antigravity', copilot: 'copilot', pi: 'pi' };

function sessionFromPath() {
  const parts = location.pathname.split('/');
  const [, section, runtime, id] = parts;
  if (parts.length !== 4 || section !== 'sessions' || !Object.hasOwn(sessionRuntimes, runtime)
      || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id)) return null;
  return { runtime, id };
}

function setSessionPath(session) {
  const path = session?.session_id
    ? `${TAB_PATHS.sessions}/${session.runtime}/${session.session_id}` : TAB_PATHS.sessions;
  if (location.pathname !== path) history.pushState({ tab: 'sessions' }, '', path);
}

function isReviewPath(path) {
  return typeof path === 'string' && path.split('/').some(part => part.startsWith('yolodesk-review-'));
}

function isReviewSession(session) {
  const dirs = session.directories?.length ? session.directories : String(session.cwd || '').split(', ');
  return dirs.some(isReviewPath);
}

function sessionProjectName(session) {
  const meta = session?.metadata;
  if (!meta || typeof meta !== 'object') return '';
  return typeof meta.project === 'string' ? meta.project.trim() : '';
}
