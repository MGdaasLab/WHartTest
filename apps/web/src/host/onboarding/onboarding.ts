/*
 * 新手指引的零依赖状态模型（纯函数，供宿主组件与 node:test 单测共用）。
 *
 * 偏好结构（存 /api/v1/me/ui-prefs/onboarding）：
 * { version: 1, choice?: 'novice' | 'veteran', steps: { llmModel?: 'completed' | 'skipped', quickchatEntry?: 'completed' | 'skipped', projectCreation?: 'completed' | 'skipped' } }
 * - choice：登录后首次弹窗的「新手 / 老手」选择；老手不再自动弹引导。
 * - steps.llmModel：第 1 步（模型配置）的完成 / 跳过状态；completed / skipped 都不再自动弹出。
 * - steps.quickchatEntry：第 2 步（快捷对话入口位置）的完成 / 跳过状态；仅在新手模型配置完成后继续引导。
 * - steps.projectCreation：第 3 步（新建项目与六个配置页签）的完成 / 跳过状态；仅在新手模型与快捷对话都完成后继续引导。
 * - 后续步骤可在 steps 下追加同形态字段；规范化时保留任意合法步骤键，避免旧客户端写回时丢掉新字段。
 */
export type OnboardingChoice = 'novice' | 'veteran';
export type OnboardingStepState = 'completed' | 'skipped';
export type OnboardingEntryDecisionKind = 'hidden' | 'completed-silently' | 'chooser' | 'guide';
export type OnboardingGuideStage = 'llmModel' | 'quickchat' | 'project';
export const ONBOARDING_PREF_VERSION = 1 as const;
export const LLM_MODEL_STEP = 'llmModel' as const;
export const QUICKCHAT_ENTRY_STEP = 'quickchatEntry' as const;
export const PROJECT_CREATION_STEP = 'projectCreation' as const;
export const ONBOARDING_MODEL_CONFIG_PATH = '/settings/models';
/**
 * 对话形象所在的深链落点。引导把它当作「已经在账号设置的对话形象分区里」的信号传进步骤序列，
 * 不再拿它和地址栏比：对话形象住在头像菜单「账号设置」弹窗里，弹窗打开后地址仍是原来那一页。
 */
export const ONBOARDING_QUICKCHAT_CONFIG_PATH = '/settings/quickchat';
export const ONBOARDING_PROJECTS_PATH = '/projects';
/** 项目弹窗内自动切页签事件（OnboardingGuide → ProjectDialog，detail 为 { tab }）。 */
export const ONBOARDING_PROJECT_TAB_EVENT = 'wharttest:onboarding-project-tab';
/** 项目创建成功后派发（ProjectsPage → OnboardingGuide），引导切换到最终完成步。 */
export const ONBOARDING_PROJECT_CREATED_EVENT = 'wharttest:onboarding-project-created';
export const ONBOARDING_PROJECT_TABS = [
  'basic',
  'members',
  'tools',
  'plugins',
  'models',
  'outbound',
] as const;
export type OnboardingProjectTab = (typeof ONBOARDING_PROJECT_TABS)[number];
export interface OnboardingProjectTabDetail {
  tab: OnboardingProjectTab;
}
/** 弹窗内下拉框完成选择后派发的轻量自定义事件（ProviderDialog → OnboardingGuide）。 */
export const ONBOARDING_SELECT_EVENT = 'wharttest:onboarding-select';
/** 快捷对话页选择入口位置（onChange / onClick）后派发，通知引导自动进入保存步骤。 */
export const ONBOARDING_QUICKCHAT_MODE_EVENT = 'wharttest:onboarding-quickchat-mode';
/** 快捷对话设置保存成功后派发，通知引导进入完成步骤并记录 quickchatEntry=completed。 */
export const ONBOARDING_QUICKCHAT_SAVED_EVENT = 'wharttest:onboarding-quickchat-saved';
/** 保存按钮禁用（无未保存更改）时，引导主按钮请求快捷对话页打开保存确认弹窗。 */
export const ONBOARDING_QUICKCHAT_SAVE_REQUEST_EVENT = 'wharttest:onboarding-quickchat-save-request';
export type OnboardingSelectField = 'preset' | 'protocol';
export interface OnboardingSelectDetail {
  field: OnboardingSelectField;
}

