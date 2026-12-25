import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

// 需求管理 · 评审报告去掉人工确认和处理流程（WHTEST-1198）。
// 口径：AI 审核完成即「已评审」——报告页没有步骤条与「确认通过 / 退回修改」，只剩 评审维度 / 导出报告 /
// 重新 AI 审核；问题清单没有处理流程（无状态列、状态筛选与 解决 / 忽略 / 重新打开），「转为需求」入口也随转换链路一并下线，问题只读展示；
// 概览卡与文档列表用同一套 已评审 / 未评审 口径。服务端的问题状态接口与数据字段保持兼容，只是页面不再调用。
// 这里是不回退的静态守卫（仓库惯例，同 floatingDrawers.test.ts）；导出报告的守卫在 pytest
// tests/test_requirements_bundled_plugin.py（导出逻辑在 Python 侧）。
// 前端已 React 化（legacy markup.html / app.js / renderers.js 已删除）：守卫改读 DocReviewView /
// review/* / DocsView 等 React 组件源码标记，i18n 词典读 frontend/src/i18n/copies.js。

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const pluginSrc = path.join(repoRoot, 'bundled-plugins/requirements/frontend/src');
const reqPageDir = path.join(pluginSrc, 'pages/requirements');
const componentsDir = path.join(reqPageDir, 'components');
const reviewDir = path.join(componentsDir, 'review');
const i18nFile = path.join(pluginSrc, 'i18n/copies.js');

type Copy = Record<string, unknown>;
let cachedI18n: { zh: Copy; en: Copy } | null = null;

function readText(absPath: string): string {
  return fs.readFileSync(absPath, 'utf8');
}

/** 大文件上的断言只报「缺什么 / 多什么」，不把整份源码打进失败信息。 */
function assertHas(source: string, re: RegExp, what: string): void {
  assert.ok(re.test(source), '缺少：' + what);
}

function assertLacks(source: string, re: RegExp, what: string): void {
  assert.ok(!re.test(source), '不应出现：' + what);
}

// React 源码（迁移前读 legacy markup.html / app.js / renderers.js / style.css 的等价守卫对象）
const docReviewTsx = readText(path.join(componentsDir, 'DocReviewView.tsx'));
const issueDrawerTsx = readText(path.join(reviewDir, 'IssueDetailDrawer.tsx'));
const pickDialogTsx = readText(path.join(reviewDir, 'DimensionPickDialog.tsx'));
const runStoreTs = readText(path.join(reviewDir, 'runStore.ts'));
const checksTs = readText(path.join(reviewDir, 'checks.ts'));
const appTsx = readText(path.join(reqPageDir, 'RequirementsApp.tsx'));
const workbenchTsx = readText(path.join(componentsDir, 'RequirementsWorkbench.tsx'));
const docsViewTsx = readText(path.join(componentsDir, 'DocsView.tsx'));
const apiTs = readText(path.join(reqPageDir, 'api.ts'));
const reqCss = readText(path.join(pluginSrc, 'styles/requirements.css'));
const reqUiSources = [appTsx, workbenchTsx, docsViewTsx, docReviewTsx, issueDrawerTsx, pickDialogTsx, runStoreTs, checksTs].join('\n');

/** 在沙箱 window 上加载真实的 copies.js（ESM 仅一处 default 导出，替换后可在沙箱求值）。 */
function loadI18n(): { zh: Copy; en: Copy } {
  if (cachedI18n) return cachedI18n;
  const sandbox: { REQ_I18N?: { zh: Copy; en: Copy } } = {};
  const src = readText(i18nFile).replace(/export default COPIES;?/, 'window.REQ_I18N = COPIES;');
  new Function('window', src)(sandbox);
  assert.ok(sandbox.REQ_I18N, 'copies.js must set window.REQ_I18N');
  cachedI18n = sandbox.REQ_I18N;
  return cachedI18n;
}

