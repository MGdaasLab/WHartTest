/**
 * 差异说明的纯函数（AI 差异说明设计细则 §1、§2）：对比详情下方那一块该不该出、取到的响应怎样归一化、此刻处于哪个状态、
 * 那颗「生成」按钮落在哪、要不要强制重跑、元信息行是什么。区块（VersionsPage.changeDocSection.tsx）只按这里的结论渲染；
 * 零运行时依赖，apps/web/tests 在 node 里直接驱动。
 *
 * - 只在这一对取到了变更时才出（changeDocApplicable）：变更加载中 / 没取到 / 提交与文件都为空时不出，也不出网。
 *   服务端说这一对没有可描述的变更（empty）、或变更本身没取到（unavailable）时同样不出——后者的原因与重试在对比详情的提示里。
 * - 界面上任何时刻至多一颗「生成」按钮（changeDocButton），「生成」「重新生成」「重试」是同一个动作、只是说法不同：
 *   它落在解释原因的那句话旁边——没有文档时在正文开头，文档过期 / 上一次生成失败时在那条提示里，其余在标题行。
 * - 要不要强制重跑只看手里的文档过没过期（changeDocRegenerate）：未过期的文档服务端会原样返回，这才需要 `regenerate`。
 */
import type { ChangeDoc, ChangeDocState, ChangeDocStatus, Changeset } from '../shared/types';
import type { VersionsCopy } from './VersionsPage.copy';

/** 这一对取到了变更（提交或文件不为零）才出差异说明；变更加载中、没取到、没有变更都不出，也不出网。 */
export function changeDocApplicable(data: Changeset | null): boolean {
  return data !== null && data.status === 'ready' && (data.commits.length > 0 || data.files.length > 0);
}

const STATUSES: readonly ChangeDocStatus[] = ['none', 'ready', 'stale', 'empty', 'unavailable'];

const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null;

const text = (value: unknown): string => (typeof value === 'string' ? value : '');

const count = (value: unknown): number => (typeof value === 'number' && Number.isFinite(value) ? value : 0);

/** 一份可渲染的文档；`content` 不是非空字符串（或根本不是对象）就是没有。 */
function normalizeDoc(raw: unknown): ChangeDoc | null {
  if (!isRecord(raw)) return null;
  const content = text(raw.content);
  if (!content.trim()) return null;
  const basis = isRecord(raw.basis) ? raw.basis : {};
  return {
    content,
    lang: raw.lang === 'en' ? 'en' : 'zh',
    model: text(raw.model),
    generatedAt: text(raw.generatedAt),
    generatedByName: text(raw.generatedByName),
    basis: {
      commits: count(basis.commits),
      files: count(basis.files),
      chunks: count(basis.chunks),
      truncated: basis.truncated === true,
      repos: count(basis.repos),
    },
  };
}

/**
 * 取到的响应在边界归一化（只认契约里的形状，不依赖字段的非空）：认不出的状态按 `unavailable`（不出这一块）；
 * 文本字段不是字符串按 `""`、依据里的数不是有限数按 0；只有 `ready` / `stale` 带文档，这两种状态却没带出一份可渲染的文档时
 * 按 `none`（给「生成」，不出一块只有标题的空区块）。
 */
export function normalizeChangeDoc(raw?: unknown): ChangeDocState {
  const source = isRecord(raw) ? raw : {};
  const status = STATUSES.find((item) => item === source.status) ?? 'unavailable';
  const doc = status === 'ready' || status === 'stale' ? normalizeDoc(source.doc) : null;
  if (doc) return { status, doc };
  return { status: status === 'ready' || status === 'stale' ? 'none' : status, doc: null };
}

/** 一次生成失败的记录：`error` 是接口错误（界面经 configErrorMessage 翻译）；null = 接口成功了却没带回可渲染的文档，只出标题。 */
export interface ChangeDocFailure {
  error: unknown;
}

/** 区块的状态：`loading` / `failed` 是还没拿到服务端的状态（取状态在途 / 失败）；`loaded` 之后「生成」只改 `busy` 与 `failure`。 */
export type ChangeDocFetch =
  | { kind: 'loading' }
  | { kind: 'failed'; error: unknown }
  | { kind: 'loaded'; data: ChangeDocState; busy: boolean; failure: ChangeDocFailure | null };

export type ChangeDocView =
  /** 服务端说这一对没有可描述的变更，或变更本身没取到：不出这一块。 */
  | { kind: 'hidden' }
  | { kind: 'loading' }
  | { kind: 'loadFailed'; error: unknown }
  /** 还没有文档：按钮 + 范围说明。 */
  | { kind: 'none'; busy: boolean; failure: ChangeDocFailure | null }
  /** 有文档（过期与否都照常渲染）；`failure` 是重新生成失败。 */
  | { kind: 'doc'; doc: ChangeDoc; stale: boolean; busy: boolean; failure: ChangeDocFailure | null };

/** 此刻处于哪个状态：有文档就是文档（过期的也是），其次看服务端的状态。 */
export function changeDocView(state: ChangeDocFetch): ChangeDocView {
  if (state.kind === 'loading') return { kind: 'loading' };
  if (state.kind === 'failed') return { kind: 'loadFailed', error: state.error };
  const { data, busy, failure } = state;
  if (data.doc) return { kind: 'doc', doc: data.doc, stale: data.status === 'stale', busy, failure };
  if (data.status !== 'none') return { kind: 'hidden' };
  return { kind: 'none', busy, failure };
}

export type ChangeDocAction = 'generate' | 'regenerate' | 'retry';

/** 那颗「生成」按钮：此刻的动作与落点（正文开头 / 标题行 / 提示里）。 */
export type ChangeDocButton =
  | { action: 'generate'; at: 'body' }
  | { action: 'regenerate'; at: 'header' }
  | { action: 'regenerate' | 'retry'; at: 'hint' };

/** 此刻那颗「生成」按钮（任何时刻至多一颗）；null = 这一刻没有（取状态在途 / 失败，或整块不出）。 */
export function changeDocButton(view: ChangeDocView): ChangeDocButton | null {
  if (view.kind === 'none') return view.failure ? { action: 'retry', at: 'hint' } : { action: 'generate', at: 'body' };
  if (view.kind !== 'doc') return null;
  // 上一次生成失败、文档过期：按钮落在那条提示里（原因就在旁边），标题行不再放一颗做同一件事的。
  if (view.failure) return { action: 'retry', at: 'hint' };
  if (view.stale) return { action: 'regenerate', at: 'hint' };
  return { action: 'regenerate', at: 'header' };
}

/**
 * 「生成」要不要带 `regenerate`：只有手里的文档未过期（ready）时服务端才会把它原样返回，这才需要强制重跑；
 * 还没有文档、文档已过期时服务端照样生成，不必带（周段摘要照旧走缓存）。
 */
export function changeDocRegenerate(data: ChangeDocState): boolean {
  return data.status === 'ready';
}

/** 底部一行元信息：模型 · 生成时间 · 生成人 · 依据；没有的项不出现，分隔符是「 · 」。 */
export function changeDocMeta(
  doc: ChangeDoc,
  copy: VersionsCopy['changeDoc'],
  formatTime: (iso: string) => string,
): string {
  const { commits, files, chunks, truncated } = doc.basis;
  const basis =
    commits || files || chunks
      ? truncated
        ? copy.basisTruncated(commits, files, chunks)
        : copy.basis(commits, files, chunks)
      : '';
  const generatedAt = doc.generatedAt ? formatTime(doc.generatedAt) : '';
  return [doc.model, generatedAt, doc.generatedByName, basis].filter(Boolean).join(' · ');
}
