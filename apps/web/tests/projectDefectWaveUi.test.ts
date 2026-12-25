/**
 * 项目管理 / 模型配置缺陷批次（WHTEST-1470 / 1321 / 1324）的前端纯逻辑回归：
 - 1470: 插件权限收口为「勾选启用/禁用」，策略归一化把存量 readonly 档位收敛为 full；
 - 1321: 项目默认对话模型的两级选择数据（先供应商后模型）构建与取值回写；
 - 1324: 模型池默认模型排组内第一；进入模型配置页不再自动展开首个供应商。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { normalizeProjectPolicy } from '../src/pages/projects/ProjectsPage.types.ts';
import {
  buildDefaultModelCascaderOptions,
  defaultModelCascaderValue,
  defaultModelIdFromCascaderValue,
  FOLLOW_GLOBAL_MODEL_KEY,
} from '../src/pages/projects/ProjectsPage.defaultModelOptions.ts';
import { sortModelsDefaultFirst } from '../src/pages/settings/panes/models/ProviderPool.ts';

const here = path.dirname(fileURLToPath(import.meta.url));

test('WHTEST-1470: 存量 readonly 插件档位读入即收敛为 full，勾选口径只剩启用/禁用', () => {
  const policy = normalizeProjectPolicy({
    plugins: {
      pluginRules: {
        'com.acme.on': { enabled: true, access: 'readonly' },
        'com.acme.off': { enabled: false, access: 'full' },
      },
    },
  });
  assert.equal(policy.plugins.pluginRules['com.acme.on']?.enabled, true);
  assert.equal(policy.plugins.pluginRules['com.acme.on']?.access, 'full');
  assert.equal(policy.plugins.pluginRules['com.acme.off']?.enabled, false);
  assert.equal(policy.plugins.pluginRules['com.acme.off']?.access, 'full');
});

test('WHTEST-1470: 插件面板不再渲染读写档位选择器（界面只保留勾选）', () => {
  const panes = fs.readFileSync(
    path.join(here, '../src/pages/projects/ProjectsPage.drawer.panes.tsx'),
    'utf8',
  );
  assert.doesNotMatch(panes, /pCopy\.accessFull/);
  assert.doesNotMatch(panes, /pCopy\.accessReadonly/);
  assert.match(panes, /setPluginRule\(plugin\.id, event\.target\.checked\)/);
});

const projectModels = [
  { id: 'pm-1', name: '项目模型 A', modelId: 'proj-a', provider: '项目网关', enabled: true },
];
const platformModels = [
  { id: 'pt-1', name: 'GLM', modelId: 'glm-5', provider: 'custom', providerId: 'pv-zw', providerName: 'zw新增', enabled: true },
  { id: 'pt-2', name: 'Qwen', modelId: 'qwen-max', provider: 'qwen', providerId: 'pv-q', providerName: 'Qwen', enabled: true },
  { id: 'pt-3', name: 'Embedding', modelId: 'embed-1', provider: 'custom', providerId: 'pv-zw', providerName: 'zw新增', enabled: true, modelType: 'embedding' },
];

test('WHTEST-1321: 默认对话模型按「跟随平台默认 → 项目私有 → 各供应商」两级组织', () => {
  const options = buildDefaultModelCascaderOptions({
    followGlobalLabel: '跟随平台默认',
    projectGroupLabel: '项目私有模型',
    unassignedLabel: '未归属服务商',
    projectModels,
    platformModels,
  });
  assert.equal(options[0]?.value, FOLLOW_GLOBAL_MODEL_KEY);
  assert.equal(options[0]?.label, '跟随平台默认');
  const projectGroup = options.find((node) => node.label === '项目私有模型');
  assert.ok(projectGroup);
  assert.deepEqual(projectGroup.children?.map((child) => child.value), ['pm-1']);
  const zwGroup = options.find((node) => node.label === 'zw新增');
  assert.ok(zwGroup);
  // 同一服务商（providerId 相同）下的模型归进同一组；向量模型不进默认对话模型候选。
  assert.deepEqual(zwGroup.children?.map((child) => child.value), ['pt-1']);
  const qwenGroup = options.find((node) => node.label === 'Qwen');
  assert.ok(qwenGroup?.children?.some((child) => child.value === 'pt-2'));
});

test('WHTEST-1321: 级联取值与回写一一对应（跟随平台默认 ↔ 空串）', () => {
  const options = buildDefaultModelCascaderOptions({
    followGlobalLabel: '跟随平台默认',
    projectGroupLabel: '项目私有模型',
    unassignedLabel: '未归属服务商',
    projectModels,
    platformModels,
  });
  assert.deepEqual(defaultModelCascaderValue(options, ''), [FOLLOW_GLOBAL_MODEL_KEY]);
  assert.deepEqual(defaultModelCascaderValue(options, 'pt-1'), ['pv-zw', 'pt-1']);
  assert.equal(defaultModelIdFromCascaderValue([FOLLOW_GLOBAL_MODEL_KEY]), '');
  assert.equal(defaultModelIdFromCascaderValue(['pv-zw', 'pt-1']), 'pt-1');
});

test('WHTEST-1321: 失效的默认模型作为禁用叶子挂回原供应商分组', () => {
  const options = buildDefaultModelCascaderOptions({
    followGlobalLabel: '跟随平台默认',
    projectGroupLabel: '项目私有模型',
    unassignedLabel: '未归属服务商',
    platformModels,
    staleDisabledModel: {
      id: 'pt-9',
      name: '旧默认',
      modelId: 'old-default',
      provider: 'custom',
      providerId: 'pv-zw',
      providerName: 'zw新增',
    },
    disabledSuffix: '已停用',
  });
  const zwGroup = options.find((node) => node.label === 'zw新增');
  const stale = zwGroup?.children?.find((child) => child.value === 'pt-9');
  assert.ok(stale);
  assert.equal(stale.disabled, true);
  assert.match(String(stale.label), /已停用/);
});

test('WHTEST-1324: 组内默认模型排第一（稳定排序）', () => {
  const sorted = sortModelsDefaultFirst([
    { id: 'a', isDefault: false },
    { id: 'b', isDefault: true },
    { id: 'c', isDefault: false },
  ]);
  assert.deepEqual(sorted.map((item) => item.id), ['b', 'a', 'c']);
});

test('WHTEST-1324: 进入模型配置页不再自动展开首个供应商', () => {
  const pane = fs.readFileSync(
    path.join(here, '../src/pages/settings/panes/models/ModelConfigPane.tsx'),
    'utf8',
  );
  assert.doesNotMatch(pane, /setExpandedProviders\(new Set\(\[providers\[0\]\.id\]\]\)\)/);
  assert.match(pane, /sortModelsDefaultFirst\(group\.models\)/);
});