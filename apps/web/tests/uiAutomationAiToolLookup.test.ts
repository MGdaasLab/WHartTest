/**
 * t-934：AI 生成用例改为「工具查询元素库」，替代全量注入。
 * 插件前端（executeGeneration elementLookup:'tools'、aiComplete 开 enablePluginReadTools:true +
 * maxIters:10、桥透传）的行为语义由 frontend 的 vitest 覆盖
 * （frontend/src/pages/ui-automation/cases/aiGenerate.test.tsx）。
 * 这里保留宿主契约：PluginIframe.tsx 的 host.ai.complete 处理器透传两个入参，maxIters 宿主侧夹 1-12。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const hostDir = path.join(repoRoot, 'apps', 'web', 'src', 'host');

const pluginIframeTsx: string = fs.readFileSync(path.join(hostDir, 'PluginIframe.tsx'), 'utf8');

function excerpt(from: number, marker: string, src: string): string {
  const at = src.indexOf(marker);
  assert.notEqual(at, -1, '找不到：' + marker);
  return src.slice(at, at + from);
}

/* ==================== 宿主（PluginIframe.tsx host.ai.complete） ==================== */

test('PluginIframe host.ai.complete 透传 enablePluginReadTools 并夹取 maxIters（1-12）', () => {
  const payload = excerpt(1400, 'const aiPayload = {', pluginIframeTsx);
  assert.match(payload, /enablePluginReadTools:/);
  assert.match(payload, /maxIters:/);
  // 宿主只做透传与夹取：数值入参夹到 [1, 12]，缺省交给服务端按 6/2 口径回落
  assert.match(payload, /Math\.min\(12, Math\.max\(1, Math\.round\(params\.maxIters\)\)\)/);
});