/**
 * 快捷对话抽屉的 Hook 顺序守卫（WHTEST-1241 整页白屏回归）。
 *
 * 事故事实：QuickChatFloatingHost 里「抽屉不可见就 return null」的早退之后曾放过一个 useCallback
 * （把所选提示词记到当前会话上）。抽屉关着的那次渲染走到早退就结束了，第一次打开的那次渲染比上一次
 * 多出一个 Hook，React 抛「Rendered more hooks than during the previous render」，根组件被卸载，整页白屏。
 *
 * 守卫口径（Rules of Hooks 里能静态判定的这一条）：同一个函数体里，某个 return 语句之后不得再出现 Hook 调用
 * （useState / useEffect / useMemo / useCallback / useRef / useContext / useSyncExternalStore / useLayoutEffect
 * 等内置与自定义 useXxx）——早退只要可能触发，后面的 Hook 就比不触发的那次渲染多。写在 return 语句自己表达式里的
 * Hook（return useContext(X)）只有当它前面还有别的 return 时才算问题。嵌套的函数 / 回调各算一个独立单元，
 * 不并入外层：回调里的 return 不影响外层函数的 Hook 顺序，回调自己里面也不许 Hook。
 *
 * 实现是零依赖的词法扫描（node:test 直接跑；不 import typescript——隔离工作树只共享根 node_modules）。
 * 认得字符串、模板字面量、正则、注释与 JSX（标签 / 属性 / 子节点文本 / 表达式容器 / 泛型参数），
 * 大括号只在代码语境里配对。规则函数 findHooksAfterEarlyReturn 一并导出，方便对其它文件做一次性排查。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

/** 内置与自定义 Hook 的调用名；裸 use 是 React 19 的新 Hook，一并算。 */
const HOOK_NAME = /^(?:use[A-Z0-9]|use$)/;
/** 其后只能跟操作数的关键字：它们后面的 '<' 不可能是比较、'/' 不可能是除号。 */
const OPERAND_KEYWORDS = new Set([
  'return',
  'typeof',
  'await',
  'yield',
  'case',
  'in',
  'of',
  'instanceof',
  'new',
  'void',
  'delete',
  'do',
  'else',
  'throw',
]);
/** '){' 里括号前是这些关键字的，是控制流块而不是函数体。 */
const CONTROL_HEADS = new Set(['if', 'for', 'while', 'switch', 'catch', 'with']);
/** 往回找返回类型时碰到这些关键字，说明这个 '{' 不属于函数签名（class / interface / 普通块等）。 */
const SIGNATURE_STOPS = new Set([
  'class',
  'interface',
  'enum',
  'namespace',
  'module',
  'const',
  'let',
  'var',
  'function',
  'return',
  'declare',
  'export',
  'import',
  'default',
  'abstract',
  'public',
  'private',
  'protected',
  'static',
  'else',
  'try',
  'do',
  'finally',
  'case',
]);
const DECL_KEYWORDS = new Set(['const', 'let', 'var']);

export interface HookOrderFinding {
  /** 出问题的函数 / 回调：组件名、自定义 Hook 名，或「某个调用的回调」。 */
  fn: string;
  hook: string;
  line: number;
  column: number;
  /** 它前面那个 return 的位置。 */
  returnLine: number;
  returnColumn: number;
}

interface Tok {
  t: 'id' | 'num' | 'str' | 're' | 'p';
  v: string;
  /** 字符下标。 */
  at: number;
  /** 是在 JSX（标签或子节点）里的表达式容器中扫出来的。 */
  jsx: boolean;
}

/** 词法语境：code 是普通代码；container 为真时（JSX 表达式容器 / 标签展开属性 / 模板插值）大括号不进 token 流。 */
type Frame =
  | { mode: 'code'; depth: number; container: boolean }
  | { mode: 'tpl' }
  | { mode: 'jsxTag' }
  | { mode: 'jsxText' };

interface Block {
  open: number;
  close: number;
  fn: boolean;
  name: string;
}

