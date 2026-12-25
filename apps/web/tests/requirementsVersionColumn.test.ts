import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

// 需求管理插件 · 需求列表「项目版本」列恒显（t-1019）。
// 顶栏版本切换器选了具体版本时，「项目版本」列不再隐藏——每行照常显示其项目版本，
// 与「全部版本」口径一致。
// 契约（React 版源码标记；legacy renderers.js / app.js / markup.html 已随 DOM 控制器删除）：
// RequirementsWorkbench 的列定义只把「关联用例」当可隐藏列（visibleColumns 只按
// linked.visible 过滤 key === 'cases'，不按版本范围藏「项目版本」），列头与行单元格由
// 同一个 antd columns 定义渲染；styles/requirements.css 删掉了 req-table--hide-ver 整列
// 隐藏规则（「关联用例」的隐藏机制保持不动）。

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const srcDir = path.join(repoRoot, 'bundled-plugins/requirements/frontend/src');
const workbench = fs.readFileSync(
  path.join(srcDir, 'pages/requirements/components/RequirementsWorkbench.tsx'),
  'utf8',
);
const css = fs.readFileSync(path.join(srcDir, 'styles/requirements.css'), 'utf8');

test('「项目版本」列恒显：visibleColumns 只把「关联用例」当可隐藏列', () => {
  assert.match(
    workbench,
    /const visibleColumns = linked\.visible\s*\?\s*columns\s*:\s*columns\.filter\(\(c\) => c\.key !== ["']cases["']\);/,
    '可隐藏列只有「关联用例」，不随版本范围扩大',
  );
  // 「项目版本」列定义无条件存在：antd Table 的表头与每行单元格都由它渲染
  assert.ok(workbench.includes('title: copy.colVersion,'), '「项目版本」列头定义保留');
  assert.match(workbench, /key: ["']ver["'],/, '「项目版本」列 key 保留');
  assert.match(workbench, /String\(r\.projectVersionName \|\| ["']["']\)/, '每行照常渲染项目版本名');
  // 按版本范围切整列隐藏的机制整体下线
  assert.doesNotMatch(workbench, /req-table--hide-ver/, 'workbench 不再按版本范围切隐藏类');
  assert.doesNotMatch(css, /req-table--hide-ver/, 'styles/requirements.css 删除了「项目版本」整列隐藏规则');
});

test('「关联用例」的按需隐藏机制保持不动', () => {
  assert.match(
    css,
    /\.req-table--hide-cases\s+\.col-cases\s*\{\s*display:\s*none;\s*\}/,
    '「关联用例」整列隐藏规则保留',
  );
  assert.match(workbench, /title: copy\.colCases,/, '「关联用例」列定义保留');
  assert.match(workbench, /const linked = useLinkedCases\(/, '「关联用例」列仍由跨插件取数结果驱动');
});