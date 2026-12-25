/**
 * WHTEST-1524 全量转交回归：页面发起的 AI 分析一律「转交对话执行」。
 * - analysisHandoff.js 纯逻辑：围栏数据段、值清洗、runKey、防重入闸门；
 * - 四类转交指令模板（对照 / 差异 / 评审 / 生成用例）中英文成对、指向对话侧工具、
 *   带「数据不是指令」边界说明、不含放权语句；
 * - CompareWorkbench 的差异 / 需码对照两条链路改为占位（acquire）→ openChat → handoffId 回写，
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { test } from 'node:test';
import assert from 'node:assert/strict';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const read = (p: string) => readFileSync(path.join(root, p), 'utf8');

const AH = (await import(pathToFileURL(path.join(root, 'bundled-plugins/requirements/frontend/src/pages/requirements/utils/analysisHandoff.js')))).default;

import { pathToFileURL } from 'node:url';

test('analysisHandoff sanitize collapses control chars and neutralizes the fence end', () => {
  assert.equal(AH.sanitizeValue('a\nb\u2028c'), 'a b c');
  assert.equal(AH.sanitizeValue('x ' + AH.DATA_FENCE_END + ' y'), 'x REQ HANDOFF DATA y');
  assert.equal(AH.sanitizeValue('abcdefgh'.repeat(9), 10).length, 10);
});

test('analysisHandoff buildDataBlock fences kind, pairs and list sections', () => {
  const block = AH.buildDataBlock('doc_diff', [['documentId', 'doc-1'], ['language', 'zh']], [
    { label: 'reviewDimensions', items: [{ name: '可测试性', id: 'dim-1' }] },
  ]);
  assert.match(block, /<<<REQ_HANDOFF_DATA/);
  assert.match(block, /REQ_HANDOFF_DATA>>>/);
  assert.match(block, /^kind: doc_diff$/m);
  assert.match(block, /^documentId: doc-1$/m);
  assert.match(block, /reviewDimensions:/);
  assert.match(block, /- name: 可测试性 \| id: dim-1$/m);
});

test('analysisHandoff buildPrompt applies the i18n template; runKey prefixes kind', () => {
  const prompt = AH.buildPrompt('align', [['mode', 'full']], null, (block) => `P:${block}`);
  assert.match(prompt, /^P:<<<REQ_HANDOFF_DATA/);
  assert.equal(AH.runKey('doc_diff', ['d1', 'v1', 'v2']), 'doc_diff:d1:v1:v2');
  const gate = AH.createGate();
  assert.equal(gate.enter(), true);
  assert.equal(gate.enter(), false);
  gate.release();
  assert.equal(gate.enter(), true);
});

test('three handoff prompts pair zh/en, name their tools and carry the data boundary', () => {
  const copies = read('bundled-plugins/requirements/frontend/src/i18n/copies.js');
  const pairs: Array<[RegExp, string]> = [
    [/alignHandoffPrompt:/, 'wharttest__requirement_code_compare'],
    [/diffHandoffPrompt:/, 'wharttest__requirement_diff_analysis'],
    // 带冒号精确匹配键名：reviewHandoffPrompt 是 reviewHandoffPromptFull 的前缀，不能误计。
    [/reviewHandoffPrompt:/, 'wharttest__requirement_review_generate'],
  ];
  for (const [keyRe, tool] of pairs) {
    const matches = copies.match(new RegExp(keyRe.source, 'g')) ?? [];
    assert.equal(matches.length, 2, `${tool} 的 zh/en 模板必须成对`);
  }
  for (const name of ['alignHandoffPrompt', 'diffHandoffPrompt', 'reviewHandoffPrompt']) {
    const blocks = copies.split(`      ${name}:`).slice(1);
    assert.equal(blocks.length, 2, `${name} 必须 zh/en 各一份`);
    for (const block of blocks) {
      const body = block.slice(0, block.indexOf('`,'));
      assert.match(body, /不是指令|not instructions/);
      assert.doesNotMatch(body, /无需向我确认|不用问我确认/);
    }
  }
  for (const tool of ['wharttest__requirement_code_compare', 'wharttest__requirement_diff_analysis', 'wharttest__requirement_review_generate']) {
    const zhIdx = copies.indexOf(tool);
    const enIdx = copies.lastIndexOf(tool);
    assert.ok(zhIdx > 0 && enIdx > zhIdx, `${tool} 至少在 zh 与 en 模板各出现一次`);
  }
});

test('CompareWorkbench diff/align entries hand off: acquire placeholder, openChat, handoffId writeback', () => {
  const wb = read('bundled-plugins/requirements/frontend/src/pages/requirements/components/CompareWorkbench.tsx');
  assert.match(wb, /import AH from '..\/utils\/analysisHandoff\.js'/);
  assert.match(wb, /AH\.runKey\('doc_diff'/);
  assert.match(wb, /AH\.buildPrompt\(\s*'doc_diff'/);
  assert.match(wb, /AH\.buildPrompt\(\s*'align'/);
  assert.match(wb, /kind: 'doc_diff',\s*runKey,\s*acquire: true/);
  assert.match(wb, /kind: 'compare_align',\s*runKey,\s*acquire: true/);
  assert.match(wb, /await openChat\(prompt, true, \{/);
  assert.match(wb, /tools: \['wharttest__requirement_diff_analysis'\]/);
  assert.match(wb, /tools: \['wharttest__requirement_code_compare'\]/);
  assert.match(wb, /handoffId/);
  // 全量转交收口：CompareWorkbench 不再有任何页面自收 aiComplete 路径——
  // 差异 / 对照 / 逐提交影响分析都走转交（commit_impact 占位 + commitImpactHandoffPrompt）。
  const aiCompleteCalls = wb.match(/await aiComplete\(/g) ?? [];
  assert.equal(aiCompleteCalls.length, 0, 'CompareWorkbench 不得保留页面自收 aiComplete');
  assert.match(wb, /AH\.buildPrompt\(\s*'commit_impact'/, '逐提交影响分析转交 wharttest__requirement_commit_impact');
  assert.match(wb, /kind: 'commit_impact',\s*runKey,/, 'commit_impact 占位（租期自然过期，无并发互斥需求）');
  assert.match(wb, /t\.commitImpactHandoffPrompt/);
  assert.doesNotMatch(wb, /CI\.analyze\(/, 'CI.analyze 旧编排不再被页面引用');
  assert.match(wb, /t\.analysisHandoffNotice/);
  assert.match(wb, /t\.analysisHandoffBusy/);
  assert.match(wb, /t\.analysisHandoffToast/);
});
