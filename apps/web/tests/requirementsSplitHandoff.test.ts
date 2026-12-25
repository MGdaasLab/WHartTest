import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import SHModules from '../../../bundled-plugins/requirements/frontend/src/pages/requirements/utils/splitHandoff.js';

// 需求管理插件 · 「AI 拆分需求」转交对话执行（t-918）：
// - 弹窗只承载范围选择（文档 / 修订版本 / 模块）；点「转交对话执行」组装精确指令
//   （文档 id/名称、修订版本 id/label、模块 ids/names、语言偏好、指明调用需求生成工具直接入库），
//   经 host.openChat（autoSend:true）转交宿主对话——对话里的 wharttest__requirement_generate
//   按文档范围逐批 one-shot 拆解并直接入库，工具调用记录在对话里可见；
// - 页面本地跑批整链下线：不再调 ai/prepare-split / modules/apply-ai-split，不再自己调模型
//   （recordToChat 口径随之消失），也没有分批进度 / 运行状态；
// - host.openChat 被拒（apiAllowlist 未生效 / 旧宿主）时如实报错，不本地兜底跑批。
// legacy app.js / markup.html / renderers.js 已迁 React：指令组装、runKey 与防重入闸门跑真实的
// utils/splitHandoff.js + i18n/copies.js；转交流程（占位抢占 / openChat 调用 / 收尾）与接线按仓库
// 惯例读 SplitHandoffDialog.tsx 做不回退的静态守卫。

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const pluginRoot = path.join(repoRoot, 'bundled-plugins/requirements');
const uiSrcDir = path.join(pluginRoot, 'frontend/src');
const splitDialogFile = path.join(uiSrcDir, 'pages/requirements/components/SplitHandoffDialog.tsx');
const pageApiFile = path.join(uiSrcDir, 'pages/requirements/api.ts');
const bridgeFile = path.join(pluginRoot, 'frontend/public/bridge.js');
const i18nFile = path.join(uiSrcDir, 'i18n/copies.js');

// 转交链路的纯逻辑模块（runKey / buildPrompt / 防重入闸门）：与页面同一来源，白盒执行直接用真的
const SH = SHModules as {
  runKey: (d: string, v: string, m: string) => string;
  buildPrompt: (range: Record<string, unknown>, tpl: string) => string;
  newHandoffRef: () => string;
  createGate: () => { enter: () => boolean; release: () => void; busy: boolean };
};

/** 整棵 React 前端源码（gone 守卫与 recordToChat 口径按全源码判）。 */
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

type Copy = Record<string, unknown>;
let cachedI18n: { zh: Copy; en: Copy } | null = null;
/** 在沙箱 window 上加载真实的 i18n 拷贝（copies.js，ESM 默认导出 COPIES）。 */
function loadI18n(): { zh: Copy; en: Copy } {
  if (cachedI18n) return cachedI18n;
  const sandbox: { REQ_I18N?: { zh: Copy; en: Copy } } = {};
  const src = fs.readFileSync(i18nFile, 'utf8').replace(/export default COPIES;?/, 'window.REQ_I18N = COPIES;');
  new Function('window', src)(sandbox);
  assert.ok(sandbox.REQ_I18N, 'copies.js must set window.REQ_I18N');
  cachedI18n = sandbox.REQ_I18N;
  return cachedI18n;
}

/** 抽出两个唯一标记之间的源码段（React 组件内的内联函数 / JSX 区块用标记锚点）。 */
function extractBlock(source: string, startMarker: string, endMarker: string): string {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, 'marker not found: ' + startMarker);
  const end = source.indexOf(endMarker, start + startMarker.length);
  assert.ok(end > start, 'end marker not found: ' + endMarker);
  return source.slice(start, end);
}

test('the zh handoff instruction template drives SH.buildPrompt into a precise tool call', () => {
  const zh = loadI18n().zh;
  const prompt = SH.buildPrompt(
    {
      docName: '文档A',
      docId: 'doc-1',
      verLabel: 'V2',
      verId: 'v2',
      moduleIds: ['m2'],
      modules: [{ id: 'm2', name: '支付' }],
    },
    zh.splitHandoffPrompt as string,
  );
  assert.match(prompt, /wharttest__requirement_generate/);
  assert.match(prompt, /documentId: doc-1/);
  assert.match(prompt, /versionId: v2/);
  assert.match(prompt, /name: 支付 | moduleId: m2/);
  assert.match(prompt, /<<<REQ_HANDOFF_DATA/);
  assert.match(prompt, /直接入库/);
});