export const ONBOARDING_TARGETS = {
  aiGroup: '[data-nav-group="ai"]',
  systemGroup: '[data-nav-group="system"]',
  /** 右上角头像按钮（账户菜单入口）：账号设置藏在它下拉的「账号设置」里。 */
  accountMenu: '[data-nav="account-menu"]',
  modelConfigNav: '[data-nav="settings-models"]',
  newProvider: '[data-onboarding="model-header-new-provider"]',
  providerDialog: '[data-onboarding="provider-dialog-content"]',
  providerPreset: '[data-onboarding="provider-preset"]',
  providerName: '[data-onboarding="provider-name"]',
  providerProtocol: '[data-onboarding="provider-protocol"]',
  providerBaseUrl: '[data-onboarding="provider-base-url"]',
  providerApiKey: '[data-onboarding="provider-api-key"]',
  providerFetchModels: '[data-onboarding="provider-fetch-models"]',
  providerModels: '[data-onboarding="provider-models"]',
  providerSubmit: '[data-onboarding="provider-submit"]',
  quickchatEntryPosition: '[data-onboarding="quickchat-entry-position"]',
  quickchatSaveButton: '[data-onboarding="quickchat-save-button"]',
  quickchatSaveConfirm: '[data-onboarding="quickchat-save-confirm"]',
  quickchatTopbarEntry: '[data-onboarding="quickchat-topbar-entry"]',
  quickchatFloatingEntry: '[data-onboarding="quickchat-floating-entry"]',
  searchTrigger: '[data-onboarding="header-search"]',
  workspaceGroup: '[data-nav-group="workspace"]',
  projectCreateButton: '[data-onboarding="project-create-button"]',
  projectDialog: '[data-onboarding="project-dialog"]',
  projectTabBasic: '[data-onboarding="project-tab-basic"]',
  projectTabMembers: '[data-onboarding="project-tab-members"]',
  projectTabTools: '[data-onboarding="project-tab-tools"]',
  projectTabPlugins: '[data-onboarding="project-tab-plugins"]',
  projectTabModels: '[data-onboarding="project-tab-models"]',
  projectTabOutbound: '[data-onboarding="project-tab-outbound"]',
  projectBasicPane: '[data-onboarding="project-basic-pane"]',
  projectMembersPane: '[data-onboarding="project-members-pane"]',
  projectToolsPane: '[data-onboarding="project-tools-pane"]',
  projectPluginsPane: '[data-onboarding="project-plugins-pane"]',
  projectModelsPane: '[data-onboarding="project-models-pane"]',
  projectOutboundPane: '[data-onboarding="project-outbound-pane"]',
  projectNameField: '[data-onboarding="project-name-field"]',
  projectCreateSubmit: '[data-onboarding="project-create-submit"]',
} as const;

export type LlmModelPageStep = 'intro' | 'entry' | 'create' | 'done';
export type LlmModelDialogStep =
  | 'providerPreset'
  | 'providerName'
  | 'providerProtocol'
  | 'providerBaseUrl'
  | 'providerApiKey'
  | 'providerFetch'
  | 'providerModels'
  | 'providerSubmit';
export type QuickchatGuideStep =
  | 'quickchatIntro'
  | 'quickchatPosition'
  | 'quickchatSave'
  | 'quickchatConfirm'
  | 'quickchatDone';
export type ProjectTabStep =
  | 'projectBasic'
  | 'projectMembers'
  | 'projectTools'
  | 'projectPlugins'
  | 'projectModels'
  | 'projectOutbound';
export type ProjectGuideStep =
  | 'projectIntro'
  | 'projectCreateEntry'
  | ProjectTabStep
  | 'projectName'
  | 'projectSubmit'
  | 'projectDone';
export type LlmModelGuideStep =
  | LlmModelPageStep
  | LlmModelDialogStep
  | QuickchatGuideStep
  | ProjectGuideStep;

export interface OnboardingSteps {
  llmModel?: OnboardingStepState;
  quickchatEntry?: OnboardingStepState;
  projectCreation?: OnboardingStepState;
  [step: string]: OnboardingStepState | undefined;
}

export interface OnboardingPrefs {
  version: 1;
  choice?: OnboardingChoice;
  steps: OnboardingSteps;
}

export interface OnboardingModelLike {
  enabled?: boolean | null;
}

export interface OnboardingEntryInput {
  rawPrefs: unknown;
  hasAvailableModel: boolean;
  canConfigureModels: boolean;
}

export type OnboardingEntryDecision =
  | { kind: 'hidden' | 'completed-silently' | 'chooser'; prefs: OnboardingPrefs }
  | { kind: 'guide'; stage: OnboardingGuideStage; prefs: OnboardingPrefs };

export function emptyOnboardingPrefs(): OnboardingPrefs {
  return { version: ONBOARDING_PREF_VERSION, steps: {} };
}

/** 规范化任意历史 / 脏数据；非法字段丢弃，合法扩展步骤键保留。 */
export function normalizeOnboardingPrefs(raw: unknown): OnboardingPrefs {
  const prefs = emptyOnboardingPrefs();
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return prefs;
  const record = raw as Record<string, unknown>;
  const choice = record.choice;
  if (choice === 'novice' || choice === 'veteran') prefs.choice = choice;
  const rawSteps = record.steps;
  if (rawSteps && typeof rawSteps === 'object' && !Array.isArray(rawSteps)) {
    for (const [key, value] of Object.entries(rawSteps as Record<string, unknown>)) {
      if (value === 'completed' || value === 'skipped') prefs.steps[key] = value;
    }
  }
  // 兼容更早的形态：llmModel 直接放在顶层（没有 steps 或 steps 未带该键）。
  const legacyStep = record.llmModel;
  if (
    prefs.steps[LLM_MODEL_STEP] === undefined &&
    (legacyStep === 'completed' || legacyStep === 'skipped')
  ) {
    prefs.steps[LLM_MODEL_STEP] = legacyStep;
  }
  return prefs;
}

