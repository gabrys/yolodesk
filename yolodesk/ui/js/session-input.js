// An uploaded file in a message; the agent replaces the ID with its path in the session attachments.
const FILE_LINK = /\[(image|file)\]\([0-9a-f]{10}\)/g;
// The list that composeMessage() puts under the text.
const FILE_LIST = /\n\nAttachments:(?:\n- \[(?:image|file)\]\([^()\n]*\))+\s*$/;
const IMAGE_MAX_SIDE = 2000;
const FILE_MAX_BYTES = 10 * 1024 * 1024;

// On-screen keyboards have no Shift+Enter: there Enter adds a line and a button sends the prompt.
const TOUCH_KEYBOARD = window.matchMedia('(pointer: coarse)').matches;
const PROMPT_ENTER_HINT = TOUCH_KEYBOARD ? 'enter' : 'send';
const SESSION_INPUT_PLACEHOLDER = TOUCH_KEYBOARD ? 'Message' : '↲ to send · Shift+↲ for a new line';

const ICON_SEND = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 3.5 22 12 3 20.5 3 14 14 12 3 10z"/></svg>';

// Cancelling mousedown keeps the focus in the prompt, so the keyboard stays open.
function renderSendButton(label) {
  return TOUCH_KEYBOARD ? `<button type="submit" class="session-send-btn" onmousedown="event.preventDefault()"
    title="${label}" aria-label="${label}">${ICON_SEND}</button>` : '';
}

function renderFileButton(fieldId) {
  return `<button type="button" class="session-file-btn" data-field="${fieldId}" onclick="pickFile(this.dataset.field)"
    title="Add a file" aria-label="Add a file">${ICON_PAPERCLIP}</button>`;
}

function updateFileButtons() {
  for (const button of document.querySelectorAll('.session-file-btn')) {
    const field = document.getElementById(button.dataset.field);
    button.disabled = Boolean(!field || field.readOnly);
    button.classList.toggle('uploading', Boolean(field?.uploadingFile));
  }
}

function pickFile(fieldId) {
  const picker = document.createElement('input');
  picker.type = 'file';
  picker.onchange = () => {
    if (picker.files[0]) addFile(document.getElementById(fieldId), picker.files[0]);
  };
  picker.click();
}

// Redrawing drops EXIF data, such as the location, and makes the image small enough for the models.
// null for other files and for images that this browser cannot read; they are sent unchanged.
async function prepareImage(file) {
  let bitmap;
  try {
    // SVG is text, which the agents read better than its rendering.
    if (!file.type.startsWith('image/') || file.type === 'image/svg+xml') return null;
    bitmap = await createImageBitmap(file);
  } catch {
    return null;
  }
  const scale = Math.min(1, IMAGE_MAX_SIDE / Math.max(bitmap.width, bitmap.height));
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(bitmap.width * scale));
  canvas.height = Math.max(1, Math.round(bitmap.height * scale));
  const context = canvas.getContext('2d');
  context.imageSmoothingQuality = 'high';
  context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  bitmap.close();
  const encode = (type, quality) => new Promise(resolve => canvas.toBlob(resolve, type, quality));
  const lossless = ['image/png', 'image/gif', 'image/webp'].includes(file.type);
  let blob = lossless ? await encode('image/png') : null;
  if (!blob || blob.size > FILE_MAX_BYTES) blob = await encode('image/jpeg', 0.9);
  return blob;
}

// The files of an unsent message, { id, kind, name }, are kept on its field and listed under it.
function renderMessageFiles(fieldId) {
  return `<ul id="${fieldId}-files" class="message-files" aria-label="Files to send" hidden></ul>`;
}

// CSS shortens only the end of a text, so a long name is cut in two and its first part gives way:
// the end, with the extension, stays visible.
function renderMessageFileName(name) {
  const chars = Array.from(name);
  const end = chars.length > 20 ? chars.length - 10 : chars.length;
  return `<span class="message-file-name" title="${esc(name)}"><span>${esc(chars.slice(0, end).join(''))}</span><span>${
    esc(chars.slice(end).join(''))}</span></span>`;
}

