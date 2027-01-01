async function fetchVmStatus() {
  const prevState = vmStatus?.state;
  try {
    const res = await fetch('/api/ui/vm', { cache: 'no-store' });
    const data = await res.json();
    if (!res.ok) {
      vmStatus = { error: data.error || 'VM status unavailable.' };
    } else {
      vmStatus = data;
      if (prevState !== 'ready' && data.state === 'ready') {
        vmGithubReposLoaded = false;
        fetchVmAuth();
        fetchVmRepos();
        ensureGithubReposLoaded();
      }
    }
  } catch (e) {
    vmStatus = { error: String(e) };
  }
  maybeStartVmOnboarding();
  if (activeTab === 'vm') {
    updateVmView();
    updateVmAuthCard();
    if (vmStatus.state) vmTabEntered = false;
  }
  else if (activeTab === 'setup') updateVmOnboarding();
}

// Shows the saved settings, unless they are being changed.
function updateVmSettings() {
  const root = document.getElementById('vm-settings');
  if (!root || vmSettingsDirty) return;
  const s = vmStatus;
  const inSetup = vmOnboardingState === 'active' && !s.system_disk_exists;
  const signature = JSON.stringify([
    inSetup, s.settings, s.system_disk_exists, s.data_disk_exists, s.host_ram?.total_gb, s.host_cpus,
  ]);
  if (signature === vmSettingsSignature) return;
  vmSettingsSignature = signature;
  if (inSetup) {
    root.innerHTML = '<p class="meta">Choose the size and agents in the first-use setup.</p>';
    return;
  }
  const { ram_gb, install_agents, ...sizes } = s.settings;
  vmSetupRamGb = ram_gb;
  vmSetupSizes = sizes;
  vmSetupRamChosen = true;
  vmSetupAgents = new Set(install_agents);
  vmSettingsInitial = JSON.stringify(vmSetupSettings());
  root.innerHTML = `
    ${vmOptionsHtml(Math.max(vmSetupRamMax(), vmSetupRamGb))}
    <p class="meta">Changes apply when the VM next starts. Disks can only be made bigger. Agents you clear are uninstalled then, but keep their logins and sessions in case you add them back.</p>
    <div class="vm-actions"><button id="vm-settings-save" type="button" class="approve" onclick="saveVmSettings()" disabled>Save settings</button></div>`;
}

async function saveVmSettings() {
  if (vmBusy) return;
  vmBusy = true;
  vmMessage = '';
  vmMessageError = false;
  updateActiveVmUi();
  try {
    const res = await fetch('/api/ui/vm/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ settings: vmSetupSettings() }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmMessage = data.error || 'Could not save the settings.';
      vmMessageError = true;
    } else {
      vmStatus = data;
      vmSettingsDirty = false;
      vmMessage = ['stopped', 'error'].includes(data.state)
        ? 'Settings saved.' : 'Settings saved. Restart the VM to apply them.';
      vmMessageError = false;
    }
  } catch (e) {
    vmMessage = String(e);
    vmMessageError = true;
  } finally {
    vmBusy = false;
    if (activeTab === 'vm') updateVmView();
  }
}

function openVmLogsForOperation() {
  if (vmPane === 'log') return;
  vmPane = 'log';
  vmLogsAuto = true;
}

function toggleVmLogs(forceOpen = null) {
  const open = forceOpen !== null ? Boolean(forceOpen) : vmPane !== 'log';
  vmLogsAuto = false;
  if (open) vmPane = 'log';
  else if (vmPane === 'log') vmPane = null;
  if (vmPane !== 'log') vmLogsExpanded = false;
  if (activeTab === 'vm') updateVmView();
}

function toggleVmPane(pane) {
  if (pane === 'terminal') {
    if (vmPane === 'terminal') {
      vmPane = null;
    } else if (vmTerm) {
      vmPane = 'terminal';
      vmLogsExpanded = false;
    } else {
      vmLogsExpanded = false;
      openVmTerminal('shell');
      return;
    }
    if (activeTab === 'vm') updateVmView();
  } else {
    toggleVmLogs();
  }
}

