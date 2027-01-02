// An interactive terminal in place of the preview, attached to the session's own tmux window.
// It uses the connection of the VM tab's terminal, so it works only for sessions in the VM.
function canOpenSessionLive(selection) {
  return Boolean(selection.pane && !selection.closed && selection.hostname?.startsWith('vm:'));
}

function openSessionLive() {
  const selection = selectedSession;
  if (!selection || selection.live || !canOpenSessionLive(selection) || !window.Terminal) return;
  if (selection.copyMode) toggleSessionCopyMode();
  document.getElementById('session-action-status').textContent = '';
  const host = document.getElementById('session-live');
  const terminal = createTerminal({
    cursorBlink: true, fontSize: 13, fontFamily: SESSION_PREVIEW_FONT, scrollback: 0,
    theme: { background: '#0d1117', foreground: '#e6edf3' },
    linkHandler: { activate: openSessionPreviewLink, allowNonHttpProtocols: true },
  });
  if (window.WebLinksAddon) {
    terminal.loadAddon(new window.WebLinksAddon.WebLinksAddon(openSessionPreviewLink));
  }
  const live = selection.live = { terminal };
  render();  // the terminal can be measured only once its host is shown
  terminal.open(host);
  fitSessionLive(terminal, host);
  live.ws = connectVmTerminal(terminal, {
    name: selection.hostname.slice('vm:'.length), mode: 'session', pane: selection.pane,
  });
  live.ws.onclose = () => {
    if (selection.live !== live) return;
    closeSessionLive();
    document.getElementById('session-action-status').textContent = 'The terminal was disconnected.';
  };
  live.resizeObserver = new ResizeObserver(() => fitSessionLive(terminal, host));
  live.resizeObserver.observe(host);
}

// The limits are those of the server.
function fitSessionLive(terminal, host) {
  const screen = host.querySelector('.xterm-screen')?.getBoundingClientRect();
  if (!screen?.width || !screen.height) return;
  const style = getComputedStyle(host);
  const width = host.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  const height = host.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
  const cols = Math.floor(width / (screen.width / terminal.cols));
  const rows = Math.floor(height / (screen.height / terminal.rows));
  terminal.resize(Math.max(20, Math.min(300, cols)), Math.max(5, Math.min(120, rows)));
}

function stopSessionLive(selection) {
  const live = selection.live;
  if (!live) return;
  selection.live = undefined;
  live.resizeObserver?.disconnect();
  live.ws?.close();
  live.terminal.dispose();
}

// Back to the preview, which refreshes by itself.
function closeSessionLive() {
  if (!selectedSession?.live) return;
  stopSessionLive(selectedSession);
  document.getElementById('session-live').replaceChildren();
  render();
}