function setMessageFiles(field, files) {
  field.messageFiles = files;
  field.classList.toggle('has-files', files.length > 0);
  const list = document.getElementById(field.id + '-files');
  list.hidden = !files.length;
  list.innerHTML = files.map(file => `<li>${file.kind === 'image' ? ICON_IMAGE : ICON_FILE}${renderMessageFileName(file.name)}
    <button type="button" data-field="${field.id}" data-file="${esc(file.id)}" onclick="removeMessageFile(this)"
      title="Remove" aria-label="Remove ${esc(file.name)}">×</button></li>`).join('');
}

// The field's own input handler keeps drafts.
function changeMessageFiles(field, files) {
  setMessageFiles(field, files);
  field.dispatchEvent(new Event('input'));
}

function removeMessageFile(button) {
  const field = document.getElementById(button.dataset.field);
  if (!field || field.disabled || field.readOnly) return;
  changeMessageFiles(field, field.messageFiles.filter(file => file.id !== button.dataset.file));
  field.focus({ preventScroll: true });
}

// The unsent message of a field, { text, files }, or null when there is none.
function messageDraft(field) {
  const files = field?.messageFiles || [];
  return field && (field.value || files.length) ? { text: field.value, files } : null;
}

function fillMessage(field, draft) {
  field.value = draft?.text || '';
  setMessageFiles(field, draft?.files || []);
  resizeSessionInput(field);
}

// What the agent gets: the text, then the list of files.
function composeMessage(text, files) {
  if (!files.length) return text;
  const list = ['Attachments:', ...files.map(file => `- [${file.kind}](${file.id})`)].join('\n');
  return text.trim() ? `${text.trimEnd()}\n\n${list}` : list;
}

// Names a session after its prompt, without the list of files unless there is nothing else.
function promptTitle(prompt) {
  return prompt.replace(FILE_LIST, '').replace(FILE_LINK, '[$1]').trim().replace(/\s+/g, ' ').slice(0, 240);
}

async function addFile(field, file) {
  if (!field || field.disabled || field.readOnly) return;
  const showError = message => {
    if (field.id === 'new-session-prompt') {
      sessionActionError = message;
      render();
    } else {
      document.getElementById('session-share-status').textContent = message;
    }
  };
  showError('');
  // Read-only also keeps the message from being sent without the file.
  field.readOnly = true;
  field.uploadingFile = true;
  updateFileButtons();
  let error = '';
  try {
    const image = await prepareImage(file);
    const body = image || file;
    if (!body.size) throw new Error('The file is empty.');
    if (body.size > FILE_MAX_BYTES) throw new Error('The file is larger than 10 MB.');
    const name = image ? file.name.replace(/\.[^.]*$/, '') + (image.type === 'image/png' ? '.png' : '.jpg') : file.name;
    const response = await fetch('/api/ui/files?name=' + encodeURIComponent(name), {
      method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body,
    });
    // A proxy may refuse a large body with a page of its own.
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || `Could not upload the file (HTTP ${response.status}).`);
    if (field.isConnected) {
      changeMessageFiles(field, [...(field.messageFiles || []), { id: result.id, kind: image ? 'image' : 'file', name }]);
    }
  } catch (exc) {
    error = exc.message;
  }
  field.readOnly = false;
  field.uploadingFile = false;
  updateFileButtons();
  if (!field.isConnected) return;
  if (error) showError(error);
  field.focus({ preventScroll: true });
}

function handleSessionPromptKey(event) {
  if (event.key !== 'Enter' || event.isComposing || event.keyCode === 229 || event.ctrlKey || event.metaKey) return;
  if (TOUCH_KEYBOARD && !event.shiftKey && !event.altKey) return;
  event.preventDefault();
  const field = event.currentTarget;
  if (field.readOnly) return;
  if (event.shiftKey || event.altKey) {
    if (field.value.length - (field.selectionEnd - field.selectionStart) >= field.maxLength) return;
    field.setRangeText('\n', field.selectionStart, field.selectionEnd, 'end');
    // setRangeText fires no input event; the field's own handler resizes it and keeps drafts.
    field.dispatchEvent(new Event('input'));
  } else if (!event.repeat) {
    field.form.requestSubmit();
  }
}

