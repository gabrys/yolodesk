const PROJECT_COLOR_NAMES = ['Green', 'Teal', 'Blue', 'Indigo', 'Purple', 'Pink', 'Red', 'Orange', 'Amber', 'Lime'];

// A new project starts on a random color.
let projectFormDefaultColor = null;

function renderProjectColorPicker(project) {
  const chosen = project ? project.color : projectFormDefaultColor;
  const lotteryColors = project ? null : new Set(leastUsedProjectColors());
  const swatch = (i, label) => {
    const lotteryClass = lotteryColors && !lotteryColors.has(i) ? ' not-in-random-draw' : '';
    return `<label class="project-color-option${lotteryClass}" title="${esc(label)}"><input type="radio" name="color" value="${i}"${chosen === i ? ' checked' : ''}><span class="project-color-swatch project-color-${i}" aria-label="${esc(label)}"></span></label>`;
  };
  return `
        <div class="project-field">
          <span class="project-field-label">Color</span>
          <div class="project-color-picker" role="radiogroup" aria-label="Project color">
            ${PROJECT_COLOR_NAMES.map((label, i) => swatch(i, label)).join('')}
          </div>
        </div>`;
}

function projectHostChoices(selected) {
  const vmHost = vmKnownHost || (vmStatus?.state === 'ready' ? vmStatus.hostname : '');
  return Array.from(new Set([
    ...(Array.isArray(knownHosts) ? knownHosts : []),
    ...(vmHost ? [vmHost] : []),
    ...(selected ? [selected] : []),
  ])).sort().sort((a, b) => activeHosts.includes(b) - activeHosts.includes(a));
}

// With a single host there is nothing to pick, so the project form hides the field.
function isOnlyProjectHost(hostname) {
  return Boolean(hostname) && projectHostChoices(hostname).length === 1;
}

function renderProjectHostButtonContent(selected) {
  if (!selected) {
    return '<span class="project-host-placeholder">Select host…</span>';
  }
  const online = activeHosts.includes(selected);
  return `<i class="project-host-dot${online ? ' online' : ''}" aria-hidden="true"></i><span>${esc(selected)}</span>`;
}

function renderProjectHostMenuItems(selected) {
  const options = projectHostChoices(selected);
  if (!options.length) {
    return '<li class="project-host-empty" role="presentation">No hosts available</li>';
  }
  return options.map((h, index) => {
    const isSelected = selected === h;
    const isActive = index === projectHostActiveIndex;
    const online = activeHosts.includes(h);
    const cls = [isSelected ? 'selected' : '', isActive ? 'active' : ''].filter(Boolean).join(' ');
    return `<li id="project-host-opt-${index}" role="option" class="${cls}" aria-selected="${isSelected}"
      data-host="${esc(h)}" onmousedown="event.preventDefault()"
      onclick="selectProjectHost(this.dataset.host)">
      <span class="project-host-item-main"><i class="project-host-dot${online ? ' online' : ''}" aria-hidden="true"></i><span>${esc(h)}</span></span>
      <span class="project-host-check" aria-hidden="true">${isSelected ? '✓' : ''}</span>
    </li>`;
  }).join('');
}

function syncProjectHostPicker(selected) {
  const field = document.getElementById('project-host-field');
  if (field) field.hidden = isOnlyProjectHost(selected);
  const valEl = document.getElementById('project-host-val');
  const menu = document.getElementById('project-host-menu');
  const btn = document.getElementById('project-host-btn');
  if (valEl) valEl.innerHTML = renderProjectHostButtonContent(selected);
  if (menu) menu.innerHTML = renderProjectHostMenuItems(selected);
  if (btn && projectHostMenuOpen && projectHostActiveIndex >= 0) {
    const activeId = `project-host-opt-${projectHostActiveIndex}`;
    btn.setAttribute('aria-activedescendant', activeId);
    document.getElementById(activeId)?.scrollIntoView({ block: 'nearest' });
  } else if (btn) {
    btn.removeAttribute('aria-activedescendant');
  }
}

function closeProjectHostMenu() {
  projectHostMenuOpen = false;
  projectHostActiveIndex = -1;
  const combo = document.getElementById('project-host-combo');
  const menu = document.getElementById('project-host-menu');
  const btn = document.getElementById('project-host-btn');
  if (combo) combo.classList.remove('open');
  if (menu) menu.hidden = true;
  if (btn) {
    btn.setAttribute('aria-expanded', 'false');
    btn.removeAttribute('aria-activedescendant');
  }
}

