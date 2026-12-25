import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  ONBOARDING_GUIDES,
  LLM_MODEL_DIALOG_ORDER,
  LLM_MODEL_STEP,
  ONBOARDING_ENTER_STEPS,
  ONBOARDING_MODEL_CONFIG_PATH,
  ONBOARDING_PROJECT_CREATED_EVENT,
  ONBOARDING_PROJECT_TAB_EVENT,
  ONBOARDING_PROJECT_TABS,
  ONBOARDING_PROJECTS_PATH,
  ONBOARDING_QUICKCHAT_CONFIG_PATH,
  ONBOARDING_QUICKCHAT_MODE_EVENT,
  ONBOARDING_QUICKCHAT_SAVED_EVENT,
  ONBOARDING_QUICKCHAT_SAVE_REQUEST_EVENT,
  ONBOARDING_SPOTLIGHT_RING_CLASS,
  ONBOARDING_TARGETS,
  PROJECT_CREATION_STEP,
  PROJECT_GUIDE_ORDER,
  QUICKCHAT_ENTRY_STEP,
  QUICKCHAT_GUIDE_ORDER,
  applyGuideOutcome,
  canUseOnboardingForAccount,
  chooseOnboardingPersona,
  countCompletedOnboardingGuides,
  filterAvailableOnboardingGuides,
  getOnboardingGuideMeta,
  guideIdFromStage,
  hasEnabledModel,
  initialLlmModelStep,
  initialProjectStep,
  initialQuickchatStep,
  isDialogStep,
  isLlmModelResolved,
  isProjectCreationResolved,
  isProjectDialogStep,
  isProjectStep,
  isProjectTabStep,
  isQuickchatEntryResolved,
  isQuickchatStep,
  llmModelGuideOrder,
  markOnboardingStep,
  nextDialogStep,
  nextFullFlowGuide,
  nextProjectStep,
  normalizeOnboardingPath,
  normalizeOnboardingPrefs,
  ONBOARDING_SELECT_EVENT,
  isOnboardingEnterStep,
  onboardingEnterAdvance,
  onboardingProjectTabForStep,
  onboardingSelectAdvance,
  onboardingSkipAdvance,
  onboardingStepTarget,
  onboardingTargetClickAdvances,
  parseOnboardingProjectTabDetail,
  parseOnboardingSelectDetail,
  projectGuideOrder,
  quickchatGuideOrder,
  resolveAutoOnboardingEntry,
  resolveFullFlowStartGuide,
  resolveOnboardingEntry,
  resolveOnboardingGuideStatus,
} from '../src/host/onboarding/onboarding.ts';
import { ONBOARDING_COPY } from '../src/host/onboarding/onboardingCopy.ts';
import { PALETTE_COPY } from '../src/host/CommandPalette.copy.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function readText(relPath: string): string {
  return fs.readFileSync(path.join(webSrc, relPath), 'utf8');
}

function collectKeys(value: unknown, prefix = ''): string[] {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return [prefix];
  }
  return Object.keys(value as Record<string, unknown>)
    .sort()
    .flatMap((key) =>
      collectKeys((value as Record<string, unknown>)[key], prefix ? `${prefix}.${key}` : key),
    );
}

test('normalizeOnboardingPrefs keeps valid choices/steps, migrates legacy llmModel, and drops invalid data', () => {
  assert.deepEqual(normalizeOnboardingPrefs(null), { version: 1, steps: {} });
  assert.deepEqual(normalizeOnboardingPrefs('broken'), { version: 1, steps: {} });
  assert.deepEqual(normalizeOnboardingPrefs([1, 2]), { version: 1, steps: {} });

  assert.deepEqual(
    normalizeOnboardingPrefs({
      version: 99,
      choice: 'unknown',
      steps: { llmModel: 'invalid', embedding: 'skipped' },
    }),
    { version: 1, steps: { embedding: 'skipped' } },
  );

  assert.deepEqual(
    normalizeOnboardingPrefs({
      version: 1,
      choice: 'novice',
      steps: { llmModel: 'completed' },
    }),
    { version: 1, choice: 'novice', steps: { llmModel: 'completed' } },
  );
  assert.deepEqual(
    normalizeOnboardingPrefs({
      version: 1,
      choice: 'novice',
      steps: { llmModel: 'completed', quickchatEntry: 'skipped' },
    }),
    {
      version: 1,
      choice: 'novice',
      steps: { llmModel: 'completed', quickchatEntry: 'skipped' },
    },
  );
  assert.equal(QUICKCHAT_ENTRY_STEP, 'quickchatEntry');
  assert.equal(isQuickchatEntryResolved({ steps: { quickchatEntry: 'completed' } }), true);
  assert.equal(isQuickchatEntryResolved({ steps: { quickchatEntry: 'skipped' } }), true);
  assert.equal(isQuickchatEntryResolved({ steps: { llmModel: 'completed' } }), false);
  assert.equal(isQuickchatEntryResolved(null), false);
  assert.deepEqual(
    normalizeOnboardingPrefs({ version: 1, choice: 'veteran' }),
    { version: 1, choice: 'veteran', steps: {} },
  );

  // 旧版把 llmModel 直接放在顶层：迁移进 steps，且已有 steps.llmModel 优先。
  assert.deepEqual(normalizeOnboardingPrefs({ llmModel: 'skipped' }), {
    version: 1,
    steps: { llmModel: 'skipped' },
  });
  assert.deepEqual(
    normalizeOnboardingPrefs({ steps: { llmModel: 'completed' }, llmModel: 'skipped' }),
    { version: 1, steps: { llmModel: 'completed' } },
  );
});

test('hasEnabledModel treats enabled !== false (including omitted enabled) as available', () => {
  assert.equal(hasEnabledModel(null), false);
  assert.equal(hasEnabledModel(undefined), false);
  assert.equal(hasEnabledModel([]), false);
  assert.equal(hasEnabledModel([{ enabled: false }]), false);
  assert.equal(hasEnabledModel([{ enabled: false }, { enabled: true }]), true);
  assert.equal(hasEnabledModel([{}]), true);
  assert.equal(hasEnabledModel([{ enabled: null }]), true);
});

test('resolveOnboardingEntry covers permission, chooser, novice, veteran, completion and old prefs', () => {
  const base = { canConfigureModels: true, hasAvailableModel: false };

  assert.equal(
    resolveOnboardingEntry({ ...base, rawPrefs: null, canConfigureModels: false }).kind,
    'hidden',
  );
  assert.equal(resolveOnboardingEntry({ ...base, rawPrefs: null }).kind, 'chooser');
  assert.equal(
    resolveOnboardingEntry({ ...base, rawPrefs: { choice: 'novice' } }).kind,
    'guide',
  );
  assert.equal(
    resolveOnboardingEntry({ ...base, rawPrefs: { choice: 'veteran' } }).kind,
    'hidden',
  );

  // 模型池已有可用模型时先静默记模型完成，再继续判断新手的快捷对话入口引导。
  const silentThenQuickchat = resolveOnboardingEntry({
    ...base,
    rawPrefs: { choice: 'novice', steps: {} },
    hasAvailableModel: true,
  });
  assert.equal(silentThenQuickchat.kind, 'guide');
  assert.equal(silentThenQuickchat.kind === 'guide' && silentThenQuickchat.stage, 'quickchat');
  assert.deepEqual(silentThenQuickchat.prefs, {
    version: 1,
    choice: 'novice',
    steps: { llmModel: 'completed' },
  });

  // 模型池已有可用模型时，无选择记录也不弹选择框，静默记完成。
  const silent = resolveOnboardingEntry({
    ...base,
    rawPrefs: null,
    hasAvailableModel: true,
  });
  assert.equal(silent.kind, 'completed-silently');
  assert.deepEqual(silent.prefs, { version: 1, steps: { llmModel: 'completed' } });

  for (const rawPrefs of [
    { version: 1, steps: { llmModel: 'completed' } },
    { version: 1, steps: { llmModel: 'skipped' } },
    { version: 1, choice: 'novice', steps: { llmModel: 'skipped' } },
    { llmModel: 'skipped' },
  ]) {
    assert.equal(
      resolveOnboardingEntry({ ...base, rawPrefs, hasAvailableModel: true }).kind,
      'hidden',
    );
    assert.equal(isLlmModelResolved(rawPrefs), true);
  }
  assert.equal(isLlmModelResolved({ choice: 'novice', steps: {} }), false);

  // 模型已完成、快捷对话入口未解决：仅新手继续快捷对话引导，老手 / 未选身份不打扰。
  const quickchatGuide = resolveOnboardingEntry({
    rawPrefs: { version: 1, choice: 'novice', steps: { llmModel: 'completed' } },
    hasAvailableModel: true,
    canConfigureModels: true,
  });
  assert.equal(quickchatGuide.kind, 'guide');
  assert.equal(quickchatGuide.kind === 'guide' && quickchatGuide.stage, 'quickchat');
  assert.deepEqual(quickchatGuide.prefs, {
    version: 1,
    choice: 'novice',
    steps: { llmModel: 'completed' },
  });
  for (const rawPrefs of [
    { version: 1, choice: 'veteran', steps: { llmModel: 'completed' } },
    { version: 1, steps: { llmModel: 'completed' } },
    { version: 1, choice: 'veteran', steps: { llmModel: 'completed', quickchatEntry: 'completed' } },
    { version: 1, steps: { llmModel: 'completed', quickchatEntry: 'completed' } },
    {
      version: 1,
      choice: 'novice',
      steps: { llmModel: 'completed', quickchatEntry: 'completed', projectCreation: 'completed' },
    },
    {
      version: 1,
      choice: 'novice',
      steps: { llmModel: 'completed', quickchatEntry: 'completed', projectCreation: 'skipped' },
    },
    { version: 1, choice: 'novice', steps: { llmModel: 'completed', quickchatEntry: 'skipped' } },
  ]) {
    const decision = resolveOnboardingEntry({
      rawPrefs,
      hasAvailableModel: true,
      canConfigureModels: true,
    });
    assert.equal(decision.kind, 'hidden');
  }
  // 模型与快捷对话都完成后，新手继续项目创建引导。
  const projectGuide = resolveOnboardingEntry({
    rawPrefs: {
      version: 1,
      choice: 'novice',
      steps: { llmModel: 'completed', quickchatEntry: 'completed' },
    },
    hasAvailableModel: true,
    canConfigureModels: true,
  });
  assert.equal(projectGuide.kind, 'guide');
  assert.equal(projectGuide.kind === 'guide' && projectGuide.stage, 'project');
  assert.deepEqual(projectGuide.prefs, {
    version: 1,
    choice: 'novice',
    steps: { llmModel: 'completed', quickchatEntry: 'completed' },
  });
  // 无模型配置权限时快捷对话引导也不弹出。
  assert.equal(
    resolveOnboardingEntry({
      rawPrefs: { version: 1, choice: 'novice', steps: { llmModel: 'completed' } },
      hasAvailableModel: true,
      canConfigureModels: false,
    }).kind,
    'hidden',
  );
});

test('choice state machine: novice restarts, veteran skips, re-selecting clears old llmModel states', () => {
  const novice = chooseOnboardingPersona(
    {
      version: 1,
      choice: 'veteran',
      steps: {
        llmModel: 'completed',
        quickchatEntry: 'completed',
        projectCreation: 'completed',
        embedding: 'skipped',
      },
    },
    'novice',
  );
  assert.deepEqual(novice, {
    version: 1,
    choice: 'novice',
    steps: { embedding: 'skipped' },
  });

  const veteran = chooseOnboardingPersona(
    {
      version: 1,
      choice: 'novice',
      steps: { llmModel: 'completed', quickchatEntry: 'skipped' },
    },
    'veteran',
  );
  assert.deepEqual(veteran, {
    version: 1,
    choice: 'veteran',
    steps: { llmModel: 'completed', quickchatEntry: 'skipped' },
  });

  const skipped = markOnboardingStep(
    { version: 1, choice: 'novice', steps: {} },
    LLM_MODEL_STEP,
    'skipped',
  );
  assert.deepEqual(skipped, {
    version: 1,
    choice: 'novice',
    steps: { llmModel: 'skipped' },
  });
  assert.equal(
    resolveOnboardingEntry({
      rawPrefs: skipped,
      hasAvailableModel: false,
      canConfigureModels: true,
    }).kind,
    'hidden',
  );

  // 通过「新手指引」重选新手：清掉 skipped 后可重新开始。
  const restarted = chooseOnboardingPersona(skipped, 'novice');
  assert.deepEqual(restarted.steps, {});
  assert.equal(
    resolveOnboardingEntry({
      rawPrefs: restarted,
      hasAvailableModel: false,
      canConfigureModels: true,
    }).kind,
    'guide',
  );

  const done = markOnboardingStep(restarted, LLM_MODEL_STEP, 'completed');
  assert.equal(done.steps.llmModel, 'completed');
});

test('guide path and target priority: models page starts at B; otherwise A -> B -> C -> D', () => {
  assert.equal(normalizeOnboardingPath('/app/settings/models?x=1#y'), '/settings/models');
  assert.equal(normalizeOnboardingPath('/settings/models/'), '/settings/models');
  assert.equal(normalizeOnboardingPath(''), '/');

  assert.equal(initialLlmModelStep('/settings/models'), 'entry');
  assert.equal(initialLlmModelStep('/app/settings/models?from=nav'), 'entry');
  assert.equal(initialLlmModelStep('/projects'), 'intro');

  assert.deepEqual(llmModelGuideOrder('/settings/models'), ['entry', 'create', 'done']);
  assert.deepEqual(llmModelGuideOrder('/projects'), ['intro', 'entry', 'create', 'done']);

  assert.equal(onboardingStepTarget('intro'), '[data-nav-group="ai"]');
  assert.equal(onboardingStepTarget('entry'), '[data-nav="settings-models"]');
  assert.equal(onboardingStepTarget('create'), '[data-onboarding="model-header-new-provider"]');
  assert.equal(onboardingStepTarget('done'), null);
  assert.equal(ONBOARDING_MODEL_CONFIG_PATH, '/settings/models');
  assert.equal(
    ONBOARDING_TARGETS.providerDialog,
    '[data-onboarding="provider-dialog-content"]',
  );
  assert.equal(ONBOARDING_TARGETS.searchTrigger, '[data-onboarding="header-search"]');
});

