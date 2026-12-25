/**
 * WHTEST-1229 / WHTEST-1230 回归（模型配置 · 模型池）。
 *
 * - 1230：内置供应商标识 custom 在界面上显示成中文「自定义」（英文界面 Custom），接口里的值保持英文 key 不变。
 * - 1229：默认模型与它所属的服务商明显高亮；其它已启用的模型行有一键「设为默认」，写完重新拉取列表。
 *
 * 纯规则（展示名映射 / 高亮判定 / 请求体）直接驱动；组件接线按本目录惯例对源码做契约断言
 * （node --test 不转译 JSX，渲染不了 .tsx）。
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { PROVIDER_COPY, PROVIDER_PRESETS, providerKeyLabel } from '../src/pages/settings/panes/models/ProviderCopy.ts';
import {
  canSetModelDefault,
  isDefaultProviderGroup,
  setModelDefaultPayload,
} from '../src/pages/settings/panes/models/ProviderPool.ts';
import type { AiModelRecord } from '../src/pages/settings/panes/models/ModelConfigApi.ts';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const MODELS_DIR = 'src/pages/settings/panes/models';

function readModels(file: string): string {
  return readFileSync(path.join(ROOT, MODELS_DIR, file), 'utf8');
}

function model(id: string, overrides: Partial<AiModelRecord> = {}): AiModelRecord {
  return {
    id,
    name: id,
    provider: 'custom',
    modelId: id,
    modelType: 'chat',
    baseUrl: '',
    contextWindow: '128K',
    enabled: true,
    isDefault: false,
    reasoningLevels: ['off', 'low', 'medium', 'high'],
    defaultReasoningLevel: 'medium',
    hasApiKey: false,
    apiKeyMasked: '',
    ...overrides,
  };
}

test('WHTEST-1230：预设里的 custom 在界面上显示为「自定义」/ Custom，标识本身保持英文', () => {
  const custom = PROVIDER_PRESETS.find((preset) => preset.key === 'custom');
  assert.ok(custom, '预设里保留自定义这个出口');
  // 接口里的值不变：预设键仍是稳定的英文标识。
  assert.equal(custom.key, 'custom');
  assert.equal(providerKeyLabel(custom.key, 'zh'), '自定义');
  assert.equal(providerKeyLabel(custom.key, 'en'), 'Custom');
  // 服务端存的标识大小写不保证：按不区分大小写认。
  assert.equal(providerKeyLabel('Custom', 'zh'), '自定义');
  assert.equal(providerKeyLabel('CUSTOM', 'en'), 'Custom');
  // 其它内置供应商是品牌名、中英同形，没有漏翻译的展示名；用户自填的标识原样展示。
  for (const preset of PROVIDER_PRESETS) {
    if (preset.key === 'custom') continue;
    assert.equal(providerKeyLabel(preset.key, 'zh'), preset.key);
    assert.equal(providerKeyLabel(preset.key, 'en'), preset.key);
  }
  assert.equal(providerKeyLabel('GLM', 'zh'), 'GLM');
  assert.equal(providerKeyLabel('', 'en'), '');
  // 标识来自服务端数据：原型成员名不能被当成文案查出来（否则渲染成空）。
  assert.equal(providerKeyLabel('constructor', 'zh'), 'constructor');
  assert.equal(providerKeyLabel('toString', 'en'), 'toString');
});

test('WHTEST-1230：预设 / 旧版模型弹窗 / 模块路由分组三处都按展示名渲染，选项值仍是英文标识', () => {
  const dialog = readModels('ProviderDialog.tsx');
  assert.match(
    dialog,
    /\.\.\.PROVIDER_PRESETS\.map\(\(preset\) => \(\{ value: preset\.key, label: providerKeyLabel\(preset\.key, language\) \}\)\)/,
  );
  assert.equal(
    /\{preset\.name\}/.test(dialog),
    false,
    '新建服务商的预设下拉不再直接渲染英文预设名（缺陷现场）',
  );

  const editor = readModels('ModelConfigEditor.tsx');
  assert.match(editor, /\.\.\.providers\.map\(\(provider\) => \(\{ value: provider, label: providerKeyLabel\(provider, language\) \}\)\)/);

  // 模块路由下拉的分组名：有服务商名就用它，旧记录回落到供应商标识时同样按展示名。
  const routing = readModels('ModelConfigRoutingPanel.tsx');
  assert.match(routing, /label: group\.provider \? providerKeyLabel\(group\.provider, language\) : fallbackLabel,/);
});

test('WHTEST-1229：默认服务商 = 旗下有默认模型的服务商，向量模型的默认同样算', () => {
  assert.equal(isDefaultProviderGroup([]), false);
  assert.equal(isDefaultProviderGroup([model('a'), model('b')]), false);
  assert.equal(isDefaultProviderGroup([model('a', { isDefault: true })]), true);
  assert.equal(
    isDefaultProviderGroup([model('a'), model('e', { modelType: 'embedding', isDefault: true })]),
    true,
  );
});

test('WHTEST-1229：「设为默认」只对已启用、服务商可用、还不是默认的模型出现', () => {
  assert.equal(canSetModelDefault(model('a'), true), true);
  // 已经是默认的行不再给入口（它显示的是「默认」标记）。
  assert.equal(canSetModelDefault(model('a', { isDefault: true }), true), false);
  // 服务端对已停用的模型不落默认位且不报错：停用的模型不给入口。
  assert.equal(canSetModelDefault(model('a', { enabled: false }), true), false);
  // 服务商停用后其下模型一律不可用。
  assert.equal(canSetModelDefault(model('a'), false), false);
});

test('WHTEST-1229：设为默认走模型的部分更新，只带 providerId 与 isDefault，不碰其它参数', () => {
  assert.deepEqual(setModelDefaultPayload('p1'), { providerId: 'p1', isDefault: true });
  const api = readModels('ProviderApi.ts');
  assert.match(
    api,
    /'\/api\/v1\/ai\/models\/' \+ encodeURIComponent\(record\.id\), \{\s*method: 'PUT',\s*json: setModelDefaultPayload\(providerId\),?\s*\}\);/,
  );
});

test('WHTEST-1229：切换默认后（服务端清掉同类型的上一个默认），高亮与入口随刷新一起转移', () => {
  const before = [
    model('m1', { providerId: 'p1', isDefault: true }),
    model('m2', { providerId: 'p2' }),
    model('e1', { providerId: 'p2', modelType: 'embedding', isDefault: true }),
  ];
  // 列表按「所属服务商是否有默认模型」给服务商高亮。
  const highlighted = (models: AiModelRecord[]) =>
    ['p1', 'p2'].filter((providerId) =>
      isDefaultProviderGroup(models.filter((item) => item.providerId === providerId)),
    );
  assert.deepEqual(highlighted(before), ['p1', 'p2']);
  assert.equal(canSetModelDefault(before[1], true), true, '切换前 m2 给「设为默认」');

  // 点 m2 的「设为默认」：只发 providerId + isDefault，上一个对话默认 m1 由服务端清掉；向量默认不受影响。
  assert.deepEqual(setModelDefaultPayload('p2'), { providerId: 'p2', isDefault: true });
  const after = [model('m1', { providerId: 'p1' }), model('m2', { providerId: 'p2', isDefault: true }), before[2]];
  assert.deepEqual(
    after.filter((item) => item.isDefault).map((item) => item.id),
    ['m2', 'e1'],
  );
  assert.deepEqual(highlighted(after), ['p2'], 'p1 不再高亮');
  assert.equal(canSetModelDefault(after[1], true), false, 'm2 已是默认');
  assert.equal(canSetModelDefault(after[0], true), true, '上一个默认 m2 之外的 m1 重新可切回');
});

test('WHTEST-1229：默认模型行用实底「默认」标记排最前，默认服务商卡片带标记，两处都落 data-default', () => {
  const row = readModels('ProviderModelRow.tsx');
  // 标记排在全部能力标签之前，而不是混在「N 档推理」后面当一个弱强调。
  // WHTEST-1430：prettier 会把三元折成括号多行形态，断言两种写法都接受（语义不变）。
  assert.match(
    row,
    /<div className="mcfg-row-tags">\s*\{\/\*[^]*?\*\/\}\s*\{model\.isDefault \? \(?\s*<span className="tag mcfg-default-tag">\{copy\.defaultTag\}<\/span>\s*\)? : null\}\s*\{tags\.map/,
  );
  assert.equal(row.includes('tag tag--accent">{copy.defaultTag}'), false, '不再用浅底强调标签当默认标记');
  // WHTEST-1430：prettier 统一双引号后断言改引号无关（行级默认高亮与 data-default 落点不变）。
  assert.match(row, /model\.isDefault \? ['"]is-default['"] : ['"]{2}/);
  assert.match(row, /data-default=\{model\.isDefault \? ['"]true['"] : undefined\}/);

  const card = readModels('ProviderCard.tsx');
  assert.match(card, /const isDefaultProvider = isDefaultProviderGroup\(models\);/);
  assert.match(card, /isDefaultProvider \? 'is-default' : ''/);
  assert.match(card, /data-default=\{isDefaultProvider \? 'true' : undefined\}/);
  // 标记紧跟服务商名称：服务商收起时也看得到哪个是默认服务商。
  assert.match(
    card,
    /<span className="mcfg-pvdr-name">\{provider\.name\}<\/span>\s*<\/button>\s*\{\/\*[^]*?\*\/\}\s*\{isDefaultProvider \? <span className="tag mcfg-default-tag">\{copy\.defaultProviderTag\}<\/span> : null\}/,
  );

  // 未归属服务商的只读历史行同一套标记。
  const pane = readModels('ModelConfigPane.tsx');
  // WHTEST-1430：prettier 会把三元折成括号多行形态，断言两种写法都接受（语义不变）。
  assert.match(pane, /\{model\.isDefault \? \(?\s*<span className="tag mcfg-default-tag">\{copy\.defaultTag\}<\/span>\s*\)? : null\}/);
});

test('WHTEST-1229：其它已启用模型行有一键「设为默认」，按 ai.model.edit 显隐，写完重新拉取列表', () => {
  const row = readModels('ProviderModelRow.tsx');
  assert.match(row, /const setDefaultable = canEdit && canSetModelDefault\(model, provider\.enabled\);/);
  assert.match(
    row,
    /\{setDefaultable \? \(\s*<button\s+type="button"\s+className="btn btn-sm btn-ghost mcfg-set-default"\s+onClick=\{\(\) => onSetDefault\(model\)\}\s+disabled=\{settingDefault \|\| saving\}/,
  );
  // 默认指针不再藏在展开表单的开关里：与行头入口重复，且展开中的旧草稿保存时会把默认写回旧值。
  assert.equal(row.includes('patch({ isDefault: event.target.checked })'), false);
  // WHTEST-1430：prettier 折行后同步逻辑不变，断言改换行稳健（服务端默认变了就让展开中的草稿跟上）。
  assert.match(
    row,
    /setDraft\(\(prev\) =>\s*prev\.isDefault === model\.isDefault\s*\?\s*prev\s*:\s*\{ \.\.\.prev, isDefault: model\.isDefault \},?\s*\)/,
  );

  const card = readModels('ProviderCard.tsx');
  assert.match(card, /settingDefault=\{settingDefaultId === model\.id\}/);
  assert.match(card, /onSetDefault=\{onSetDefault\}/);

  const pane = readModels('ModelConfigPane.tsx');
  assert.match(pane, /onSetDefault=\{\(model\) => void runSetDefault\(model\)\}/);
  assert.match(pane, /settingDefaultId=\{settingDefaultId\}/);
  // 写完必须 reload：上一个默认的标记随同一次刷新回来，列表与高亮才同步。
  assert.match(
    pane,
    // WHTEST-1430：prettier 折行 + 双引号，断言改稳健口径（写完必须 reload 的语义不变）。
    /const updated = await setProviderModelDefault\(model\.providerId, model\);[^]*?if \(updated\.isDefault\)\s*notify\(['"]success['"], copy\.toastModelSetDefault\(updated\.name\)\);\s*else\s*notify\(['"]danger['"], copy\.toastModelSetDefaultFailed\);\s*reload\(\);/,
  );
});

test('WHTEST-1229：默认高亮与标记只用现有 Token，不写字面色值或设计包 Token', () => {
  const css = readModels('ModelConfigPane.css');
  for (const selector of [
    '.mcfg-default-tag',
    '.mcfg-pvdr.is-default',
    '.mcfg-pvdr.is-default.is-open',
    '.mcfg-row.is-default.is-open',
    '.mcfg-row.is-default .mcfg-row-name',
  ]) {
    assert.ok(css.includes(selector), 'missing css block ' + selector);
  }
  // theme.css 的基础 .tag 排在本页样式之后：标记必须叠加 .tag 提高特异度，否则会被基础灰底盖掉。
  assert.match(css, /\.tag\.mcfg-default-tag \{/);
  const block = (selector: string) => {
    const start = css.indexOf(selector + ' {');
    assert.ok(start >= 0, selector);
    return css.slice(start, css.indexOf('}', start));
  };
  // 实底标记与主按钮同一组品牌实底 / 反白字。
  assert.match(block('.tag.mcfg-default-tag'), /background: var\(--btn-primary-bg\);/);
  assert.match(block('.tag.mcfg-default-tag'), /color: var\(--btn-primary-text\);/);
  // 默认服务商：品牌描边 + 左侧品牌竖条。
  assert.match(block('.mcfg-pvdr.is-default'), /inset 3px 0 0 var\(--btn-primary-bg\)/);
  // 默认模型行：品牌浅描边 + 中性浅底（不再铺品牌浅底）。
  assert.match(block('.mcfg-row.is-default'), /border-color: var\(--accent-border\);/);
  assert.doesNotMatch(block('.mcfg-row.is-default'), /background: var\(--accent-soft\);/);
  assert.match(block('.mcfg-row.is-default.is-open'), /background: var\(--surface-muted\);/);
  const from = css.indexOf('/* ---- 默认高亮（WHTEST-1229）');
  const to = css.indexOf('/* ---- 模型行 ---- */', from);
  const highlight = css.slice(from, to) + block('.tag.mcfg-default-tag');
  assert.equal(/#[0-9a-fA-F]{3,8}\b|rgba?\(/.test(highlight), false, '高亮样式不得写字面色值');
  assert.equal(/--wt-|--brand-/.test(css), false, 'no design-package tokens');
});

