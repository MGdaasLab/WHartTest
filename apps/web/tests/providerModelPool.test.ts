import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { PROVIDER_COPY, PROVIDER_PRESETS, providerErrorText } from '../src/pages/settings/panes/models/ProviderCopy.ts';
import {
  deriveProviderKeyFromName,
  groupModelsByProvider,
  probeState,
  providerHeaderRows,
  providerPayload,
  routeModelGroups,
  validateProviderDraft,
} from '../src/pages/settings/panes/models/ProviderPool.ts';
import type { AiModelRecord } from '../src/pages/settings/panes/models/ModelConfigApi.ts';
import { catalogBatchDefaults, groupByDefaults } from '../src/pages/settings/panes/models/ProviderCatalogDefaults.ts';
import {
  buildCatalogPatch,
  parseMaxOutputTokens,
  type ModelCatalogRecommendation,
} from '../src/pages/settings/panes/models/ModelConfigLimits.ts';

const CATALOG_RULES = { buildCatalogPatch, parseMaxOutputTokens };
import type { AiProviderRecord, ProviderDraft } from '../src/pages/settings/panes/models/ProviderApi.ts';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const MODELS_DIR = 'src/pages/settings/panes/models';

function readModels(file: string): string {
  return readFileSync(path.join(ROOT, MODELS_DIR, file), 'utf8');
}

function provider(overrides: Partial<AiProviderRecord>): AiProviderRecord {
  return {
    id: 'p1',
    name: 'DeepSeek',
    providerKey: 'DeepSeek',
    protocol: 'openai-completions',
    baseUrl: 'https://api.deepseek.com/v1',
    hasApiKey: true,
    apiKeyMasked: 'sk-***1234',
    customHeaderNames: [],
    customHeadersMasked: {},
    enabled: true,
    probeStatus: 'never',
    probeAt: null,
    probeLatencyMs: null,
    probeMessage: null,
    modelCount: 0,
    sortOrder: 0,
    rev: 1,
    ...overrides,
  };
}

function model(id: string, name: string, overrides: Partial<AiModelRecord> = {}): AiModelRecord {
  return { id, name, modelId: name, modelType: 'chat', enabled: true, ...overrides } as AiModelRecord;
}

function draft(overrides: Partial<ProviderDraft> = {}): ProviderDraft {
  return {
    id: null,
    name: 'DeepSeek',
    providerKey: 'DeepSeek',
    protocol: 'openai-completions',
    baseUrl: 'https://api.deepseek.com/v1',
    apiKey: '',
    clearApiKey: false,
    customHeaders: [],
    enabled: true,
    ...overrides,
  };
}

const VALIDATION_COPY = {
  errProviderName: 'name required',
  errBaseUrl: 'bad base url',
  errHeaderKey: (key: string) => 'bad key ' + key,
  errHeaderDuplicate: (key: string) => 'dup key ' + key,
  errHeaderValue: (key: string) => 'missing value ' + key,
};

test('provider copy stays key-symmetric between zh and en (incl. module routing)', () => {
  const zhKeys = Object.keys(PROVIDER_COPY.zh).sort();
  const enKeys = Object.keys(PROVIDER_COPY.en).sort();
  assert.deepEqual(zhKeys, enKeys);
  for (const key of zhKeys) {
    const zhVal = (PROVIDER_COPY.zh as Record<string, unknown>)[key];
    const enVal = (PROVIDER_COPY.en as Record<string, unknown>)[key];
    assert.equal(typeof zhVal, typeof enVal, 'type mismatch on ' + key);
    if (typeof zhVal === 'string') assert.ok(String(zhVal).trim().length > 0, 'empty zh string: ' + key);
    if (typeof enVal === 'string') assert.ok(String(enVal).trim().length > 0, 'empty en string: ' + key);
  }
  // models 页签的 e2e 断言依赖这两条中文原文（tests/test_e2e_playwright_ui.py）。
  assert.equal(PROVIDER_COPY.zh.routingTitle, '按模块分配模型');
  assert.match(PROVIDER_COPY.zh.pageTitle, /模型/);
  assert.match(PROVIDER_COPY.en.routingTitle, /[Mm]odel/);
  assert.equal(PROVIDER_COPY.zh.routingCount(8), '8 个模块');
  assert.equal(PROVIDER_COPY.en.routingCount(1), '1 module');
  assert.equal(PROVIDER_COPY.en.routingCount(3), '3 modules');
  // 删除服务商改为级联删除其下模型：确认弹窗要预先告知删除规模（N 个模型，不可恢复）。
  assert.match(PROVIDER_COPY.zh.deleteProviderBody('DeepSeek', 3), /DeepSeek/);
  assert.match(PROVIDER_COPY.zh.deleteProviderBody('DeepSeek', 3), /3 个模型/);
  assert.match(PROVIDER_COPY.zh.deleteProviderBody('DeepSeek', 3), /不可恢复/);
  assert.equal(PROVIDER_COPY.zh.deleteProviderBody('DeepSeek', 0).includes('模型'), false);
  assert.match(PROVIDER_COPY.en.deleteProviderBody('DeepSeek', 3), /DeepSeek/);
  assert.match(PROVIDER_COPY.en.deleteProviderBody('DeepSeek', 3), /\b3\b/);
  assert.match(PROVIDER_COPY.en.deleteProviderBody('DeepSeek', 3), /cannot be undone/i);
});

