/**
 * 差异说明的纯逻辑（pages/project/versions/VersionsPage.changeDoc.ts，零运行时依赖）：
 * - 这一块该不该出：只有这一对取到了变更（ready 且提交或文件不为零）才出，不出网的几种情况都不出。
 * - 取到的响应在边界的归一化：认不出的状态、`doc` 为 null 或内容为空、字段不是约定的类型，都按安全值处理。
 * - 此刻处于哪个状态（不出 / 加载中 / 取状态失败 / 还没有文档 / 有文档——过期的也照常渲染）。
 * - 任何时刻至多一颗「生成」按钮，它落在解释原因的那句话旁边；要不要强制重跑只看手里的文档过没过期；元信息行。
 * - 文案 zh / en 对称；差异说明的三个失败码与 agent_runner_unavailable 在两种语言里都有本地文案。
 *
 * 区块的接线（取状态、生成、迟到回包的丢弃、复制反馈）在仓外浏览器冒烟里验；这里跑的是它依据的纯函数。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { configErrorCopy, localMessage } from '../src/pages/project/shared/configLookup.ts';
import type { ChangeDoc, ChangeDocBasis, ChangeDocState, Changeset } from '../src/pages/project/shared/types.ts';
import {
  changeDocApplicable,
  changeDocButton,
  changeDocMeta,
  changeDocRegenerate,
  changeDocView,
  normalizeChangeDoc,
  type ChangeDocView,
} from '../src/pages/project/versions/VersionsPage.changeDoc.ts';
import { versionsCopy } from '../src/pages/project/versions/VersionsPage.copy.ts';

const LANGUAGES = ['zh', 'en'] as const;
const CJK = /[一-鿿]/;

const commit = {
  sha: 'a'.repeat(40),
  parents: [],
  authorName: 'u',
  authorEmail: 'u@example.com',
  authorTime: 0,
  committerName: 'u',
  committerEmail: 'u@example.com',
  commitTime: 0,
  summary: 'x',
  repoId: 'r-api',
  repoName: 'api',
};

/** 取到了变更的一对（一个提交、一个文件）。 */
const changeset = (patch: Partial<Changeset> = {}): Changeset => ({
  versionId: 'v2',
  status: 'ready',
  baseline: { versionId: 'v1', name: 'v1' },
  summary: { commits: 1, files: 1, contributors: 1 },
  commits: [commit],
  files: [{ path: 'a.ts', status: 'modified', repoId: 'r-api', repoName: 'api' }],
  contributors: [{ name: 'u', email: 'u@example.com', commits: 1 }],
  failed: [],
  withoutBaseline: [],
  reversed: [],
  truncated: false,
  computedAt: null,
  ...patch,
});

const basis = (patch: Partial<ChangeDocBasis> = {}): ChangeDocBasis => ({ commits: 12, files: 34, chunks: 3, truncated: false, repos: 1, ...patch });

const doc = (patch: Partial<ChangeDoc> = {}): ChangeDoc => ({
  content: '## 概览\n这次变更……',
  lang: 'zh',
  model: 'Claude Sonnet 4.5',
  generatedAt: '2026-11-30T10:00:00+00:00',
  generatedByName: '张三',
  basis: basis(),
  ...patch,
});

const ready = (patch: Partial<ChangeDocState> = {}): ChangeDocState => ({ status: 'ready', doc: doc(), ...patch });

test('the block shows only once this pair has changes: ready with commits or files, nothing while loading, not fetched or empty', () => {
  // 变更加载中 / 整单失败：没有数据，不出（也不出网）。
  assert.equal(changeDocApplicable(null), false);
  assert.equal(changeDocApplicable(changeset()), true);
  // 只有提交、只有文件都算有变更。
  assert.equal(changeDocApplicable(changeset({ files: [] })), true);
  assert.equal(changeDocApplicable(changeset({ commits: [] })), true);
  // 提交与文件都为空：没有可描述的东西。
  assert.equal(changeDocApplicable(changeset({ commits: [], files: [] })), false);
  // 全部没取到、没有基线：即便合计里有数、清单里碰巧有条目也不出（只认 ready）。
  assert.equal(changeDocApplicable(changeset({ status: 'unavailable' })), false);
  assert.equal(changeDocApplicable(changeset({ status: 'no_baseline' })), false);
  assert.equal(changeDocApplicable(changeset({ status: 'unavailable', commits: [], files: [] })), false);
  // 部分仓库没取到：取到的变更照常算；清单被截断也算。
  assert.equal(
    changeDocApplicable(
      changeset({ failed: [{ repoId: 'r-svc', repoName: 'svc', ref: 'refs/heads/main', error: { code: 'remote_unreachable', message: 'x' } }] }),
    ),
    true,
  );
  assert.equal(changeDocApplicable(changeset({ truncated: true })), true);
});