export function isLlmModelResolved(raw: unknown): boolean {
  const state = normalizeOnboardingPrefs(raw).steps[LLM_MODEL_STEP];
  return state === 'completed' || state === 'skipped';
}

export function isQuickchatEntryResolved(raw: unknown): boolean {
  const state = normalizeOnboardingPrefs(raw).steps[QUICKCHAT_ENTRY_STEP];
  return state === 'completed' || state === 'skipped';
}

export function isProjectCreationResolved(raw: unknown): boolean {
  const state = normalizeOnboardingPrefs(raw).steps[PROJECT_CREATION_STEP];
  return state === 'completed' || state === 'skipped';
}

export function markOnboardingStep(
  raw: unknown,
  step: string,
  state: OnboardingStepState,
): OnboardingPrefs {
  const prefs = normalizeOnboardingPrefs(raw);
  return {
    ...prefs,
    steps: { ...prefs.steps, [step]: state },
  };
}

/**
 * 记录用户在弹窗里的选择：
 * - novice：清掉旧的 llmModel / quickchatEntry / projectCreation 完成 / 跳过状态，允许重新开始整条引导（其它扩展步骤保留）；
 * - veteran：只记下选择，保留既有步骤状态，不再自动弹引导。
 */
export function chooseOnboardingPersona(
  raw: unknown,
  choice: OnboardingChoice,
): OnboardingPrefs {
  const prefs = normalizeOnboardingPrefs(raw);
  if (choice === 'novice') {
    const steps: OnboardingSteps = { ...prefs.steps };
    delete steps[LLM_MODEL_STEP];
    delete steps[QUICKCHAT_ENTRY_STEP];
    delete steps[PROJECT_CREATION_STEP];
    return { version: ONBOARDING_PREF_VERSION, choice: 'novice', steps };
  }
  return {
    version: ONBOARDING_PREF_VERSION,
    choice: 'veteran',
    steps: { ...prefs.steps },
  };
}

/** 模型池里至少有一个启用模型（enabled !== false 即视为启用，缺省按启用）。 */
export function hasEnabledModel(
  models: readonly OnboardingModelLike[] | null | undefined,
): boolean {
  if (!Array.isArray(models)) return false;
  return models.some((model) => Boolean(model) && model.enabled !== false);
}

/** 模型配置完成后的后续阶段决定：快捷对话 →（新手）项目创建；任一阶段跳过 / 非新手都不再打扰。 */
function resolveAfterModelCompleted(
  prefs: OnboardingPrefs,
): { kind: 'guide'; stage: 'quickchat' | 'project' } | { kind: 'hidden' } {
  const quickchat = prefs.steps[QUICKCHAT_ENTRY_STEP];
  if (quickchat === 'skipped') return { kind: 'hidden' };
  if (quickchat !== 'completed') {
    return prefs.choice === 'novice'
      ? { kind: 'guide', stage: 'quickchat' }
      : { kind: 'hidden' };
  }
  if (isProjectCreationResolved(prefs)) return { kind: 'hidden' };
  return prefs.choice === 'novice'
    ? { kind: 'guide', stage: 'project' }
    : { kind: 'hidden' };
}

/**
 * 登录后是否自动弹窗 / 引导的单一决定点：
 * - 没有模型配置权限：不弹；
 * - llmModel='skipped'：不弹；
 * - 模型未解决时维持模型流程：模型池已有可用模型 → 静默记 llmModel completed 并继续判断后续阶段；
 *   choice='veteran' 不弹、choice='novice' 引导模型流程、没有 choice 弹选择框；
 * - llmModel='completed'：按顺序判断后续阶段：
 *   quickchatEntry='skipped' 不弹；quickchatEntry 未完成时新手继续快捷对话引导；
 *   quickchatEntry='completed' 后若 projectCreation 未解决则由新手继续项目引导；其余不弹。
 */
export function resolveOnboardingEntry(input: OnboardingEntryInput): OnboardingEntryDecision {
  let prefs = normalizeOnboardingPrefs(input.rawPrefs);
  if (!input.canConfigureModels) return { kind: 'hidden', prefs };
  if (prefs.steps[LLM_MODEL_STEP] === 'skipped') return { kind: 'hidden', prefs };
  if (prefs.steps[LLM_MODEL_STEP] !== 'completed') {
    if (input.hasAvailableModel) {
      prefs = markOnboardingStep(prefs, LLM_MODEL_STEP, 'completed');
      const next = resolveAfterModelCompleted(prefs);
      if (next.kind === 'guide') return { kind: 'guide', stage: next.stage, prefs };
      return { kind: 'completed-silently', prefs };
    }
    if (prefs.choice === 'veteran') return { kind: 'hidden', prefs };
    if (prefs.choice === 'novice') return { kind: 'guide', stage: 'llmModel', prefs };
    return { kind: 'chooser', prefs };
  }
  const next = resolveAfterModelCompleted(prefs);
  if (next.kind === 'guide') return { kind: 'guide', stage: next.stage, prefs };
  return { kind: 'hidden', prefs };
}

/**
 * 引导弹窗与全部指引入口只对系统初始化账号开放（会话中的 isInitialAccount，内置初始管理员为真）；
 * 其他账号一律不可见：不自动弹窗、不展示命令面板「指引」标签与目录入口。
 */
