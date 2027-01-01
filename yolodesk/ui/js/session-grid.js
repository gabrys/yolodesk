// xterm defaults to Unicode 6 widths, which give emoji such as ❌ and ✅ one column where
// tmux and the applications in it use two, shifting the rest of the row. The graphemes addon
// also widens sequences such as ⚠️, which addon-unicode11 leaves at one. Its API is proposed.
function createTerminal(options) {
  const terminal = new window.Terminal({ ...options, allowProposedApi: true });
  if (window.UnicodeGraphemesAddon) {
    terminal.loadAddon(new window.UnicodeGraphemesAddon.UnicodeGraphemesAddon());
  }
  return terminal;
}

const GRID_TILE_MAX_FONT = 12;
const GRID_TILE_FONT_FAMILY = 'ui-monospace, SFMono-Regular, Menlo, Consolas, "DejaVu Sans Mono", "Liberation Mono", monospace';
let gridCellRatioProbe = 0;

// A cell's width per pixel of font size, measured once from the grid's font the way xterm
// measures it, so a tile's first paint already picks the font it keeps.
function gridCellRatio() {
  if (gridCellRatioProbe) return gridCellRatioProbe;
  const probe = document.createElement('span');
  probe.style.cssText = 'position:absolute;visibility:hidden;white-space:pre;left:-9999px;top:0;'
    + `font-size:${GRID_TILE_MAX_FONT}px;font-kerning:none;font-variant-ligatures:none`;
  probe.style.fontFamily = GRID_TILE_FONT_FAMILY;
  probe.textContent = 'W'.repeat(32);
  document.body.appendChild(probe);
  const width = probe.getBoundingClientRect().width;
  probe.remove();
  if (width > 0) gridCellRatioProbe = width / 32 / GRID_TILE_MAX_FONT;
  return gridCellRatioProbe || 0.61;
}

// `cellRatio` is a cell's width per pixel of font size: probed until the tile's terminal
// has been measured, then exact, so a tile sized to its terminal keeps the full font.
function gridTileFontSize(host, cols, cellRatio = gridCellRatio()) {
  const style = getComputedStyle(host);
  const width = host.getBoundingClientRect().width - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  if (!(width > 0) || !(cols > 0)) return 10;
  return Math.max(8, Math.min(GRID_TILE_MAX_FONT, Math.floor((width / cols) / cellRatio + 1e-6)));
}

// Measure the drawn terminal and cap the grid's columns at the width that fits the widest
// tile's terminal exactly at full font size.
function fitGridTileWidth(tile) {
  const screen = tile.previewEl.querySelector('.xterm-screen');
  const screenWidth = screen ? screen.getBoundingClientRect().width : 0;
  if (!(screenWidth > 0) || !tile.frame || !tile.fontSize) return;
  tile.cellRatio = screenWidth / tile.frame.cols / tile.fontSize;
  const style = getComputedStyle(tile.previewEl);
  const contentWidth = tile.previewEl.getBoundingClientRect().width
    - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  const chrome = tile.el.getBoundingClientRect().width - contentWidth;
  const fitWidth = Math.ceil(tile.cellRatio * tile.frame.cols * GRID_TILE_MAX_FONT + chrome);
  tile.fitWidth = fitWidth;
  const body = tile.el.parentElement;
  if (!body || !sessionGridState) return;
  const widest = Math.max(...[...sessionGridState.tiles.values()].map(t => t.fitWidth || 0));
  body.style.setProperty('--grid-col-max', widest + 'px');
}

function gridTileVisibleRows(host, fontSize) {
  const style = getComputedStyle(host);
  const height = host.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
  if (!(height > 0)) return 24;
  return Math.max(4, Math.floor(height / (fontSize * 1.2)));
}

