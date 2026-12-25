import { test } from 'node:test';
import assert from 'node:assert/strict';

import PR from '../bundled-plugins/requirements/frontend/src/pages/requirements/utils/pageRuns.js';
import DV from '../bundled-plugins/requirements/frontend/src/pages/requirements/utils/dedupeView.js';
import SH from '../bundled-plugins/requirements/frontend/src/pages/requirements/utils/splitHandoff.js';

// AI 桥（page-runs 通道 + 去重展示派生）的回归钉：
// - WHTEST-1389：page-runs 的租期判定时钟（serverNow + 本页经过的时间）——评审 / 对照 / 拆解占位共用；
// - WHTEST-1385：kind=split_job 进行中占位的存活判定（同范围存活 → 其它页面拒绝，孤儿 → 放行）；
// - WHTEST-1394：去重展示的严重度择优（初始取主条目自身 rank，全 low 组保持 low）。

const LEASE_MS = PR.LEASE_MS;

test('toMillis：兼容 ISO(Z) 字符串与毫秒数字，读不出的按 0', () => {
  const ms = PR.toMillis('2026-12-12T01:00:00Z');
  assert.ok(Number.isFinite(ms) && ms > 0);
  assert.equal(PR.toMillis(1700000000000), 1700000000000);
  assert.equal(PR.toMillis('not-a-time'), 0);
  assert.equal(PR.toMillis(''), 0);
});

test('partitionRuns：租期内 running 是 live，超租期是孤儿（stale）', () => {
  const now = PR.toMillis('2026-12-12T01:10:00Z');
  const fresh = PR.partitionRuns(
    [{ kind: 'split', runKey: 'd:v:all', status: 'running', updatedAt: '2026-12-12T01:09:00Z' }],
    now,
  );
  assert.equal(fresh.live.length, 1);
  assert.equal(fresh.stale.length, 0);
  const old = PR.partitionRuns(
    [{ kind: 'split', runKey: 'd:v:all', status: 'running', updatedAt: '2026-12-12T01:00:00Z' }],
    now,
  );
  assert.equal(old.live.length, 0);
  assert.equal(old.stale.length, 1);
});

test('partitionRuns：serverNow + 本页经过的时间作判定时钟（WHTEST-1389 同口径）', () => {
  const serverNow = PR.toMillis('2026-12-12T01:10:00Z');
  const nowMs = serverNow + 5_000; // 页面离上次拉取过了 5 秒
  const { live } = PR.partitionRuns(
    [{ kind: 'doc_review', runKey: 'd1', status: 'running', updatedAt: '2026-12-12T01:09:50Z' }],
    nowMs,
  );
  assert.equal(live.length, 1, 'heartbeat refreshed within the lease stays live under the server clock');
});

test('跨页并发拆解占位（WHTEST-1385）：同 kind+runKey 存活即命中，孤儿 / 异 key 不拦', () => {
  const now = PR.toMillis('2026-12-12T01:10:00Z');
  const key = SH.runKey('doc-1', 'ver-2', 'm-3');
  const rows = [
    { kind: 'split_job', runKey: key, status: 'running', updatedAt: '2026-12-12T01:09:30Z' },
    { kind: 'split_job', runKey: SH.runKey('doc-1', 'ver-2', ''), status: 'running', updatedAt: '2026-12-12T01:09:30Z' },
    { kind: 'split_job', runKey: key, status: 'running', updatedAt: '2026-12-12T00:00:00Z' },
    { kind: 'doc_review', runKey: key, status: 'running', updatedAt: '2026-12-12T01:09:30Z' },
  ];
  const live = PR.partitionRuns(rows, now).live;
  const hit = live.find((run) => run.kind === 'split_job' && run.runKey === key) || null;
  assert.ok(hit, 'a live same-scope split placeholder must block a second handoff');
  const rowsExpired = [
    { kind: 'split_job', runKey: key, status: 'running', updatedAt: '2026-12-12T00:00:00Z' },
  ];
  const live2 = PR.partitionRuns(rowsExpired, now).live;
  assert.equal(
    live2.find((run) => run.kind === 'split_job' && run.runKey === key) || null,
    null,
    'an expired placeholder must not block a new handoff',
  );
});

test('buildDedupeIssueView（WHTEST-1394）：全 low 组保持 low，不抬成 medium', () => {
  const view = DV.buildDedupeIssueView({
    review: { dedupe: { groups: [{ main: 'I-1', sources: ['I-2'], reason: '同根因' }] } },
    issues: [
      { code: 'I-1', id: 'a', severity: 'low', location: 'L1', checkItem: '一致性' },
      { code: 'I-2', id: 'b', severity: 'low', location: 'L2', checkItem: '一致性' },
    ],
  });
  assert.equal(view.mergedTotal, 1);
  const main = view.issues.find((i) => i.code === 'I-1');
  assert.equal(main && main.severity, 'low', 'an all-low group must keep low (initial best from the main itself)');
  assert.equal(view.issues.some((i) => i.code === 'I-2'), false, 'merged source is hidden from the view');
});

test('buildDedupeIssueView：更严格的来源抬升组严重度（取组内最高）', () => {
  const view = DV.buildDedupeIssueView({
    review: { dedupe: { groups: [{ main: 'I-1', sources: ['I-2'], reason: 'r' }] } },
    issues: [
      { code: 'I-1', id: 'a', severity: 'low', location: 'L1', checkItem: '一致性' },
      { code: 'I-2', id: 'b', severity: 'high', location: 'L2', checkItem: '一致性' },
    ],
  });
  const main = view.issues.find((i) => i.code === 'I-1');
  assert.equal(main && main.severity, 'high');
});

test('buildDedupeIssueView：无去重结果 / 损坏分组按未去重展示', () => {
  const issues = [{ code: 'I-1', id: 'a', severity: 'medium', location: 'L', checkItem: 'x' }];
  assert.deepEqual(DV.buildDedupeIssueView({ review: {}, issues }), { issues, mergedTotal: 0 });
  const broken = DV.buildDedupeIssueView({
    review: { dedupe: { groups: [{ main: 'NOPE', sources: ['I-1'] }] } },
    issues,
  });
  assert.equal(broken.mergedTotal, 0);
  assert.deepEqual(broken.issues, issues);
});
