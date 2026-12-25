/**
 * WHTEST 本批次（需求管理插件）前端接线的静态守卫（React 版源码标记；
 * legacy DOM 控制器 app.js / markup.html / boot.ts 已删除）：
 * - 1313 预览抽屉打开即回原文页签（「展开态跨重开保持」的 DOM 守卫随重置行为下线）；
 * - 1317 需求抽屉保存失败写内联错误行（不再只靠即逝 toast）；
 * - 1422 去重只呈现最终结果：合并徽标 / +N / 重新去重按钮 / 完成提示全部下线；
 * - 1440 评审问题按 严重度 > 模块顺序 排序（真实纯逻辑在 requirementsReviewSort.test.ts）；
 * - 1442/1524/1565 恢复条目按共享心跳轮询：徽标 timely 回落、报告 / 对照结果自动回传；
 * - 1483 文档行内「更新文档」入口 + ImportDialog 版本上传保存；
 * - 1529 文档表列头 文档版本 / 项目版本 / 创建人（导入弹窗字段名不受影响）；
 * - 1568 切文档管理 / 需求列表页签重新调接口。
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { test } from 'node:test';
import assert from 'node:assert/strict';

import COPIES from '../bundled-plugins/requirements/frontend/src/i18n/copies.js';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const src = path.join(root, 'bundled-plugins/requirements/frontend/src');
function readUi(rel: string): string {
  return readFileSync(path.join(src, rel), 'utf8');
}

const appTsx = readUi('pages/requirements/RequirementsApp.tsx');
const workbench = readUi('pages/requirements/components/RequirementsWorkbench.tsx');
const viewer = readUi('pages/requirements/components/DocViewerDrawer.tsx');
const editor = readUi('pages/requirements/components/requirements/ReqEditorDrawer.tsx');
const reviewView = readUi('pages/requirements/components/DocReviewView.tsx');
const runStore = readUi('pages/requirements/components/review/runStore.ts');
const checks = readUi('pages/requirements/components/review/checks.ts');
const docsView = readUi('pages/requirements/components/DocsView.tsx');
const importDialog = readUi('pages/requirements/components/ImportDialog.tsx');
const compare = readUi('pages/requirements/components/CompareWorkbench.tsx');

function sliceBetween(srcText: string, startMarker: string, endMarker: string): string {
  const start = srcText.indexOf(startMarker);
  assert.notEqual(start, -1, startMarker + ' 必须存在');
  const end = srcText.indexOf(endMarker, start + startMarker.length);
  assert.notEqual(end, -1, endMarker + ' 必须存在');
  return srcText.slice(start, end);
}

test('1313 预览抽屉打开回到原文页签（展开态跨重开保持的 DOM 守卫已随 React 重置行为下线）', () => {
  // legacy openDocViewer 把历史面板展开态存进 state 并跨重开保持；React DocViewerDrawer
  // 每次打开都回到 props 版本 + 原文页签（打开 useEffect），旧守卫对象不再存在：
  // 迁移后只守「历史版本页签保留 + 打开即回原文」这条新口径。
  assert.match(viewer, /setActiveTab\('text'\);/, '打开预览即回到原文页签');
  assert.match(viewer, /key: 'history'/, '历史版本页签保留');
});

test('1317 需求抽屉有常驻内联错误行，保存失败写行、打开与成功时清行', () => {
  assert.match(editor, /const \[saveError, setSaveError\] = useState\(''\);/, '内联错误状态存在');
  const submitFn = sliceBetween(editor, 'const handleFinish', 'return (');
  assert.match(submitFn, /setSaveError\(errMsg\(err\)\);/, '失败必须写内联错误（WHTEST-1317）');
  assert.match(editor, /role="alert"/, '错误行带 alert 语义');
  // 打开抽屉清掉上一轮错误；保存成功同样清行（打开 effect + 提交入口各一处）
  assert.match(editor, /if \(!open\) return;\s*\n\s*setSaveError\(''\);/, '打开抽屉必须清掉上一轮错误');
  assert.ok(
    (editor.match(/setSaveError\(''\)/g) || []).length >= 3,
    '打开 / 提交 / 手动关闭错误都要清行',
  );
});

test('1422 去重只呈现最终结果：合并徽标 / +N / 重新去重按钮 / 完成提示全部下线', () => {
  const reviewUi = reviewView + runStore;
  for (const stale of ['dedupeMergedBadge', 'dedupeMergedKpi', 'dedupeHoverTitle', 'dedupeExtraDimsTitle', 'dedupeExtraLocTitle', 'dedupeRerunBtn', 'dedupeRunningBtn', 'dedupeDoneToast', 'data-doc-dedupe', 'mergedBadgeHtml', 'dimExtraHtml']) {
    assert.ok(!reviewUi.includes(stale), `评审视图不应再引用 ${stale}`);
  }
  for (const key of ['dedupeMergedBadge', 'dedupeMergedKpi', 'dedupeHoverTitle', 'dedupeExtraDimsTitle', 'dedupeExtraLocTitle', 'dedupeRerunBtn', 'dedupeRunningBtn', 'dedupeDoneToast', 'dedupeHandoffBtn', 'dedupeHandoffPrompt', 'dedupeChatTitle', 'dedupeChatUserMsg']) {
    assert.ok(!(key in COPIES.zh), `zh 词典应删除 ${key}`);
    assert.ok(!(key in COPIES.en), `en 词典应删除 ${key}`);
  }
  // 前端「查重合并」入口已下线：报告页不再有转交按钮、也不再组装 doc_dedupe 转交指令；
  // 1422 的「只展示最终结果」口径由后端 AI 工具（wharttest__requirement_doc_dedupe）与
  // 去重结果展示（dedupeView.js / checks.ts）延续。
  assert.doesNotMatch(runStore, /runDocDedupe/, 'runStore 不再页面自跑去重');
  assert.doesNotMatch(reviewView, /dedupeHandoffBtn/, '评审报告页不再有「查重合并」转交入口');
  assert.doesNotMatch(reviewView, /AH\.buildPrompt\(\s*'doc_dedupe'/, '不再组装去重转交指令');
  assert.match(runStore, /analysisHandoffBusy/, '同范围存活占位给可读提示');
  assert.doesNotMatch(reviewUi, /dedupeDoneToast/);
});

test('1440 评审清单按 严重度 > 模块顺序 排序，排序收口在 review 的 checks 纯逻辑层', () => {
  // legacy boot.ts 的全局注册随 DOM 控制器删除：React 由 review/checks.ts 直接 import 排序模块
  assert.match(checks, /import reviewSort from '\.\.\/\.\.\/utils\/reviewSort';/);
  assert.match(checks, /reviewSort\.sortReviewIssues\(view\.issues, moduleNames\)/, '按 严重度 > 模块顺序 排序');
  assert.match(checks, /moduleNames/, '模块顺序取该文档拆分模块的展示顺序');
  assert.match(reviewView, /buildIssueRows\(data, doc\?\.modules/, '排序输入用文档拆分模块的展示顺序');
});

test('1442/1524/1565 恢复条目按共享心跳轮询并回传结果', () => {
  // 评审：租约心跳复用共享常量；回页恢复从 page-runs 拉取；到点重查收口在 armRestoredRecheck
  assert.match(runStore, /pageRuns\.HEARTBEAT_MS/, '轮询节拍复用共享心跳常量');
  assert.match(runStore, /export async function restorePageRuns\(\): Promise<void> \{/, '回页恢复拉取 page-runs');
  assert.match(runStore, /function armRestoredRecheck\(\): void \{/, '恢复条目到点（租期到期前）重查');
  // 评审结果自动回传（WHTEST-1524 全量转交口径）：评审转交对话执行（review_job 占位 +
  // wharttest__requirement_review_generate 落库），页面登记 handedOff 条目展示「已在对话中
  // 执行」提示；回页 restorePageRuns / loadDocReview 回读落库结果。
  assert.match(runStore, /kind: 'review_job',\s*runKey,\s*progress: \{ docId, dimensionIds, handoffPending: true \},\s*acquire: true,/, '评审占位原子 acquire');
  assert.match(runStore, /analysisHandoff\.buildPrompt\(\s*'review',/, '评审转交指令用共享模板组装');
  assert.match(runStore, /handedOff: true,/, '登记 handedOff 条目（任务行不再本地跑）');
  assert.doesNotMatch(runStore, /aiComplete|prepareDocReview/, '页面不再自跑评审');
  assert.match(reviewView, /void loadDocReview\(activeId, host\.lang\);/, '回页回读落库结果（结果自动回传）');
  // 对照：恢复条目到点核对 + 心跳 + 收尾回读落库报告（loadSavedAlign）
  assert.match(compare, /recheckRestoredAlign/, '对照恢复条目到点核对');
  assert.match(compare, /PR\.HEARTBEAT_MS/, '对照心跳复用共享常量');
  assert.match(compare, /PR\.partitionRuns\(res\.runs, pageRunsNow\(\)\)/, '对照恢复按 live/stale 分区');
  assert.match(compare, /loadSavedAlign/, '对照收尾即回读落库报告');
  // 拆解占位徽标：页面壳与工作台各自按周期重查 page-runs
  assert.match(appTsx, /refreshSplitRuns/, '拆解占位徽标周期刷新');
  assert.match(appTsx, /window\.setInterval\(\(\) => void refreshSplitRuns\(\), 60_000\);/);
  assert.match(workbench, /window\.setInterval\(\(\) => void load\(\), 60000\);/, 'page-runs 恢复条目到点重查');
});

test('1483 文档行内「更新文档」入口 + ImportDialog 版本上传保存链路', () => {
  // legacy docPvDialog 独立弹窗已并入 ImportDialog 的 version 模式：行内入口交父级打开上传
  assert.match(docsView, /onUpdateVersion\(d\.id\)/, '文档行内要有更新版本入口');
  assert.match(
    appTsx,
    /onUpdateVersion=\{\(docId\) => setImportState\(\{ mode: 'version', presetDocId: docId \}\)\}/,
    '入口交给父级打开 ImportDialog 版本上传',
  );
  assert.match(importDialog, /useState<'new' \| 'version'>\(mode\);/, 'ImportDialog 支持更新现有文档模式');
  assert.match(importDialog, /api\.uploadDocumentVersion\(/, '保存必须走文档版本上传（legacy documents/update 的等价接口）');
  for (const key of ['docPvDialogTitle', 'docPvSavedOk', 'docVerCol', 'docPvCol']) {
    assert.ok(typeof COPIES.zh[key] === 'string' && typeof COPIES.en[key] === 'string', `词典缺少 ${key}`);
  }
});

test('1529 文档表列头 文档版本 / 项目版本 / 创建人；导入弹窗字段名不受影响', () => {
  // React DocsView 的列头与导入弹窗共用同一批词典键（docVersion / projectVersion / colUploader）
  assert.match(docsView, /title: copy\.docVersion/, '文档版本列头保留');
  assert.match(docsView, /title: copy\.projectVersion/, '项目版本列头保留');
  assert.match(docsView, /title: copy\.colUploader/, '创建人列头保留');
  assert.equal(COPIES.zh.colUploader, '创建人');
  assert.equal(COPIES.en.colUploader, 'Creator');
  assert.equal(COPIES.zh.docVerCol, '文档版本');
  assert.equal(COPIES.zh.docPvCol, '项目版本');
  // 导入弹窗的字段名保持原样（文档版本号 / 关联项目版本）
  assert.equal(COPIES.zh.docVersion, '文档版本号');
  assert.equal(COPIES.zh.projectVersion, '关联项目版本');
  assert.match(importDialog, /\{copy\.projectVersion\}/, '导入弹窗字段标签不变');
  assert.match(importDialog, /\{copy\.docVersion\}/, '导入弹窗字段标签不变');
});

test('1568 切文档管理 / 需求列表页签重新调接口', () => {
  // React 三视图按条件渲染：切页签会重挂对应视图，各自 effect 重新拉数据
  const viewSwitch = sliceBetween(appTsx, '{reviewDocId !== null ? (', '</main>');
  assert.ok(viewSwitch.includes("mainView === 'docs'"), '文档管理分支保留');
  assert.ok(viewSwitch.includes("mainView === 'reqs' ? ("), '需求列表分支保留');
  assert.match(viewSwitch, /<RequirementsWorkbench/, '需求列表是独立组件：切回即重挂重取');
  assert.match(workbench, /api\.listRequirements\(/, '需求列表挂载即按当前筛选取数');
  assert.match(appTsx, /void reloadDocuments\(\);/, '文档列表在 ready / 项目 / 语言变化时重拉');
});