test('presets only prefill protocol / baseUrl / levels and always keep the custom escape hatch', () => {
  const keys = PROVIDER_PRESETS.map((preset) => preset.key);
  for (const required of ['DeepSeek', 'OpenAI', 'Anthropic', 'custom']) assert.ok(keys.includes(required), required);
  for (const preset of PROVIDER_PRESETS) {
    assert.ok(preset.levels.length > 0, preset.key);
    assert.ok(['openai-completions', 'openai-responses', 'anthropic'].includes(preset.protocol), preset.key);
  }
  assert.equal(PROVIDER_PRESETS.find((preset) => preset.key === 'custom')?.baseUrl, '');
});

test('provider error codes map to localized copy and fall back to the server message', () => {
  assert.equal(providerErrorText('provider_name_conflict', 'raw', 'en'), PROVIDER_COPY.en.errProviderNameConflict);
  assert.equal(providerErrorText('unknown_code', 'server said no', 'zh'), 'server said no');
  assert.equal(providerErrorText('unknown_code', '', 'zh'), PROVIDER_COPY.zh.errFallback);
  assert.equal(providerErrorText('toString', '', 'en'), PROVIDER_COPY.en.errFallback);
});

test('groupModelsByProvider keeps provider order, assigns models and isolates unassigned legacy rows', () => {
  const providers = [provider({ id: 'p1', name: 'DeepSeek' }), provider({ id: 'p2', name: 'OpenAI' })];
  const models = [
    model('m1', 'deepseek-chat', { providerId: 'p2', providerName: 'OpenAI' }),
    model('m2', 'deepseek-reasoner', { providerId: 'p1', providerName: 'DeepSeek' }),
    model('m3', 'legacy-model', { providerId: null, provider: 'legacy' }),
  ];
  const groups = groupModelsByProvider(models, providers, '未归属服务商');
  assert.deepEqual(groups.map((group) => group.providerId), ['p1', 'p2', '']);
  assert.deepEqual(groups[0].models.map((row) => row.id), ['m2']);
  assert.deepEqual(groups[1].models.map((row) => row.id), ['m1']);
  assert.equal(groups[2].providerName, 'legacy');
  assert.deepEqual(groups[2].models.map((row) => row.id), ['m3']);
  // 历史记录的 providerId 存在但服务商已不在列表里时，也归到未归属组
  const stale = groupModelsByProvider([model('m6', 'gone', { providerId: 'p9', providerName: 'Gone' })], providers, '未归属服务商');
  assert.deepEqual(stale.map((group) => group.providerId), ['p1', 'p2', 'p9']);
  assert.equal(stale[2].providerName, 'Gone');
  assert.deepEqual(groupModelsByProvider([], providers, 'x').map((group) => group.models.length), [0, 0]);
  // 同一条历史记录不会被拆成两组
  const two = groupModelsByProvider(
    [model('m4', 'a', { providerId: null, provider: 'legacy' }), model('m5', 'b', { providerId: null, provider: 'legacy' })],
    [],
    '未归属服务商',
  );
  assert.equal(two.length, 1);
  assert.equal(two[0].models.length, 2);
});

