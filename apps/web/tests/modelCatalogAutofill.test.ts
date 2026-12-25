import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  buildCatalogPatch,
  exceedsRecommendedMaxOutput,
  hasCatalogDifferences,
  suggestDefaultModelName,
  summarizeCatalogRecommendation,
  type CatalogDraftSlice,
  type CatalogTrackedField,
  type ModelCatalogRecommendation,
} from '../src/pages/settings/panes/models/ModelConfigLimits.ts';
import { MODEL_EDITOR_COPY } from '../src/pages/settings/panes/models/ModelConfigEditorCopy.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function baseDraft(overrides: Partial<CatalogDraftSlice> = {}): CatalogDraftSlice {
  return {
    contextWindow: '128K',
    maxOutput: '8192',
    modelType: 'chat',
    supportsVision: false,
    supportsTools: true,
    reasoningLevels: ['off', 'low', 'medium', 'high'],
    defaultReasoningLevel: 'low',
    fallbackEnabled: false,
    fallbackModel: '',
    ...overrides,
  };
}

const QWEN4_REC: ModelCatalogRecommendation = {
  found: true,
  source: 'models.dev',
  catalogReady: true,
  matchedModelId: 'qwen4-max',
  canonicalModelId: 'alibaba/qwen4-max',
  matchedProvider: 'alibaba',
  name: 'Qwen4 Max',
  modelType: 'chat',
  contextWindow: '1M',
  contextTokens: 1_000_000,
  maxOutput: 262_144,
  supportsVision: true,
  supportsTools: true,
  reasoning: true,
  reasoningLevels: ['off', 'low', 'high', 'xhigh'],
  defaultReasoningLevel: 'high',
};

test('create mode auto-fill populates untouched fields and preserves user-edited fields', () => {
  const untouched = new Set<CatalogTrackedField>();
  const full = buildCatalogPatch(baseDraft(), QWEN4_REC, untouched);
  assert.deepEqual(full.patch, {
    contextWindow: '1M',
    maxOutput: '262144',
    supportsVision: true,
    reasoningLevels: ['off', 'low', 'high', 'xhigh'],
    defaultReasoningLevel: 'high',
  });
  assert.deepEqual(full.appliedFields, ['contextWindow', 'maxOutput', 'supportsVision', 'reasoningLevels']);

  // 用户手动修改过 maxOutput 后，新建态自动填充不得覆盖 maxOutput，但其余未改字段仍自动填充
  const touched = new Set<CatalogTrackedField>(['maxOutput']);
  const partial = buildCatalogPatch(baseDraft({ maxOutput: '128000' }), QWEN4_REC, touched);
  assert.equal('maxOutput' in partial.patch, false);
  assert.equal(partial.patch.contextWindow, '1M');
  assert.equal(partial.patch.supportsVision, true);
  assert.deepEqual(partial.patch.reasoningLevels, ['off', 'low', 'high', 'xhigh']);

  // 用户主动点击「应用推荐值」（不传 touched）时覆盖全部差异字段
  const applied = buildCatalogPatch(baseDraft({ maxOutput: '128000' }), QWEN4_REC);
  assert.equal(applied.patch.maxOutput, '262144');
});

test('hasCatalogDifferences treats equivalent token shorthand as matching and detects real diffs', () => {
  const matching = baseDraft({
    contextWindow: '1m', // 等价于 1M
    maxOutput: '262144',
    supportsVision: true,
    supportsTools: true,
    reasoningLevels: ['off', 'low', 'high', 'xhigh'],
    defaultReasoningLevel: 'high',
  });
  assert.equal(hasCatalogDifferences(matching, QWEN4_REC), false);

  const different = baseDraft({
    contextWindow: '1m',
    maxOutput: '128K',
    supportsVision: true,
    supportsTools: true,
    reasoningLevels: ['off', 'low', 'high', 'xhigh'],
    defaultReasoningLevel: 'high',
  });
  assert.equal(hasCatalogDifferences(different, QWEN4_REC), true);
});

