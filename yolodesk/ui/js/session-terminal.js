function openSessionPane(session, navigate = true, options = {}) {
  const pane = session.tmux_pane || null;
  const { name, runtime, session_id: sessionId } = session;
  const hostname = session.hostname || null;
  const project = session.project ?? sessionProjectName(session);
  const returnToGrid = Boolean(options.returnToGrid);
  const pending = Boolean(session.pending && !pane);
  if (navigate) setSessionPath(session);
  if (selectedSession?.pane === pane && selectedSession.hostname === hostname
      && selectedSession.runtime === runtime && selectedSession.sessionId === sessionId
      && Boolean(selectedSession.pending) === pending) return;
  sessionPreviewRevision++;
  sessionGridOpen = false;
  closeSessionOverflow();
  stopSessionsGrid();
  clearSessionSelection();
  const selection = selectedSession = {
    pane,
    hostname,
    label: name || 'Untitled',
    runtime,
    project,
    metadata: session.metadata || {},
    sessionId,
    returnToGrid,
    pending,
    pendingId: pending ? (session.id || null) : null,
    controller: new AbortController(),
    pendingKeys: [],
    openedAt: Date.now(),
  };
  render();
  if (!pending) refreshSessionPreview(selection);
}

// A session opened while still reopening attaches to its tmux pane in place once the launch confirms.
function activatePendingSessionSelection(selection, pane, hostname = null) {
  if (!selection || selectedSession !== selection || !selection.pending || !pane) return;
  selection.pane = pane;
  selection.hostname ||= hostname || null;
  selection.pending = false;
  selection.pendingId = null;
  selection.openedAt = Date.now();
  render();
  const statusEl = document.getElementById('session-preview-status');
  if (statusEl && !selection.frame) statusEl.textContent = 'Loading terminal preview…';
  refreshSessionPreview(selection);
}

async function refreshSessionPreview(selection) {
  if (selectedSession !== selection) return;
  const status = document.getElementById('session-preview-status');
  const revision = selection.inputRevision;
  try {
    if (selection.sending || selection.live) return;
    if (!window.Terminal) throw new Error('The terminal renderer is unavailable.');
    const query = new URLSearchParams({ pane: selection.pane });
    if (selection.hostname) query.set('hostname', selection.hostname);
    const response = await fetch('/api/ui/sessions/preview?' + query, {
      signal: selection.controller.signal,
      cache: 'no-store',
    });
    const frame = await response.json();
    if (selectedSession !== selection || revision !== selection.inputRevision || selection.live) return;
    // Gone from the server and from the agent's fresh report: the session ended outside the UI.
    // A 404 alone can be brief (a restart in between), so the report has to agree.
    if (response.status === 404 && !selectionPaneLive(selection)
        && Date.now() - (selection.openedAt || 0) > SESSION_CLOSED_GRACE) {
      markSessionClosed(selection);
      return;
    }
    if (!response.ok) throw new Error(frame.error || 'Terminal preview unavailable.');
    renderSessionFrame(selection, frame);
    status.textContent = '';
  } catch (error) {
    if (selectedSession !== selection || revision !== selection.inputRevision) return;
    status.textContent = error.message;
  } finally {
    if (selectedSession === selection && !selection.closed) {
      selection.previewTimer = setTimeout(() => refreshSessionPreview(selection), selection.live ? 500 : 3000);
    }
  }
}