export function canUseOnboardingForAccount(isInitialAccount: boolean): boolean {
  return isInitialAccount === true;
}

/** 归一化站内路径（去查询串 / hash / 尾斜杠 / /app 前缀），用于判断当前是否已在模型配置页。 */
export function normalizeOnboardingPath(raw: string): string {
  const input = typeof raw === 'string' ? raw : '';
  const clean = (input.split('?')[0].split('#')[0] || '/').replace(/\/+$/, '') || '/';
  const bare =
    clean === '/app' || clean.startsWith('/app/') ? clean.slice(4) || '/' : clean;
  return bare.startsWith('/') ? bare : `/${bare}`;
}

/** 已在模型配置页时直接从 B（配置入口）开始，否则从 A（智能中心分组）开始。 */
export function initialLlmModelStep(rawPath: string): 'intro' | 'entry' {
  return normalizeOnboardingPath(rawPath) === ONBOARDING_MODEL_CONFIG_PATH
    ? 'entry'
    : 'intro';
}

/** 本步要展示的步骤序列：从 A 开始为 4 步，已在模型配置页则跳过 A 为 3 步。 */
export function llmModelGuideOrder(rawPath: string): LlmModelGuideStep[] {
  return initialLlmModelStep(rawPath) === 'entry'
    ? ['entry', 'create', 'done']
    : ['intro', 'entry', 'create', 'done'];
}

/** 快捷对话入口引导的完整步骤序列（页面顺序）。 */
export const QUICKCHAT_GUIDE_ORDER: readonly QuickchatGuideStep[] = [
  'quickchatIntro',
  'quickchatPosition',
  'quickchatSave',
  'quickchatConfirm',
  'quickchatDone',
];

/**
 * 已经在对话形象分区里时直接从入口位置开始，否则先高亮右上角头像，
 * 由主按钮打开账号设置弹窗停在「对话形象」。
 */
export function initialQuickchatStep(rawPath: string): 'quickchatIntro' | 'quickchatPosition' {
  return normalizeOnboardingPath(rawPath) === ONBOARDING_QUICKCHAT_CONFIG_PATH
    ? 'quickchatPosition'
    : 'quickchatIntro';
}

/** 快捷对话入口引导的步骤序列：已在对话形象分区里则跳过导航步骤。 */
export function quickchatGuideOrder(rawPath: string): QuickchatGuideStep[] {
  return initialQuickchatStep(rawPath) === 'quickchatPosition'
    ? ['quickchatPosition', 'quickchatSave', 'quickchatConfirm', 'quickchatDone']
    : [...QUICKCHAT_GUIDE_ORDER];
}

const QUICKCHAT_STEP_KEYS: ReadonlySet<LlmModelGuideStep> = new Set(QUICKCHAT_GUIDE_ORDER);

/** 是否属于快捷对话入口引导步骤。 */
export function isQuickchatStep(step: LlmModelGuideStep): step is QuickchatGuideStep {
  return QUICKCHAT_STEP_KEYS.has(step);
}

/** 项目引导的完整步骤序列（页面顺序：入口 → 新建项目 → 六个配置页签 → 创建提交 → 完成）。 */
export const PROJECT_GUIDE_ORDER: readonly ProjectGuideStep[] = [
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
];

const PROJECT_STEP_KEYS: ReadonlySet<LlmModelGuideStep> = new Set(PROJECT_GUIDE_ORDER);
const PROJECT_TAB_STEP_KEYS: ReadonlySet<LlmModelGuideStep> = new Set<LlmModelGuideStep>([
  'projectBasic',
  'projectMembers',
  'projectTools',
  'projectPlugins',
  'projectModels',
  'projectOutbound',
]);

/** 是否属于项目创建引导步骤。 */
export function isProjectStep(step: LlmModelGuideStep): step is ProjectGuideStep {
  return PROJECT_STEP_KEYS.has(step);
}

/** 是否属于项目弹窗内六个配置页签的引导步骤。 */
export function isProjectTabStep(step: LlmModelGuideStep): step is ProjectTabStep {
  return PROJECT_TAB_STEP_KEYS.has(step);
}

/** 是否属于项目弹窗内步骤（六个页签、项目名称输入与创建提交），用于决定蒙层层级与弹窗联动。 */
export function isProjectDialogStep(
  step: LlmModelGuideStep,
): step is ProjectTabStep | 'projectName' | 'projectSubmit' {
  return isProjectTabStep(step) || step === 'projectName' || step === 'projectSubmit';
}

/** 步骤对应的项目弹窗页签 id（项目名称输入属于基本信息页签）；非页签步骤返回 null。 */
export function onboardingProjectTabForStep(
  step: LlmModelGuideStep,
): OnboardingProjectTab | null {
  if (step === 'projectBasic' || step === 'projectName') return 'basic';
  if (step === 'projectMembers') return 'members';
  if (step === 'projectTools') return 'tools';
  if (step === 'projectPlugins') return 'plugins';
  if (step === 'projectModels') return 'models';
  if (step === 'projectOutbound') return 'outbound';
  return null;
}