test('all-modules selection tells the tool the full scope; en builds the en instruction', () => {
  const all = SH.buildPrompt(
    { docName: '文档A', docId: 'doc-1', verLabel: 'V2', verId: 'v2', moduleIds: [], modules: [] },
    loadI18n().zh.splitHandoffPrompt as string,
  );
  assert.match(all, /moduleScope: all-modules/);
  assert.doesNotMatch(all, /- name: 支付/);

  const en = SH.buildPrompt(
    { docName: '文档A', docId: 'doc-1', verLabel: 'V2', verId: 'v2', moduleIds: ['m2'], modules: [{ id: 'm2', name: '支付' }] },
    loadI18n().en.splitHandoffPrompt as string,
  );
  assert.match(en, /wharttest__requirement_generate/);
  assert.match(en, /documentId: doc-1/);
  assert.match(en, /name: 支付 | moduleId: m2/);
  assert.doesNotMatch(en, /无需向我确认/);
});

test('the handoff re-entry gate admits exactly one entry per release (WHTEST-1392)', () => {
  const gate = SH.createGate();
  assert.equal(gate.enter(), true);
  assert.equal(gate.enter(), false, '双击 / 连点只转交一次');
  assert.equal(gate.busy, true);
  gate.release();
  assert.equal(gate.enter(), true, 'release 归还后可再次转交');
});

test('newHandoffRef issues page-unique refs shaped for the server handoff.ref', () => {
  const seen = new Set<string>();
  for (let i = 0; i < 50; i += 1) {
    const ref = SH.newHandoffRef();
    assert.match(ref, /^handoff-[A-Za-z0-9._:-]{1,80}$/, '形状必须过服务端 HANDOFF_REF_RE');
    seen.add(ref);
  }
  assert.ok(seen.size >= 40, '引用应基本唯一');
});

