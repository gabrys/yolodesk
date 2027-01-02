const ATTACHMENT_ORDER = new Intl.Collator(undefined, { numeric: true });

// Files the open session shares with the user, by name; the agent lists the newest with each terminal frame.
function sessionAttachments() {
  return [...(selectedSession?.attachments?.files || [])].sort((a, b) => ATTACHMENT_ORDER.compare(a.name, b.name));
}

function updateAttachmentsButton() {
  const button = document.getElementById('session-attachments');
  if (!button) return;
  const count = sessionAttachments().length;
  button.hidden = !count;
  button.querySelector('span').textContent = count;
  button.title = `Attachments (${count})`;
  button.setAttribute('aria-label', button.title);
}

// Links `attachments/NAME`, alone or at the end of a longer path, when the session has that file.
const ATTACHMENT_PATH = /(?:[~\p{L}\p{N}_.\/-]*\/)?attachments\/([\p{L}\p{N}_.-]*[\p{L}\p{N}_-])/gu;

function attachmentLinks(terminal, y) {
  const line = terminal.buffer.active.getLine(y - 1);
  if (!line) return [];
  let text = '';
  const columns = [];  // of each UTF-16 unit of the text, as wide characters take two cells
  for (let x = 0; x < line.length; x++) {
    const cell = line.getCell(x);
    if (!cell.getWidth()) continue;
    const chars = cell.getChars() || ' ';
    for (let i = 0; i < chars.length; i++) columns.push(x + 1);
    text += chars;
  }
  const names = new Set(sessionAttachments().map(file => file.name));
  return [...text.matchAll(ATTACHMENT_PATH)].filter(match => names.has(match[1])).map(match => ({
    text: match[0],
    range: { start: { x: columns[match.index], y }, end: { x: columns[match.index + match[0].length - 1], y } },
    activate: () => openAttachment(match[1]),
  }));
}

const ATTACHMENT_GALLERY_PREF_KEY = 'yolodesk.attachments.gallery';
// Same as IMAGE_TYPES in yolodesk_server/files.py.
const ATTACHMENT_IMAGE = /\.(png|jpe?g|gif|webp|svg)$/i;

// What the dialog shows, a file or the gallery: its requests, and the object URL of the file's content.
let attachmentView = null;
// Loaded images, { blob, url } by attachmentKey(), kept while the dialog is open.
const attachmentImages = new Map();

function attachmentKey(file) {
  return JSON.stringify([selectedSession?.attachments?.session_id, file.name, file.size, file.modified]);
}

function keepAttachmentImage(file, blob) {
  const key = attachmentKey(file);
  if (!attachmentImages.has(key)) attachmentImages.set(key, { blob, url: URL.createObjectURL(blob) });
  return attachmentImages.get(key);
}

// Previous and next file, in the order of the list.
function renderAttachmentSteps(name) {
  const files = sessionAttachments();
  const index = files.findIndex(file => file.name === name);
  if (index < 0 || files.length < 2) return '';
  const button = (step, label, sign) => `<button type="button" class="ghost" data-step="${step}"
    onclick="stepAttachment(${step})" title="${label}" aria-label="${label}"${files[index + step] ? '' : ' disabled'}>${sign}</button>`;
  return `<div class="attachment-steps">${button(-1, 'Previous file', '‹')}
    <span>${index + 1} / ${files.length}</span>${button(1, 'Next file', '›')}</div>`;
}

function stepAttachment(step) {
  const files = sessionAttachments();
  const index = files.findIndex(file => file.name === attachmentView?.name);
  const file = index < 0 ? null : files[index + step];
  if (!file) return;
  openAttachment(file.name);
  // The dialog was drawn anew; at either end only the other button can take the focus.
  const steps = document.querySelector('#attachments-dialog .attachment-steps');
  (steps?.querySelector(`[data-step="${step}"]:enabled`) || steps?.querySelector('button:enabled'))?.focus();
}

