async function fetchVmRepos() {
  try {
    const res = await fetch('/api/ui/vm/repos?name=default', { cache: 'no-store' });
    if (res.ok) applyVmRepos(await res.json());
  } catch (e) { /* ignore */ }
  if (activeTab === 'projects' && !document.hidden && vmRepos?.vm_ready && vmRepos.repos.length
      && Date.now() - reposRefreshedAt >= REPOS_REFRESH_MS) refreshRepos();
}

// How often the open Projects tab checks GitHub for new commits by itself.
const REPOS_REFRESH_MS = 5 * 60 * 1000;
let reposRefreshedAt = -Infinity;
let reposRefreshing = false;
// The error of the last refresh, so that a later successful one can clear it.
let reposRefreshError = '';

// Fetches all clones from GitHub, which shows what there is to pull.
async function refreshRepos() {
  if (reposRefreshing) return;
  reposRefreshing = true;
  let error = '';
  try {
    const data = await postRepoAction('fetch', {});
    applyVmRepos(data);
    error = Object.entries(data.fetch_errors)
      .map(([repo, message]) => `Could not refresh ${repo}: ${message}`).join(' ');
  } catch (e) {
    error = `Could not refresh: ${e.message}`;
  }
  reposRefreshing = false;
  reposRefreshedAt = Date.now();
  if (error || vmReposMsg === reposRefreshError) {
    vmReposMsg = error;
    vmReposMsgError = Boolean(error);
  }
  reposRefreshError = error;
  updateVmReposCard();
}

let vmReposPollTimer = null;

// Shows new repository states and keeps checking while something is being cloned.
function applyVmRepos(data) {
  vmRepos = data;
  clearTimeout(vmReposPollTimer);
  vmReposPollTimer = null;
  if (['projects', 'setup'].includes(activeTab) && (data.repos || []).some(r => r.state === 'cloning')) {
    vmReposPollTimer = setTimeout(fetchVmRepos, 3000);
  }
  updateVmReposCard();
  if (repoDialog) renderRepoDialog();
  updateProjectRepoField();
  if (activeTab === 'projects') renderProjectsList();
}

async function retryVmRepos() {
  vmReposMsg = '';
  vmReposMsgError = false;
  try {
    const res = await fetch('/api/ui/vm/repos/sync', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default' }),
    });
    const data = await res.json();
    if (res.ok) {
      applyVmRepos(data);
      return;
    }
    vmReposMsg = data.error || 'Could not clone repositories.';
  } catch (e) {
    vmReposMsg = String(e);
  }
  vmReposMsgError = true;
  updateVmReposCard();
}

async function ensureGithubReposLoaded() {
  if (vmGithubReposLoaded || vmGithubReposLoading || vmStatus?.state !== 'ready') return;
  vmGithubReposLoading = true;
  try {
    const res = await fetch('/api/ui/vm/repos/github?name=default', { cache: 'no-store' });
    if (res.ok) {
      const data = await res.json();
      vmGithubRepos = Array.isArray(data.repos)
        ? data.repos.map(r => r.repo).filter(Boolean).sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }))
        : [];
      vmGithubReposLoaded = true;
      updateProjectRepoField();
    }
  } catch (e) { /* ignore */ } finally {
    vmGithubReposLoading = false;
  }
}

async function saveVmReposList(nextRepos) {
  vmReposMsg = '';
  vmReposMsgError = false;
  const sorted = Array.from(new Set(nextRepos)).sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
  try {
    const res = await fetch('/api/ui/vm/repos', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', repos: sorted }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmReposMsg = data.error || 'Could not save repositories.';
      vmReposMsgError = true;
    } else {
      applyVmRepos(data);
    }
  } catch (e) {
    vmReposMsg = String(e);
    vmReposMsgError = true;
  }
  updateVmReposCard();
}

// The names of the projects in the VM that use a repository, which keep it on the list.
function projectsUsingRepo(repo) {
  return (state.projects || [])
    .filter(p => vmKnownHost && p.hostname === vmKnownHost && hasRepo(p.repos || [], repo))
    .map(p => p.name);
}

function removeVmRepo(repo) {
  const current = (vmRepos?.repos || []).map(r => r.repo).filter(r => r !== repo);
  saveVmReposList(current);
}

// The state of a repository that is not cloned, with a retry when nothing is cloning it; '' otherwise.
function renderVmRepoState(item) {
  const label = REPO_STATE_LABELS[item.state];
  if (!vmRepos?.vm_ready || !label || item.state === 'cloned') return '';
  return `<span class="repo-state${item.state === 'failed' ? ' failed' : ''}">${esc(label)}</span>`
    + (item.state === 'cloning' ? ''
      : `<button type="button" onclick="retryVmRepos()" title="Clone again" aria-label="Clone ${esc(item.repo)} again">↻</button>`);
}

