// static/js/fast/md.js
//
// A small, safe Markdown renderer for the fast chat page. Everything is
// escaped first; only the constructs below become HTML, and links only for
// http(s), mailto, and same-origin paths. It also copes with a reply that is
// still streaming in (an unclosed code fence or <think> block).

export const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// Tool-call markup some models print in their text: the full app strips the
// same patterns (static/js/chatRenderer.js stripToolBlocks).
const TOOL_RES = [
  /\[TOOL_CALL\][\s\S]*?\[\/TOOL_CALL\]/gi,
  /```(?:web_search|read_file|write_file|create_document|edit_document|update_document|propose_plan)\s*\n[\s\S]*?```/gi,
  /<\s*[｜|]+\s*DSML\s*[｜|]+\s*tool_calls\s*>[\s\S]*?(?:<\s*\/\s*[｜|]+\s*DSML\s*[｜|]+\s*tool_calls\s*>|$)/gi,
  /<\s*\/?\s*[｜|]+\s*DSML\s*[｜|]+[^>]*>/gi,
  /<(?:[\w]+:)?(?:tool_call|function_call)>[\s\S]*?<\/(?:[\w]+:)?(?:tool_call|function_call)>/gi,
  /<invoke\s+name=['"][^'"]*['"]>[\s\S]*?<\/invoke>/gi,
];
export function stripTools(text) {
  let t = String(text || '');
  for (const re of TOOL_RES) t = t.replace(re, '');
  return t.replace(/\n{3,}/g, '\n\n');
}

function safeUrl(u) {
  u = String(u || '').trim();
  if (/^(https?:|mailto:)/i.test(u)) return u;
  if (/^\/(?!\/)/.test(u) || u.startsWith('#')) return u;
  return null;
}

function inline(s) {
  const slots = [];
  const keep = (html) => `\u0000${slots.push(html) - 1}\u0000`;
  // Code spans first: nothing inside them is Markdown.
  s = s.replace(/(`+)([^`]|[^`][\s\S]*?[^`])\1(?!`)/g, (_, __, c) => keep(`<code>${esc(c.trim() || c)}</code>`));
  // Images (same-origin only; the page's CSP blocks the rest anyway) and links.
  s = s.replace(/!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g, (m, alt, url) => {
    const u = safeUrl(url);
    return u && u.startsWith('/') ? keep(`<img src="${esc(u)}" alt="${esc(alt)}" loading="lazy">`) : m;
  });
  s = s.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g, (m, txt, url) => {
    const u = safeUrl(url);
    return u ? keep(`<a href="${esc(u)}" target="_blank" rel="noopener noreferrer">${inline(txt)}</a>`) : m;
  });
  s = s.replace(/<?(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"\]])>?/g, (m, url) => keep(
    `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(url)}</a>`));
  s = esc(s);
  s = s.replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, '<strong>$1</strong>')
    .replace(/__(?=\S)([\s\S]*?\S)__/g, '<strong>$1</strong>')
    .replace(/(^|[^*\w])\*(?=\S)([^*\n]*?\S)\*(?!\*)/g, '$1<em>$2</em>')
    .replace(/(^|[^_\w])_(?=\S)([^_\n]*?\S)_(?![_\w])/g, '$1<em>$2</em>')
    .replace(/~~(?=\S)([\s\S]*?\S)~~/g, '<del>$1</del>');
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => slots[+i]);
}

function codeBlock(lang, body) {
  const l = (lang || '').trim().split(/\s+/)[0].replace(/[^\w+#.-]/g, '').slice(0, 30);
  return `<div class="code"><div class="code-h"><span>${esc(l || 'code')}</span><button type="button" data-copy-code>Copy</button></div>`
    + `<pre><code${l ? ` class="language-${esc(l)}"` : ''}>${esc(body)}</code></pre></div>`;
}

const splitRow = (line) => line.trim().replace(/^\||\|$/g, '').split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, '|'));

/** Markdown to HTML (no <think> handling: see render()). */
export function md(src) {
  const lines = String(src || '').replace(/\r\n?/g, '\n').split('\n');
  const out = [];
  let para = [];
  const flush = () => { if (para.length) { out.push(`<p>${inline(para.join('\n')).replace(/\n/g, '<br>')}</p>`); para = []; } };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    let m;
    if ((m = /^\s{0,3}(`{3,}|~{3,})(.*)$/.exec(line))) {
      flush();
      const fence = m[1];
      const body = [];
      i++;
      while (i < lines.length && !new RegExp(`^\\s{0,3}${fence[0]}{${fence.length},}\\s*$`).test(lines[i])) body.push(lines[i++]);
      out.push(codeBlock(m[2], body.join('\n')));
      continue;
    }
    if (!line.trim()) { flush(); continue; }
    if ((m = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/.exec(line))) {
      flush();
      const n = Math.min(m[1].length + 1, 4);
      out.push(`<h${n}>${inline(m[2])}</h${n}>`);
      continue;
    }
    if (/^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(line)) { flush(); out.push('<hr>'); continue; }
    if (/^\s{0,3}>/.test(line)) {
      flush();
      const q = [];
      while (i < lines.length && /^\s{0,3}>/.test(lines[i])) q.push(lines[i++].replace(/^\s{0,3}>\s?/, ''));
      i--;
      out.push(`<blockquote>${md(q.join('\n'))}</blockquote>`);
      continue;
    }
    if (line.includes('|') && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(lines[i + 1])) {
      flush();
      const head = splitRow(line);
      const align = splitRow(lines[i + 1]).map((c) => (/^:-+:$/.test(c) ? 'center' : /-+:$/.test(c) ? 'right' : ''));
      const st = (j) => (align[j] ? ` style="text-align:${align[j]}"` : '');
      let html = '<table><thead><tr>' + head.map((c, j) => `<th${st(j)}>${inline(c)}</th>`).join('') + '</tr></thead><tbody>';
      i += 2;
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
        html += '<tr>' + splitRow(lines[i]).map((c, j) => `<td${st(j)}>${inline(c)}</td>`).join('') + '</tr>';
        i++;
      }
      i--;
      out.push(html + '</tbody></table>');
      continue;
    }
    if ((m = /^(\s*)([-*+]|\d{1,9}[.)])\s+/.exec(line))) {
      flush();
      const ordered = /\d/.test(m[2]);
      const base = m[1].length;
      const items = [];
      while (i < lines.length) {
        const l = lines[i];
        const im = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/.exec(l);
        if (im && im[1].length <= base + 1 && /\d/.test(im[2]) === ordered) { items.push([im[3]]); i++; continue; }
        if (items.length && l.trim() && (/^\s+/.test(l) || (!im && !/^\s{0,3}(#|>|```|~~~)/.test(l) && items[items.length - 1].length && lines[i - 1].trim()))) {
          items[items.length - 1].push(l.replace(new RegExp(`^\\s{0,${base + 4}}`), '')); i++; continue;
        }
        if (!l.trim() && i + 1 < lines.length && /^\s+([-*+]|\d{1,9}[.)])?\s*\S/.test(lines[i + 1]) && items.length) { items[items.length - 1].push(''); i++; continue; }
        break;
      }
      i--;
      const start = ordered ? parseInt(m[2], 10) : 1;
      const tag = ordered ? 'ol' : 'ul';
      out.push(`<${tag}${ordered && start !== 1 ? ` start="${start}"` : ''}>` + items.map((it) => {
        const [first, ...rest] = it;
        const task = /^\[([ xX])\]\s+/.exec(first);
        const head = task ? `<input type="checkbox" disabled${task[1] !== ' ' ? ' checked' : ''}> ${inline(first.slice(task[0].length))}` : inline(first);
        return `<li>${head}${rest.length ? md(rest.join('\n')) : ''}</li>`;
      }).join('') + `</${tag}>`);
      continue;
    }
    para.push(line);
  }
  flush();
  return out.join('');
}