function paintGridTileScreen(gridState, tile, frame, force = false) {
  if (sessionGridState !== gridState || !frame) return;
  const host = tile.previewEl;
  const fontSize = gridTileFontSize(host, frame.cols, tile.cellRatio);
  const visibleRows = gridTileVisibleRows(host, fontSize);
  const previous = tile.frame;
  tile.frame = frame;
  if (!force && tile.terminal && previous?.screen === frame.screen
      && previous.cols === frame.cols && previous.rows === frame.rows
      && tile.fontSize === fontSize && tile.visibleRows === visibleRows) {
    return;
  }
  tile.fontSize = fontSize;
  tile.visibleRows = visibleRows;
  const lines = compactSessionRows(frame, visibleRows);
  const rows = lines.length;
  if (!tile.terminal) {
    tile.terminal = createTerminal({
      cols: frame.cols, rows, fontSize,
      theme: { background: '#0d1117', foreground: '#e6edf3' },
      disableStdin: true, convertEol: true, scrollback: 0, cursorInactiveStyle: 'none',
      fontFamily: GRID_TILE_FONT_FAMILY,
    });
    tile.terminal.open(host);
    tile.terminal.textarea.tabIndex = -1;
    tile.terminal.textarea.inert = true;
    tile.terminal.textarea.style.pointerEvents = 'none';
    if (window.ResizeObserver) {
      tile.resizeObserver = new ResizeObserver(() => {
        if (sessionGridState !== gridState || !tile.frame) return;
        const nextFont = gridTileFontSize(host, tile.frame.cols, tile.cellRatio);
        const nextRows = gridTileVisibleRows(host, nextFont);
        if (nextFont !== tile.fontSize || nextRows !== tile.visibleRows) {
          paintGridTileScreen(gridState, tile, tile.frame, true);
        }
      });
      tile.resizeObserver.observe(host);
    }
  } else if (tile.terminal.options.fontSize !== fontSize) {
    tile.terminal.options.fontSize = fontSize;
  }
  tile.terminal.resize(frame.cols, rows);
  tile.terminal.write('\x1bc\x1b[?25l' + lines.join('\n'), () => {
    if (sessionGridState !== gridState) return;
    host.scrollTop = host.scrollHeight;
    const firstMeasure = tile.cellRatio === undefined;
    fitGridTileWidth(tile);
    // The first exact measurement can change the font the probe picked: repaint now rather
    // than on the next poll, so the text does not jump wider seconds later.
    if (firstMeasure && tile.cellRatio !== undefined
        && gridTileFontSize(host, frame.cols, tile.cellRatio) !== tile.fontSize) {
      paintGridTileScreen(gridState, tile, tile.frame, true);
    }
  });
}

async function fetchGridTilePreview(gridState, tile) {
  if (sessionGridState !== gridState || !gridState.tiles.has(tile.pane)) return;
  try {
    if (!window.Terminal) throw new Error('The terminal renderer is unavailable.');
    const query = new URLSearchParams({ pane: tile.pane });
    if (tile.session?.hostname) query.set('hostname', tile.session.hostname);
    const response = await fetch('/api/ui/sessions/preview?' + query, {
      signal: gridState.controller.signal,
      cache: 'no-store',
    });
    const frame = await response.json();
    if (sessionGridState !== gridState || !gridState.tiles.has(tile.pane)) return;
    if (!response.ok) throw new Error(frame.error || 'Terminal preview unavailable.');
    tile.statusEl.textContent = '';
    paintGridTileScreen(gridState, tile, frame);
  } catch (error) {
    if (sessionGridState !== gridState || !gridState.tiles.has(tile.pane) || error.name === 'AbortError') return;
    if (!tile.frame) tile.statusEl.textContent = error.message;
  }
}

async function pollSessionGridPreviews(gridState) {
  if (sessionGridState !== gridState || gridState.polling) return;
  clearTimeout(gridState.timer);
  gridState.polling = true;
  const panes = [...gridState.order];
  let index = 0;
  const concurrency = Math.min(3, panes.length);
  try {
    await Promise.all(Array.from({ length: concurrency }, async () => {
      while (sessionGridState === gridState && index < panes.length) {
        const tile = gridState.tiles.get(panes[index++]);
        if (tile && !tile.pending) await fetchGridTilePreview(gridState, tile);
      }
    }));
  } finally {
    gridState.polling = false;
    if (sessionGridState === gridState) {
      gridState.timer = setTimeout(() => pollSessionGridPreviews(gridState), 3000);
    }
  }
}