test('routeModelGroups groups the routing dropdown by provider name and keeps model order', () => {
  const groups = routeModelGroups([
    model('m1', 'gpt-4o', { providerName: 'OpenAI' }),
    model('m2', 'deepseek-chat', { providerName: 'DeepSeek' }),
    model('m3', 'gpt-4o-mini', { providerName: 'OpenAI' }),
    model('m4', 'orphan-model'),
  ]);
  assert.deepEqual(groups.map((group) => group.provider), ['OpenAI', 'DeepSeek', '']);
  assert.deepEqual(groups[0].models.map((row) => row.name), ['gpt-4o', 'gpt-4o-mini']);
  assert.deepEqual(routeModelGroups([]), []);
});

test('probeState only reports observable probe facts', () => {
  assert.equal(probeState(provider({ probeStatus: 'ok' })), 'ok');
  assert.equal(probeState(provider({ probeStatus: 'error' })), 'error');
  assert.equal(probeState(provider({ probeStatus: 'never' })), 'never');
  assert.equal(probeState(provider({ probeStatus: 'weird-backend-value' })), 'never');
});

test('providerPayload is write-only for secrets: blank apiKey keeps the stored one', () => {
  const base = providerPayload(draft());
  assert.equal(base.name, 'DeepSeek');
  assert.equal(base.providerKey, 'DeepSeek');
  assert.equal(base.protocol, 'openai-completions');
  assert.equal(base.baseUrl, 'https://api.deepseek.com/v1');
  assert.equal(base.enabled, true);
  assert.equal('apiKey' in base, false);
  assert.equal('clearApiKey' in base, false);
  // 没有请求头时提交空对象：整体覆盖语义下这才表示「全删」，省略该键等于不动服务端已存的那份。
  assert.deepEqual(base.customHeaders, {});

  const withKey = providerPayload(draft({ apiKey: '  sk-new  ' }));
  assert.equal(withKey.apiKey, 'sk-new');
  assert.equal('clearApiKey' in withKey, false);

  const cleared = providerPayload(draft({ clearApiKey: true }));
  assert.equal(cleared.clearApiKey, true);
  assert.equal('apiKey' in cleared, false);

  // 显式填了密钥时 clearApiKey 不再生效（否则服务端会同时收到写与清）。
  const both = providerPayload(draft({ apiKey: 'sk-x', clearApiKey: true }));
  assert.equal(both.apiKey, 'sk-x');
  assert.equal('clearApiKey' in both, false);

  assert.equal(providerPayload(draft({ name: '  ', providerKey: '   ' })).providerKey, 'custom');
});

test('deriveProviderKeyFromName turns provider names into stable English keys', () => {
  assert.equal(deriveProviderKeyFromName('my-provider'), 'my-provider');
  assert.equal(deriveProviderKeyFromName('My Provider'), 'My-Provider');
  assert.equal(deriveProviderKeyFromName('  DeepSeek 1  '), 'DeepSeek-1');
  assert.equal(deriveProviderKeyFromName('GLM-4.5'), 'GLM-4.5');
  assert.equal(deriveProviderKeyFromName('foo_bar.v1'), 'foo_bar.v1');
  assert.equal(deriveProviderKeyFromName('a / b'), 'a-b');
  assert.equal(deriveProviderKeyFromName('a---b'), 'a-b');
  assert.equal(deriveProviderKeyFromName('-foo-'), 'foo');
  assert.equal(deriveProviderKeyFromName('   '), 'custom');
  assert.equal(deriveProviderKeyFromName(''), 'custom');
  assert.equal(deriveProviderKeyFromName('我的服务商'), 'custom');
  assert.equal(deriveProviderKeyFromName('..'), 'custom');
  assert.equal(deriveProviderKeyFromName('智谱 GLM'), 'GLM');
});

test('ProviderDialog auto-follows the name for custom providers and stops on manual edit or preset switch', () => {
  const dialog = readModels('ProviderDialog.tsx');
  assert.equal(dialog.includes('deriveProviderKeyFromName(name)'), true);
  assert.equal(dialog.includes('deriveProviderKeyFromName(draft.name)'), true);
  assert.equal(dialog.includes("setFollowName(mode === 'create');"), true);
  assert.equal(dialog.includes('setFollowName(isCustom);'), true);
  assert.equal(dialog.includes("mode === 'create' && followName"), true);
  assert.equal(dialog.includes('setFollowName(false);'), true);
  assert.equal(dialog.includes("value={followName ? 'custom' : draft.providerKey}"), true);
});

