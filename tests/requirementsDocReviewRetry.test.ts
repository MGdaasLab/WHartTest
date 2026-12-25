/**
 * WHTEST-1369 回归：单个评审失败后重新评审，必须回到同一文档的评审页（React 版）。
 *
 * 落点次序收口在两处（legacy openDocReviewDialog / docReviewLastDocId 随 DOM 控制器删除）：
 * - RequirementsApp.openReview（无显式文档时）：显式 docId → 进行中的评审
 *   （runningReviewIds）→ 文档列表过滤残留（filterDocId，且必须是真实文档）→ 第一份文档；
 * - DocReviewView.resolveInitial（进入评审视图时）：显式 docId → 第一个进行中的评审 →
 *   上次打开的评审文档（review/runStore 的 lastDocId，含失败待重试的）→ 第一份文档。
 * activeId 变化即 setLastDocId，所以评审页内的失败重试永远留在同一文档。
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { test } from 'node:test';
import assert from 'node:assert/strict';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const src = path.join(root, 'bundled-plugins/requirements/frontend/src');
const app = readFileSync(path.join(src, 'pages/requirements/RequirementsApp.tsx'), 'utf8');
const review = readFileSync(path.join(src, 'pages/requirements/components/DocReviewView.tsx'), 'utf8');

function sliceBetween(srcText: string, startMarker: string, endMarker: string): string {
  const start = srcText.indexOf(startMarker);
  assert.notEqual(start, -1, startMarker + ' 必须存在');
  const end = srcText.indexOf(endMarker, start + startMarker.length);
  assert.notEqual(end, -1, endMarker + ' 必须存在');
  return srcText.slice(start, end);
}

test('openReview records the landing doc before entering the review view', () => {
  assert.match(app, /setReviewDocId\(target\);/, '落点必须真实进入评审视图');
});

test('openReview landing prefers running review over docs-list filter residue over first doc', () => {
  const openFn = sliceBetween(
    app,
    'const openReview = useCallback((docId: string) => {',
    'setReviewDocId(target);',
  );
  const runIdx = openFn.indexOf('[...runningReviewIds][0]');
  const filterIdx = openFn.indexOf('filterDocId');
  const firstIdx = openFn.indexOf('documents[0]');
  assert.notEqual(runIdx, -1, '进行中的评审必须参与落点判定');
  assert.notEqual(filterIdx, -1, '列表过滤只是最后的回落之一');
  assert.notEqual(firstIdx, -1, '第一份文档是最终兜底');
  assert.ok(runIdx < filterIdx, '进行中的评审优先于 filterDocId 残留');
  assert.ok(filterIdx < firstIdx, 'filterDocId 残留优先于第一份文档');
});

test('review view remembers the last opened doc so retries stay on it', () => {
  const resolveFn = sliceBetween(review, 'const resolveInitial = (): string => {', 'const [activeId, setActiveId]');
  const runIdx = resolveFn.indexOf('listRunningDocReviewIds()');
  const lastIdx = resolveFn.indexOf('lastDocId()');
  const firstIdx = resolveFn.indexOf('documents[0]');
  assert.notEqual(runIdx, -1, '进行中的评审必须参与落点判定');
  assert.notEqual(lastIdx, -1, '上次评审文档必须参与落点判定');
  assert.notEqual(firstIdx, -1, '第一份文档是最终兜底');
  assert.ok(runIdx < lastIdx, '进行中的评审优先于上次评审文档');
  assert.ok(lastIdx < firstIdx, '上次评审文档必须优先于第一份文档');
  assert.match(review, /setLastDocId\(activeId\);/, '打开评审页时必须把落点文档记入 lastDocId');
});