function toggleVmLogsExpand() {
  vmLogsExpanded = !vmLogsExpanded;
  vmLogsAuto = false;
  if (vmLogsExpanded) vmPane = 'log';
  if (activeTab === 'vm') updateVmView();
}

async function runVmAction(action) {
  if (vmBusy) return;
  if (action === 'reset-system' && !window.confirm('Reset system disk (system.qcow2)?\n\nPersistent /home data (data.qcow2) will be preserved, but ad-hoc OS packages will be cleared.')) {
    return;
  }
  if (action === 'reset-data' && !window.confirm('Reset user data disk (data.qcow2)?\n\nAll files in /home/flynn will be deleted. Saved SSH keys, Git config, and AI/GitHub authorizations in Yolodesk will be backed up and restored on next start.')) {
    return;
  }
  vmBusy = true;
  const isPower = action === 'start' || action === 'stop';
  const clickedAt = Date.now();
  if (isPower) vmPowerPending = action;
  openVmLogsForOperation();
  vmMessage = '';
  vmMessageError = false;
  updateActiveVmUi();
  try {
    const payload = { name: 'default' };
    if (activeTab === 'setup' && vmOnboardingState === 'active'
        && (action === 'build' || (action === 'start' && !vmStatus?.system_disk_exists))) {
      payload.settings = vmSetupSettings();
      if (action === 'build') payload.start_after_build = true;
    }
    const res = await fetch('/api/ui/vm/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      vmMessage = data.error || 'Action failed.';
      vmMessageError = true;
    } else {
      vmStatus = data;
      vmMessage = '';
    }
  } catch (e) {
    vmMessage = String(e);
    vmMessageError = true;
  } finally {
    vmBusy = false;
    if (isPower) {
      if (vmMessageError) {
        vmPowerPending = null;
      } else {
        setTimeout(() => {
          vmPowerPending = null;
          updateActiveVmUi();
        }, Math.max(0, VM_POWER_PENDING_MS - (Date.now() - clickedAt)));
      }
    }
    updateActiveVmUi();
  }
}

let resettingAll = false;

function openResetAll() {
  const dialog = document.getElementById('reset-all-dialog');
  dialog.innerHTML = `
    <h2 id="reset-all-title">Reset all data?</h2>
    <p>This cannot be undone. It deletes:</p>
    <ul>
      <li>the VM with all its files, including <strong>commits that are not pushed</strong></li>
      <li>projects, sessions and VM settings</li>
      <li>saved logins, keys and the Git identity</li>
      <li>your rules, the log and the AI usage history</li>
    </ul>
    <p class="meta">The downloaded VM base image is kept. Access already granted to agents is not revoked at GitHub or the AI providers.</p>
    <p id="reset-all-msg" class="dialog-error" role="alert"></p>
    <div class="vm-actions">
      <button id="reset-all-btn" type="button" class="deny" onclick="resetAll()">Delete everything</button>
      <button type="button" class="ghost" autofocus onclick="document.getElementById('reset-all-dialog').close()">Cancel</button>
    </div>`;
  dialog.showModal();
}