test('WHTEST-1229：行头多了「设为默认」、服务商头部多了标记后，1024 档桌面把动作折到第二行，不把模型名挤没', () => {
  const css = readModels('ModelConfigPane.css');
  assert.match(
    css,
    /@media \(max-width: 1100px\) \{\s*\.mcfg-pvdr-head,\s*\.mcfg-row-head \{\s*flex-wrap: wrap;\s*\}\s*\.mcfg-pvdr-actions,\s*\.mcfg-row-actions \{\s*flex: 1 1 100%;\s*flex-wrap: wrap;\s*justify-content: flex-end;/,
  );
});

test('默认相关的用户可见文案中英成对', () => {
  for (const language of ['zh', 'en'] as const) {
    const copy = PROVIDER_COPY[language];
    for (const key of ['defaultTag', 'defaultProviderTag', 'setDefault', 'setDefaultBusy'] as const) {
      assert.ok(copy[key].trim().length > 0, language + ' ' + key);
    }
    assert.ok(copy.toastModelSetDefaultFailed.trim().length > 0);
    assert.ok(copy.toastModelSetDefault('glm-5.3-flash').includes('glm-5.3-flash'), '提示里带模型名');
  }
  assert.equal(PROVIDER_COPY.zh.defaultTag, '默认');
  assert.equal(PROVIDER_COPY.zh.defaultProviderTag, '默认服务商');
  assert.equal(PROVIDER_COPY.en.defaultTag, 'Default');
  assert.equal(PROVIDER_COPY.en.defaultProviderTag, 'Default provider');
});
