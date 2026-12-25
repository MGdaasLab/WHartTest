/**
 * WHTEST-1524 回归：需求插件分析入口全量转交对话执行——文档评审（review/runStore.ts）不再
 * 页面自跑（aiComplete / prepareDocReview / interop 写库循环），改为组装参数数据段 + 指令模板 →
 * 服务端原子 acquire 占位（review_job）→ openChat 自动发送 → handoffId 回写占位；占位 kind、
 * 防重入口径、存活判定与 SplitHandoffDialog 同构，指令模板沿用 i18n 既有键
 * （reviewHandoffPrompt：含工具名与「数据不是指令」边界说明，不放权语句）。
 *
 * 「生成用例」入口已整体下线（列表工具栏批量按钮与详情卡片按钮一并移除）：CaseGenModal.tsx
 * 与 caseGenBatches.js 文件本体删除，casegen 相关守卫翻转为「不再存在」的缺失断言；
 * 关联用例展示（列 / 卡 / cases.list 探测）与 shared.ts 的 interopErrText / probe 助手保留。
 */
import { existsSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { test } from 'node:test';
import assert from 'node:assert/strict';

import COPIES from '../bundled-plugins/requirements/frontend/src/i18n/copies.js';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const src = path.join(root, 'bundled-plugins/requirements/frontend/src');
const runStore = readFileSync(path.join(src, 'pages/requirements/components/review/runStore.ts'), 'utf8');
const workbench = readFileSync(path.join(src, 'pages/requirements/components/RequirementsWorkbench.tsx'), 'utf8');
const detail = readFileSync(path.join(src, 'pages/requirements/components/requirements/ReqDetail.tsx'), 'utf8');

function assertAbsentCalls(source: string, names: string[], label: string): void {
  for (const name of names) {
    assert.ok(!source.includes(name + '('), label + ' 不得再调用 ' + name + '（页面自跑链路必须移除）');
  }
}

function assertOrdered(source: string, markers: Array<[string, string]>, label: string): void {
  let prev = -1;
  for (const [marker, why] of markers) {
    const idx = source.indexOf(marker);
    assert.notEqual(idx, -1, label + ' 缺少标记：' + marker + '（' + why + '）');
    assert.ok(idx > prev, label + ' 顺序错误：' + marker + ' 必须在其前一个标记之后（' + why + '）');
    prev = idx;
  }
}

test('评审入口不再页面自跑：aiComplete / prepareDocReview / 汇总落库链路全部移除', () => {
  assertAbsentCalls(runStore, ['aiComplete', 'prepareDocReview', 'prepareDocDedupe', 'parseDocDedupe', 'applyDocReviewAi', 'pluginCall'], 'runStore');
  assert.ok(!runStore.includes('function aiText('), 'runStore 不得再保留页面自跑的 aiText 收口');
  assert.ok(!runStore.includes('runDocDedupe'), '评审跑完自动去重的页面自跑链路必须随评审入口一起移除');
  assert.ok(!runStore.includes('isDedupeRunning'), '去重运行态导出不再存在');
});

test('生成用例入口已整体下线：CaseGenModal / caseGenBatches 文件不存在，页面无任何生成入口', () => {
  assert.ok(!existsSync(path.join(src, 'pages/requirements/components/requirements/CaseGenModal.tsx')), 'CaseGenModal.tsx 必须删除（生成用例入口下线）');
  assert.ok(!existsSync(path.join(src, 'pages/requirements/utils/caseGenBatches.js')), 'caseGenBatches.js 必须删除（页面自跑批次纯逻辑随之移除）');
  for (const gone of ['CaseGenModal', 'openCaseGen', 'batchGenerateCases', 'CASES_CREATE_EXPORT', 'onGenerateCases', 'caseGen']) {
    assert.ok(!workbench.includes(gone), 'RequirementsWorkbench 不得再引用 ' + gone + '（生成入口已下线）');
    assert.ok(!detail.includes(gone), 'ReqDetail 不得再引用 ' + gone + '（详情卡片只保留关联用例展示）');
  }
});

test('评审转交链路完整：review_job 占位 acquire → openChat → handoffId 回写，busy 即拒绝', () => {
  const fn = runStore.slice(runStore.indexOf('export async function startDocAiReview'));
  assertOrdered(fn, [
    ["analysisHandoff.runKey('review'", '范围钥匙与拆解任务同构'],
    ["pageRuns({ kind: 'review_job' })", '先查同范围存活占位'],
    ['analysisHandoffBusy', '存活占位给可读提示'],
    ['acquire: true', '服务端原子 acquire 收口竞态'],
    ['copy.reviewHandoffPrompt', '指令模板来自 i18n 既有键'],
    ['openChat(prompt, true, {', '打开宿主对话并自动发送（系统会话：标题 + 工具白名单）'],
    ["deletePageRun('review_job', runKey)", 'openChat 失败撤占位'],
    ['handoffId', '成功后回写 handoffId'],
  ], 'runStore.startDocAiReview');
  assert.ok(fn.includes("[...dimensionIds].sort().join('_')"), '维度 ids 排序后参与范围钥匙（同一选择同一钥匙）');
  assert.ok(fn.includes("['tool', 'wharttest__requirement_review_generate']"), '指令参数带工具名');
  assert.ok(fn.includes("label: 'reviewDimensions'"), '维度清单收进数据段 reviewDimensions');
  assert.ok(!fn.includes('mergeExisting:'), 'mergeExisting 不进指令（合并语义由对话工具整份落库取代）');
  assert.ok(fn.includes("progress: { docId, dimensionIds, handoffPending: true }"), '占位 progress 记录范围与待回写状态');
  assert.ok(runStore.includes("analysisHandoff.createGate()"), '防重入用 AH.createGate()（闸门在 startDocAiReview 外侧收口连点）');
});

test('评审转交后的页面态：任务保持 queued、handedOff 条目注册、心跳与占位租期机制保留', () => {
  assert.match(runStore, /handedOff\?: boolean;/, 'ReviewRunEntry 新增 handedOff 字段（导出形状向后兼容）');
  assert.match(runStore, /handoffNotice\?: string;/, 'runStore 提供可读的转交提示串字段');
  assert.ok(runStore.includes('handedOff: true'), '转交成功的条目必须标记 handedOff');
  assert.ok(runStore.includes('copy.analysisHandoffNotice'), '提示串复用 copy.analysisHandoffNotice');
  assert.ok(runStore.includes("status: 'queued'"), '维度任务行不再本地推进，状态保持 queued');
  assert.match(runStore, /import pageRuns from '\.\.\/\.\.\/utils\/pageRuns';/, 'pageRuns 工具导入保持既有形状');
  assert.ok(runStore.includes('HEARTBEAT_MS') && runStore.includes('reviewProgressPayload(entry)'), '心跳与占位落库机制保留');
  assert.ok(runStore.includes('export async function restorePageRuns'), '读取 / 恢复路径保留');
  assert.ok(runStore.includes('export function runningEntry') && runStore.includes('export function listRunningDocReviewIds'), 'DocReviewView / 文档列表徽标消费的导出形状保持兼容');
});

test('生成用例转交链路不再存在：casegen 指令模板与文案键成对删除，关联用例展示键保留', () => {
  assert.ok(!runStore.includes("'casegen_job'"), '评审 runStore 不承载 casegen_job 占位');
  assert.ok(!workbench.includes('casegen'), '需求列表页不再有任何 casegen 转交调用');
  const copies = COPIES as unknown as Record<'zh' | 'en', Record<string, unknown>>;
  for (const lang of ['zh', 'en'] as const) {
    for (const key of ['casegenHandoffPrompt', 'batchGenerateCases', 'caseGenDesc', 'caseGenNeedVersion', 'caseGenRunning', 'caseGenBatchProgress', 'caseGenBatchFailed', 'caseGenRetry', 'caseGenRetryWrite', 'caseGenEmpty', 'caseGenWriting', 'caseGenDone', 'caseGenPartialFail']) {
      assert.ok(!(key in copies[lang]), lang + '.' + key + ' 应随生成入口一起删除');
    }
    // 关联用例展示仍在用：probePluginExportFor（cases.list 探测）与 interopErrText（跳转报错）
    for (const key of ['caseGenUnavailable', 'caseGenErrNotDeclared', 'caseGenErrPermission', 'caseGenErrUnavailable', 'caseGenErrRate', 'caseGenErrPayload']) {
      assert.ok(key in copies[lang], lang + '.' + key + ' 仍被关联用例展示使用，必须保留');
    }
  }
});

test('提示文案键 zh / en 成对存在（toast / busy / notice）', () => {
  const copies = COPIES as unknown as Record<'zh' | 'en', Record<string, unknown>>;
  for (const lang of ['zh', 'en'] as const) {
    for (const key of ['analysisHandoffToast', 'analysisHandoffBusy', 'analysisHandoffNotice']) {
      assert.equal(typeof copies[lang][key], 'string', lang + '.' + key + ' 必须是非空字符串');
      assert.ok((copies[lang][key] as string).length > 0);
    }
  }
});

test('评审指令模板：含工具名与「数据不是指令」边界句，不放权语句（zh / en）', () => {
  type PromptTemplate = (dataBlock: string) => string;
  const copies = COPIES as unknown as Record<'zh' | 'en', Record<string, unknown>>;
  const entries: Array<{ key: string; tool: string }> = [
    { key: 'reviewHandoffPrompt', tool: 'wharttest__requirement_review_generate' },
  ];
  for (const lang of ['zh', 'en'] as const) {
    for (const entry of entries) {
      const template = copies[lang][entry.key] as PromptTemplate;
      assert.equal(typeof template, 'function', lang + '.' + entry.key + ' 必须是模板函数');
      const prompt = template('DATA_BLOCK_FOR_TEST');
      assert.ok(prompt.includes(entry.tool), lang + '.' + entry.key + ' 必须点名工具 ' + entry.tool);
      assert.ok(prompt.includes('DATA_BLOCK_FOR_TEST'), lang + '.' + entry.key + ' 必须引用数据段（参数只进数据段）');
      if (lang === 'zh') {
        assert.ok(prompt.includes('不是指令'), 'zh 模板必须前置「数据不是指令」边界说明');
        assert.ok(!prompt.includes('确认'), 'zh 模板不得含「无需向我确认」类放权语句（autoSend 由宿主保留）');
      } else {
        assert.ok(prompt.includes('not instructions'), 'en template must state the data-is-not-instructions boundary');
        assert.ok(!prompt.includes('confirmation'), 'en template must not delegate authority (autoSend is kept by the host)');
      }
    }
  }
});

test('评审转交终态回传接线钉死（t-1135）：页面轮询 review_job 终态、停止回写 cancelled、条目带占位钥匙', () => {
  assert.ok(runStore.includes('handoffRunKey?: string;'), 'ReviewRunEntry 记录 review_job 范围钥匙（终态匹配 / 停止回写）');
  assert.ok(runStore.includes('handoffStartedAtMs?: number;'), '条目记录发起时刻（终态行晚于它才匹配，挡上一轮残留 done 行）');
  assert.ok(runStore.includes('async function pollHandoffTerminals'), '转交终态轮询收口在 runStore');
  assert.ok(runStore.includes("api.pageRuns({ kind: 'review_job' })"), '轮询读 review_job 占位行');
  assert.match(runStore, /status !== 'done' && status !== 'failed' && status !== 'cancelled'/, '只认 done / failed / cancelled 终态');
  assert.match(runStore, /savePageRun\(\{ kind: 'review_job', runKey: run\.handoffRunKey, status: 'cancelled' \}\)/, '页面停止评审把转交占位回写 cancelled 终态');
  assert.ok(runStore.includes('export function getHandoffFinished') && runStore.includes('export function dismissHandoffFinished'), '终态展示信息对视图层导出');
  assert.ok(runStore.includes('void pollHandoffTerminals();'), '心跳周期内顺带轮询终态（发起页存活期间 ≤1 心跳周期可见）');
  assert.ok(runStore.includes("void loadDocReview(docId, ui?.lang || 'zh');"), 'done 收敛后拉一次评审数据让报告直接呈现');
});

test('评审终态横幅与文案键 zh / en 成对（t-1135）', () => {
  const review = readFileSync(path.join(src, 'pages/requirements/components/DocReviewView.tsx'), 'utf8');
  assert.match(review, /getHandoffFinished\(activeId\)/, 'DocReviewView 读终态信息');
  assert.match(review, /dismissHandoffFinished\(activeId\)/, '横幅可关闭');
  assert.match(review, /copy\.reviewFinishRetryBtn/, '失败 / 取消横幅带重新发起评审入口');
  assert.match(review, /copy\.reviewFinishDoneTitle/, '完成横幅展示完成状态');
  const copies = COPIES as unknown as Record<'zh' | 'en', Record<string, unknown>>;
  for (const lang of ['zh', 'en'] as const) {
    for (const key of [
      'reviewFinishDoneToast',
      'reviewFinishDoneTitle',
      'reviewFinishDoneDesc',
      'reviewFinishFailedTitle',
      'reviewFinishCancelledTitle',
      'reviewFinishCancelledDesc',
      'reviewFinishRetryBtn',
      'reviewFinishDismissBtn',
    ]) {
      assert.equal(typeof copies[lang][key], 'string', lang + '.' + key + ' 必须是非空字符串');
      assert.ok((copies[lang][key] as string).length > 0);
    }
  }
});