function tokenize(src: string): Tok[] {
  const toks: Tok[] = [];
  const stack: Frame[] = [{ mode: 'code', depth: 0, container: false }];
  const n = src.length;
  let i = 0;
  const push = (t: Tok['t'], v: string, at: number) => {
    // 记下 token 是否出自 JSX：return <div>…</div> 的换行不按 ASI 断句。
    toks.push({ t, v, at, jsx: stack.some((f) => f.mode === 'jsxText' || f.mode === 'jsxTag') });
  };
  const isIdStart = (c: string) => /[\p{ID_Start}_$]/u.test(c);

  const skipSpaceAndComments = (): void => {
    for (;;) {
      const c = src[i];
      if (c === ' ' || c === '\t' || c === '\n' || c === '\r' || c === '\f' || c === '\v' || c === '\u00a0' || c === '\ufeff') {
        i += 1;
      } else if (c === '/' && src[i + 1] === '/') {
        const e = src.indexOf('\n', i);
        i = e < 0 ? n : e;
      } else if (c === '/' && src[i + 1] === '*') {
        const e = src.indexOf('*/', i + 2);
        i = e < 0 ? n : e + 2;
      } else {
        return;
      }
    }
  };
  /** 没闭合的引号到行尾即止，不把后面的代码吞成字符串。 */
  const scanQuoted = (): void => {
    const q = src[i];
    i += 1;
    while (i < n) {
      const c = src[i];
      if (c === '\\') {
        i += 2;
      } else if (c === q || c === '\n' || c === '\r') {
        break;
      } else {
        i += 1;
      }
    }
    i += 1;
  };
  /** 跨行还没闭合就不是正则（是除号），返回 false，i 保持不动。 */
  const scanRegex = (): boolean => {
    let inClass = false;
    for (let j = i + 1; j < n; j += 1) {
      const c = src[j];
      if (c === '\\') {
        j += 1;
      } else if (c === '\n' || c === '\r') {
        return false;
      } else if (inClass) {
        inClass = c !== ']';
      } else if (c === '[') {
        inClass = true;
      } else if (c === '/') {
        i = j + 1;
        while (i < n && /[\p{ID_Continue}$]/u.test(src[i] ?? '')) i += 1;
        return true;
      }
    }
    return false;
  };
  /** 已越过 '{'，扫到配对的 '}' 之后（跳过字符串 / 模板 / 注释）。 */
  const scanBraced = (depth: number): void => {
    while (i < n && depth > 0) {
      const c = src[i];
      if (c === "'" || c === '"') {
        scanQuoted();
      } else if (c === '`') {
        skipTemplate();
      } else if (c === '/' && (src[i + 1] === '/' || src[i + 1] === '*')) {
        skipSpaceAndComments();
      } else {
        if (c === '{') depth += 1;
        else if (c === '}') depth -= 1;
        i += 1;
      }
    }
  };
  const skipTemplate = (): void => {
    i += 1;
    while (i < n) {
      const c = src[i];
      if (c === '\\') {
        i += 2;
      } else if (c === '`') {
        i += 1;
        return;
      } else if (c === '$' && src[i + 1] === '{') {
        i += 2;
        scanBraced(1);
      } else {
        i += 1;
      }
    }
  };
  /** 泛型参数：'>' 已由调用方消费，从当前字符扫到第 depth 层收口。 */
  const scanTypeArgs = (depth: number): void => {
    while (i < n) {
      const c = src[i];
      if (c === "'" || c === '"') {
        scanQuoted();
      } else if (c === '`') {
        skipTemplate();
      } else if (c === '/' && (src[i + 1] === '/' || src[i + 1] === '*')) {
        skipSpaceAndComments();
      } else if (c === '=' && src[i + 1] === '>') {
        i += 2; // 箭头里的 '>' 不收口
      } else if (c === '<') {
        depth += 1;
        i += 1;
      } else if (c === '>') {
        depth -= 1;
        i += 1;
        if (depth === 0) return;
      } else {
        i += 1;
      }
    }
  };
  const readName = (): string => {
    let s = '';
    while (i < n && /[\p{ID_Continue}$.:\-]/u.test(src[i] ?? '')) s += src[i++];
    return s;
  };
  /** '<T>' 后面是不是「(…) =>」：是的话这是泛型箭头 / 函数表达式的参数表，不是没有属性的 JSX 标签。 */
  const genericArrowFollows = (close: number): boolean => {
    let j = close + 1;
    while (j < n && /\s/.test(src[j])) j += 1;
    if (src[j] !== '(') return false;
    let depth = 0;
    for (; j < n; j += 1) {
      const ch = src[j];
      if (ch === "'" || ch === '"') {
        const q = ch;
        for (j += 1; j < n && src[j] !== q && src[j] !== '\n'; j += 1) if (src[j] === '\\') j += 1;
      } else if (ch === '(') {
        depth += 1;
      } else if (ch === ')') {
        depth -= 1;
        if (depth === 0) break;
      }
    }
    j += 1;
    while (j < n && /\s/.test(src[j])) j += 1;
    return src.startsWith('=>', j);
  };
  /** src[i] 是 '<'，后面是标签名或 '>'（片段）；也可能是泛型箭头 / 泛型函数表达式的参数表。 */
  const openElement = (): void => {
    if (src[i + 1] === '>') {
      i += 2;
      stack.push({ mode: 'jsxText' });
      return;
    }
    i += 1;
    readName();
    if (src[i] === ',' || src[i] === '(') {
      scanTypeArgs(1);
      return;
    }
    if (src[i] === '>') {
      if (genericArrowFollows(i)) {
        scanTypeArgs(1);
        return;
      }
      stack.push({ mode: 'jsxTag' });
      return;
    }
    const save = i;
    skipSpaceAndComments();
    if (src.startsWith('extends', i)) {
      scanTypeArgs(1);
      return;
    }
    i = save;
    if (src[i] === '<') {
      i += 1;
      scanTypeArgs(1);
    }
    stack.push({ mode: 'jsxTag' });
  };
  /** 这个位置只能是操作数的开头：'<' 是 JSX 的开始，'/' 是正则。 */
  const operandStart = (): boolean => {
    const p = toks[toks.length - 1];
    if (!p) return true;
    if (p.t === 'id') return OPERAND_KEYWORDS.has(p.v);
    if (p.t === 'num' || p.t === 'str' || p.t === 're') return false;
    return p.v !== ')' && p.v !== ']' && p.v !== '}';
  };

  while (i < n) {
    const frame = stack[stack.length - 1];
    if (frame.mode === 'jsxText') {
      // 子节点文本：引号、斜杠、大于号都是普通字符，只有 '<' 与 '{' 有语法含义。
      if (src[i] === '<') {
        if (src.startsWith('<!--', i)) {
          const e = src.indexOf('-->', i + 4);
          i = e < 0 ? n : e + 3;
        } else if (src[i + 1] === '/') {
          i += 2;
          readName();
          while (i < n && src[i] !== '>') i += 1;
          i += 1;
          stack.pop();
        } else {
          openElement();
        }
      } else if (src[i] === '{') {
        i += 1;
        stack.push({ mode: 'code', depth: 0, container: true });
      } else {
        i += 1;
      }
      continue;
    }
    if (frame.mode === 'jsxTag') {
      const c = src[i];
      if (c === '>') {
        i += 1;
        stack.pop();
        stack.push({ mode: 'jsxText' });
      } else if (c === '/' && src[i + 1] === '>') {
        i += 2;
        stack.pop();
      } else if (c === '{') {
        i += 1;
        stack.push({ mode: 'code', depth: 0, container: true });
      } else if (c === "'" || c === '"') {
        scanQuoted();
      } else if (c === '<') {
        i += 1;
        scanTypeArgs(1);
      } else {
        i += 1;
      }
      continue;
    }
    if (frame.mode === 'tpl') {
      if (src[i] === '\\') {
        i += 2;
      } else if (src[i] === '`') {
        push('str', '', i);
        i += 1;
        stack.pop();
      } else if (src[i] === '$' && src[i + 1] === '{') {
        i += 2;
        stack.push({ mode: 'code', depth: 0, container: true });
      } else {
        i += 1;
      }
      continue;
    }

    skipSpaceAndComments();
    if (i >= n) break;
    const c = src[i];
    if (c === "'" || c === '"') {
      const at = i;
      scanQuoted();
      push('str', '', at);
    } else if (c === '`') {
      i += 1;
      stack.push({ mode: 'tpl' });
    } else if (c === '{') {
      frame.depth += 1;
      if (!frame.container) push('p', '{', i);
      i += 1;
    } else if (c === '}') {
      if (frame.container && frame.depth === 0) {
        stack.pop();
      } else {
        if (frame.depth > 0) frame.depth -= 1;
        if (!frame.container) push('p', '}', i);
      }
      i += 1;
    } else if (c === '=' && src[i + 1] === '>') {
      push('p', '=>', i);
      i += 2;
    } else if (c === '?' && src[i + 1] === '.' && !/\d/.test(src[i + 2] ?? '')) {
      push('p', '?.', i);
      i += 2;
    } else if (c === '.' && src[i + 1] === '.' && src[i + 2] === '.') {
      push('p', '...', i);
      i += 3;
    } else if (/\d/.test(c)) {
      const at = i;
      i += 1;
      while (i < n && /[\w.]/.test(src[i])) i += 1;
      push('num', '', at);
    } else if (isIdStart(c) || (c === '#' && isIdStart(src[i + 1] ?? ''))) {
      const at = i;
      i += 1;
      while (i < n && /[\p{ID_Continue}$]/u.test(src[i] ?? '')) i += 1;
      push('id', src.slice(at, i), at);
    } else if (c === '<' && toks[toks.length - 1]?.v === 'function') {
      // 泛型函数表达式 function <T>(…) {…}：.tsx 里 '<T>' 会被当 JSX，这里按泛型参数扫。
      i += 1;
      scanTypeArgs(1);
    } else if (c === '<' && /[\p{ID_Start}_$>]/u.test(src[i + 1] ?? '') && operandStart()) {
      // '<' 必须紧贴标签名或 '>'（片段）才是 JSX；'<<'、'< =' 这类仍然是运算符。
      openElement();
    } else if (c === '/') {
      const at = i;
      if (operandStart() && scanRegex()) {
        push('re', '', at);
      } else {
        push('p', '/', at);
        i = at + 1;
      }
    } else {
      push('p', c, i);
      i += 1;
    }
  }
  return toks;
}