test('provider dialog steps follow the field order and map to provider dialog targets', () => {
  assert.deepEqual([...LLM_MODEL_DIALOG_ORDER], [
    'providerPreset',
    'providerName',
    'providerProtocol',
    'providerBaseUrl',
    'providerApiKey',
    'providerFetch',
    'providerModels',
    'providerSubmit',
  ]);
  assert.equal(ONBOARDING_TARGETS.providerPreset, '[data-onboarding="provider-preset"]');
  assert.equal(ONBOARDING_TARGETS.providerName, '[data-onboarding="provider-name"]');
  assert.equal(ONBOARDING_TARGETS.providerProtocol, '[data-onboarding="provider-protocol"]');
  assert.equal(ONBOARDING_TARGETS.providerBaseUrl, '[data-onboarding="provider-base-url"]');
  assert.equal(ONBOARDING_TARGETS.providerApiKey, '[data-onboarding="provider-api-key"]');
  assert.equal(ONBOARDING_TARGETS.providerFetchModels, '[data-onboarding="provider-fetch-models"]');
  assert.equal(ONBOARDING_TARGETS.providerModels, '[data-onboarding="provider-models"]');
  assert.equal(ONBOARDING_TARGETS.providerSubmit, '[data-onboarding="provider-submit"]');

  const expectedTargets: Record<string, string> = {
    providerPreset: ONBOARDING_TARGETS.providerPreset,
    providerName: ONBOARDING_TARGETS.providerName,
    providerProtocol: ONBOARDING_TARGETS.providerProtocol,
    providerBaseUrl: ONBOARDING_TARGETS.providerBaseUrl,
    providerApiKey: ONBOARDING_TARGETS.providerApiKey,
    providerFetch: ONBOARDING_TARGETS.providerFetchModels,
    providerModels: ONBOARDING_TARGETS.providerModels,
    providerSubmit: ONBOARDING_TARGETS.providerSubmit,
  };
  for (const step of LLM_MODEL_DIALOG_ORDER) {
    assert.equal(isDialogStep(step), true, step);
    assert.equal(onboardingStepTarget(step), expectedTargets[step], step);
    const isActionStep = step === 'providerFetch' || step === 'providerSubmit';
    assert.equal(onboardingTargetClickAdvances(step), isActionStep, step);
  }
  for (const step of ['intro', 'entry', 'create', 'done'] as const) {
    assert.equal(isDialogStep(step), false, step);
  }
  // 弹窗步骤只存在于弹窗内，不进入页面步骤序列。
  assert.deepEqual(llmModelGuideOrder('/projects'), ['intro', 'entry', 'create', 'done']);
  assert.deepEqual(llmModelGuideOrder('/settings/models'), ['entry', 'create', 'done']);
});

test('provider dialog step copy exists in zh/en and guide wires masked dialog tour with lower zIndex', () => {
  for (const step of LLM_MODEL_DIALOG_ORDER) {
    for (const lang of ['zh', 'en'] as const) {
      const item = ONBOARDING_COPY[lang].steps[step];
      assert.ok(item.title.length > 0, `${lang}.${step}.title`);
      assert.ok(item.description.length > 0, `${lang}.${step}.description`);
    }
  }
  assert.equal(ONBOARDING_COPY.zh.fetchModels, '拉取模型列表');
  assert.equal(ONBOARDING_COPY.en.fetchModels, 'Fetch models');
  assert.equal(ONBOARDING_COPY.zh.createProvider, '创建服务商');
  assert.equal(ONBOARDING_COPY.en.createProvider, 'Create provider');

  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  assert.equal(guide.includes('isDialogStep'), true);
  assert.equal(guide.includes('LLM_MODEL_DIALOG_ORDER'), true);
  assert.equal(guide.includes('mask: false'), false);
  assert.equal(guide.includes("placement: 'rightTop'"), true);
  assert.equal(
    guide.includes('zIndex={dialogStepActive || projectDialogStepActive ? 1040 : undefined}'),
    true,
  );
  assert.equal(guide.includes("'providerFetch'"), true);
  assert.equal(guide.includes("setStep('providerModels')"), true);
  assert.equal(guide.includes('providerFetchModels'), true);
  assert.equal(guide.includes('providerSubmit'), true);
  assert.equal(guide.includes('providerDialogOpen'), true);
  assert.equal(guide.includes('enterProviderDialogSteps'), true);
});

test('ProviderDialog exposes onboarding markers for every provider field and action', () => {
  const dialog = readText('pages/settings/panes/models/ProviderDialog.tsx');
  for (const marker of [
    'provider-preset',
    'provider-name',
    'provider-protocol',
    'provider-base-url',
    'provider-api-key',
    'provider-fetch-models',
    'provider-models',
    'provider-submit',
  ]) {
    assert.equal(
      dialog.includes(`data-onboarding="${marker}"`),
      true,
      `missing data-onboarding=${marker}`,
    );
  }
  // 服务商标识不再作为新手指引步骤：字段保留可手动编辑，但不再挂引导标记。
  assert.equal(dialog.includes('provider-provider-key'), false);
  const onboardingSrc = readText('host/onboarding/onboarding.ts');
  assert.equal(onboardingSrc.includes('providerProviderKey'), false);
  const copySrc = readText('host/onboarding/onboardingCopy.ts');
  assert.equal(copySrc.includes('providerProviderKey'), false);
});

test('onboarding select event advances only the matching preset/protocol dialog step', () => {
  assert.equal(ONBOARDING_SELECT_EVENT, 'wharttest:onboarding-select');

  assert.deepEqual(parseOnboardingSelectDetail({ field: 'preset' }), { field: 'preset' });
  assert.deepEqual(parseOnboardingSelectDetail({ field: 'protocol' }), { field: 'protocol' });
  assert.equal(parseOnboardingSelectDetail({ field: 'other' }), null);
  assert.equal(parseOnboardingSelectDetail({ field: 1 }), null);
  assert.equal(parseOnboardingSelectDetail(null), null);
  assert.equal(parseOnboardingSelectDetail('preset'), null);
  assert.equal(parseOnboardingSelectDetail(['preset']), null);

  assert.equal(nextDialogStep('providerPreset'), 'providerName');
  assert.equal(nextDialogStep('providerName'), 'providerProtocol');
  assert.equal(nextDialogStep('providerProtocol'), 'providerBaseUrl');
  assert.equal(nextDialogStep('providerSubmit'), null);

  assert.equal(onboardingSelectAdvance('providerPreset', 'preset'), 'providerName');
  assert.equal(onboardingSelectAdvance('providerProtocol', 'protocol'), 'providerBaseUrl');
  // 同一轮重复事件（onChange + onSelect 各派发一次）按当前步骤固定推进到同一步：
  // 连续两次都只落到 providerName / providerBaseUrl，不会从 providerPreset 直接跳到 providerProtocol。
  assert.equal(onboardingSelectAdvance('providerPreset', 'preset'), 'providerName');
  assert.equal(onboardingSelectAdvance('providerPreset', 'preset'), 'providerName');
  assert.equal(onboardingSelectAdvance('providerName', 'preset'), null);
  assert.equal(onboardingSelectAdvance('providerProtocol', 'protocol'), 'providerBaseUrl');
  assert.equal(onboardingSelectAdvance('providerProtocol', 'protocol'), 'providerBaseUrl');
  assert.equal(onboardingSelectAdvance('providerBaseUrl', 'protocol'), null);
  // 步骤与下拉框不匹配（例如高亮名称/地址或页面步骤时）不推进。
  assert.equal(onboardingSelectAdvance('providerPreset', 'protocol'), null);
  assert.equal(onboardingSelectAdvance('providerProtocol', 'preset'), null);
  assert.equal(onboardingSelectAdvance('providerName', 'preset'), null);
  assert.equal(onboardingSelectAdvance('providerBaseUrl', 'protocol'), null);
  assert.equal(onboardingSelectAdvance('create', 'preset'), null);
  assert.equal(onboardingSelectAdvance('done', 'protocol'), null);
});

test('ProviderDialog dispatches the onboarding select event after preset/protocol changes without changing form handlers', () => {
  const dialog = readText('pages/settings/panes/models/ProviderDialog.tsx');
  assert.equal(dialog.includes('ONBOARDING_SELECT_EVENT'), true);
  assert.equal(dialog.includes('window.dispatchEvent('), true);
  assert.equal(dialog.includes('new CustomEvent<OnboardingSelectDetail>('), true);
  assert.equal(dialog.includes("notifyOnboardingSelect('preset')"), true);
  assert.equal(dialog.includes("notifyOnboardingSelect('protocol')"), true);
  assert.equal(dialog.includes('applyPreset(value);'), true);
  assert.equal(dialog.includes('changeProtocol(value as ProviderProtocol);'), true);
  // 派发发生在原有 onChange 更新表单之后。
  const presetIdx = dialog.indexOf('applyPreset(value);');
  const presetNotifyIdx = dialog.indexOf("notifyOnboardingSelect('preset');");
  assert.equal(presetNotifyIdx > presetIdx, true);
  const protocolIdx = dialog.indexOf('changeProtocol(value as ProviderProtocol);');
  const protocolNotifyIdx = dialog.indexOf("notifyOnboardingSelect('protocol');");
  assert.equal(protocolNotifyIdx > protocolIdx, true);

  // 两个下拉框都挂了 onSelect（同值重选时 rc-select 不触发 onChange，只触发 onSelect），
  // 且与 onChange 共用同一个处理函数（应用值 + 派发引导事件），所以同值重选也能推进引导。
  const selectBlock = (field: 'preset' | 'protocol') => {
    const start = dialog.indexOf(`id={fieldId('${field}')}`);
    assert.notEqual(start, -1, `${field} Select`);
    const end = dialog.indexOf('/>', start);
    assert.notEqual(end, -1, `${field} Select end`);
    return dialog.slice(start, end);
  };
  const presetSelect = selectBlock('preset');
  const protocolSelect = selectBlock('protocol');
  assert.equal(presetSelect.includes('onChange={(value) => selectPreset(value)}'), true);
  assert.equal(presetSelect.includes('onSelect={(value) => selectPreset(value)}'), true);
  assert.equal(protocolSelect.includes('onChange={(value) => selectProtocol(value)}'), true);
  assert.equal(protocolSelect.includes('onSelect={(value) => selectProtocol(value)}'), true);
  for (const [helper, notify] of [
    ['selectPreset', "notifyOnboardingSelect('preset');"],
    ['selectProtocol', "notifyOnboardingSelect('protocol');"],
  ] as const) {
    const start = dialog.indexOf(`const ${helper} = (value: string) => {`);
    assert.notEqual(start, -1, helper);
    const end = dialog.indexOf('};', start);
    assert.notEqual(end, -1, `${helper} end`);
    assert.equal(dialog.slice(start, end).includes(notify), true, helper);
  }
});

test('OnboardingGuide listens for the select event only on preset/protocol steps and auto-advances', () => {
  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  assert.equal(guide.includes('ONBOARDING_SELECT_EVENT'), true);
  assert.equal(guide.includes('window.addEventListener(ONBOARDING_SELECT_EVENT, handleSelect)'), true);
  assert.equal(guide.includes('window.removeEventListener(ONBOARDING_SELECT_EVENT, handleSelect)'), true);
  assert.equal(guide.includes('parseOnboardingSelectDetail'), true);
  assert.equal(guide.includes('onboardingSelectAdvance(step, detail.field)'), true);
  assert.equal(guide.includes("if (phase !== 'guide' || !isPlatform) return undefined;"), true);
  assert.equal(guide.includes("step !== 'providerPreset' && step !== 'providerProtocol'"), true);
  assert.equal(guide.includes("step === 'providerPreset' ? 'preset' : 'protocol'"), true);
  assert.equal(guide.includes('stepRef.current !== step'), true);
  assert.equal(guide.includes('nextDialogStep(stepAt)'), true);
  assert.equal(guide.includes('const next = onboardingSelectAdvance(step, detail.field);'), true);
  // 用注册时的固定 step（不是实时 stepRef）计算下一步：重复事件只会重复 setStep 同一个下一步。
  assert.equal(guide.includes('onboardingSelectAdvance(stepRef.current'), false);
  assert.equal(guide.includes('if (next) setStep(next);'), true);
  assert.equal(guide.includes('[phase, isPlatform, step]'), true);
});

