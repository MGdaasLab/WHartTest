/**
 * WHTEST-1418 回归：顶栏版本范围收口到文档列表——只看选中版本时，文档列表只显示
 * 关联该项目版本的文档（需求列表此前已按版本过滤，这里把同口径带齐）。
 * 切回「全部版本」恢复全量；概览统计（模块 / 需求 / 评审完成率分母）与列表同一份口径。
 * J1dwnddM8RmhKzFL：口径为「任一修订版关联该版本」——仅经旧修订版关联的文档不得
 * 在只看该版本时消失。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const docsView = fs.readFileSync(
  path.join(root, 'bundled-plugins/requirements/frontend/src/pages/requirements/components/DocsView.tsx'),
  'utf8',
);

 test('version scope filters the document list and its overview stats', () => {
  const scopedBlock = docsView.slice(docsView.indexOf('const versionScoped'), docsView.indexOf('const filtered'));
  // 只看选中版本时按版本过滤：最新版字段命中或任一修订版（versionsSummary）关联都算命中。
  assert.match(
    scopedBlock,
    /host\.scopePref !== 'all' && host\.versionId/,
    '只看选中版本时才按版本过滤',
  );
  assert.match(
    scopedBlock,
    /String\(d\.projectVersionId \|\| ''\) === host\.versionId/,
    '文档最新版关联该版本时命中',
  );
  assert.match(
    scopedBlock,
    /\(d\.versionsSummary \|\| \[\]\)\.some\(\s*\(v\) => String\(v\.projectVersionId \|\| ''\) === host\.versionId,?\s*\)/,
    '任一修订版（versionsSummary）关联该版本时也命中（旧版关联的文档不消失）',
  );
  // 概览统计与列表同一份口径（不出现「列表按版本过滤、统计却是全量」的错位）。
  const statsBlock = docsView.slice(docsView.indexOf('const reviewedDocs'), docsView.indexOf('const statusTag'));
  assert.doesNotMatch(statsBlock, /documents\.filter|documents\.reduce|documents\.length/, '统计必须用 versionScoped');
  assert.match(statsBlock, /versionScoped\.filter/, '评审完成率分母用 versionScoped');
 });