/**
 * 找出「同一个函数体里，某个 return 语句之后又调用 Hook」的位置。
 * 嵌套的函数 / 回调各算独立单元；字符串、注释、JSX 文本里的 return / useX 不算。
 */
export function findHooksAfterEarlyReturn(source: string): HookOrderFinding[] {
  const toks = tokenize(source);
  const findings: HookOrderFinding[] = [];
  const lineStarts: number[] = [0];
  for (let j = 0; j < source.length; j += 1) if (source.charCodeAt(j) === 10) lineStarts.push(j + 1);
  const rowOf = (at: number): number => {
    let lo = 0;
    let hi = lineStarts.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (lineStarts[mid] <= at) lo = mid;
      else hi = mid - 1;
    }
    return lo;
  };
  const pos = (at: number): [number, number] => {
    const row = rowOf(at);
    return [row + 1, at - lineStarts[row] + 1];
  };
  /** 能结束一个表达式的 token：其后换行再出现操作数，按 ASI 属于下一条语句。 */
  const endsOperand = (tok: Tok | undefined): boolean =>
    !!tok &&
    ((tok.t === 'id' && !OPERAND_KEYWORDS.has(tok.v)) ||
      tok.t === 'num' ||
      tok.t === 'str' ||
      tok.t === 're' ||
      tok.v === ')' ||
      tok.v === ']');

  // 圆括号配对：parenHead 记 ')' -> '('，parenTail 记 '(' -> ')'。
  const parenHead = new Map<number, number>();
  const parenTail = new Map<number, number>();
  const parens: number[] = [];
  for (let k = 0; k < toks.length; k += 1) {
    const t = toks[k];
    if (t.t !== 'p') continue;
    if (t.v === '(') {
      parens.push(k);
    } else if (t.v === ')') {
      const o = parens.pop();
      if (o !== undefined) {
        parenHead.set(k, o);
        parenTail.set(o, k);
      }
    }
  }

  /** 参数表左括号前面的名字：函数声明名、方法名；箭头函数取它被赋给的变量，否则标出是哪个调用的回调。 */
  const fnName = (paramsOpen: number, arrow: boolean): string => {
    let start = paramsOpen;
    let head = toks[start - 1];
    while (head?.t === 'id' && head.v === 'async') {
      start -= 1;
      head = toks[start - 1];
    }
    if (head?.t !== 'id' || head.v === 'function') return '(anonymous)';
    if (!arrow) return head.v;
    const eq = toks[start - 2];
    const owner = toks[start - 3];
    if (eq?.v === '=' && owner?.t === 'id' && DECL_KEYWORDS.has(toks[start - 4]?.v ?? '')) return owner.v;
    return head.v + '(…) => {…}';
  };
  /**
   * 带返回类型标注的函数 / 方法（')} : Type {'）：往回穿过返回类型（泛型 / 括号 / 花括号 / 方括号里的
   * 逗号与圆括号不是边界），停在参数表的 ')' 上——它后面必须紧跟 ':'；不是就返回 -1。
   */
  const signatureParams = (open: number): number => {
    let angle = 0;
    let paren = 0;
    let brace = 0;
    let bracket = 0;
    for (let j = open - 1; j >= 0; j -= 1) {
      const t = toks[j];
      if (t.t === 'p') {
        if (t.v === '>') angle += 1;
        else if (t.v === '<' && angle > 0) angle -= 1;
        else if (t.v === ']') bracket += 1;
        else if (t.v === '[' && bracket > 0) bracket -= 1;
        else if (t.v === '}') brace += 1;
        else if (t.v === '{' && brace > 0) brace -= 1;
        else if (brace > 0 || bracket > 0) continue;
        else if (t.v === ')') {
          // 泛型里的函数类型（Map<K, (x) => V>）与直接写在返回类型里的函数类型：当作嵌套的一组括号穿过去。
          if (angle > 0 || toks[j + 1]?.v !== ':') paren += 1;
          else return parenHead.get(j) ?? -1;
        } else if (t.v === '(') {
          if (paren === 0) return -1;
          paren -= 1;
        } else if (paren > 0 || angle > 0) continue;
        else if (t.v === ';' || t.v === '{' || t.v === '=' || t.v === ',') return -1;
        continue;
      }
      if (paren > 0 || angle > 0) continue;
      if (t.t === 'id' && SIGNATURE_STOPS.has(t.v)) return -1;
    }
    return -1;
  };

  const blocks: Block[] = [];
  const open: Block[] = [];
  for (let k = 0; k < toks.length; k += 1) {
    const t = toks[k];
    if (t.t !== 'p') continue;
    if (t.v === '{') {
      open.push({ open: k, close: -1, fn: false, name: '' });
      continue;
    }
    if (t.v !== '}') continue;
    const b = open.pop();
    if (!b) continue;
    b.close = k;
    const prev = toks[b.open - 1];
    if (prev?.v === '=>') {
      // 箭头函数：'(...) =>' 或 'x =>'
      const beforeArrow = toks[b.open - 2];
      const paramsOpen = beforeArrow?.v === ')' ? (parenHead.get(b.open - 2) ?? -1) : b.open - 2;
      b.fn = true;
      b.name = fnName(paramsOpen, true);
    } else if (prev?.v === ')') {
      const paramsOpen = parenHead.get(b.open - 1) ?? -1;
      const head = toks[paramsOpen - 1];
      if (head && !(head.t === 'id' && CONTROL_HEADS.has(head.v))) {
        b.fn = true;
        b.name = fnName(paramsOpen, false);
      }
    } else {
      const paramsOpen = signatureParams(b.open);
      if (paramsOpen >= 0) {
        b.fn = true;
        b.name = fnName(paramsOpen, false);
      }
    }
    // 其余（对象字面量，class / interface / namespace / enum，else / try / do / finally 块，普通块）不是函数体。
    blocks.push(b);
  }

  const blockAt = new Map<number, Block>();
  for (const b of blocks) blockAt.set(b.open, b);

  /** 调用才算 Hook：useX(…) / useX<T>(…) / useX?.(…) / React.useState(…)；定义、类型引用、方法简写不算。 */
  const isHookCall = (k: number): boolean => {
    const prev = toks[k - 1];
    const next = toks[k + 1];
    if (!next) return false;
    if (prev?.t === 'id' && (prev.v === 'function' || prev.v === 'new' || prev.v === 'typeof')) return false;
    if (prev?.v === '*' && toks[k - 2]?.v === 'function') return false;
    if (next.v === '<') {
      let depth = 0;
      for (let j = k + 1; j < toks.length; j += 1) {
        if (toks[j].v === '<') depth += 1;
        else if (toks[j].v === '>') {
          depth -= 1;
          if (depth < 0) return toks[j + 1]?.v === '(';
        }
      }
      return false;
    }
    if (next.v !== '(' && !(next.v === '?.' && toks[k + 2]?.v === '(')) return false;
    if (next.v === '(') {
      // 对象字面量 / 类里的方法简写 useX() {…} 是定义，不是调用。
      const after = toks[(parenTail.get(k + 1) ?? k + 1) + 1];
      if (after?.v === '{' && prev?.t === 'p' && ['{', ',', ';', '}'].includes(prev.v)) return false;
    }
    return true;
  };

  for (const b of blocks) {
    if (!b.fn) continue;
    let returns = 0; // 这个函数体里已经见过的 return 语句数
    let inReturn = false; // 有一个进行中的 return 语句
    let inReturnDepth = 0;
    let depth = 0; // 相对函数体的块嵌套
    let grouping = 0; // 圆括号 / 方括号层数：括号里不按 ASI 断句
    let firstReturn = -1;
    for (let k = b.open + 1; k < b.close; k += 1) {
      const inner = blockAt.get(k);
      if (inner) {
        if (inner.fn) k = inner.close; // 嵌套的函数 / 回调另算一个单元
        else depth += 1;
        continue;
      }
      const t = toks[k];
      const prev = toks[k - 1];
      if (t.v === '}') {
        // 非函数块的收口：没写分号的 return 到块尾结束
        depth -= 1;
        if (depth < inReturnDepth) inReturn = false;
        continue;
      }
      if (inReturn && grouping === 0 && !t.jsx && endsOperand(prev) && rowOf(prev.at) !== rowOf(t.at)) {
        inReturn = false; // ASI：操作数后面换行，这条 return 语句到此结束
      }
      if (t.v === '(' || t.v === '[') grouping += 1;
      else if (t.v === ')' || t.v === ']') grouping -= 1;
      if (t.t !== 'id') {
        if (inReturn && t.v === ';' && depth === inReturnDepth) inReturn = false;
        continue;
      }
      const next = toks[k + 1];
      if (t.v === 'return' && prev?.v !== '.' && next?.v !== ':') {
        returns += 1;
        if (firstReturn < 0) firstReturn = k;
        inReturnDepth = depth;
        // return 后面紧跟分号 / 块尾 / 换行（ASI）即结束；紧跟同一行的表达式或 JSX（词法上不出 token）则在继续。
        let j = t.at + 6;
        while (j < source.length && /\s/.test(source[j])) j += 1;
        inReturn = !!next && next.v !== ';' && next.v !== '}' && (source[j] === '<' || rowOf(next.at) === rowOf(t.at));
        continue;
      }
      if (!HOOK_NAME.test(t.v) || !isHookCall(k)) continue;
      // Hook 落在某个 return 语句自己的表达式里时，只有它前面还有别的 return 才算「落在早退之后」。
      if (inReturn ? returns < 2 : returns < 1) continue;
      const [line, column] = pos(t.at);
      const [returnLine, returnColumn] = pos(toks[firstReturn].at);
      findings.push({ fn: b.name, hook: t.v, line, column, returnLine, returnColumn });
    }
  }
  return findings;
}