function compactSessionRows(frame, visibleRows) {
  const lines = frame.screen.replace(/\n$/, '').split('\n').slice(-frame.rows);
  const minimumGap = 4;
  const resetCodes = /\x1b\[(?:0|39|49|39;49)?m/g;
  let start = 0;
  let length = 0;
  let longestStart = 0;
  let longestLength = 0;
  for (let i = 0; i < lines.length; i++) {
    // Default-color reset codes can accompany blank rows. Other styles
    // may draw visible backgrounds even when there are no characters.
    if (lines[i].replace(resetCodes, '').trim() === '') {
      if (!length) start = i;
      length++;
      if (length >= longestLength) {
        longestStart = start;
        longestLength = length;
      }
    } else {
      length = 0;
    }
  }
  const gap = visibleRows == null ? 3 : Math.max(1, visibleRows - (lines.length - longestLength));
  if (longestLength >= minimumGap && longestLength > gap) {
    const lastBlank = longestStart + gap - 1;
    const removed = lines.splice(lastBlank, longestLength - gap);
    // Retain formatting resets so the following content keeps its colors.
    lines[lastBlank] = removed.flatMap(line => line.match(resetCodes) || []).join('') + lines[lastBlank];
  }
  return lines;
}

function observeSessionViewport(selection, host) {
  selection.resizeObserver = new ResizeObserver(() => {
    if (selectedSession !== selection) return;
    const screen = host.querySelector('.xterm-screen');
    const rowHeight = screen.getBoundingClientRect().height / selection.terminal.rows;
    if (!(rowHeight > 0)) return;
    const style = getComputedStyle(host);
    const clientHeight = host.clientHeight;
    const followBottom = host.scrollHeight - (selection.previewHeight ?? clientHeight) - host.scrollTop <= 2;
    selection.previewHeight = clientHeight;
    const height = clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
    const rows = Math.max(1, Math.floor(height / rowHeight));
    if (rows === selection.visibleRows) return;
    selection.visibleRows = rows;
    requestSessionPaint(selection, followBottom);
  });
  selection.resizeObserver.observe(host);
}

// Copy mode hides the terminal behind a frozen text snapshot; hold paints until it ends.
function requestSessionPaint(selection, scrollToBottom) {
  if (selection.terminal && selection.copyMode) {
    selection.paintPending = true;
    selection.pendingScrollToBottom ||= scrollToBottom;
    return;
  }
  selection.paintPending = false;
  selection.pendingScrollToBottom = false;
  paintSessionScreen(selection, selection.frame, scrollToBottom);
}

// xterm's default stack starts with Courier aliases that resolve to uneven fonts on some systems.
const SESSION_PREVIEW_FONT = 'ui-monospace, SFMono-Regular, Menlo, Consolas, "DejaVu Sans Mono", "Liberation Mono", monospace';

// xterm's rows are positioned spans that native selection copies poorly, and every
// refresh redraws them; copy mode swaps in a read-only textarea holding the screen's text.
function toggleSessionCopyMode() {
  const selection = selectedSession;
  if (!selection?.terminal) return;
  const host = document.getElementById('session-preview');
  selection.copyMode = !selection.copyMode;
  // Input sent now would only show up after Done, so the prompt and its keys wait too.
  const input = document.getElementById('session-input');
  input.disabled = selection.copyMode || !selection.frame?.target;
  if (selection.copyMode) {
    const buffer = selection.terminal.buffer.active;
    const lines = [];
    for (let i = 0; i < buffer.length; i++) lines.push(buffer.getLine(i)?.translateToString(true) ?? '');
    while (lines.length && !lines[lines.length - 1]) lines.pop();
    const trimmed = buffer.length - lines.length;
    const field = document.createElement('textarea');
    field.id = 'session-copy';
    field.className = 'session-copy';
    field.readOnly = true;
    field.wrap = 'off';
    field.spellcheck = false;
    field.setAttribute('aria-label', 'Terminal text');
    field.value = lines.join('\n');
    // Match xterm's cells, so the text keeps its size and wrapping.
    const screen = host.querySelector('.xterm-screen')?.getBoundingClientRect();
    const { scrollTop, scrollLeft } = host;
    host.hidden = true;
    host.after(field);
    render();
    if (screen?.width && screen.height) {
      const context = document.createElement('canvas').getContext('2d');
      context.font = `100px ${SESSION_PREVIEW_FONT}`;
      const advance = context.measureText('W').width / 100;
      const fontSize = screen.width / selection.terminal.cols / advance;
      const lineHeight = screen.height / selection.terminal.rows;
      field.style.fontSize = fontSize + 'px';
      field.style.lineHeight = lineHeight + 'px';
      // Chrome on Android enlarges the textarea's text by the system font size even with
      // text-size-adjust: none, but leaves xterm's rows alone; measure and undo it.
      // The computed style shows the enlarged sizes; failing that, the content's height does.
      const style = getComputedStyle(field);
      let fontScale = parseFloat(style.fontSize) / fontSize;
      let lineScale = parseFloat(style.lineHeight) / lineHeight;
      const padding = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
      const contentHeight = field.scrollHeight - padding;
      const off = scale => !(scale > 0.99 && scale < 1.01);
      if (!off(fontScale) && !off(lineScale) && contentHeight > field.clientHeight - padding) {
        fontScale = lineScale = contentHeight / (lines.length * lineHeight);
      }
      if (off(fontScale) && fontScale > 0) field.style.fontSize = (fontSize / fontScale) + 'px';
      if (off(lineScale) && lineScale > 0) field.style.lineHeight = (lineHeight / lineScale) + 'px';
      // Reserve the trimmed trailing blank rows as bottom padding so scrollHeight matches xterm
      // and scrollTop is not clamped upward when scrolled to the bottom.
      if (trimmed > 0) {
        field.style.paddingBottom = (parseFloat(style.paddingBottom) + trimmed * lineHeight) + 'px';
      }
    }
    field.scrollTop = scrollTop;
    field.scrollLeft = scrollLeft;
  } else {
    const copy = document.getElementById('session-copy');
    const scrollTop = copy?.scrollTop;
    const scrollLeft = copy?.scrollLeft;
    copy?.remove();
    host.hidden = false;
    render();
    if (scrollTop != null) host.scrollTop = scrollTop;
    if (scrollLeft != null) host.scrollLeft = scrollLeft;
    if (selection.paintPending) requestSessionPaint(selection, selection.pendingScrollToBottom);
  }
}

function selectAllSessionCopy() {
  const field = document.getElementById('session-copy');
  if (!field) return;
  field.focus({ preventScroll: true });
  field.setSelectionRange(0, field.value.length);
}

// Copies the selection, or the whole snapshot when nothing is selected. A textarea
// keeps its selection range after the tap moves focus to the button.
async function copySessionCopy(btn) {
  const field = document.getElementById('session-copy');
  if (!field) return;
  const { selectionStart: start, selectionEnd: end, value } = field;
  await writeClipboard(start !== end ? value.slice(start, end) : value);
  showButtonDone(btn, 'Copied');
}

function renderSessionFrame(selection, frame, scrollToBottom = false) {
  const host = document.getElementById('session-preview');
  const previous = selection.frame;
  selection.frame = frame;
  if (frame.attachments) {
    selection.attachments = frame.attachments;
    updateAttachmentsButton();
  }
  const field = document.getElementById('session-input');
  field.disabled = !frame.target || Boolean(selection.copyMode);
  if (!selection.paintPending && previous?.screen === frame.screen
      && previous.cols === frame.cols && previous.rows === frame.rows) {
    if (scrollToBottom) host.scrollTop = host.scrollHeight;
    return;
  }
  requestSessionPaint(selection, scrollToBottom || !previous);
}

function openSessionPreviewLink(event, uri) {
  let url;
  try {
    url = new URL(uri);
  } catch {
    return;
  }
  // Some agents link the paths of local files.
  const attachment = url.protocol === 'file:' && sessionAttachments().find(
    file => url.pathname.endsWith('/attachments/' + encodeURIComponent(file.name)));
  if (!attachment && url.protocol !== 'https:' && url.protocol !== 'http:') return;
  event.preventDefault();
  event.stopPropagation();
  if (attachment) openAttachment(attachment.name);
  else if (IN_APP) window.location.assign(url.href);
  else window.open(url.href, '_blank', 'noopener,noreferrer');
}

function paintSessionScreen(selection, frame, scrollToBottom = false) {
  const host = document.getElementById('session-preview');
  const lines = compactSessionRows(frame, selection.visibleRows);
  const rows = lines.length;
  const oldCols = selection.terminal?.cols;
  if (!selection.terminal) {
    selection.terminal = createTerminal({
      cols: frame.cols, rows, theme: { background: '#0d1117', foreground: '#e6edf3' },
      disableStdin: true, convertEol: true, scrollback: 0, cursorInactiveStyle: 'none',
      fontFamily: SESSION_PREVIEW_FONT,
      linkHandler: { activate: openSessionPreviewLink, allowNonHttpProtocols: true },
    });
    if (window.WebLinksAddon) {
      selection.terminal.loadAddon(new window.WebLinksAddon.WebLinksAddon(openSessionPreviewLink));
    }
    selection.terminal.registerLinkProvider({
      provideLinks: (y, callback) => callback(attachmentLinks(selection.terminal, y)),
    });
    // Without scrollback xterm turns wheel events into arrow keys and cancels
    // them, so the surrounding preview could only scroll from its padding.
    selection.terminal.attachCustomWheelEventHandler(() => false);
    selection.terminal.open(host);
    selection.terminal.textarea.tabIndex = -1;
    // xterm keeps its input textarea transparent over the cursor cell and focuses it on
    // mousedown; on a phone that opens the keyboard and moves the selection into it.
    // Touch selection goes through copy mode, so the textarea is unused.
    if (window.matchMedia('(pointer: coarse)').matches) {
      selection.terminal.textarea.inert = true;
      selection.terminal.textarea.style.pointerEvents = 'none';
    }
    // xterm's touch handlers cancel touchmove and its selection is mouse-only;
    // keep touches native so the preview scrolls.
    for (const type of ['touchstart', 'touchmove']) {
      host.addEventListener(type, event => event.stopPropagation(), { capture: true, passive: true });
    }
    // A long press fires contextmenu; xterm's right-click handler would then focus and
    // select its hidden textarea (moved under the finger with z-index 1000).
    host.addEventListener('contextmenu', event => {
      if (event.pointerType === 'touch' || event.sourceCapabilities?.firesTouchEvents) event.stopPropagation();
    }, { capture: true });
    observeSessionViewport(selection, host);
  }
  const terminal = selection.terminal;
  const followBottom = scrollToBottom || host.scrollHeight - host.clientHeight - host.scrollTop <= 2;
  terminal.resize(frame.cols, rows);
  terminal.write('\x1bc\x1b[?25l' + lines.join('\n'), () => {
    if (selectedSession !== selection) return;
    const screen = host.querySelector('.xterm-screen');
    if (screen && oldCols !== frame.cols) {
      const gridWidth = screen.getBoundingClientRect().width * 100 / frame.cols;
      const scrollbarWidth = host.offsetWidth - host.clientWidth;
      host.closest('#session-terminal').style.setProperty(
        '--preview-grid-width', Math.ceil(gridWidth + scrollbarWidth) + 'px',
      );
    }
    if (followBottom) host.scrollTop = host.scrollHeight;
  });
}

function submitSessionInput(event) {
  event.preventDefault();
  const field = document.getElementById('session-input');
  if (field.readOnly) return;
  const text = sessionInputMessage(field);
  if (text === null) return;
  if (selectedSession?.closed) {
    reopenClosedSession(text);
    return;
  }
  sendSessionInput({ text });
}

// The message with its files, or null when they make it too long.
function sessionInputMessage(field) {
  const text = composeMessage(field.value, field.messageFiles || []);
  if (text.length <= field.maxLength) return text;
  document.getElementById('session-preview-status').textContent =
    `The message and its attachments are longer than ${field.maxLength} characters.`;
  return null;
}

// A pane opened this recently may be missing from reports scanned before it started.
const SESSION_CLOSED_GRACE = 15000;

// The selected session's pane is live while a fresh agent report lists it.
function selectionPaneLive(selection) {
  return Boolean(sessionReport?.reported_at && Date.now() - sessionReport.reported_at * 1000 < 120000
    && sessionReport.sessions?.some(s => s.runtime === selection.runtime && s.tmux_pane === selection.pane));
}

// The open session ended outside the UI (exited, its tmux or VM restarted): keep its last
// screen, stop polling the dead pane, and let the prompt reopen it.
function markSessionClosed(selection) {
  if (!selection || selection.closed || selection.pending || !selection.pane) return;
  selection.closed = true;
  selection.reopening = false;
  clearTimeout(selection.previewTimer);
  selection.pendingKeys.length = 0;
  const status = document.getElementById('session-preview-status');
  if (selectedSession === selection && status) status.textContent = '';
  if (selectedSession === selection) render();
}

async function reopenClosedSession(text) {
  const selection = selectedSession;
  if (!selection?.closed || selection.reopening || !selection.sessionId) return;
  selection.reopening = true;
  const status = document.getElementById('session-preview-status');
  if (status) status.textContent = '';
  render();
  const prompt = text.trim() ? text : '';
  selection.submittingText = Boolean(prompt);
  await launchSession(
    { action: 'resume', runtime: selection.runtime, session_id: selection.sessionId, ...(prompt ? { prompt } : {}) },
    { selection },
  );
  selection.submittingText = false;
}

// The reopened session attaches to this view in place, keeping its last screen until the new one paints.
function reattachClosedSelection(selection, pane, hostname, prompted) {
  if (selectedSession !== selection) return;
  selection.pane = pane;
  selection.hostname = hostname || selection.hostname || null;
  selection.closed = false;
  selection.reopening = false;
  selection.openedAt = Date.now();
  selection.frame = undefined;
  const field = document.getElementById('session-input');
  if (field) fillMessage(field, null);
  if (prompted) markSessionPrompted(selection.runtime, pane, selection.sessionId || '');
  render();
  refreshSessionPreview(selection);
}

// A new width, as after rotating a phone, wraps the text differently.
const promptResizeObserver = new ResizeObserver(entries => requestAnimationFrame(() => {
  for (const { target } of entries) if (target.isConnected) resizeSessionInput(target);
}));

// Fits the height to the text. The stylesheet's right padding keeps every line clear of the buttons in
// the bottom right corner; longer text takes the full width instead, with room for them only at the end.
function resizeSessionInput(field) {
  // Back to the stylesheet's padding, which also fits an empty field: its placeholder has other buttons.
  field.style.paddingRight = field.style.paddingBottom = '';
  if (!field.value) {
    field.style.height = '';
    return;
  }
  // A hidden field has no width to wrap at; the observer calls again once it is shown.
  // The old height stays until the new one is known: without it the frame would lose its scroll position.
  if (!field.offsetWidth) return;
  const style = getComputedStyle(field);
  const px = name => parseFloat(style[name]);
  const fullWidth = field.offsetWidth - 2 * px('paddingLeft');
  const buttonsWidth = px('paddingRight') - px('paddingLeft');

  // A textarea does not tell where its last line ends, so a copy of the text is measured.
  const copy = document.createElement('div');
  copy.style.cssText = 'position: absolute; visibility: hidden; white-space: pre-wrap; overflow-wrap: break-word;';
  for (const name of ['font', 'lineHeight', 'letterSpacing', 'tabSize']) copy.style[name] = style[name];
  const end = document.createElement('span');
  end.style.display = 'inline-block';
  copy.append(field.value, end);
  const textHeight = (width, endWidth) => {
    copy.style.width = width + 'px';
    end.style.width = endWidth + 'px';
    return copy.getBoundingClientRect().height;
  };
  document.body.append(copy);
  const narrow = textHeight(fullWidth - buttonsWidth, 0);
  const wide = textHeight(fullWidth, 0);
  const buttonsFit = textHeight(fullWidth, buttonsWidth) === wide;
  copy.remove();

  let height = narrow + px('paddingTop') + px('paddingBottom');
  if (narrow > 1.5 * px('lineHeight')) {
    // The buttons are taller than a line: 12px keeps them off the line above, 32px puts them below the text.
    const paddingBottom = buttonsFit ? 12 : 32;
    height = wide + px('paddingTop') + paddingBottom;
    field.style.paddingRight = style.paddingLeft;
    field.style.paddingBottom = paddingBottom + 'px';
  }
  field.style.height = height + 'px';
  // The browser scrolls only as far as the cursor; at the end of the text, show the buttons too.
  if (field.selectionEnd === field.value.length) {
    const frame = field.closest('.prompt-scroll');
    frame.scrollTop = frame.scrollHeight;
  }
}