test('Enter inside provider input steps advances exactly one dialog step without submitting the form', () => {
  assert.deepEqual([...ONBOARDING_ENTER_STEPS], [
    'providerName',
    'providerBaseUrl',
    'providerApiKey',
    'projectName',
  ]);
  for (const step of LLM_MODEL_DIALOG_ORDER) {
    assert.equal(
      isOnboardingEnterStep(step),
      (ONBOARDING_ENTER_STEPS as readonly string[]).includes(step),
      step,
    );
  }
  for (const step of ['intro', 'entry', 'create', 'done'] as const) {
    assert.equal(isOnboardingEnterStep(step), false, step);
  }

  assert.equal(onboardingEnterAdvance('providerName'), 'providerProtocol');
  assert.equal(onboardingEnterAdvance('providerBaseUrl'), 'providerApiKey');
  assert.equal(onboardingEnterAdvance('providerApiKey'), 'providerFetch');
  // 项目名称输入后按 Enter 进入成员管理步骤（项目名称是输入类步骤，点击高亮目标不推进）。
  assert.equal(isOnboardingEnterStep('projectName'), true);
  assert.equal(onboardingEnterAdvance('projectName'), 'projectMembers');
  assert.equal(onboardingEnterAdvance('projectMembers'), null);
  assert.equal(isOnboardingEnterStep('projectBasic'), false);
  assert.equal(isOnboardingEnterStep('projectMembers'), false);
  // 连续两次处理同一轮事件只会得到同一个下一步，不会连跳两步。
  assert.equal(onboardingEnterAdvance('providerName'), 'providerProtocol');
  assert.equal(onboardingEnterAdvance('providerApiKey'), 'providerFetch');

  for (const step of LLM_MODEL_DIALOG_ORDER) {
    if ((ONBOARDING_ENTER_STEPS as readonly string[]).includes(step)) continue;
    assert.equal(onboardingEnterAdvance(step), null, step);
  }
  for (const step of ['intro', 'entry', 'create', 'done'] as const) {
    assert.equal(onboardingEnterAdvance(step), null, step);
  }

  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  assert.equal(guide.includes('onboardingEnterAdvance(step)'), true);
  assert.equal(guide.includes('isOnboardingEnterStep'), false);
  assert.equal(guide.includes('const selector = onboardingStepTarget(step);'), true);
  assert.equal(guide.includes("document.addEventListener('keydown', handleKeyDownCapture, true)"), true);
  assert.equal(
    guide.includes("return () => document.removeEventListener('keydown', handleKeyDownCapture, true);"),
    true,
  );
  assert.equal(guide.includes("if (event.key !== 'Enter') return;"), true);
  assert.equal(guide.includes('if (event.isComposing || event.keyCode === 229) return;'), true);
  assert.equal(
    guide.includes('if (event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return;'),
    true,
  );
  assert.equal(guide.includes('if (!origin?.closest(selector)) return;'), true);
  assert.equal(guide.includes('event.preventDefault();'), true);
  assert.equal(guide.includes('event.stopPropagation();'), true);
  assert.equal(guide.includes('event.stopImmediatePropagation();'), true);
  assert.equal(guide.includes('if (phaseRef.current !== \'guide\' || stepRef.current !== step) return;'), true);
  assert.equal(guide.includes('setStep(next);'), true);
  // 监听按注册时的固定 step 注册并在切步 / 卸载时清理，避免在同一个输入步骤重复监听。
  assert.equal(guide.includes('onboardingEnterAdvance(stepRef.current'), false);
  // 下拉步骤仍由 ONBOARDING_SELECT_EVENT 推进，不进入 Enter 拦截集合。
  assert.equal((ONBOARDING_ENTER_STEPS as readonly string[]).includes('providerPreset'), false);
  assert.equal((ONBOARDING_ENTER_STEPS as readonly string[]).includes('providerProtocol'), false);
});

test('clicking any highlighted action target advances like the primary button while input/select targets stay native', () => {
  for (const step of [
    'intro',
    'entry',
    'quickchatIntro',
    'create',
    'providerFetch',
    'providerSubmit',
    'quickchatSave',
    'quickchatConfirm',
    'quickchatDone',
  ] as const) {
    assert.equal(onboardingTargetClickAdvances(step), true, step);
  }
  for (const step of [
    'providerPreset',
    'providerName',
    'providerProtocol',
    'providerBaseUrl',
    'providerApiKey',
    'providerModels',
    'quickchatPosition',
    'done',
    'projectName',
  ] as const) {
    assert.equal(onboardingTargetClickAdvances(step), false, step);
  }
  assert.equal(ONBOARDING_SPOTLIGHT_RING_CLASS, 'wh-onboarding-spotlight-ring');

  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  assert.equal(guide.includes('onboardingTargetClickAdvances'), true);
  assert.equal(guide.includes("addEventListener('click'"), true);
  assert.equal(guide.includes('stopImmediatePropagation'), true);
  assert.equal(guide.includes('handlePrimary(step)'), true);
  // 点击拦截只对真实点击生效（handlePrimary 程序化 .click() 同一目标时不再递归拦截），
  // 禁用态按钮用 pointerdown 兜底走同一主按钮动作；输入 / 选择步骤不注册拦截。
  assert.equal(guide.includes('if (!event.isTrusted) return;'), true);
  assert.equal(guide.includes("addEventListener('pointerdown', handlePointerDownCapture, true)"), true);
  assert.equal(guide.includes("removeEventListener('pointerdown', handlePointerDownCapture, true)"), true);
  assert.equal(guide.includes('hit instanceof HTMLButtonElement'), true);
  assert.equal(guide.includes('gap={{ offset: 6, radius: 10 }}'), true);
  assert.equal(guide.includes("mask={{ color: 'var(--wh-onboarding-scrim)' }}"), true);
  assert.equal(guide.includes("import { createPortal } from 'react-dom';"), true);
  assert.equal(guide.includes('ONBOARDING_SPOTLIGHT_RING_CLASS'), true);
  assert.equal(guide.includes('createPortal('), true);
  assert.equal(guide.includes('document.body'), true);
  assert.equal(guide.includes('getBoundingClientRect()'), true);
  assert.equal(guide.includes('SPOTLIGHT_RING_OUTSET = 4'), true);
  assert.equal(guide.includes('left: rect.left - SPOTLIGHT_RING_OUTSET'), true);
  assert.equal(guide.includes('top: rect.top - SPOTLIGHT_RING_OUTSET'), true);
  assert.equal(guide.includes('width: rect.width + SPOTLIGHT_RING_OUTSET * 2'), true);
  assert.equal(guide.includes('height: rect.height + SPOTLIGHT_RING_OUTSET * 2'), true);
  assert.equal(guide.includes("window.addEventListener('resize', scheduleMeasure)"), true);
  assert.equal(guide.includes("document.addEventListener('scroll', scheduleMeasure, true)"), true);
  assert.equal(guide.includes('classList.add'), false);
  assert.equal(guide.includes('classList.remove'), false);
});