/* ---------- 守卫 ---------- */

const HERE = path.dirname(fileURLToPath(import.meta.url));
const WEB_SRC = path.resolve(HERE, '..', 'src');
/** 目前只守快捷对话抽屉这一个文件；别的页面要先人工确认扫描结论，再往这里加。 */
const GUARDED = ['host/quickchat/QuickChatWidget.tsx'];

const describeFinding = (rel: string, f: HookOrderFinding): string =>
  rel +
  ':' +
  f.line +
  ':' +
  f.column +
  ' 的 ' +
  f.hook +
  '（' +
  f.fn +
  '）在第 ' +
  f.returnLine +
  ' 行的 return 之后。早退一旦触发，这一次渲染就比上一次少一个 Hook，React 会卸载整棵树（整页白屏）。' +
  '把 Hook 挪到所有 return 之前，或改成只用 ref 与稳定 setter 的普通函数。';

test('quick chat drawer never calls a Hook after an early return', () => {
  for (const rel of GUARDED) {
    const source = fs.readFileSync(path.join(WEB_SRC, ...rel.split('/')), 'utf8');
    const findings = findHooksAfterEarlyReturn(source);
    assert.deepEqual(findings, [], findings.map((f) => describeFinding(rel, f)).join('\n'));
  }
});

/* ---------- 守卫自身的回归：事故事实的形状必须被抓住，几种容易误判的写法必须放过 ---------- */

