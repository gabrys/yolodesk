// Files the open session shares with the user; the agent lists them with each terminal frame.
function sessionAttachments() {
  return selectedSession?.attachments?.files || [];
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

// The file shown in the dialog: its request, and the object URL of its content.
let attachmentView = null;

function endAttachmentView() {
  attachmentView?.controller.abort();
  if (attachmentView?.url) URL.revokeObjectURL(attachmentView.url);
  attachmentView = null;
}

function showAttachmentDialog(title, body, actions = '') {
  const dialog = document.getElementById('attachments-dialog');
  dialog.innerHTML = `
    <h2 id=\"attachments-title\">${esc(title)}</h2>
    <div class=\"attachment-body\">${body}</div>
    <div class=\"vm-actions\">${actions}
      <button type=\"button\" class=\"ghost\" onclick="this.closest('dialog').close()">Close</button>
    </div>`;
  if (!dialog.open) dialog.showModal();
  return dialog;
}

function fmtFileSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  return bytes < 1024 * 1024 ? `${Math.round(bytes / 1024)} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function openAttachments() {
  endAttachmentView();
  const items = sessionAttachments().map(file => `
    <button type=\"button\" class=\"attachment-item\" data-name=\"${esc(file.name)}\" onclick=\"openAttachment(this.dataset.name)\">
      <span>${esc(file.name)}</span>
      <small>${fmtFileSize(file.size)} · ${esc(fmtHumanTime(file.modified * 1000))}</small>
    </button>`).join('');
  showAttachmentDialog('Attachments', items || `<p class=\"meta\">No attachments.</p>`);
}

async function openAttachment(name) {
  const attachments = selectedSession?.attachments;
  if (!attachments) return;
  endAttachmentView();
  const view = attachmentView = { controller: new AbortController(), url: null };
  const dialog = showAttachmentDialog(name, `<p class=\"meta\" role=\"status\">Loading…</p>`,
    `<button type=\"button\" class=\"ghost\" onclick=\"openAttachments()\">All files</button>`);
  const body = dialog.querySelector('.attachment-body');
  const showText = (tag, className, text) => {
    const element = document.createElement(tag);
    element.className = className;
    element.textContent = text;
    body.replaceChildren(element);
  };
  try {
    const query = new URLSearchParams({ session_id: attachments.session_id, hostname: attachments.hostname, name });
    const response = await fetch('/api/ui/sessions/attachment?' + query, { signal: view.controller.signal });
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      throw new Error(result.error || `Could not open the file (HTTP ${response.status}).`);
    }
    const blob = await response.blob();
    const text = blob.type.startsWith('text/') ? await blob.text() : null;
    if (attachmentView !== view) return;
    view.url = URL.createObjectURL(blob);
    if (text !== null) {
      showText('pre', '', text);
    } else if (blob.type.startsWith('image/')) {
      // An image element never runs the scripts of an SVG.
      const image = document.createElement('img');
      image.alt = name;
      image.onerror = () => showText('p', 'dialog-error', 'This image cannot be displayed.');
      image.src = view.url;
      body.replaceChildren(image);
    } else {
      showText('p', 'meta', IN_APP ? 'This file has no preview. Open Yolodesk in a browser to download it.'
        : 'This file has no preview, but you can download it.');
    }
    if (!IN_APP) {
      const link = document.createElement('a');
      link.href = view.url;
      link.download = name;
      link.textContent = 'Download';
      dialog.querySelector('.vm-actions').prepend(link);
    }
  } catch (error) {
    if (attachmentView === view) showText('p', 'dialog-error', error.message);
  }
}