async function resetAll() {
  if (resettingAll) return;
  resettingAll = true;
  document.getElementById('reset-all-btn').disabled = true;
  try {
    const res = await fetch('/api/ui/reset-all', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
    if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
  } catch (e) {
    resettingAll = false;
    document.getElementById('reset-all-msg').textContent = e.message;
    document.getElementById('reset-all-btn').disabled = false;
    return;
  }
  document.getElementById('reset-all-dialog').innerHTML = `
    <h2 id="reset-all-title">Resetting…</h2>
    <p role="status">Yolodesk is deleting its data and restarting. The setup opens when it is done.</p>
    <p class="meta">If you run the server by hand rather than with Docker or systemd, start it again now.</p>`;
  // Until it has restarted, the server answers 503 or not at all.
  for (;;) {
    await new Promise(resolve => setTimeout(resolve, 1000));
    try {
      if ((await fetch('/api/status', { cache: 'no-store' })).ok) break;
    } catch (e) { /* not back yet */ }
  }
  try {
    localStorage.clear();
    sessionStorage.clear();
  } catch (e) { /* storage is off */ }
  location.replace('/setup');
}

async function toggleVmAutostart(enabled) {
  try {
    const res = await fetch('/api/ui/vm/autostart', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', autostart: Boolean(enabled) }),
    });
    const data = await res.json();
    if (res.ok) {
      vmStatus = data;
      updateVmView();
    } else {
      vmMessage = data.error || 'Could not update auto-start.';
      vmMessageError = true;
      updateVmView();
    }
  } catch (e) {
    vmMessage = String(e);
    vmMessageError = true;
    updateVmView();
  }
}