function countOf(n, noun) {
  return `${n} ${noun}${n === 1 ? '' : 's'}`;
}

// How the checkout of a clone differs from the default branch on GitHub.
function renderRepoCheckout(checkout) {
  if (!checkout) return '';
  const { ahead, behind, changed, target, supported } = checkout;
  if (!supported) return `not on ${esc(target)}`;
  const parts = [];
  if (ahead) parts.push(`<span class="repo-ahead">${countOf(ahead, 'commit')} ahead</span>`);
  if (behind) parts.push(`<span title="As of the last fetch">${behind} behind</span>`);
  if (!ahead && !behind) parts.push('<span title="As of the last fetch">up to date</span>');
  if (changed) parts.push(`<span>${changed} uncommitted</span>`);
  return parts.join('<span aria-hidden="true"> · </span>');
}

// The VM's repositories, on the Projects tab.
function updateVmReposCard() {
  const card = document.getElementById('vm-repos-card');
  if (!card) return;
  card.hidden = !vmRepos;
  const msgEl = document.getElementById('vm-repos-msg');
  msgEl.textContent = vmReposMsg;
  msgEl.className = 'vm-msg' + (vmReposMsg ? (vmReposMsgError ? ' err' : ' ok') : '');
  const items = (vmRepos?.repos || []).slice()
    .sort((a, b) => String(a.repo || '').localeCompare(String(b.repo || ''), undefined, { sensitivity: 'base' }));
  const html = items.map(item => {
    const name = esc(JSON.stringify(item.repo));
    return `
    <div class="repo-row" title="${esc(['~/git/' + item.repo, item.error].filter(Boolean).join(' · '))}">
      <div class="repo-row-main">
        <button type="button" class="repo-row-name" onclick="openRepoDialog(${name})" aria-haspopup="dialog">${esc(item.repo)}</button>
        <span class="repo-row-status">${renderVmRepoState(item) || renderRepoCheckout(item.checkout)}</span>
      </div>
      ${item.checkout?.behind || reposPulling.has(item.repo) ? `<button type="button" class="ghost" onclick="pullRepo(${name})" aria-label="Pull ${esc(item.repo)}" ${reposPulling.has(item.repo) ? 'disabled' : ''}>${reposPulling.has(item.repo) ? 'Pulling…' : 'Pull'}</button>` : ''}
      ${item.checkout?.ahead ? `<button type="button" class="ghost" onclick="openRepoDialog(${name})" aria-label="Push ${esc(item.repo)}">Push…</button>` : ''}
      ${projectsUsingRepo(item.repo).length ? '' : `<button type="button" class="repo-row-remove" onclick="removeVmRepo(${name})" title="Remove from the list; ~/git/${esc(item.repo)} is kept" aria-label="Remove ${esc(item.repo)}">×</button>`}
    </div>`;
  }).join('');
  // Polling must not take the focus away from a button.
  const listEl = document.getElementById('vm-repos-list');
  if (listEl.dataset.html !== html) {
    listEl.dataset.html = html;
    listEl.innerHTML = html;
  }
  const note = document.getElementById('vm-repos-note');
  note.textContent = !items.length ? 'No repositories yet. Add them in a project.'
    : vmRepos.vm_ready ? '' : 'Start the VM to see the state of the clones.';
  note.hidden = !note.textContent;
}

// Repositories being pulled from the list.
const reposPulling = new Set();

async function pullRepo(repo) {
  reposPulling.add(repo);
  vmReposMsg = '';
  updateVmReposCard();
  try {
    applyVmRepos(await postRepoAction('pull', { repo }));
    vmReposMsg = `Pulled ${repo}.`;
    vmReposMsgError = false;
  } catch (e) {
    vmReposMsg = `Could not pull ${repo}: ${e.message}`;
    vmReposMsgError = true;
  }
  reposPulling.delete(repo);
  updateVmReposCard();
}

// The open dialog of a repository: { repo, review, error, busy }, where busy is 'review', 'push' or ''.
let repoDialog = null;

