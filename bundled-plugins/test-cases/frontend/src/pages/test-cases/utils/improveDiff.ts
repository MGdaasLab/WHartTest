import type { CaseStep, TestCase } from '../../../types';
import { toCaseSteps } from './steps';

/** One token in a before / after text diff. */
export type DiffTokenKind = 'same' | 'del' | 'ins';

export interface DiffToken {
  kind: DiffTokenKind;
  text: string;
}

export interface TextDiff {
  /** Tokens shown in the "current" column: `same` + `del`. */
  before: DiffToken[];
  /** Tokens shown in the "suggested" column: `same` + `ins`. */
  after: DiffToken[];
  changed: boolean;
}

export type StepDiffRow =
  | { kind: 'same'; index: number; step: CaseStep }
  | {
      kind: 'modified';
      beforeIndex: number;
      afterIndex: number;
      before: CaseStep;
      after: CaseStep;
      beforeText: DiffToken[];
      afterText: DiffToken[];
    }
  | { kind: 'added'; afterIndex: number; step: CaseStep }
  | { kind: 'removed'; beforeIndex: number; step: CaseStep };

/** CJK characters compare one by one; Latin words, runs of whitespace and punctuation stay whole. */
const TOKEN_PATTERN = /[\u3400-\u9fff\uf900-\ufaff]|[A-Za-z0-9_]+|\s+|[^\s]/gu;
const MAX_TOKENS = 1200;
const MAX_CELLS = 400_000;

type OpKind = DiffTokenKind;

function tokenize(text: string): string[] {
  return text.match(TOKEN_PATTERN) || [];
}

function pushOp(ops: DiffToken[], kind: OpKind, text: string): void {
  if (!text) return;
  const last = ops[ops.length - 1];
  if (last && last.kind === kind) last.text += text;
  else ops.push({ kind, text });
}

function coalesce(tokens: DiffToken[]): DiffToken[] {
  const out: DiffToken[] = [];
  for (const token of tokens) {
    const last = out[out.length - 1];
    if (last && last.kind === token.kind) last.text += token.text;
    else out.push({ ...token });
  }
  return out;
}

/** LCS word diff with common prefix / suffix stripped first; oversized middles degrade to replace. */
function tokenOps(before: string[], after: string[]): DiffToken[] {
  const ops: DiffToken[] = [];
  let start = 0;
  while (start < before.length && start < after.length && before[start] === after[start]) {
    pushOp(ops, 'same', before[start]);
    start += 1;
  }
  let endBefore = before.length;
  let endAfter = after.length;
  const tail: string[] = [];
  while (endBefore > start && endAfter > start && before[endBefore - 1] === after[endAfter - 1]) {
    tail.push(before[endBefore - 1]);
    endBefore -= 1;
    endAfter -= 1;
  }
  const midBefore = before.slice(start, endBefore);
  const midAfter = after.slice(start, endAfter);
  if (midBefore.length || midAfter.length) {
    const tooLarge = midBefore.length > MAX_TOKENS
      || midAfter.length > MAX_TOKENS
      || (midBefore.length + 1) * (midAfter.length + 1) > MAX_CELLS;
    if (!midBefore.length || !midAfter.length || tooLarge) {
      for (const token of midBefore) pushOp(ops, 'del', token);
      for (const token of midAfter) pushOp(ops, 'ins', token);
    } else {
      const width = midAfter.length + 1;
      const dp = new Int32Array((midBefore.length + 1) * width);
      for (let i = midBefore.length - 1; i >= 0; i -= 1) {
        for (let j = midAfter.length - 1; j >= 0; j -= 1) {
          dp[i * width + j] = midBefore[i] === midAfter[j]
            ? dp[(i + 1) * width + j + 1] + 1
            : Math.max(dp[(i + 1) * width + j], dp[i * width + j + 1]);
        }
      }
      let i = 0;
      let j = 0;
      while (i < midBefore.length && j < midAfter.length) {
        if (midBefore[i] === midAfter[j]) {
          pushOp(ops, 'same', midBefore[i]);
          i += 1;
          j += 1;
        } else if (dp[(i + 1) * width + j] >= dp[i * width + j + 1]) {
          pushOp(ops, 'del', midBefore[i]);
          i += 1;
        } else {
          pushOp(ops, 'ins', midAfter[j]);
          j += 1;
        }
      }
      while (i < midBefore.length) {
        pushOp(ops, 'del', midBefore[i]);
        i += 1;
      }
      while (j < midAfter.length) {
        pushOp(ops, 'ins', midAfter[j]);
        j += 1;
      }
    }
  }
  for (let k = tail.length - 1; k >= 0; k -= 1) pushOp(ops, 'same', tail[k]);
  return ops;
}

