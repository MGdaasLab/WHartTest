/**
 * 模型输出安全 HTML 子集解析器（WHTEST-1043，零依赖叶子模块）。
 *
 * 模型有时在回复里直接写 HTML（<br>、<b>、<table>…），此前被当纯文本原样展示。
 * 这里把 HTML 解析成「白名单标签 + 净化属性」的节点树，交由 ChatMarkdown 用
 * React.createElement 渲染——全程不使用 dangerouslySetInnerHTML，天然免疫 XSS：
 * - 标签白名单之外的元素一律拆壳（保留子节点）或连内容一起丢弃（script/style/iframe…）；
 * - 属性只保留极少量安全项（a[href] 仅限 http/https/站内相对路径、td/th 的 colspan/rowspan…），
 *   style/class/id/on* /src/srcset 等一律丢弃；
 * - 实体只解码安全集合，解码结果作为纯文本经 React 转义输出，不会二次解析成标签；
 * - 深度 / 节点数上限防御病态输出；未闭合标签在流式末尾自动收口。
 */

export interface HtmlTextNode {
  kind: 'text';
  text: string;
}

export interface HtmlElementNode {
  kind: 'element';
  tag: string;
  attrs: Record<string, string>;
  children: HtmlNode[];
}

export type HtmlNode = HtmlTextNode | HtmlElementNode;

/** 行内白名单标签。 */
const INLINE_TAGS = new Set([
  'a', 'abbr', 'b', 'bdi', 'bdo', 'br', 'cite', 'code', 'del', 'dfn', 'em', 'i', 'ins',
  'kbd', 'mark', 'q', 's', 'samp', 'small', 'span', 'strong', 'sub', 'sup', 'time', 'u', 'var', 'wbr',
]);

/** 块级白名单标签。 */
const BLOCK_TAGS = new Set([
  'article', 'blockquote', 'caption', 'dd', 'div', 'dl', 'dt', 'figcaption', 'figure', 'footer',
  'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'hr', 'li', 'ol', 'p', 'pre', 'section',
  'table', 'tbody', 'td', 'tfoot', 'th', 'thead', 'tr', 'ul',
]);

const VOID_TAGS = new Set(['br', 'hr', 'wbr']);

/** 连内容一起丢弃的危险标签（脚本 / 样式 / 外部资源 / 表单控件 / 原始文本元素）。 */
const DROP_CONTENT_TAGS = new Set([
  'script', 'style', 'iframe', 'object', 'embed', 'template', 'noscript', 'svg', 'math',
  'head', 'title', 'meta', 'link', 'base', 'frame', 'frameset', 'applet', 'input', 'button',
  'select', 'textarea', 'option', 'optgroup', 'form', 'canvas', 'audio', 'video', 'source',
  'track', 'param', 'dialog', 'slot', 'xmp', 'plaintext', 'listing',
]);

/** 开新标签时隐式收口的同类标签（近似 HTML 解析器的省略闭合规则）。 */
const IMPLICIT_CLOSE: Record<string, readonly string[]> = {
  p: ['p'],
  li: ['li'],
  dt: ['dt', 'dd'],
  dd: ['dt', 'dd'],
  td: ['td', 'th'],
  th: ['td', 'th'],
  tr: ['tr'],
  thead: ['thead', 'tbody', 'tfoot'],
  tbody: ['thead', 'tbody', 'tfoot'],
  tfoot: ['thead', 'tbody', 'tfoot'],
};

const MAX_DEPTH = 32;
const MAX_NODES = 4000;
const MAX_ATTR_LEN = 200;

export function isWhitelistedHtmlTag(tag: string): boolean {
  return INLINE_TAGS.has(tag) || BLOCK_TAGS.has(tag);
}

export function isBlockHtmlTag(tag: string): boolean {
  return BLOCK_TAGS.has(tag);
}

