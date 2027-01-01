let vmStatus = null;
let vmAuth = null;
let vmLogin = null;
let vmRepos = null;
let vmGithubRepos = [];
let vmGithubReposLoaded = false;
let vmGithubReposLoading = false;
let vmReposMsg = '';
let vmReposMsgError = false;
let vmPane = null; // 'log' | 'terminal' | null
let vmPrevActiveOp = false;
// The log was opened by an operation, not the user. It stays open while the VM tab is shown, and
// entering the tab after the operation closes it.
let vmLogsAuto = false;
let vmTabEntered = false; // Until the first status after entering the VM tab.
let vmLogsExpanded = false;
let vmSettingsDirty = false;
let vmSettingsSignature = '';
let vmSettingsInitial = ''; // The form in the VM tab before any changes.
let vmGitDirty = false;
let vmBusy = false;
// "start" / "stop" right after a click: the power button shows Starting / Stopping, disabled.
let vmPowerPending = null;
const VM_POWER_PENDING_MS = 4000;
let vmMessage = '';
let vmMessageError = false;
let vmAuthMessage = '';
let vmAuthMessageError = false;
let vmTerm = null;
let vmTermWs = null;
let vmTermMode = null;
const VM_SETUP_AGENTS = [
  { id: 'copilot', label: 'Copilot' },
  { id: 'codex', label: 'Codex' },
  { id: 'antigravity', label: 'Antigravity' },
  { id: 'claude', label: 'Claude' },
  // Models for Pi, which is always installed.
  { id: 'minicpm', label: 'MiniCPM5', note: 'Local model, 9.1 GB download', pi: true, minRamGb: 16 },
  // Installs nothing: turns on the or-... presets and reviewers, and the card in Accounts.
  { id: 'openrouter', label: 'OpenRouter', note: 'Cloud models, needs an API key', pi: true },
  { id: 'nope', label: 'Nope', note: 'Minimal model that always refuses', pi: true },
];
const VM_SETUP_DEFAULT_RAM_GB = 8;
let vmSetupRamGb = VM_SETUP_DEFAULT_RAM_GB;
let vmSetupRamChosen = false;
const VM_SIZE_FIELDS = [
  { id: 'cpus', label: 'CPUs', unit: '', min: 1, max: 64, step: 1 },
  { id: 'system_disk_gb', label: 'System disk', unit: ' GB', min: 80, max: 1024, step: 10, disk: 'system_disk_exists' },
  { id: 'data_disk_gb', label: 'Data disk', unit: ' GB', min: 10, max: 4096, step: 10, disk: 'data_disk_exists' },
];
let vmSetupSizes = { cpus: 4, system_disk_gb: 80, data_disk_gb: 120 };
let vmSetupAccountsDone = sessionStorage.getItem('vmSetupAccountsDone') === 'true';
let vmSetupAgents = new Set(VM_SETUP_AGENTS.filter(agent => !agent.pi).map(agent => agent.id));
let vmOnboardingState = '';
// The running VM's agent has sent its first full report: its host, and the agents installed and
// signed in there. Kept while the VM runs, so that a late report does not hide a form being filled.
let vmAgentReported = false;
// The first project has just been created: the setup ends once the agent has reported, and
// has measured the accounts signed in to during the setup.
let vmSetupFinishing = false;
let vmSetupRenderSignature = '';

function setVmSetupRam(value) {
  vmSetupRamGb = Number(value);
  vmSetupRamChosen = true;
  updateVmSettingsDirty();
  const output = document.getElementById('setup-ram-value');
  const overHalfHost = vmSetupRamOverHalfHost();
  if (output) {
    output.textContent = `${vmSetupRamGb} GB${overHalfHost ? ' · >50% host RAM' : ''}`;
    output.classList.toggle('setup-ram-warning', overHalfHost);
  }
  document.getElementById('setup-ram')?.classList.toggle('setup-ram-warning', overHalfHost);
  for (const agent of VM_SETUP_AGENTS) {
    const input = document.getElementById(`setup-agent-${agent.id}`);
    if (!input) continue;
    input.disabled = !vmSetupAgentFits(agent);
    input.checked = vmSetupAgentChosen(agent);
    const note = input.closest('label').querySelector('.setup-agent-note');
    if (note) note.textContent = vmSetupAgentNote(agent);
  }
}

