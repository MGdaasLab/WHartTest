import { escapeHtml as esc } from './format';

export function renderSafeMarkdown(rawText: unknown): string {
  const src = String(rawText || '').replace(/\r\n/g, '\n').trim();
  if (!src) return '';
  const lines = src.split('\n');
  const out: string[] = [];
  let i = 0;
  const isTableSep = (ln: string) => /^\|\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?$/.test(ln.trim());
  const parseCells = (ln: string): string[] =>
    ln
      .trim()
      .replace(/^\|/, '')
      .replace(/\|$/, '')
      .split(/(?<!\\)\|/)
      .map((c: string) => c.replace(/\\\|/g, '|').trim());

  while (i < lines.length) {
    const line = lines[i].trim();
    if (!line) {
      i += 1;
      continue;
    }
    // Embedded plugin-media image
    const imgM = line.match(/^!\[([^\]]*)\]\(plugin-media:\/\/([0-9a-f]{64})\)$/i);
    if (imgM) {
      const alt = imgM[1] || 'image';
      const sha = imgM[2].toLowerCase();
      out.push(
        `<figure class="md-figure"><img class="md-img" data-media-sha="${esc(sha)}" alt="${esc(alt)}" loading="lazy"><figcaption class="md-cap">${esc(alt)}</figcaption></figure>`,
      );
      i += 1;
      continue;
    }
    // ATX Heading
    const hM = line.match(/^(#{1,6})\s+(.+?)\s*#*$/);
    if (hM) {
      const lvl = Math.min(6, Math.max(1, hM[1].length));
      out.push(`<div class="md-h md-h-${lvl}">${esc(hM[2])}</div>`);
      i += 1;
      continue;
    }
    // Markdown Table
    if (line.startsWith('|') && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      const header = parseCells(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(parseCells(lines[i]));
        i += 1;
      }
      const isKvTable = header.length === 2 && rows.length >= 2 && !/^(?:序号|编号|名称|字段|名词)$/.test(header[0]) ? false : header.length === 2 && rows.length >= 2;
      if (isKvTable && header[0] === '名称') {
        const allRows = [header, ...rows];
        const trs = allRows
          .map(
            (r: string[]) =>
              `<tr><th scope="row" class="md-kv-k">${esc(r[0] || '')}</th><td>${esc(r[1] || '')}</td></tr>`,
          )
          .join('');
        out.push(`<div class="md-table-wrap"><table class="md-table md-table--kv"><tbody>${trs}</tbody></table></div>`);
      } else {
        const ths = header.map((h: string) => `<th>${esc(h)}</th>`).join('');
        const trs = rows
          .map((r: string[]) => `<tr>${header.map((_h: string, ci: number) => `<td>${esc(r[ci] || '')}</td>`).join('')}</tr>`)
          .join('');
        out.push(
          `<div class="md-table-wrap"><table class="md-table"><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`,
        );
      }
      continue;
    }
    // Bullet list
    if (/^(?:[-*+•▪●])\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length) {
        const bm = lines[i].trim().match(/^(?:[-*+•▪●])\s+(.+)$/);
        if (!bm) break;
        items.push(`<li>${esc(bm[1])}</li>`);
        i += 1;
      }
      out.push(`<ul class="md-list">${items.join('')}</ul>`);
      continue;
    }
    // Plain paragraph
    const para: string[] = [];
    while (i < lines.length) {
      const cur = lines[i].trim();
      if (
        !cur ||
        /^#{1,6}\s+/.test(cur) ||
        /^!\[[^\]]*\]\(plugin-media:\/\//i.test(cur) ||
        /^(?:[-*+•▪●])\s+/.test(cur) ||
        (cur.startsWith('|') && i + 1 < lines.length && isTableSep(lines[i + 1]))
      ) {
        break;
      }
      para.push(esc(cur));
      i += 1;
    }
    if (para.length) out.push(`<p class="md-p">${para.join('<br>')}</p>`);
  }
  return `<div class="md-body">${out.join('')}</div>`;
}