test('provider record headers are a masked dict, exactly like model records', () => {
  const rows = providerHeaderRows(
    provider({ customHeaderNames: ['X-Org', 'X-Empty'], customHeadersMasked: { 'X-Org': 'acm*' } }),
  );
  assert.deepEqual(rows, [
    { key: 'X-Org', maskedValue: 'acm*' },
    { key: 'X-Empty', maskedValue: '••••' },
  ]);
  // 只有掩码 map（没有名字数组）也能还原
  assert.deepEqual(providerHeaderRows(provider({ customHeaderNames: [], customHeadersMasked: { 'X-A': 'ab*' } })), [
    { key: 'X-A', maskedValue: 'ab*' },
  ]);
  assert.deepEqual(providerHeaderRows(provider({})), []);
});

test('provider drafts keep the "blank means reuse" semantics while posting a header dict', () => {
  const payload = providerPayload(
    draft({
      customHeaders: [
        { id: 'h1', key: 'X-Keep', value: '', maskedValue: '••••' },
        { id: 'h2', key: 'X-New', value: 'v2' },
      ],
    }),
  );
  assert.deepEqual(payload.customHeaders, { 'X-Keep': '', 'X-New': 'v2' });
  assert.equal(Array.isArray(payload.customHeaders), false);
});

test('providerPayload drops blank and duplicate custom headers', () => {
  const withHeaders = providerPayload(
    draft({
      customHeaders: [
        { id: 'h1', key: 'X-Org', value: 'acme' },
        { id: 'h2', key: ' x-org ', value: 'other' },
        { id: 'h3', key: 'X-Empty', value: '' },
        { id: 'h4', key: '  ', value: '  ' },
      ],
    }),
  );
  // 空键的行不提交；重复键（忽略大小写）只留第一条；空白新行（没有已存掩码值）不提交。
  assert.deepEqual(withHeaders.customHeaders, { 'X-Org': 'acme' });

  // 已存但本次没重填的行带空值提交：服务端据此沿用同名已存值（只提交没重填的键 = 删掉它们）。
  const masked = providerPayload(
    draft({ customHeaders: [{ id: 'h5', key: 'X-Masked', value: '', maskedValue: '••••' }] }),
  );
  assert.deepEqual(masked.customHeaders, { 'X-Masked': '' });
});

test('validateProviderDraft checks name, base url and custom headers before saving', () => {
  const copy = VALIDATION_COPY;
  assert.equal(validateProviderDraft(draft(), copy), null);
  assert.deepEqual(validateProviderDraft(draft({ name: '  ' }), copy), {
    message: copy.errProviderName,
    fieldId: 'pvdr-name',
  });
  for (const badUrl of ['', 'api.deepseek.com', 'ftp://x', 'localhost:8000']) {
    assert.deepEqual(validateProviderDraft(draft({ baseUrl: badUrl }), copy), {
      message: copy.errBaseUrl,
      fieldId: 'pvdr-base-url',
    });
  }
  assert.equal(validateProviderDraft(draft({ baseUrl: 'http://127.0.0.1:8000' }), copy), null);
  assert.deepEqual(
    validateProviderDraft(draft({ customHeaders: [{ id: 'h1', key: 'bad key', value: 'v' }] }), copy),
    { message: copy.errHeaderKey('bad key'), fieldId: 'pvdr-hdr-key-h1' },
  );
  assert.deepEqual(
    validateProviderDraft(
      draft({
        customHeaders: [
          { id: 'h1', key: 'X-Org', value: 'a' },
          { id: 'h2', key: 'x-org', value: 'b' },
        ],
      }),
      copy,
    ),
    { message: copy.errHeaderDuplicate('x-org'), fieldId: 'pvdr-hdr-key-h2' },
  );
  assert.deepEqual(
    validateProviderDraft(draft({ customHeaders: [{ id: 'h9', key: 'X-Org', value: '' }] }), copy),
    { message: copy.errHeaderValue('X-Org'), fieldId: 'pvdr-hdr-val-h9' },
  );
  // 已存脱敏值的行留空即沿用服务端原值，不算缺值
  assert.equal(
    validateProviderDraft(
      draft({ customHeaders: [{ id: 'h9', key: 'X-Org', value: '', maskedValue: '••••' }] }),
      copy,
    ),
    null,
  );
});