async function sendSessionInput(action) {
  const selection = selectedSession;
  if (!selection?.frame?.target || selection.copyMode || selection.closed) return;
  const { key } = action;
  if (selection.sending) {
    if (key && selection.pendingKeys.length < 8) selection.pendingKeys.push(key);
    return;
  }
  const field = document.getElementById('session-input');
  const status = document.getElementById('session-preview-status');
  selection.sending = true;
  selection.submittingText = Boolean(action.text);
  selection.inputRevision = (selection.inputRevision || 0) + 1;
  field.readOnly = true;
  try {
    const response = await fetch('/api/ui/sessions/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        pane: selection.pane,
        target: selection.frame.target,
        ...(selection.hostname ? { hostname: selection.hostname } : {}),
        ...action,
      }),
      signal: selection.controller.signal,
    });
    const result = await response.json();
    if (selectedSession !== selection) return;
    if (!response.ok) throw new Error(result.error);
    if (!key) {
      // Text is sent with Enter; Enter alone may answer a question, which also starts work.
      markSessionPrompted(selection.runtime, selection.pane, selection.sessionId || '');
      fillMessage(field, null);
    }
    status.textContent = '';
    renderSessionFrame(selection, result, true);
    if (!key) render();
  } catch (error) {
    selection.pendingKeys.length = 0;
    if (selectedSession === selection) status.textContent = error.message;
  } finally {
    selection.sending = false;
    selection.submittingText = false;
    field.readOnly = false;
    if (selectedSession === selection && selection.pendingKeys.length) {
      sendSessionInput({ key: selection.pendingKeys.shift() });
    }
  }
}

async function openSessionTtyd(event) {
  event.preventDefault();
  const selection = selectedSession;
  if (!selection || !selection.pane || selection.sharing) return;
  const tab = IN_APP ? null : window.open('about:blank', '_blank');
  let opened = false;
  selection.sharing = true;
  const statusLabel = document.getElementById('session-share-status');
  statusLabel.textContent = 'Starting ttyd…';
  const signal = selection.controller.signal;
  try {
    if (tab) {
      tab.opener = null;
      tab.document.title = 'ttyd';
      tab.document.body.textContent = 'Starting ttyd…';
      const referrer = tab.document.createElement('meta');
      referrer.name = 'referrer';
      referrer.content = 'no-referrer';
      tab.document.head.append(referrer);
    }
    const response = await fetch('/api/ui/sessions/share', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        pane: selection.pane,
        ...(selection.hostname ? { hostname: selection.hostname } : {}),
      }),
      signal,
    });
    const request = await response.json();
    if (!response.ok) throw new Error(request.error || 'Could not request a terminal share.');
    for (let attempt = 0; attempt < 40 && selectedSession === selection; attempt++) {
      const status = await fetch('/api/ui/sessions/share/' + encodeURIComponent(request.id), { signal });
      const result = await status.json();
      if (selectedSession !== selection) return;
      if (!status.ok || result.error) throw new Error(result.error || 'Could not get the terminal URL.');
      if (result.url) {
        if (IN_APP) {
          statusLabel.textContent = '';
          window.location.assign(result.url);
        } else if (tab && !tab.closed) {
          tab.location.replace(result.url);
          opened = true;
          statusLabel.textContent = '';
        } else {
          const link = document.createElement('a');
          link.href = result.url;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          link.textContent = 'Open ttyd in a new tab ↗';
          statusLabel.replaceChildren(link);
        }
        return;
      }
      await new Promise(resolve => setTimeout(resolve, 2000));
    }
    throw new Error('Timed out waiting for the terminal.');
  } catch (error) {
    if (selectedSession === selection) statusLabel.textContent = error.message;
  } finally {
    if (!opened) tab?.close();
    selection.sharing = false;
  }
}
