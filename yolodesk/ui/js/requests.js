// Expanded full-command boxes stay open across periodic re-renders.
const openScripts = new Set();

function isPython(target) {
  return !!target && target.python_script != null;
}

// Tool label for the card head: inline `python3 -c` scripts show as Python.
// Canonical tool names (`run`, `read`, `edit`, `ask`, ...) keep the raw
// agent-specific tool name in the tooltip when it differs.
const SHELL_TOOL_NAMES = ['run', 'Bash', 'run_command'];
function toolLabel(req, target = req) {
  if (isPython(target)) return `<span class="pill python">Python</span>`;
  const shown = SHELL_TOOL_NAMES.includes(req.tool) ? 'run' : req.tool;
  const raw = req.raw_tool || (shown !== req.tool ? req.tool : '');
  const tip = raw && raw !== shown ? ` title="${esc(raw)}"` : '';
  return `<span${tip}>${esc(shown)}</span>`;
}

// Keep the full source in the DOM; CSS limits the visible preview.
function renderPythonScript(script) {
  return `<pre class="py-script">${markParents(esc(script))}</pre>`;
}

const PATH_ARG_KEYS = ['Path', 'file_path', 'path', 'TargetFile', 'DirectoryPath', 'SearchPath'];

function extractPathArg(args) {
  if (!args) return null;
  for (const key of PATH_ARG_KEYS) {
    const val = args[key];
    if (typeof val === 'string' && val.trim()) return val;
  }
  return null;
}

function callSummary(req) {
  const args = req.arguments || {};
  if (typeof args.command === 'string') {
    const label = req.tool === 'apply_patch' ? 'Copy patch' : 'Copy command';
    return { text: args.command, copyText: args.command, copyLabel: label };
  }
  if (typeof args.CommandLine === 'string') {
    return { text: args.CommandLine, copyText: args.CommandLine, copyLabel: 'Copy command' };
  }
  if (req.tool === 'web_search' || req.tool === 'search_web') {
    const doms = args.domain || (Array.isArray(args.allowed_domains) && args.allowed_domains.length ? args.allowed_domains.join(', ') : '');
    const d = doms ? `[${doms}] ` : '';
    const q = String(args.query || '');
    return { text: `${d}${q}`, copyText: q || `${d}${q}`, copyLabel: 'Copy query' };
  }
  if (req.tool === 'web_fetch') {
    const u = args.url || args.Url;
    if (typeof u === 'string' && u) return { text: u, copyText: u, copyLabel: 'Copy URL' };
  }
  if (req.tool === 'webrun') {
    const parts = [];
    for (const [op, items] of Object.entries(args)) {
      if (!Array.isArray(items)) continue;
      for (const it of items) {
        const o = it || {};
        const what = o.q != null ? o.q : (o.ref_id != null ? o.ref_id : JSON.stringify(o));
        parts.push(`${op}: ${what}${o.pattern != null ? ` [${o.pattern}]` : ''}`);
      }
    }
    const d = (req.domains || []).length ? `[${req.domains.join(', ')}${req.domains_unresolved ? ', ?' : ''}] ` : '';
    const text = d + parts.join('\n');
    return { text, copyText: text, copyLabel: 'Copy call' };
  }
  const p = extractPathArg(args);
  if (p !== null) {
    const s = args.StartLine;
    const e = args.EndLine;
    const pat = args.pattern || args.Query || args.Pattern;
    let text = (s || e) ? `${p} (L${s || 1}-${e || ''})` : p;
    if (typeof pat === 'string' && pat) text += ` [${pat}]`;
    return { text, copyText: p, copyLabel: 'Copy path' };
  }
  const json = JSON.stringify(args, null, 2);
  return { text: json, copyText: json, copyLabel: 'Copy args' };
}

function formatArgs(req) {
  return callSummary(req).text;
}

// In an escaped command, links `<(yscript get ID)` to the script in Rules, where it is
// listed for as long as it is accepted.
function linkScripts(html) {
  return html.replace(/&lt;\(yscript get ([0-9a-f]{6})\)/g, (text, id) => (state.scripts || []).some(s => s.id === id)
    ? `<a href="#rule-script-${id}" onclick="jumpToScript('${id}');return false;" title="Show the script in Rules">${text}</a>` : text);
}

// Marks `..` in the paths of escaped text, as it can lead out of the directory that a path
// seems to name. Ranges such as `main..topic` stay plain.
function markParents(html) {
  return html.replace(/(?<![\w.~^@*-])\.\.(?![\w.])/g, '<span class="parent-dir">..</span>');
}

// Body of a card: the script for Python, otherwise the formatted call.
// `meta` (history: wait and time) goes right-aligned on the copy-button line.
function renderCallBody(req, target, key, meta = '') {
  const info = target === req
    ? callSummary(req)
    : { text: target.command, copyText: target.command, copyLabel: 'Copy command' };
  // Use the full text for copying, including when the history preview is clipped.
  const command = `<pre class="call-cmd">${markParents(linkScripts(esc(info.text)))}</pre>`;
  // Inline code is part of the command; the code of a submitted script is not, so show both.
  const python = isPython(target);
  const body = (!python || target.tool === 'yscript' ? command : '') + (python ? renderPythonScript(target.python_script) : '');
  const rejected = target.appeal ? `<div class="meta">Rejected before the appeal: ${esc(target.appeal.reason)}</div>` : '';
  const buttons = [python
    ? copyBtn(key + '-py', 'Copy script', target.python_script)
    : copyBtn(key + '-cmd', info.copyLabel, info.copyText)];
  if (target !== req) buttons.push(copyBtn(key + '-full', 'Copy full command', formatArgs(req)));
  return rejected + body + `<div class="copy-bar">${buttons.join('')}${meta ? `<div class="meta copy-meta">${meta}</div>` : ''}</div>`;
}

// Texts behind the copy buttons, by key, so they stay out of the HTML attributes.
const copyTexts = new Map();

function copyBtn(key, label, text) {
  copyTexts.set(key, String(text));
  return `<button class="ghost copy-btn" onclick="copyText('${esc(key)}', this)">${esc(label)}</button>`;
}

async function copyText(key, btn) {
  await writeClipboard(copyTexts.get(key) || '');
  showButtonDone(btn, 'Copied');
}

// Confirms an action on its own button for a moment.
function showButtonDone(btn, doneLabel) {
  const label = btn.textContent;
  btn.textContent = doneLabel;
  btn.disabled = true;
  setTimeout(() => { btn.textContent = label; btn.disabled = false; }, 1200);
}

async function writeClipboard(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (e) {
    const ta = document.createElement('textarea');
    ta.value = text;
    // Outside an open modal dialog nothing can be selected.
    (document.querySelector('dialog[open]') || document.body).appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
  }
}
