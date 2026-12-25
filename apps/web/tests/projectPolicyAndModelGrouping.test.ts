/**
 * 项目管理抽屉策略与模型分组纯逻辑回归：
 * - WHTEST-1361: 项目插件授权去掉「继承平台插件」口径——normalize 后插件策略一律按显式授权（custom）呈现；
 * - WHTEST-1322: 指定模型列表按服务商身份分组（providerId 优先），同 providerKey 的不同服务商不再并成一组。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  defaultProjectPolicy,
  normalizeProjectPolicy,
} from '../src/pages/projects/ProjectsPage.types.ts';
import { groupModelsByProviderIdentity } from '../src/pages/settings/panes/models/ProviderPool.ts';

test('新项目插件策略默认按显式授权（WHTEST-1361）', () => {
  const policy = defaultProjectPolicy();
  assert.equal(policy.plugins.mode, 'custom');
  assert.deepEqual(policy.plugins.pluginRules, {});
});

test('存量「继承平台插件」(all) 策略读入即按显式授权呈现（WHTEST-1361）', () => {
  const policy = normalizeProjectPolicy({
    plugins: { mode: 'all', pluginRules: { 'demo-plugin': { enabled: true, access: 'readonly' } } },
  });
  assert.equal(policy.plugins.mode, 'custom');
  // WHTEST-1470: 读写档位已下线——存量 readonly 规则读入即按 full 呈现（保存随整份回写落库）。
  assert.equal(policy.plugins.pluginRules['demo-plugin']?.access, 'full');
});

test('MCP / Skills / Models 的 all|custom 模式不受插件口径调整影响（回归守护）', () => {
  const policy = normalizeProjectPolicy({ mcp: { mode: 'all' }, skills: { mode: 'all' }, models: { mode: 'all' } });
  assert.equal(policy.mcp.mode, 'all');
  assert.equal(policy.skills.mode, 'all');
  assert.equal(policy.models.mode, 'all');
});

test('指定模型列表按服务商身份分组（WHTEST-1322）', () => {
  const groups = groupModelsByProviderIdentity(
    [
      { id: 'm1', provider: 'custom', providerId: 'pv1', providerName: '内部网关', enabled: true, isDefault: false },
      { id: 'm2', provider: 'custom', providerId: 'pv2', providerName: '本地 vLLM', enabled: true, isDefault: false },
      { id: 'm3', provider: 'deepseek', providerId: 'pv3', providerName: 'DeepSeek 官方', enabled: true, isDefault: true },
    ],
    '未归属',
  );
  assert.equal(groups.length, 3);
  assert.deepEqual(
    groups.map((group) => group.providerName),
    ['内部网关', '本地 vLLM', 'DeepSeek 官方'],
  );
});

test('旧记录缺 providerId 时按 providerName / provider 键聚合，不裂成多组', () => {
  const groups = groupModelsByProviderIdentity(
    [
      { id: 'm1', provider: 'deepseek', providerName: null, enabled: true, isDefault: false },
      { id: 'm2', provider: 'deepseek', providerName: null, enabled: true, isDefault: false },
      { id: 'm3', provider: '', providerName: null, enabled: true, isDefault: false },
    ],
    '未归属',
  );
  assert.equal(groups.length, 2);
  assert.equal(groups[0]?.models.length, 2);
  assert.equal(groups[1]?.models.length, 1);
  assert.equal(groups[1]?.providerName, '未归属');
});