/** 事故事实的形状：早退之后的 useCallback。第 4–7 行那个回调里的 return 与 void load() 都不是 Hook。 */
const incident = [
  'function QuickChatFloatingHost({ ctrl }: Props) {',
  '  const [sessions, setSessions] = useState([]);',
  '  const activeSessionIdRef = useRef(null);',
  '  const loadSessionDetail = useCallback(async () => {',
  '    if (!activeSessionIdRef.current) return;',
  '    void load();',
  '  }, []);',
  '  if (!ctrl.visible || !ctrl.config) return null;',
  '',
  '  const pinActiveSessionPrompt = useCallback(async (promptId: string) => {',
  '    const sessionId = activeSessionIdRef.current;',
  '    if (!sessionId) return;',
  '    setSessions((prev) => prev.map((item) => (item.id === sessionId ? item : item)));',
  '  }, []);',
  '',
  '  const selectSession = (sessionId: string) => {',
  '    if (!sessionId) return;',
  '    setSessions([]);',
  '  };',
  '  return <div>{sessions.map((s) => <span key={s}>{s}</span>)}</div>;',
  '}',
].join('\n');

test('the guard catches the incident shape: a Hook below the "drawer hidden" early return', () => {
  const findings = findHooksAfterEarlyReturn(incident);
  assert.deepEqual(
    findings.map((f) => [f.fn, f.hook, f.line, f.returnLine]),
    [['QuickChatFloatingHost', 'useCallback', 10, 8]],
  );
});