/** 已在项目管理页时直接从「新建项目」入口开始，否则先高亮侧栏「项目管理」再导航过去。 */
export function initialProjectStep(
  rawPath: string,
): 'projectIntro' | 'projectCreateEntry' {
  return normalizeOnboardingPath(rawPath) === ONBOARDING_PROJECTS_PATH
    ? 'projectCreateEntry'
    : 'projectIntro';
}

/** 项目引导的步骤序列：已在 /projects 则跳过导航步骤。 */
export function projectGuideOrder(rawPath: string): ProjectGuideStep[] {
  return initialProjectStep(rawPath) === 'projectCreateEntry'
    ? PROJECT_GUIDE_ORDER.filter((step) => step !== 'projectIntro')
    : [...PROJECT_GUIDE_ORDER];
}

/** 项目引导内的下一步；末步返回 null。 */
export function nextProjectStep(step: ProjectGuideStep): ProjectGuideStep | null {
  const index = PROJECT_GUIDE_ORDER.indexOf(step);
  return index >= 0 ? (PROJECT_GUIDE_ORDER[index + 1] ?? null) : null;
}

/** 高亮目标四周独立渲染的强调环类名（Portal 到 body，样式在 OnboardingGuide.css）。 */
export const ONBOARDING_SPOTLIGHT_RING_CLASS = 'wh-onboarding-spotlight-ring';

/**
 * 统一规则：点击当前高亮的目标，等价于点击气泡里的主按钮（下一步 / 去添加 / 去保存 / 确认保存等）。
 * - 导航 / 按钮类步骤（下方集合）：拦截点击并阻止默认行为，统一走 OnboardingGuide 的 handlePrimary；
 * - 输入 / 选择类步骤（providerPreset / providerProtocol 下拉、providerName / providerBaseUrl / providerApiKey
 *   输入框、providerModels 多选列表、quickchatPosition 单选入口）：保留原生交互，选择或回车后自行推进，
 *   多选仍由主按钮推进；模型完成过渡步（done）没有高亮目标，quickchatDone 高亮实际渲染的快捷对话入口。
 */
const TARGET_CLICK_ADVANCE_STEPS: ReadonlySet<LlmModelGuideStep> = new Set([
  'intro',
  'entry',
  'quickchatIntro',
  'create',
  'providerFetch',
  'providerSubmit',
  'quickchatSave',
  'quickchatConfirm',
  'quickchatDone',
  'projectIntro',
  'projectCreateEntry',
  'projectSubmit',
]);

export function onboardingTargetClickAdvances(step: LlmModelGuideStep): boolean {
  return TARGET_CLICK_ADVANCE_STEPS.has(step);
}

/** 新建服务商弹窗内的分步序列（弹窗打开期间替代页面步骤序列）。 */
export const LLM_MODEL_DIALOG_ORDER: readonly LlmModelDialogStep[] = [
  'providerPreset',
  'providerName',
  'providerProtocol',
  'providerBaseUrl',
  'providerApiKey',
  'providerFetch',
  'providerModels',
  'providerSubmit',
];

const DIALOG_STEP_KEYS: ReadonlySet<LlmModelGuideStep> = new Set(LLM_MODEL_DIALOG_ORDER);

/** 是否属于新建服务商弹窗内的分步指引步骤。 */
export function isDialogStep(step: LlmModelGuideStep): step is LlmModelDialogStep {
  return DIALOG_STEP_KEYS.has(step);
}

/** 弹窗内字段步骤的下一步；末步返回 null。 */
export function nextDialogStep(step: LlmModelDialogStep): LlmModelDialogStep | null {
  const index = LLM_MODEL_DIALOG_ORDER.indexOf(step);
  return index >= 0 ? (LLM_MODEL_DIALOG_ORDER[index + 1] ?? null) : null;
}

/** 可按 Enter 推进的输入类步骤：模型服务商弹窗字段与项目名称输入框。 */
export type OnboardingEnterStep = LlmModelDialogStep | 'projectName';

/** 弹窗内输入类步骤：按 Enter 拦截表单默认提交并推进到下一步。 */
export const ONBOARDING_ENTER_STEPS: readonly OnboardingEnterStep[] = [
  'providerName',
  'providerBaseUrl',
  'providerApiKey',
  'projectName',
];

/**
 * 「跳过」当前步骤的行为映射：
 * - primary：沿用主按钮动作（导航 / 打开弹窗 / 进入下一段引导），跳过只是不完成当前步；
 * - step：直接推进到指定步骤；
 * - pause：弹窗内的最后一步，暂时隐藏引导蒙层并保持当前步骤与弹窗，待弹窗内完成 / 取消后自动恢复或推进；
 * - finish：结束当前阶段并写入指定偏好状态（项目引导的跳过会记录 projectCreation='skipped'）。
 * 无跳过按钮的 quickchatDone / projectDone 返回 null。
 */
export type OnboardingSkipAdvance =
  | { kind: 'primary' }
  | { kind: 'step'; step: LlmModelGuideStep }
  | { kind: 'pause' }
  | { kind: 'finish'; state: OnboardingStepState };

