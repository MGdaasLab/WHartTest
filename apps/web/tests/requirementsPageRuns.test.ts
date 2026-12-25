import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import PRModules from '../../../bundled-plugins/requirements/frontend/src/pages/requirements/utils/pageRuns.js';

// 需求管理插件 · 评审 / 需码对照进行中状态落库（WHTEST-1256 / 1260 / 1274）：
// 切走再回来进度不再丢失、退出项目再进仍显示「评审中」。纯逻辑跑真实的 utils/pageRuns.js
// （租期判定 / 进度归一化 / 恢复条目）；页面接线守卫按仓库惯例做不回退的静态守卫——
// legacy app.js / boot.ts / markup.html 已迁 React（review/runStore.ts、CompareWorkbench.tsx、
// DocReviewView.tsx、DocViewerDrawer.tsx 与 main.tsx 挂载链），文档预览页的其余改动
// （历史版本删除 WHTEST-1259、预览滚动复位 WHTEST-1277、搜索占位 WHTEST-1276）同口径迁移。

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const pluginRoot = path.join(repoRoot, 'bundled-plugins/requirements');
const uiSrcDir = path.join(pluginRoot, 'frontend/src');
const i18nFile = path.join(uiSrcDir, 'i18n/copies.js');
const runStoreFile = path.join(uiSrcDir, 'pages/requirements/components/review/runStore.ts');
const compareFile = path.join(uiSrcDir, 'pages/requirements/components/CompareWorkbench.tsx');
const alignPanelFile = path.join(uiSrcDir, 'pages/requirements/components/compare/AlignPanel.tsx');
const reviewViewFile = path.join(uiSrcDir, 'pages/requirements/components/DocReviewView.tsx');
const viewerFile = path.join(uiSrcDir, 'pages/requirements/components/DocViewerDrawer.tsx');
const docsViewFile = path.join(uiSrcDir, 'pages/requirements/components/DocsView.tsx');
const shellFile = path.join(uiSrcDir, 'pages/requirements/RequirementsApp.tsx');
const appEntryFile = path.join(uiSrcDir, 'App.tsx');
const mainFile = path.join(uiSrcDir, 'main.tsx');
const pageApiFile = path.join(uiSrcDir, 'pages/requirements/api.ts');

/** 整棵 React 前端源码（下线脚本按全源码判不复存在）。 */
function readAllUiSources(): string {
  const out: string[] = [];
  const walk = (dir: string): void => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (/\.(ts|tsx|js)$/.test(entry.name)) out.push(fs.readFileSync(full, 'utf8'));
    }
  };
  walk(uiSrcDir);
  return out.join('\n');
}

interface RunRow {
  kind: string;
  runKey: string;
  status: string;
  progress: Record<string, unknown> | null;
  startedAt: string;
  updatedAtMs: number;
}
interface ReviewTask {
  id: string;
  name: string;
  description: string;
  status: string;
}
interface PageRunsModule {
  LEASE_MS: number;
  HEARTBEAT_MS: number;
  toMillis(value: unknown): number;
  normRun(row: unknown): RunRow | null;
  isLiveRun(run: RunRow | null, nowMs: number, leaseMs?: number): boolean;
  partitionRuns(rows: unknown[], nowMs: number, leaseMs?: number): {
    live: RunRow[];
    stale: RunRow[];
    terminal: RunRow[];
  };
  reviewProgress(progress: unknown): { tasks: ReviewTask[]; merging: boolean; concurrency: number };
  reviewProgressPayload(entry: unknown): Record<string, unknown>;
  restoredReviewEntry(run: RunRow | null): Record<string, unknown> | null;
  compareProgress(progress: unknown): { mode: string; documentId: string };
  restoredAlignRun(rows: unknown[], runKey: string, nowMs: number, leaseMs?: number): RunRow | null;
}

const PR = PRModules as PageRunsModule;

const at = (secondsFromNoon: number) =>
  '2026-12-09T12:' +
  String(Math.floor(secondsFromNoon / 60)).padStart(2, '0') +
  ':' +
  String(secondsFromNoon % 60).padStart(2, '0') +
  'Z';

const runRow = (over: Record<string, unknown> = {}) => ({
  id: 'pagerun-1',
  kind: 'doc_review',
  runKey: 'doc-1',
  status: 'running',
  progress: null,
  startedAt: at(500),
  updatedAt: at(599),
  ...over,
});

test('lease constants match the server split-job lease (one shared clock story)', () => {
  assert.equal(PR.LEASE_MS, 150000);
  assert.equal(PR.HEARTBEAT_MS, 20000);
});

test('normRun normalizes server rows and drops malformed ones', () => {
  const run = PR.normRun(runRow());
  assert.ok(run);
  assert.equal(run.kind, 'doc_review');
  assert.equal(run.runKey, 'doc-1');
  assert.equal(run.updatedAtMs, Date.parse(at(599)));
  assert.equal(PR.normRun(null), null);
  assert.equal(PR.normRun({ kind: 'doc_review' }), null, '缺 runKey 的行不可用');
  assert.equal(PR.normRun({ runKey: 'doc-1' }), null, '缺 kind 的行不可用');
});

