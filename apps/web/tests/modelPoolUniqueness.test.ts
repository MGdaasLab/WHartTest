import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { PROVIDER_COPY, providerErrorText } from '../src/pages/settings/panes/models/ProviderCopy.ts';
import {
  batchAddNotice,
  routingModelLabel,
  routingModelOf,
  routingModelValue,
  routingSelectionValue,
} from '../src/pages/settings/panes/models/ProviderPool.ts';
import { groupByDefaults } from '../src/pages/settings/panes/models/ProviderCatalogDefaults.ts';
import type { AiModelRecord } from '../src/pages/settings/panes/models/ModelConfigApi.ts';

/**
 * WHTEST-1242：新建服务商时允许添加列表里已存在的模型。
 *
 * 根因在后端：模型池把「模型名称」当成全局唯一的身份，批量添加又直接拿上游模型 ID 当名称，于是同一个模型 ID
 * 挂到第二个服务商下时被当成重名、整批跳过。后端已改成按「服务商 × 模型 ID」判重；前端这边守住四件事：
 * 1. 勾选的模型原样全部提交，不在前端按「别的服务商下已有」去重；
 * 2. 同名模型并存后，模块路由的取值 / 回显不再依赖「模型名唯一」；
 * 3. 被跳过的条目（同一服务商下已有的模型 ID）逐条说明是哪几个、为什么，不静默吞掉；
 * 4. 路由值 → 模型记录只认一处规则（记录 ID 精确命中优先，解析不到再退回名称），模块路由面板与
 *    快捷对话设置页共用，重名时不会显示成记录 ID。
 */

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

function readWeb(relativePath: string): string {
  return readFileSync(path.join(ROOT, relativePath), 'utf8');
}

function readModels(file: string): string {
  return readWeb(path.join('src/pages/settings/panes/models', file));
}

/** 源码守卫：source 必须原样包含 expected 里的每一段。 */
function assertWires(source: string, expected: string[]): void {
  expected.forEach((fragment) => {
    assert.ok(source.includes(fragment), '缺少接线片段：' + fragment);
  });
}

function model(id: string, name: string, overrides: Partial<AiModelRecord> = {}): AiModelRecord {
  return {
    id,
    name,
    modelId: name,
    provider: '',
    modelType: 'chat',
    baseUrl: '',
    contextWindow: '128K',
    enabled: true,
    isDefault: false,
    reasoningLevels: [],
    defaultReasoningLevel: null,
    hasApiKey: false,
    apiKeyMasked: '',
    ...overrides,
  };
}

/** 单子里的模型池：服务商 zw 下已有 glm-5.3 / glm-5.4，同名模型又挂到了新服务商 123 下。 */
const POOL: AiModelRecord[] = [
  model('amdl-zw-glm', 'glm-5.3', { providerId: 'aprov-zw', providerName: 'zw' }),
  model('amdl-zw-g54', 'glm-5.4', { providerId: 'aprov-zw', providerName: 'zw' }),
  model('amdl-123-glm', 'glm-5.3', { providerId: 'aprov-123', providerName: '123' }),
];

test('WHTEST-1242 新建服务商：勾选的模型原样全部提交，不按别的服务商下已有的模型 ID 在前端去重', () => {
  // 弹窗只维护勾选集合：全选 / 单选切换都不看模型池里已有什么（去重与否由服务端按「服务商 × 模型 ID」裁决）。
  const dialog = readModels('ProviderDialog.tsx');
  assertWires(dialog, [
    'const toggleSelected = (modelId: string) => {',
    'prev.includes(modelId) ? prev.filter((item) => item !== modelId) : [...prev, modelId],',
    'setSelected(remoteIds)',
    // WHTEST-1264 起第三个参数把勾选中的远端模型（含展示名）一并交出；前两个参数的形状与去重口径不变。
    'onSubmit(draft, mode === ' + "'create'" + ' ? selected : [], mode === ' + "'create'" + ' ? selectedModels : [])',
  ]);

  // 页面：勾选多少就按目录默认值分组提交多少，第一组随服务商创建、其余分组补齐，中间没有任何按模型池的过滤。
  const pane = readModels('ModelConfigPane.tsx');
  assertWires(pane, [
    'const { groups } = selectedModelIds.length',
    '? await resolveBatchGroups(',
    'selectedModelIds,',
    'draft.providerKey,',
    'presetDefaults(draft.providerKey),',
    'const result = await createProvider(',
    'draft,',
    'first ? first.modelIds : [],',
    'first ? first.defaults : undefined,',
    'for (const group of groups.slice(1)) {',
    'const part = await addProviderModels(',
    'result.provider.id,',
    'group.modelIds,',
    'group.defaults,',
    'result.skipped.push(...part.skipped);',
  ]);

  const api = readModels('ProviderApi.ts');
  assertWires(api, ['export async function createProvider(', 'json.modelIds = modelIds;']);

  // 分组这一步（纯函数）一个 ID 都不丢：单子里远端拉到的 5 个模型全选，其中两个别的服务商下已有。
  const selected = ['glm-5.3', 'glm-5.3-flash', 'glm-5.3-flashx', 'glm-5.3-flashx-legal', 'glm-5.4'];
  const preset = { contextWindow: '128K' };
  const groups = groupByDefaults(selected, (id) => (id === 'glm-5.3-flash' ? undefined : preset));
  assert.deepEqual(groups, [
    { defaults: preset, modelIds: ['glm-5.3', 'glm-5.3-flashx', 'glm-5.3-flashx-legal', 'glm-5.4'] },
    { defaults: undefined, modelIds: ['glm-5.3-flash'] },
  ]);
  // 分组只按默认值归并（不保证原顺序）：5 个 ID 一个不少。
  assert.deepEqual(groups.flatMap((group) => group.modelIds).sort(), [...selected].sort());
});