// 8 GB, but at most 40% of the host's memory.
function vmSetupDefaultRam() {
  const hostRamGb = Number(vmStatus?.host_ram?.total_gb);
  if (!Number.isFinite(hostRamGb) || hostRamGb <= 0) return VM_SETUP_DEFAULT_RAM_GB;
  return Math.max(1, Math.min(VM_SETUP_DEFAULT_RAM_GB, Math.floor(hostRamGb * 0.4)));
}

function vmSetupAgentNote(agent) {
  if (agent.id === 'openrouter' && vmAuth?.openrouter?.authenticated) return vmAuth.openrouter.detail;
  return vmSetupAgentFits(agent) ? agent.note : `Needs ${agent.minRamGb} GB of memory, VM has ${vmSetupRamGb} GB`;
}

function vmSetupAgentHtml(agent) {
  return `
          <label class="setup-agent-option">
            <input type="checkbox" id="setup-agent-${agent.id}"
              ${vmSetupAgentChosen(agent) ? 'checked' : ''} ${vmSetupAgentFits(agent) ? '' : 'disabled'}
              onchange="setVmSetupAgent('${agent.id}', this.checked)">
            <span>${esc(agent.label)}${agent.note ? `<span class="setup-agent-note">${esc(vmSetupAgentNote(agent))}</span>` : ''}</span>
          </label>`;
}

// An agent that needs more memory is greyed out; its choice returns with the memory.
function vmSetupAgentFits(agent) {
  return vmSetupRamGb >= (agent.minRamGb || 0);
}

function vmSetupAgentChosen(agent) {
  return vmSetupAgents.has(agent.id) && vmSetupAgentFits(agent);
}

function vmSetupRamMax() {
  const hostRamGb = Number(vmStatus?.host_ram?.total_gb);
  return Number.isFinite(hostRamGb) && hostRamGb > 0
    ? Math.max(1, Math.min(32, Math.floor(hostRamGb)))
    : 32;
}

function vmSetupRamOverHalfHost() {
  const hostRamGb = Number(vmStatus?.host_ram?.total_gb);
  return Number.isFinite(hostRamGb) && hostRamGb > 0 && vmSetupRamGb > hostRamGb / 2;
}

function setVmSetupAgent(agent, enabled) {
  if (enabled) vmSetupAgents.add(agent);
  else vmSetupAgents.delete(agent);
  updateVmSettingsDirty();
}

function setVmSetupSize(id, value) {
  vmSetupSizes[id] = Number(value);
  updateVmSettingsDirty();
  const output = document.getElementById(`setup-${id}-value`);
  if (output) output.textContent = vmSetupSizeText(VM_SIZE_FIELDS.find(field => field.id === id));
}

function vmSetupSizeText(field) {
  return `${vmSetupSizes[field.id]}${field.unit}`;
}

// The host's CPUs, but at most what the server accepts.
function vmSetupCpuMax() {
  const limit = VM_SIZE_FIELDS.find(field => field.id === 'cpus').max;
  return Math.min(limit, vmStatus?.host_cpus || limit);
}

function vmSizeSliderHtml(field) {
  const value = vmSetupSizes[field.id];
  const min = vmStatus?.[field.disk] ? vmStatus.settings[field.id] : field.min;
  // A saved number of CPUs may be above the host's.
  const max = field.id === 'cpus' ? Math.max(vmSetupCpuMax(), value) : field.max;
  return `
      <label class="setup-slider-label" for="setup-${field.id}">
        <strong>${field.label}</strong><output id="setup-${field.id}-value">${vmSetupSizeText(field)}</output>
      </label>
      <input id="setup-${field.id}" class="setup-slider" type="range" min="${min}" max="${max}" step="${field.step}"
        value="${value}" oninput="setVmSetupSize('${field.id}', this.value)">`;
}

function vmSetupSettings() {
  return {
    ...vmSetupSizes,
    ram_gb: vmSetupRamGb,
    install_agents: VM_SETUP_AGENTS.filter(vmSetupAgentChosen).map(agent => agent.id),
  };
}

// Changing a setting back counts as no change.
function updateVmSettingsDirty() {
  vmSettingsDirty = JSON.stringify(vmSetupSettings()) !== vmSettingsInitial;
  const button = document.getElementById('vm-settings-save');
  if (button) button.disabled = !vmSettingsDirty;
}

