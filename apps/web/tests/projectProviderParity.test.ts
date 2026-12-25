import assert from 'node:assert/strict';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');
const readWeb = (relPath: string): string =>
  fs.readFileSync(path.join(ROOT, relPath), 'utf8');
const readModels = (name: string): string =>
  readWeb(path.join('src/pages/settings/panes/models', name));

// 与 sopErrorCopy.test.ts 同一先例：浏览器源码用无扩展名相对 import（lib/api → router → react）。
// 静态 import 在 registerHooks 生效前就完成解析，被测模块必须在钩子注册后动态 import；
// react 从共享根 node_modules 的 .pnpm store 解析（隔离 worktree 下 apps/web/node_modules 不存在）。
function resolveSharedReact(): string | null {
  const pnpmDir = path.resolve(__dirname, '../../../node_modules/.pnpm');
  try {
    const entry = fs.readdirSync(pnpmDir).find((n) => n.startsWith('react@'));
    if (!entry) return null;
    return pathToFileURL(path.join(pnpmDir, entry, 'node_modules', 'react', 'index.js')).href;
  } catch {
    return null;
  }
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === 'react') {
      const url = resolveSharedReact();
      if (url) return { url, shortCircuit: true };
    }
    if (
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      !/\.(ts|tsx|js|jsx|mjs|cjs|css|json)$/.test(specifier) &&
      context.parentURL?.startsWith('file://')
    ) {
      const parentDir = path.dirname(fileURLToPath(context.parentURL));
      const candidateTs = path.resolve(parentDir, `${specifier}.ts`);
      if (fs.existsSync(candidateTs)) {
        return { url: pathToFileURL(candidateTs).href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

const { PROVIDER_COPY, PROVIDER_PRESETS, providerKeyLabel } = await import(
  '../src/pages/settings/panes/models/ProviderCopy.ts'
);
const { groupModelsByProviderKey } = await import(
  '../src/pages/settings/panes/models/ProviderPool.ts'
);
const { draftPayload } = await import('../src/pages/settings/panes/models/ModelConfigApi.ts');
const { providerFetchDraft, providerModelDrafts, providerDisplayName } = await import(
  '../src/pages/projects/ProjectModels.provider.ts'
);
const { PROJECTS_COPY } = await import('../src/pages/projects/ProjectsPage.i18n.ts');

/* ---------- 纯映射：供应商草稿 → 项目私有模型草稿 ---------- */

const deepseekDraft = {
  id: null,
  name: 'DeepSeek',
  providerKey: 'DeepSeek',
  protocol: 'openai-completions' as const,
  baseUrl: 'https://api.deepseek.com/v1',
  apiKey: 'sk-test',
  clearApiKey: false,
  customHeaders: [],
  enabled: true,
};

test('WHTEST-1264：供应商草稿按勾选的远端模型拆成项目模型草稿（协议 / 地址 / 密钥上收，一条模型一条记录）', () => {
  const drafts = providerModelDrafts(deepseekDraft, [
    { modelId: 'deepseek-chat', name: 'DeepSeek Chat' },
    { modelId: 'deepseek-reasoner' },
  ]);
  assert.equal(drafts.length, 2);
  for (const draft of drafts) {
    assert.equal(draft.protocol, 'openai-completions');
    assert.equal(draft.provider, 'DeepSeek');
    assert.equal(draft.baseUrl, 'https://api.deepseek.com/v1');
    assert.equal(draft.apiKey, 'sk-test');
    assert.equal(draft.modelType, 'chat');
    assert.equal(draft.enabled, true);
    assert.equal(draft.isDefault, false);
    // 上下文窗口与推理档位按供应商预设（DeepSeek：128K / off-low-medium-high，默认低）。
    assert.equal(draft.contextWindow, '128K');
    assert.deepEqual(draft.reasoningLevels, ['off', 'low', 'medium', 'high']);
    assert.equal(draft.defaultReasoningLevel, 'low');
  }
  // 名称优先远端展示名，缺省回落模型 ID。
  assert.equal(drafts[0].name, 'DeepSeek Chat');
  assert.equal(drafts[0].modelId, 'deepseek-chat');
  assert.equal(drafts[1].name, 'deepseek-reasoner');
});

test('WHTEST-1264：custom / 自填标识没有预设时回落协议默认值；名称展示名与空模型 ID 过滤', () => {
  const custom = { ...deepseekDraft, providerKey: 'GLM', protocol: 'openai-responses' as const };
  assert.equal(providerDisplayName(custom), 'GLM');
  const drafts = providerModelDrafts(custom, [{ modelId: 'glm-5.3', name: '  ' }]);
  assert.equal(drafts.length, 1);
  assert.equal(drafts[0].provider, 'GLM');
  // 没有预设：协议默认（openai-responses → 256K / minimal-low-medium-high，默认 minimal）。
  assert.equal(drafts[0].contextWindow, '256K');
  assert.deepEqual(drafts[0].reasoningLevels, ['minimal', 'low', 'medium', 'high']);
  assert.equal(drafts[0].defaultReasoningLevel, 'low');
  assert.equal(drafts[0].name, 'glm-5.3', '空白远端名回落模型 ID');

  // 没有任何标识：名称兜底，再兜底 custom（与平台 providerKeyLabel 的展示名同一约定）。
  const anonymous = { ...deepseekDraft, providerKey: '  ', name: '我的供应商' };
  assert.equal(providerDisplayName(anonymous), '我的供应商');
  assert.equal(providerDisplayName({ ...anonymous, name: '' }), 'custom');
  // 空白模型 ID 一律不落草稿。
  assert.equal(providerModelDrafts(deepseekDraft, [{ modelId: '  ' }, { modelId: 'ok' }]).length, 1);
  assert.equal(providerModelDrafts(deepseekDraft, []).length, 0);
});

test('WHTEST-1264：远端拉取草稿走项目既有接口的载荷；密钥只写不读——留空提交不带 apiKey 键', () => {
  const fetchDraft = providerFetchDraft({
    ...deepseekDraft,
    apiKey: '  sk-x  ',
    customHeaders: [{ id: 'h1', key: 'X-Org', value: 'acme' }],
  });
  assert.equal(fetchDraft.provider, 'DeepSeek');
  assert.equal(fetchDraft.baseUrl, 'https://api.deepseek.com/v1');
  assert.equal(fetchDraft.apiKey, 'sk-x');
  assert.equal(fetchDraft.customHeaders.length, 1);

  const created = providerModelDrafts(deepseekDraft, [{ modelId: 'deepseek-chat' }])[0];
  const withKey = draftPayload(created) as Record<string, unknown>;
  assert.equal(withKey.apiKey, 'sk-test');
  const withoutKey = draftPayload({ ...created, apiKey: '' }) as Record<string, unknown>;
  assert.equal('apiKey' in withoutKey, false, '空密钥不得出现在项目模型写请求体里');
});

/* ---------- 分组与展示名（与模型配置页同款口径） ---------- */

test('WHTEST-1264：扁平模型按 provider 分组——保持首现顺序，空 provider 落到未归属组', () => {
  const models = [
    { id: 'a', provider: 'GLM', name: 'glm-a' },
    { id: 'b', provider: 'DeepSeek', name: 'ds-1' },
    { id: 'c', provider: 'GLM', name: 'glm-b' },
    { id: 'd', provider: '', name: 'legacy' },
  ];
  const groups = groupModelsByProviderKey(models, '未归属服务商');
  assert.deepEqual(
    groups.map((group) => [group.providerName, group.models.map((m) => m.id)]),
    [
      ['GLM', ['a', 'c']],
      ['DeepSeek', ['b']],
      ['未归属服务商', ['d']],
    ],
  );
  assert.equal(groupModelsByProviderKey([], 'x').length, 0);
});

test('WHTEST-1264：分组名按 providerKeyLabel 出展示名（custom → 自定义 / Custom，其余原样）', () => {
  assert.equal(providerKeyLabel('custom', 'zh'), '自定义');
  assert.equal(providerKeyLabel('custom', 'en'), 'Custom');
  assert.equal(providerKeyLabel('GLM', 'zh'), 'GLM');
  for (const preset of PROVIDER_PRESETS) {
    if (preset.key === 'custom') continue;
    assert.equal(providerKeyLabel(preset.key, 'zh'), preset.key);
  }
});

/* ---------- 文案：按钮 / 弹窗标题中英成对 ---------- */

test('WHTEST-1264：项目编辑页按钮改「添加供应商」并与英文成对；供应商弹窗缺勾选提示双语齐备', () => {
  assert.equal(PROJECTS_COPY.zh.drawer.models.addProviderBtn, '添加供应商');
  assert.equal(PROJECTS_COPY.en.drawer.models.addProviderBtn, 'Add Provider');
  assert.equal(PROJECTS_COPY.zh.drawer.models.editModalTitle, '编辑项目自定义模型');
  assert.equal(PROJECTS_COPY.en.drawer.models.editModalTitle, 'Edit Project Custom Model');
  const zhKeys = Object.keys(PROJECTS_COPY.zh.drawer.models).sort();
  const enKeys = Object.keys(PROJECTS_COPY.en.drawer.models).sort();
  assert.deepEqual(zhKeys, enKeys);

  assert.equal(typeof PROVIDER_COPY.zh.createNeedsModels, 'string');
  assert.equal(typeof PROVIDER_COPY.en.createNeedsModels, 'string');
  assert.match(PROVIDER_COPY.zh.createNeedsModels, /至少勾选一个模型/);
  assert.match(PROVIDER_COPY.en.createNeedsModels, /at least one model/i);
});

/* ---------- 源码守卫：复用而非复制，保存链路不换 ---------- */

test('WHTEST-1264：抽屉的添加供应商走 ProviderDialog（createRequiresModels），编辑仍走 ModelConfigEditor', () => {
  const drawer = readWeb('src/pages/projects/ProjectsPage.drawer.tsx');
  // dev_ui 后主弹窗是 AppDialog（antd 化）：供应商 / 编辑器 / 删除确认仍渲染在主弹窗之外（兄弟节点，不嵌在表单里）。
  const mainDialogCloseIdx = drawer.lastIndexOf('</AppDialog>', drawer.indexOf('<ProviderDialog'));
  assert.ok(mainDialogCloseIdx > 0, 'ProjectDrawer should render an AppDialog');
  const providerIdx = drawer.indexOf('<ProviderDialog');
  const editorIdx = drawer.indexOf('<ModelConfigEditor');
  const confirmIdx = drawer.lastIndexOf('<AppDialog');
  assert.ok(providerIdx > mainDialogCloseIdx, 'ProviderDialog must render as a sibling after the main AppDialog');
  assert.ok(editorIdx > providerIdx, 'ModelConfigEditor must render as a sibling after ProviderDialog');
  assert.ok(confirmIdx > editorIdx, 'Delete confirm AppDialog must render as a sibling after ModelConfigEditor');
  // 项目侧供应商必须至少勾选一个模型（项目私有模型没有「空供应商」形态）。
  assert.ok(drawer.includes('createRequiresModels'), 'drawer must pass createRequiresModels to ProviderDialog');
  // 弹窗间的提交链路：供应商提交 / 编辑提交都来自同一 hook。
  assert.match(drawer, /models\.openCreateProjectProvider/);
  assert.match(drawer, /models\.submitProjectProvider/);
  assert.match(drawer, /models\.closeProviderDialog/);
  // 旧的单模型「创建」入口已收编进供应商流程。
  assert.equal(drawer.includes('openCreateProjectModel'), false);
  assert.equal(drawer.includes('createModalTitle'), false);
});

test('WHTEST-1264：项目层策略配置页与抽屉同一套（同一 hook、同一 ProviderDialog 接线）', () => {
  const policy = readWeb('src/pages/project/policy/PolicyPage.tsx');
  assert.match(policy, /<ProviderDialog/);
  assert.ok(policy.includes('createRequiresModels'), 'policy page must pass createRequiresModels to ProviderDialog');
  assert.match(policy, /models\.openCreateProjectProvider/);
  assert.match(policy, /models\.submitProjectProvider/);
  assert.equal(policy.includes('createModalTitle'), false);
});

test('WHTEST-1264：可用大模型范围改服务商分组勾选树；全选 / 清空 / 计数工具条保留', () => {
  const panes = readWeb('src/pages/projects/ProjectsPage.drawer.panes.tsx');
  assert.match(panes, /import \{ ProviderModelCheckTree \} from '..\/settings\/panes\/models\/ProviderModelCheckTree';/);
  assert.match(
    panes,
    /<ProviderModelCheckTree\s+models=\{platformModels\}\s+selectedIds=\{allowedModelIdSet\}\s+disabled=\{disabled\}\s+onToggle=\{toggleModel\}\s+\/>/,
  );
  // 平台模型列表不再是逐条平铺卡片（同文件其余分栏仍用 prj-card-list，不受影响）。
  assert.equal(panes.includes('+ {mCopy.addCustomBtn}'), false);
  assert.match(panes, /\+ \{mCopy\.addProviderBtn\}/);
  assert.match(panes, /const allowedModelIdSet = useMemo\(/);
  // 既有口径不回退：全选写入全部平台模型 id，清空保留项目默认模型。
  assert.match(panes, /allowedModelIds: platformModels\.map\(\(m\) => m\.id\),/);
  assert.match(panes, /allowedModelIds: \[\],/);
});

test('WHTEST-1264：保存链路仍是项目私有模型接口（projectModelsApi.create），供应商草稿在 projects 侧映射', () => {
  const hooks = readWeb('src/pages/projects/ProjectsPage.drawer.hooks.ts');
  assert.match(hooks, /providerModelDrafts\(draft, selectedModels\)/);
  assert.match(hooks, /providerFetchDraft\(draft\)/);
  assert.match(hooks, /projectModelsApi\.create\(project\.id, modelDraft\)/);
  assert.match(hooks, /projectModelsApi\.fetchRemoteModels\(projectId, providerFetchDraft\(draft\)\)/);
  assert.equal(hooks.includes('openCreateProjectModel'), false);
  // 映射层只 import 常量与类型，不引接口适配层（避免项目侧绕开既有 API 封装）。
  const mapper = readWeb('src/pages/projects/ProjectModels.provider.ts');
  assert.equal(mapper.includes('lib/api'), false, '映射层不得自带出站请求');
  assert.equal(mapper.includes('projectsApi'), false);
});

test('WHTEST-1264：勾选树复用模型池的分组规则与样式类，不为项目复制一份', () => {
  const tree = readModels('ProviderModelCheckTree.tsx');
  // WHTEST-1322: 分组规则升级为「按服务商身份」（providerId 优先），同 providerKey 的
  // 多个服务商不再并进一组；样式类与展开骨架保持复用模型池同一套。
  assert.match(tree, /groupModelsByProviderIdentity\(models, copy\.unassignedProvider\)/);
  assert.match(tree, /providerKeyLabel\(group\.providerName, language\)/);
  assert.match(tree, /className=\{open \? 'mcfg-pvdr is-open mcfg-check-group' : 'mcfg-pvdr mcfg-check-group'\}/);
  assert.match(tree, /aria-expanded=\{open\}/);
  // 停用模型照旧可勾入范围（只显示已停用标签），勾选框只随权限 / 忙态禁用。
  assert.match(tree, /disabled=\{disabled\}/);
  assert.match(tree, /'mcfg-check-row is-off'/);
});

test('WHTEST-1264：平台模型配置页行为不变——ProviderDialog 的新开关缺省关闭，平台不传', () => {
  const pane = readModels('ModelConfigPane.tsx');
  assert.match(pane, /<ProviderDialog/);
  assert.equal(pane.includes('createRequiresModels'), false, '平台页不启用「必须勾选模型」');
  const dialog = readModels('ProviderDialog.tsx');
  // 开关只在 createRequiresModels && create && 未勾选时拦提交；平台页缺省 false，提交按钮逻辑不变。
  assert.match(dialog, /const needsModels = createRequiresModels && mode === 'create' && selected\.length === 0;/);
  assert.match(dialog, /createRequiresModels = false/);
  assert.match(dialog, /disabled=\{saving \|\| needsModels\}/);
  assert.match(dialog, /onSubmit\(draft, mode === 'create' \? selected : \[\], mode === 'create' \? selectedModels : \[\]\)/);
});

test('WHTEST-1264：旧键全仓清干净（addCustomBtn / createModalTitle 不再有引用）', () => {
  for (const rel of [
    'src/pages/projects/ProjectsPage.i18n.ts',
    'src/pages/projects/ProjectsPage.drawer.tsx',
    'src/pages/projects/ProjectsPage.drawer.panes.tsx',
    'src/pages/project/policy/PolicyPage.tsx',
  ]) {
    const src = readWeb(rel);
    assert.equal(src.includes('addCustomBtn'), false, rel + ' 仍引用 addCustomBtn');
    assert.equal(src.includes('createModalTitle'), false, rel + ' 仍引用 createModalTitle');
  }
  const i18n = readWeb('src/pages/projects/ProjectsPage.i18n.ts');
  assert.equal(i18n.includes('添加模型'), false, '「添加模型」按钮文案已被「添加供应商」取代');
});
