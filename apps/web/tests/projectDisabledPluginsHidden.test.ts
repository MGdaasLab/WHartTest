import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const panes = fs.readFileSync(
  path.resolve(__dirname, '../src/pages/projects/ProjectsPage.drawer.panes.tsx'),
  'utf8',
);

// WHTEST-1477：平台层已停用的插件不得出现在项目管理的插件权限配置里（项目层策略配置
// 复用同一 PluginsTabPane，一并覆盖）。停用插件在服务端本就 404 不可调用，配置界面
// 继续展示只会让人误以为「勾选授权了就能用」。
test('WHTEST-1477 plugin pane source filters out platform-disabled plugins', () => {
  assert.match(
    panes,
    /const plugins = useMemo\(\s*\(\) => \(options\?\.plugins \?\? \[\]\)\.filter\(\(plugin\) => plugin\.enabled\),/,
    'PluginsTabPane 的插件清单必须过滤 enabled=false 的平台停用插件',
  );
  assert.match(panes, /WHTEST-1477/, '过滤处必须留缺陷号注释说明口径');
});