// Size and agents of the VM, in the first-use setup and in the VM tab. Disks can only grow.
function vmOptionsHtml(ramMaxGb) {
  const ramOverHalfHost = vmSetupRamOverHalfHost();
  return `
    <div class="setup-options">
      <label class="setup-slider-label" for="setup-ram">
        <strong>VM memory</strong><output id="setup-ram-value" class="${ramOverHalfHost ? 'setup-ram-warning' : ''}">${vmSetupRamGb} GB${ramOverHalfHost ? ' · >50% host RAM' : ''}</output>
      </label>
      <input id="setup-ram" class="setup-slider${ramOverHalfHost ? ' setup-ram-warning' : ''}" type="range" min="1" max="${ramMaxGb}" step="1"
        value="${vmSetupRamGb}" oninput="setVmSetupRam(this.value)">
      ${VM_SIZE_FIELDS.map(vmSizeSliderHtml).join('')}
      <p class="meta setup-disk-note">Disks are sparse: the size is a limit, not reserved up front. They take space on the host only as the VM writes data.</p>
      <fieldset class="setup-agent-options">
        <legend>Coding agents</legend>
        ${VM_SETUP_AGENTS.filter(agent => !agent.pi).map(vmSetupAgentHtml).join('')}
        <div class="setup-pi" role="group" aria-label="Pi">
          <label class="setup-agent-option"><input type="checkbox" id="setup-pi" checked disabled><span>Pi</span></label>
          ${VM_SETUP_AGENTS.filter(agent => agent.pi).map(vmSetupAgentHtml).join('')}
        </div>
      </fieldset>
    </div>`;
}

function maybeStartVmOnboarding() {
  if (!vmStatus?.state) return;
  const persistedState = ['active', 'dismissed', 'complete'].includes(vmStatus.onboarding_state)
    ? vmStatus.onboarding_state
    : '';
  if (persistedState) vmOnboardingState = persistedState;
  else if (vmOnboardingState === 'active') vmOnboardingState = 'active';
  else vmOnboardingState = '';
  if (!vmOnboardingState && !vmStatus.system_disk_exists) vmOnboardingState = 'active';
  if (vmOnboardingState === 'active' && activeTab !== 'setup') {
    setTab('setup');
  }
}

async function finishVmOnboarding(state) {
  if (state === 'active' && activeTab !== 'setup') setTab('setup');
  try {
    const res = await fetch('/api/ui/vm/onboarding', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: 'default', state }),
    });
    const data = await res.json();
    if (!res.ok) {
      vmAuthMessage = data.error || 'Could not save setup status.';
      vmAuthMessageError = true;
      updateVmOnboarding();
      return;
    }
    vmStatus = data;
    vmOnboardingState = data.onboarding_state || '';
    if (state === 'active') updateVmOnboarding();
    else setTab('sessions');
  } catch (e) {
    vmAuthMessage = `Could not save setup status: ${e}`;
    vmAuthMessageError = true;
    updateVmOnboarding();
  }
}

function updateActiveVmUi() {
  if (activeTab === 'vm') updateVmView();
  else if (activeTab === 'setup') {
    updateVmOnboarding();
    updateVmLoginBox();
  }
}

function completeVmOnboarding() {
  finishVmOnboarding('complete');
}

function resumeVmOnboarding() {
  vmSetupAccountsDone = false;
  sessionStorage.removeItem('vmSetupAccountsDone');
  finishVmOnboarding('active');
}

function returnToSessions() {
  setTab('sessions');
}

async function startVmOnboardingGithubLogin() {
  await startVmLogin('gh');
  const box = document.getElementById('vm-login-box');
  if (box && !box.hidden) box.scrollIntoView({ behavior: 'smooth', block: 'center' });
}

// The first project has its own card so polling doesn't wipe what is being typed.
function updateSetupProjectCard(ready) {
  const projectCard = document.getElementById('setup-project');
  if (!projectCard) return;
  if (ready && !projectFormOpen && !state.initial && !state.projects?.length) openProjectForm();
  projectCard.hidden = !ready || !projectFormOpen;
}