test('AppDialog focuses the initial control before the dialog focus lock settles', () => {
  const appDialog = readText('host/AppDialog.tsx');
  // 布局阶段先聚焦 [data-autofocus] / fallback，焦点锁随后不再把焦点落到标题栏按钮。
  assert.equal(appDialog.includes('useLayoutEffect'), true);
  assert.equal(appDialog.includes('initialFocusPendingRef'), true);
  assert.equal(appDialog.includes('initialFocusTarget'), true);
  assert.equal(appDialog.includes('onFocusCapture'), true);
  assert.equal(appDialog.includes('window.requestAnimationFrame(focusInitialControl)'), true);
  // 容器被程序化聚焦时不显示焦点描边；按钮自身 focus-visible 保留。
  const appDialogCss = readText('host/AppDialog.css');
  assert.match(appDialogCss, /\.ant-modal\.app-dialog:focus-visible\s*\{[^}]*outline:\s*none;/);
  assert.match(appDialogCss, /\.modal-drag-btn:focus-visible\s*\{/);
  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  assert.match(guide, /<Button type="primary" data-autofocus onClick=\{handleChooseNovice\}>/);
});

test('skip advances only the current onboarding step without persisting skipped', () => {
  assert.deepEqual(onboardingSkipAdvance('intro'), { kind: 'primary' });
  assert.deepEqual(onboardingSkipAdvance('entry'), { kind: 'primary' });
  assert.deepEqual(onboardingSkipAdvance('create'), { kind: 'primary' });
  assert.deepEqual(onboardingSkipAdvance('done'), { kind: 'primary' });
  assert.deepEqual(onboardingSkipAdvance('quickchatIntro'), { kind: 'primary' });
  assert.deepEqual(onboardingSkipAdvance('quickchatPosition'), {
    kind: 'step',
    step: 'quickchatSave',
  });
  assert.deepEqual(onboardingSkipAdvance('quickchatSave'), { kind: 'primary' });
  assert.deepEqual(onboardingSkipAdvance('providerSubmit'), { kind: 'pause' });
  assert.deepEqual(onboardingSkipAdvance('quickchatConfirm'), { kind: 'pause' });
  assert.equal(onboardingSkipAdvance('quickchatDone'), null);

  // 项目引导：入口 / 页签步骤跳过即记录 projectCreation=skipped 并结束项目阶段；创建提交暂停；完成步无跳过。
  for (const step of [
    'projectIntro',
    'projectCreateEntry',
    'projectBasic',
    'projectName',
    'projectMembers',
    'projectTools',
    'projectPlugins',
    'projectModels',
    'projectOutbound',
  ] as const) {
    assert.deepEqual(
      onboardingSkipAdvance(step),
      { kind: 'finish', state: 'skipped' },
      step,
    );
  }
  assert.deepEqual(onboardingSkipAdvance('projectSubmit'), { kind: 'pause' });
  assert.equal(onboardingSkipAdvance('projectDone'), null);

  // 弹窗字段步骤：预设 / 名称 / 协议 / 地址 / Key 依次推进，拉取与勾选模型都跳到提交步骤。
  for (const [index, step] of LLM_MODEL_DIALOG_ORDER.entries()) {
    const next = LLM_MODEL_DIALOG_ORDER[index + 1];
    if (step === 'providerFetch' || step === 'providerModels') {
      assert.deepEqual(onboardingSkipAdvance(step), { kind: 'step', step: 'providerSubmit' }, step);
    } else if (next) {
      assert.deepEqual(onboardingSkipAdvance(step), { kind: 'step', step: next }, step);
    } else {
      assert.deepEqual(onboardingSkipAdvance(step), { kind: 'pause' }, step);
    }
  }

  const guide = readText('host/onboarding/OnboardingGuide.tsx');

  // 气泡里两处「跳过」按钮（普通步骤与 quickchatConfirm）都只跳过当前步骤。
  const actionsStart = guide.indexOf('actionsRender={');
  const actionsEnd = guide.indexOf('{showSpotlight && spotlightRect', actionsStart);
  assert.notEqual(actionsStart, -1);
  assert.notEqual(actionsEnd, -1);
  const actions = guide.slice(actionsStart, actionsEnd);
  assert.equal(actions.split('handleSkip(stepAt)').length - 1, 2);
  assert.equal(actions.includes('{copy.skip}'), true);
  assert.equal(actions.includes('finishGuide('), false);
  assert.equal(actions.includes('finishQuickchatGuide('), false);
  assert.equal(actions.includes("'skipped'"), false);

  // handleSkip 直接关闭当前指引并按当前阶段结算（重看已完成项由 finish* 的 preserveCompleted 保留 completed）。
  const skipStart = guide.indexOf('const handleSkip = useCallback(');
  const skipEnd = guide.indexOf('/* 点击高亮目标等价于', skipStart);
  assert.notEqual(skipStart, -1);
  assert.notEqual(skipEnd, -1);
  const handleSkip = guide.slice(skipStart, skipEnd);
  assert.equal(handleSkip.includes('setOverlayPaused(false)'), true);
  assert.equal(handleSkip.includes('clearHighlightState()'), true);
  assert.equal(handleSkip.includes("finishQuickchatGuide(stepAt === 'quickchatDone' ? 'completed' : 'skipped')"), true);
  assert.equal(handleSkip.includes("finishProjectGuide(stepAt === 'projectDone' ? 'completed' : 'skipped')"), true);
  assert.equal(handleSkip.includes("finishGuide(stepAt === 'done' ? 'completed' : 'skipped')"), true);

  // 右上角 X / Esc 仍是退出整段引导并写入 skipped 的入口。
  const closeStart = guide.indexOf('const handleTourClose = useCallback(');
  const closeEnd = guide.indexOf('return (', closeStart);
  assert.notEqual(closeStart, -1);
  assert.notEqual(closeEnd, -1);
  const handleTourClose = guide.slice(closeStart, closeEnd);
  assert.equal(handleTourClose.includes("finishGuide('skipped')"), true);
  assert.equal(
    handleTourClose.includes(
      "finishQuickchatGuide(current === 'quickchatDone' ? 'completed' : 'skipped')",
    ),
    true,
  );
  assert.equal(guide.includes('onClose={handleTourClose}'), true);
});

test('paused providerSubmit skip resumes to done when a provider is created and back to create when canceled', () => {
  const guide = readText('host/onboarding/OnboardingGuide.tsx');

  // 暂停态：Tour 与高亮环隐藏，但目标观察器与弹窗观察器仍在 phase='guide' 下工作。
  assert.equal(guide.includes("const [overlayPaused, setOverlayPaused] = useState(false);"), true);
  const showTourStart = guide.indexOf('const showTour =');
  const showVeteranStart = guide.indexOf('const showVeteranHint =', showTourStart);
  assert.notEqual(showTourStart, -1);
  assert.notEqual(showVeteranStart, -1);
  const showTourBlock = guide.slice(showTourStart, showVeteranStart);
  assert.equal(showTourBlock.includes('!overlayPaused'), true);
  assert.equal(
    guide.includes('const showSpotlight = Boolean(currentTarget) && (showTour || showVeteranHint);'),
    true,
  );
  assert.equal(
    guide.includes("if ((phase !== 'guide' && !isVeteranHint) || !isPlatform || !targetSelector) {"),
    true,
  );

  // providerSubmit 跳过 → 暂停；创建成功出现可用模型 → 写 llmModel=completed、切 done、解除暂停。
  const poolStart = guide.indexOf('const applyPoolResult = useCallback(');
  const poolEnd = guide.indexOf('/* 登录后', poolStart);
  assert.notEqual(poolStart, -1);
  assert.notEqual(poolEnd, -1);
  const poolBlock = guide.slice(poolStart, poolEnd);
  const successStart = poolBlock.indexOf('if (items && hasEnabledModel(items)) {');
  const dialogCloseStart = poolBlock.indexOf("if (mode === 'dialog-close')", successStart);
  assert.notEqual(successStart, -1);
  assert.notEqual(dialogCloseStart, -1);
  const successBlock = poolBlock.slice(successStart, dialogCloseStart);
  assert.equal(successBlock.includes("markOnboardingStep(prefsRef.current, LLM_MODEL_STEP, 'completed')"), true);
  assert.equal(successBlock.includes('setOverlayPaused(false)'), true);
  assert.equal(successBlock.includes("setStep('done')"), true);
  assert.equal(successBlock.includes('return;'), true);

  // 弹窗取消关闭且未产生模型：解除暂停并回到 create 步骤重新展示引导。
  const dialogCloseBlock = poolBlock.slice(dialogCloseStart);
  assert.equal(dialogCloseBlock.includes('setOverlayPaused(false)'), true);
  assert.equal(dialogCloseBlock.includes("setStep('create')"), true);
  assert.equal(dialogCloseBlock.includes('document.querySelector(ONBOARDING_TARGETS.providerDialog)'), true);
});

test('paused quickchatConfirm skip resumes on save or cancel, and idle model fallback marks llmModel completed', () => {
  const guide = readText('host/onboarding/OnboardingGuide.tsx');

  // quickchatConfirm 跳过 → 暂停；确认保存成功 → 写 quickchatEntry=completed、切 quickchatDone、解除暂停。
  const savedStart = guide.indexOf('const handleSaved = () => {');
  const savedEnd = guide.indexOf('window.addEventListener(ONBOARDING_QUICKCHAT_SAVED_EVENT', savedStart);
  assert.notEqual(savedStart, -1);
  assert.notEqual(savedEnd, -1);
  const savedBlock = guide.slice(savedStart, savedEnd);
  assert.equal(
    savedBlock.includes("markOnboardingStep(prefsRef.current, QUICKCHAT_ENTRY_STEP, 'completed')"),
    true,
  );
  assert.equal(savedBlock.includes('setOverlayPaused(false)'), true);
  assert.equal(savedBlock.includes("setStep('quickchatDone')"), true);

  // 取消确认弹窗（确认按钮消失）→ 解除暂停并回到 quickchatSave 重新展示引导。
  const syncStart = guide.indexOf('const sync = () => {');
  const syncEnd = guide.indexOf('sync();', syncStart);
  assert.notEqual(syncStart, -1);
  assert.notEqual(syncEnd, -1);
  const syncBlock = guide.slice(syncStart, syncEnd);
  const cancelStart = syncBlock.indexOf("if (current === 'quickchatConfirm' && !hasConfirm()) {");
  assert.notEqual(cancelStart, -1);
  const cancelBlock = syncBlock.slice(cancelStart);
  assert.equal(cancelBlock.includes('setOverlayPaused(false)'), true);
  assert.equal(cancelBlock.includes("setStep('quickchatSave')"), true);

  // 步骤 / 阶段切换、关闭、重新选择新手等路径都清理暂停标记，避免引导卡在隐藏状态。
  assert.equal(guide.includes('}, [step, phase]);'), true);
  // 选择弹窗打开 / 切换时同时清空临时高亮目标与高亮环，避免残留高亮闪动。
  assert.equal(guide.includes('const clearHighlightState = useCallback(() => {'), true);
  for (const fnName of [
    'startGuide',
    'startQuickchatGuide',
    'openChooser',
    'handleChooserClose',
    'handleChooseVeteran',
    'handleChooseNovice',
    'handleVeteranHintClose',
    'handleTourClose',
  ]) {
    const start = guide.indexOf(`const ${fnName} = useCallback(`);
    assert.notEqual(start, -1, fnName);
    const end = guide.indexOf('  }, [', start);
    assert.notEqual(end, -1, fnName);
    assert.equal(
      guide.slice(start, end).includes('clearHighlightState()'),
      true,
      `${fnName} 必须清理临时高亮状态`,
    );
  }
  const startGuideStart = guide.indexOf('const startGuide = useCallback(');
  const startGuideEnd = guide.indexOf('const startQuickchatGuide = useCallback(', startGuideStart);
  assert.notEqual(startGuideStart, -1);
  assert.notEqual(startGuideEnd, -1);
  assert.equal(guide.slice(startGuideStart, startGuideEnd).includes('setOverlayPaused(false)'), true);
  const closeStart = guide.indexOf('const handleTourClose = useCallback(');
  const closeEnd = guide.indexOf('return (', closeStart);
  assert.notEqual(closeStart, -1);
  assert.notEqual(closeEnd, -1);
  assert.equal(guide.slice(closeStart, closeEnd).includes('setOverlayPaused(false)'), true);
  const noviceStart = guide.indexOf('const handleChooseNovice = useCallback(');
  const noviceEnd = guide.indexOf('const enterProviderDialogSteps', noviceStart);
  assert.notEqual(noviceStart, -1);
  assert.notEqual(noviceEnd, -1);
  assert.equal(guide.slice(noviceStart, noviceEnd).includes('setOverlayPaused(false)'), true);

  // 兜底：models-changed 订阅不依赖 phase；idle + 新手 + 模型步未解决时静默补记 completed，且不打扰 skipped/completed。
  const subscribeStart = guide.indexOf('return subscribeAiModelsChanged(() => {');
  const subscribeEnd = guide.indexOf('}, [eligible', subscribeStart);
  assert.notEqual(subscribeStart, -1);
  assert.notEqual(subscribeEnd, -1);
  const subscribeBlock = guide.slice(subscribeStart, subscribeEnd);
  assert.equal(subscribeBlock.includes("if (phaseRef.current === 'guide')"), true);
  assert.equal(subscribeBlock.includes('resumeIdleModelStep'), true);
  const idleStart = guide.indexOf('const resumeIdleModelStep = useCallback(');
  const idleEnd = guide.indexOf('/* 模型池因任意写入发生变化', idleStart);
  assert.notEqual(idleStart, -1);
  assert.notEqual(idleEnd, -1);
  const idleBlock = guide.slice(idleStart, idleEnd);
  assert.equal(idleBlock.includes("if (snapshot.choice !== 'novice') return;"), true);
  assert.equal(idleBlock.includes("if (snapshotState === 'completed' || snapshotState === 'skipped') return;"), true);
  assert.equal(idleBlock.includes("markOnboardingStep(current, LLM_MODEL_STEP, 'completed')"), true);
});

test('OnboardingGuide syncs the tour mask on inner scroll and scrolls dialog targets into view', () => {
  const guide = readText('host/onboarding/OnboardingGuide.tsx');

  // rc-tour 只监听 window scroll（非捕获），弹窗内部滚动容器的 scroll 不会冒泡到 window：
  // 现有 rAF 重测时主动补发 window scroll，让蒙版镂空、气泡与高亮环一起跟随。
  assert.equal(guide.includes("document.addEventListener('scroll', scheduleMeasure, true)"), true);
  assert.equal(guide.includes("window.dispatchEvent(new Event('scroll'))"), true);
  assert.equal(
    guide.includes('if ((showTour || showVeteranHint) && !dispatchingTourScrollRef.current) {'),
    true,
  );
  assert.equal(guide.includes('dispatchingTourScrollRef.current = true;'), true);
  assert.equal(guide.includes('} finally {'), true);
  assert.equal(guide.includes('dispatchingTourScrollRef.current = false;'), true);
  // 补发 window scroll 触发的 document 捕获监听必须被 ref 挡住，避免自我递归调度。
  assert.equal(
    guide.includes('if (dispatchingTourScrollRef.current || frame !== 0) return;'),
    true,
  );
  assert.equal(guide.includes("window.dispatchEvent(new Event('resize'))"), false);
  assert.equal(guide.includes('[showSpotlight, showTour, showVeteranHint, currentTarget]'), true);

  // 弹窗步骤进入新目标：普通字段居中滚入；providerModels 把弹窗滚动容器拉到底部，露出完整模型列表。
  assert.equal(
    guide.includes("if (!showSpotlight || phase !== 'guide' || !currentTarget || !isDialogStep(step)) return;"),
    true,
  );
  assert.equal(
    guide.includes("currentTarget.scrollIntoView({ block: 'center', inline: 'nearest' });"),
    true,
  );
  assert.equal(
    guide.includes("currentTarget.scrollIntoView({ block: 'end', inline: 'nearest' });"),
    true,
  );
  assert.equal(guide.includes("if (step === 'providerModels') {"), true);
  assert.equal(guide.includes("currentTarget.closest<HTMLElement>('.ant-modal-body')"), true);
  assert.equal(guide.includes('modalBody.scrollTop = modalBody.scrollHeight;'), true);
  assert.equal(guide.includes('[showSpotlight, phase, currentTarget, step]'), true);
  // 页面步骤（intro / entry / create）与老手提示（veteran-hint）不会走到自动滚动目标的分支。
  assert.equal(
    guide.indexOf("currentTarget.scrollIntoView({ block: 'center'") >
      guide.indexOf("if (!showSpotlight || phase !== 'guide'"),
    true,
  );
  // 模型多选列表自身已有可滚动区域，滚动跟随不依赖改动弹窗布局。
  const modelCss = readText('pages/settings/panes/models/ModelConfigPane.css');
  const gridStart = modelCss.indexOf('.mcfg-remote-grid {');
  assert.notEqual(gridStart, -1);
  const gridRule = modelCss.slice(gridStart, modelCss.indexOf('}', gridStart));
  assert.equal(gridRule.includes('max-height: 260px;'), true);
  assert.equal(gridRule.includes('overflow: auto;'), true);
});

test('guide actions show a previous button except on the first, done and veteran-hint steps', () => {
  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  assert.equal(guide.includes('stepIndex > 0'), true);
  assert.equal(guide.includes('setStep(order[stepIndex - 1])'), true);
  assert.equal(guide.includes('{copy.prev}'), true);
  assert.equal(guide.includes('{copy.skip}'), true);
  assert.equal(ONBOARDING_COPY.zh.prev, '上一步');
  assert.equal(ONBOARDING_COPY.en.prev, 'Previous');
});

test('Chinese and English onboarding copy are symmetric and include required wording', () => {
  assert.deepEqual(collectKeys(ONBOARDING_COPY.en), collectKeys(ONBOARDING_COPY.zh));
  assert.equal(ONBOARDING_COPY.zh.steps.intro.title, '先配置大模型');
  assert.equal(ONBOARDING_COPY.zh.steps.create.title, '添加模型服务商');
  assert.equal(ONBOARDING_COPY.zh.steps.done.title, '模型配置完成');
  assert.equal(ONBOARDING_COPY.zh.chooserNovice, '我是新手，需要指引');
  assert.equal(ONBOARDING_COPY.zh.chooserVeteran, '我是老手，不用指引');
  assert.equal(ONBOARDING_COPY.zh.gotIt, '知道了');
  assert.equal(ONBOARDING_COPY.en.gotIt, 'Got it');
  assert.equal(ONBOARDING_COPY.zh.veteranHintDescription.includes('顶部搜索框'), true);
  assert.equal(ONBOARDING_COPY.zh.veteranHintDescription.includes('「指引」标签'), true);
  assert.equal(ONBOARDING_COPY.zh.veteranHintDescription.includes('完整指引'), true);
  assert.equal(ONBOARDING_COPY.en.veteranHintDescription.includes('top search bar'), true);
  assert.equal(ONBOARDING_COPY.en.veteranHintDescription.includes('"Guides" tab'), true);
  assert.equal(ONBOARDING_COPY.en.veteranHintDescription.includes('individual guide'), true);
  assert.equal(PALETTE_COPY.zh.openOnboarding, '新手指引');
  assert.equal(PALETTE_COPY.en.openOnboarding, 'Onboarding guide');
});

test('quickchat guide steps follow position → save → confirm → done and map targets/copy', () => {
  assert.equal(ONBOARDING_QUICKCHAT_CONFIG_PATH, '/settings/quickchat');
  assert.equal(ONBOARDING_QUICKCHAT_MODE_EVENT, 'wharttest:onboarding-quickchat-mode');
  assert.equal(ONBOARDING_QUICKCHAT_SAVED_EVENT, 'wharttest:onboarding-quickchat-saved');
  assert.equal(ONBOARDING_QUICKCHAT_SAVE_REQUEST_EVENT, 'wharttest:onboarding-quickchat-save-request');
  assert.deepEqual([...QUICKCHAT_GUIDE_ORDER], [
    'quickchatIntro',
    'quickchatPosition',
    'quickchatSave',
    'quickchatConfirm',
    'quickchatDone',
  ]);

  assert.equal(initialQuickchatStep('/settings/quickchat'), 'quickchatPosition');
  assert.equal(initialQuickchatStep('/app/settings/quickchat?from=nav'), 'quickchatPosition');
  assert.equal(initialQuickchatStep('/projects'), 'quickchatIntro');
  assert.equal(initialQuickchatStep(''), 'quickchatIntro');
  assert.deepEqual(quickchatGuideOrder('/settings/quickchat'), [
    'quickchatPosition',
    'quickchatSave',
    'quickchatConfirm',
    'quickchatDone',
  ]);
  assert.deepEqual(quickchatGuideOrder('/projects'), [
    'quickchatIntro',
    'quickchatPosition',
    'quickchatSave',
    'quickchatConfirm',
    'quickchatDone',
  ]);

  // 导航步骤高亮右上角头像（账户菜单入口）：对话形象在头像菜单的「账号设置」弹窗里，不在侧栏「系统管理」。
  assert.equal(onboardingStepTarget('quickchatIntro'), '[data-nav="account-menu"]');
  assert.equal(ONBOARDING_TARGETS.accountMenu, '[data-nav="account-menu"]');
  assert.equal(
    onboardingStepTarget('quickchatPosition'),
    '[data-onboarding="quickchat-entry-position"]',
  );
  assert.equal(
    onboardingStepTarget('quickchatSave'),
    '[data-onboarding="quickchat-save-button"]',
  );
  assert.equal(
    onboardingStepTarget('quickchatConfirm'),
    '[data-onboarding="quickchat-save-confirm"]',
  );
  assert.equal(
    onboardingStepTarget('quickchatDone'),
    '[data-onboarding="quickchat-topbar-entry"], [data-onboarding="quickchat-floating-entry"]',
  );
  assert.equal(ONBOARDING_TARGETS.systemGroup, '[data-nav-group="system"]');
  assert.equal(
    ONBOARDING_TARGETS.quickchatTopbarEntry,
    '[data-onboarding="quickchat-topbar-entry"]',
  );
  assert.equal(
    ONBOARDING_TARGETS.quickchatFloatingEntry,
    '[data-onboarding="quickchat-floating-entry"]',
  );
  assert.equal(
    ONBOARDING_TARGETS.quickchatEntryPosition,
    '[data-onboarding="quickchat-entry-position"]',
  );
  assert.equal(
    ONBOARDING_TARGETS.quickchatSaveButton,
    '[data-onboarding="quickchat-save-button"]',
  );
  assert.equal(
    ONBOARDING_TARGETS.quickchatSaveConfirm,
    '[data-onboarding="quickchat-save-confirm"]',
  );

  for (const step of QUICKCHAT_GUIDE_ORDER) {
    assert.equal(isQuickchatStep(step), true, step);
    assert.equal(isDialogStep(step), false, step);
    assert.equal(
      onboardingTargetClickAdvances(step),
      step === 'quickchatIntro' ||
        step === 'quickchatSave' ||
        step === 'quickchatConfirm' ||
        step === 'quickchatDone',
      step,
    );
    for (const lang of ['zh', 'en'] as const) {
      const item = ONBOARDING_COPY[lang].steps[step];
      assert.ok(item.title.length > 0, `${lang}.${step}.title`);
      assert.ok(item.description.length > 0, `${lang}.${step}.description`);
    }
  }
  for (const step of ['intro', 'entry', 'create', 'done'] as const) {
    assert.equal(isQuickchatStep(step), false, step);
  }
  assert.equal(ONBOARDING_COPY.zh.steps.quickchatDone.title, '快捷对话入口已设置');
  assert.equal(
    ONBOARDING_COPY.zh.steps.quickchatDone.description,
    '高亮处即已生效的快捷对话入口。下一步创建第一个项目，并逐项了解新建项目弹窗的六个配置页签。',
  );
  assert.equal(ONBOARDING_COPY.en.steps.quickchatDone.title, 'Quick chat entry is ready');
  assert.equal(
    ONBOARDING_COPY.en.steps.quickchatDone.description,
    'The highlighted quick chat entry is now active. Next, create your first project and walk through the six tabs of the new-project dialog.',
  );
  assert.equal(ONBOARDING_COPY.zh.goSave, '去保存');
  assert.equal(ONBOARDING_COPY.en.goSave, 'Go to save');
  assert.equal(ONBOARDING_COPY.zh.confirmSave, '确认保存');
  assert.equal(ONBOARDING_COPY.en.confirmSave, 'Confirm save');
  assert.equal(ONBOARDING_COPY.zh.steps.done.description.includes('快捷对话'), true);
  assert.equal(ONBOARDING_COPY.en.steps.done.description.includes('quick chat'), true);

  // 完成步高亮实际渲染的快捷对话入口：顶栏与悬浮入口都带引导标记，点击等价于完成按钮。
  const widget = readText('host/quickchat/QuickChatWidget.tsx');
  assert.equal(widget.includes('data-onboarding="quickchat-topbar-entry"'), true);
  assert.equal(widget.includes('data-onboarding="quickchat-floating-entry"'), true);
});

test('OnboardingGuide wires the quickchat guide, events, confirm observer and persistence', () => {
  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  for (const token of [
    'ONBOARDING_QUICKCHAT_CONFIG_PATH',
    'ONBOARDING_QUICKCHAT_MODE_EVENT',
    'ONBOARDING_QUICKCHAT_SAVED_EVENT',
    'QUICKCHAT_ENTRY_STEP',
    'isQuickchatStep',
    'isQuickchatEntryResolved',
    'quickchatGuideOrder',
    'startQuickchatGuide',
    'finishQuickchatGuide',
    "if (decision.stage === 'quickchat') startQuickchatGuide(pathRef.current);",
    "setStep('quickchatPosition')",
    "setStep('quickchatSave')",
    "setStep('quickchatConfirm')",
    "setStep('quickchatDone')",
    // 对话形象住在「账号设置」弹窗里：引导经请求通道打开弹窗停在「对话形象」，不再整页跳转到某个地址。
    "requestPersonalSettings('quickchat')",
    'startQuickchatGuide(ONBOARDING_QUICKCHAT_CONFIG_PATH)',
    // 弹窗打开与订阅可能落在同一次提交里：除了订阅事件，挂载时同步看一眼弹窗此刻停在哪个分区。
    "if (openedPersonalSettingsSection() === 'quickchat') advanceFromIntro();",
    'return subscribePersonalSettingsOpened((section) => {',
    // 入口设置完成后收起账号设置弹窗，完成步骤去高亮真正生效的快捷对话入口。
    "if (phase === 'guide' && step === 'quickchatDone') requestPersonalSettingsClose();",
    'window.addEventListener(ONBOARDING_QUICKCHAT_MODE_EVENT, handleQuickchatMode);',
    'window.removeEventListener(ONBOARDING_QUICKCHAT_MODE_EVENT, handleQuickchatMode);',
    'window.addEventListener(ONBOARDING_QUICKCHAT_SAVED_EVENT, handleSaved);',
    'window.removeEventListener(ONBOARDING_QUICKCHAT_SAVED_EVENT, handleSaved);',
    "markOnboardingStep(prefsRef.current, QUICKCHAT_ENTRY_STEP, 'completed')",
    "markOnboardingStep(withModel, QUICKCHAT_ENTRY_STEP, 'skipped')",
    "finishQuickchatGuide(current === 'quickchatDone' ? 'completed' : 'skipped')",
    'Boolean(document.querySelector(ONBOARDING_TARGETS.quickchatSaveConfirm))',
    "if (step !== 'quickchatSave' && step !== 'quickchatConfirm') return undefined;",
    'new MutationObserver(sync)',
    "if (stepAt === 'quickchatConfirm')",
    'copy.confirmSave',
    'copy.goSave',
  ]) {
    assert.equal(guide.includes(token), true, `missing ${token}`);
  }
  // 模型完成过渡步主按钮：完整模式且后续有可用指引时为「下一步」，单项模式或已到末尾为「完成」。
  assert.equal(guide.includes("if (stepAt === 'done')"), true);
  assert.equal(guide.includes('{hasNextAfterModel ? copy.next : copy.finish}'), true);
  // quickchatDone 高亮当前实际渲染的快捷对话入口；仅 done 过渡步保持居中，入口未渲染时仍居中兜底。
  assert.equal(guide.includes("stepKey === 'done' || stepKey === 'quickchatDone'"), false);
  assert.equal(guide.includes("stepKey === 'done'"), true);
  assert.equal(guide.includes("step === 'done' || step === 'quickchatDone'"), true);
  // quickchatConfirm 气泡不显示上一步，只显示跳过与确认保存。
  const confirmBranchStart = guide.indexOf("if (stepAt === 'quickchatConfirm')");
  assert.notEqual(confirmBranchStart, -1);
  const confirmBranch = guide.slice(
    confirmBranchStart,
    guide.indexOf('const stepIndex = order.indexOf(stepAt);', confirmBranchStart),
  );
  assert.equal(confirmBranch.includes('copy.skip'), true);
  assert.equal(confirmBranch.includes('copy.confirmSave'), true);
  assert.equal(confirmBranch.includes('copy.prev'), false);
  // 模型池检测到可用模型即写入 llmModel=completed。
  assert.equal(
    guide.includes("if (prefsRef.current.steps[LLM_MODEL_STEP] !== 'completed') {"),
    true,
  );
  // 确认弹窗打开时不得被旧的 quickchatEntry completed/skipped 状态拦住（支持重看指引）。
  const confirmSyncStart = guide.indexOf("if (step !== 'quickchatSave' && step !== 'quickchatConfirm') return undefined;");
  assert.notEqual(confirmSyncStart, -1);
  const confirmSyncBlock = guide.slice(confirmSyncStart, guide.indexOf('/* 快捷对话设置保存成功后', confirmSyncStart));
  assert.equal(confirmSyncBlock.includes('quickchatSavedInRunRef.current'), true);
  assert.equal(
    confirmSyncBlock.indexOf('isQuickchatEntryResolved') >
      confirmSyncBlock.indexOf("if (current === 'quickchatSave' && hasConfirm())"),
    true,
  );
  // 保存按钮禁用时仍可请求快捷对话页打开确认弹窗（无未保存更改场景）。
  assert.equal(
    guide.includes('window.dispatchEvent(new CustomEvent(ONBOARDING_QUICKCHAT_SAVE_REQUEST_EVENT));'),
    true,
  );
});

test('QuickChatPane and confirm dialog expose onboarding markers and dispatch events', () => {
  const pane = readText('pages/settings/panes/quickchat/QuickChatPane.tsx');
  assert.equal(pane.includes('data-onboarding="quickchat-entry-position"'), true);
  assert.equal(pane.includes('data-onboarding="quickchat-save-button"'), true);
  assert.equal(pane.includes('ONBOARDING_QUICKCHAT_MODE_EVENT'), true);
  assert.equal(pane.includes('ONBOARDING_QUICKCHAT_SAVED_EVENT'), true);
  assert.equal(pane.includes('ONBOARDING_QUICKCHAT_SAVE_REQUEST_EVENT'), true);
  assert.equal(pane.includes('window.dispatchEvent(new CustomEvent(ONBOARDING_QUICKCHAT_MODE_EVENT));'), true);
  assert.equal(pane.includes('window.dispatchEvent(new CustomEvent(ONBOARDING_QUICKCHAT_SAVED_EVENT));'), true);

  // 入口位置 Radio.Group 区域同时覆盖 onChange 与 onClick（点击当前已选项）。
  const groupStart = pane.indexOf('data-onboarding="quickchat-entry-position"');
  assert.notEqual(groupStart, -1);
  const groupEnd = pane.indexOf('</Radio.Group>', groupStart);
  assert.notEqual(groupEnd, -1);
  const groupBlock = pane.slice(groupStart, groupEnd);
  assert.equal(groupBlock.includes('onChange={(event) => {'), true);
  assert.equal(groupBlock.includes('notifyOnboardingQuickchatMode();'), true);
  assert.equal(groupBlock.includes('onClick={() => notifyOnboardingQuickchatMode()}'), true);
  // 保存成功事件在 applyConfig / notify 之后派发。
  const applyIdx = pane.indexOf('applyConfig(next);', pane.indexOf('const saveDraft = async'));
  const notifyIdx = pane.indexOf("notify('success', t.savedNotice(modeLabels[next.mode], localizedAvatarName(next.selectedAvatar, language)));");
  const savedIdx = pane.indexOf('notifyOnboardingQuickchatSaved();', notifyIdx);
  assert.equal(applyIdx !== -1 && notifyIdx > applyIdx && savedIdx > notifyIdx, true);

  const dialog = readText('pages/settings/panes/quickchat/QuickChat.dialogs.tsx');
  assert.equal(dialog.includes('data-onboarding="quickchat-save-confirm"'), true);
  // 仅非 danger 的保存确认按钮带引导标记，恢复默认 / 删除确认不受影响。
  const markerIdx = dialog.indexOf('data-onboarding="quickchat-save-confirm"');
  const dangerIdx = dialog.indexOf('spec.danger ? (');
  assert.equal(dangerIdx !== -1 && markerIdx > dangerIdx, true);
  assert.equal(dialog.includes('className="btn btn-danger"'), true);
  assert.equal(dialog.includes('className="btn btn-primary"'), true);
});

test('onboarding module CSS uses semantic tokens and the integration hooks stay wired', () => {
  const css = readText('host/onboarding/OnboardingGuide.css');
  assert.equal(/#[0-9a-fA-F]{3,8}\b/.test(css), false);
  assert.equal(/rgba?\(|hsla?\(/.test(css), false);
  for (const token of [
    'var(--surface)',
    'var(--text-1)',
    'var(--text-2)',
    'var(--border)',
    'var(--radius-sm)',
    'var(--shadow-pop)',
    'var(--overlay-scrim)',
    'var(--accent)',
  ]) {
    assert.equal(css.includes(token), true, `missing ${token}`);
  }
  assert.equal(css.includes('--wh-onboarding-scrim'), true);
  assert.equal(
    css.includes('color-mix(in srgb, var(--text-1) 55%, transparent)'),
    true,
  );
  assert.equal(css.includes(":root[data-theme='dark'] .wh-onboarding-tour"), true);
  assert.equal(css.includes('fill: var(--wh-onboarding-scrim)'), true);
  assert.equal(css.includes(`.${ONBOARDING_SPOTLIGHT_RING_CLASS}`), true);
  assert.equal(css.includes('.wh-onboarding-spotlight {'), false);
  assert.equal(css.includes('outline-offset: 2px'), false);
  assert.equal(css.includes('position: fixed;'), true);
  assert.equal(css.includes('box-sizing: border-box;'), true);
  assert.equal(css.includes('border: 2px solid var(--accent);'), true);
  assert.equal(css.includes('border-radius: 10px;'), true);
  assert.equal(
    css.includes('box-shadow: 0 0 0 2px color-mix(in srgb, var(--accent) 18%, transparent);'),
    true,
  );
  assert.equal(css.includes('pointer-events: none;'), true);
  assert.equal(css.includes('z-index: 1039;'), true);
  assert.equal(css.includes('z-index: 1071;'), false);
  // popover 内的高亮目标（如账户菜单）需要 !important 才能压过 .um-item 的 box-shadow: none !important。
  assert.equal(
    css.includes('box-shadow: 0 0 0 999px var(--wh-onboarding-popover-scrim) !important;'),
    true,
  );
  assert.equal(css.includes('flex-wrap: wrap;'), true);
  assert.equal(css.includes('animation:'), true);
  assert.equal(css.includes('@keyframes wh-onboarding-panel-in'), true);
  assert.equal(css.includes('@keyframes wh-onboarding-mask-in'), true);
  assert.equal(css.includes('@media (prefers-reduced-motion: reduce)'), true);
  assert.equal(css.includes('animation: none'), true);

  const pane = readText('pages/settings/panes/models/ModelConfigPane.tsx');
  assert.equal(pane.includes('data-onboarding="model-header-new-provider"'), true);
  const dialog = readText('pages/settings/panes/models/ProviderDialog.tsx');
  assert.equal(dialog.includes('data-onboarding="provider-dialog-content"'), true);
  const palette = readText('host/CommandPalette.tsx');
  assert.equal(palette.includes('action:open-onboarding'), true);
  assert.equal(palette.includes('data-onboarding="header-search"'), true);
  for (const keyword of ['新手指引', '新手引导', '引导', '指引', '教程', 'onboarding', 'guide', 'help']) {
    assert.equal(palette.includes(keyword), true, `missing command keyword ${keyword}`);
  }
  const shell = readText('host/AppShell.tsx');
  assert.equal(shell.includes('<OnboardingGuide'), true);
  assert.equal(shell.includes('requestOnboardingHub'), true);
  assert.equal(shell.includes('requestOnboardingFullGuide'), true);
  assert.equal(shell.includes('requestOnboardingGuide'), true);
  assert.equal(shell.includes('onStartFullOnboarding='), true);
  assert.equal(shell.includes('onStartOnboardingGuide='), true);
  // 顶栏不再单独摆指南图标按钮，统一放到命令面板的「命令」标签后面。
  assert.equal(shell.includes('header-guide-entry'), false);
});
test('project stage preferences resume after quickchat, clear on novice restart, and stay hidden once resolved', () => {
  const baseInput = { hasAvailableModel: true, canConfigureModels: true };
  const unresolved = {
    version: 1,
    choice: 'novice',
    steps: { llmModel: 'completed', quickchatEntry: 'completed' },
  };
  const decision = resolveOnboardingEntry({ ...baseInput, rawPrefs: unresolved });
  assert.equal(decision.kind, 'guide');
  assert.equal(decision.kind === 'guide' && decision.stage, 'project');
  assert.deepEqual(decision.prefs, unresolved);

  assert.equal(PROJECT_CREATION_STEP, 'projectCreation');
  assert.equal(isProjectCreationResolved(unresolved), false);
  assert.equal(isProjectCreationResolved({ steps: { projectCreation: 'completed' } }), true);
  assert.equal(isProjectCreationResolved({ steps: { projectCreation: 'skipped' } }), true);
  assert.equal(isProjectCreationResolved(null), false);

  // 已解决 / 非新手 / 快捷对话跳过都不再引导项目。
  for (const rawPrefs of [
    {
      version: 1,
      choice: 'novice',
      steps: { llmModel: 'completed', quickchatEntry: 'completed', projectCreation: 'completed' },
    },
    {
      version: 1,
      choice: 'novice',
      steps: { llmModel: 'completed', quickchatEntry: 'completed', projectCreation: 'skipped' },
    },
    { version: 1, choice: 'veteran', steps: { llmModel: 'completed', quickchatEntry: 'completed' } },
    { version: 1, steps: { llmModel: 'completed', quickchatEntry: 'completed' } },
    { version: 1, choice: 'novice', steps: { llmModel: 'completed', quickchatEntry: 'skipped' } },
  ]) {
    assert.equal(resolveOnboardingEntry({ ...baseInput, rawPrefs }).kind, 'hidden');
  }

  // 模型池已有可用模型时静默补记 llmModel 完成，若快捷对话已完成则直接进入项目引导。
  const silentToProject = resolveOnboardingEntry({
    ...baseInput,
    rawPrefs: { version: 1, choice: 'novice', steps: { quickchatEntry: 'completed' } },
  });
  assert.equal(silentToProject.kind, 'guide');
  assert.equal(silentToProject.kind === 'guide' && silentToProject.stage, 'project');
  assert.deepEqual(silentToProject.prefs, {
    version: 1,
    choice: 'novice',
    steps: { quickchatEntry: 'completed', llmModel: 'completed' },
  });

  // 无模型配置权限时项目阶段也不弹；重选新手清理 projectCreation 状态。
  assert.equal(
    resolveOnboardingEntry({ ...baseInput, rawPrefs: unresolved, canConfigureModels: false }).kind,
    'hidden',
  );
  const restarted = chooseOnboardingPersona(unresolved, 'novice');
  assert.deepEqual(restarted, { version: 1, choice: 'novice', steps: {} });
});

test('project guide order, targets, tabs, events, click/skip rules and detailed copy are complete', () => {
  assert.equal(ONBOARDING_PROJECTS_PATH, '/projects');
  assert.equal(ONBOARDING_PROJECT_TAB_EVENT, 'wharttest:onboarding-project-tab');
  assert.equal(ONBOARDING_PROJECT_CREATED_EVENT, 'wharttest:onboarding-project-created');
  assert.deepEqual([...ONBOARDING_PROJECT_TABS], [
    'basic',
    'members',
    'tools',
    'plugins',
    'models',
    'outbound',
  ]);
  assert.deepEqual([...PROJECT_GUIDE_ORDER], [
    'projectIntro',
    'projectCreateEntry',
    'projectBasic',
    'projectName',
    'projectMembers',
    'projectTools',
    'projectPlugins',
    'projectModels',
    'projectOutbound',
    'projectSubmit',
    'projectDone',
  ]);

  assert.equal(initialProjectStep('/projects'), 'projectCreateEntry');
  assert.equal(initialProjectStep('/app/projects?from=nav'), 'projectCreateEntry');
  assert.equal(initialProjectStep('/settings/models'), 'projectIntro');
  assert.equal(initialProjectStep(''), 'projectIntro');
  assert.deepEqual(projectGuideOrder('/projects'), [
    'projectCreateEntry',
    'projectBasic',
    'projectName',
    'projectMembers',
    'projectTools',
    'projectPlugins',
    'projectModels',
    'projectOutbound',
    'projectSubmit',
    'projectDone',
  ]);
  assert.deepEqual(projectGuideOrder('/settings/quickchat'), [...PROJECT_GUIDE_ORDER]);

  for (const step of PROJECT_GUIDE_ORDER) {
    assert.equal(isProjectStep(step), true, step);
    assert.equal(isDialogStep(step), false, step);
    assert.equal(isQuickchatStep(step), false, step);
    for (const lang of ['zh', 'en'] as const) {
      const item = ONBOARDING_COPY[lang].steps[step];
      assert.ok(item.title.length > 0, `${lang}.${step}.title`);
      assert.ok(item.description.length > 0, `${lang}.${step}.description`);
    }
  }
  for (const step of [
    'projectBasic',
    'projectMembers',
    'projectTools',
    'projectPlugins',
    'projectModels',
    'projectOutbound',
  ] as const) {
    assert.equal(isProjectTabStep(step), true, step);
    assert.equal(isProjectDialogStep(step), true, step);
    assert.equal(nextProjectStep(step), PROJECT_GUIDE_ORDER[PROJECT_GUIDE_ORDER.indexOf(step) + 1], step);
  }
  assert.equal(isProjectTabStep('projectIntro'), false);
  assert.equal(isProjectTabStep('projectSubmit'), false);
  assert.equal(isProjectTabStep('projectName'), false);
  assert.equal(isProjectDialogStep('projectName'), true);
  assert.equal(isProjectDialogStep('projectSubmit'), true);
  assert.equal(isProjectDialogStep('projectDone'), false);
  assert.equal(nextProjectStep('projectIntro'), 'projectCreateEntry');
  assert.equal(nextProjectStep('projectBasic'), 'projectName');
  assert.equal(nextProjectStep('projectName'), 'projectMembers');
  assert.equal(nextProjectStep('projectSubmit'), 'projectDone');
  assert.equal(nextProjectStep('projectDone'), null);

  assert.equal(onboardingProjectTabForStep('projectBasic'), 'basic');
  assert.equal(onboardingProjectTabForStep('projectName'), 'basic');
  assert.equal(onboardingProjectTabForStep('projectMembers'), 'members');
  assert.equal(onboardingProjectTabForStep('projectTools'), 'tools');
  assert.equal(onboardingProjectTabForStep('projectPlugins'), 'plugins');
  assert.equal(onboardingProjectTabForStep('projectModels'), 'models');
  assert.equal(onboardingProjectTabForStep('projectOutbound'), 'outbound');
  assert.equal(onboardingProjectTabForStep('projectIntro'), null);
  assert.equal(onboardingProjectTabForStep('projectSubmit'), null);

  assert.deepEqual(parseOnboardingProjectTabDetail({ tab: 'members' }), { tab: 'members' });
  assert.deepEqual(parseOnboardingProjectTabDetail({ tab: 'outbound' }), { tab: 'outbound' });
  assert.equal(parseOnboardingProjectTabDetail({ tab: 'other' }), null);
  assert.equal(parseOnboardingProjectTabDetail({ tab: 1 }), null);
  assert.equal(parseOnboardingProjectTabDetail(null), null);
  assert.equal(parseOnboardingProjectTabDetail(['basic']), null);

  assert.equal(ONBOARDING_TARGETS.workspaceGroup, '[data-nav-group="workspace"]');
  assert.equal(ONBOARDING_TARGETS.projectCreateButton, '[data-onboarding="project-create-button"]');
  assert.equal(ONBOARDING_TARGETS.projectDialog, '[data-onboarding="project-dialog"]');
  assert.equal(ONBOARDING_TARGETS.projectTabBasic, '[data-onboarding="project-tab-basic"]');
  assert.equal(ONBOARDING_TARGETS.projectTabMembers, '[data-onboarding="project-tab-members"]');
  assert.equal(ONBOARDING_TARGETS.projectTabTools, '[data-onboarding="project-tab-tools"]');
  assert.equal(ONBOARDING_TARGETS.projectTabPlugins, '[data-onboarding="project-tab-plugins"]');
  assert.equal(ONBOARDING_TARGETS.projectTabModels, '[data-onboarding="project-tab-models"]');
  assert.equal(ONBOARDING_TARGETS.projectTabOutbound, '[data-onboarding="project-tab-outbound"]');
  assert.equal(ONBOARDING_TARGETS.projectBasicPane, '[data-onboarding="project-basic-pane"]');
  assert.equal(ONBOARDING_TARGETS.projectMembersPane, '[data-onboarding="project-members-pane"]');
  assert.equal(ONBOARDING_TARGETS.projectToolsPane, '[data-onboarding="project-tools-pane"]');
  assert.equal(ONBOARDING_TARGETS.projectPluginsPane, '[data-onboarding="project-plugins-pane"]');
  assert.equal(ONBOARDING_TARGETS.projectModelsPane, '[data-onboarding="project-models-pane"]');
  assert.equal(ONBOARDING_TARGETS.projectOutboundPane, '[data-onboarding="project-outbound-pane"]');
  assert.equal(ONBOARDING_TARGETS.projectNameField, '[data-onboarding="project-name-field"]');
  assert.equal(ONBOARDING_TARGETS.projectCreateSubmit, '[data-onboarding="project-create-submit"]');
  assert.equal(onboardingStepTarget('projectIntro'), '[data-nav-group="workspace"]');
  assert.equal(onboardingStepTarget('projectCreateEntry'), '[data-onboarding="project-create-button"]');
  assert.equal(onboardingStepTarget('projectBasic'), '[data-onboarding="project-basic-pane"]');
  assert.equal(onboardingStepTarget('projectName'), '[data-onboarding="project-name-field"]');
  assert.equal(onboardingStepTarget('projectMembers'), '[data-onboarding="project-members-pane"]');
  assert.equal(onboardingStepTarget('projectTools'), '[data-onboarding="project-tools-pane"]');
  assert.equal(onboardingStepTarget('projectPlugins'), '[data-onboarding="project-plugins-pane"]');
  assert.equal(onboardingStepTarget('projectModels'), '[data-onboarding="project-models-pane"]');
  assert.equal(onboardingStepTarget('projectOutbound'), '[data-onboarding="project-outbound-pane"]');
  assert.equal(onboardingStepTarget('projectSubmit'), '[data-onboarding="project-create-submit"]');
  assert.equal(onboardingStepTarget('projectDone'), null);

  for (const step of ['projectIntro', 'projectCreateEntry', 'projectSubmit'] as const) {
    assert.equal(onboardingTargetClickAdvances(step), true, step);
  }
  // 六个页签内容面板与项目名称输入、完成步都保留原生交互，不按点击目标推进。
  for (const step of [
    'projectBasic',
    'projectName',
    'projectMembers',
    'projectTools',
    'projectPlugins',
    'projectModels',
    'projectOutbound',
    'projectDone',
  ] as const) {
    assert.equal(onboardingTargetClickAdvances(step), false, step);
  }

  // 详细文案覆盖六个页签的关键字段与规则。
  assert.equal(ONBOARDING_COPY.zh.createProject, '创建项目');
  assert.equal(ONBOARDING_COPY.en.createProject, 'Create project');
  assert.equal(ONBOARDING_COPY.zh.steps.projectBasic.description.includes('40'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectBasic.description.includes('64'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectBasic.description.includes('不可修改'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectBasic.description.includes('240'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectMembers.description.includes('管理员'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectMembers.description.includes('负责人'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectMembers.description.includes('至少保留 1 名成员'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectTools.description.includes('按项目授权'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectTools.description.includes('Skill'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectPlugins.description.includes('平台已启用'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectPlugins.description.includes('默认勾选'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectModels.description.includes('项目自定义模型'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectModels.description.includes('平台默认'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectOutbound.description.includes('CIDR'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectOutbound.description.includes('主机名'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectOutbound.description.includes('都会被拒绝'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectSubmit.description.includes('创建项目'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectDone.description.includes('完成'), true);
  assert.equal(ONBOARDING_COPY.en.steps.projectBasic.description.includes('40'), true);
  assert.equal(ONBOARDING_COPY.en.steps.projectOutbound.description.includes('CIDR'), true);
  assert.equal(ONBOARDING_COPY.en.steps.projectDone.title, 'Project created');
  assert.equal(ONBOARDING_COPY.zh.steps.projectName.title, '填写项目名称');
  assert.equal(ONBOARDING_COPY.zh.steps.projectName.description.includes('必填'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectName.description.includes('40'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectName.description.includes('项目标识'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectName.description.includes('项目描述'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectName.description.includes('回车'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectName.description.includes('下一步'), true);
  assert.equal(ONBOARDING_COPY.en.steps.projectName.title, 'Enter the project name');
  assert.equal(ONBOARDING_COPY.en.steps.projectName.description.includes('40'), true);
  assert.equal(ONBOARDING_COPY.en.steps.projectName.description.includes('Enter'), true);

  // 六个页签的详细操作说明：面板内如何操作、默认值与注意事项。
  assert.equal(ONBOARDING_COPY.zh.steps.projectBasic.description.includes('聚焦项目名称输入框'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectMembers.description.includes('「添加」'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectMembers.description.includes('设为负责人'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectMembers.description.includes('移除成员'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectTools.description.includes('继承平台全部'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectTools.description.includes('全部放行'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectTools.description.includes('全部禁用'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectPlugins.description.includes('全选'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectPlugins.description.includes('清空'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectModels.description.includes('全部已启用模型'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectModels.description.includes('指定可用模型'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectModels.description.includes('项目默认对话模型'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectOutbound.description.includes('回车'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectOutbound.description.includes('「添加」'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectOutbound.description.includes('删除已有条目'), true);
  assert.equal(ONBOARDING_COPY.en.steps.projectMembers.description.includes('"Add"'), true);
  assert.equal(ONBOARDING_COPY.en.steps.projectOutbound.description.includes('Enter'), true);
});

test('project onboarding markers and events are wired across ProjectsPage, ProjectDialog and OnboardingGuide', () => {
  const page = readText('pages/projects/ProjectsPage.tsx');
  assert.equal(page.includes('ONBOARDING_PROJECT_CREATED_EVENT'), true);
  assert.equal(page.includes('data-onboarding="project-create-button"'), true);
  const createStart = page.indexOf('const createProject = async');
  const createEnd = page.indexOf('const updateProject = async', createStart);
  assert.notEqual(createStart, -1);
  assert.notEqual(createEnd, -1);
  const createBlock = page.slice(createStart, createEnd);
  const apiIndex = createBlock.indexOf('await projectsApi.create(draft);');
  const reloadIndex = createBlock.indexOf('await reload();');
  const eventIndex = createBlock.indexOf(
    'window.dispatchEvent(new CustomEvent(ONBOARDING_PROJECT_CREATED_EVENT));',
  );
  assert.equal(apiIndex !== -1 && reloadIndex > apiIndex && eventIndex > reloadIndex, true);

  const drawer = readText('pages/projects/ProjectsPage.drawer.tsx');
  for (const token of [
    'ONBOARDING_PROJECT_TAB_EVENT',
    'parseOnboardingProjectTabDetail',
    'data-onboarding="project-dialog"',
    'data-onboarding={`project-tab-${tabId}`}',
    "data-onboarding={mode === 'create' ? 'project-create-submit' : undefined}",
    'setTab(detail.tab)',
    'window.addEventListener(ONBOARDING_PROJECT_TAB_EVENT, handleTab)',
    'window.removeEventListener(ONBOARDING_PROJECT_TAB_EVENT, handleTab)',
  ]) {
    assert.equal(drawer.includes(token), true, `drawer missing ${token}`);
  }
  const dialogIndex = drawer.indexOf('data-onboarding="project-dialog"');
  const tabsIndex = drawer.indexOf('className="prj-dialog-tabs"', dialogIndex);
  const submitIndex = drawer.indexOf('project-create-submit');
  assert.equal(dialogIndex !== -1 && tabsIndex > dialogIndex && submitIndex !== -1, true);

  const panes = readText('pages/projects/ProjectsPage.drawer.panes.tsx');
  for (const marker of [
    'project-basic-pane',
    'project-members-pane',
    'project-tools-pane',
    'project-plugins-pane',
    'project-models-pane',
    'project-outbound-pane',
  ]) {
    assert.equal(
      panes.includes(`<div className="prj-pane-stack" data-onboarding="${marker}">`),
      true,
      `pane missing ${marker}`,
    );
  }
  assert.equal(panes.includes('data-onboarding="project-name-field"'), true);
});

test('OnboardingGuide wires the project stage: quickchat transition, dialog observer, tab dispatch, pause and finish', () => {
  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  for (const token of [
    'ONBOARDING_PROJECTS_PATH',
    'ONBOARDING_PROJECT_TAB_EVENT',
    'ONBOARDING_PROJECT_CREATED_EVENT',
    'PROJECT_CREATION_STEP',
    'isProjectStep',
    'isProjectDialogStep',
    'isProjectTabStep',
    'onboardingProjectTabForStep',
    'projectGuideOrder',
    'startProjectGuide',
    'finishProjectGuide',
    "if (decision.stage === 'project') startProjectGuide(pathRef.current);",
    "Boolean(document.querySelector(ONBOARDING_TARGETS.projectDialog))",
    "if (current === 'projectCreateEntry') setStep('projectBasic');",
    "if (current === 'projectDone') return;",
    "window.addEventListener(ONBOARDING_PROJECT_CREATED_EVENT, handleProjectCreated)",
    "window.removeEventListener(ONBOARDING_PROJECT_CREATED_EVENT, handleProjectCreated)",
    "markOnboardingStep(prefsRef.current, PROJECT_CREATION_STEP, 'completed')",
    "setStep('projectDone')",
    "setStep('projectCreateEntry')",
    "setStep('projectBasic')",
    'new CustomEvent(ONBOARDING_PROJECT_TAB_EVENT, { detail: { tab } })',
    "stepAt === 'projectIntro'",
    "stepAt === 'projectCreateEntry'",
    "stepAt === 'projectSubmit'",
    "stepAt === 'projectDone'",
    'nextProjectStep(stepAt)',
    'ONBOARDING_TARGETS.projectCreateButton',
    'ONBOARDING_TARGETS.projectCreateSubmit',
    "finishProjectGuide(stepAt === 'projectDone' ? 'completed' : 'skipped')",
    "finishProjectGuide(current === 'projectDone' ? 'completed' : 'skipped')",
    'navigate(ONBOARDING_PROJECTS_PATH)',
    'startProjectGuide(ONBOARDING_PROJECTS_PATH)',
    "step === 'done' || step === 'quickchatDone' || step === 'projectDone'",
    "stepKey === 'done' || stepKey === 'projectDone'",
  ]) {
    assert.equal(guide.includes(token), true, `missing ${token}`);
  }

  // quickchatDone 为过渡步：写 quickchatEntry=completed、导航到 /projects 并进入项目引导，不再结束引导。
  const quickStart = guide.indexOf("if (stepAt === 'quickchatDone')");
  const quickEnd = guide.indexOf("if (stepAt === 'projectIntro')", quickStart);
  assert.notEqual(quickStart, -1);
  assert.notEqual(quickEnd, -1);
  const quickBlock = guide.slice(quickStart, quickEnd);
  assert.equal(quickBlock.includes("markOnboardingStep(current, QUICKCHAT_ENTRY_STEP, 'completed')"), true);
  assert.equal(quickBlock.includes('writeOnboardingPrefs(next)'), true);
  assert.equal(quickBlock.includes('navigate(ONBOARDING_PROJECTS_PATH)'), true);
  assert.equal(quickBlock.includes('startProjectGuide(ONBOARDING_PROJECTS_PATH)'), true);
  assert.equal(quickBlock.includes('finishQuickchatGuide'), false);

  // 项目入口与六个页签步骤：入口点击创建按钮，页签步骤推进到下一步，提交点击创建按钮，完成步结束并写 completed。
  const introStart = guide.indexOf("if (stepAt === 'projectIntro')");
  const submitStart = guide.indexOf("if (stepAt === 'projectSubmit')", introStart);
  assert.notEqual(introStart, -1);
  assert.notEqual(submitStart, -1);
  const introBlock = guide.slice(introStart, submitStart);
  assert.equal(introBlock.includes('navigate(ONBOARDING_PROJECTS_PATH)'), true);
  assert.equal(introBlock.includes('setPageOrder(projectGuideOrder(ONBOARDING_PROJECTS_PATH))'), true);
  assert.equal(introBlock.includes("setStep('projectCreateEntry')"), true);
  assert.equal(introBlock.includes('ONBOARDING_TARGETS.projectCreateButton'), true);
  assert.equal(introBlock.includes('isProjectTabStep(stepAt)'), true);
  assert.equal(introBlock.includes('nextProjectStep(stepAt)'), true);

  const submitEnd = guide.indexOf("if (stepAt === 'projectDone')", submitStart);
  assert.notEqual(submitEnd, -1);
  const submitBlock = guide.slice(submitStart, submitEnd);
  assert.equal(submitBlock.includes('ONBOARDING_TARGETS.projectCreateSubmit'), true);
  assert.equal(submitBlock.includes('?.click();'), true);
  assert.equal(submitBlock.includes('setStep('), false);

  const doneStart = submitEnd;
  const genericStart = guide.indexOf("finishGuide('completed')", doneStart);
  assert.notEqual(genericStart, -1);
  const doneBlock = guide.slice(doneStart, genericStart);
  assert.equal(doneBlock.includes("finishProjectGuide('completed')"), true);

  // 项目弹窗观察器：仅项目步骤启用；打开进入 projectBasic，取消关闭回到 projectCreateEntry 并解除暂停。
  const observerStart = guide.indexOf('/* 观察新建项目弹窗');
  const tabStart = guide.indexOf('/* 进入项目弹窗内的页签步骤', observerStart);
  assert.notEqual(observerStart, -1);
  assert.notEqual(tabStart, -1);
  const observerBlock = guide.slice(observerStart, tabStart);
  assert.equal(
    observerBlock.includes("if (phase !== 'guide' || !isPlatform || !isProjectStep(stepRef.current)) {"),
    true,
  );
  assert.equal(observerBlock.includes('new MutationObserver(sync)'), true);
  assert.equal(observerBlock.includes('observer.observe(document.body, { childList: true, subtree: true });'), true);
  assert.equal(observerBlock.includes("if (current === 'projectCreateEntry') setStep('projectBasic');"), true);
  assert.equal(observerBlock.includes('setOverlayPaused(false);'), true);
  assert.equal(observerBlock.includes("setStep('projectCreateEntry');"), true);
  const cancelStart = observerBlock.indexOf("if (current === 'projectDone') return;");
  assert.notEqual(cancelStart, -1);
  const cancelBlock = observerBlock.slice(cancelStart);
  assert.equal(cancelBlock.includes('setOverlayPaused(false);'), true);
  assert.equal(cancelBlock.includes("setStep('projectCreateEntry');"), true);

  // 页签自动切换：进入页签步骤即派发事件。
  const tabEffectStart = tabStart;
  const createdStart = guide.indexOf('/* 新建项目创建成功后', tabEffectStart);
  assert.notEqual(createdStart, -1);
  const tabEffect = guide.slice(tabEffectStart, createdStart);
  assert.equal(tabEffect.includes('onboardingProjectTabForStep(step)'), true);
  assert.equal(tabEffect.includes('new CustomEvent(ONBOARDING_PROJECT_TAB_EVENT, { detail: { tab } })'), true);

  // 创建成功事件：写 projectCreation=completed、解除暂停并切到最终完成步。
  const createdEnd = guide.indexOf("/* 处于「拉取模型列表」步骤时", createdStart);
  assert.notEqual(createdEnd, -1);
  const createdBlock = guide.slice(createdStart, createdEnd);
  assert.equal(createdBlock.includes("markOnboardingStep(prefsRef.current, PROJECT_CREATION_STEP, 'completed')"), true);
  assert.equal(createdBlock.includes('writeOnboardingPrefs(next)'), true);
  assert.equal(createdBlock.includes('setOverlayPaused(false)'), true);
  assert.equal(createdBlock.includes("setStep('projectDone')"), true);

  // 跳过项目步骤直接关闭并结算 projectCreation（重看已完成项保留 completed）；关闭时 projectDone 记 completed、其余记 skipped。
  const skipStart = guide.indexOf('const handleSkip = useCallback(');
  const skipEnd = guide.indexOf('/* 点击高亮目标等价于', skipStart);
  assert.notEqual(skipStart, -1);
  assert.notEqual(skipEnd, -1);
  const handleSkip = guide.slice(skipStart, skipEnd);
  assert.equal(handleSkip.includes('if (isProjectStep(stepAt))'), true);
  assert.equal(handleSkip.includes("finishProjectGuide(stepAt === 'projectDone' ? 'completed' : 'skipped')"), true);
  assert.equal(handleSkip.includes('setOverlayPaused(false)'), true);
  const closeStart = guide.indexOf('const handleTourClose = useCallback(');
  const closeEnd = guide.indexOf('return (', closeStart);
  assert.notEqual(closeStart, -1);
  assert.notEqual(closeEnd, -1);
  const handleClose = guide.slice(closeStart, closeEnd);
  assert.equal(handleClose.includes("finishProjectGuide(current === 'projectDone' ? 'completed' : 'skipped')"), true);

  // 最终完成步主按钮「完成」；quickchatDone 主按钮已改为「下一步」；projectSubmit 主按钮文案为「创建项目」。
  const doneActionStart = guide.indexOf("if (stepAt === 'projectDone')", guide.indexOf('actionsRender={'));
  assert.notEqual(doneActionStart, -1);
  const doneAction = guide.slice(doneActionStart, guide.indexOf("if (stepAt === 'quickchatConfirm')", doneActionStart));
  assert.equal(doneAction.includes('{hasNextAfterProject ? copy.next : copy.finish}'), true);
  const quickActionStart = guide.indexOf("if (stepAt === 'quickchatDone')", guide.indexOf('actionsRender={'));
  const projectActionStart = guide.indexOf("if (stepAt === 'projectDone')", quickActionStart);
  assert.notEqual(quickActionStart, -1);
  assert.notEqual(projectActionStart, -1);
  const quickAction = guide.slice(quickActionStart, projectActionStart);
  assert.equal(quickAction.includes('{hasNextAfterQuickchat ? copy.next : copy.finish}'), true);
  assert.equal(guide.includes("stepAt === 'projectSubmit'"), true);
  assert.equal(guide.includes('copy.createProject'), true);

  // 项目阶段在自动续引导时按当前路径选择起始步骤（/projects 从入口开始，否则先高亮侧栏分组）。
  assert.equal(guide.includes('initialProjectStep'), false);
  assert.equal(guide.includes('projectGuideOrder(rawPath)'), true);
});

test('projectName step highlights the name field, focuses it, stays native on click and advances via Enter or Next', () => {
  const pane = readText('pages/projects/ProjectsPage.drawer.panes.tsx');
  const marker = pane.indexOf('data-onboarding="project-name-field"');
  assert.notEqual(marker, -1);
  assert.equal(
    pane.includes('<div className="prj-field" data-onboarding="project-name-field">'),
    true,
  );
  const fieldStart = pane.lastIndexOf('<div className="prj-field"', marker);
  const labelStart = pane.indexOf('htmlFor="projects-name"', fieldStart);
  const inputStart = pane.indexOf('id="projects-name"', labelStart);
  assert.equal(fieldStart !== -1 && labelStart > fieldStart && inputStart > labelStart, true);

  // 步骤顺序：基本信息 → 项目名称 → 成员管理；目标落在名称输入框所在字段，页签仍为基本信息。
  assert.equal(nextProjectStep('projectBasic'), 'projectName');
  assert.equal(nextProjectStep('projectName'), 'projectMembers');
  assert.equal(onboardingStepTarget('projectName'), '[data-onboarding="project-name-field"]');
  assert.equal(onboardingProjectTabForStep('projectName'), 'basic');
  assert.equal(isProjectStep('projectName'), true);
  assert.equal(isProjectDialogStep('projectName'), true);
  assert.equal(isProjectTabStep('projectName'), false);
  assert.equal(onboardingTargetClickAdvances('projectName'), false);
  assert.equal(isOnboardingEnterStep('projectName'), true);
  assert.equal(onboardingEnterAdvance('projectName'), 'projectMembers');

  // 文案：必填 40 字示例、项目标识自动生成且创建后不可改、描述可选、回车 / 下一步继续。
  for (const lang of ['zh', 'en'] as const) {
    const item = ONBOARDING_COPY[lang].steps.projectName;
    assert.ok(item.title.length > 0, `${lang}.projectName.title`);
    assert.ok(item.description.length > 0, `${lang}.projectName.description`);
  }
  assert.equal(ONBOARDING_COPY.zh.steps.projectName.description.includes('电商平台核心项目'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectName.description.includes('留空会自动生成'), true);
  assert.equal(ONBOARDING_COPY.zh.steps.projectName.description.includes('创建后不可修改'), true);
  assert.equal(ONBOARDING_COPY.en.steps.projectName.description.includes('Core E-commerce Platform'), true);

  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  // 进入 projectName 时聚焦名称输入框（由切页签事件保证基本信息页签激活）。
  for (const token of [
    "step !== 'projectName'",
    'ONBOARDING_TARGETS.projectNameField',
    "field?.querySelector<HTMLInputElement>('input')",
    'input.focus()',
    "if (isProjectTabStep(stepAt) || stepAt === 'projectName')",
    'nextProjectStep(stepAt)',
  ]) {
    assert.equal(guide.includes(token), true, `missing ${token}`);
  }
  // Enter 监听沿用统一输入步骤实现：输入框原生可编辑，回车阻止表单提交并推进到下一步。
  assert.equal(guide.includes('const next = onboardingEnterAdvance(step);'), true);
  assert.equal(guide.includes("if (event.key !== 'Enter') return;"), true);
  assert.equal(guide.includes('if (event.isComposing || event.keyCode === 229) return;'), true);
  assert.equal(guide.includes('if (!origin?.closest(selector)) return;'), true);
  assert.equal(guide.includes('event.preventDefault();'), true);
  assert.equal(guide.includes('setStep(next);'), true);
});

test('project tab steps highlight their content panes and leave pane controls native', () => {
  const panes = readText('pages/projects/ProjectsPage.drawer.panes.tsx');
  const cases = [
    ['projectBasic', 'basic', 'project-basic-pane'],
    ['projectMembers', 'members', 'project-members-pane'],
    ['projectTools', 'tools', 'project-tools-pane'],
    ['projectPlugins', 'plugins', 'project-plugins-pane'],
    ['projectModels', 'models', 'project-models-pane'],
    ['projectOutbound', 'outbound', 'project-outbound-pane'],
  ] as const;
  for (const [step, tab, pane] of cases) {
    assert.equal(isProjectStep(step), true, step);
    assert.equal(isProjectTabStep(step), true, step);
    assert.equal(isProjectDialogStep(step), true, step);
    assert.equal(onboardingProjectTabForStep(step), tab, step);
    assert.equal(onboardingStepTarget(step), `[data-onboarding="${pane}"]`, step);
    // 面板内含输入 / 勾选 / 添加 / 删除控件：保留原生交互，不拦截点击。
    assert.equal(onboardingTargetClickAdvances(step), false, step);
    assert.equal(
      panes.includes(`<div className="prj-pane-stack" data-onboarding="${pane}">`),
      true,
      `missing pane marker ${pane}`,
    );
  }
  // 项目阶段只有入口与创建提交仍遵循「点击高亮目标等价主按钮」。
  for (const step of ['projectIntro', 'projectCreateEntry', 'projectSubmit'] as const) {
    assert.equal(onboardingTargetClickAdvances(step), true, step);
  }
  for (const step of ['projectName', 'projectDone'] as const) {
    assert.equal(onboardingTargetClickAdvances(step), false, step);
  }
  // 顺序仍为 基本信息 → 项目名称 → 成员 → 工具 → 插件 → 模型 → 访问名单 → 提交 → 完成。
  assert.deepEqual([...PROJECT_GUIDE_ORDER].slice(2, 9), [
    'projectBasic',
    'projectName',
    'projectMembers',
    'projectTools',
    'projectPlugins',
    'projectModels',
    'projectOutbound',
  ]);
  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  assert.equal(
    guide.includes("if (!showTour || phase !== 'guide' || !onboardingTargetClickAdvances(step))"),
    true,
  );
  // 页签内容步骤仍通过自动切页签事件展示对应面板。
  assert.equal(guide.includes('onboardingProjectTabForStep(step)'), true);
});

test('onboarding registry supports permission filtering, full vs single orchestration, and outcome preservation', () => {
  assert.deepEqual(
    ONBOARDING_GUIDES.map((guide) => guide.id),
    ['llmModel', 'quickchatEntry', 'projectCreation'],
  );
  assert.equal(getOnboardingGuideMeta('projectCreation')?.entryPath, ONBOARDING_PROJECTS_PATH);
  assert.equal(guideIdFromStage('llmModel'), 'llmModel');
  assert.equal(guideIdFromStage('quickchat'), 'quickchatEntry');
  assert.equal(guideIdFromStage('project'), 'projectCreation');

  const allPerms = {
    canConfigureModels: true,
    canConfigureQuickchat: true,
    canCreateProject: true,
  };
  const projectOnlyPerms = {
    canConfigureModels: false,
    canConfigureQuickchat: true,
    canCreateProject: true,
  };
  const modelOnlyPerms = {
    canConfigureModels: true,
    canConfigureQuickchat: false,
    canCreateProject: false,
  };

  assert.deepEqual(
    filterAvailableOnboardingGuides(allPerms, 'platform').map((guide) => guide.id),
    ['llmModel', 'quickchatEntry', 'projectCreation'],
  );
  assert.deepEqual(
    filterAvailableOnboardingGuides(projectOnlyPerms, 'platform').map((guide) => guide.id),
    ['quickchatEntry', 'projectCreation'],
  );
  assert.deepEqual(filterAvailableOnboardingGuides(allPerms, 'project'), []);

  // 完整主线进度与起点计算：优先跳过已完成项；全完成时从首项重走。
  const partialPrefs = {
    version: 1,
    choice: 'novice',
    steps: { llmModel: 'completed', quickchatEntry: 'skipped' },
  };
  const availableAll = filterAvailableOnboardingGuides(allPerms, 'platform');
  assert.equal(resolveOnboardingGuideStatus(partialPrefs, 'llmModel'), 'completed');
  assert.equal(resolveOnboardingGuideStatus(partialPrefs, 'quickchatEntry'), 'skipped');
  assert.equal(resolveOnboardingGuideStatus(partialPrefs, 'projectCreation'), 'todo');
  assert.equal(countCompletedOnboardingGuides(availableAll, partialPrefs), 1);
  assert.equal(resolveFullFlowStartGuide(allPerms, partialPrefs), 'quickchatEntry');
  assert.equal(
    resolveFullFlowStartGuide(allPerms, {
      version: 1,
      steps: { llmModel: 'completed', quickchatEntry: 'completed', projectCreation: 'completed' },
    }),
    'llmModel',
  );
  assert.equal(nextFullFlowGuide('llmModel', allPerms), 'quickchatEntry');
  assert.equal(
    nextFullFlowGuide('llmModel', {
      canConfigureModels: true,
      canConfigureQuickchat: false,
      canCreateProject: true,
    }),
    'projectCreation',
  );
  assert.equal(nextFullFlowGuide('llmModel', modelOnlyPerms), null);
  assert.equal(nextFullFlowGuide('projectCreation', allPerms), null);

  // 单项结束 / 关闭只更新当前项，且 preserveCompleted 不把 completed 降级为 skipped。
  const preserved = applyGuideOutcome(partialPrefs, 'llmModel', 'skipped', {
    preserveCompleted: true,
  });
  assert.equal(preserved.steps.llmModel, 'completed');
  assert.equal(preserved.steps.quickchatEntry, 'skipped');
  const completedProject = applyGuideOutcome(partialPrefs, 'projectCreation', 'completed', {
    preserveCompleted: true,
  });
  assert.equal(completedProject.steps.llmModel, 'completed');
  assert.equal(completedProject.steps.quickchatEntry, 'skipped');
  assert.equal(completedProject.steps.projectCreation, 'completed');

  // 登录自动续接：没有 project.create 权限时，模型 + 快捷对话完成后自动隐藏，不会卡在项目按钮。
  assert.deepEqual(
    resolveAutoOnboardingEntry({
      rawPrefs: {
        version: 1,
        choice: 'novice',
        steps: { llmModel: 'completed', quickchatEntry: 'completed' },
      },
      hasAvailableModel: true,
      perms: {
        canConfigureModels: true,
        canConfigureQuickchat: true,
        canCreateProject: false,
      },
    }),
    {
      kind: 'hidden',
      prefs: {
        version: 1,
        choice: 'novice',
        steps: { llmModel: 'completed', quickchatEntry: 'completed' },
      },
    },
  );
  assert.equal(
    resolveAutoOnboardingEntry({
      rawPrefs: { version: 1, choice: 'novice', steps: {} },
      hasAvailableModel: false,
      perms: projectOnlyPerms,
    }).kind,
    'hidden',
  );
  assert.deepEqual(
    resolveAutoOnboardingEntry({
      rawPrefs: {
        version: 1,
        choice: 'novice',
        steps: { llmModel: 'completed' },
      },
      hasAvailableModel: true,
      perms: {
        canConfigureModels: true,
        canConfigureQuickchat: false,
        canCreateProject: true,
      },
    }),
    {
      kind: 'guide',
      guideId: 'projectCreation',
      stage: 'project',
      prefs: {
        version: 1,
        choice: 'novice',
        steps: { llmModel: 'completed' },
      },
    },
  );
});

test('command palette guides tab, hub dialog, and standalone guide entries stay wired', () => {
  const hub = readText('host/onboarding/OnboardingHubDialog.tsx');
  assert.equal(hub.includes('data-onboarding-guide-item={guide.id}'), true);
  assert.equal(hub.includes('onStartFull'), true);
  assert.equal(hub.includes('onStartSingle(guide.id)'), true);

  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  assert.equal(guide.includes('export function requestOnboardingHub()'), true);
  assert.equal(guide.includes('export function requestOnboardingFullGuide()'), true);
  assert.equal(guide.includes('export function requestOnboardingGuide('), true);
  assert.equal(guide.includes('export function getOnboardingPrefsSnapshot()'), true);
  assert.equal(guide.includes('export function subscribeOnboardingPrefs('), true);
  assert.equal(guide.includes('<OnboardingHubDialog'), true);
  assert.equal(guide.includes('ONBOARDING_TARGETS.searchTrigger'), true);
  assert.equal(guide.includes('resolveAutoOnboardingEntry'), true);

  const palette = readText('host/CommandPalette.tsx');
  assert.equal(palette.includes('data-onboarding="palette-guides-tab"'), true);
  // 「指引」标签紧跟在 SEARCH_SCOPES（含「命令」）后面。
  assert.equal(
    palette.indexOf('data-onboarding="palette-guides-tab"') > palette.indexOf('SEARCH_SCOPES.map'),
    true,
  );
  assert.equal(palette.includes("id: 'guide:full'"), true);
  assert.equal(palette.includes('id: `guide:single:${spec.id}`'), true);
  assert.equal(palette.includes('action:onboarding-guide:${guideId}'), true);
  assert.equal(palette.includes('onStartFullOnboarding()'), true);
  assert.equal(palette.includes('onStartOnboardingGuide(spec.id)'), true);

  assert.deepEqual(
    collectKeys(PALETTE_COPY.en.onboardingGuides),
    collectKeys(PALETTE_COPY.zh.onboardingGuides),
  );
  assert.equal(PALETTE_COPY.zh.guidesTab, '指引');
  assert.equal(PALETTE_COPY.en.guidesTab, 'Guides');
  for (const id of ['llmModel', 'quickchatEntry', 'projectCreation'] as const) {
    assert.ok(PALETTE_COPY.zh.onboardingGuides[id].label.length > 0);
    assert.ok(PALETTE_COPY.zh.onboardingGuides[id].summary.length > 0);
    assert.ok(PALETTE_COPY.en.onboardingGuides[id].label.length > 0);
    assert.ok(PALETTE_COPY.en.onboardingGuides[id].summary.length > 0);
  }
});

test('onboarding guide and all entry points are gated to the system initial account', () => {
  assert.equal(canUseOnboardingForAccount(true), true);
  assert.equal(canUseOnboardingForAccount(false), false);

  const auth = readText('host/AuthProvider.tsx');
  assert.equal(auth.includes('isInitialAccount: boolean;'), true);
  assert.equal(auth.includes('isInitialAccount: session.isInitialAccount === true'), true);

  const api = readText('lib/api.ts');
  assert.equal(api.includes('isInitialAccount?: boolean;'), true);

  const shell = readText('host/AppShell.tsx');
  assert.equal(shell.includes('user?.isInitialAccount === true'), true);
  assert.equal(shell.includes('canUseOnboardingForAccount(initialAccount)'), true);
  assert.equal(shell.includes('initialAccount={initialAccount}'), true);

  const guide = readText('host/onboarding/OnboardingGuide.tsx');
  assert.equal(guide.includes('initialAccount: boolean;'), true);
  assert.equal(guide.includes('canUseOnboardingForAccount(initialAccount)'), true);
});
