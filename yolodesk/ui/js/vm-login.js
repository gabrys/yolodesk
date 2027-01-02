function closeVmTerminal() {
  if (vmTermWs) {
    try { vmTermWs.close(); } catch (e) {}
    vmTermWs = null;
  }
  if (vmTerm) {
    try { vmTerm.dispose(); } catch (e) {}
    vmTerm = null;
  }
  vmTermMode = null;
  if (vmPane === 'terminal') vmPane = null;
  const host = document.getElementById('vm-term-host');
  if (host) {
    host.hidden = true;
    host.replaceChildren();
  }
  updateActiveVmUi();
}

// Connects an xterm.js terminal to a PTY in the VM; `params` go to /api/ui/vm/terminal.
function connectVmTerminal(term, params) {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const qs = new URLSearchParams({ ...params, cols: String(term.cols), rows: String(term.rows) });
  const ws = new WebSocket(`${proto}//${location.host}/api/ui/vm/terminal?${qs}`);
  const send = message => {
    if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message));
  };
  const sendSize = () => send({ type: 'resize', cols: term.cols, rows: term.rows });
  ws.onopen = () => {
    sendSize();
    term.focus();
  };
  ws.onmessage = event => {
    if (typeof event.data === 'string') term.write(event.data);
  };
  term.onData(data => send({ type: 'input', data }));
  term.onResize(sendSize);
  return ws;
}

function openVmTerminal(mode = 'shell') {
  if (!vmStatus || vmStatus.state !== 'ready') return;
  closeVmTerminal();
  const host = document.getElementById('vm-term-host');
  if (!host || !window.Terminal) return;
  vmPane = 'terminal';
  host.hidden = false;
  host.replaceChildren();
  const cols = Math.max(40, Math.min(140, Math.floor((host.clientWidth - 16) / 7.8) || 80));
  const rows = 24;
  const term = createTerminal({
    cols,
    rows,
    cursorBlink: true,
    convertEol: false,
    fontSize: 13,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
    theme: { background: '#0d1117', foreground: '#e6edf3' },
  });
  if (window.WebLinksAddon?.WebLinksAddon) {
    term.loadAddon(new window.WebLinksAddon.WebLinksAddon());
  }
  term.open(host);
  vmTerm = term;
  vmTermMode = mode;
  const ws = vmTermWs = connectVmTerminal(term, { name: 'default', mode });
  updateActiveVmUi();
  ws.onclose = () => {
    if (vmTerm === term) {
      term.write('\r\n\x1b[90m[Disconnected]\x1b[0m\r\n');
      vmTermWs = null;
      if (activeTab === 'vm') updateVmView();
    }
  };
}

async function fetchVmLoginStatus() {
  try {
    const res = await fetch('/api/ui/vm/login/status?name=default', { cache: 'no-store' });
    if (res.ok) {
      const prevState = vmLogin?.state;
      vmLogin = await res.json();
      if (prevState !== 'success' && vmLogin.state === 'success') {
        fetchVmAuth();
        fetchVmStatus();
      }
    }
  } catch (e) { /* ignore */ }
  if (activeTab === 'vm' || activeTab === 'setup') updateVmLoginBox();
  if (activeTab === 'setup') updateVmOnboarding();
}

async function startVmLogin(provider) {
  try {
    const res = await fetch('/api/ui/vm/login/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', provider }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmAuthMessage = data.error || 'Could not start login.';
      vmAuthMessageError = true;
      updateVmAuthCard();
      updateVmOnboarding();
      return;
    }
    vmLogin = data;
    updateVmLoginBox();
    updateVmOnboarding();
  } catch (e) {
    vmAuthMessage = String(e);
    vmAuthMessageError = true;
    updateVmAuthCard();
    updateVmOnboarding();
  }
}

async function submitVmLogin(overrideValue = null) {
  const input = document.getElementById('vm-login-input');
  const value = overrideValue !== null ? overrideValue : String(input?.value || '');
  try {
    const res = await fetch('/api/ui/vm/login/submit', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', value }),
    });
    const data = await res.json();
    if (res.ok) {
      vmLogin = data;
      if (overrideValue === null && input) input.value = '';
      updateVmLoginBox();
      updateVmOnboarding();
      setTimeout(fetchVmAuth, 1500);
    }
  } catch (e) { /* ignore */ }
}

async function cancelVmLogin() {
  try {
    const res = await fetch('/api/ui/vm/login/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default' }),
    });
    if (res.ok) {
      vmLogin = await res.json();
      updateVmLoginBox();
      updateVmOnboarding();
    }
  } catch (e) { /* ignore */ }
}

async function copyVmText(text, btn) {
  await writeClipboard(text);
  showButtonDone(btn, 'Copied');
}

