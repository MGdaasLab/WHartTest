/**
 * 需求管理插件 ·「评审中」持久化恢复（t-1344）：评审转交对话执行后，发起页销毁（切项目回来 /
 * iframe 重挂）会丢掉 runStore 内存条目与 doc_review 心跳，文档列表徽标回落成落库的「未评审」。
 * 恢复接线：RequirementsApp 挂载与 host.projectId 变化时拉一次 page-runs（runStore.restorePageRuns），
 * runStore 把租期内的心跳行与对话侧续租中的 review_job 转交占位恢复成只读 restored 条目。
 * 行为级用例（mock pageRuns）在插件包 runStoreRestore.test.ts；这里按仓库惯例做不回退的
 * 静态守卫 + 纯逻辑租期口径断言。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import PRModules from '../../../bundled-plugins/requirements/frontend/src/pages/requirements/utils/pageRuns.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const uiSrcDir = path.join(__dirname, '../../../bundled-plugins/requirements/frontend/src');
const appFile = path.join(uiSrcDir, 'pages/requirements/RequirementsApp.tsx');
const runStoreFile = path.join(uiSrcDir, 'pages/requirements/components/review/runStore.ts');
const docsViewFile = path.join(uiSrcDir, 'pages/requirements/components/DocsView.tsx');

const appSrc = fs.readFileSync(appFile, 'utf8');
const runStoreSrc = fs.readFileSync(runStoreFile, 'utf8');
const docsViewSrc = fs.readFileSync(docsViewFile, 'utf8');

test('RequirementsApp 挂载与 projectId 变化时重拉 page-runs 恢复「评审中」', () => {
  assert.match(appSrc, /void restorePageRuns\(\);/);
  // 只拉一次、跟着项目走：effect 守 host.ready 与 host.projectId，不随语言 / 文档列表重拉
  assert.match(
    appSrc,
    /useEffect\(\(\) => \{\s*if \(!host\.ready\) return;\s*void restorePageRuns\(\);\s*\}, \[host\.ready, host\.projectId\]\);/,
  );
});

test('runStore 从 review_job 转交占位恢复只读 restored 条目（本页自有条目优先）', () => {
  assert.match(runStoreSrc, /run\.kind !== 'review_job'/);
  assert.match(runStoreSrc, /handoffRunKey: run\.runKey,/);
  // 恢复条目不回写占位（persistRun / 心跳跳过 restored）：恢复页不得反向续租他人的评审
  assert.match(runStoreSrc, /if \(!entry \|\| entry\.restored\) return;/);
  // 恢复条目不可「停止」：停止够不到发起方，按转交口径回写 cancelled 会误杀对话里正在跑的评审
  assert.match(runStoreSrc, /if \(run\.restored\) return;/);
});

test('过租期 / 终态占位不算 live（恢复口径复用既有租期分区，占位过期自然消失）', () => {
  const now = 1_000_000_000_000;
  assert.equal(
    PRModules.isLiveRun({ kind: 'review_job', runKey: 'k', status: 'running', updatedAtMs: now - 10_000 }, now),
    true,
  );
  assert.equal(
    PRModules.isLiveRun(
      { kind: 'review_job', runKey: 'k', status: 'running', updatedAtMs: now - PRModules.LEASE_MS - 1_000 },
      now,
    ),
    false,
  );
  assert.equal(
    PRModules.isLiveRun({ kind: 'review_job', runKey: 'k', status: 'done', updatedAtMs: now - 1_000 }, now),
    false,
  );
});

test('DocsView 的「评审中」徽标仍以 runningReviewIds 为单一来源（视觉与文案不动）', () => {
  assert.match(
    docsViewSrc,
    /runningReviewIds\?\.has\(d\.id\) \? 'reviewing' : displayDocStatus\(d\.reviewStatus\)/,
  );
});