test('the guard catches custom Hooks, member Hooks and Hooks in JSX containers after an early return', () => {
  const flagged = [
    'function Row({ note }) {',
    '  if (!note) return <p>empty</p>;',
    '  const lang = useTheme().lang;',
    '  return (',
    '    <>',
    '      <b>{React.useState(0)}</b>',
    '      <i>{useSyncExternalStore?.(sub, get)}</i>',
    '    </>',
    '  );',
    '}',
  ].join('\n');
  assert.deepEqual(
    findHooksAfterEarlyReturn(flagged).map((f) => [f.hook, f.line]),
    [
      ['useTheme', 3],
      ['useState', 6],
      ['useSyncExternalStore', 7],
    ],
  );
});

test('the guard ignores Hooks above the return, and returns inside nested callbacks', () => {
  const clean = [
    'const cached = useMemo(() => 1, []);',
    'function Panel({ open, onPick }: { open: boolean; onPick: (id: string) => void }) {',
    '  const [id, setId] = useState(cached);',
    '  useEffect(() => {',
    '    if (!open) return;',
    '    setId(open ? "a" : "b");',
    '  }, [open]);',
    '  if (!open) {',
    '    return null;',
    '  }',
    '  const pick = (next: string) => {',
    '    if (next === id) return;',
    '    setId(next);',
    '    onPick(next);',
    '  };',
    '  const byId = new Map<string, string>([[id, id]]);',
    '  async function load(next: string) {',
    '    if (!next) return;',
    '    const res = await fetch("/api");',
    '    return res.json();',
    '  }',
    '  return <button onClick={() => void load(id).then(pick)}>use</button>;',
    '}',
  ].join('\n');
  assert.deepEqual(findHooksAfterEarlyReturn(clean), []);
});

