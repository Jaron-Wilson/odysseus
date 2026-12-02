// static/js/fast/files.js
//
// Documents attached on the fast chat page. They go up through the full
// app's /api/upload and their ids ride along with the message as
// `attachments`, so the server reads them the same way it does for the full
// app (src/chat_handler.py preprocess_message, src/document_processor.py
// build_user_content): the owner is checked, the text is pulled out (pypdf,
// markitdown for Office and EPUB, plain read for text) and put in the
// message, capped with a note saying where it was cut. Nothing is indexed.

/** The composer's limits: the full app's (static/js/fileHandler.js, src/upload_limits.py). */
export const MAX_FILES = 10;
export const MAX_BYTES = 10 * 1024 * 1024;

/** Documents the server turns into text (UploadHandler.is_document_file). */
export const DOC_EXTS = [
  '.pdf', '.docx', '.xlsx', '.xls', '.pptx', '.epub',
  '.txt', '.md', '.csv', '.json', '.log', '.xml', '.yml', '.yaml', '.html', '.htm', '.css',
  '.py', '.ts', '.tsx', '.jsx', '.sql', '.c', '.cpp', '.h', '.java', '.go', '.rs', '.rb', '.php', '.nix',
];
export const ACCEPT = DOC_EXTS.join(',');

export function extOf(name) {
  const m = /\.[^./\\]+$/.exec(String(name || '').toLowerCase());
  return m ? m[0] : '';
}

export const isDoc = (name) => DOC_EXTS.includes(extOf(name));

export function sizeLabel(n) {
  n = Number(n) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

/**
 * Add picked or dropped files to the ones already waiting. Returns the new
 * list and the reasons any were left out (wrong type, too big, too many,
 * already there).
 */
export function pick(current, incoming) {
  const files = [...(current || [])];
  const skipped = [];
  for (const f of incoming || []) {
    if (!f || !f.name) continue;
    if (!isDoc(f.name)) { skipped.push(`${f.name}: not a document this page reads`); continue; }
    if (f.size > MAX_BYTES) { skipped.push(`${f.name}: over ${sizeLabel(MAX_BYTES)}`); continue; }
    if (files.some((x) => x.name === f.name && x.size === f.size)) continue;
    if (files.length >= MAX_FILES) { skipped.push(`at most ${MAX_FILES} files`); break; }
    files.push(f);
  }
  return { files, skipped };
}

/** A file chip: the name, its size, and (while composing) a remove button. */
export function chip(f, onRemove) {
  const el = document.createElement('span');
  el.className = 'fchip';
  el.title = f.name;
  const n = document.createElement('span');
  n.className = 'fname';
  n.textContent = f.name;
  el.appendChild(n);
  if (f.size) {
    const s = document.createElement('small');
    s.textContent = sizeLabel(f.size);
    el.appendChild(s);
  }
  if (onRemove) {
    const x = document.createElement('button');
    x.type = 'button';
    x.textContent = '×';
    x.title = `Remove ${f.name}`;
    x.setAttribute('aria-label', `Remove ${f.name}`);
    x.addEventListener('click', onRemove);
    el.appendChild(x);
  }
  return el;
}