test('a running row within the lease is live; past it is an orphan; unparsable time is never live', () => {
  const now = Date.parse('2026-12-09T12:10:09Z');
  const fresh = PR.normRun(runRow())!;
  assert.equal(now - fresh.updatedAtMs, 10000);
  assert.equal(PR.isLiveRun(fresh, now), true, '10 秒前还在心跳：进行中');
  assert.equal(PR.isLiveRun(fresh, now + 140000), true, '恰好租期（updated_at 后 150 秒）：仍算进行中');
  assert.equal(PR.isLiveRun(fresh, now + 140001), false, '超过租期：孤儿行');
  const unparsable = PR.normRun(runRow({ updatedAt: 'not-a-date', startedAt: '' }))!;
  assert.equal(PR.isLiveRun(unparsable, now), false, '时间读不出来按最旧处理，不误报进行中');
  assert.equal(PR.isLiveRun(PR.normRun(runRow({ status: 'error' }))!, now), false);
});

test('partitionRuns splits live from stale rows so the page can delete the orphans', () => {
  const now = Date.parse('2026-12-09T12:10:09Z');
  const rows = [
    runRow(),
    runRow({ id: 'pagerun-2', runKey: 'doc-2', updatedAt: at(300) }),
    runRow({ id: 'pagerun-3', kind: 'compare_align', runKey: 'k1', updatedAt: at(590) }),
    null,
    { kind: 'doc_review' },
  ];
  const { live, stale } = PR.partitionRuns(rows, now);
  assert.deepEqual(
    live.map((r) => r.kind + ':' + r.runKey),
    ['doc_review:doc-1', 'compare_align:k1'],
  );
  assert.deepEqual(stale.map((r) => r.runKey), ['doc-2']);
});

test('partitionRuns classifies tool-written terminal rows apart from running orphans (WHTEST-2399/2403)', () => {
  const now = Date.parse('2026-12-09T12:10:09Z');
  const rows = [
    // running 且超租期：真孤儿（发起方死了），挂载清理删
    runRow({ id: 'pagerun-2', kind: 'compare_align', runKey: 'orphan', updatedAt: at(300) }),
    // 终态行（对话侧工具回写 done / failed / cancelled）：先消费再清理，不是孤儿
    runRow({ id: 'pagerun-3', kind: 'doc_diff', runKey: 'done-row', status: 'done', updatedAt: at(60) }),
    runRow({ id: 'pagerun-4', kind: 'doc_diff', runKey: 'failed-row', status: 'failed', updatedAt: at(60) }),
    runRow({ id: 'pagerun-5', kind: 'compare_align', runKey: 'cancelled-row', status: 'cancelled', updatedAt: at(60) }),
    // 终态但还在租期「窗口」内：也不进 live（终态不是进行中）
    runRow({ id: 'pagerun-6', kind: 'code_doc', runKey: 'fresh-done', status: 'done', updatedAt: at(599) }),
  ];
  const { live, stale, terminal } = PR.partitionRuns(rows, now);
  assert.deepEqual(live.map((r) => r.runKey), [], '终态行即使租期内也不算进行中');
  assert.deepEqual(
    stale.map((r) => r.runKey),
    ['orphan', 'done-row', 'failed-row', 'cancelled-row', 'fresh-done'],
  );
  assert.deepEqual(
    terminal.map((r) => r.runKey),
    ['done-row', 'failed-row', 'cancelled-row', 'fresh-done'],
    'terminal 是 stale 的子集：只有 running 超租期才是孤儿',
  );
});

test('review progress normalization whitelists task fields and statuses, dedupes ids', () => {
  const progress = {
    tasks: [
      { id: 'dim-1', name: '逻辑与一致性', description: 'd1', status: 'done' },
      { id: 'dim-2', name: '权限与安全', description: '', status: 'running' },
      { id: 'dim-2', name: '重复 id', status: 'failed' },
      { id: '', name: 'no id', status: 'done' },
      { id: 'dim-3', name: '怪状态', status: 'hacked' },
      'garbage',
    ],
    merging: true,
    concurrency: 9,
  };
  const normalized = PR.reviewProgress(progress);
  assert.deepEqual(
    normalized.tasks.map((t) => t.id + '=' + t.status),
    ['dim-1=done', 'dim-2=running', 'dim-3=queued'],
    '重复 / 空 id 丢弃；白名单外的状态按 queued',
  );
  assert.equal(normalized.merging, true);
  assert.equal(normalized.concurrency, 0, '并发数出界归零（恢复时按页面默认处理）');
  assert.equal(PR.reviewProgress(null).tasks.length, 0);
  assert.equal(PR.reviewProgress({ tasks: 'nope' }).tasks.length, 0);
});