test('the guard is not thrown off by JSX text, strings, templates, comments, regexes and generics', () => {
  const noisy = [
    "const slash = note.length / 2 / 3; // return useMemo(() => 1, []) 注释里的不算",
    "const re = /return useState\\(/g;",
    'const tagged = `a ${note b`;',
    'const pick = <T,>(x: T) => x;',
    'const id = <T extends object>(x: T) => x;',
    'type Fn = <T>(x: T) => T;',
    'const box = <Foo<Bar<number>> x={note as unknown} />;',
    'function Row({ note }: { note: string }) {',
    "  // 'return useMemo()'：注释里的不算",
    "  const text = note || `it's not a 'hook': ${note {1 < 2 ? 'a' : 'b'}`;",
    "  const quoted = \"don't // return useEffect(() => 1, [])\";",
    '  const lang = useTheme().lang;',
    '  const ratio = note.length / 2 / 3;',
    '  if (!note) {',
    "    return <p title=\"a > b\">don't <!-- return useContext(x) -->{note} {/* useLayoutEffect() */}</p>;",
    '  }',
    '  const onClick = () => {',
    '    if (note === "return useState(0)") return;',
    '    return <b>{note}</b>;',
    '  };',
    '  return (',
    '    <>',
    "      <ul>{[1, 2].map((n) => <li key={n}>{n < 1 ? 'a' : 'b'}</li>)}</ul>",
    '    </>',
    '  );',
    '}',
  ].join('\n');
  assert.deepEqual(findHooksAfterEarlyReturn(noisy), []);

  // 泛型箭头之后若真的有 Hook 落在早退后面，也必须抓得到（说明扫描没有被泛型带偏）。
  const late = ['const pick = <T,>(x: T) => x;', 'function Row({ note }) {', '  if (!note) return null;', '  useEffect(() => {}, []);', '}'].join(
    '\n',
  );
  assert.deepEqual(
    findHooksAfterEarlyReturn(late).map((f) => [f.hook, f.line, f.returnLine]),
    [['useEffect', 4, 3]],
  );
});