function updateGridTileHeader(tile, session) {
  const pendingLabel = session.pending ? (session.action === 'resume' ? 'Reopening…' : 'Starting…') : '';
  const statusKind = pendingLabel ? 'pending' : sessionActivityState(session);
  const statusLabel = pendingLabel || SESSION_ACTIVITY_LABELS[statusKind] || '';
  const name = session.name || 'Untitled';
  const project = sessionProjectName(session);
  const heading = `${renderSessionTitle(name, renderSessionStatusIcon(statusKind, statusLabel))}<span class="session-identity">${renderSessionIdentity(session, project)}</span>`
    + (pendingLabel ? '' : renderGridTileOverflow(session, statusKind));
  if (tile.headMarkup !== heading) {
    tile.headEl.innerHTML = heading;
    tile.headMarkup = heading;
  }
  tile.el.className = `card rule-card session-grid-tile${pendingLabel ? ' session-grid-tile--pending' : ''}${projectEdgeClass(project)}`;
  tile.el.setAttribute('aria-busy', String(Boolean(pendingLabel)));
  tile.openBtn.hidden = Boolean(pendingLabel);
  if (pendingLabel) {
    tile.statusEl.textContent = pendingLabel;
    return;
  }
  tile.openBtn.setAttribute('aria-label', `Open ${name}`);
  tile.openBtn.dataset.tmuxPane = session.tmux_pane;
  tile.openBtn.dataset.runtime = session.runtime;
  tile.openBtn.dataset.project = project;
  tile.openBtn.dataset.sessionId = session.session_id || '';
}

// The tile header's ⋮ menu: the same actions as the session's card in the list view.
function renderGridTileOverflow(s, statusKind) {
  if (!s.session_id) return '';
  const closeRequested = Boolean(closingSessionFor(s));
  const busy = sessionBusy(s.runtime, s.session_id);
  const disabledAttr = busy ? ' disabled' : '';
  const overflowKey = `grid/${s.runtime}/${s.session_id}`;
  const menuOpen = openSessionOverflowKey === overflowKey;
  const data = `data-session-id="${esc(s.session_id)}" data-runtime="${esc(s.runtime)}"`;
  const closeItem = statusKind !== 'working' || closeRequested
    ? `<button type="button" role="menuitem" ${data} data-pane="${esc(s.tmux_pane)}"
        onclick="closeSessionOverflow(); launchSession({action: 'close', runtime: this.dataset.runtime, session_id: this.dataset.sessionId, pane: this.dataset.pane})"
        ${disabledAttr}>${closeRequested ? 'Closing…' : 'Close'}</button>`
    : '';
  return `<div class="session-overflow">
    <button type="button" class="ghost icon-btn session-overflow-toggle"
      data-overflow-key="${esc(overflowKey)}" aria-haspopup="menu" aria-expanded="${menuOpen}"
      aria-label="More session actions" title="More actions"
      onclick="toggleSessionOverflow(this, event)">${ICON_MORE}</button>
    <div class="session-overflow-menu" role="menu"${menuOpen ? '' : ' hidden'}>
      <button type="button" role="menuitem" ${data} data-fork-mode="fork"
        onclick="continueOrForkSession(this, event)"${disabledAttr}>Fork in…</button>
      ${closeItem}
    </div>
  </div>`;
}

// Sessions still starting or reopening get a greyed tile shaped like the terminal panel
// they will become (header plus an empty terminal with its status); once the agent reports the session, that tile turns into its preview in place.
function gridTileKey(session) {
  return session.pending ? `pending:${session.id}` : session.tmux_pane;
}