test('review report page has no manual confirm step: dimensions, export and AI (re-)run remain', () => {
  // 报告页头部动作：评审维度 / 导出报告 / 发起（重新）AI 审核；「查重合并」转交按钮已随入口一并下线
  //（DocReviewView 头部 Space 动作区恰好三个按钮）
  const headStart = docReviewTsx.indexOf('<Space wrap size={8}>');
  const head = docReviewTsx.slice(headStart, docReviewTsx.indexOf('</Space>', headStart));
  assert.ok(head.length > 0);
  assertHas(head, /copy\.manageReviewDims/, 'manageReviewDims');
  assertLacks(head, /dedupeHandoffBtn|doc_dedupe/, '查重合并按钮已随入口一并下线');
  assertHas(head, /copy\.exportReport/, 'exportReport');
  assertHas(head, /\{runLabel\}/, 'AI 审核（重跑）按钮');
  assert.equal((head.match(/<Button/g) || []).length, 3);
  // 按钮文案都来自 copy：首次「发起 AI 审核」、已有报告「重新 AI 审核」（runLabel 的取值链）
  assertHas(docReviewTsx, /copy\.runDocAiReview/, 'runDocAiReview');
  assertHas(docReviewTsx, /copy\.rerunDocAiReview/, 'rerunDocAiReview');

  // 确认弹窗、确认通过 / 退回修改 与步骤条都没有入口，也不留死样式 / 死调用
  for (const removed of ['docConfirmDialog', 'btnDocApprove', 'btnDocReject', 'btnSubmitDocConfirm']) {
    assertLacks(reqUiSources, new RegExp(removed), removed);
    assertLacks(reqCss, new RegExp(removed), removed);
  }
  for (const dead of [/\.stepper \{/, /\.step-card/, /docConfirm/]) {
    assertLacks(reqCss, dead, '样式 ' + dead.source);
    assertLacks(reqUiSources, dead, '组件 ' + dead.source);
  }
  assertLacks(reqUiSources + apiTs, /documents\/review\/confirm/, 'documents/review/confirm 调用');
  for (const text of ['确认通过', '退回修改', '人工确认', '待人工确认']) {
    assertLacks(docReviewTsx + issueDrawerTsx, new RegExp(text), '组件文案 ' + text);
  }

  // 部分维度失败仍如实显示并可重试：去掉确认不等于隐藏失败
  assertHas(docReviewTsx, /getFailedReviewDimensions\(/, '失败维度识别');
  assertHas(docReviewTsx, /copy\.docReviewPartialBannerTitle\(/, '失败维度提示');
  assertHas(docReviewTsx, /copy\.retryFailedDimsBtn\(/, '失败维度重试入口');
});

test('issue surfaces keep the read-only drawer (convert entry offline); the standalone issues workbench is removed', () => {
  // 问题工作台随页签整体下线：页面壳 / 工作台 / 文档列表组件不再有工作台面板、控件与取数状态
  for (const gone of ['mainIssuesPane', 'unifiedIssuesTable', 'unifiedIssuesBody', 'issueFilterKeyword', 'issueSeverityFilter', 'issuesPagerPages', 'btnIssuesManageDims', 'btnIssuesDocReport']) {
    assertLacks(reqUiSources, new RegExp(gone), gone);
  }
  assertLacks(reqUiSources, /refreshUnifiedIssues|renderUnifiedIssuesView|ISSUE_LIST_STATE|issuesView/, '问题工作台取数与状态');
  // api.ts 保留 reviews/issues/list 端点封装（服务端契约兼容），但页面组件不再调用它
  assertLacks(reqUiSources, /reviews\/issues\/list|listIssues\(/, '工作台取数调用');

  // 报告页「发现问题清单」同样没有状态列：React 里由 issueColumns 的 5 个列定义守卫，空态走 antd emptyText
  // （legacy colspan=5 空行静态标记已随 markup 删除）
  const colsStart = docReviewTsx.indexOf('const issueColumns');
  const issueCols = docReviewTsx.slice(colsStart, docReviewTsx.indexOf('];', colsStart));
  assert.ok(issueCols.length > 0);
  for (const key of ['copy.colCode', 'copy.lblCrossIssues', 'copy.lblDimension', 'copy.lblLocation', 'copy.lblSeverity']) {
    assertHas(issueCols, new RegExp(key.replace(/\./g, '\\.')), key);
  }
  assert.equal((issueCols.match(/title: copy\./g) || []).length, 5);
  assertLacks(issueCols, /lblState|col-issue-state|issueStates/, '问题状态列');
  assertHas(docReviewTsx, /emptyText: issueRows\.length > 0 \? copy\.lblNoMatchingIssues : copy\.lblNoBlockingIssues/, '问题清单空态文案');

  // 问题抽屉：解决 / 忽略 / 重新打开 与「转为需求」入口都已去掉，只剩只读展示（外加关闭）
  assertLacks(issueDrawerTsx, /copy\.convertToReq|onConvert|converting|PlusOutlined/, '转为需求入口');
  assertLacks(issueDrawerTsx, /markResolved|issueReopenBtn|issueDismissBtn|Resolve|Dismiss|Reopen/, '问题处理动作');
  assertLacks(reqCss, /issue-inline-panel/, '忽略面板样式');
  // 问题详情里不再有「状态」属性与「处理说明」
  assertLacks(issueDrawerTsx, /状态|lblState|issueStates|resolutionNote/, '问题详情里的状态 / 处理说明');

  // 页面不再改问题状态，「转需求」前端链路也已整体下线（服务端保留兼容，只是不再被前端调用）
  assertLacks(reqUiSources + apiTs, /reviews\/issues\/update|documents\/review\/issue-update/, '问题状态更新调用');
  assertLacks(apiTs, /documents\/review\/issue-to-req/, '转需求调用');
  assertLacks(docReviewTsx + issueDrawerTsx, /issueToRequirement|canConvert|scope === 'document' && !converted/, '转需求链路残留');
});

test('review wording is reviewed / unreviewed in both languages and the overview drops resolved counts', () => {
  const { zh, en } = loadI18n();
  const raw = readText(i18nFile);
  assert.deepEqual(Object.keys(zh).sort(), Object.keys(en).sort());

  // 问题处理流程与「转需求」入口的文案键在两个语言包里一并删除
  for (const key of [
    'issueStates',
    'convertToReq',
    'issueConvertedOk',
    'lblState',
    'markResolved',
    'issueReopenBtn',
    'issueDismissBtn',
    'issueDismissNoteLabel',
    'issueDismissNotePlaceholder',
    'issueDismissConfirmBtn',
    'issueResolutionNoteLabel',
    'issueFilterOpen',
    'issueFilterResolved',
    'issueFilterDismissed',
    'issueFilterAll',
    'ariaIssueStateFilter',
    'issuePagerOpenNote',
    'issueSummaryBar',
  ]) {
    assert.ok(!(key in zh) && !(key in en), key + ' 应已删除');
  }
  for (const text of [
    '待人工确认', '已退回', '确认通过', '退回修改', '人工确认意见',
    '待处理', '已处理', '已忽略', '标记已处理', '处理说明',
    'Mark Resolved', 'Confirm Dismiss', 'Dismiss Reason', 'Resolution Note',
    'Pending Confirmation', 'Reviewer Confirmation Note',
  ]) {
    assert.ok(!raw.includes(text), '文案不应残留「' + text + '」');
  }

  // 文档评审状态只有 未评审 / AI 审核中 / 已评审（没有「待人工确认」这一档），文档列表筛选下拉与字典一致
  assert.deepEqual(Object.keys(zh.docStatusLabels as Copy), ['unreviewed', 'reviewing', 'approved']);
  assert.deepEqual(Object.keys(en.docStatusLabels as Copy), ['unreviewed', 'reviewing', 'approved']);
  // legacy docFilterStatus <select> 静态标记 → DocsView 状态筛选的 options（data-i18n 静态回落已随 markup 删除）
  const selectStart = docsViewTsx.indexOf('aria-label={copy.ariaDocStatusFilter}');
  const select = docsViewTsx.slice(selectStart, docsViewTsx.indexOf(']', selectStart));
  assert.ok(select.length > 0);
  assert.match(select, /\{ value: ''[\s\S]*?value: 'unreviewed'[\s\S]*?value: 'reviewing'[\s\S]*?value: 'approved'/);
  assertLacks(select, /pending_confirm|needs_improvement/, '第四档评审状态');

  // 概览卡已随「插件只供指标」整体下架（前端插件契约 §4.2 / §9）：React 卡组件删除，
  // 只属于卡片的文案键（评审问题 / 高危徽标 / 指标行）一并删除；评审问题只在文档评审弹窗里呈现
  assert.ok(!('cardIssues' in zh) && !('cardIssues' in en), 'cardIssues 应随概览卡删除');
  assert.ok(!('cardHighOpenBadge' in zh) && !('cardHighOpenBadge' in en), 'cardHighOpenBadge 应随概览卡删除');
  assert.ok(!('cardIssuesMeta' in zh) && !('cardIssuesMeta' in en), 'cardIssuesMeta 应已删除');
  assert.ok(!('cardMods' in zh) && !('cardMods' in en), 'cardMods 应随概览卡删除');
  assert.ok(!('cardReqs' in zh) && !('cardReqs' in en), 'cardReqs 应随概览卡删除');
  assert.ok(!('cardRecent' in zh) && !('cardRecent' in en), 'cardRecent 应随概览卡删除');
  assert.ok(!('cardReqApprovedOfTotal' in zh) && !('cardReqApprovedOfTotal' in en), 'cardReqApprovedOfTotal 应随概览卡删除');
  assert.ok(!('cardReqMeta' in zh) && !('cardReqMeta' in en), 'cardReqMeta 应随概览卡删除');
  assert.ok(!fs.existsSync(path.join(componentsDir, 'OverviewCard.tsx')), '概览卡组件应已删除');
  // 问题工作台随页签下线：其汇总键成对删除
  assert.ok(!('issueHighSevNote' in zh) && !('issueHighSevNote' in en), 'issueHighSevNote 应已删除');

  // 空状态引导不再提「关闭问题」「确认」这类处理 / 确认口径
  assert.ok(!('issueEmptyDesc' in zh) && !('issueEmptyDesc' in en), 'issueEmptyDesc 应随工作台删除');
  assertLacks(String(zh.noReviewYet), /确认/, '报告页空状态旧口径');
  const mergeHint = zh.docReviewPickMergeHint as (n: number) => string;
  assertLacks(mergeHint(2), /问题状态/, '重审提示旧口径');
});