export function onboardingSkipAdvance(
  step: LlmModelGuideStep,
): OnboardingSkipAdvance | null {
  if (
    step === 'intro' ||
    step === 'entry' ||
    step === 'create' ||
    step === 'done' ||
    step === 'quickchatIntro' ||
    step === 'quickchatSave'
  ) {
    return { kind: 'primary' };
  }
  // 项目引导：跳过任一页面 / 页签步骤即跳过整段项目引导并记 projectCreation=skipped；
  // 创建提交步跳过改为暂停蒙层（等待创建成功 / 取消弹窗），最终完成步无跳过按钮。
  if (isProjectStep(step)) {
    if (step === 'projectSubmit') return { kind: 'pause' };
    if (step === 'projectDone') return null;
    return { kind: 'finish', state: 'skipped' };
  }
  if (step === 'providerSubmit' || step === 'quickchatConfirm') {
    return { kind: 'pause' };
  }
  if (step === 'providerFetch' || step === 'providerModels') {
    return { kind: 'step', step: 'providerSubmit' };
  }
  if (isDialogStep(step)) {
    const next = nextDialogStep(step);
    return next ? { kind: 'step', step: next } : null;
  }
  if (step === 'quickchatPosition') {
    return { kind: 'step', step: 'quickchatSave' };
  }
  return null;
}

/** 当前步骤是否在按 Enter 自动推进的输入类步骤集合内。 */
export function isOnboardingEnterStep(
  step: LlmModelGuideStep,
): step is OnboardingEnterStep {
  return ONBOARDING_ENTER_STEPS.some((item) => item === step);
}

/**
 * 输入类步骤内按 Enter 应推进到的下一步：
 * 服务商名称 / Base URL / API Key 依次推进；项目名称输入完成后进入成员管理步骤。
 */
export function onboardingEnterAdvance(step: LlmModelGuideStep): LlmModelGuideStep | null {
  if (step === 'projectName') return 'projectMembers';
  return isOnboardingEnterStep(step) ? nextDialogStep(step) : null;
}

export type OnboardingRequiredInputStep = 'projectName' | 'providerName' | 'providerBaseUrl';

const REQUIRED_INPUT_STEPS: ReadonlySet<string> = new Set<OnboardingRequiredInputStep>([
  'projectName',
  'providerName',
  'providerBaseUrl',
]);

/** 必须填写非空文本后才允许继续「下一步 / Enter」的引导步骤（API Key 支持本地免密留空，不拦）。 */
export function isOnboardingRequiredInputStep(
  step: LlmModelGuideStep,
): step is OnboardingRequiredInputStep {
  return REQUIRED_INPUT_STEPS.has(step);
}

/** 解析项目弹窗自动切页签事件的 detail；不在白名单内返回 null。 */
export function parseOnboardingProjectTabDetail(
  value: unknown,
): OnboardingProjectTabDetail | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const tab = (value as { tab?: unknown }).tab;
  if (typeof tab !== 'string') return null;
  if (!(ONBOARDING_PROJECT_TABS as readonly string[]).includes(tab)) return null;
  return { tab: tab as OnboardingProjectTab };
}

/** 解析下拉选择事件的 detail；非法形态返回 null。 */
export function parseOnboardingSelectDetail(value: unknown): OnboardingSelectDetail | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const field = (value as { field?: unknown }).field;
  if (field !== 'preset' && field !== 'protocol') return null;
  return { field };
}

/**
 * 下拉框选择后应自动推进到的下一步：
 * 仅当前步骤与下拉框对应（预设 → providerPreset、协议 → providerProtocol）时生效，其余返回 null。
 */
export function onboardingSelectAdvance(
  step: LlmModelGuideStep,
  field: OnboardingSelectField,
): LlmModelDialogStep | null {
  const expectedStep: LlmModelDialogStep =
    field === 'preset' ? 'providerPreset' : 'providerProtocol';
  if (step !== expectedStep) return null;
  return nextDialogStep(expectedStep);
}