test('provider write routes match the contract and provider delete confirms model cascade', () => {
  const apiSrc = readModels('ProviderApi.ts');
  assert.match(apiSrc, /'\/api\/v1\/ai\/providers'\s*,/);
  assert.match(apiSrc, /'\/api\/v1\/ai\/providers\/' \+ encodeURIComponent\(/);
  assert.match(apiSrc, /'\/test',/);
  assert.match(apiSrc, /'\/fetch-models'\s*,/);
  assert.match(apiSrc, /'\/api\/v1\/ai\/providers\/' \+ encodeURIComponent\(providerId\) \+ '\/models\/batch'/);
  // 模型写操作仍走 /api/v1/ai/models，且只带 providerId（不带 baseUrl / apiKey / vendor / customHeaders）。
  assert.match(apiSrc, /'\/api\/v1\/ai\/models'\s*,/);
  const payloadSrc = apiSrc.slice(apiSrc.indexOf('export function providerModelPayload'));
  const payloadBody = payloadSrc.slice(0, payloadSrc.indexOf('export interface ModelFieldFailure'));
  assert.match(payloadBody, /providerId,/);
  for (const leaked of ['baseUrl', 'apiKey', 'vendor', 'customHeaders']) {
    assert.equal(payloadBody.includes(leaked), false, 'model payload must not carry ' + leaked);
  }

  const paneSrc = readModels('ModelConfigPane.tsx');
  // 删除服务商改为级联删除其下模型（后端同一写锁内完成，前端确认弹窗预告规模）：
  // 不再按 modelCount 拦下或禁用确认按钮，删除仍必须先过确认弹窗。
  assert.equal(paneSrc.includes('confirm.provider.modelCount > 0'), false, '删除服务商不再被 modelCount 拦下');
  assert.equal(paneSrc.includes('confirmBlocked'), false, '确认按钮不再因名下有模型而禁用');
  assert.match(paneSrc, /copy\.deleteProviderBody\(\s*confirm\.provider\.name,\s*confirm\.provider\.modelCount \|\| 0,?\s*\)/);
  assert.equal(paneSrc.includes('复制模型'), false, 'MR2 不做「复制模型」');
});

test('models pane renders provider cards, the unassigned group, module routing and both dialogs', () => {
  const paneSrc = readModels('ModelConfigPane.tsx');
  assert.match(paneSrc, /<ProviderCard/);
  assert.match(paneSrc, /className="mcfg-pvdr-list"/);
  assert.match(paneSrc, /mcfg-pvdr is-off mcfg-pvdr--orphan/);
  assert.match(paneSrc, /<ModelConfigRoutingPanel/);
  assert.match(paneSrc, /<ProviderDialog/);
  assert.match(paneSrc, /<ProviderAddModelsDialog/);
  assert.match(paneSrc, /<ToastHost items=\{toasts\}/);
  assert.match(paneSrc, /<Slot id="settings.section" contextData=\{\{\s*scope:\s*['"]models['"]\s*\}\} \/>/);
  assert.equal(paneSrc.includes('export function ModelConfigPane'), true);

  const cardSrc = readModels('ProviderCard.tsx');
  assert.match(cardSrc, /data-provider-id=\{provider\.id\}/);
  assert.match(cardSrc, /aria-expanded=\{expanded\}/);
  assert.match(cardSrc, /<ProviderModelRow/);
  assert.match(cardSrc, /probeState\(provider\)/);

  const rowSrc = readModels('ProviderModelRow.tsx');
  assert.match(rowSrc, /aria-expanded=\{expanded\}/);
  // WHTEST-1430：prettier 统一双引号后断言改引号无关（form 区块接线语义不变）。
  assert.match(rowSrc, /aria-controls=\{fieldId\(['"]form['"]\)\}/);
  assert.match(rowSrc, /copy\.runtimeLegend/);
  assert.match(rowSrc, /<ModelConfigLevelPicker/);

  const addSrc = readModels('ProviderAddModelsDialog.tsx');
  assert.match(addSrc, /<AppDialog/);
  const dialogSrc = readModels('ProviderDialog.tsx');
  assert.match(dialogSrc, /<AppDialog/);
  assert.match(dialogSrc, /mode === 'create'/);
  assert.match(dialogSrc, /validateProviderDraft\(/);

  const routingSrc = readModels('ModelConfigRoutingPanel.tsx');
  // antd Select 分组选项：label 是服务商展示名（WHTEST-1230），组内仍按模型名。
  assert.match(routingSrc, /label: group\.provider \? providerKeyLabel\(group\.provider, language\) : fallbackLabel,/);
  assert.match(routingSrc, /options: group\.models\.map\(\(model\) => \(\{/);
  // 选项取值：名称唯一时是模型名，同名模型并存时是记录 ID（WHTEST-1242，规则见 ProviderPool.routingModelValue）。
  assert.match(routingSrc, /value: routingModelValue\(model, options\),/);
  assert.match(routingSrc, /copy\.routingTitle/);
  assert.equal(routingSrc.includes('按模块分配模型'), false, 'routing copy must come from PROVIDER_COPY');
});

test('models pane css defines the provider card / model row / remote picker blocks', () => {
  const css = readModels('ModelConfigPane.css');
  for (const selector of [
    '.mcfg-pvdr-list',
    '.mcfg-pvdr--orphan',
    '.mcfg-pvdr-probe.is-ok',
    '.mcfg-rows',
    '.mcfg-row-form',
    '.mcfg-row-grid',
    '.mcfg-remote-grid',
    '.mcfg-remote-item.is-on',
    '.mcfg-chip-row',
  ]) {
    assert.ok(css.includes(selector), 'missing css block ' + selector);
  }
  assert.equal(/--wt-|--brand-/.test(css), false, 'no design-package tokens');
});

const CATALOG_HIT: ModelCatalogRecommendation = {
  found: true,
  source: 'models.dev',
  catalogReady: true,
  matchedModelId: 'deepseek-chat',
  modelType: 'chat',
  contextWindow: '128K',
  maxOutput: 8192,
  supportsVision: false,
  supportsTools: true,
  reasoning: true,
  reasoningLevels: ['off', 'low', 'medium', 'high'],
  defaultReasoningLevel: 'medium',
};
const CATALOG_MISS = { found: false as const, source: 'models.dev', catalogReady: true };

test('批量添加模型：models.dev 命中用推荐覆盖预设，未命中原样回落预设（WHTEST-1015）', () => {
  const preset = {
    contextWindow: '64K',
    reasoningLevels: ['think'],
    defaultReasoningLevel: 'think',
    supportsTools: false,
  };
  // 未命中 / 目录未就绪：预设一字不改。
  assert.deepEqual(catalogBatchDefaults(CATALOG_MISS, preset, CATALOG_RULES), preset);
  assert.deepEqual(catalogBatchDefaults({ ...CATALOG_MISS, catalogReady: false }, preset, CATALOG_RULES), preset);
  // 没有预设又未命中：不带任何默认值（交给服务端缺省），不凭空造参数。
  assert.deepEqual(catalogBatchDefaults(CATALOG_MISS, undefined, CATALOG_RULES), {});
  // 命中：上下文 / 档位 / 能力按推荐，键与批量接口的 defaults 一致；推荐值等于服务端缺省（8192）的字段不必带。
  assert.deepEqual(catalogBatchDefaults(CATALOG_HIT, preset, CATALOG_RULES), {
    modelType: 'chat',
    contextWindow: '128K',
    reasoningLevels: ['off', 'low', 'medium', 'high'],
    defaultReasoningLevel: 'medium',
    supportsVision: false,
    supportsTools: true,
  });
  // 推荐的输出上限不是缺省值：带上，按推荐建。
  const bigger = catalogBatchDefaults({ ...CATALOG_HIT, maxOutput: 32768 }, preset, CATALOG_RULES);
  assert.equal(bigger.maxOutput, 32768);
  assert.equal(bigger.contextWindow, '128K');
  // 预设自带输出上限、目录没给推荐：保留管理员预设的数，不替他改成缺省值。
  const kept = catalogBatchDefaults(
    { ...CATALOG_HIT, maxOutput: null },
    { contextWindow: '32K', maxOutput: 4096 },
    CATALOG_RULES,
  );
  assert.equal(kept.maxOutput, 4096);
  assert.equal(kept.contextWindow, '128K', '目录给了推荐的字段仍然覆盖');
  // 向量模型：按向量建，不带动对话才有的档位 / 能力。
  assert.deepEqual(
    catalogBatchDefaults(
      { ...CATALOG_HIT, modelType: 'embedding', contextWindow: '8K', maxOutput: null, supportsTools: false },
      { contextWindow: '64K', reasoningLevels: ['think'], defaultReasoningLevel: 'think' },
      CATALOG_RULES,
    ),
    { modelType: 'embedding', contextWindow: '8K', supportsVision: false, supportsTools: false },
  );
});

test('批量添加按默认值分组：同一次批量请求只带一套 defaults，组内保持选择顺序', () => {
  const a = { contextWindow: '128K' };
  const groups = groupByDefaults(['m1', 'm2', 'm3', 'm4'], (id) =>
    id === 'm1' || id === 'm3' || id === 'm4' ? a : undefined,
  );
  assert.deepEqual(groups, [
    { defaults: a, modelIds: ['m1', 'm3', 'm4'] },
    { defaults: undefined, modelIds: ['m2'] },
  ]);
  // 键序不同但内容相同 → 同一组；档位顺序不同 → 不同组（顺序对用户可见）。
  assert.equal(
    groupByDefaults(['x', 'y'], (id) =>
      id === 'x' ? { reasoningLevels: ['low', 'high'] } : { reasoningLevels: ['low', 'high'] },
    ).length,
    1,
  );
  assert.equal(
    groupByDefaults(['x', 'y'], (id) =>
      id === 'x' ? { reasoningLevels: ['low', 'high'] } : { reasoningLevels: ['high', 'low'] },
    ).length,
    2,
  );
});

test('页面接线：新建服务商与添加模型都先按目录分组再批量写；模型行可一键应用推荐值', () => {
  const pane = readModels('ModelConfigPane.tsx');
  // WHTEST-1430：prettier 把多参调用折成每参一行（尾逗号），断言改换行稳健。
  assert.match(pane, /await resolveBatchGroups\(\s*selectedModelIds,\s*draft\.providerKey,\s*presetDefaults\(draft\.providerKey\),?\s*\)/);
  assert.match(pane, /await resolveBatchGroups\(\s*modelIds,\s*providerKey,\s*presetDefaults\(providerKey\),?\s*\)/);
  // WHTEST-1430：prettier 折参后改换行稳健（第二批起逐组追加写入的语义不变）。
  assert.match(pane, /for \(const group of groups\.slice\(1\)\) \{\s*const part = await addProviderModels\(\s*result\.provider\.id,\s*group\.modelIds,\s*group\.defaults,?\s*\)/);
  const api = readModels('ProviderApi.ts');
  assert.match(api, /lookupModelCatalog\(modelId, providerKey\), CATALOG_LOOKUP_TIMEOUT_MS\)/);
  assert.match(api, /modelType\?: 'chat' \| 'embedding';/);
  // 两个批量入口都告诉管理员默认值从哪来。
  assert.match(readModels('ProviderAddModelsDialog.tsx'), /\{copy\.catalogDefaultsHint\}/);
  assert.match(readModels('ProviderDialog.tsx'), /\{copy\.catalogDefaultsHint\}/);
});

test('模型行：目录推荐可一键应用；向量模型运行时标题不含「步数」（WHTEST-1051）；步数上下限镜像 ModelConfigLimits', () => {
  const row = readModels('ProviderModelRow.tsx');
  // WHTEST-1430：prettier 把多参调用折成每参一行（尾逗号），断言改换行稳健。
  assert.match(row, /useModelCatalogLookup\(\s*expanded,\s*draft\.modelId,\s*provider\.providerKey,?\s*\)/);
  assert.match(row, /buildCatalogPatch\(draft, rec\)/);
  assert.match(row, /hasCatalogDifferences\(draft, catalogRec\)/);
  assert.match(
    row,
    /\{canEdit && catalogHasDiff \? \(\s*<button\s+type="button"\s+className="mcfg-catalog-apply"\s+onClick=\{applyCatalogRecommendation\}\s*>/,
  );
  assert.match(row, /\{isChat \? copy\.runtimeLegend : copy\.runtimeLegendEmbedding\}/);
  assert.match(row, /min=\{MIN_MODEL_MAX_ITERS\}/);
  assert.match(row, /max=\{MAX_MODEL_MAX_ITERS\}/);
  // WHTEST-1430：单参调用同样可能被折行（尾逗号），断言改换行稳健。
  assert.match(row, /placeholder=\{copy\.maxItersPlaceholder\(\s*DEFAULT_MODEL_MAX_ITERS,?\s*\)\}/);
  const copyZh = readModels('ProviderCopy.ts');
  assert.match(copyZh, /runtimeLegendEmbedding: '超时与并发',/);
  assert.match(copyZh, /runtimeLegendEmbedding: 'Timeout & concurrency',/);
});