test('a rejected host.openChat surfaces a readable error, drops the placeholder and never falls back locally', () => {
  // legacy handoffSplitToChat 的 openChat 失败路径 → SplitHandoffDialog.handoff 的 catch 块
  const src = fs.readFileSync(splitDialogFile, 'utf8');
  const handoffBody = extractBlock(src, 'const handoff = async () => {', 'const rangeSummary = ');
  // 防重入闸门：enter() 失败直接返回；finally 里 release()
  assert.match(handoffBody, /if \(!gate \|\| !gate\.enter\(\)\) return;/);
  assert.match(handoffBody, /gate\.release\(\);/);
  // autoSend:true 转交（系统会话：标题 + 工具白名单）
  assert.match(handoffBody, /await openChat\(prompt, true, \{/);
  // 登记占位时即带页面自生成的转交引用（progress.handoffId），openChat 以 ref 传同一个值：
  // 会话 handoffRef 与占位行从出生起就是同一条链接，停止 / 出错时平台收口必然找得到这一行，
  // 不再依赖 openChat 之后的最佳努力回写（回写失败会让占位行卡住同范围整整一个租期）。
  assert.match(handoffBody, /const handoffRef = SH\.newHandoffRef\(\);/);
  assert.match(handoffBody, /handoffId: handoffRef,/);
  assert.match(handoffBody, /ref: handoffRef,/);
  assert.doesNotMatch(handoffBody, /handoffId 回写进占位/);
  // 被拒不关弹窗、如实报错、撤占位、不本地兜底跑批（catch 里没有任何模型调用）
  const catchBody = extractBlock(handoffBody, '} catch (err) {', 'onClose();');
  assert.match(catchBody, /message\.error\(errMsg\(err\) \|\| formatAiError\(err, copy\)\)/);
  assert.match(catchBody, /api\.deletePageRun\('split_job', runKey\)/);
  assert.match(catchBody, /return;/);
  assert.doesNotMatch(catchBody, /aiComplete|prepareDocReview|prepareDocDiff/);
  // 成功收尾：关弹窗 + 「已转交对话执行」toast（antd message 承接）
  assert.match(handoffBody, /onClose\(\);\s*message\.success\(copy\.splitHandoffToast\)/);
});

test('the handoff contract is wired: allowlist, bridge method and dialog entry exist; local batching is gone', () => {
  const splitDialog = fs.readFileSync(splitDialogFile, 'utf8');
  const pageApi = fs.readFileSync(pageApiFile, 'utf8');
  const bridge = fs.readFileSync(bridgeFile, 'utf8');
  const yaml = fs.readFileSync(path.join(pluginRoot, 'wharttest.plugin.yaml'), 'utf8');
  const allUi = readAllUiSources();

  // yaml：client.apiAllowlist 显式声明 host.openChat（fail-closed 白名单）
  assert.match(yaml, /- host\.openChat/);
  // bridge：封装 host.openChat / openChatSession 并导出；页面经 src/api.ts 调桥，占位增删走 page-run 接口
  assert.match(bridge, /rpc\('host\.openChat', payload/);
  assert.match(bridge, /\bopenChat,\n/);
  assert.match(fs.readFileSync(path.join(uiSrcDir, 'api.ts'), 'utf8'), /getBridge\(\)\.openChat\(payload\)/);
  assert.match(pageApi, /deletePageRun/);
  // 转交调用存在；本地跑批整链移除（页面不再发起拆解的网络调用）
  assert.doesNotMatch(allUi, /ai\/prepare-split/);
  assert.doesNotMatch(allUi, /modules\/apply-ai-split/);
  // recordToChat: false 已无合法使用（WHTEST-1524：评审 / 对照 / 去重全部转交对话执行，
  // 拆解转交在前；页面侧不再有任何 host.ai.complete 直调）。
  for (const gone of ['runSplitBatch', 'buildSplitBatchPlan', 'splitApplyModules', 'runningSplits', 'splitErrors', 'splitApplyPending', 'splitSavedCache', 'renderSplitBatchProgressHtml', 'splitBatchProgress', 'splitRunningBtn', 'splitRunningHeader', 'splitModeSwitch']) {
    assert.ok(!new RegExp(gone).test(allUi), `React UI 源码仍引用 ${gone}`);
  }
  // 入口与弹窗结构：保留三个范围下拉（文档 / 修订版本 / 模块）与转交按钮；确认写入 / 模式切换移除
  assert.match(splitDialog, /aria-label=\{copy\.colDoc\}/);
  assert.match(splitDialog, /aria-label=\{copy\.docVerCol\}/);
  assert.match(splitDialog, /aria-label=\{copy\.colModules\}/);
  assert.match(splitDialog, /\{copy\.splitHandoffBtn\}/);
  assert.doesNotMatch(splitDialog, /btnConfirmAiSplit|splitModeSwitch|data-split-mode/);
  // 事件接线：转交按钮触发 handoff()
  assert.match(splitDialog, /onClick=\{\(\) => void handoff\(\)\}/);
  // 跨页并发防护（WHTEST-1385）：先查 split_job 占位，同范围存活占位给可读提示
  assert.match(splitDialog, /api\.pageRuns\(\{ kind: 'split_job' \}\)/);
  assert.match(splitDialog, /splitHandoffBusy/);
  // 占位原子抢占（WHTEST-1402）：acquire 收口查询与写入之间的竞态，busy 即对方抢先占位
  assert.match(splitDialog, /acquire: true/);
  assert.match(splitDialog, /busy === true/);
  // 「全部已拆分模块」档位保留：空模块选择不传 moduleIds，工具按整份文档自动切批
  assert.match(splitDialog, /copy\.splitAllModules/);
  // i18n：转交新键 zh/en 成对；本地跑批与旧确认文案成对删除
  const { zh, en } = loadI18n();
  for (const key of ['splitHandoffBtn', 'splitHandoffTitle', 'splitHandoffHint', 'splitHandoffToast', 'splitHandoffScopeAll', 'splitHandoffPrompt']) {
    assert.ok(key in zh && key in en, `zh/en 缺少 ${key}`);
  }
  for (const key of ['runAiSplit', 'rerunAiSplit', 'splitRunningBtn', 'splitRunningHeader', 'splitRunningTitle', 'splitRunningHint', 'splitBatchRunningHint', 'splitBatchProgress', 'splitBatchStep', 'splitBatchFailed', 'splitModeIncremental', 'splitModeFull', 'ariaSplitMode', 'noSplitYet', 'modulesCreatedOk', 'splitAppliedSummary', 'chatTitleSplit', 'chatUserMsgSplit', 'chatTitleSplitImpact', 'chatUserMsgSplitImpact', 'chatUserMsgSplitImpactModule']) {
    assert.ok(!(key in zh) && !(key in en), `zh/en 的 ${key} 应成对删除`);
  }
  assert.equal(zh.splitHandoffBtn, '转交对话执行');
  assert.equal(en.splitHandoffBtn, 'Hand off to chat');
});