function openProjectHostMenu() {
  const combo = document.getElementById('project-host-combo');
  const menu = document.getElementById('project-host-menu');
  const btn = document.getElementById('project-host-btn');
  const hidden = document.getElementById('project-host-select');
  if (!combo || !menu || !btn || !hidden) return;
  const current = hidden.value;
  const options = projectHostChoices(current);
  projectHostMenuOpen = true;
  projectHostActiveIndex = options.length ? Math.max(0, options.indexOf(current)) : -1;
  syncProjectHostPicker(current);
  combo.classList.add('open');
  menu.hidden = false;
  btn.setAttribute('aria-expanded', 'true');
}

function toggleProjectHostMenu() {
  if (projectHostMenuOpen) {
    closeProjectHostMenu();
  } else {
    openProjectHostMenu();
  }
}

function selectProjectHost(hostname) {
  const hidden = document.getElementById('project-host-select');
  if (!hidden) return;
  const changed = hidden.value !== hostname;
  hidden.value = hostname;
  closeProjectHostMenu();
  syncProjectHostPicker(hostname);
  if (changed) {
    clearProjectRepoSuggestions();
    updateProjectRepoField();
  }
  document.getElementById('project-host-btn')?.focus();
}

function handleProjectHostKey(event) {
  const hidden = document.getElementById('project-host-select');
  const current = hidden?.value || '';
  const options = projectHostChoices(current);
  if (event.key === 'ArrowDown') {
    event.preventDefault();
    if (!projectHostMenuOpen) {
      openProjectHostMenu();
    } else if (options.length) {
      projectHostActiveIndex = (projectHostActiveIndex + 1) % options.length;
      syncProjectHostPicker(current);
    }
    return;
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault();
    if (!projectHostMenuOpen) {
      openProjectHostMenu();
    } else if (options.length) {
      projectHostActiveIndex = (projectHostActiveIndex - 1 + options.length) % options.length;
      syncProjectHostPicker(current);
    }
    return;
  }
  if (event.key === 'Enter' || event.key === ' ') {
    if (projectHostMenuOpen) {
      event.preventDefault();
      if (projectHostActiveIndex >= 0 && projectHostActiveIndex < options.length) {
        selectProjectHost(options[projectHostActiveIndex]);
      } else {
        closeProjectHostMenu();
      }
    }
    return;
  }
  if (event.key === 'Escape' && projectHostMenuOpen) {
    event.preventDefault();
    event.stopPropagation();
    closeProjectHostMenu();
    return;
  }
  if (event.key === 'Tab' && projectHostMenuOpen) {
    closeProjectHostMenu();
  }
}

document.addEventListener('click', event => {
  if (projectHostMenuOpen && !event.target.closest?.('#project-host-combo')) {
    closeProjectHostMenu();
  }
});

async function fetchKnownHosts() {
  try {
    const res = await fetch('/api/ui/hosts', { cache: 'no-store' });
    if (!res.ok) return;
    const data = await res.json();
    knownHosts = Array.isArray(data.hosts) ? data.hosts : [];
    activeHosts = Array.isArray(data.active) ? data.active : [];
    defaultKnownHost = typeof data.default === 'string' ? data.default : '';
    vmKnownHost = typeof data.vm === 'string' ? data.vm : '';
    if (!vmAgentReported && vmStatus?.state === 'ready' && data.measured?.includes(vmKnownHost)) {
      vmAgentReported = true;
      if (activeTab === 'setup') updateVmOnboarding();
    }
    if (activeTab === 'projects') renderProjectsList();
    const hidden = document.getElementById('project-host-select');
    if (hidden) {
      let current = hidden.value;
      if (!current && !editingProjectId && defaultKnownHost) {
        current = defaultKnownHost;
        hidden.value = current;
      }
      syncProjectHostPicker(current);
      updateProjectRepoField();
    }
  } catch (e) { /* ignore */ }
}