/** 各步骤的高亮目标（done / projectDone 过渡步无 target，居中展示；quickchatDone 高亮实际渲染的快捷对话入口）。 */
export function onboardingStepTarget(step: LlmModelGuideStep): string | null {
  if (step === 'intro') return ONBOARDING_TARGETS.aiGroup;
  if (step === 'entry') return ONBOARDING_TARGETS.modelConfigNav;
  if (step === 'create') return ONBOARDING_TARGETS.newProvider;
  if (step === 'providerPreset') return ONBOARDING_TARGETS.providerPreset;
  if (step === 'providerName') return ONBOARDING_TARGETS.providerName;
  if (step === 'providerProtocol') return ONBOARDING_TARGETS.providerProtocol;
  if (step === 'providerBaseUrl') return ONBOARDING_TARGETS.providerBaseUrl;
  if (step === 'providerApiKey') return ONBOARDING_TARGETS.providerApiKey;
  if (step === 'providerFetch') return ONBOARDING_TARGETS.providerFetchModels;
  if (step === 'providerModels') return ONBOARDING_TARGETS.providerModels;
  if (step === 'providerSubmit') return ONBOARDING_TARGETS.providerSubmit;
  if (step === 'quickchatIntro') return ONBOARDING_TARGETS.accountMenu;
  if (step === 'quickchatPosition') return ONBOARDING_TARGETS.quickchatEntryPosition;
  if (step === 'quickchatSave') return ONBOARDING_TARGETS.quickchatSaveButton;
  if (step === 'quickchatConfirm') return ONBOARDING_TARGETS.quickchatSaveConfirm;
  // 顶栏入口与悬浮入口同一时刻只渲染一个，合并选择器命中当前实际渲染的那一个。
  if (step === 'quickchatDone') {
    return `${ONBOARDING_TARGETS.quickchatTopbarEntry}, ${ONBOARDING_TARGETS.quickchatFloatingEntry}`;
  }
  if (step === 'projectIntro') return ONBOARDING_TARGETS.workspaceGroup;
  if (step === 'projectCreateEntry') return ONBOARDING_TARGETS.projectCreateButton;
  // 页签步骤高亮对应内容面板（面板内控件保持原生交互，不能按「点击目标等价主按钮」拦截）。
  if (step === 'projectBasic') return ONBOARDING_TARGETS.projectBasicPane;
  if (step === 'projectName') return ONBOARDING_TARGETS.projectNameField;
  if (step === 'projectMembers') return ONBOARDING_TARGETS.projectMembersPane;
  if (step === 'projectTools') return ONBOARDING_TARGETS.projectToolsPane;
  if (step === 'projectPlugins') return ONBOARDING_TARGETS.projectPluginsPane;
  if (step === 'projectModels') return ONBOARDING_TARGETS.projectModelsPane;
  if (step === 'projectOutbound') return ONBOARDING_TARGETS.projectOutboundPane;
  if (step === 'projectSubmit') return ONBOARDING_TARGETS.projectCreateSubmit;
  return null;
}

/* ---------- 声明式指引注册表与「完整指引 / 单项指引」编排（单一事实源） ---------- */

export type OnboardingGuideId = 'llmModel' | 'quickchatEntry' | 'projectCreation';
export type OnboardingRunMode = 'full' | 'single';
export type OnboardingGuideStatus = 'todo' | 'completed' | 'skipped';
export type OnboardingGuideLayer = 'platform' | 'project';

export interface OnboardingPermissions {
  canConfigureModels: boolean;
  canConfigureQuickchat: boolean;
  canCreateProject: boolean;
}

export interface OnboardingGuideMeta {
  id: OnboardingGuideId;
  stage: OnboardingGuideStage;
  stepKey: string;
  entryPath: string;
  layer: OnboardingGuideLayer;
  canStart: (perms: OnboardingPermissions) => boolean;
}

/**
 * 完整主线的默认顺序，同时也是「新手指引」目录弹窗与命令面板单项入口的展示清单。
 * - llmModel：需 ai.model.view && ai.model.create；
 * - quickchatEntry：个人快捷对话入口偏好（/settings/quickchat 服务端登录即可读写本人配置）；
 * - projectCreation：需 project.create。
 */
export const ONBOARDING_GUIDES: readonly OnboardingGuideMeta[] = [
  {
    id: 'llmModel',
    stage: 'llmModel',
    stepKey: LLM_MODEL_STEP,
    entryPath: ONBOARDING_MODEL_CONFIG_PATH,
    layer: 'platform',
    canStart: (perms) => perms.canConfigureModels,
  },
  {
    id: 'quickchatEntry',
    stage: 'quickchat',
    stepKey: QUICKCHAT_ENTRY_STEP,
    entryPath: ONBOARDING_QUICKCHAT_CONFIG_PATH,
    layer: 'platform',
    canStart: (perms) => perms.canConfigureQuickchat,
  },
  {
    id: 'projectCreation',
    stage: 'project',
    stepKey: PROJECT_CREATION_STEP,
    entryPath: ONBOARDING_PROJECTS_PATH,
    layer: 'platform',
    canStart: (perms) => perms.canCreateProject,
  },
];

export function getOnboardingGuideMeta(id: OnboardingGuideId): OnboardingGuideMeta | null {
  return ONBOARDING_GUIDES.find((guide) => guide.id === id) ?? null;
}

export function guideIdFromStage(stage: OnboardingGuideStage): OnboardingGuideId {
  if (stage === 'quickchat') return 'quickchatEntry';
  if (stage === 'project') return 'projectCreation';
  return 'llmModel';
}

export function filterAvailableOnboardingGuides(
  perms: OnboardingPermissions,
  layer: OnboardingGuideLayer = 'platform',
): OnboardingGuideMeta[] {
  return ONBOARDING_GUIDES.filter((guide) => guide.layer === layer && guide.canStart(perms));
}

export function resolveOnboardingGuideStatus(
  rawPrefs: unknown,
  id: OnboardingGuideId,
): OnboardingGuideStatus {
  const meta = getOnboardingGuideMeta(id);
  if (!meta) return 'todo';
  const state = normalizeOnboardingPrefs(rawPrefs).steps[meta.stepKey];
  if (state === 'completed' || state === 'skipped') return state;
  return 'todo';
}

export function countCompletedOnboardingGuides(
  guides: readonly OnboardingGuideMeta[],
  rawPrefs: unknown,
): number {
  const prefs = normalizeOnboardingPrefs(rawPrefs);
  return guides.filter((guide) => prefs.steps[guide.stepKey] === 'completed').length;
}