/** Word-level diff for one text field, split into the current and suggested columns. */
export function diffText(before: string, after: string): TextDiff {
  const oldText = before ?? '';
  const newText = after ?? '';
  if (oldText === newText) {
    return {
      before: oldText ? [{ kind: 'same', text: oldText }] : [],
      after: newText ? [{ kind: 'same', text: newText }] : [],
      changed: false,
    };
  }
  const ops = tokenOps(tokenize(oldText), tokenize(newText));
  const beforeTokens: DiffToken[] = [];
  const afterTokens: DiffToken[] = [];
  for (const op of ops) {
    if (op.kind === 'same') {
      beforeTokens.push({ kind: 'same', text: op.text });
      afterTokens.push({ kind: 'same', text: op.text });
    } else if (op.kind === 'del') {
      beforeTokens.push({ kind: 'del', text: op.text });
    } else {
      afterTokens.push({ kind: 'ins', text: op.text });
    }
  }
  return { before: coalesce(beforeTokens), after: coalesce(afterTokens), changed: true };
}

/** The current value a field suggestion is compared against. */
export function suggestionBeforeValue(
  caseItem: TestCase | null,
  field: string,
): string | CaseStep[] {
  if (!caseItem) return '';
  switch (field) {
    case 'title':
      return String(caseItem.title ?? '');
    case 'priority':
      return String(caseItem.priority ?? '');
    case 'preconditions':
      return String(caseItem.preconditions ?? '');
    case 'steps':
      return toCaseSteps(caseItem.steps);
    case 'remark':
      return String(caseItem.remark ?? '');
    default:
      return '';
  }
}

function normalizeText(value: string): string {
  return value.replace(/\r\n/g, '\n').trim();
}

/** True when applying a suggestion would leave the field unchanged (step numbering ignored). */
export function isSuggestionNoop(
  field: string,
  before: string | CaseStep[],
  after: string | CaseStep[],
): boolean {
  if (field === 'steps') {
    const oldSteps = toCaseSteps(before);
    const newSteps = toCaseSteps(after);
    if (oldSteps.length !== newSteps.length) return false;
    return oldSteps.every((step, index) => (
      normalizeText(step.action) === normalizeText(newSteps[index].action)
      && normalizeText(step.expected) === normalizeText(newSteps[index].expected)
    ));
  }
  const oldText = normalizeText(String(before ?? ''));
  const newText = normalizeText(String(after ?? ''));
  if (field === 'priority') return oldText.toUpperCase() === newText.toUpperCase();
  return oldText === newText;
}

/** Content identity of the fields AI suggestions replace; a change invalidates cached advice. */
export function caseContentFingerprint(caseItem: TestCase | null): string {
  if (!caseItem) return '';
  return JSON.stringify([
    String(caseItem.title ?? '').trim(),
    String(caseItem.priority ?? '').trim(),
    String(caseItem.preconditions ?? '').trim(),
    toCaseSteps(caseItem.steps).map((step) => [step.action.trim(), step.expected.trim()]),
    String(caseItem.remark ?? '').trim(),
  ]);
}