test('the response is normalised at the boundary: unknown status, doc that is null or empty, text and counts of the wrong type', () => {
  assert.deepEqual(normalizeChangeDoc(ready()), ready());
  const stale = ready({ status: 'stale' });
  assert.deepEqual(normalizeChangeDoc(stale), stale);
  assert.deepEqual(normalizeChangeDoc({ status: 'none', doc: null }), { status: 'none', doc: null });
  // ready / stale 却没带出可渲染的文档（doc 为 null、内容空白、根本没给）：按「没有文档」给按钮，不出一块只有标题的空区块。
  for (const status of ['ready', 'stale']) {
    assert.deepEqual(normalizeChangeDoc({ status, doc: null }), { status: 'none', doc: null }, `${status} + doc null`);
    assert.deepEqual(normalizeChangeDoc({ status, doc: doc({ content: ' \n ' }) }), { status: 'none', doc: null }, `${status} + 空白内容`);
    assert.deepEqual(normalizeChangeDoc({ status, doc: 'text' }), { status: 'none', doc: null }, `${status} + doc 不是对象`);
    assert.deepEqual(normalizeChangeDoc({ status }), { status: 'none', doc: null }, `${status} + 没给 doc`);
  }
  // 不带文档的三种状态即便带着文档也不渲染：以状态为准。
  for (const status of ['none', 'empty', 'unavailable']) {
    assert.deepEqual(normalizeChangeDoc({ status, doc: doc() }), { status, doc: null }, status);
  }
  // 认不出的状态、没有响应体：按 unavailable（不出这一块），不抛。
  for (const raw of [{ status: 'paused' }, { status: 7 }, {}, undefined, null, 'x', 42]) {
    assert.deepEqual(normalizeChangeDoc(raw), { status: 'unavailable', doc: null }, String(raw));
  }
  // 文本字段不是字符串按 ""；依据里的数不是有限数按 0，truncated 只认 true；lang 只认 en。
  const broken = normalizeChangeDoc({
    status: 'ready',
    doc: { content: 'ok', lang: 'fr', model: 7, generatedAt: null, generatedByName: {}, basis: basis({ commits: '12' as unknown as number, files: Number.NaN, truncated: 'yes' as unknown as boolean, repos: 2 }) },
  });
  assert.deepEqual(broken, {
    status: 'ready',
    doc: { content: 'ok', lang: 'zh', model: '', generatedAt: '', generatedByName: '', basis: { commits: 0, files: 0, chunks: 3, truncated: false, repos: 2 } },
  });
  assert.equal(normalizeChangeDoc({ status: 'stale', doc: { content: 'ok', lang: 'en' } }).doc?.lang, 'en');
  // 依据没给 / 不是对象 / 是 null：全部按 0。
  const zeros = { commits: 0, files: 0, chunks: 0, truncated: false, repos: 0 };
  assert.deepEqual(normalizeChangeDoc({ status: 'ready', doc: { content: 'ok' } }).doc?.basis, zeros);
  assert.deepEqual(normalizeChangeDoc({ status: 'ready', doc: { content: 'ok', basis: 'nope' } }).doc?.basis, zeros);
  assert.deepEqual(normalizeChangeDoc({ status: 'ready', doc: { content: 'ok', basis: null } }).doc?.basis, zeros);
});