// Other spellings of a thinking block, as the full app reads them
// (static/js/markdown.js normalizeThinkingMarkup): <thinking>, <thought>, and
// Gemma's <|channel>thought ... <channel|>. All become <think>.
export function normalizeThink(text) {
  let t = String(text || '');
  t = t.replace(/<(?:thinking|thought)(\s+[^>]*)?>/gi, (_m, attrs = '') => `<think${attrs || ''}>`)
    .replace(/<\/(?:thinking|thought)>/gi, '</think>');
  t = t.replace(/<\|channel>thought\s*\n?([\s\S]*?)(<channel\|>|$)\s*/gi, (_m, c = '', end = '') => {
    const th = String(c || '').trim();
    return th || !end ? `<think>${th}${end ? '</think>\n' : ''}` : '';
  });
  t = t.replace(/<\|channel>response\s*\n?/gi, '').replace(/<channel\|>/gi, '');
  // Blocks split across tags (one per round of reasoning) read as one.
  return t.replace(/<\/think>\s*<think(?:\s[^>]*)?>/gi, '\n\n');
}

/** A reply as HTML: tool markup stripped, <think> blocks as collapsible
 *  "Thinking" sections (open while the model is still thinking). */
export function render(text, { live = false } = {}) {
  let t = normalizeThink(stripTools(text));
  let html = '';
  const re = /<think(?:\s+time="([\d.]+)")?(?:\s[^>]*)?>([\s\S]*?)(<\/think>|$)/i;
  let m;
  while ((m = re.exec(t))) {
    const before = t.slice(0, m.index);
    if (before.trim()) html += md(before);
    const open = !m[3] && live;
    const label = open ? 'Thinking' : (m[1] ? `Thought for ${m[1]}s` : 'Thoughts');
    if (m[2].trim() || open) html += `<details class="think"${open ? ' open' : ''}><summary>${label}</summary><div class="md">${md(m[2])}</div></details>`;
    t = t.slice(m.index + m[0].length);
  }
  // A lone </think> (the opening tag went to the system prompt): what is before it is thinking.
  const close = t.search(/<\/think>/i);
  if (close >= 0) {
    const th = t.slice(0, close);
    if (th.trim()) html += `<details class="think"><summary>Thoughts</summary><div class="md">${md(th)}</div></details>`;
    t = t.slice(close + 8);
  }
  if (t.trim()) html += md(t);
  return html;
}

/** Plain text of a reply for the copy button: no tool markup, no thinking. */
export function plain(text) {
  return normalizeThink(stripTools(text)).replace(/<think(?:\s[^>]*)?>[\s\S]*?(<\/think>|$)/gi, '').replace(/^[\s\S]*?<\/think>/i, '').trim();
}
