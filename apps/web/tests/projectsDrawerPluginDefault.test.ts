/**
 * 项目管理抽屉（新建 / 编辑共用）的插件启用默认值：
 * - 新建（create）模式：平台资源目录就绪后，把清单里平台已启用的插件全部补成「勾选启用」
 *   （用户口径：创建项目时默认全部勾选）；只补草稿还没有的条目，用户手动勾 / 取消的不被覆盖；
 *   清单为空或无可补条目时不动草稿、也不记脏。
 * - 编辑（edit）模式：仍按项目已保存策略回显（cloneProjectPolicy(project.policy)），
 *   不受该默认值影响。
 * 增量条目构造收口在零依赖的 missingEnabledPluginRules（ProjectsPage.types.ts）；
 * 同时用读源码断言锁住弹框接线与提交口径（仍由 policyDirtyRef 决定是否随创建载荷带 policy）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  defaultProjectPolicy,
  missingEnabledPluginRules,
} from '../src/pages/projects/ProjectsPage.types.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (...parts: string[]) => fs.readFileSync(path.join(webSrc, ...parts), 'utf8');

test('新建项目默认全选：missingEnabledPluginRules 把候选插件全部补成启用', () => {
  const additions = missingEnabledPluginRules(defaultProjectPolicy(), ['plugin-a', 'plugin-b']);
  assert.deepEqual(additions, {
    'plugin-a': { enabled: true, access: 'full' },
    'plugin-b': { enabled: true, access: 'full' },
  });
});

test('新建项目默认全选：草稿里已有的条目（含手动取消）不覆盖，清单为空返回 null', () => {
  const touched = defaultProjectPolicy();
  touched.plugins.pluginRules['plugin-a'] = { enabled: false, access: 'full' };
  assert.deepEqual(missingEnabledPluginRules(touched, ['plugin-a', 'plugin-b']), {
    'plugin-b': { enabled: true, access: 'full' },
  });
  assert.equal(missingEnabledPluginRules(defaultProjectPolicy(), []), null);
  assert.equal(missingEnabledPluginRules(touched, ['plugin-a']), null);
});

test('弹框接线：仅 create 模式补默认全选并记脏，edit 模式仍按已保存策略回显', () => {
  const drawer = read('pages/projects/ProjectsPage.drawer.tsx');
  // 初始化路径不变：编辑回显已保存策略，新建走默认策略。
  assert.match(
    drawer,
    /mode === 'edit' && project \? cloneProjectPolicy\(project\.policy\) : defaultProjectPolicy\(\)/,
  );
  // 默认全选只挂在 create 模式（且有策略管理权限、目录就绪）上。
  assert.match(drawer, /mode !== 'create' \|\| !options \|\| !canManagePolicy/);
  assert.match(drawer, /missingEnabledPluginRules\(policy, candidateIds\)/);
  // 候选只取清单里平台已启用的插件（与面板展示同一口径，WHTEST-1477）。
  assert.match(drawer, /\.filter\(\(plugin\) => plugin\.enabled\)/);
  // 记脏走 changePolicy（handlePolicyChange），创建载荷仍由 policyDirtyRef 决定是否带 policy（口径不变）。
  assert.match(drawer, /handlePolicyChange\(\{[\s\S]*?pluginRules: \{ \.\.\.policy\.plugins\.pluginRules, \.\.\.additions \}/);
  assert.match(drawer, /canManagePolicy && policyDirtyRef\.current \? \{ policy \} : \{\}/);
});