test('which state the block is in: hidden, loading, load failed, no doc yet, or a doc (stale ones render too)', () => {
  assert.deepEqual(changeDocView({ kind: 'loading' }), { kind: 'loading' });
  const error = new Error('boom');
  assert.deepEqual(changeDocView({ kind: 'failed', error }), { kind: 'loadFailed', error });
  // 还没有文档：生成中 / 上一次生成失败的标记跟着走。
  const none: ChangeDocState = { status: 'none', doc: null };
  assert.deepEqual(changeDocView({ kind: 'loaded', data: none, busy: false, failure: null }), { kind: 'none', busy: false, failure: null });
  assert.deepEqual(changeDocView({ kind: 'loaded', data: none, busy: true, failure: null }), { kind: 'none', busy: true, failure: null });
  const failure = { error };
  assert.deepEqual(changeDocView({ kind: 'loaded', data: none, busy: false, failure }), { kind: 'none', busy: false, failure });
  // 服务端说这一对没有可描述的变更 / 变更本身没取到：不出。
  for (const status of ['empty', 'unavailable'] as const) {
    assert.deepEqual(changeDocView({ kind: 'loaded', data: { status, doc: null }, busy: false, failure: null }), { kind: 'hidden' }, status);
  }
  // 有文档：过期的也照常是文档，只是标出来；生成中、重新生成失败的标记照带。
  assert.deepEqual(changeDocView({ kind: 'loaded', data: ready(), busy: false, failure: null }), {
    kind: 'doc',
    doc: doc(),
    stale: false,
    busy: false,
    failure: null,
  });
  assert.deepEqual(changeDocView({ kind: 'loaded', data: ready({ status: 'stale' }), busy: true, failure: null }), {
    kind: 'doc',
    doc: doc(),
    stale: true,
    busy: true,
    failure: null,
  });
  assert.deepEqual(changeDocView({ kind: 'loaded', data: ready(), busy: false, failure }), {
    kind: 'doc',
    doc: doc(),
    stale: false,
    busy: false,
    failure,
  });
});

test('at most one generate button at a time, sitting next to the sentence that explains it', () => {
  const none = (busy = false, failed = false): ChangeDocView => ({ kind: 'none', busy, failure: failed ? { error: null } : null });
  const withDoc = (stale = false, busy = false, failed = false): ChangeDocView => ({
    kind: 'doc',
    doc: doc(),
    stale,
    busy,
    failure: failed ? { error: null } : null,
  });
  // 还没有文档：按钮在正文开头（生成中也在原位，只是变加载态）；上一次生成失败时它成了提示里的「重试」。
  assert.deepEqual(changeDocButton(none()), { action: 'generate', at: 'body' });
  assert.deepEqual(changeDocButton(none(true)), { action: 'generate', at: 'body' });
  assert.deepEqual(changeDocButton(none(false, true)), { action: 'retry', at: 'hint' });
  assert.deepEqual(changeDocButton(none(true, true)), { action: 'retry', at: 'hint' });
  // 有文档且没过期：「重新生成」在标题行（重新生成中也在原位）。
  assert.deepEqual(changeDocButton(withDoc()), { action: 'regenerate', at: 'header' });
  assert.deepEqual(changeDocButton(withDoc(false, true)), { action: 'regenerate', at: 'header' });
  // 文档过期：按钮落在过期提示里，标题行不再放一颗做同一件事的。
  assert.deepEqual(changeDocButton(withDoc(true)), { action: 'regenerate', at: 'hint' });
  assert.deepEqual(changeDocButton(withDoc(true, true)), { action: 'regenerate', at: 'hint' });
  // 上一次重新生成失败：按失败算——按钮是失败提示里的「重试」，哪怕文档同时已过期。
  assert.deepEqual(changeDocButton(withDoc(false, false, true)), { action: 'retry', at: 'hint' });
  assert.deepEqual(changeDocButton(withDoc(true, false, true)), { action: 'retry', at: 'hint' });
  assert.deepEqual(changeDocButton(withDoc(true, true, true)), { action: 'retry', at: 'hint' });
  // 整块不出、取状态在途 / 失败：没有生成按钮（取状态失败的「重试」重取状态，不是生成）。
  const idle: ChangeDocView[] = [{ kind: 'hidden' }, { kind: 'loading' }, { kind: 'loadFailed', error: null }];
  for (const view of idle) assert.equal(changeDocButton(view), null, view.kind);
});

test('regenerate is forced only while the doc in hand is fresh: a stale or missing doc never makes the server return the old one', () => {
  assert.equal(changeDocRegenerate(ready()), true);
  assert.equal(changeDocRegenerate(ready({ status: 'stale' })), false);
  assert.equal(changeDocRegenerate({ status: 'none', doc: null }), false);
});