export function formatStepText(step: CaseStep): string {
  const action = (step.action || '').trim();
  const expected = (step.expected || '').trim();
  if (action && expected) return `${action} → ${expected}`;
  return action || expected;
}

function stepSignature(step: CaseStep): string {
  return `${step.action.trim()}\u0000${step.expected.trim()}`;
}

/**
 * Align old and new step arrays with LCS: unchanged steps stay single rows, while deleted and
 * inserted steps inside one change block pair up as modified rows so only the changed tokens show.
 */
export function diffSteps(beforeSteps: CaseStep[], afterSteps: CaseStep[]): StepDiffRow[] {
  const oldSteps = toCaseSteps(beforeSteps);
  const newSteps = toCaseSteps(afterSteps);
  const oldSig = oldSteps.map(stepSignature);
  const newSig = newSteps.map(stepSignature);
  const width = newSteps.length + 1;
  const dp = new Int32Array((oldSteps.length + 1) * width);
  for (let i = oldSteps.length - 1; i >= 0; i -= 1) {
    for (let j = newSteps.length - 1; j >= 0; j -= 1) {
      dp[i * width + j] = oldSig[i] === newSig[j]
        ? dp[(i + 1) * width + j + 1] + 1
        : Math.max(dp[(i + 1) * width + j], dp[i * width + j + 1]);
    }
  }
  type RawOp = { kind: 'same' | 'del' | 'ins'; oldIndex: number; newIndex: number };
  const raw: RawOp[] = [];
  let i = 0;
  let j = 0;
  while (i < oldSteps.length && j < newSteps.length) {
    if (oldSig[i] === newSig[j]) {
      raw.push({ kind: 'same', oldIndex: i, newIndex: j });
      i += 1;
      j += 1;
    } else if (dp[(i + 1) * width + j] >= dp[i * width + j + 1]) {
      raw.push({ kind: 'del', oldIndex: i, newIndex: j });
      i += 1;
    } else {
      raw.push({ kind: 'ins', oldIndex: i, newIndex: j });
      j += 1;
    }
  }
  while (i < oldSteps.length) {
    raw.push({ kind: 'del', oldIndex: i, newIndex: j });
    i += 1;
  }
  while (j < newSteps.length) {
    raw.push({ kind: 'ins', oldIndex: i, newIndex: j });
    j += 1;
  }

  const rows: StepDiffRow[] = [];
  let cursor = 0;
  while (cursor < raw.length) {
    const op = raw[cursor];
    if (op.kind === 'same') {
      rows.push({ kind: 'same', index: op.newIndex + 1, step: newSteps[op.newIndex] });
      cursor += 1;
      continue;
    }
    const deleted: number[] = [];
    const inserted: number[] = [];
    while (cursor < raw.length && raw[cursor].kind !== 'same') {
      if (raw[cursor].kind === 'del') deleted.push(raw[cursor].oldIndex);
      else inserted.push(raw[cursor].newIndex);
      cursor += 1;
    }
    const paired = Math.min(deleted.length, inserted.length);
    for (let k = 0; k < paired; k += 1) {
      const oldStep = oldSteps[deleted[k]];
      const newStep = newSteps[inserted[k]];
      const textDiff = diffText(formatStepText(oldStep), formatStepText(newStep));
      rows.push({
        kind: 'modified',
        beforeIndex: deleted[k] + 1,
        afterIndex: inserted[k] + 1,
        before: oldStep,
        after: newStep,
        beforeText: textDiff.before,
        afterText: textDiff.after,
      });
    }
    for (let k = paired; k < deleted.length; k += 1) {
      rows.push({ kind: 'removed', beforeIndex: deleted[k] + 1, step: oldSteps[deleted[k]] });
    }
    for (let k = paired; k < inserted.length; k += 1) {
      rows.push({ kind: 'added', afterIndex: inserted[k] + 1, step: newSteps[inserted[k]] });
    }
  }
  return rows;
}