function renderSessionsGrid(gridEl) {
  const body = gridEl.querySelector('.session-grid-body');
  const liveSessions = getActiveLiveSessions();
  const startingSessions = pendingSessions.filter(p => matchesSessionProjectFilter(p)
    && !liveSessions.some(s => matchesPendingSession(s, p)));
  if (!sessionGridState) {
    sessionGridState = { controller: new AbortController(), timer: null, tiles: new Map(), order: [], polling: false };
    body.replaceChildren();
  }
  const gridState = sessionGridState;
  const byKey = new Map([...startingSessions, ...liveSessions].map(s => [gridTileKey(s), s]));
  let added = false;
  // A session that just came up takes over the tile that stood in for its launch.
  for (const s of liveSessions) {
    if (gridState.tiles.has(s.tmux_pane)) continue;
    const handoff = [...gridState.tiles.entries()]
      .find(([key, tile]) => tile.pending && !byKey.has(key) && matchesPendingSession(s, tile.session));
    if (!handoff) continue;
    const [oldKey, tile] = handoff;
    gridState.tiles.delete(oldKey);
    gridState.tiles.set(s.tmux_pane, tile);
    gridState.order = gridState.order.map(key => key === oldKey ? s.tmux_pane : key);
    tile.pane = s.tmux_pane;
    tile.pending = false;
    tile.statusEl.textContent = 'Loading preview…';
    added = true;
  }
  // Put new tiles first, like the session list; existing ones keep their relative order while watching.
  const nextOrder = [
    ...[...byKey.keys()].filter(key => !gridState.order.includes(key)),
    ...gridState.order.filter(key => byKey.has(key)),
  ];
  for (const [key, tile] of [...gridState.tiles.entries()]) {
    if (!byKey.has(key)) {
      tile.resizeObserver?.disconnect();
      tile.terminal?.dispose();
      tile.el.remove();
      gridState.tiles.delete(key);
    }
  }
  gridState.order = nextOrder;
  const emptyEl = body.querySelector('.session-grid-empty');
  if (!nextOrder.length) {
    body.dataset.count = '0';
    const msg = !sessionReport ? 'Loading sessions…'
      : sessionReport.error ? 'Session list unavailable.'
      : renderNoActiveSessions();
    if (emptyEl?.emptyMarkup !== msg) {
      body.innerHTML = `<div class="empty session-grid-empty">${msg}</div>`;
      body.firstElementChild.emptyMarkup = msg;
    }
    return;
  }
  emptyEl?.remove();
  body.dataset.count = String(nextOrder.length);
  for (const [index, key] of nextOrder.entries()) {
    const session = byKey.get(key);
    let tile = gridState.tiles.get(key);
    if (!tile) {
      added ||= !session.pending;
      const article = document.createElement('article');
      article.className = 'card rule-card session-grid-tile';
      article.innerHTML = `<button type="button" class="session-open" onclick="selectGridSession(this)"></button>
        <div class="session-grid-tile-head"></div>
        <div class="session-grid-tile-body">
          <p class="session-grid-status" role="status">Loading preview…</p>
          <div class="session-grid-preview" aria-hidden="true"></div>
        </div>`;
      tile = {
        pane: session.pending ? null : key,
        pending: Boolean(session.pending),
        session,
        el: article,
        openBtn: article.querySelector('.session-open'),
        headEl: article.querySelector('.session-grid-tile-head'),
        statusEl: article.querySelector('.session-grid-status'),
        previewEl: article.querySelector('.session-grid-preview'),
        terminal: undefined,
        frame: undefined,
        resizeObserver: undefined,
        fontSize: undefined,
        cellRatio: undefined,
        visibleRows: undefined,
        headMarkup: '',
      };
      gridState.tiles.set(key, tile);
      body.insertBefore(article, body.children[index] || null);
    }
    tile.session = session;
    updateGridTileHeader(tile, session);
  }
  if (added && !gridState.polling) {
    pollSessionGridPreviews(gridState);
  }
}