test('the meta line reads model · generated at · generated by · basis, skips what is missing and spells out a truncated basis', () => {
  const format = (iso: string) => `<${iso}>`;
  for (const language of LANGUAGES) {
    const t = versionsCopy(language).changeDoc;
    const at = '<2026-11-30T10:00:00+00:00>';
    assert.equal(changeDocMeta(doc(), t, format), ['Claude Sonnet 4.5', at, '张三', t.basis(12, 34, 3)].join(' · '));
    // 清单被截断：依据换成带说明的那句。
    const truncated = changeDocMeta(doc({ basis: basis({ truncated: true }) }), t, format);
    assert.equal(truncated, ['Claude Sonnet 4.5', at, '张三', t.basisTruncated(12, 34, 3)].join(' · '));
    assert.notEqual(truncated, changeDocMeta(doc(), t, format));
    // 没有的项不出现：时间只经格式化函数（原样 ISO 不进界面）。
    assert.equal(changeDocMeta(doc({ model: '', generatedByName: '' }), t, format), [at, t.basis(12, 34, 3)].join(' · '));
    assert.equal(changeDocMeta(doc({ model: '', generatedAt: '' }), t, format), ['张三', t.basis(12, 34, 3)].join(' · '));
    // 依据全是 0（没给）：不出「依据 0 个……」；什么都没有就是空行。
    const nothing = basis({ commits: 0, files: 0, chunks: 0, truncated: true });
    assert.equal(changeDocMeta(doc({ basis: nothing }), t, format), ['Claude Sonnet 4.5', at, '张三'].join(' · '));
    assert.equal(changeDocMeta(doc({ model: '', generatedAt: '', generatedByName: '', basis: nothing }), t, format), '');
  }
});

test('the change-doc copy is symmetric in zh / en and carries its variables', () => {
  const texts = ['title', 'aiTag', 'scope', 'generate', 'loading', 'loadFailed', 'generating', 'generateFailed', 'regenerate', 'copy', 'stale'] as const;
  for (const language of LANGUAGES) {
    const t = versionsCopy(language).changeDoc;
    for (const key of texts) {
      const text: string = t[key];
      assert.equal(typeof text, 'string', `${language} changeDoc.${key} 不是字符串`);
      assert.ok(text.trim().length > 0, `${language} changeDoc.${key} 为空`);
      assert.equal(CJK.test(text), language === 'zh', `${language} changeDoc.${key} 的语言不对`);
    }
    // 生成中与加载中不是同一句：加载的是状态，生成的是内容（可能要几十秒）。
    assert.notEqual(t.generating, t.loading);
    assert.notEqual(t.generateFailed, t.loadFailed);
    for (const [commits, files, chunks] of [
      [12, 34, 3],
      [1, 1, 1],
    ]) {
      for (const line of [t.basis(commits, files, chunks), t.basisTruncated(commits, files, chunks)]) {
        for (const value of [commits, files, chunks]) assert.ok(line.includes(String(value)), `${language} 依据 ${line} 带上 ${value}`);
      }
    }
  }
  // 英文按个数变形，单复数不折叠成同一句。
  const en = versionsCopy('en').changeDoc;
  assert.notEqual(en.basis(1, 1, 1), en.basis(2, 2, 2));
  assert.notEqual(en.basis(12, 34, 3), en.basisTruncated(12, 34, 3));
});

test('the change-doc failure codes and agent_runner_unavailable resolve to local copy in both languages', () => {
  // 服务端只给中文静态文案；这几个码在英文界面里要落到本地的英文，且彼此不是同一句。
  const codes = ['change_doc_empty', 'change_doc_model_unavailable', 'change_doc_failed', 'agent_runner_unavailable'];
  for (const language of LANGUAGES) {
    const copy = configErrorCopy(language);
    const seen = new Set<string>();
    for (const code of codes) {
      const message = localMessage(copy, code);
      assert.ok(message, `${language} ${code} 没有本地文案`);
      assert.equal(CJK.test(message), language === 'zh', `${language} ${code} 的语言不对`);
      assert.ok(!seen.has(message), `${language} ${code} 与别的码是同一句`);
      seen.add(message);
    }
  }
});
