let projectFormOpen = false;
let editingProjectId = null;
let projectFormRepos = [];
// Those of them to create on GitHub on Save.
let projectFormNewRepos = new Set();
let projectFormSaving = false;
// Whether the field for another repository is open; without any repository it always shows.
let projectRepoInputOpen = false;
let knownHosts = [];
// Hosts whose agent reported within the last couple of minutes (green dot).
let activeHosts = [];
let defaultKnownHost = '';
// The managed VM's host: the only one repositories can be cloned on.
let vmKnownHost = '';
let projectHostMenuOpen = false;
let projectHostActiveIndex = -1;
let projectRepoSuggestions = [];
let projectRepoSuggestionIndex = -1;

function sortRepos(repos) {
  return (Array.isArray(repos) ? repos : []).slice()
    .sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
}

function projectFormOnVm() {
  const host = vmKnownHost || (vmStatus?.state === 'ready' ? vmStatus.hostname : '');
  return Boolean(host) && document.getElementById('project-host-select')?.value === host;
}

// GitHub names are case-insensitive.
function hasRepo(repos, repo) {
  return repos.some(r => r.toLowerCase() === repo.toLowerCase());
}

function findVmRepo(repo) {
  return (vmRepos?.repos || []).find(r => r.repo.toLowerCase() === repo.toLowerCase());
}

function repoDirectory(repo) {
  return '~/git/' + repo;
}

const REPO_NAME_RE = /^(?!\.{1,2}[/])[A-Za-z0-9._-]+[/](?!\.{1,2}$)[A-Za-z0-9._-]+$/;
const REPO_STATE_LABELS = { cloned: 'cloned', cloning: 'cloning…', failed: 'clone failed', pending: 'not cloned' };

// Repositories matching the typed text: the VM's own first, then the rest of the GitHub account.
function matchProjectRepos(rawValue) {
  const onVm = projectFormOnVm();
  const typed = String(rawValue || '').trim();
  const q = typed.toLowerCase();
  const added = vmRepos?.repos || [];
  const known = new Set(added.map(r => r.repo.toLowerCase()));
  const items = added.map(r => ({
    repo: r.repo, hint: onVm ? REPO_STATE_LABELS[r.state] || '' : repoDirectory(r.repo),
  }));
  if (vmStatus?.state === 'ready') {
    for (const repo of vmGithubRepos) {
      if (known.has(repo.toLowerCase())) continue;
      known.add(repo.toLowerCase());
      items.push({ repo, hint: onVm ? '' : repoDirectory(repo) });
    }
  }
  const found = items
    .filter(item => item.repo.toLowerCase().includes(q) && !hasRepo(projectFormRepos, item.repo))
    .slice(0, 30);
  const login = vmAuth?.gh?.login;
  const name = typed.includes('/') || !login ? typed : login + '/' + typed;
  // Offered only once the account's repositories are known, so an existing one is not offered as new.
  if (onVm && typed && vmGithubReposLoaded && vmStatus?.state === 'ready'
      && REPO_NAME_RE.test(name) && !known.has(name.toLowerCase())) {
    found.push({ repo: name, create: true, hint: 'create private repository' });
  }
  return found;
}

// The host, the VM's repositories or the GitHub list changed under the open form.
function updateProjectRepoField() {
  const input = document.getElementById('project-repo-input');
  if (!input) return;
  renderProjectFormRepos();
  if (document.activeElement === input && projectRepoSuggestionIndex < 0) showProjectRepoSuggestions();
}

function setProjectFormError(message) {
  const errEl = document.getElementById('project-form-error');
  if (errEl) errEl.textContent = message;
}

// Adds a repository to the form. Cloning or creating it waits for Save.
function addProjectRepo(repo, create = false) {
  if (!hasRepo(projectFormRepos, repo)) {
    projectFormRepos = sortRepos([...projectFormRepos, repo]);
    if (create) projectFormNewRepos.add(repo);
  }
  projectRepoInputOpen = false;
  const nameInput = document.getElementById('project-name-input');
  if (!editingProjectId && nameInput && !nameInput.value.trim()) nameInput.value = repo.split('/')[1];
  setProjectFormError('');
  renderProjectFormRepos();
}