test('模块路由取值：名称唯一时存模型名，重名时存记录 ID，按 ID 点名不落到别的服务商的同名模型', () => {
  // 同名模型并存：两条 glm-5.3 的取值都是各自的记录 ID，服务商 123 的那条不会再和 zw 的那条撞成同一个值。
  assert.equal(routingModelValue(POOL[2], POOL), 'amdl-123-glm');
  assert.equal(routingModelValue(POOL[0], POOL), 'amdl-zw-glm');
  // 名称在池内唯一：仍是模型名（接口与快捷对话设置页按名称回显的既有口径不变）。
  assert.equal(routingModelValue(POOL[1], POOL), 'glm-5.4');
  assert.equal(routingModelValue(POOL[0], [POOL[0], POOL[1]]), 'glm-5.3');

  // 服务端已存的路由值 → 下拉选项值：记录 ID 精确命中优先。
  assert.equal(routingSelectionValue('amdl-123-glm', POOL), 'amdl-123-glm');
  // 旧数据按模型名存：重名时取池里顺序最前的那条可用模型（与服务端解析同名路由的顺序一致）。
  assert.equal(routingSelectionValue('glm-5.3', POOL), 'amdl-zw-glm');
  const zwDisabled = [model('amdl-zw-glm', 'glm-5.3', { enabled: false }), POOL[1], POOL[2]];
  assert.equal(routingSelectionValue('glm-5.3', zwDisabled), 'amdl-123-glm');
  // 名称唯一 / 按上游模型 ID / 已删除模型的旧路由。
  assert.equal(routingSelectionValue('glm-5.4', POOL), 'glm-5.4');
  assert.equal(routingSelectionValue('GLM-5.4', POOL), 'glm-5.4');
  assert.equal(routingSelectionValue('gone-model', POOL), '');
  assert.equal(routingSelectionValue(null, POOL), '');

  // 回显：重名时带服务商名才分得清；名称唯一时不带；不是池内模型的值（占位文案）原样返回。
  assert.equal(routingModelLabel('amdl-123-glm', POOL), 'glm-5.3 · 123');
  assert.equal(routingModelLabel('amdl-zw-glm', POOL), 'glm-5.3 · zw');
  assert.equal(routingModelLabel('glm-5.4', POOL), 'glm-5.4');
  assert.equal(routingModelLabel('未配置模型', POOL), '未配置模型');
  assert.equal(routingModelLabel('', POOL), '');

  // 面板：选项取值不再是裸模型名；回显按路由值（而不是只剩模型名的 effectiveModel）认记录；
  // 已存选择折成选项值后才比较改动。
  const panel = readModels('ModelConfigRoutingPanel.tsx');
  assertWires(panel, [
    'value: routingModelValue(model, options),',
    'routingSelectionValue(row.selectedModel, row.vector ? embedModels : chatModels)',
    'const effective = row.selectedModel || row.effectiveModel;',
    'routingModelLabel(effective, options)',
    'routingChanges(routing, draft, selected)',
    'if (next !== (current[row.module] || ' + "''" + ')) changes[row.module] = next || null;',
  ]);
  assert.equal(panel.includes('value={model.name}'), false);
  assert.equal(panel.includes('routingModelLabel(row.effectiveModel'), false);

  // WHTEST-1293：同名并存的存量路由（服务端已固化成记录 ID、不再漂移）带 ambiguous 标记，面板提示重新选择。
  assertWires(panel, [
    'row.ambiguous ? (',
    'copy.routingAmbiguousHint',
  ]);
  assert.ok(PROVIDER_COPY.zh.routingAmbiguousHint.includes('同名'));
  assert.ok(PROVIDER_COPY.zh.routingAmbiguousHint.includes('重新选择'));
  assert.ok(PROVIDER_COPY.en.routingAmbiguousHint.includes('Re-select'));
  const paneCss = readModels('ModelConfigPane.css');
  assertWires(paneCss, ['.mcfg-routing-ambiguous']);

  const cardSrc = readModels('ProviderCard.tsx');
  // 供应商下无模型统一走共享 EmptyData；旧的自绘空态样式已移除。
  assert.match(cardSrc, /<EmptyData\s+variant="plain"\s+title=\{copy\.noModelsYet\}/);
  assert.doesNotMatch(readModels('ModelConfigPane.css'), /\.mcfg-empty|\.mcfg-pvdr-empty/);
});

