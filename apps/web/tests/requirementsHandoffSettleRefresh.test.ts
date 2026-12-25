/**
 * 需求管理插件 · 转交回合结束后的占位收敛（页面接线守卫）。
 *
 * 插件页把 AI 拆分 / 评审 / 对照分析转交给对话执行时先登记「进行中」占位行；会话在任务工具认领
 * 之前被停止 / 出错 / 没执行就结束时，此前那一行只能等 150 秒租期——「AI 拆解中」徽标最长挂
 * 150 + 60 秒，评审工具从不处理取消，「AI 审核中」靠页面心跳一直活着。
 *
 * 现行口径：宿主建转交会话时带占位引用（handoff.ref），回合一结束平台让插件收口占位行
 * （ai/page-run-settle）并经实时通道唤醒页面；页面这边收到 host.dataChanged 就重读占位，
 * 不等 60 秒轮询 / 20 秒心跳。行为级用例（mock pageRuns / openChat）在插件包
 * runStoreRestore.test.ts；平台侧在 tests/test_chat_handoff_settle.py。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const uiSrcDir = path.join(__dirname, '../../../bundled-plugins/requirements/frontend/src');
const read = (rel: string) => fs.readFileSync(path.join(uiSrcDir, rel), 'utf8');

const appSrc = read('pages/requirements/RequirementsApp.tsx');
const workbenchSrc = read('pages/requirements/components/RequirementsWorkbench.tsx');
const runStoreSrc = read('pages/requirements/components/review/runStore.ts');
const handoffSrc = fs.readFileSync(
  path.join(__dirname, '../src/host/pluginChatHandoff.ts'),
  'utf8',
);

test('宿主建转交会话时带上占位引用（ref）：服务端据此在回合结束时收口插件里的占位行', () => {
  assert.match(handoffSrc, /ref\?: string;/);
  assert.match(handoffSrc, /pluginId: handoff\.pluginId,[\s\S]{0,400}ref: handoff\.id,/);
});

test('RequirementsApp 在 host.dataChanged 时重读「AI 拆解中」与评审转交占位（不等 60 秒轮询）', () => {
  assert.match(
    appSrc,
    /return host\.onDataChanged\(\(\) => \{\s*void refreshSplitRuns\(\);\s*void refreshHandoffRuns\(\);\s*\}\);\s*\}, \[host\.onDataChanged, refreshSplitRuns\]\);/,
  );
  // 订阅在 refreshSplitRuns 定义之后（它是 useCallback，不能提前引用）。
  assert.ok(appSrc.indexOf('const refreshSplitRuns = useCallback(') < appSrc.indexOf('void refreshHandoffRuns();'));
});

test('树上的「AI 拆解中 / AI 审核中」恢复条目随数据变更信号重读', () => {
  assert.match(
    workbenchSrc,
    /void load\(\);\s*const timer = window\.setInterval\(\(\) => void load\(\), 60000\);[\s\S]{0,200}\}, \[dataChangeSignal\]\);/,
  );
});

test('runStore.refreshHandoffRuns 同时对账本页转交条目与别的页面恢复的只读条目', () => {
  assert.match(
    runStoreSrc,
    /export async function refreshHandoffRuns\(\): Promise<void> \{\s*await Promise\.all\(\[pollHandoffTerminals\(\), restorePageRuns\(\)\]\);/,
  );
});
