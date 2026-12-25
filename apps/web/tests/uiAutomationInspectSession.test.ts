/**
 * 页面元素库「一键抓取」升级为交互式会话（用户裁决）的行为语义（主按钮打开浏览器、
 * 抓当前页走 inspect-scrape、关闭浏览器走 inspect-close、倒计时按 expiresIn 刷新）
 * 已由 frontend 的 vitest 覆盖（frontend/src/pages/ui-automation/pages/InspectDialog.test.tsx）。
 * 这里只保留契约守卫：worker.py 三个新动作 pages/inspect-open|scrape|close 存在、旧
 * pages/inspect-url 不动，清单按 project.write 声明。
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
const manifestYaml: string = fs.readFileSync(path.join(pluginDir, 'wharttest.plugin.yaml'), 'utf8');

/* ==================== 契约：worker 动作与清单声明 ==================== */

test('worker 注册三个新动作且旧动作保留，清单按 project.write 声明', () => {
  for (const action of ['pages/inspect-open', 'pages/inspect-scrape', 'pages/inspect-close', 'pages/inspect-url']) {
    assert.ok(workerPy.includes('@_action("' + action + '")'), 'worker.py 缺少动作 ' + action);
  }
  for (const action of ['pages/inspect-open', 'pages/inspect-scrape', 'pages/inspect-close']) {
    const yamlLine = new RegExp('^\\s*' + action.replace('/', '\\/') + ': project\\.write$', 'm');
    assert.match(manifestYaml, yamlLine, '清单缺少 ' + action);
  }
});