function finishVmSetupAccounts() {
  vmSetupAccountsDone = true;
  sessionStorage.setItem('vmSetupAccountsDone', 'true');
  updateVmOnboarding();
}

function updateVmOnboarding() {
  const card = document.getElementById('setup-onboarding');
  if (!card) return;
  if (vmStatus?.state && vmStatus.state !== 'ready') vmAgentReported = false;
  const ghReady = Boolean(vmStatus?.github_auth_saved || vmAuth?.gh?.authenticated);
  const accountsStep = vmOnboardingState === 'active' && vmStatus?.state === 'ready'
    && ghReady && !vmSetupAccountsDone;
  const projectStep = vmOnboardingState === 'active' && vmStatus?.state === 'ready'
    && ghReady && vmSetupAccountsDone && !state.initial && !state.projects?.length;
  const accountsCard = document.getElementById('vm-auth-card');
  if (accountsCard) accountsCard.hidden = !accountsStep;
  placeVmLoginBox();
  updateSetupProjectCard(projectStep);
  const renderCard = content => {
    if (vmSetupRenderSignature === content) return;
    vmSetupRenderSignature = content;
    card.innerHTML = content;
    const logOutput = card.querySelector('.setup-logs');
    if (logOutput) logOutput.scrollTop = logOutput.scrollHeight;
  };
  // Until the first answer the page does not know whether the setup is under way.
  if (!vmStatus) {
    renderCard('<h2>Preparing setup…</h2><p class="meta">Checking the Yolodesk VM.</p>');
    return;
  }
  if (vmOnboardingState !== 'active') {
    const title = vmOnboardingState === 'complete' ? 'Setup complete' : 'Setup not started';
    const detail = vmOnboardingState === 'complete'
      ? 'Your Yolodesk VM and GitHub authorization are ready.'
      : 'Start the guided setup to build the VM and authorize GitHub.';
    renderCard(`
      <h2>${title}</h2>
      <p class="meta">${detail}</p>
      <div class="setup-actions">
        ${vmOnboardingState === 'complete' ? '' : '<button type="button" class="approve" onclick="resumeVmOnboarding()">Start setup</button>'}
        <button type="button" class="ghost" onclick="returnToSessions()">Go to Sessions</button>
      </div>`);
    return;
  }
  const s = vmStatus;
  if (!s?.state) {
    renderCard('<h2>Preparing setup…</h2><p class="meta">Checking the Yolodesk VM.</p>');
    return;
  }
  const baseReady = Boolean(s.base_exists);
  const vmReady = s?.state === 'ready';
  const busyState = ['building', 'booting', 'provisioning', 'stopping'].includes(s?.state);
  const ghLoginPending = vmLogin?.provider === 'gh'
    && ['starting', 'waiting_user', 'success'].includes(vmLogin.state);
  const header = `
    <div class="vm-head">
      <strong>First-use setup</strong>
      <button type="button" class="ghost" onclick="finishVmOnboarding('dismissed')">Skip for now</button>
    </div>`;
  const logText = Array.isArray(s.logs) && s.logs.length
    ? esc(s.logs.join(String.fromCharCode(10)))
    : '';
  const logs = logText
    ? `<section class="setup-log-panel"><strong>VM setup log</strong><pre class="setup-logs">${logText}</pre></section>`
    : '';
  const progressLogs = logs || '<section class="setup-log-panel"><strong>VM setup log</strong><pre class="setup-logs">Waiting for log output…</pre></section>';
  const error = s.error
    ? `<p class="vm-msg err">${esc(s.error)}</p>`
    : vmAuthMessage && (!ghReady || vmAuthMessageError)
    ? `<p class="vm-msg${vmAuthMessageError ? ' err' : ''}">${esc(vmAuthMessage)}</p>`
    : '';
  const kvmError = s.kvm_available === false
    ? '<p class="vm-msg err">KVM is unavailable. The Yolodesk host must provide /dev/kvm to create a VM.</p>'
    : '';
  const ramMaxGb = vmSetupRamMax();
  if (!vmSetupRamChosen) vmSetupRamGb = vmSetupDefaultRam();
  vmSetupRamGb = Math.min(vmSetupRamGb, ramMaxGb);
  vmSetupSizes.cpus = Math.min(vmSetupSizes.cpus, vmSetupCpuMax());
  const setupOptions = vmOptionsHtml(ramMaxGb);

  if (vmReady && !ghReady) {
    const authControl = ghLoginPending
      ? `<p class="meta">${vmLogin.state === 'success' ? 'Finishing GitHub authorization…' : 'Complete sign-in in the GitHub page.'}</p>`
      : '<button type="button" class="approve" onclick="startVmOnboardingGithubLogin()">Connect GitHub</button>';
    renderCard(`
      ${header}
      <h2>Connect GitHub</h2>
      <p class="meta">Your VM is running. Authorize GitHub in it for gh, Git and Copilot.</p>
      ${authControl}
      ${error}`);
    return;
  }

  if (vmReady && ghReady && !vmSetupAccountsDone) {
    renderCard(`
      ${header}
      <h2>Configure accounts</h2>
      <p class="meta">Add the accounts you want to use now, or leave them for later in VM &gt; Accounts.</p>`);
    return;
  }

  if (vmReady && ghReady && vmSetupAccountsDone && !state.initial && !state.projects?.length) {
    renderCard(`
      ${header}
      <h2>Create your first project</h2>
      <p class="meta">Sessions are started in a project. Pick the GitHub repository to clone into the VM for it.</p>`);
    return;
  }

  if (vmReady && (!vmAgentReported || (vmSetupFinishing && vmUsagePending(vmAuth)))) {
    renderCard(`
      ${header}
      <h2>Checking the coding agents</h2>
      <p class="meta">GitHub is connected. Waiting for a full report from the VM, usually about a minute…</p>
      ${logs}`);
    if (!vmAgentReported) fetchKnownHosts();  // asked again on every poll
    return;
  }

  if (vmReady && vmSetupFinishing) {
    vmSetupFinishing = false;
    fetchUsage().then(completeVmOnboarding);  // New session then starts with the right agents.
    return;
  }

  if (vmReady) {
    renderCard(`
      ${header}
      ${state.projects?.length && !projectFormOpen ? `<h2>Yolodesk is ready</h2>
      <p class="meta">The VM is running and GitHub is connected.</p>
      <div class="setup-actions"><button type="button" class="approve" onclick="completeVmOnboarding()">Finish setup</button></div>`
      : `<h2>Create your first project</h2>
      <p class="meta">Sessions are started in a project. Pick the GitHub repository to clone into the VM for it.</p>`}
      ${vmAuthMessage && vmAuthMessageError ? `<p class="vm-msg err">${esc(vmAuthMessage)}</p>` : ''}`);
    return;
  }

  if (busyState) {
    const progress = s.state === 'building'
      ? 'Building the VM image… It will start automatically when the build finishes.'
      : s.state === 'provisioning'
      ? 'Installing the selected tools and preparing the VM…'
      : 'Starting the VM…';
    renderCard(`
      ${header}
      <h2>Preparing your VM</h2>
      <p class="meta">${progress}</p>
      ${error}
      ${progressLogs}`);
    return;
  }

  if (baseReady) {
    const canChooseFirstUseOptions = vmOnboardingState === 'active' && !s.system_disk_exists;
    renderCard(`
      ${header}
      <h2>Start your VM</h2>
      <p class="meta">${canChooseFirstUseOptions
        ? 'The VM image is ready. Choose resources and coding tools before its first start.'
        : `The VM image is ready.${ghReady ? '' : ' You will connect GitHub once the VM is running.'}`}</p>
      ${canChooseFirstUseOptions ? setupOptions : ''}
      ${kvmError}
      ${error}
      <button type="button" class="approve" onclick="runVmAction('start')" ${s.kvm_available && !vmBusy ? '' : 'disabled'}>Start VM</button>
      ${logs}`);
    return;
  }

  const canBuild = !busyState && Boolean(s.kvm_available) && !vmBusy;
  renderCard(`
    ${header}
    <h2>Configure your VM</h2>
    <p class="meta">Choose the resources and coding tools. Yolodesk builds and starts the VM${ghReady ? '' : ', then you connect GitHub'}.</p>
    ${kvmError}
    ${setupOptions}
    <button type="button" class="approve" onclick="runVmAction('build')" ${canBuild ? '' : 'disabled'}>Build &amp; start VM</button>
    ${error}
    ${logs}
  `);
}