function renderRepoDialog() {
  const dialog = document.getElementById('repo-dialog');
  if (!repoDialog) {
    if (dialog.open) dialog.close();
    return;
  }
  const { repo, review, error, busy } = repoDialog;
  const item = findVmRepo(repo);
  const label = item && vmRepos.vm_ready && item.state !== 'cloned' ? REPO_STATE_LABELS[item.state] : '';
  const status = esc(label || '') || renderRepoCheckout(review || item?.checkout);
  const projects = projectsUsingRepo(repo);
  let body = '';
  if (review) {
    const { ahead, behind, changed, target, commits } = review;
    body = (ahead ? `<ul class="repo-push-commits">${commits.map(c => `
          <li><code>${esc(c.sha)}</code><span>${esc(c.subject)}<small>${esc(c.author)}, ${esc(fmtHumanTime(c.date))}</small></span></li>`).join('')}
        </ul>` : '')
      + (ahead > commits.length ? `<p class="meta">and ${ahead - commits.length} older</p>` : '')
      + (ahead && changed ? `<p class="meta">${countOf(changed, 'uncommitted file')} will not be pushed.</p>` : '')
      + (ahead && behind ? `<p class="dialog-error">origin/${esc(target)} has ${countOf(behind, 'commit')} that this checkout lacks. Rebase or merge first.</p>` : '');
  }
  const html = `
    <h2 id="repo-dialog-title">${esc(repo)}</h2>
    <p><a href="https://github.com/${esc(repo)}" target="_blank" rel="noopener">Open on GitHub ↗</a></p>
    <p class="meta">${esc(repoDirectory(repo))}</p>
    ${projects.length ? `<p class="meta">Used by ${esc(projects.join(', '))}</p>` : ''}
    ${status ? `<p class="repo-row-status">${status}</p>` : ''}
    ${item?.error ? `<p class="dialog-error">${esc(item.error)}</p>` : ''}
    ${body}
    ${error ? `<p class="dialog-error" role="alert">${esc(error)}</p>` : ''}
    <div class="vm-actions">
      ${review?.ahead && !error ? `<button type="button" class="approve" onclick="pushRepo()" ${busy || review.behind ? 'disabled' : ''}>${busy === 'push' ? 'Pushing…' : `Push to ${esc(review.target)}`}</button>` : ''}
      ${review?.behind && !review.ahead && !error ? `<button type="button" class="ghost" onclick="closeRepoDialog(); pullRepo(${esc(JSON.stringify(repo))})">Pull</button>` : ''}
      ${vmRepos?.vm_ready ? `<button type="button" class="ghost" onclick="refreshRepoDialog()" title="Check GitHub for new commits" ${busy ? 'disabled' : ''}>${busy === 'review' ? 'Refreshing…' : 'Refresh'}</button>` : ''}
      <button type="button" class="ghost" onclick="closeRepoDialog()">Close</button>
    </div>`;
  // Polling must not take the focus away from a button.
  if (dialog.dataset.html !== html) {
    dialog.dataset.html = html;
    dialog.innerHTML = html;
  }
  if (!dialog.open) dialog.showModal();
}

function openRepoDialog(repo) {
  vmReposMsg = '';
  updateVmReposCard();
  repoDialog = { repo, review: null, error: '', busy: '' };
  if (vmRepos?.vm_ready) refreshRepoDialog();
  else renderRepoDialog();
}

function closeRepoDialog() {
  repoDialog = null;
  renderRepoDialog();
}

async function postRepoAction(action, body) {
  const res = await fetch('/api/ui/vm/repos/' + action, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: 'default', ...body }),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

// Fetches from GitHub and lists the commits, so that only what is shown gets pushed.
async function refreshRepoDialog() {
  const current = repoDialog;
  Object.assign(current, { review: null, error: '', busy: 'review' });
  renderRepoDialog();
  const supported = () => findVmRepo(current.repo)?.checkout?.supported;
  // It may have been cloned, or switched to its default branch, since the last poll.
  if (!supported()) await fetchVmRepos();
  if (supported()) {
    try {
      current.review = await postRepoAction('review', { repo: current.repo });
    } catch (e) {
      current.error = e.message;
    }
    fetchVmRepos();
  }
  current.busy = '';
  if (repoDialog === current) renderRepoDialog();
}

async function pushRepo() {
  const current = repoDialog;
  const { repo, review } = current;
  current.busy = 'push';
  renderRepoDialog();
  let failed = '';
  try {
    applyVmRepos(await postRepoAction('push', { repo, head: review.head, target: review.target }));
  } catch (e) {
    failed = e.message;
  }
  if (repoDialog === current && failed) {
    Object.assign(current, { error: failed, busy: '' });
    renderRepoDialog();
    return;
  }
  // The dialog may have been closed, or opened for another repository, in the meantime.
  if (repoDialog === current) closeRepoDialog();
  vmReposMsg = failed ? `Could not push ${repo}: ${failed}`
    : `Pushed ${countOf(review.ahead, 'commit')} of ${repo} to ${review.target}.`;
  vmReposMsgError = Boolean(failed);
  updateVmReposCard();
}