test('路由值 → 模型记录（模块路由面板与快捷对话设置页共用）：记录 ID 精确命中优先，解析不到再退回名称', () => {
  // 快捷对话设置页手里是未经加工的接口响应（字段类型未知），同样能解析。
  const raw = [
    { id: 'amdl-zw-glm', name: 'glm-5.3', modelId: 'glm-5.3', enabled: false, systemPrompt: 'zw 的提示词' },
    { id: 'amdl-123-glm', name: 'glm-5.3', modelId: 'glm-5.3', enabled: true, systemPrompt: '123 的提示词' },
  ];
  // 点名记录 ID：就是那一条（哪怕它已停用、排在前面的同名模型可用）。
  const byId = routingModelOf('amdl-zw-glm', raw);
  assert.equal(byId?.id, 'amdl-zw-glm');
  assert.equal(byId?.systemPrompt, 'zw 的提示词');
  // 只点名名称 / 上游模型 ID：重名时取第一条可用的（与服务端同名路由的解析顺序一致）。
  assert.equal(routingModelOf('glm-5.3', raw)?.id, 'amdl-123-glm');
  assert.equal(routingModelOf('GLM-5.3', raw)?.id, 'amdl-123-glm');
  // 解析不到返回 null（跟随默认 / 模型已删除），缺字段的响应不抛错。
  assert.equal(routingModelOf('nope', raw), null);
  assert.equal(routingModelOf('', raw), null);
  assert.equal(routingModelOf(null, raw), null);
  assert.equal(routingModelOf(undefined, raw), null);
  assert.equal(routingModelOf('x', [{}]), null);
  assert.equal(routingModelOf('x', []), null);

  // 快捷对话设置页接线：用同一个解析器先按记录 ID 解析，生效模型显示模型名、提示词取被点名的那一条。
  const quickChat = readWeb('src/pages/settings/panes/quickchat/QuickChat.api.ts');
  assertWires(quickChat, [
    "import { routingModelOf } from '../models/ProviderPool';",
    'routingModelOf(asText(route.selectedModel), models)',
    'asText(routed?.name) ||',
    '? routed ??',
  ]);
});

test('批量添加的结果提示：跳过的条目逐条列出模型 ID 与原因，不只给一个「跳过 N 个」', () => {
  const zh = PROVIDER_COPY.zh;
  const en = PROVIDER_COPY.en;
  // 全部加成功（单子的预期结果：新服务商下 5 个模型都加上）。
  assert.deepEqual(batchAddNotice(5, [], zh), { tone: 'success', text: '已添加 5 个模型' });
  assert.deepEqual(batchAddNotice(1, [], en), { tone: 'success', text: 'Added 1 model' });
  assert.deepEqual(batchAddNotice(5, [], en), { tone: 'success', text: 'Added 5 models' });

  // 同一服务商下已有的模型 ID：警示色 + 逐条列出。
  const skipped = ['glm-5.3', 'glm-5.3-flash', 'glm-5.4'].map((modelId) => ({
    modelId,
    reason: 'model_upstream_conflict',
  }));
  assert.deepEqual(batchAddNotice(0, skipped, zh), {
    tone: 'warning',
    text: '已添加 0 个模型；未添加：glm-5.3、glm-5.3-flash、glm-5.4（该服务商下已存在）',
  });
  assert.deepEqual(batchAddNotice(2, skipped, en), {
    tone: 'warning',
    text: 'Added 2 models; not added: glm-5.3, glm-5.3-flash, glm-5.4 (already exists under this provider)',
  });

  // 不同原因分组列出；未知原因码原样带出（原因码来自服务端响应，不拿原型成员当文案）。
  const mixed = [
    { modelId: 'a', reason: 'model_upstream_conflict' },
    { modelId: 'b', reason: 'model_name_conflict' },
    { modelId: 'c', reason: 'model_upstream_conflict' },
    { modelId: 'd', reason: 'constructor' },
  ];
  assert.equal(
    batchAddNotice(1, mixed, zh).text,
    '已添加 1 个模型；未添加：a、c（该服务商下已存在）；b（名称已被其他模型占用）；d（未添加（constructor））',
  );
  assert.equal(
    batchAddNotice(1, mixed, en).text,
    'Added 1 model; not added: a, c (already exists under this provider); b (name already used by another model); d (not added (constructor))',
  );

  // 单条写入撞上同一服务商下已有的模型 ID：错误码有中英文案（原先只回退服务端的中文 message）。
  assert.equal(providerErrorText('model_upstream_conflict', '', 'zh'), zh.errModelUpstreamConflict);
  assert.equal(providerErrorText('model_upstream_conflict', '', 'en'), en.errModelUpstreamConflict);
  assert.equal(providerErrorText('model_name_conflict', '', 'zh'), zh.errModelNameConflict);

  // 页面两个批量入口（新建服务商顺手加、添加模型）都走同一个提示，不再出现只报数量的「跳过 N 个」。
  const pane = readModels('ModelConfigPane.tsx');
  const call = 'notifyBatchAdded(result.created.length, result.skipped)';
  assert.equal(pane.split(call).length - 1, 2);
  assert.equal(pane.includes('跳过 '), false);
});