test('a Hook written inside a return statement only counts when an earlier return exists', () => {
  const ok = [
    'function useTheme() {',
    '  return useContext(ThemeContext);',
    '}',
    'function useLang(t) {',
    '  return useMemo(() => t.lang, [t]);',
    '}',
  ].join('\n');
  assert.deepEqual(findHooksAfterEarlyReturn(ok), []);

  // 把 Hook 挪进最后的 return 并不能修好 Hook 顺序：前面已经有会提前结束这次渲染的 return。
  const bad = ['function Row({ note }) {', '  if (!note) return null;', '  return useMemo(() => note, [note]);', '}'].join('\n');
  assert.deepEqual(
    findHooksAfterEarlyReturn(bad).map((f) => [f.hook, f.line, f.returnLine]),
    [['useMemo', 3, 2]],
  );
});

test('an early return without a semicolon still counts (automatic semicolon insertion)', () => {
  const asi = [
    'function Row({ note }) {',
    '  if (!note) return',
    '  useEffect(() => {}, [])',
    '  return <div>{useTheme().lang}</div>',
    '}',
  ].join('\n');
  assert.deepEqual(
    findHooksAfterEarlyReturn(asi).map((f) => [f.hook, f.line]),
    [
      ['useEffect', 3],
      ['useTheme', 4],
    ],
  );
});

test('Hook definitions, type references and method shorthands are not calls', () => {
  const source = [
    'function useThing<T>(value: T) {',
    '  if (!value) return null;',
    '  const api: useThing<T> = value;',
    '  return { useThing() { return 1; } };',
    '}',
  ].join('\n');
  assert.deepEqual(findHooksAfterEarlyReturn(source), []);
});