// Creates and clones the form's repositories the VM does not have; returns an error message, or ''.
async function saveProjectFormRepos() {
  if (!projectFormOnVm()) {
    // Other hosts are expected to have their clones already.
    return projectFormNewRepos.size
      ? 'Repositories can only be created in the VM. Pick its host or remove the new ones.' : '';
  }
  const post = async (action, body) => {
    const res = await fetch('/api/ui/vm/repos/' + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', ...body }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || 'Could not add the repository.');
    applyVmRepos(data);
    return data;
  };
  try {
    for (const repo of [...projectFormNewRepos]) {
      const { created } = await post('create', { repo });
      vmGithubReposLoaded = false;
      // Created and cloning: saving again after a later error must not create it twice.
      projectFormNewRepos.delete(repo);
      projectFormRepos = projectFormRepos.map(r => r === repo ? created : r);
    }
    const missing = projectFormRepos.filter(repo => !findVmRepo(repo));
    if (missing.length) await post('add', { repos: missing });
    // The directory is named as on the VM's list, whatever case was typed here.
    projectFormRepos = projectFormRepos.map(repo => findVmRepo(repo)?.repo || repo);
  } catch (error) {
    return error?.message || String(error);
  }
  return '';
}

function clearProjectRepoSuggestions() {
  projectRepoSuggestions = [];
  projectRepoSuggestionIndex = -1;
  renderProjectRepoSuggestions();
}

function renderProjectRepoSuggestions() {
  const list = document.getElementById('project-repo-suggestions');
  const input = document.getElementById('project-repo-input');
  if (!list || !input) return;
  if (!projectRepoSuggestions.length) {
    list.hidden = true;
    list.replaceChildren();
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
    return;
  }
  list.innerHTML = projectRepoSuggestions.map((item, index) => {
    const active = index === projectRepoSuggestionIndex;
    return `<li id="project-repo-opt-${index}" role="option" class="${active ? 'active' : ''}"
      aria-selected="${active}" onmousedown="event.preventDefault()"
      onclick="applyProjectRepoSuggestion(${index})">${esc(item.repo)}<span class="repo-state">${esc(item.hint)}</span></li>`;
  }).join('');
  list.hidden = false;
  input.setAttribute('aria-expanded', 'true');
  if (projectRepoSuggestionIndex >= 0) {
    const activeId = `project-repo-opt-${projectRepoSuggestionIndex}`;
    input.setAttribute('aria-activedescendant', activeId);
    document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' });
  } else {
    input.removeAttribute('aria-activedescendant');
  }
}

function showProjectRepoSuggestions() {
  const input = document.getElementById('project-repo-input');
  if (!projectFormOpen || !input) return;
  projectRepoSuggestions = matchProjectRepos(input.value);
  projectRepoSuggestionIndex = -1;
  renderProjectRepoSuggestions();
}

function applyProjectRepoSuggestion(index) {
  const item = projectRepoSuggestions[index];
  const input = document.getElementById('project-repo-input');
  if (!item || !input) return;
  addProjectRepo(item.repo, item.create);
  input.value = '';
  clearProjectRepoSuggestions();
  document.getElementById('project-repo-more')?.focus();
}

function handleProjectRepoFocus() {
  ensureGithubReposLoaded();
  showProjectRepoSuggestions();
}

function handleProjectRepoKey(event) {
  if (event.isComposing || event.keyCode === 229) return;
  const input = event.currentTarget;
  const count = projectRepoSuggestions.length;
  if (event.key === 'ArrowDown') {
    if (!count) {
      showProjectRepoSuggestions();
      return;
    }
    event.preventDefault();
    projectRepoSuggestionIndex = (projectRepoSuggestionIndex + 1) % count;
    renderProjectRepoSuggestions();
  } else if (event.key === 'ArrowUp') {
    if (!count) return;
    event.preventDefault();
    projectRepoSuggestionIndex = projectRepoSuggestionIndex <= 0 ? count - 1 : projectRepoSuggestionIndex - 1;
    renderProjectRepoSuggestions();
  } else if (event.key === 'Tab' && count) {
    // Tab completes typed text; it neither picks from the untyped list nor creates a repository.
    if (projectRepoSuggestionIndex < 0 && (!input.value.trim() || projectRepoSuggestions[0].create)) return;
    event.preventDefault();
    applyProjectRepoSuggestion(Math.max(0, projectRepoSuggestionIndex));
  } else if (event.key === 'Enter') {
    event.preventDefault();
    if (count && projectRepoSuggestionIndex >= 0) {
      applyProjectRepoSuggestion(projectRepoSuggestionIndex);
    } else if (input.value.trim()) {
      addProjectRepoFromInput();
    }
  } else if (event.key === 'Escape' && count) {
    event.preventDefault();
    clearProjectRepoSuggestions();
  }
}

function renderProjectFormRepos() {
  const list = document.getElementById('project-repo-list');
  if (!list) return;
  const onVm = projectFormOnVm();
  list.innerHTML = projectFormRepos.map((repo, index) => {
    const added = onVm ? findVmRepo(repo) : null;
    const status = projectFormNewRepos.has(repo) ? 'create on save'
      : (added && vmRepos.vm_ready && REPO_STATE_LABELS[added.state]) || '';
    const failed = added?.state === 'failed';
    return `
    <span class="project-dir-chip" title="${esc([repoDirectory(repo), failed && added.error].filter(Boolean).join(' · '))}">
      <span>${esc(repo)}</span>
      ${status ? `<span class="repo-state${failed ? ' failed' : ''}">${esc(status)}</span>` : ''}
      <button type="button" onclick="removeProjectRepo(${index})" title="Remove from project" aria-label="Remove ${esc(repo)}">×</button>
    </span>`;
  }).join('');
  const inputShown = projectRepoInputOpen || !projectFormRepos.length;
  document.getElementById('project-repo-add-row').hidden = !inputShown;
  document.getElementById('project-repo-more').hidden = inputShown;
}

function openProjectRepoInput() {
  projectRepoInputOpen = true;
  renderProjectFormRepos();
  document.getElementById('project-repo-input')?.focus();
}

// Returns false, with a message in the form, when the text does not name a repository.
function addProjectRepoFromInput() {
  const input = document.getElementById('project-repo-input');
  const typed = input?.value.trim();
  if (!typed) return true;
  const key = typed.toLowerCase();
  const known = matchProjectRepos(typed).filter(item => !item.create);
  const named = known.filter(item => item.repo.split('/')[1].toLowerCase() === key);
  const repo = known.find(item => item.repo.toLowerCase() === key)?.repo
    || (named.length === 1 ? named[0].repo : REPO_NAME_RE.test(typed) ? typed : '');
  if (!repo) {
    setProjectFormError('Enter a repository as owner/name.');
    return false;
  }
  addProjectRepo(repo);
  input.value = '';
  clearProjectRepoSuggestions();
  document.getElementById('project-repo-more')?.focus();
  return true;
}

function removeProjectRepo(index) {
  const [repo] = projectFormRepos.splice(index, 1);
  projectFormNewRepos.delete(repo);
  renderProjectFormRepos();
}