test('restored review entries carry display fields only, flag restored, and drop empty rows', () => {
  const run = PR.normRun(
    runRow({
      progress: {
        tasks: [
          { id: 'dim-1', name: '逻辑与一致性', status: 'done' },
          { id: 'dim-2', name: '权限与安全', status: 'running' },
        ],
        concurrency: 3,
      },
    }),
  )!;
  const entry = PR.restoredReviewEntry(run);
  assert.ok(entry, '活着的评审运行恢复成页面条目');
  assert.equal(entry.restored, true, '恢复条目不是本页在跑：不给停止按钮');
  assert.equal(entry.persistedUpdatedAtMs, run.updatedAtMs, '到点核对按它的 updated_at 排期');
  assert.deepEqual(
    (entry.tasks as ReviewTask[]).map((t) => t.id + ':' + t.status),
    ['dim-1:done', 'dim-2:running'],
  );
  assert.equal(entry.merging, false);
  const empty = PR.restoredReviewEntry(PR.normRun(runRow({ progress: { tasks: [] } }))!);
  assert.equal(empty, null, '一个任务都没有恢复不出进度');
  assert.equal(PR.restoredReviewEntry(PR.normRun(runRow({ status: 'error' }))!), null);
  assert.equal(PR.restoredReviewEntry(PR.normRun(runRow({ kind: 'compare_align' }))!), null);
});

test('reviewProgressPayload stores display fields only (no raw AI text goes into the run table)', () => {
  const entry = {
    tasks: [
      {
        id: 'dim-1',
        name: 'n',
        description: 'd',
        status: 'done',
        rawText: 'huge model output',
        model: 'm',
      },
      { id: 'dim-2', name: 'n2', description: '', status: 'queued', extra: 1 },
    ],
    merging: false,
    concurrency: 3,
    stopRequested: false,
  };
  const payload = PR.reviewProgressPayload(entry) as {
    tasks: Array<Record<string, unknown>>;
    concurrency: number;
  };
  assert.deepEqual(payload.tasks[0], { id: 'dim-1', name: 'n', description: 'd', status: 'done' });
  assert.deepEqual(payload.tasks[1], { id: 'dim-2', name: 'n2', description: '', status: 'queued' });
  assert.equal(payload.concurrency, 3);
  assert.equal('rawText' in payload.tasks[0], false, '模型原文不进运行行');
});

test('compare progress is normalized to mode + document; restoredAlignRun matches by key and lease', () => {
  assert.deepEqual(PR.compareProgress({ mode: 'full', documentId: 'doc-9' }), {
    mode: 'full',
    documentId: 'doc-9',
  });
  assert.deepEqual(PR.compareProgress({ mode: 'weird' }), { mode: 'incremental', documentId: '' });
  const now = Date.parse('2026-12-09T12:10:09Z');
  const rows = [
    runRow({ kind: 'compare_align', runKey: 'doc-1:pv2:incremental:', updatedAt: at(599) }),
    runRow({ kind: 'compare_align', runKey: 'other', updatedAt: at(599) }),
  ];
  assert.equal(PR.restoredAlignRun(rows, 'doc-1:pv2:incremental:', now)?.runKey, 'doc-1:pv2:incremental:');
  assert.equal(PR.restoredAlignRun(rows, 'missing', now), null);
  assert.equal(
    PR.restoredAlignRun([runRow({ kind: 'compare_align', runKey: 'k', updatedAt: at(300) })], 'k', now),
    null,
    '超过租期的对照行不再恢复',
  );
  assert.equal(PR.restoredAlignRun(rows, '', now), null, '键为空不匹配任何行');
});

// ---------- 页面接线守卫（legacy app.js/boot.ts/markup.html 已迁 React，按 React 源码守卫） ----------

const runStoreSrc = fs.readFileSync(runStoreFile, 'utf8');
const compareSrc = fs.readFileSync(compareFile, 'utf8');
const reviewSrc = fs.readFileSync(reviewViewFile, 'utf8');
const viewerSrc = fs.readFileSync(viewerFile, 'utf8');
const docsViewSrc = fs.readFileSync(docsViewFile, 'utf8');
const i18nJs = fs.readFileSync(i18nFile, 'utf8');

/** 抽出 TS 源码里某个具名 function 声明的完整源码（runStore 的页级收口均为 function 声明）。 */
function extractFunction(name: string, source: string): string {
  const marker = source.match(new RegExp('(?:async )?function ' + name + '\\('));
  assert.ok(marker && marker.index !== undefined, 'source should define ' + name);
  const start = marker.index;
  // 参数表里可能有类型注解：先找参数表收口的右括号，再取函数体的左花括号
  const parenEnd = source.indexOf(')', start);
  assert.ok(parenEnd > start, name + ' 参数表未收口');
  let depth = 0;
  let i = source.indexOf('{', parenEnd);
  const begin = i;
  for (; i < source.length; i += 1) {
    if (source[i] === '{') depth += 1;
    else if (source[i] === '}') {
      depth -= 1;
      if (depth === 0) break;
    }
  }
  return source.slice(begin, i + 1);
}

