'use strict';
// The Markdown agents write, as HTML. Everything is escaped first; only http(s) links become links.
const escapeHTML = text => String(text ?? '').replace(/[&<>"']/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch]));

function inline(text) {
  const slots = [];
  let safe = escapeHTML(text).replace(/`([^`]+)`/g, (_, code) => {slots.push('<code>' + code + '</code>'); return '\u0000' + (slots.length - 1) + '\u0000';});
  safe = safe.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  safe = safe.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>').replace(/(?<!\*)\*([^*\n]+)\*(?!\*)/g, '<em>$1</em>');
  return safe.replace(/\u0000(\d+)\u0000/g, (_, n) => slots[Number(n)]);
}

const tableCells = line => line.trim().replace(/^\|/, '').replace(/(?<!\\)\|$/, '').split(/(?<!\\)\|/).map(cell => cell.trim().replace(/\\\|/g, '|'));
// The table starting at `lines[at]` as {html, end}, or null. As on GitHub: a header row, a `---|:--:` row with as
// many cells, then rows until one has no `|`; short rows are filled up and extra cells dropped.
function table(lines, at) {
  if (!lines[at].includes('|') || !/^[\s|:-]+$/.test(lines[at + 1] || '')) return null;
  const head = tableCells(lines[at]), rule = tableCells(lines[at + 1]);
  if (rule.length !== head.length || !rule.every(cell => /^:?-+:?$/.test(cell))) return null;
  const align = rule.map(cell => (cell.endsWith(':') ? (cell.startsWith(':') ? ' class="center"' : ' class="right"') : ''));
  const row = (cells, tag) => '<tr>' + head.map((_, i) => '<' + tag + align[i] + '>' + inline(cells[i] || '') + '</' + tag + '>').join('') + '</tr>';
  let end = at + 2, body = '';
  while (end < lines.length && lines[end].includes('|')) body += row(tableCells(lines[end++]), 'td');
  return {html: '<div class="table-scroll"><table><thead>' + row(head, 'th') + '</thead><tbody>' + body + '</tbody></table></div>', end};
}

function markdown(text) {
  const lines = text.split('\n'), out = [];
  let code = null, codeLang = '', paragraph = [], list = '';
  const codeBlock = () => '<pre>' + (codeLang ? '<span class="code-language">' + escapeHTML(codeLang) + '</span>' : '') + '<code>' + escapeHTML(code.join('\n')) + '</code></pre>';
  const flush = () => {
    if (paragraph.length) {out.push('<p>' + paragraph.map(inline).join('<br>') + '</p>'); paragraph = [];}
    if (list) {out.push('</' + list + '>'); list = '';}
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = line.match(/^\s*(```+|~~~+)\s*(.*)$/);
    if (fence) {
      if (code !== null) {out.push(codeBlock()); code = null;} else {flush(); code = []; codeLang = fence[2];}
      continue;
    }
    if (code !== null) {code.push(line); continue;}
    if (!line.trim()) {flush(); continue;}
    const heading = line.match(/^(#{1,6})\s+(.+)$/), bullet = line.match(/^\s*(?:([-*+])|\d+[.)])\s+(.+)$/);
    const grid = table(lines, i);
    if (grid) {flush(); out.push(grid.html); i = grid.end - 1; continue;}
    if (heading) {flush(); const tag = 'h' + heading[1].length; out.push('<' + tag + '>' + inline(heading[2]) + '</' + tag + '>'); continue;}
    if (bullet) {
      const tag = bullet[1] ? 'ul' : 'ol';
      if (list !== tag) {flush(); list = tag; out.push('<' + tag + '>');}
      out.push('<li>' + inline(bullet[2]) + '</li>');
      continue;
    }
    if (line.startsWith('> ')) {flush(); out.push('<blockquote>' + inline(line.slice(2)) + '</blockquote>'); continue;}
    if (list) flush();
    paragraph.push(line);
  }
  flush();
  if (code !== null) out.push(codeBlock());
  return out.join('');
}