// Puts the login box under the account being signed in, or in its default place when that account
// is not listed. Moves it only when needed: moving takes the focus away from the code input.
function placeVmLoginBox() {
  const box = document.getElementById('vm-login-box');
  const card = document.getElementById('vm-auth-card');
  if (!box || !card) return;
  const item = card.hidden ? null
    : [...card.querySelectorAll('.vm-auth-item')].find(el => el.dataset.id === vmLogin?.provider);
  const setup = activeTab === 'setup';
  const parent = item || (setup ? card.parentElement : card);
  if (box.parentElement !== parent) {
    if (!item && setup) card.after(box);
    else parent.append(box);
  }
  box.classList.toggle('inline', Boolean(item));
  box.classList.toggle('card', setup && !item);
}

function updateVmLoginBox() {
  const box = document.getElementById('vm-login-box');
  if (!box) return;
  const l = vmLogin;
  const setupGithubComplete = activeTab === 'setup' && l?.provider === 'gh'
    && (vmStatus?.github_auth_saved || vmAuth?.gh?.authenticated);
  // After a successful login the account list shows the result; the code and link are used up.
  if (!l || l.state === 'idle' || l.state === 'success' || setupGithubComplete) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  placeVmLoginBox();
  const headEl = document.getElementById('vm-login-head');
  const actionsEl = document.getElementById('vm-login-actions');
  const inputRow = document.getElementById('vm-login-input-row');
  const logsEl = document.getElementById('vm-login-logs');
  const stateCls = l.state === 'success' ? 'vm-state-ready'
    : (l.state === 'failed' ? 'vm-state-error'
    : (l.active ? 'vm-state-booting' : ''));
  if (headEl) {
    headEl.innerHTML = `
      <div>
        <strong>Login: ${esc(l.provider || '')}</strong>
        <span class="pill ${esc(stateCls)}">${esc(l.state)}</span>
        ${l.error ? `<span class="vm-msg err" style="margin-left:8px">${esc(l.error)}</span>` : ''}
      </div>
      ${l.active ? '<button type="button" class="deny" onclick="cancelVmLogin()">Cancel</button>' : ''}`;
  }
  if (actionsEl) {
    const parts = [];
    if (l.active && l.code) {
      parts.push(`<span class="vm-login-code">${esc(l.code)}</span>`);
      parts.push(`<button type="button" class="ghost" onclick="copyVmText(${esc(JSON.stringify(l.code))}, this)">Copy code</button>`);
    }
    if (l.active && l.url) {
      parts.push(`<a class="vm-login-link" href="${esc(l.url)}" target="_blank" rel="noopener">Open Login Page ↗</a>`);
      parts.push(`<button type="button" class="ghost" onclick="copyVmText(${esc(JSON.stringify(l.url))}, this)">Copy URL</button>`);
    } else if (l.active) {
      parts.push('<span class="meta">Waiting for login URL from CLI…</span>');
    }
    // Polling must not replace a button that shows "Copied".
    const markup = parts.join('');
    if (actionsEl.renderedMarkup !== markup) {
      actionsEl.innerHTML = markup;
      actionsEl.renderedMarkup = markup;
    }
  }
  if (inputRow) {
    const needsCodeInput = l.provider === 'agy' || l.provider === 'claude';
    inputRow.hidden = !l.active || !needsCodeInput;
    const sendEnterBtn = document.getElementById('vm-login-send-enter');
    if (sendEnterBtn) sendEnterBtn.hidden = !l.active || !needsCodeInput;
  }
  if (logsEl) {
    const atBottom = logsEl.scrollHeight - logsEl.scrollTop - logsEl.clientHeight < 24;
    const text = Array.isArray(l.logs) && l.logs.length ? l.logs.join('\n') : 'No login logs yet.';
    if (logsEl.textContent !== text) {
      logsEl.textContent = text;
      if (atBottom) logsEl.scrollTop = logsEl.scrollHeight;
    }
  }
}

const vmUsagePending = auth => Object.values(auth || {}).some(info => info?.usage_pending);
let vmAuthTimer = null;

async function fetchVmAuth() {
  clearTimeout(vmAuthTimer);
  const wasPending = vmUsagePending(vmAuth);
  try {
    const res = await fetch('/api/ui/vm/auth', { cache: 'no-store' });
    if (res.ok) {
      vmAuth = await res.json();
    }
  } catch (e) { /* ignore */ }
  if (activeTab === 'vm' || activeTab === 'setup') {
    updateVmAuthCard();
    // A new login shows as signed in once the AI usage of its agent is measured.
    clearTimeout(vmAuthTimer);
    if (vmUsagePending(vmAuth)) vmAuthTimer = setTimeout(fetchVmAuth, 3000);
  }
  if (wasPending && !vmUsagePending(vmAuth)) fetchUsage();
  updateVmOnboarding();
}