test('embedding recommendation switches modelType and clears chat-only capabilities', () => {
  const embRec: ModelCatalogRecommendation = {
    found: true,
    source: 'models.dev',
    catalogReady: true,
    matchedModelId: 'gemini-embedding-001',
    modelType: 'embedding',
    contextWindow: '2048',
    contextTokens: 2048,
    maxOutput: 768,
    supportsVision: false,
    supportsTools: false,
    reasoning: false,
    reasoningLevels: [],
    defaultReasoningLevel: null,
  };
  const res = buildCatalogPatch(baseDraft({ supportsVision: true, fallbackEnabled: true, fallbackModel: 'b1' }), embRec);
  assert.equal(res.patch.modelType, 'embedding');
  assert.equal(res.patch.contextWindow, '2048');
  assert.equal(res.patch.supportsVision, false);
  assert.equal(res.patch.supportsTools, false);
  assert.deepEqual(res.patch.reasoningLevels, []);
  assert.equal(res.patch.defaultReasoningLevel, '');
  assert.equal(res.patch.fallbackEnabled, false);
  assert.equal(res.patch.fallbackModel, '');
});

test('catalog summary and editor copy remain symmetric across zh and en', () => {
  const zhSummary = summarizeCatalogRecommendation(QWEN4_REC, {
    contextSuffix: MODEL_EDITOR_COPY.zh.catalogContextSuffix,
    outputSuffix: MODEL_EDITOR_COPY.zh.catalogOutputSuffix,
    visionTag: MODEL_EDITOR_COPY.zh.catalogVisionTag,
    toolsTag: MODEL_EDITOR_COPY.zh.catalogToolsTag,
    reasoningTag: MODEL_EDITOR_COPY.zh.catalogReasoningTag,
    embeddingTag: MODEL_EDITOR_COPY.zh.catalogEmbeddingTag,
  });
  const enSummary = summarizeCatalogRecommendation(QWEN4_REC, {
    contextSuffix: MODEL_EDITOR_COPY.en.catalogContextSuffix,
    outputSuffix: MODEL_EDITOR_COPY.en.catalogOutputSuffix,
    visionTag: MODEL_EDITOR_COPY.en.catalogVisionTag,
    toolsTag: MODEL_EDITOR_COPY.en.catalogToolsTag,
    reasoningTag: MODEL_EDITOR_COPY.en.catalogReasoningTag,
    embeddingTag: MODEL_EDITOR_COPY.en.catalogEmbeddingTag,
  });
  assert.equal(zhSummary, '1M 上下文 · 262144 输出 · 视觉 · 工具 · 推理');
  assert.equal(enSummary, '1M context · 262144 output · vision · tools · reasoning');

  assert.deepEqual(Object.keys(MODEL_EDITOR_COPY.zh).sort(), Object.keys(MODEL_EDITOR_COPY.en).sort());

  const editorSrc = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/models/ModelConfigEditor.tsx'),
    'utf-8',
  );
  assert.match(editorSrc, /useModelCatalogLookup/);
  assert.match(editorSrc, /buildCatalogPatch/);
  assert.match(editorSrc, /touchedFieldsRef/);
  assert.match(editorSrc, /applyCatalogRecommendation/);
  assert.match(editorSrc, /autoFilledFields/);
  assert.match(editorSrc, /data-autofilled/);
  // 「应用推荐值」按钮常驻：提示条只随推荐规格可用性出现，按钮无条件渲染、不再随 catalogHasDiff 消失。
  assert.match(editorSrc, /const showCatalogHint = Boolean\(catalogRec && catalogSummary\)/);
  assert.match(editorSrc, /<button type="button" className="mcfg-catalog-apply" onClick=\{applyCatalogRecommendation\}>/);
  assert.doesNotMatch(editorSrc, /catalogHasDiff \? \(\s*<button/);

  const cssSrc = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/models/ModelConfigPane.css'),
    'utf-8',
  );
  assert.match(cssSrc, /\.is-autofilled/);
  assert.match(cssSrc, /prefers-reduced-motion: no-preference/);
});