/** 与 ChatMarkdown.isSafeHref 同口径：仅 http/https 与站内相对路径。 */
export function isSafeHtmlHref(url: string): boolean {
  const trimmed = url.trim();
  if (!trimmed) return false;
  if (trimmed.startsWith('/')) return true;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

const NAMED_ENTITIES: Record<string, string> = {
  amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0',
  ensp: '\u2002', emsp: '\u2003', thinsp: '\u2009', copy: '\u00a9', reg: '\u00ae',
  trade: '\u2122', hellip: '\u2026', mdash: '\u2014', ndash: '\u2013', lsquo: '\u2018',
  rsquo: '\u2019', ldquo: '\u201c', rdquo: '\u201d', laquo: '\u00ab', raquo: '\u00bb',
  middot: '\u00b7', bull: '\u2022', deg: '\u00b0', plusmn: '\u00b1', times: '\u00d7',
  divide: '\u00f7', ne: '\u2260', le: '\u2264', ge: '\u2265', larr: '\u2190', rarr: '\u2192',
  harr: '\u2194', check: '\u2713', cross: '\u2717', star: '\u2605',
};

function decodeCodePoint(raw: string, hex: boolean): string | null {
  const code = Number.parseInt(raw, hex ? 16 : 10);
  if (!Number.isFinite(code) || code <= 0 || code > 0x10ffff) return null;
  if (code >= 0xd800 && code <= 0xdfff) return null;
  try {
    return String.fromCodePoint(code);
  } catch {
    return null;
  }
}

/** 只解码安全实体集合；未知实体原样保留（输出仍经 React 转义）。 */
export function decodeHtmlEntities(text: string): string {
  if (!text.includes('&')) return text;
  return text.replace(/&(#x[0-9a-fA-F]+|#[0-9]+|[a-zA-Z][a-zA-Z0-9]*);/g, (whole, body: string) => {
    if (body.startsWith('#x') || body.startsWith('#X')) {
      return decodeCodePoint(body.slice(2), true) ?? whole;
    }
    if (body.startsWith('#')) {
      return decodeCodePoint(body.slice(1), false) ?? whole;
    }
    const named = NAMED_ENTITIES[body.toLowerCase()];
    return named ?? whole;
  });
}

interface ParsedTag {
  tag: string;
  attrs: Record<string, string>;
  isClose: boolean;
  selfClose: boolean;
  end: number;
}

function parseAttrs(raw: string): Record<string, string> {
  const out: Record<string, string> = {};
  const pattern = /([a-zA-Z_:][-a-zA-Z0-9_:.]*)(?:\s*=\s*("([^"]*)"|'([^']*)'|([^\s"'=<>\`]+)))?/g;
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(raw)) !== null) {
    const name = match[1].toLowerCase();
    const value = match[3] ?? match[4] ?? match[5] ?? '';
    if (!(name in out)) out[name] = decodeHtmlEntities(value);
  }
  return out;
}

/** 在 lt 位置解析一个标签；不是合法标签（如 "a < b"）返回 null。 */
function parseTagAt(input: string, lt: number): ParsedTag | null {
  let i = lt + 1;
  const isClose = input[i] === '/';
  if (isClose) i += 1;
  const nameMatch = /^[a-zA-Z][a-zA-Z0-9-]*/.exec(input.slice(i, i + 64));
  if (!nameMatch) return null;
  const tag = nameMatch[0].toLowerCase();
  i += nameMatch[0].length;
  const attrStart = i;
  let quote: string | null = null;
  while (i < input.length) {
    const ch = input[i];
    if (quote) {
      if (ch === quote) quote = null;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === '>') {
      break;
    }
    i += 1;
  }
  if (i >= input.length) return null;
  const attrRaw = input.slice(attrStart, i);
  const selfClose = attrRaw.trimEnd().endsWith('/');
  return { tag, attrs: parseAttrs(attrRaw), isClose, selfClose, end: i + 1 };
}

/** 按标签白名单净化属性：只留安全项，其余（style、class、id、on* 事件、src 等）全部丢弃。 */
export function sanitizeHtmlAttrs(tag: string, attrs: Record<string, string>): Record<string, string> {
  const out: Record<string, string> = {};
  const cap = (value: string) => value.slice(0, MAX_ATTR_LEN);
  if (tag === 'a') {
    const href = (attrs.href ?? '').trim();
    if (isSafeHtmlHref(href)) out.href = cap(href);
    if (attrs.title) out.title = cap(attrs.title);
  } else if (tag === 'abbr') {
    if (attrs.title) out.title = cap(attrs.title);
  } else if (tag === 'time') {
    if (attrs.datetime) out.datetime = cap(attrs.datetime);
  } else if (tag === 'td' || tag === 'th') {
    for (const key of ['colspan', 'rowspan'] as const) {
      const num = Number.parseInt(attrs[key] ?? '', 10);
      if (Number.isFinite(num) && num >= 1 && num <= 1000) out[key] = String(num);
    }
  } else if (tag === 'ol') {
    const start = Number.parseInt(attrs.start ?? '', 10);
    if (Number.isFinite(start) && Math.abs(start) <= 1000000) out.start = String(start);
    if (attrs.type && ['1', 'a', 'A', 'i', 'I'].includes(attrs.type)) out.type = attrs.type;
  }
  return out;
}

/** 跳过危险标签及其内容（同名嵌套计数；script/style 内容按原始文本处理）。 */
function skipDangerousContent(input: string, from: number, tag: string): number {
  const pattern = new RegExp(`<(/?)${tag}(?:\\s[^>]*)?>`, 'gi');
  pattern.lastIndex = from;
  let depth = 1;
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(input)) !== null) {
    depth += match[1] ? -1 : 1;
    if (depth <= 0) return pattern.lastIndex;
  }
  return input.length;
}

/**
 * 把 HTML 片段解析成安全节点树。未闭合标签自动收口（流式友好），
 * 不匹配的闭合标签忽略，白名单外标签拆壳保留子节点。
 */
