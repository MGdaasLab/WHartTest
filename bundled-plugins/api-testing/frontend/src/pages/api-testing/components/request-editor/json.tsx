/**
 * JSON display helpers of the response viewer, ported from the vanilla `ui/request-editor.js`:
 * the same tokenizer and the same 300k plain-text fallback; the highlighted output is React
 * nodes instead of HTML strings, so no escaping layer is needed.
 */
import React from 'react';
import { parseJson } from '../../../../utils/format';

const JSON_TOKEN = /("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null)\b|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|([{}[\],])/g;

/** Beyond this length the body renders as plain text (too many DOM nodes otherwise). */
export const HIGHLIGHT_MAX_CHARS = 300000;

export function isJsonText(text: unknown): boolean {
  if (typeof text !== 'string') return false;
  const head = text.trim()[0];
  return head === '{' || head === '[';
}

/** Indented JSON when the text is one; `null` when it is not (vanilla `prettyJson`). */
export function prettyJson(text: unknown): string | null {
  if (!isJsonText(text)) return null;
  const loaded = parseJson(text);
  if (loaded === undefined) return null;
  try {
    return JSON.stringify(loaded, null, 2);
  } catch {
    return null;
  }
}

/** Syntax-highlighted JSON as React nodes (vanilla `highlightJsonHtml`). */
export function highlightJsonNodes(text: string): React.ReactNode {
  if (text.length > HIGHLIGHT_MAX_CHARS) return text;
  const out: React.ReactNode[] = [];
  let last = 0;
  let key = 0;
  JSON_TOKEN.lastIndex = 0;
  let m = JSON_TOKEN.exec(text);
  while (m !== null) {
    if (m.index > last) out.push(text.slice(last, m.index));
    if (m[1]) {
      out.push(
        m[2] ? (
          <React.Fragment key={key++}>
            <span className="at-j-key">{m[1]}</span>
            {m[2]}
          </React.Fragment>
        ) : (
          <span key={key++} className="at-j-str">
            {m[1]}
          </span>
        ),
      );
    } else if (m[3]) {
      // true / false and null each take one of the host's syntax colors
      out.push(
        <span key={key++} className={m[3] === 'null' ? 'at-j-null' : 'at-j-lit'}>
          {m[3]}
        </span>,
      );
    } else if (m[4]) {
      out.push(
        <span key={key++} className="at-j-num">
          {m[4]}
        </span>,
      );
    } else if (m[5]) {
      out.push(m[5]);
    }
    last = m.index + m[0].length;
    m = JSON_TOKEN.exec(text);
  }
  out.push(text.slice(last));
  return out;
}

/** The body display block of the viewer: prettified + highlighted when JSON (vanilla `bodyBlockHtml`). */
export function bodyBlockNodes(
  body: unknown,
  { pretty = true }: { pretty?: boolean } = {},
): { node: React.ReactNode; pretty: boolean } {
  const text = typeof body === 'string' ? body : body === null || body === undefined ? '' : String(body);
  const json = pretty ? prettyJson(text) : null;
  if (json !== null) {
    return { node: <pre className="at-code-view">{highlightJsonNodes(json)}</pre>, pretty: true };
  }
  // A single space keeps the empty <pre> from collapsing (vanilla renders `esc(text) || ' '`).
  return { node: <pre className="at-code-view at-code-view--plain">{text || ' '}</pre>, pretty: false };
}