function renderProjectFormMarkup(project = null) {
  const title = project ? 'Edit project' : 'New project';
  const inSetup = !project && activeTab === 'setup';
  const nameValue = project ? project.name : '';
  const vmHost = vmKnownHost || (vmStatus?.state === 'ready' ? vmStatus.hostname : '');
  const hostValue = project?.hostname || (!project ? (inSetup ? vmHost || defaultKnownHost : defaultKnownHost) : '') || '';
  const projectAttr = project ? ` data-project-id="${esc(project.id)}"` : '';
  return `
    <div class="card project-card-editing">
      <form id="project-form" class="project-form"${projectAttr} onsubmit="submitProjectForm(event)">
        ${inSetup ? '' : `<div class="project-card-head">
          <span>${esc(title)}</span>
          <button type="button" class="ghost" onclick="closeProjectForm()" aria-label="Close project form">×</button>
        </div>`}
        <label>
          <span>Project name</span>
          <input id="project-name-input" type="text" name="name" value="${esc(nameValue)}"
            placeholder="Project name" required maxlength="240" autocomplete="off">
        </label>
        <div id="project-host-field" class="project-field" ${isOnlyProjectHost(hostValue) ? 'hidden' : ''}>
          <span id="project-host-label" class="project-field-label">Host</span>
          <div id="project-host-combo" class="project-host-combo">
            <input id="project-host-select" type="hidden" name="hostname" value="${esc(hostValue)}">
            <button id="project-host-btn" type="button" class="project-host-btn"
              aria-haspopup="listbox" aria-expanded="false" aria-labelledby="project-host-label project-host-btn"
              aria-controls="project-host-menu"
              onclick="toggleProjectHostMenu()" onkeydown="handleProjectHostKey(event)">
              <span id="project-host-val" class="project-host-val">${renderProjectHostButtonContent(hostValue)}</span>
              <svg class="project-host-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6l4 4 4-4"/></svg>
            </button>
            <ul id="project-host-menu" class="project-host-menu" role="listbox" aria-labelledby="project-host-label" hidden>
              ${renderProjectHostMenuItems(hostValue)}
            </ul>
          </div>
        </div>
        ${renderProjectColorPicker(project)}
        <div class="project-field">
          <label for="project-repo-input">Git repositories</label>
          <div class="project-repo-row">
            <div id="project-repo-list" class="project-dir-list"></div>
            <button id="project-repo-more" type="button" class="ghost" onclick="openProjectRepoInput()"
              aria-label="Add another repository" hidden>+ Add</button>
          </div>
          <div id="project-repo-add-row" class="project-dir-add-row">
            <div class="session-directory-custom">
              <input id="project-repo-input" type="text" name="repo"
                aria-label="Git repository" aria-autocomplete="list"
                aria-controls="project-repo-suggestions" aria-expanded="false"
                placeholder="owner/repository" maxlength="200"
                autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false"
                oninput="showProjectRepoSuggestions()" onkeydown="handleProjectRepoKey(event)"
                onfocus="handleProjectRepoFocus()" onblur="clearProjectRepoSuggestions()">
              <ul id="project-repo-suggestions" class="session-dir-suggestions" role="listbox" hidden></ul>
            </div>
            <button type="button" class="ghost" onclick="addProjectRepoFromInput()">Add</button>
          </div>
        </div>
        <p id="project-form-error" class="project-form-error" role="status"></p>
        <div class="project-form-actions">
          <button id="project-save-btn" type="submit" class="approve" ${projectFormSaving ? 'disabled' : ''}>${inSetup ? 'Create project' : 'Save'}</button>
          ${inSetup
            ? ''
            : '<button type="button" class="ghost" onclick="closeProjectForm()">Cancel</button>'}
        </div>
      </form>
    </div>`;
}

function renderProjectForm() {
  const host = document.getElementById('projects-form-host');
  if (!host) return;
  if (!projectFormOpen || editingProjectId) {
    host.innerHTML = '';
    return;
  }
  host.innerHTML = renderProjectFormMarkup(null);
  renderProjectFormRepos();
}

function openProjectForm(projectId = null) {
  clearProjectRepoSuggestions();
  projectHostMenuOpen = false;
  projectHostActiveIndex = -1;
  if (projectId) {
    const project = (state.projects || []).find(p => p.id === projectId);
    if (!project) return;
    editingProjectId = project.id;
    projectFormRepos = sortRepos(project.repos);
  } else {
    editingProjectId = null;
    projectFormRepos = [];
    projectFormDefaultColor = randomUnusedProjectColor();
  }
  projectFormNewRepos.clear();
  projectRepoInputOpen = false;
  projectFormOpen = true;
  projectFormSaving = false;
  renderProjectForm();
  renderProjectsList(true);
  updateProjectRepoField();
  fetchKnownHosts();
  fetchVmRepos();
  ensureGithubReposLoaded();
  document.getElementById('project-name-input')?.focus();
}