export function parseSafeHtml(input: string): HtmlNode[] {
  const root: HtmlElementNode = { kind: 'element', tag: '#root', attrs: {}, children: [] };
  const stack: HtmlElementNode[] = [root];
  let i = 0;
  let textStart = 0;
  let nodeCount = 0;

  const current = () => stack[stack.length - 1];
  const flushText = (end: number) => {
    if (end <= textStart) return;
    const decoded = decodeHtmlEntities(input.slice(textStart, end));
    if (decoded) {
      current().children.push({ kind: 'text', text: decoded });
      nodeCount += 1;
    }
  };
  const closeTo = (tag: string) => {
    for (let k = stack.length - 1; k > 0; k -= 1) {
      if (stack[k].tag === tag) {
        stack.length = k;
        return true;
      }
    }
    return false;
  };

  while (i < input.length && nodeCount < MAX_NODES) {
    const lt = input.indexOf('<', i);
    if (lt < 0) break;
    // 注释 / doctype / 处理指令：整段跳过，不输出。
    if (input.startsWith('<!--', lt)) {
      flushText(lt);
      const end = input.indexOf('-->', lt + 4);
      i = end < 0 ? input.length : end + 3;
      textStart = i;
      continue;
    }
    if (input.startsWith('<!', lt) || input.startsWith('<?', lt)) {
      flushText(lt);
      const end = input.indexOf('>', lt + 2);
      i = end < 0 ? input.length : end + 1;
      textStart = i;
      continue;
    }
    const parsed = parseTagAt(input, lt);
    if (!parsed) {
      i = lt + 1;
      continue;
    }
    flushText(lt);
    const { tag } = parsed;
    if (parsed.isClose) {
      closeTo(tag);
    } else if (DROP_CONTENT_TAGS.has(tag)) {
      i = skipDangerousContent(input, parsed.end, tag);
      textStart = i;
      continue;
    } else if (isWhitelistedHtmlTag(tag)) {
      const implicit = IMPLICIT_CLOSE[tag];
      if (implicit) {
        while (stack.length > 1 && implicit.includes(current().tag)) stack.pop();
      }
      const element: HtmlElementNode = {
        kind: 'element',
        tag,
        attrs: sanitizeHtmlAttrs(tag, parsed.attrs),
        children: [],
      };
      current().children.push(element);
      nodeCount += 1;
      if (!VOID_TAGS.has(tag) && !parsed.selfClose && stack.length < MAX_DEPTH) {
        stack.push(element);
      }
    }
    // 白名单外且非危险标签：拆壳——不建节点，子节点自然落到当前父节点。
    i = parsed.end;
    textStart = i;
  }
  flushText(input.length);
  return root.children;
}


/**
 * 从 lt 位置匹配一个行内 HTML 元素（供 Markdown 行内渲染逐段消费）。
 * 返回节点与消费终点；危险标签返回 node=null（连内容跳过）；
 * 非白名单且非危险标签返回 null（交回 Markdown 当纯文本）。
 * 未闭合时消费到串尾（流式友好）。
 */
export function matchHtmlElementAt(
  input: string,
  lt: number,
): { node: HtmlElementNode | null; end: number } | null {
  const parsed = parseTagAt(input, lt);
  if (!parsed || parsed.isClose) return null;
  const { tag } = parsed;
  if (DROP_CONTENT_TAGS.has(tag)) {
    return { node: null, end: skipDangerousContent(input, parsed.end, tag) };
  }
  if (!isWhitelistedHtmlTag(tag)) return null;
  const element: HtmlElementNode = {
    kind: 'element',
    tag,
    attrs: sanitizeHtmlAttrs(tag, parsed.attrs),
    children: [],
  };
  if (VOID_TAGS.has(tag) || parsed.selfClose) return { node: element, end: parsed.end };
  const innerStart = parsed.end;
  let i = parsed.end;
  let depth = 1;
  while (i < input.length) {
    const next = input.indexOf('<', i);
    if (next < 0) {
      i = input.length;
      break;
    }
    const p = parseTagAt(input, next);
    if (!p) {
      i = next + 1;
      continue;
    }
    if (p.tag === tag) {
      if (p.isClose) {
        depth -= 1;
        if (depth === 0) {
          element.children = parseSafeHtml(input.slice(innerStart, next));
          return { node: element, end: p.end };
        }
      } else if (!p.selfClose && !VOID_TAGS.has(p.tag)) {
        depth += 1;
      }
    }
    i = p.end;
  }
  element.children = parseSafeHtml(input.slice(innerStart));
  return { node: element, end: input.length };
}

/** 收集节点树里的纯文本（供复制 / 摘要等场景）。 */
export function htmlNodesToText(nodes: readonly HtmlNode[]): string {
  let out = '';
  for (const node of nodes) {
    if (node.kind === 'text') out += node.text;
    else {
      if (node.tag === 'br') out += '\n';
      out += htmlNodesToText(node.children);
      if (node.tag === 'p' || node.tag === 'div' || node.tag === 'li' || node.tag === 'tr') out += '\n';
    }
  }
  return out;
}