/**
 * 「开始 / 继续 / 重走完整指引」时应从哪一项开始：
 * - 优先取第一项尚未完成（todo 或 skipped）的可启动指引；
 * - 若所有可启动指引都已完成，则从第一项开始重走完整指引。
 */
export function resolveFullFlowStartGuide(
  perms: OnboardingPermissions,
  rawPrefs: unknown,
  layer: OnboardingGuideLayer = 'platform',
): OnboardingGuideId | null {
  const available = filterAvailableOnboardingGuides(perms, layer);
  if (available.length === 0) return null;
  const prefs = normalizeOnboardingPrefs(rawPrefs);
  const firstPending = available.find((guide) => prefs.steps[guide.stepKey] !== 'completed');
  return (firstPending ?? available[0]).id;
}

/** 完整指引模式下完成当前项后应进入的下一项可启动指引；已到末尾或后续均无权限返回 null。 */
export function nextFullFlowGuide(
  currentId: OnboardingGuideId,
  perms: OnboardingPermissions,
  layer: OnboardingGuideLayer = 'platform',
): OnboardingGuideId | null {
  const currentIndex = ONBOARDING_GUIDES.findIndex((guide) => guide.id === currentId);
  if (currentIndex < 0) return null;
  for (let index = currentIndex + 1; index < ONBOARDING_GUIDES.length; index += 1) {
    const candidate = ONBOARDING_GUIDES[index];
    if (candidate.layer === layer && candidate.canStart(perms)) {
      return candidate.id;
    }
  }
  return null;
}

/**
 * 单个指引结束 / 关闭时更新偏好：
 * - 只改当前指引，绝不清空其他指引的状态；
 * - preserveCompleted 为 true（例如重看已完成项但中途关闭）时不把 completed 降级为 skipped。
 */
export function applyGuideOutcome(
  rawPrefs: unknown,
  id: OnboardingGuideId,
  state: OnboardingStepState,
  options?: { preserveCompleted?: boolean },
): OnboardingPrefs {
  const meta = getOnboardingGuideMeta(id);
  const prefs = normalizeOnboardingPrefs(rawPrefs);
  if (!meta) return prefs;
  if (
    options?.preserveCompleted &&
    state === 'skipped' &&
    prefs.steps[meta.stepKey] === 'completed'
  ) {
    return prefs;
  }
  return markOnboardingStep(prefs, meta.stepKey, state);
}

/**
 * 登录后自动引导判定（按每项指引的权限过滤后续阶段）：
 * - 只有具备模型配置权限时才在首次登录自动弹出「新手 / 老手」选择框；
 * - 模型已完成（或已有可用模型）且为新手时，自动跳到下一项未解决且当前用户有权限的指引；
 * - 无权限的后续指引自动跳过，避免在不可见按钮处静默卡住。
 */
export function resolveAutoOnboardingEntry(input: {
  rawPrefs: unknown;
  hasAvailableModel: boolean;
  perms: OnboardingPermissions;
}):
  | { kind: 'hidden' | 'completed-silently' | 'chooser'; prefs: OnboardingPrefs }
  | {
      kind: 'guide';
      guideId: OnboardingGuideId;
      stage: OnboardingGuideStage;
      prefs: OnboardingPrefs;
    } {
  let prefs = normalizeOnboardingPrefs(input.rawPrefs);
  const { perms } = input;
  if (!perms.canConfigureModels) return { kind: 'hidden', prefs };
  if (prefs.steps[LLM_MODEL_STEP] === 'skipped') return { kind: 'hidden', prefs };

  const resolveAfterModel = (
    current: OnboardingPrefs,
  ):
    | {
        kind: 'guide';
        guideId: OnboardingGuideId;
        stage: OnboardingGuideStage;
        prefs: OnboardingPrefs;
      }
    | { kind: 'hidden'; prefs: OnboardingPrefs } => {
    if (current.choice !== 'novice') return { kind: 'hidden', prefs: current };
    if (current.steps[QUICKCHAT_ENTRY_STEP] === 'skipped') {
      return { kind: 'hidden', prefs: current };
    }
    for (const guide of ONBOARDING_GUIDES.slice(1)) {
      if (!guide.canStart(perms)) continue;
      const status = current.steps[guide.stepKey];
      if (status === 'completed' || status === 'skipped') continue;
      return { kind: 'guide', guideId: guide.id, stage: guide.stage, prefs: current };
    }
    return { kind: 'hidden', prefs: current };
  };

  if (prefs.steps[LLM_MODEL_STEP] !== 'completed') {
    if (input.hasAvailableModel) {
      prefs = markOnboardingStep(prefs, LLM_MODEL_STEP, 'completed');
      const next = resolveAfterModel(prefs);
      if (next.kind === 'guide') return next;
      return { kind: 'completed-silently', prefs };
    }
    if (prefs.choice === 'veteran') return { kind: 'hidden', prefs };
    if (prefs.choice === 'novice') {
      return { kind: 'guide', guideId: 'llmModel', stage: 'llmModel', prefs };
    }
    return { kind: 'chooser', prefs };
  }

  return resolveAfterModel(prefs);
}