function closeProjectForm() {
  clearProjectRepoSuggestions();
  projectHostMenuOpen = false;
  projectHostActiveIndex = -1;
  projectFormOpen = false;
  editingProjectId = null;
  projectFormRepos = [];
  projectFormNewRepos.clear();
  projectFormSaving = false;
  renderProjectForm();
  renderProjectsList(true);
}

function selectedProjectFormColor() {
  const value = document.querySelector('#project-form input[name="color"]:checked')?.value;
  return value ? Number(value) : null;
}

async function submitProjectForm(event) {
  event.preventDefault();
  if (projectFormSaving) return;
  const nameInput = document.getElementById('project-name-input');
  const repoInput = document.getElementById('project-repo-input');
  const errEl = document.getElementById('project-form-error');
  // Typed but not added yet. A repository also names a project that has no name.
  if (!addProjectRepoFromInput()) {
    repoInput?.focus();
    return;
  }
  const name = String(nameInput?.value || '').trim();
  if (!name) {
    if (errEl) errEl.textContent = 'Project name is required.';
    nameInput?.focus();
    return;
  }
  const color = selectedProjectFormColor();
  if (color === null) {
    if (errEl) errEl.textContent = 'Pick a project color.';
    document.querySelector('#project-form input[name="color"]')?.focus();
    return;
  }
  const hostname = String(document.getElementById('project-host-select')?.value || '').trim();
  if (!hostname) {
    if (errEl) errEl.textContent = 'Pick a host.';
    document.getElementById('project-host-btn')?.focus();
    return;
  }

  projectFormSaving = true;
  const saveBtn = document.getElementById('project-save-btn');
  if (saveBtn) saveBtn.disabled = true;
  if (errEl) errEl.textContent = '';

  const isEdit = Boolean(editingProjectId);
  const url = isEdit ? '/api/ui/projects/' + encodeURIComponent(editingProjectId) : '/api/ui/projects';
  try {
    const repoError = await saveProjectFormRepos();
    if (repoError) {
      if (errEl) errEl.textContent = repoError;
      return;
    }
    const res = await fetch(url, {
      method: isEdit ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, repos: projectFormRepos, color, hostname }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      if (errEl) errEl.textContent = data.error || 'Could not save project.';
      return;
    }
    closeProjectForm();
    await fetchState();
    if (activeTab === 'setup') {
      // Sessions then opens on the new project, with its New session form.
      sessionProjectFilter = normalizeProjectKey(name);
      prefSet(SESSION_PROJECT_FILTER_KEY, sessionProjectFilter);
      vmSetupFinishing = true;
      updateVmOnboarding();
    }
  } catch (error) {
    if (errEl) errEl.textContent = String(error);
  } finally {
    projectFormSaving = false;
    const btn = document.getElementById('project-save-btn');
    if (btn) btn.disabled = false;
  }
}

async function deleteProject(id) {
  const project = (state.projects || []).find(p => p.id === id);
  if (!window.confirm('Delete project?\n\n' + (project ? project.name : id))) return;
  const res = await fetch('/api/ui/projects/' + encodeURIComponent(id), { method: 'DELETE' });
  if (res.ok) {
    if (editingProjectId === id) {
      closeProjectForm();
    } else if (projectFormOpen && editingProjectId) {
      document.querySelector(`.project-card[data-project-id="${CSS.escape(id)}"]`)?.remove();
    }
    await fetchState();
  }
}

// Clicking a project tile (anywhere but its buttons) opens the session list filtered to it.
function projectCardActivate(event, card) {
  if (event.type === 'keydown' && event.key !== 'Enter' && event.key !== ' ') return;
  if (event.target !== card && event.target.closest('button, a, input, select, textarea')) return;
  event.preventDefault();
  sessionProjectFilter = normalizeProjectKey(card.dataset.projectName);
  prefSet(SESSION_PROJECT_FILTER_KEY, sessionProjectFilter);
  setTab('sessions');
}