/** 抽出两个唯一标记之间的源码段（useCallback 内联函数 / 区块级 JSX 用标记锚点）。 */
function extractBlock(source: string, startMarker: string, endMarker: string): string {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, 'marker not found: ' + startMarker);
  const end = source.indexOf(endMarker, start + startMarker.length);
  assert.ok(end > start, 'end marker not found: ' + endMarker);
  return source.slice(start, end);
}

test('review hands off to chat: acquire placeholder, openChat, handoffId writeback, tracked entry', () => {
  // WHTEST-1524 全量转交：评审不再由页面自跑——占位（acquire）→ 打开对话自动发送 →
  // 对话侧 wharttest__requirement_review_generate 逐维度评审并落库；页面只登记提示条目。
  const runFn = extractFunction('startDocAiReview', runStoreSrc);
  assert.match(runFn, /reviewHandoffGate\.enter\(\)/, '防重入：连点只转交一次');
  assert.match(
    runFn,
    /analysisHandoff\.runKey\('review', \[docId, \[\.\.\.dimensionIds\]\.sort\(\)\.join\('_'\)\]\)/,
    'runKey = review + 文档 × 排序维度',
  );
  assert.match(runFn, /liveSameScope/, '同范围存活占位先查一遍给可读提示（WHTEST-1385 判据）');
  assert.match(
    runFn,
    /kind: 'review_job',\s*runKey,\s*progress: \{ docId, dimensionIds, handoffId: handoffRef, handoffPending: true \},\s*acquire: true,/,
    '占位服务端原子 acquire（WHTEST-1402 口径）+ 登记即带页面自生成转交引用',
  );
  assert.match(runFn, /analysisHandoff\.buildPrompt\(\s*'review',/, '指令用转交模板组装');
  assert.match(runFn, /\['tool', 'wharttest__requirement_review_generate'\]/, '指令指向评审落库工具');
  assert.match(runFn, /\{ label: 'reviewDimensions', items: targetDims\.map\(\(d\) => \(\{ name: d\.name, id: d\.id \}\)\) \}/, '维度清单进数据段');
  assert.match(runFn, /await openChat\(prompt, true, \{/, '打开宿主对话自动发送（系统会话：标题 + 工具白名单）');
  assert.match(runFn, /ref: handoffRef/, 'openChat 传同一个转交引用（会话 handoffRef = 占位行链接）');
  assert.match(runFn, /api\.deletePageRun\('review_job', runKey\)/, 'openChat 失败撤占位');
  assert.match(runFn, /handoffId/, '成功回写 handoffId 供徽标回跳');
  assert.match(runFn, /handedOff: true,/);
  assert.match(runFn, /handoffNotice: notice,/);
  assert.match(runFn, /persistRun\(docId\);\s*syncHeartbeat\(\);/, '登记条目后落库 + 心跳');
  assert.doesNotMatch(runFn, /aiComplete|prepareDocReview/, '页面不再自跑评审');
  // 转交态的「停止」= 停止本页跟踪（撤条目 + 删 doc_review 行 + 停心跳）；对话侧照常执行落库。
  const stopFn = extractFunction('stopDocReview', runStoreSrc);
  assert.match(stopFn, /run\.handedOff/);
  assert.match(stopFn, /dropRunRow\(docId\);/);
});

test('persistRun payload keeps the shared whitelist (no raw AI text) and skips restored entries', () => {
  // 落库载荷走同一份白名单（模型原文不进运行行），恢复条目不落库。
  const persistFn = extractFunction('persistRun', runStoreSrc);
  assert.match(persistFn, /kind: 'doc_review', runKey: docId, progress: pageRuns\.reviewProgressPayload\(entry\)/);
  assert.match(persistFn, /if \(!entry \|\| entry\.restored\) return;/, '恢复条目不落库');
});

test('restored review entries render read-only: live note in the meta, no stop button', () => {
  // legacy renderDocReviewBody → DocReviewView.renderRunning
  assert.match(reviewSrc, /run && !run\.merging && !run\.restored \? \(/, '恢复条目不给停止按钮');
  assert.match(reviewSrc, /copy\.docReviewLiveNote/, '恢复条目的进度说明注明来源页面');
});

test('compare analysis hands off to chat: acquire placeholder, openChat, restored run registered', () => {
  // WHTEST-1524 全量转交：runAlign 不再页面自收结果——占位（acquire）→ openChat → handoffId
  // 回写 + 恢复条目登记；成功后占位保留（徽标回跳 + 租期清理），只有 openChat 失败才撤占位。
  const alignFn = extractBlock(
    compareSrc,
    'const runAlign = useCallback(async () => {',
    '/* ---------- 工作台初始化与上下文跟随 ---------- */',
  );
  assert.match(alignFn, /if \(s0\.restoredAlignRuns\[getAlignKey\(s0\)\]\) return;/, '恢复条目在键上时不可重复发起');
  assert.match(alignFn, /patch\(\{ alignLoading: true, alignError: '', alignRunKey: runKey \}\);/, '起跑记下运行键');
  assert.match(
    alignFn,
    /kind: 'compare_align',\s*runKey,\s*acquire: true,\s*progress: \{ mode: full \? 'full' : 'incremental', documentId: runDocId, handoffId: handoffRef, handoffPending: true \},/,
    '占位服务端原子 acquire（busy 即对方刚抢先）+ 登记即带转交引用',
  );
  assert.match(alignFn, /const handoffRef = AH\.newHandoffRef\(\);/, '转交引用页面自生成');
  assert.match(alignFn, /AH\.buildPrompt\(\s*'align',/, '指令用转交模板组装');
  assert.match(alignFn, /\['mode', full \? 'full' : hasCodePair && !runDocId \? 'code_only' : 'incremental'\]/, '对照模式进数据段');
  assert.match(alignFn, /\['targetProjectVersionId', runTargetPvId\]/, '目标项目版本进数据段');
  assert.match(alignFn, /\['baseProjectVersionId', full \? getFullBaselinePvId\(runTargetPvId\) : runBasePvId\]/, '基线项目版本进数据段（full 由服务端解析累计变更）');
  assert.match(alignFn, /await openChat\(prompt, true, \{/, '打开宿主对话自动发送（系统会话：标题 + 工具白名单）');
  assert.equal(
    (alignFn.match(/api\.deletePageRun\('compare_align', runKey\)/g) || []).length,
    1,
    '只有 openChat 失败才撤占位；成功后占位留给徽标回跳与租期清理',
  );
  assert.match(alignFn, /handoffId/, '成功回写 handoffId');
  assert.match(alignFn, /restoredAlignRuns: \{\s*\.\.\.stateRef\.current\.restoredAlignRuns,/, '登记恢复条目让面板显示「对照进行中」');
  assert.match(alignFn, /\[runKey\]: \{ updatedAtMs: Date\.now\(\) \}/, '登记键与时间戳');
  assert.match(alignFn, /t\.analysisHandoffToast/);
  assert.match(alignFn, /t\.analysisHandoffBusy/);
  // 恢复条目按加载态呈现（AlignPanel loading||restored 同 legacy 恢复加载态）
  assert.match(compareSrc, /const alignRestored = Boolean\(cmp\.restoredAlignRuns\[alignKey\]\);/);
  assert.match(compareSrc, /loading=\{cmp\.alignLoading\}/);
  assert.match(compareSrc, /restored=\{alignRestored\}/);
  const alignPanelSrc = fs.readFileSync(alignPanelFile, 'utf8');
  assert.match(alignPanelSrc, /if \(loading \|\| restored\)/, '恢复条目按加载态呈现');
  // 运行按钮在恢复条目存在时禁用
  assert.match(compareSrc, /const runAlignDisabled =\s*cmp\.alignLoading \|\|\s*alignRestored \|\|/);
  assert.match(compareSrc, /disabled=\{runAlignDisabled\}/);
});

test('code change summary hands off to chat: acquire placeholder, openChat, restore registered', () => {
  // 页内最后一个直调（差异说明的页内生成）转交收尾：占位（code_doc 原子 acquire）→
  // openChat → handoffId 回写 + 恢复清单登记；页面不自收结果，落库后按 generate:false
  // 读路径回读清占位；页内等待态文案与计时器一并下线。
  const handoffFn = extractBlock(
    compareSrc,
    'const runCodeDocHandoff = useCallback(',
    '/* ---------- 需码对照 ---------- */',
  );
  assert.match(handoffFn, /AH\.runKey\('code_doc', \[s\.targetPvId, s\.basePvId, langRef\.current\]\)/, '占位键 = code_doc + 版本对 × 语言');
  assert.match(
    handoffFn,
    /kind: 'code_doc',\s*runKey,\s*acquire: true,\s*progress: \{ basePvId: s\.basePvId, targetPvId: s\.targetPvId, handoffId: handoffRef, handoffPending: true \},/,
    '占位服务端原子 acquire（busy 即另一页面 / 对话进行中）+ 登记即带转交引用',
  );
  assert.match(handoffFn, /ref: handoffRef/, 'openChat 传同一个转交引用');
  assert.match(handoffFn, /AH\.buildPrompt\(\s*'code_doc',/, '指令用转交模板组装');
  assert.match(handoffFn, /\['versionId', s\.targetPvId\]/, '目标版本进数据段（工具入参同名）');
  assert.match(handoffFn, /\['base', s\.basePvId\]/, '基线版本进数据段（工具入参同名）');
  assert.match(handoffFn, /\['language', langRef\.current\]/, '语言进数据段');
  assert.match(handoffFn, /t\.codeDocHandoffPrompt/, '指令模板来自 i18n（zh / en 对称）');
  assert.match(handoffFn, /await openChat\(prompt, true, \{/, '打开宿主对话自动发送（系统会话：标题 + 工具白名单）');
  assert.match(handoffFn, /api\.deletePageRun\('code_doc', runKey\)/, 'openChat 失败撤占位');
  assert.match(handoffFn, /handoffId/, '成功回写 handoffId');
  assert.match(handoffFn, /restoredCodeDocRuns: \{/, '登记恢复清单让面板显示「已转交对话执行」');
  assert.match(handoffFn, /t\.analysisHandoffToast/);
  assert.match(handoffFn, /t\.analysisHandoffBusy/);
  assert.doesNotMatch(handoffFn, /rpcHost|generate: true/, '页面不再自跑生成（无 rpcHost 直调）');
  // 落库后的回读走 generate:false 读路径（信号 / 兜底轮询共用 reconcileHandoffRuns）；
  // 恢复清单进 restorePageRuns 的 live 行分拣，重进页面不丢。
  assert.match(compareSrc, /const codeDocRunKey = HF\.codeDocRunKey\(cmp\.targetPvId, cmp\.basePvId, lang\);/);
  assert.match(compareSrc, /changeDocHandoffPending=\{codeDocHandoffPending\}/);
  const compareRunsBlock = extractBlock(
    compareSrc,
    '/* ---------- 对照运行的落库恢复与心跳 ---------- */',
    '/* ---------- 提交影响分析',
  );
  assert.match(compareRunsBlock, /run\.kind !== 'compare_align' && run\.kind !== 'code_doc'/, '恢复分拣包含 code_doc 行');
  assert.match(compareRunsBlock, /restoredCodeDoc\[run\.runKey\] = \{ updatedAtMs: run\.updatedAtMs \};/);
  // 页内等待态文案与计时器已下线（不再有「已用 N 秒」直跑进度）。
  assert.doesNotMatch(compareSrc, /changeDocLoading|changeDocStartedAt/);
  assert.match(i18nJs, /codeDocHandoffPrompt/);
  for (const key of ['cmpCodeDocRunningTitle', 'cmpCodeDocGenerating', 'cmpCodeDocElapsed']) {
    assert.ok(!i18nJs.includes(key + ':'), key + ' 页内等待态文案应已删除');
  }
});

test('handoff completion refreshes each result area on the landing edge only (t-1383)', () => {
  // 跃迁沿重拉（回归钉住）：对话侧工具落库后，收尾不只清占位行——同一跃迁沿把对应结果区
  // 的数据一并回读写回（doc_diff=分析文本 / compare_align=对照报告 / code_doc=轻量回读差异
  // 说明）；判定收在 shouldClearHandoff / landed 里，占位关闭后下一拍轮询不再重复触发。
  const reconcile = extractBlock(
    compareSrc,
    'const reconcileHandoffRuns = useCallback(async (rowsPrefetched?: unknown): Promise<Set<string>> => {',
    '// dataChangeSignal 消费',
  );
  // 触发面：信号沿 + 20s 兜底轮询都只指向同一份 reconcile，无占位时轮询开销为零。
  assert.match(compareSrc, /if \(changed\) void reconcileHandoffRuns\(\);/, 'dataChanged 信号沿触发核对');
  assert.match(compareSrc, /if \(hasPending\) void reconcileHandoffRuns\(\);/, '20s 兜底轮询只在有占位时核对');
  // 占位行查找都带 isHandoffRun：closeHandoffPending 写回 handoffPending:false 后，
  // 下一拍的 find 直接跳过该行——这就是「每 kind 只在跃迁沿重拉一次」的结构保证。
  assert.match(reconcile, /run\.kind === 'doc_diff' &&\s*HF\.isHandoffRun\(run\)/);
  assert.match(reconcile, /HF\.isHandoffRun\(run\) && run\.runKey === getAlignKey\(s\)/);
  // doc_diff：非空分析 → 分析文本随同一跃迁沿写回 docAi 结果区，占位标记同步关闭。
  const docDiff = extractBlock(reconcile, 'if (docDiffRun) {', '代码变更「AI 差异说明」');
  assert.match(docDiff, /HF\.shouldClearHandoff\('doc_diff', docDiffRun, probe\)/, '完成判定收在跃迁沿');
  assert.match(docDiff, /text: typeof rec\.text === 'string' \? rec\.text : '',/, '分析文本写回结果区');
  assert.match(docDiff, /handoffPending: false,/, '面板占位随沿关闭');
  assert.match(docDiff, /closeHandoffPending\('doc_diff', docDiffRun\.runKey\);/, '运行行关闭 handoffPending');
  // code_doc：只按 generate:false 轻量回读差异说明并写回 changeDoc（收尾不做整包 changeset 重拉）；
  // 恢复条目随落库移除，后续轮询整段跳过。
  const codeDoc = extractBlock(reconcile, '代码变更「AI 差异说明」', '需码对照：当前键的对照');
  assert.match(codeDoc, /generate: false,/);
  assert.match(codeDoc, /landed \? \{ changeDoc: asChangeDoc\(probe\), codeError: '' \}/, '差异说明写回结果区');
  assert.match(codeDoc, /delete next\[codeDocKey\];/, '恢复条目随落库移除');
  assert.match(codeDoc, /closeHandoffPending\('code_doc', codeDocKey\);/);
  assert.doesNotMatch(reconcile, /loadChangeset/, '收尾不做整包 changeset 重拉');
  // compare_align：带报告的对照记录 → 报告随同一跃迁沿写回 alignReport 结果区。
  const align = extractBlock(reconcile, '需码对照：当前键的对照', '需码对照失败');
  assert.match(align, /HF\.shouldClearHandoff\('compare_align', alignRun, probe\)/, '完成判定收在跃迁沿');
  assert.match(align, /alignReport: rawComparison\.report as Record<string, unknown>,/, '对照报告写回结果区');
  assert.match(align, /delete restored\[curKey\];/, '恢复条目随落库移除');
  assert.match(align, /closeHandoffPending\('compare_align', alignRun\.runKey\);/);
});

test('page-run lease is tool-owned: the page no longer heartbeats, the 20s poll stays the fallback', () => {
  // WHTEST-2396 / 2399 / 2403（保活同源）：占位行的存活租期由对话侧工具续约——CompareWorkbench
  // 不再有心跳 effect（页面心跳撑不住切页、还会在工具死后把行续成假活）；20 秒节奏只留给
  // 兜底轮询（占位挂着的收尾核对）。runStore 评审侧的心跳与拆分共用节奏，不受影响。
  const heartbeat = extractFunction('syncHeartbeat', runStoreSrc);
  assert.match(heartbeat, /some\(\(r\) => !r\.restored\)/, '恢复条目不参与本页心跳');
  assert.match(heartbeat, /pageRuns\.HEARTBEAT_MS/, '与拆分共用 20 秒节奏');
  const beat = extractFunction('heartbeat', runStoreSrc);
  assert.match(beat, /if \(run\.restored\) continue;/, '恢复条目不参与本页心跳');
  assert.match(beat, /reviewProgressPayload\(run\)/);
  const compareRunsBlock = extractBlock(
    compareSrc,
    '/* ---------- 对照运行的落库恢复与心跳 ---------- */',
    '/* ---------- 提交影响分析',
  );
  assert.doesNotMatch(compareRunsBlock, /const beat =/, '对照页不再有每拍重存的心跳（保活归工具）');
  assert.match(compareRunsBlock, /reconcileHandoffRef\.current/, '租期到点的核对把终态行交给对账收敛');
  assert.match(compareRunsBlock, /PR\.HEARTBEAT_MS/, '兜底轮询仍是 20 秒节奏');
  assert.match(
    compareRunsBlock,
    /run\.status !== 'running'/,
    '挂载清理只删 running 超租期的孤儿，终态行交给对账消费',
  );
});

test('restorePageRuns restores live runs at view mount and is wired into the review view', () => {
  // legacy resumePageRuns → runStore.restorePageRuns；对照恢复在 CompareWorkbench；接线在 DocReviewView 挂载。
  const resume = extractFunction('restorePageRuns', runStoreSrc);
  assert.match(resume, /pageRuns\.partitionRuns\(runs, pageRunsNow\(\)\)/);
  assert.match(
    resume,
    /for \(const run of stale\) \{\s*if \(run\.kind === 'doc_review'\) dropRunRow\(run\.runKey\);/,
    '孤儿行顺手删掉',
  );
  assert.match(resume, /pageRuns\.restoredReviewEntry\(run\)/, '活着的评审恢复成条目');
  assert.match(resume, /restored: true,/);
  assert.match(resume, /runningRuns\.delete\(key\);/, '不再存活的恢复条目从页面内存回落');
  // 到点核对按租期排期重查（legacy recheckRestoredReview：isLiveRun 判活 + 删行回落）
  const recheck = extractFunction('armRestoredRecheck', runStoreSrc);
  assert.match(recheck, /run\.persistedUpdatedAtMs \+ pageRuns\.LEASE_MS - Date\.now\(\)/, '到点核对按租期排期');
  assert.match(recheck, /void restorePageRuns\(\);/, '到点重查：断了的评审按重查结果删行回落');
  // 活着的对照按键恢复（legacy restoredAlignRuns 接线）
  const compareRunsBlock = extractBlock(
    compareSrc,
    '/* ---------- 对照运行的落库恢复与心跳 ---------- */',
    '/* ---------- 提交影响分析',
  );
  assert.match(compareRunsBlock, /restored\[run\.runKey\] = \{ updatedAtMs: run\.updatedAtMs \};/, '活着的对照按键恢复');
  assert.match(compareRunsBlock, /restoredAlignRuns: restored \} : \{\}\),/, '恢复清单随 live 行回填（与 code_doc 恢复同一份 patch）');
  // 页面初始化接线：评审视图挂载即恢复
  assert.match(reviewSrc, /useEffect\(\(\) => \{\s*void restorePageRuns\(\);\s*\}, \[\]\);/, '评审视图挂载即恢复');
});

test('history versions gain a delete action with confirmation; only when more than one version exists', () => {
  // legacy renderDocViewerHistoryPanel / app.js 接线 → DocViewerDrawer 历史版本面板
  assert.match(viewerSrc, /icon=\{<DeleteOutlined \/>\}/, '历史版本行带删除按钮');
  assert.match(viewerSrc, /\{copy\.viewerDeleteVersionBtn\}/);
  assert.match(viewerSrc, /versions\.length > 1 \? \(/, '只剩一个版本时不给删除按钮');
  assert.match(fs.readFileSync(pageApiFile, 'utf8'), /documents\/version-delete/, '删除走新增的 worker 动作');
  assert.match(viewerSrc, /viewerDeleteVersionConfirmTitle/, '删前确认');
  assert.match(viewerSrc, /requireAck: true/, '确认框带不可恢复勾选');
  assert.match(viewerSrc, /if \(previewVersionId === ver\.id\) setPreviewVersionId\(''\);/, '删的是正在预览的版本就落回最新版');
});

test('document preview resets scroll whenever the drawer body re-renders (WHTEST-1277)', () => {
  // legacy openDocViewer 的 scrollTop=0（须在 openDialog 之后）→ DocViewerDrawer 的复位 effect：
  // 文档 / 预览版本 / 页签变化（抽屉正文每次（重新）呈现）后把正文滚动归零，React effect 在渲染后执行。
  assert.equal((viewerSrc.match(/bodyRef\.current\?\.scrollTo\(\{ top: 0 \}\);/g) || []).length, 1, '旧位置的归零已移除');
  assert.match(viewerSrc, /\}, \[doc\?\.id, previewVersionId, activeTab\]\);/, '复位挂在抽屉正文变化之后（渲染后执行，等效 openDialog 之后归零）');
});

test('search placeholder is short enough for the input in both languages (WHTEST-1276)', () => {
  assert.match(i18nJs, /docSearchPlaceholder: '搜索文档'/);
  assert.match(i18nJs, /docSearchPlaceholder: 'Search documents'/);
  assert.doesNotMatch(i18nJs, /搜索文档名称、类型或上传人/);
  assert.match(docsViewSrc, /placeholder=\{copy\.docSearchPlaceholder\}/, '输入框 placeholder 绑定短文案键');
});

test('new copy pairs exist in zh and en', () => {
  for (const key of [
    'docReviewLiveNote',
    'viewerDeleteVersionBtn',
    'viewerDeleteVersionTitle',
    'viewerDeleteVersionConfirmTitle',
    'viewerDeleteVersionConfirmMsg',
    'viewerVersionDeleted',
  ]) {
    const hits = i18nJs.split(key + ':').length - 1;
    assert.equal(hits, 2, key + ' 必须在 zh / en 各出现一次，实际 ' + hits);
  }
});

test('the React mount chain loads the page-runs module with the page (split drafts script is gone: splits write straight to the store)', () => {
  // legacy boot.ts 加载顺序守卫 → main.tsx 挂载链（main.tsx → App → RequirementsPage → 页面壳）。
  const main = fs.readFileSync(mainFile, 'utf8');
  const appEntry = fs.readFileSync(appEntryFile, 'utf8');
  const shell = fs.readFileSync(shellFile, 'utf8');
  assert.match(main, /createRoot\(root\)\.render\(/);
  assert.match(main, /<App \/>/);
  assert.match(appEntry, /<RequirementsPage \/>/);
  // page-runs 模块随页面装配加载：页面壳（拆解徽标）与评审 store（恢复 / 心跳）同一来源
  assert.match(shell, /import pageRuns from ['"]\.\/utils\/pageRuns['"];/, '页面壳加载 page-runs 模块');
  assert.match(shell, /from ['"]\.\/components\/review\/runStore['"];/);
  assert.match(runStoreSrc, /import pageRuns from ['"]\.\.\/\.\.\/utils\/pageRuns['"];/);
  // 拆解草稿脚本已随直接落库一起下线：整棵前端源码不再引用
  assert.ok(!/splitDrafts/.test(readAllUiSources()), '拆解草稿脚本已随直接落库一起下线');
});

test('plugin yaml gates the new actions like the split-job ones; version delete is a write', () => {
  const yaml = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/requirements/wharttest.plugin.yaml'),
    'utf8',
  );
  for (const line of [
    '    ai/page-runs: project.view',
    '    ai/page-run-save: project.view',
    '    ai/page-run-delete: project.view',
    // WHTEST-1470/1319：写动作统一走 plugin.data.write（不再随 project.write 别名放行）。
    '    documents/version-delete: plugin.data.write',
  ]) {
    assert.ok(yaml.includes(line), 'yaml 缺少 ' + line);
  }
});