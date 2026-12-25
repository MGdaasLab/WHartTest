/**
 * 轻量、安全、流式友好的 Markdown 渲染器（纯 React JSX，无 dangerouslySetInnerHTML）。
 * 支持标题、段落、加粗/斜体/删除线、行内代码、围栏代码块（含一键复制）、引用、
 * 有序/无序列表、分割线、表格与安全链接。
 */
import React, { useState } from 'react';
import { useTheme } from '../../host';
import { copyText } from '../../lib/clipboard';
import {
  isBlockHtmlTag,
  matchHtmlElementAt,
  parseSafeHtml,
  type HtmlNode,
} from './chatHtml';
import { Button } from 'antd';


function isSafeHref(url: string): boolean {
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

/** 收集 HTML 子树的原始文本（code/pre 等保留字面量，不做 Markdown 二次解析）。 */
function collectLiteralText(nodes: readonly HtmlNode[]): string {
  let out = '';
  for (const node of nodes) {
    if (node.kind === 'text') out += node.text;
    else if (node.tag === 'br') out += '\n';
    else out += collectLiteralText(node.children);
  }
  return out;
}

const LITERAL_TEXT_TAGS = new Set(['code', 'pre', 'kbd', 'samp', 'var']);

/** 把安全 HTML 节点渲染成 React 元素（createElement，无 dangerouslySetInnerHTML）。 */
function renderHtmlNode(node: HtmlNode, key: string): React.ReactNode {
  if (node.kind === 'text') return node.text;
  const { tag, attrs, children } = node;
  const kids = () =>
    LITERAL_TEXT_TAGS.has(tag)
      ? collectLiteralText(children)
      : children.map((child, idx) => renderHtmlNode(child, `${key}-${idx}`));
  switch (tag) {
    case 'a':
      return (
        <a
          key={key}
          className="chat-md-link"
          href={attrs.href}
          target="_blank"
          rel="noopener noreferrer"
          title={attrs.title}
        >
          {kids()}
        </a>
      );
    case 'br':
      return <br key={key} />;
    case 'wbr':
      return <wbr key={key} />;
    case 'hr':
      return <hr key={key} className="chat-md-hr" />;
    case 'code':
      return <code key={key} className="chat-md-code">{kids()}</code>;
    case 'pre':
      return <pre key={key} className="chat-md-pre"><code>{kids()}</code></pre>;
    case 'blockquote':
      return <blockquote key={key} className="chat-md-quote">{kids()}</blockquote>;
    case 'ul':
      return <ul key={key} className="chat-md-list">{kids()}</ul>;
    case 'ol':
      return (
        <ol key={key} className="chat-md-list chat-md-list--ol" start={attrs.start ? Number(attrs.start) : undefined}>
          {kids()}
        </ol>
      );
    case 'table':
      return (
        <div key={key} className="chat-md-table-wrap">
          <table className="chat-md-table">{kids()}</table>
        </div>
      );
    case 'td':
      return (
        <td key={key} colSpan={attrs.colspan ? Number(attrs.colspan) : undefined} rowSpan={attrs.rowspan ? Number(attrs.rowspan) : undefined}>
          {kids()}
        </td>
      );
    case 'th':
      return (
        <th key={key} colSpan={attrs.colspan ? Number(attrs.colspan) : undefined} rowSpan={attrs.rowspan ? Number(attrs.rowspan) : undefined}>
          {kids()}
        </th>
      );
    case 'h1':
    case 'h2':
    case 'h3':
    case 'h4':
    case 'h5':
    case 'h6': {
      const level = Math.min(4, Math.max(1, Number(tag.slice(1))));
      const HeadingTag = (['h2', 'h3', 'h4', 'h5'] as const)[level - 1];
      return <HeadingTag key={key} className={`chat-md-h chat-md-h${level}`}>{kids()}</HeadingTag>;
    }
    case 'p':
      return <p key={key} className="chat-md-p">{kids()}</p>;
    case 'img':
      return null;
    default:
      return React.createElement(tag, { key, className: `chat-md-html-${tag}` }, kids());
  }
}

function renderHtmlNodes(nodes: readonly HtmlNode[], keyPrefix: string): React.ReactNode[] {
  return nodes.map((node, idx) => renderHtmlNode(node, `${keyPrefix}-${idx}`));
}

/**
 * 行内渲染：先按 HTML 元素切段（白名单标签渲染成元素、危险标签连内容跳过），
 * 其余文本段交回 Markdown 行内渲染。HTML 元素内部文本按字面量输出，避免实体二次解析。
 */
function renderInline(text: string, keyPrefix: string): React.ReactNode[] {
  if (!text.includes('<')) return renderMarkdownInline(text, keyPrefix);
  const nodes: React.ReactNode[] = [];
  let segStart = 0;
  let i = 0;
  let idx = 0;
  while (i < text.length) {
    const lt = text.indexOf('<', i);
    if (lt < 0) break;
    const matched = matchHtmlElementAt(text, lt);
    if (!matched) {
      i = lt + 1;
      continue;
    }
    if (lt > segStart) {
      nodes.push(...renderMarkdownInline(text.slice(segStart, lt), `${keyPrefix}-s-${idx}`));
    }
    if (matched.node) nodes.push(renderHtmlNode(matched.node, `${keyPrefix}-h-${idx}`));
    idx += 1;
    i = matched.end;
    segStart = i;
  }
  if (segStart < text.length) {
    nodes.push(...renderMarkdownInline(text.slice(segStart), `${keyPrefix}-s-${idx}`));
  }
  return nodes;
}

function renderMarkdownInline(text: string, keyPrefix: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  // 依次匹配：行内代码 | 链接 | 加粗 | 删除线 | 斜体
  const pattern =
    /(`[^`\n]+`)|(\[([^\]\n]+)\]\(([^)\s]+)\))|(\*\*([^*\n]+)\*\*|__([^_\n]+)__)|(~~([^~\n]+)~~)|(\*([^*\n]+)\*)/g;

  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let idx = 0;

  while ((match = pattern.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }

    const key = `${keyPrefix}-i-${idx++}`;
    if (match[1]) {
      nodes.push(
        <code className="chat-md-code" key={key}>
          {match[1].slice(1, -1)}
        </code>,
      );
    } else if (match[2]) {
      const label = match[3];
      const href = match[4];
      if (isSafeHref(href)) {
        nodes.push(
          <a
            className="chat-md-link"
            key={key}
            href={href}
            target="_blank"
            rel="noopener noreferrer"
          >
            {renderInline(label, key)}
          </a>,
        );
      } else {
        nodes.push(match[2]);
      }
    } else if (match[5]) {
      const inner = match[6] ?? match[7] ?? '';
      nodes.push(<strong key={key}>{renderInline(inner, key)}</strong>);
    } else if (match[8]) {
      nodes.push(<del key={key}>{renderInline(match[9], key)}</del>);
    } else if (match[10]) {
      nodes.push(<em key={key}>{renderInline(match[11], key)}</em>);
    }

    lastIndex = pattern.lastIndex;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

/** 围栏代码块：与普通 Markdown 一致直接完整展示（不再对 JSON 做复访自动收起）。 */
function CodeBlock({ lang, code }: { lang: string; code: string }) {
  const { language } = useTheme();
  const isEn = language === 'en';
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    if (!(await copyText(code))) return;
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1800);
  };

  return (
    <div className="chat-md-pre-wrap">
      <div className="chat-md-pre-head">
        <span>{lang || 'code'}</span>
        <Button className="chat-md-copy" htmlType="button" onClick={() => void handleCopy()}>
          {copied ? (isEn ? 'Copied' : '已复制') : isEn ? 'Copy' : '复制'}
        </Button>
      </div>
      <pre className="chat-md-pre">
        <code>{code}</code>
      </pre>
    </div>
  );
}

function splitTableCells(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '');
  return trimmed.split('|').map((cell) => cell.trim());
}

function isTableSeparator(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed.includes('|')) return false;
  const cells = splitTableCells(trimmed);
  return cells.length > 0 && cells.every((c) => /^:?-{3,}:?$/.test(c));
}

function renderInlineLines(lines: string[], keyPrefix: string): React.ReactNode[] {
  const out: React.ReactNode[] = [];
  lines.forEach((line, idx) => {
    if (idx > 0) out.push(<br key={`${keyPrefix}-br-${idx}`} />);
    out.push(...renderInline(line, `${keyPrefix}-l-${idx}`));
  });
  return out;
}

export function ChatMarkdown({
  content,
  streaming = false,
}: {
  content: string;
  streaming?: boolean;
}) {
  const lines = content.replace(/\r\n/g, '\n').split('\n');
  const blocks: React.ReactNode[] = [];
  let i = 0;
  let blockIdx = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    // 1. 围栏代码块（支持流式未闭合代码块）
    const fenceMatch = /^```([^\s`]*)\s*$/.exec(trimmed);
    if (fenceMatch) {
      const lang = fenceMatch[1] || '';
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !/^```\s*$/.test(lines[i].trim())) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length && /^```\s*$/.test(lines[i].trim())) {
        i += 1;
      }
      blocks.push(
        <CodeBlock key={`b-${blockIdx++}`} lang={lang} code={codeLines.join('\n')} />,
      );
      continue;
    }

    // 2. 分割线
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      blocks.push(<hr className="chat-md-hr" key={`b-${blockIdx++}`} />);
      i += 1;
      continue;
    }

    // 3. 标题 (# ~ ####)
    const headingMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const text = headingMatch[2];
      const key = `b-${blockIdx++}`;
      const children = renderInline(text, key);
      if (level === 1) blocks.push(<h2 className="chat-md-h chat-md-h1" key={key}>{children}</h2>);
      else if (level === 2) blocks.push(<h3 className="chat-md-h chat-md-h2" key={key}>{children}</h3>);
      else if (level === 3) blocks.push(<h4 className="chat-md-h chat-md-h3" key={key}>{children}</h4>);
      else blocks.push(<h5 className="chat-md-h chat-md-h4" key={key}>{children}</h5>);
      i += 1;
      continue;
    }

    // 4. 表格
    if (line.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableCells(line);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().includes('|')) {
        rows.push(splitTableCells(lines[i]));
        i += 1;
      }
      const key = `b-${blockIdx++}`;
      blocks.push(
        <div className="chat-md-table-wrap" key={key}>
          <table className="chat-md-table">
            <thead>
              <tr>
                {headers.map((h, colIdx) => (
                  <th key={`${key}-th-${colIdx}`}>{renderInline(h, `${key}-h-${colIdx}`)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, rIdx) => (
                <tr key={`${key}-tr-${rIdx}`}>
                  {headers.map((_, colIdx) => (
                    <td key={`${key}-td-${rIdx}-${colIdx}`}>
                      {renderInline(row[colIdx] ?? '', `${key}-d-${rIdx}-${colIdx}`)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    // 5. 引用块
    if (/^>\s?/.test(trimmed)) {
      const quoteLines: string[] = [];
      while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i += 1;
      }
      const key = `b-${blockIdx++}`;
      blocks.push(
        <blockquote className="chat-md-quote" key={key}>
          {renderInlineLines(quoteLines, key)}
        </blockquote>,
      );
      continue;
    }

    // 6. 无序列表
    if (/^[-*+]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-*+]\s+/, ''));
        i += 1;
      }
      const key = `b-${blockIdx++}`;
      blocks.push(
        <ul className="chat-md-list" key={key}>
          {items.map((item, idx) => (
            <li key={`${key}-li-${idx}`}>{renderInline(item, `${key}-li-${idx}`)}</li>
          ))}
        </ul>,
      );
      continue;
    }

    // 7. 有序列表
    if (/^\d+\.\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^\d+\.\s+/, ''));
        i += 1;
      }
      const key = `b-${blockIdx++}`;
      blocks.push(
        <ol className="chat-md-list chat-md-list--ol" key={key}>
          {items.map((item, idx) => (
            <li key={`${key}-li-${idx}`}>{renderInline(item, `${key}-li-${idx}`)}</li>
          ))}
        </ol>,
      );
      continue;
    }

    // 8. 块级 HTML（模型直接输出 <div>/<table>/<p> 等）：整块解析为安全节点树渲染。
    const htmlBlockMatch = /^<([a-zA-Z][a-zA-Z0-9-]*)/.exec(trimmed);
    if (htmlBlockMatch && isBlockHtmlTag(htmlBlockMatch[1].toLowerCase())) {
      const rootTag = htmlBlockMatch[1].toLowerCase();
      const blockLines: string[] = [];
      if (rootTag === 'hr') {
        blockLines.push(line);
        i += 1;
      } else {
        const openRe = new RegExp(`<${rootTag}(?=[\\s>/])`, 'gi');
        const closeRe = new RegExp(`</${rootTag}\\s*>`, 'gi');
        let depth = 0;
        while (i < lines.length) {
          const cur = lines[i];
          if (!cur.trim() && blockLines.length > 0) break;
          blockLines.push(cur);
          i += 1;
          depth += (cur.match(openRe) || []).length - (cur.match(closeRe) || []).length;
          if (depth <= 0) break;
        }
      }
      const key = `b-${blockIdx++}`;
      blocks.push(
        <div className="chat-md-html" key={key}>
          {renderHtmlNodes(parseSafeHtml(blockLines.join('\n')), key)}
        </div>,
      );
      continue;
    }

    // 9. 普通段落（遇到空行或其它块级语法结束）
    const paraLines: string[] = [];
    while (i < lines.length) {
      const cur = lines[i];
      const curTrim = cur.trim();
      if (
        !curTrim ||
        /^```/.test(curTrim) ||
        /^#{1,4}\s+/.test(curTrim) ||
        /^>\s?/.test(curTrim) ||
        /^[-*+]\s+/.test(curTrim) ||
        /^\d+\.\s+/.test(curTrim) ||
        /^(-{3,}|\*{3,}|_{3,})$/.test(curTrim) ||
        (cur.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) ||
        (() => {
          const m = /^<([a-zA-Z][a-zA-Z0-9-]*)/.exec(curTrim);
          return Boolean(m && isBlockHtmlTag(m[1].toLowerCase()));
        })()
      ) {
        break;
      }
      paraLines.push(cur);
      i += 1;
    }
    const key = `b-${blockIdx++}`;
    blocks.push(
      <p className="chat-md-p" key={key}>
        {renderInlineLines(paraLines, key)}
      </p>,
    );
  }

  return (
    <div className="chat-md">
      {blocks}
      {streaming ? <span className="chat-stream-cursor" aria-hidden="true" /> : null}
    </div>
  );
}