// A repository on a project tile; one that is not cloned also shows why, with a retry.
function renderProjectCardRepo(repo, hostname) {
  const item = vmKnownHost && hostname === vmKnownHost ? findVmRepo(repo) : null;
  const state = item ? renderVmRepoState(item) : '';
  const dir = repoDirectory(repo);
  if (!state) return `<span class="pill" title="${esc(dir)}">${esc(repo)}</span>`;
  return `<span class="pill project-dir-chip" title="${esc([dir, item.error].filter(Boolean).join(' · '))}">
    <span>${esc(repo)}</span>${state}</span>`;
}

function renderProjectsList(force = false) {
  const list = document.getElementById('projects-list');
  if (!list) return;
  const projects = (Array.isArray(state.projects) ? state.projects : []).slice()
    .sort((a, b) => String(a.name || '').localeCompare(String(b.name || ''), undefined, { sensitivity: 'base' }));
  if (projectFormOpen && editingProjectId) {
    if (!projects.some(p => p.id === editingProjectId)) {
      projectFormOpen = false;
      editingProjectId = null;
      projectFormRepos = [];
      projectFormSaving = false;
    } else if (!force && document.getElementById('project-form')?.dataset.projectId === editingProjectId) {
      return;
    }
  }
  if (!projects.length) {
    list.innerHTML = '<div class="empty">No projects yet.</div>';
    return;
  }
  list.innerHTML = projects.map(p => {
    if (projectFormOpen && editingProjectId === p.id) {
      return renderProjectFormMarkup(p);
    }
    const dirs = sortRepos(p.repos);
    const dirsHtml = dirs.length
      ? `<div class="project-card-dirs">${dirs.map(d => renderProjectCardRepo(d, p.hostname)).join('')}</div>`
      : '<div class="project-card-dirs-empty">No repositories</div>';
    const hostPill = p.hostname
      ? `<span class="pill" title="Host">${esc(p.hostname)}</span>`
      : '';
    return `
      <div class="card project-card${projectEdgeClass(p.name)}" data-project-id="${esc(p.id)}" data-project-name="${esc(p.name)}"
        role="link" tabindex="0" title="Show ${esc(p.name)} sessions"
        onclick="projectCardActivate(event, this)" onkeydown="projectCardActivate(event, this)">
        <div class="project-card-head">
          <div class="project-card-name">${esc(p.name)}</div>
          ${hostPill}
          <button type="button" class="ghost project-edit-btn" onclick="openProjectForm('${esc(p.id)}')" title="Edit project" aria-label="Edit ${esc(p.name)}">Edit</button>
          <button type="button" class="ghost project-delete-btn" onclick="deleteProject('${esc(p.id)}')" title="Delete project" aria-label="Delete ${esc(p.name)}"><svg class="session-trash-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 14h10l1-14M10 11v6m4-6v6"/></svg></button>
        </div>
        ${dirsHtml}
      </div>`;
  }).join('');
  if (projectFormOpen && editingProjectId) {
    renderProjectFormRepos();
  }
}

function renderProjectsView(app) {
  let root = document.getElementById('projects-view');
  if (!root || root.parentElement !== app) {
    app.innerHTML = `
      <div id="projects-view">
        <div class="projects-header">
          <h2 class="panel-title"><span>Projects</span></h2>
          <button id="new-project-btn" type="button" class="ghost" onclick="openProjectForm()">New project</button>
        </div>
        <div id="projects-form-host"></div>
        <div id="projects-list"></div>
        <section id="vm-repos-card" aria-labelledby="vm-repos-title" hidden>
          <div class="projects-header">
            <h2 id="vm-repos-title" class="panel-title">Repositories</h2>
            <button id="vm-repos-refresh" type="button" class="ghost" onclick="refreshRepos()" title="Check GitHub for new commits" hidden>Refresh</button>
          </div>
          <div id="vm-repos-list" class="card"></div>
          <p id="vm-repos-note" class="meta" hidden></p>
          <p id="vm-repos-msg" class="vm-msg" role="status"></p>
        </section>
      </div>`;
    renderProjectForm();
    fetchKnownHosts();
    fetchVmStatus();
    fetchVmRepos();
    updateVmReposCard();
  }
  renderProjectsList();
}
