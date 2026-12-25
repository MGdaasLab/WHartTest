/**
 * UI 自动化插件「AI 生成 UI 自动化用例」直接落库守卫（用户拍板：解析成功后直接建用例进列表）。
 * 原先是「弹窗草稿 → 勾选 → 保存勾选草稿」两步（草稿落库 / 恢复 / 放弃 / 重新生成确认一整套），
 * 现已整体下线：前端 executeGeneration 解析成功即以全部条目调 cases/apply-ai（行为语义由
 * frontend 的 vitest 覆盖：frontend/src/pages/ui-automation/cases/aiGenerate.test.tsx）。
 * 这里只保留服务端契约守卫：草稿服务端链路（ai/drafts / ai/draft-save / ai/draft-delete）已移除，
 * 数据表 ai_case_gen_drafts 保留（历史数据不动、不迁移不 drop）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const pluginDir = path.join(repoRoot, 'bundled-plugins', 'ui-automation');

const workerPy: string = fs.readFileSync(path.join(pluginDir, 'worker.py'), 'utf8');
const storePy: string = fs.readFileSync(path.join(pluginDir, 'store.py'), 'utf8');

test('服务端草稿链路下线：worker 不再有 ai/draft-* 动作，store 读写方法移除但数据表保留', () => {
  for (const gone of ['ai/drafts', 'ai/draft-save', 'ai/draft-delete', '_ai_draft_input']) {
    assert.ok(!workerPy.includes(gone), 'worker.py 不应再出现：' + gone);
  }
  for (const gone of ['save_ai_draft', 'list_ai_drafts', 'delete_ai_draft', 'ai_draft_gen_key', 'AI_DRAFT_LEASE_SECONDS']) {
    assert.ok(!storePy.includes(gone), 'store.py 不应再出现：' + gone);
  }
  // apply-ai 仍是真正的入库动作：origin 口径 + 单次 20 条上限保留
  const apply = workerPy.indexOf('cases/apply-ai');
  assert.notEqual(apply, -1);
  const applyBody = workerPy.slice(apply, apply + 1400);
  assert.match(applyBody, /origin = _text\(payload\.get\("origin"\)\) or "ai"/);
  assert.match(applyBody, /raw_items\[:20\]/);
  assert.match(applyBody, /"duplicate"/, '重名跳过要回传给页面 toast');
  // 数据表不动（历史数据保留、不迁移不 drop）
  assert.match(storePy, /CREATE TABLE IF NOT EXISTS ai_case_gen_drafts \(/);
  assert.match(storePy, /CREATE INDEX IF NOT EXISTS idx_ua_ai_drafts_owner/);
  assert.match(storePy, /历史数据不动、不迁移不 drop/, '表保留口径要写在注释里');
});