document.addEventListener('keydown', event => {
  const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
  if (!step || !attachmentView?.name || event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
  event.preventDefault();
  stepAttachment(step);
});

function endAttachmentView() {
  attachmentView?.controller.abort();
  attachmentView?.observer?.disconnect();
  if (attachmentView?.url) URL.revokeObjectURL(attachmentView.url);
  attachmentView = null;
}

function closeAttachments() {
  endAttachmentView();
  for (const image of attachmentImages.values()) URL.revokeObjectURL(image.url);
  attachmentImages.clear();
}

function showAttachmentDialog(title, body, { tools = '', gallery = false, preview = false, image = false } = {}) {
  const dialog = document.getElementById('attachments-dialog');
  dialog.classList.toggle('attachments-preview', preview);
  dialog.classList.toggle('attachments-image', image);
  dialog.classList.toggle('attachments-gallery', gallery);
  dialog.innerHTML = `
    <div class="attachments-head">
      ${preview ? `<button type="button" class="ghost attachments-back" onclick="openAttachments()"
        title="All files" aria-label="All files">‹</button>` : ''}
      <h2 id="attachments-title" title="${esc(title)}">${esc(title)}</h2>${tools}
      <button type="button" class="attachments-close" onclick="this.closest('dialog').close()"
        title="Close" aria-label="Close">×</button>
    </div>
    <div class="attachment-body">${body}</div>`;
  if (!dialog.open) dialog.showModal();
  return dialog;
}

async function fetchAttachment(attachments, name, signal) {
  const query = new URLSearchParams({ session_id: attachments.session_id, hostname: attachments.hostname, name });
  const response = await fetch('/api/ui/sessions/attachment?' + query, { signal });
  if (!response.ok) {
    const result = await response.json().catch(() => ({}));
    throw new Error(result.error || `Could not open the file (HTTP ${response.status}).`);
  }
  return response.blob();
}

function fmtFileSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  return bytes < 1024 * 1024 ? `${Math.round(bytes / 1024)} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function openAttachments() {
  endAttachmentView();
  const files = sessionAttachments();
  const gallery = prefGet(ATTACHMENT_GALLERY_PREF_KEY) === '1';
  const items = files.map(file => {
    const icon = ATTACHMENT_IMAGE.test(file.name) ? ICON_IMAGE : ICON_FILE;
    return `
    <button type="button" class="${gallery ? 'attachment-tile' : 'attachment-item'}" data-name="${esc(file.name)}" onclick="openAttachment(this.dataset.name)">
      ${gallery ? `<span class="attachment-thumb">${icon}</span>` : icon}${renderMessageFileName(file.name)}
      <small>${fmtFileSize(file.size)} · ${esc(fmtHumanTime(file.modified * 1000))}</small>
    </button>`;
  }).join('');
  const label = gallery ? 'Show list' : 'Show gallery';
  const dialog = showAttachmentDialog('Attachments', items || '<p class="meta">No attachments.</p>', {
    gallery: gallery && files.length > 0,
    tools: files.length ? `<button type="button" class="ghost icon-btn session-grid-open" onclick="toggleAttachmentGallery()"
      title="${label}" aria-label="${label}" aria-pressed="${gallery}">${ICON_GRID}</button>` : '',
  });
  if (gallery) loadAttachmentThumbs(dialog, files);
}

function toggleAttachmentGallery() {
  prefSet(ATTACHMENT_GALLERY_PREF_KEY, prefGet(ATTACHMENT_GALLERY_PREF_KEY) === '1' ? '' : '1');
  openAttachments();
  document.querySelector('#attachments-dialog .session-grid-open')?.focus();
}

// Loads the images scrolled into view, one at a time: each comes whole from the agent's machine.
// An image that cannot be loaded keeps its icon.
function loadAttachmentThumbs(dialog, files) {
  const { attachments } = selectedSession;
  const view = attachmentView = { controller: new AbortController(), url: null };
  const visible = new Set();
  let loading = false;
  const show = (tile, { url }) => {
    const image = document.createElement('img');
    image.alt = '';
    image.onload = () => tile.querySelector('.attachment-thumb').replaceChildren(image);
    image.src = url;
  };
  const load = async () => {
    if (loading) return;
    loading = true;
    while (visible.size && attachmentView === view) {
      const [tile] = visible;
      visible.delete(tile);
      view.observer.unobserve(tile);
      const file = files.find(item => item.name === tile.dataset.name);
      try {
        const blob = await fetchAttachment(attachments, file.name, view.controller.signal);
        if (attachmentView !== view) return;
        show(tile, keepAttachmentImage(file, blob));
      } catch (e) {}
    }
    loading = false;
  };
  view.observer = new IntersectionObserver(entries => {
    for (const { target, isIntersecting } of entries) {
      if (isIntersecting) visible.add(target);
      else visible.delete(target);
    }
    load();
  }, { root: dialog });
  for (const tile of dialog.querySelectorAll('.attachment-tile')) {
    const file = files.find(item => item.name === tile.dataset.name);
    if (!ATTACHMENT_IMAGE.test(file.name)) continue;
    const loaded = attachmentImages.get(attachmentKey(file));
    if (loaded) show(tile, loaded);
    else view.observer.observe(tile);
  }
}

async function openAttachment(name) {
  const attachments = selectedSession?.attachments;
  if (!attachments) return;
  endAttachmentView();
  const view = attachmentView = { controller: new AbortController(), url: null, name };
  const isImage = ATTACHMENT_IMAGE.test(name);
  const previousHeight = document.querySelector('#attachments-dialog[open].attachments-preview .attachment-body')?.offsetHeight;
  const dialog = showAttachmentDialog(name, `<p class=\"meta\" role=\"status\">Loading…</p>`, {
    preview: true,
    image: isImage,
    tools: renderAttachmentSteps(name),
  });
  const body = dialog.querySelector('.attachment-body');
  // Keeps the height of the previous file until the image loads, so that the dialog does not flicker.
  if (isImage && previousHeight) body.style.minHeight = previousHeight + 'px';
  const showText = (tag, className, text) => {
    body.style.minHeight = '';
    const element = document.createElement(tag);
    element.className = className;
    element.textContent = text;
    body.replaceChildren(element);
  };
  try {
    const file = sessionAttachments().find(item => item.name === name);
    const blob = (file && attachmentImages.get(attachmentKey(file))?.blob)
      || await fetchAttachment(attachments, name, view.controller.signal);
    const text = blob.type.startsWith('text/') ? await blob.text() : null;
    if (attachmentView !== view) return;
    view.url = URL.createObjectURL(blob);
    if (file && blob.type.startsWith('image/')) keepAttachmentImage(file, blob);
    if (text !== null) {
      showText('pre', '', text);
    } else if (blob.type.startsWith('image/')) {
      // An image element never runs the scripts of an SVG.
      const image = document.createElement('img');
      image.alt = name;
      image.onload = () => { body.style.minHeight = ''; };
      image.onerror = () => showText('p', 'dialog-error', 'This image cannot be displayed.');
      image.src = view.url;
      body.replaceChildren(image);
    } else {
      showText('p', 'meta', IN_APP ? 'This file has no preview. Open Yolodesk in a browser to download it.'
        : 'This file has no preview.');
    }
    // The browser can save an image by itself. The app cannot download files.
    if (!IN_APP && !blob.type.startsWith('image/')) {
      const link = document.createElement('a');
      link.href = view.url;
      link.download = name;
      link.className = 'attachment-download';
      link.textContent = 'Download';
      // Above a text, which may be long; under the note that there is no preview.
      if (text !== null) body.prepend(link);
      else body.append(link);
    }
  } catch (error) {
    if (attachmentView === view) showText('p', 'dialog-error', error.message);
  }
}