test('suggestDefaultModelName derives unique readable defaults and respects priority order', () => {
  // Initial create state with default provider
  assert.equal(suggestDefaultModelName({ provider: 'DeepSeek', existingNames: [] }), 'DeepSeek');
  // Case-insensitive deduplication appends incrementing suffix
  assert.equal(
    suggestDefaultModelName({ provider: 'DeepSeek', existingNames: ['deepseek', 'DeepSeek 2'] }),
    'DeepSeek 3',
  );
  // Model ID overrides provider and strips vendor/namespace prefix
  assert.equal(
    suggestDefaultModelName({
      provider: 'OpenRouter',
      modelId: 'alibaba/qwen4-max',
      existingNames: ['OpenRouter'],
    }),
    'qwen4-max',
  );
  assert.equal(
    suggestDefaultModelName({
      provider: 'OpenRouter',
      modelId: 'openai/gpt-4o',
      existingNames: ['gpt-4o'],
    }),
    'gpt-4o 2',
  );
  // Catalog display name takes top priority when available
  assert.equal(
    suggestDefaultModelName({
      provider: 'Alibaba',
      modelId: 'alibaba/qwen4-max',
      catalogName: 'Qwen4 Max',
      existingNames: ['qwen4-max'],
    }),
    'Qwen4 Max',
  );
  // Empty inputs fall back cleanly to bilingual fallback label
  assert.equal(
    suggestDefaultModelName({
      provider: '',
      modelId: '',
      existingNames: ['新模型'],
      fallbackBase: MODEL_EDITOR_COPY.zh.defaultModelNameFallback,
    }),
    '新模型 2',
  );
  assert.equal(
    suggestDefaultModelName({
      provider: '',
      modelId: '',
      existingNames: [],
      fallbackBase: MODEL_EDITOR_COPY.en.defaultModelNameFallback,
    }),
    'New Model',
  );

  // Editor wires initial seeding + user-touch guard so manual edits are never overwritten
  const editorSrc = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/models/ModelConfigEditor.tsx'),
    'utf-8',
  );
  assert.match(editorSrc, /suggestDefaultModelName/);
  assert.match(editorSrc, /nameTouchedRef/);
});

test('WHTEST-816: model pool flags chat models whose maxOutput exceeds the models.dev recommendation without clamping', () => {
  // Configured value above the recommendation -> flagged with both numbers for the card copy
  assert.deepEqual(
    exceedsRecommendedMaxOutput({ modelType: 'chat', maxOutput: 65_536, recommendedMaxOutput: 16_384 }),
    { configured: 65_536, recommended: 16_384 },
  );
  // Equal or below the recommendation -> no warning
  assert.equal(
    exceedsRecommendedMaxOutput({ modelType: 'chat', maxOutput: 16_384, recommendedMaxOutput: 16_384 }),
    null,
  );
  assert.equal(
    exceedsRecommendedMaxOutput({ modelType: 'chat', maxOutput: 8_192, recommendedMaxOutput: 16_384 }),
    null,
  );
  // Catalog miss (no recommendation on the record) -> never guess, never warn
  assert.equal(exceedsRecommendedMaxOutput({ modelType: 'chat', maxOutput: 65_536 }), null);
  assert.equal(
    exceedsRecommendedMaxOutput({ modelType: 'chat', maxOutput: 65_536, recommendedMaxOutput: null }),
    null,
  );
  // Embedding models do not carry a runtime maxOutput -> no warning
  assert.equal(
    exceedsRecommendedMaxOutput({ modelType: 'embedding', maxOutput: 65_536, recommendedMaxOutput: 16_384 }),
    null,
  );
  // Missing / non-positive configured value -> no warning
  assert.equal(
    exceedsRecommendedMaxOutput({ modelType: 'chat', maxOutput: undefined, recommendedMaxOutput: 16_384 }),
    null,
  );
  assert.equal(exceedsRecommendedMaxOutput({ modelType: 'chat', maxOutput: 0, recommendedMaxOutput: 16_384 }), null);

  // The model row renders the warning through the shared callout + a tag; copy lives in the bilingual dictionary
  // (服务商卡片 → 模型行视图：收起态一个「配置 > 推荐」标签，展开态一条可读的提示，token-only styles)
  const rowSrc = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/models/ProviderModelRow.tsx'), 'utf-8');
  assert.match(rowSrc, /exceedsRecommendedMaxOutput\(model\)/);
  assert.match(rowSrc, /callout callout--warning mcfg-overflow-warning/);
  // WHTEST-1430：prettier 折行后提示标签仍按 className + title 钉住（折叠容忍）。
  assert.match(rowSrc, /className="tag tag--warning"\s+title=\{copy\.maxOutputHint\(\s*formatMaxOutputTokens\(overflow\.recommended\),?\s*\)\}/);
  const copySrc = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/models/ProviderCopy.ts'), 'utf-8');
  assert.match(copySrc, /maxOutputOverflow: \(configured, recommended\) =>/);
  assert.equal(copySrc.split('maxOutputOverflow: (configured, recommended) =>').length - 1, 2, '中英各一份');
});
