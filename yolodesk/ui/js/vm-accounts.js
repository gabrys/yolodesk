async function saveVmGitConfig(btn) {
  const nameEl = document.getElementById('vm-git-name');
  const emailEl = document.getElementById('vm-git-email');
  vmAuthMessage = '';
  vmAuthMessageError = false;
  try {
    const res = await fetch('/api/ui/vm/git', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', git_name: nameEl?.value || '', git_email: emailEl?.value || '' }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmAuthMessage = data.error || 'Could not save Git config.';
      vmAuthMessageError = true;
    } else {
      vmGitDirty = false;
      if (vmAuth) vmAuth.git = data.git;
      showButtonDone(btn, 'Saved');
    }
  } catch (e) {
    vmAuthMessage = String(e);
    vmAuthMessageError = true;
  }
  updateVmAuthCard();
}

function vmAuthEntryHtml(id, label, info, note, open) {
  const detail = info?.detail || '';
  if (!info?.authenticated) {
    const ghSavedForVm = id === 'gh' && Boolean(vmStatus?.github_auth_saved);
    const state = ghSavedForVm
      ? 'Saved for VM'
      : detail.startsWith('Check failed') ? 'Check failed' : 'Signed out';
    const statusTitle = ghSavedForVm
      ? 'GitHub credentials are saved and will be restored to the VM.'
      : detail;
    return `
      <div class="vm-auth-row" title="${esc(statusTitle)}">
        <span class="vm-auth-dot ${ghSavedForVm ? 'idle' : 'off'}" aria-hidden="true"></span>
        <strong>${esc(label)}</strong>
        <span class="vm-auth-state ${ghSavedForVm ? '' : 'off'}">${esc(state)}</span>
        <button type="button" class="approve" onclick="startVmLogin('${esc(id)}')">Authorize</button>
      </div>`;
  }
  if (info.usage_pending) {
    return `
      <div class="vm-auth-row" title="Waiting for the first AI usage of this account">
        <span class="vm-auth-dot idle" aria-hidden="true"></span>
        <strong>${esc(label)}</strong>
        <span class="vm-auth-state">Checking AI usage…</span>
      </div>`;
  }
  const account = (info.login || detail).replace(/^Logged in using (an )?/, '');
  const shown = ['', 'OK', 'Credentials found', 'Logged in'].includes(account) ? 'Signed in' : account;
  const main = `
    <span class="vm-auth-dot ok" aria-hidden="true"></span>
    <strong>${esc(label)}</strong>
    <span class="vm-auth-account" title="${esc(shown)}">${esc(shown)}</span>`;
  return `
    <details data-id="${esc(id)}" ${open ? 'open' : ''}>
      <summary class="vm-auth-row">${main}</summary>
      <div class="vm-auth-more">
        ${note ? `<span class="meta">${esc(note)}</span>` : ''}
        <button type="button" class="ghost" onclick="startVmLogin('${esc(id)}')">Sign in again</button>
      </div>
    </details>`;
}

function updateVmAuthCard() {
  updateOpenrouterCard();
  const listEl = document.getElementById('vm-auth-list');
  const nameEl = document.getElementById('vm-git-name');
  const emailEl = document.getElementById('vm-git-email');
  const msgEl = document.getElementById('vm-auth-msg');
  if (!listEl) return;
  const a = vmAuth;
  if (!a) {
    listEl.innerHTML = '<span class="meta">Loading auth status…</span>';
    return;
  }
  // vmAuth can be older than vmStatus: it is not fetched again when the VM stops.
  const vmRunning = a.vm_ready && (!vmStatus?.state || vmStatus.state === 'ready');
  // Only the running VM can tell which agents are installed; `installed` is missing when the check failed.
  const items = !vmRunning ? [] : [
    { id: 'gh', label: 'GitHub', info: a.gh, note: 'Used by gh, git and Copilot.' },
    { id: 'agy', label: 'Antigravity', info: a.agy, note: "Signs out first; if you don't finish, Antigravity stays signed out." },
    { id: 'claude', label: 'Claude Code', info: a.claude },
    { id: 'codex', label: 'Codex', info: a.codex },
  ].filter(({ info }) => info?.installed !== false);
  const open = new Set([...listEl.querySelectorAll('details[open]')].map(el => el.dataset.id));
  // The items stay in the page while the same accounts are listed: one may hold the login box.
  const ids = items.map(({ id }) => id).join(' ');
  if (listEl.dataset.ids !== ids) {
    const box = listEl.querySelector('#vm-login-box');
    if (box) listEl.after(box);
    listEl.innerHTML = items.map(({ id }) =>
      `<div class="vm-auth-item" data-id="${esc(id)}"><div class="vm-auth-entry"></div></div>`).join('');
    listEl.dataset.ids = ids;
  }
  const entries = listEl.querySelectorAll('.vm-auth-entry');
  items.forEach(({ id, label, info, note }, i) => {
    entries[i].innerHTML = vmAuthEntryHtml(id, label, info, note, open.has(id));
  });
  placeVmLoginBox();
  const gitDot = document.getElementById('vm-git-dot');
  const gitText = document.getElementById('vm-git-current');
  const gitSet = Boolean(a.git?.name && a.git?.email);
  if (gitDot) gitDot.className = 'vm-auth-dot ' + (gitSet ? 'ok' : 'off');
  if (gitText) {
    const name = a.git?.name || '';
    const email = a.git?.email || '';
    const nameEl = document.getElementById('vm-git-current-name');
    const emailEl = document.getElementById('vm-git-current-email');
    if (nameEl) nameEl.textContent = name || (!email ? 'Not set' : '');
    if (emailEl) emailEl.textContent = email;
    gitText.title = name || (!email ? 'Not set' : '');
  }
  if (nameEl && !vmGitDirty) nameEl.value = a.git?.name || '';
  if (emailEl && !vmGitDirty) emailEl.value = a.git?.email || '';
  if (msgEl) {
    msgEl.textContent = vmAuthMessage;
    msgEl.className = 'vm-msg' + (vmAuthMessage ? (vmAuthMessageError ? ' err' : ' ok') : '');
  }
}