function fmtVmUptime(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${s % 60}s`;
  return `${s}s`;
}

function updateVmView() {
  const statusEl = document.getElementById('vm-status-card');
  const logsEl = document.getElementById('vm-logs');
  const msgEl = document.getElementById('vm-msg');
  if (!statusEl) return;
  const s = vmStatus;
  if (!s) {
    statusEl.innerHTML = '<div class="meta">Loading VM status…</div>';
    return;
  }
  if (!s.state && s.error) {
    statusEl.innerHTML = `<div class="vm-msg err">${esc(s.error)}</div>`;
    return;
  }
  const st = s.state || 'stopped';
  const activeOp = st === 'building' || st === 'booting' || st === 'provisioning' || st === 'stopping' || st === 'error';
  if (activeOp && !vmPrevActiveOp) {
    openVmLogsForOperation();
  } else if (!activeOp && vmLogsAuto && vmTabEntered && !vmBusy && !vmPowerPending) {
    if (vmPane === 'log') vmPane = null;
    vmLogsAuto = false;
  }
  vmPrevActiveOp = activeOp;
  const canBuild = (st === 'stopped' || st === 'error') && Boolean(s.kvm_available) && !vmBusy;
  const canStart = (st === 'stopped' || st === 'error') && Boolean(s.kvm_available) && Boolean(s.base_exists) && !vmBusy;
  const canStop = (st === 'booting' || st === 'provisioning' || st === 'ready') && !vmBusy;
  // One power button: Stop while the VM is up, Start otherwise. Ignoring the second click of a
  // double-click keeps it from stopping a VM that the first click has just started.
  const showStop = st === 'booting' || st === 'provisioning' || st === 'ready';
  const powerBtn = vmPowerPending === 'start'
    ? '<button type="button" class="approve" disabled>Starting</button>'
    : vmPowerPending === 'stop' || st === 'stopping'
    ? '<button type="button" class="deny" disabled>Stopping</button>'
    : showStop
    ? `<button type="button" class="deny" onclick="if (event.detail < 2) runVmAction('stop')" ${canStop ? '' : 'disabled'}>Stop</button>`
    : `<button type="button" class="approve" onclick="if (event.detail < 2) runVmAction('start')" ${canStart ? '' : 'disabled'}>Start</button>`;
  const canRestart = st === 'ready' && !vmBusy;
  const canReset = st !== 'building' && st !== 'stopping' && Boolean(s.system_disk_exists) && !vmBusy;
  const canResetData = st !== 'building' && st !== 'stopping' && Boolean(s.data_disk_exists) && !vmBusy;
  const stStats = s.stats;
  let statsHtml = '';
  const has = v => v !== null && v !== undefined;
  const gb = v => Number(v).toFixed(1);
  const gauge = (label, pct, sub) => {
      const p = Math.max(0, Math.min(100, Number(pct) || 0));
      const lvl = p >= 90 ? ' crit' : p >= 75 ? ' warn' : '';
      return `<div class="vm-gauge${lvl}" role="meter" aria-label="${esc(label)}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${p}">
        <div class="vm-gauge-top"><span class="vm-gauge-label">${esc(label)}</span><span class="vm-gauge-val">${Math.round(p)}<small>%</small></span></div>
        <div class="vm-gauge-track"><div class="vm-gauge-fill" style="width:${p}%"></div></div>
        <div class="vm-gauge-sub">${esc(sub)}</div>
      </div>`;
    };
  const hd = s.host_disk;
  const hr = s.host_ram;
  const hostGauges = [];
  if (hr && has(hr.pct)) {
    hostGauges.push(gauge('host RAM', hr.pct, `${gb(hr.used_gb)} / ${gb(hr.total_gb)} GiB · ${gb(hr.free_gb)} avail`));
  }
  if (hd && has(hd.pct)) {
    hostGauges.push(gauge('host disk (qcow2)', hd.pct, `${gb(hd.used_gb)} / ${gb(hd.total_gb)} GiB · ${gb(hd.free_gb)} free`));
  }
  if (st === 'ready' && stStats) {
    const diskSub = (used, total) => has(used) && has(total) ? `${gb(used)} / ${gb(total)} GiB` : '';
    const gauges = [
      gauge('CPU', stStats.cpu_pct, `load ${Number(stStats.load_1m || 0).toFixed(2)}${stStats.ncpu ? ` · ${stStats.ncpu} cores` : ''}`),
      gauge('RAM', stStats.ram_pct, `${gb(stStats.ram_used_mb / 1024)} / ${gb(stStats.ram_total_mb / 1024)} GiB`),
    ];
    if (has(stStats.disk_sys_pct)) gauges.push(gauge('fs:/', stStats.disk_sys_pct, diskSub(stStats.disk_sys_used_gb, stStats.disk_sys_total_gb)));
    if (has(stStats.disk_data_pct)) gauges.push(gauge('fs:/persist', stStats.disk_data_pct, diskSub(stStats.disk_data_used_gb, stStats.disk_data_total_gb)));
    gauges.push(...hostGauges);
    const textCell = (label, value, cls) => `<div class="vm-gauge vm-gauge-text${cls}">
        <div class="vm-gauge-top"><span class="vm-gauge-label">${esc(label)}</span><span class="vm-gauge-val">${esc(value)}</span></div>
      </div>`;
    gauges.push(textCell('processes', String(stStats.procs), ' first'));
    gauges.push(textCell('uptime', fmtVmUptime(stStats.uptime_sec), ''));
    statsHtml = `<div class="vm-gauges">${gauges.join('')}</div>`;
  } else if (hostGauges.length) {
    statsHtml = `<div class="vm-gauges">${hostGauges.join('')}</div>`;
  }
  statusEl.innerHTML = `
    <div class="vm-head">
      <div>
        <strong>${esc(s.hostname || 'vm:default')}</strong>
        <span class="pill vm-state-${esc(st)}">${esc(st)}</span>
      </div>
      <label class="auto-toggle" title="Automatically start this VM when Yolodesk starts">
        <input type="checkbox" id="vm-autostart-toggle" onchange="toggleVmAutostart(this.checked)" ${s.autostart ? 'checked' : ''}>
        <span>Auto-start</span>
      </label>
    </div>
    ${s.kvm_available ? '' : '<div class="vm-msg err">KVM unavailable — cannot build or start the VM.</div>'}
    ${statsHtml}
    ${s.error ? `<div class="vm-msg err">${esc(s.error)}</div>` : ''}
    <div class="vm-actions">
      ${powerBtn}
      <button type="button" class="ghost" onclick="runVmAction('restart')" ${canRestart ? '' : 'disabled'}>Restart</button>
      <button type="button" class="ghost" onclick="runVmAction('build')" ${canBuild ? '' : 'disabled'}>${s.base_exists ? 'Rebuild base' : 'Build base'}</button>
      <button type="button" class="ghost" onclick="runVmAction('reset-system')" ${canReset ? '' : 'disabled'}>Reset system disk</button>
      <button type="button" class="ghost" onclick="runVmAction('reset-data')" ${canResetData ? '' : 'disabled'}>Reset data disk</button>
      <span class="vm-pane-toggle" role="group" aria-label="Log / Terminal">
        <button type="button" class="ghost${vmPane === 'log' ? ' active' : ''}" aria-pressed="${vmPane === 'log'}" onclick="toggleVmPane('log')">Log</button>
        <button type="button" class="ghost vm-term-open-btn${vmPane === 'terminal' ? ' active' : ''}" aria-pressed="${vmPane === 'terminal'}" onclick="toggleVmPane('terminal')" ${st === 'ready' || vmTerm ? '' : 'disabled'}>Terminal</button>
      </span>
    </div>`;
  const termBtns = document.querySelectorAll('.vm-term-open-btn');
  termBtns.forEach(btn => { btn.disabled = st !== 'ready' && !vmTerm; });
  const authCard = document.getElementById('vm-auth-card');
  if (authCard) authCard.classList.toggle('vm-card-dim', st !== 'ready');
  updateVmSettings();
  if (msgEl) {
    msgEl.textContent = vmMessage;
    msgEl.className = 'vm-msg' + (vmMessage ? (vmMessageError ? ' err' : ' ok') : '');
  }
  const logsWrap = document.getElementById('vm-logs-wrap');
  const expandBtn = document.getElementById('vm-logs-expand-btn');
  const showLogs = vmPane === 'log';
  const termHost = document.getElementById('vm-term-host');
  if (termHost) {
    const showTerm = vmPane === 'terminal' && Boolean(vmTerm);
    const wasHidden = termHost.hidden;
    termHost.hidden = !showTerm;
    if (showTerm && wasHidden) vmTerm.focus();
  }
  if (logsWrap) {
    logsWrap.hidden = !showLogs;
    logsWrap.classList.toggle('expanded', showLogs && vmLogsExpanded);
  }
  if (expandBtn) {
    expandBtn.hidden = vmLogsExpanded;
  }
  const closeBtn = document.getElementById('vm-logs-close-btn');
  if (closeBtn) closeBtn.hidden = !vmLogsExpanded;
  if (logsEl && showLogs) {
    const atBottom = logsEl.scrollHeight - logsEl.scrollTop - logsEl.clientHeight < 24;
    const text = Array.isArray(s.logs) && s.logs.length ? s.logs.join('\n') : 'No logs yet.';
    const textEl = document.getElementById('vm-logs-text') || logsEl;
    if (textEl.textContent !== text) {
      textEl.textContent = text;
      if (atBottom) logsEl.scrollTop = logsEl.scrollHeight;
    }
  }
}

function vmAuthCardContentHtml(setup = false) {
  return `
    <div class="vm-head">
      <strong>Accounts</strong>
      <div class="setup-actions">
        <button type="button" class="ghost" onclick="fetchVmAuth()">Refresh</button>
        ${setup ? '<button type="button" class="approve" onclick="finishVmSetupAccounts()">Done</button>' : ''}
      </div>
    </div>
    <div id="vm-auth-list" class="vm-auth-list"></div>
    <details id="vm-or-details" class="vm-auth-list" hidden ontoggle="if (this.open) fetchOpenrouter()">
      <summary class="vm-auth-row">
        <span id="or-dot" class="vm-auth-dot idle" aria-hidden="true"></span>
        <strong>OpenRouter</strong>
        <span id="or-current" class="vm-auth-account"></span>
      </summary>
      <div class="or-settings">
        <div class="vm-row">
          <input id="or-key" type="password" aria-label="OpenRouter API key" placeholder="Paste API key (sk-or-…)" autocomplete="off" onkeydown="if(event.key==='Enter'){event.preventDefault();saveOpenrouterKey();}">
          <button id="or-key-save" type="button" class="approve" onclick="saveOpenrouterKey()">Save key</button>
          <button id="or-key-remove" type="button" class="ghost" onclick="saveOpenrouterKey(true)" hidden>Remove key</button>
        </div>
        <div class="vm-row">
          <label for="or-budget">Weekly budget, USD</label>
          <input id="or-budget" class="or-budget" type="number" min="0.01" step="any" inputmode="decimal">
          <button type="button" class="ghost" onclick="saveOpenrouterBudget()">Save budget</button>
        </div>
        <span class="meta">The budget only sets the AI usage scale and does not stop running sessions. For a hard limit, set one on the key in OpenRouter.</span>
        <div id="or-presets"></div>
        <div class="vm-row">
          <div class="or-model-picker">
            <input id="or-preset-model" type="text" role="combobox" aria-autocomplete="list"
              aria-controls="or-model-suggestions" aria-expanded="false" aria-haspopup="listbox"
              aria-label="OpenRouter model" placeholder="Model, e.g. ~moonshotai/kimi-latest"
              autocomplete="off" autocapitalize="off" spellcheck="false"
              oninput="openrouterModelSuggestionIndex = -1; renderOpenrouterModelSuggestions()"
              onfocus="renderOpenrouterModelSuggestions()" onblur="closeOpenrouterModelSuggestions()"
              onkeydown="handleOpenrouterModelKey(event)">
            <ul id="or-model-suggestions" class="or-model-suggestions" role="listbox" hidden></ul>
          </div>
          <input id="or-preset-name" type="text" aria-label="Preset name" placeholder="Name: or-…" autocomplete="off" spellcheck="false">
          <button id="or-preset-save" type="button" class="approve" onclick="saveOpenrouterPreset()">Add preset</button>
          <button id="or-preset-cancel" type="button" class="ghost" onclick="editOpenrouterPreset(null)" hidden>Cancel</button>
        </div>
        <p id="or-msg" class="vm-msg" role="status"></p>
      </div>
    </details>
    <details id="vm-git-details" class="vm-auth-list">
      <summary class="vm-auth-row">
        <span id="vm-git-dot" class="vm-auth-dot idle" aria-hidden="true"></span>
        <strong>Git identity</strong>
        <span id="vm-git-current" class="vm-auth-account"><span id="vm-git-current-name"></span><span id="vm-git-current-email" class="vm-git-current-email"></span></span>
      </summary>
      <div class="vm-auth-more vm-row">
        <input id="vm-git-name" type="text" aria-label="Git user.name" placeholder="Git user.name" oninput="vmGitDirty = true">
        <input id="vm-git-email" type="email" aria-label="Git user.email" placeholder="Git user.email" oninput="vmGitDirty = true">
        <button type="button" class="approve" onclick="saveVmGitConfig(this)">Save</button>
      </div>
    </details>
    <p id="vm-auth-msg" class="vm-msg" role="status"></p>`;
}

function renderSetupView(app) {
  let root = document.getElementById('setup-page');
  if (!root || root.parentElement !== app) {
    vmSetupRenderSignature = '';
    app.innerHTML = `
      <section id="setup-page" class="setup-page">
        <div class="setup-intro">
          <div class="meta">YOLODESK · FIRST USE</div>
          <h2>Welcome to Yolodesk</h2>
          <p>Prepare your isolated coding environment and connect it to GitHub.</p>
        </div>
        <div id="setup-onboarding" class="card setup-onboarding-card"></div>
        <div id="vm-auth-card" class="card" hidden>${vmAuthCardContentHtml(true)}</div>
        <div id="vm-login-box" class="card vm-login-box" hidden>
          <div id="vm-login-head" class="vm-head"></div>
          <div id="vm-login-actions" class="vm-actions" style="margin-top:0; align-items:center"></div>
          <div id="vm-login-input-row" class="vm-row">
            <input id="vm-login-input" type="text" placeholder="Paste authorization code from browser" autocomplete="off" onkeydown="if(event.key==='Enter'){event.preventDefault();submitVmLogin();}">
            <button type="button" class="approve" onclick="submitVmLogin()">Submit</button>
          </div>
          <details class="vm-login-log">
            <summary class="meta">Console output</summary>
            <div class="vm-row">
              <button id="vm-login-send-enter" type="button" class="ghost" onclick="submitVmLogin('')" hidden>Send Enter</button>
            </div>
            <pre id="vm-login-logs" class="vm-logs" style="max-height:200px">No login logs yet.</pre>
          </details>
        </div>
        <div id="setup-project" hidden><div id="projects-form-host"></div></div>
      </section>`;
    fetchVmStatus();
    fetchVmAuth();
    fetchVmLoginStatus();
  }
  updateVmOnboarding();
  updateVmAuthCard();
  updateVmLoginBox();
}

function renderVmView(app) {
  let root = document.getElementById('vm-view');
  if (!root || root.parentElement !== app) {
    vmTabEntered = true;
    vmSettingsDirty = false;
    vmSettingsSignature = '';
    vmGitDirty = false;
    openrouterEditing = null;
    app.innerHTML = `
      <div id="vm-view" class="layout">
        <div class="card">
          <div id="vm-status-card"></div>
          <div id="vm-term-host" class="vm-term-host" hidden></div>
          <div id="vm-logs-wrap" class="vm-logs-inline" hidden>
            <div class="vm-logs-inline-head">
              <button id="vm-logs-expand-btn" type="button" class="ghost" onclick="toggleVmLogsExpand()">Open <span aria-hidden="true">↗</span></button>
              <button id="vm-logs-close-btn" type="button" class="ghost" onclick="toggleVmLogsExpand()" aria-label="Close" title="Close" hidden>✕</button>
            </div>
            <pre id="vm-logs" class="vm-logs"><span id="vm-logs-text">No logs yet.</span></pre>
          </div>
        </div>
        <div id="vm-auth-card" class="card">
          ${vmAuthCardContentHtml()}
          <div id="vm-login-box" class="vm-login-box" hidden>
            <div id="vm-login-head" class="vm-head"></div>
            <div id="vm-login-actions" class="vm-actions" style="margin-top:0; align-items:center"></div>
            <div id="vm-login-input-row" class="vm-row">
              <input id="vm-login-input" type="text" placeholder="Paste authorization code from browser" autocomplete="off" onkeydown="if(event.key==='Enter'){event.preventDefault();submitVmLogin();}">
              <button type="button" class="approve" onclick="submitVmLogin()">Submit</button>
            </div>
            <details class="vm-login-log">
              <summary class="meta">Console output</summary>
              <div class="vm-row">
                <button id="vm-login-send-enter" type="button" class="ghost" onclick="submitVmLogin('')" hidden>Send Enter</button>
              </div>
              <pre id="vm-login-logs" class="vm-logs" style="max-height:200px">No login logs yet.</pre>
            </details>
          </div>
        </div>
        <div class="card">
          <div class="vm-head"><strong>VM settings</strong></div>
          <div id="vm-settings"></div>
          <p id="vm-msg" class="vm-msg" role="status"></p>
        </div>
        <div class="card">
          <div class="vm-head"><strong>Start over</strong></div>
          <p class="meta">Deletes the VM and everything saved in Yolodesk, then opens the first-use setup.</p>
          <div class="vm-actions"><button type="button" class="deny" onclick="openResetAll()">Reset all data</button></div>
        </div>
        ${IN_APP ? '' : '<p class="app-download"><a href="/download/yolodesk.apk">Download the Android app</a></p>'}
      </div>`;
    fetchVmStatus();
    fetchVmAuth();
    fetchVmLoginStatus();
    fetchOpenrouter();
  }
  updateVmView();
  updateVmAuthCard();
  updateVmLoginBox();
}
