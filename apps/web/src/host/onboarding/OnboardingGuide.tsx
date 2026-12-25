import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Button, Tour } from 'antd';
import type { TourProps } from 'antd';
import { navigate } from '../../router';
import { apiRequest } from '../../lib/api';
import {
  fetchModelPool,
  subscribeAiModelsChanged,
} from '../../pages/settings/panes/models/ModelConfigApi';
import { AppDialog } from '../AppDialog';
import { useComposition } from '../CompositionProvider';
import {
  openedPersonalSettingsSection,
  requestPersonalSettings,
  requestPersonalSettingsClose,
  subscribePersonalSettingsOpened,
} from '../personalSettings';
import { useTheme } from '../ThemeProvider';
import { ONBOARDING_COPY } from './onboardingCopy';
import { OnboardingHubDialog } from './OnboardingHubDialog';
import { OperationGuideTour } from './OperationGuideTour';
import {
  filterAvailableOperationGuides,
  getOperationGuide,
  isCoreOperationGuideId,
  nextOperationGuideInQueue,
  resolveFullOperationStartGuide,
  type OperationGuideId,
} from './operationGuides';
import {
  LLM_MODEL_DIALOG_ORDER,
  LLM_MODEL_STEP,
  ONBOARDING_MODEL_CONFIG_PATH,
  ONBOARDING_PROJECT_CREATED_EVENT,
  ONBOARDING_PROJECT_TAB_EVENT,
  ONBOARDING_PROJECTS_PATH,
  ONBOARDING_QUICKCHAT_CONFIG_PATH,
  ONBOARDING_QUICKCHAT_MODE_EVENT,
  ONBOARDING_QUICKCHAT_SAVED_EVENT,
  ONBOARDING_QUICKCHAT_SAVE_REQUEST_EVENT,
  ONBOARDING_TARGETS,
  PROJECT_CREATION_STEP,
  QUICKCHAT_ENTRY_STEP,
  applyGuideOutcome,
  canUseOnboardingForAccount,
  chooseOnboardingPersona,
  emptyOnboardingPrefs,
  filterAvailableOnboardingGuides,
  getOnboardingGuideMeta,
  hasEnabledModel,
  isDialogStep,
  isOnboardingRequiredInputStep,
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
  onboardingEnterAdvance,
  onboardingProjectTabForStep,
  onboardingSelectAdvance,
  onboardingStepTarget,
  onboardingTargetClickAdvances,
  ONBOARDING_SELECT_EVENT,
  ONBOARDING_SPOTLIGHT_RING_CLASS,
  parseOnboardingSelectDetail,
  projectGuideOrder,
  quickchatGuideOrder,
  resolveAutoOnboardingEntry,
  resolveFullFlowStartGuide,
  type LlmModelGuideStep,
  type OnboardingModelLike,
  type OnboardingPermissions,
  type OnboardingPrefs,
  type OnboardingRunMode,
  type OnboardingSelectField,
  type OnboardingStepState,
} from './onboarding';
import './OnboardingGuide.css';

const PREF_PATH = '/api/v1/me/ui-prefs/onboarding';
const SPOTLIGHT_RING_OUTSET = 4;

type Phase = 'idle' | 'chooser' | 'hub' | 'guide' | 'veteran-hint';

interface TargetState {
  selector: string;
  element: HTMLElement;
}

interface SpotlightRect {
  left: number;
  top: number;
  width: number;
  height: number;
}

export interface OnboardingGuideProps {
  layer: 'platform' | 'project';
  path: string;
  projectId?: string | null;
  /** 当前登录账号是否为系统初始化账号：非初始化账号完全看不到指引弹窗与入口。 */
  initialAccount: boolean;
  onOpenQuickChat?: () => void;
  onFillQuickChatDraft?: (prompt: string) => void;
}

const chooserListeners = new Set<() => void>();
const hubListeners = new Set<() => void>();
const fullGuideListeners = new Set<() => void>();
const guideListeners = new Set<(id: OperationGuideId) => void>();
const prefsListeners = new Set<(prefs: OnboardingPrefs) => void>();
let latestPrefsSnapshot: OnboardingPrefs = emptyOnboardingPrefs();

export function getOnboardingPrefsSnapshot(): OnboardingPrefs {
  return latestPrefsSnapshot;
}

export function subscribeOnboardingPrefs(
  listener: (prefs: OnboardingPrefs) => void,
): () => void {
  prefsListeners.add(listener);
  return () => {
    prefsListeners.delete(listener);
  };
}

function notifyPrefsListeners(prefs: OnboardingPrefs): void {
  latestPrefsSnapshot = prefs;
  for (const listener of [...prefsListeners]) listener(prefs);
}

/** 全局搜索 / 命令面板等入口请求重新打开「新手 / 老手」选择弹窗。 */
export function requestOnboardingChooser(): void {
  for (const listener of [...chooserListeners]) listener();
}

export function subscribeOnboardingChooser(listener: () => void): () => void {
  chooserListeners.add(listener);
  return () => {
    chooserListeners.delete(listener);
  };
}

/** 请求打开「新手指引」目录弹窗（含完整流程与单项指引）。 */
export function requestOnboardingHub(): void {
  for (const listener of [...hubListeners]) listener();
}

export function subscribeOnboardingHub(listener: () => void): () => void {
  hubListeners.add(listener);
  return () => {
    hubListeners.delete(listener);
  };
}

/** 命令面板「指引」标签请求直接开始 / 继续 / 重走完整指引。 */
export function requestOnboardingFullGuide(): void {
  for (const listener of [...fullGuideListeners]) listener();
}

export function subscribeOnboardingFullGuide(listener: () => void): () => void {
  fullGuideListeners.add(listener);
  return () => {
    fullGuideListeners.delete(listener);
  };
}

/** 命令面板等入口直接启动某一项独立操作指引（不清空其他指引进度）。 */
export function requestOnboardingGuide(id: OperationGuideId): void {
  for (const listener of [...guideListeners]) listener(id);
}

export function subscribeOnboardingGuide(
  listener: (id: OperationGuideId) => void,
): () => void {
  guideListeners.add(listener);
  return () => {
    guideListeners.delete(listener);
  };
}

async function readOnboardingPrefs(): Promise<unknown> {
  const res = await apiRequest<{ value?: unknown }>(PREF_PATH, {
    authRedirect: false,
  });
  return res?.value ?? null;
}

function writeOnboardingPrefs(prefs: OnboardingPrefs): void {
  apiRequest(PREF_PATH, {
    method: 'PUT',
    json: { value: prefs },
    keepalive: true,
    readOnly: true,
    authRedirect: false,
  }).catch(() => {
    /* 偏好写失败不阻断当前会话使用 */
  });
}

/**
 * 新手指引宿主组件（挂载在 AppShell 内，切换页面不丢状态；登录页 / oauth-authorize 不渲染 AppShell，项目层由 layer 屏蔽）：
 * - 登录后按 ui-prefs 的 onboarding 偏好决定弹新手 / 老手选择框、直接继续引导或静默完成；
 * - 第 1 步（模型配置）用 antd Tour 高亮侧栏与「新建服务商」按钮；打开新建服务商弹窗后切换为弹窗内字段分步指引（同样带整屏遮罩与镂空高亮）；
 * - 选择弹窗统一使用 AppDialog；所有可见文案走 Record<Language>。
 */
export function OnboardingGuide({
  layer,
  path,
  projectId = null,
  initialAccount,
  onOpenQuickChat,
  onFillQuickChatDraft,
}: OnboardingGuideProps) {
  const { language } = useTheme();
  const { composition, can } = useComposition();
  const copy = ONBOARDING_COPY[language];
  const isPlatform = layer === 'platform';
  const canConfigureModels = can('ai.model.view') && can('ai.model.create');
  const canCreateProject = can('project.create');
  // 对话形象住在「账号设置」弹窗里，是登录用户本人自助配置，与 routes.ts 口径一致不额外设权限点。
  const canConfigureQuickchat = true;
  const onboardingPerms = useMemo<OnboardingPermissions>(
    () => ({
      canConfigureModels,
      canConfigureQuickchat,
      canCreateProject,
    }),
    [canConfigureModels, canConfigureQuickchat, canCreateProject],
  );
  const availableCoreGuides = useMemo(
    () => filterAvailableOnboardingGuides(onboardingPerms, layer),
    [onboardingPerms, layer],
  );
  const availableOperationGuides = useMemo(
    () => filterAvailableOperationGuides(can, layer, projectId),
    [can, layer, projectId],
  );
  const availableOperationIds = useMemo(
    () => new Set<OperationGuideId>(availableOperationGuides.map((guide) => guide.id)),
    [availableOperationGuides],
  );
  const hasAnyGuide = availableOperationGuides.length > 0;
  const eligible =
    Boolean(composition) && hasAnyGuide && canUseOnboardingForAccount(initialAccount);

  const [phase, setPhase] = useState<Phase>('idle');
  const [activeOpGuideId, setActiveOpGuideId] = useState<OperationGuideId | null>(null);
  const [runMode, setRunMode] = useState<OnboardingRunMode>('full');
  const [prefsSnapshot, setPrefsSnapshot] = useState<OnboardingPrefs>(() =>
    emptyOnboardingPrefs(),
  );
  /* 弹窗最后一步跳过时暂时隐藏引导蒙层：保持 phase='guide' 与当前步骤，等待弹窗内操作完成后恢复。 */
  const [overlayPaused, setOverlayPaused] = useState(false);
  const [step, setStep] = useState<LlmModelGuideStep>('intro');
  const [pageOrder, setPageOrder] = useState<LlmModelGuideStep[]>(() =>
    llmModelGuideOrder(''),
  );
  /* 当前活动步骤序列：弹窗内步骤走弹窗序列，其余走页面序列（含完成步）。 */
  const order: readonly LlmModelGuideStep[] = isDialogStep(step)
    ? LLM_MODEL_DIALOG_ORDER
    : pageOrder;
  const [providerDialogOpen, setProviderDialogOpen] = useState(false);
  const [dialogCheckPending, setDialogCheckPending] = useState(false);
  const [stepWarning, setStepWarning] = useState<{ text: string; seq: number } | null>(null);
  const [targetState, setTargetState] = useState<TargetState | null>(null);
  const [spotlightRect, setSpotlightRect] = useState<SpotlightRect | null>(null);

  const availableOperationGuidesRef = useRef(availableOperationGuides);
  availableOperationGuidesRef.current = availableOperationGuides;
  const prefsRef = useRef<OnboardingPrefs>(emptyOnboardingPrefs());
  const permsRef = useRef<OnboardingPermissions>(onboardingPerms);
  permsRef.current = onboardingPerms;
  const runModeRef = useRef<OnboardingRunMode>(runMode);
  runModeRef.current = runMode;
  const pathRef = useRef(path);
  pathRef.current = path;
  const phaseRef = useRef(phase);
  phaseRef.current = phase;
  const stepRef = useRef(step);
  stepRef.current = step;
  const eligibleRef = useRef(eligible);
  eligibleRef.current = eligible;
  const aliveRef = useRef(true);
  const evaluatedRef = useRef(false);
  const evalTokenRef = useRef(0);
  const refreshSeqRef = useRef(0);
  /* 补发 window scroll 时置真：跳过自己的 document 捕获阶段 scroll 监听，避免递归调度。 */
  const dispatchingTourScrollRef = useRef(false);
  /* 区分「本轮已保存完成触发弹窗关闭」与「重看已完成项时用户取消关闭」。 */
  const quickchatSavedInRunRef = useRef(false);

  const commitPrefs = useCallback((next: OnboardingPrefs) => {
    prefsRef.current = next;
    setPrefsSnapshot(next);
    notifyPrefsListeners(next);
  }, []);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
      evalTokenRef.current += 1;
      refreshSeqRef.current += 1;
    };
  }, []);

  /* 步骤或阶段切换时清除暂时隐藏标记与必填提醒，避免引导停留在不可见或陈旧状态。 */
  useEffect(() => {
    setOverlayPaused(false);
    setStepWarning(null);
  }, [step, phase]);

  /* 校验必填输入步骤：目标输入框存在且为空时聚焦并提示，返回 false 阻止推进。 */
  const validateRequiredStepInput = useCallback(
    (stepAt: LlmModelGuideStep): boolean => {
      if (!isOnboardingRequiredInputStep(stepAt)) return true;
      const selector = onboardingStepTarget(stepAt);
      if (!selector) return true;
      const container = document.querySelector<HTMLElement>(selector);
      const input = container?.matches('input, textarea')
        ? (container as HTMLInputElement | HTMLTextAreaElement)
        : container?.querySelector<HTMLInputElement | HTMLTextAreaElement>('input, textarea');
      if (!input || input.disabled) return true;
      if (input.value.trim().length > 0) {
        setStepWarning(null);
        return true;
      }
      input.focus();
      setStepWarning((prev) => ({
        text: copy.requiredHints[stepAt],
        seq: (prev?.seq ?? 0) + 1,
      }));
      return false;
    },
    [copy],
  );

  /* 用户在必填步骤里开始输入非空内容后自动收起警告提示。 */
  useEffect(() => {
    if (!stepWarning) return undefined;
    const selector = onboardingStepTarget(step);
    const onInput = (event: Event) => {
      const target = event.target;
      if (!(target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement)) return;
      if (selector && !target.closest(selector)) return;
      if (target.value.trim().length > 0) setStepWarning(null);
    };
    document.addEventListener('input', onInput, true);
    return () => document.removeEventListener('input', onInput, true);
  }, [step, stepWarning]);

  /* 切换阶段 / 步骤时显式清掉临时高亮目标与高亮环，避免选择弹窗或下一段引导打开瞬间残留上一帧高亮。 */
  const clearHighlightState = useCallback(() => {
    setTargetState(null);
    setSpotlightRect(null);
  }, []);

  const startGuide = useCallback(() => {
    const nextOrder = llmModelGuideOrder(pathRef.current);
    setPageOrder(nextOrder);
    setStep(nextOrder[0]);
    setProviderDialogOpen(false);
    setDialogCheckPending(false);
    setOverlayPaused(false);
    clearHighlightState();
    setPhase('guide');
  }, [clearHighlightState]);

  const startQuickchatGuide = useCallback((rawPath: string) => {
    const nextOrder = quickchatGuideOrder(rawPath);
    quickchatSavedInRunRef.current = false;
    setPageOrder(nextOrder);
    setStep(nextOrder[0]);
    setProviderDialogOpen(false);
    setDialogCheckPending(false);
    setOverlayPaused(false);
    clearHighlightState();
    setPhase('guide');
  }, [clearHighlightState]);

  const startProjectGuide = useCallback((rawPath: string) => {
    const nextOrder = projectGuideOrder(rawPath);
    setPageOrder(nextOrder);
    setStep(nextOrder[0]);
    setProviderDialogOpen(false);
    setDialogCheckPending(false);
    setOverlayPaused(false);
    clearHighlightState();
    setPhase('guide');
  }, [clearHighlightState]);

  const openChooser = useCallback(() => {
    const nextOrder = llmModelGuideOrder(pathRef.current);
    setPageOrder(nextOrder);
    setStep(nextOrder[0]);
    setProviderDialogOpen(false);
    setDialogCheckPending(false);
    setOverlayPaused(false);
    clearHighlightState();
    setPhase('chooser');
  }, [clearHighlightState]);

  const openHub = useCallback(() => {
    setProviderDialogOpen(false);
    setDialogCheckPending(false);
    setOverlayPaused(false);
    clearHighlightState();
    setPrefsSnapshot(prefsRef.current);
    setPhase('hub');
  }, [clearHighlightState]);

  const launchGuideById = useCallback(
    (id: OperationGuideId, mode: OnboardingRunMode) => {
      if (isCoreOperationGuideId(id)) {
        const meta = getOnboardingGuideMeta(id);
        if (!meta || !meta.canStart(permsRef.current)) return;
        setActiveOpGuideId(null);
        runModeRef.current = mode;
        setRunMode(mode);
        if (id === 'quickchatEntry') {
          startQuickchatGuide(pathRef.current);
          return;
        }
        if (id === 'projectCreation') {
          startProjectGuide(pathRef.current);
          return;
        }
        startGuide();
        return;
      }
      if (!getOperationGuide(id) || !availableOperationIds.has(id)) return;
      runModeRef.current = mode;
      setRunMode(mode);
      setOverlayPaused(false);
      clearHighlightState();
      setPhase('idle');
      setActiveOpGuideId(id);
    },
    [availableOperationIds, clearHighlightState, startGuide, startProjectGuide, startQuickchatGuide],
  );

  const finishOperationGuide = useCallback(
    (id: OperationGuideId, state: OnboardingStepState) => {
      const current = prefsRef.current;
      const alreadyCompleted = current.steps[id] === 'completed';
      if (!(state === 'skipped' && alreadyCompleted)) {
        const next = markOnboardingStep(current, id, state);
        commitPrefs(next);
        writeOnboardingPrefs(next);
      }
      if (state === 'completed' && runModeRef.current === 'full') {
        const nextId = nextOperationGuideInQueue(availableOperationGuidesRef.current, id);
        if (nextId) {
          launchGuideById(nextId, 'full');
          return;
        }
      }
      setActiveOpGuideId(null);
    },
    [commitPrefs, launchGuideById],
  );

  const handleStartFullFromHub = useCallback(() => {
    const startId = resolveFullOperationStartGuide(
      availableOperationGuidesRef.current,
      prefsRef.current.steps,
    );
    if (!startId) {
      setPhase('idle');
      return;
    }
    launchGuideById(startId, 'full');
  }, [launchGuideById]);

  const finishGuide = useCallback((state: OnboardingStepState) => {
    const next = applyGuideOutcome(prefsRef.current, 'llmModel', state, {
      preserveCompleted: runModeRef.current === 'single',
    });
    commitPrefs(next);
    writeOnboardingPrefs(next);
    setOverlayPaused(false);
    clearHighlightState();
    setPhase('idle');
  }, [clearHighlightState, commitPrefs]);

  const finishQuickchatGuide = useCallback((state: OnboardingStepState) => {
    const current = prefsRef.current;
    const next = applyGuideOutcome(current, 'quickchatEntry', state, {
      preserveCompleted: runModeRef.current === 'single',
    });
    if (next !== current && next.steps[QUICKCHAT_ENTRY_STEP] !== current.steps[QUICKCHAT_ENTRY_STEP]) {
      commitPrefs(next);
      writeOnboardingPrefs(next);
    }
    setOverlayPaused(false);
    clearHighlightState();
    setPhase('idle');
  }, [clearHighlightState, commitPrefs]);

  const finishProjectGuide = useCallback((state: OnboardingStepState) => {
    const current = prefsRef.current;
    const next = applyGuideOutcome(current, 'projectCreation', state, {
      preserveCompleted: runModeRef.current === 'single',
    });
    if (next !== current && next.steps[PROJECT_CREATION_STEP] !== current.steps[PROJECT_CREATION_STEP]) {
      commitPrefs(next);
      writeOnboardingPrefs(next);
    }
    setOverlayPaused(false);
    clearHighlightState();
    setPhase('idle');
  }, [clearHighlightState, commitPrefs]);

  const handleChooserClose = useCallback(() => {
    // 暂不选择：不写任何完成 / 跳过标记，下次进入仍可重新选择。
    setOverlayPaused(false);
    clearHighlightState();
    setPhase('idle');
  }, [clearHighlightState]);

  const handleChooseVeteran = useCallback(() => {
    const next = chooseOnboardingPersona(prefsRef.current, 'veteran');
    commitPrefs(next);
    writeOnboardingPrefs(next);
    setProviderDialogOpen(false);
    setDialogCheckPending(false);
    setOverlayPaused(false);
    clearHighlightState();
    setPhase('veteran-hint');
  }, [clearHighlightState, commitPrefs]);

  const handleChooseNovice = useCallback(() => {
    const next = chooseOnboardingPersona(prefsRef.current, 'novice');
    commitPrefs(next);
    writeOnboardingPrefs(next);
    runModeRef.current = 'full';
    setRunMode('full');
    setOverlayPaused(false);
    clearHighlightState();
    startGuide();
  }, [clearHighlightState, commitPrefs, startGuide]);

  const enterProviderDialogSteps = useCallback(() => {
    const current = stepRef.current;
    // 完成步不因弹窗打开回退；已在弹窗步骤或快捷对话 / 项目步骤中保持当前进度，其余页面步骤切到弹窗第一项。
    if (
      current === 'done' ||
      isDialogStep(current) ||
      isQuickchatStep(current) ||
      isProjectStep(current)
    ) {
      return;
    }
    setStep('providerPreset');
  }, []);

  const applyPoolResult = useCallback(
    async (mode: 'event' | 'dialog-close') => {
      const seq = ++refreshSeqRef.current;
      let items: readonly OnboardingModelLike[] | null = null;
      try {
        const pool = await fetchModelPool();
        if (Array.isArray(pool?.items)) items = pool.items;
      } catch {
        items = null;
      }
      if (!aliveRef.current || seq !== refreshSeqRef.current) return;
      if (phaseRef.current !== 'guide') return;
      if (isQuickchatStep(stepRef.current) || isProjectStep(stepRef.current)) return;
      if (items && hasEnabledModel(items)) {
        if (prefsRef.current.steps[LLM_MODEL_STEP] !== 'completed') {
          const next = markOnboardingStep(prefsRef.current, LLM_MODEL_STEP, 'completed');
          commitPrefs(next);
          writeOnboardingPrefs(next);
        }
        // 暂停态下用户在弹窗内创建成功：解除暂时隐藏并立即展示模型配置完成过渡步。
        setOverlayPaused(false);
        setStep('done');
        return;
      }
      if (mode === 'dialog-close') {
        // 弹窗关闭（含暂停后取消弹窗）：先解除暂时隐藏，再按模型池情况决定回到步骤 C 或保持完成态。
        setOverlayPaused(false);
        const currentStep = stepRef.current;
        if (currentStep === 'done') {
          // 查询失败时已完成态不回退；查到模型池但无可用模型时回到步骤 C 继续提示。
          if (items) setStep('create');
        } else if (currentStep === 'create' || isDialogStep(currentStep)) {
          // 弹窗关闭且未产生可用模型：回到步骤 C，方便重新打开新建弹窗；期间若已重新打开则保持弹窗指引。
          if (!document.querySelector(ONBOARDING_TARGETS.providerDialog)) {
            setStep('create');
          }
        }
      }
    },
    [],
  );

  /* 登录后（composition 就绪、有可用指引、平台层）评估一次：读取偏好状态；仅具备模型配置权限时自动弹选择框或续接引导。 */
  useEffect(() => {
    if (!eligible || evaluatedRef.current) return undefined;
    evaluatedRef.current = true;
    const token = ++evalTokenRef.current;
    let finished = false;
    const run = async () => {
      try {
        let raw: unknown;
        try {
          raw = await readOnboardingPrefs();
        } catch {
          return;
        }
        if (token !== evalTokenRef.current) return;
        const prefs = normalizeOnboardingPrefs(raw);
        commitPrefs(prefs);
        if (!isPlatform || !canConfigureModels) return;
        if (prefs.steps[LLM_MODEL_STEP] === 'skipped') return;
        let items: readonly OnboardingModelLike[] = [];
        if (prefs.steps[LLM_MODEL_STEP] !== 'completed') {
          try {
            const pool = await fetchModelPool();
            if (!Array.isArray(pool?.items)) return;
            items = pool.items;
          } catch {
            return;
          }
          if (token !== evalTokenRef.current) return;
        }
        const decision = resolveAutoOnboardingEntry({
          rawPrefs: prefs,
          hasAvailableModel: hasEnabledModel(items),
          perms: permsRef.current,
        });
        if (decision.kind === 'completed-silently') {
          commitPrefs(decision.prefs);
          writeOnboardingPrefs(decision.prefs);
          return;
        }
        if (decision.kind === 'chooser') {
          setPhase('chooser');
          return;
        }
        if (decision.kind === 'guide') {
          commitPrefs(decision.prefs);
          // 静默补记模型完成（如模型池已有可用模型后继续快捷对话引导）时同步落盘。
          if (decision.prefs.steps[LLM_MODEL_STEP] !== prefs.steps[LLM_MODEL_STEP]) {
            writeOnboardingPrefs(decision.prefs);
          }
          runModeRef.current = 'full';
          setRunMode('full');
          if (decision.stage === 'quickchat') startQuickchatGuide(pathRef.current);
          else if (decision.stage === 'project') startProjectGuide(pathRef.current);
          else startGuide();
        }
      } finally {
        finished = true;
      }
    };
    void run();
    return () => {
      if (finished) return;
      // 开发态 StrictMode 的挂载→清理→再挂载：未完成的评估允许下一次 setup 重跑。
      evaluatedRef.current = false;
      evalTokenRef.current += 1;
    };
  }, [eligible, canConfigureModels, commitPrefs, startGuide, startQuickchatGuide, startProjectGuide]);

  /* 命令面板 / 顶栏入口：支持打开选择框、目录弹窗（完整 + 单项）或直接启动某一项指引。 */
  useEffect(
    () =>
      subscribeOnboardingChooser(() => {
        if (!eligibleRef.current) return;
        evalTokenRef.current += 1;
        refreshSeqRef.current += 1;
        evaluatedRef.current = true;
        openChooser();
      }),
    [openChooser],
  );

  useEffect(
    () =>
      subscribeOnboardingHub(() => {
        if (!eligibleRef.current) return;
        evalTokenRef.current += 1;
        refreshSeqRef.current += 1;
        evaluatedRef.current = true;
        openHub();
      }),
    [openHub],
  );

  useEffect(
    () =>
      subscribeOnboardingFullGuide(() => {
        if (!eligibleRef.current) return;
        evalTokenRef.current += 1;
        refreshSeqRef.current += 1;
        evaluatedRef.current = true;
        handleStartFullFromHub();
      }),
    [handleStartFullFromHub],
  );

  useEffect(
    () =>
      subscribeOnboardingGuide((id) => {
        if (!eligibleRef.current) return;
        evalTokenRef.current += 1;
        refreshSeqRef.current += 1;
        evaluatedRef.current = true;
        launchGuideById(id, 'single');
      }),
    [launchGuideById],
  );

  /* 若引导进行中用户已经进入模型配置页 / 项目管理页（如直接点侧栏分组），导航步骤自动推进到下一步。 */
  useEffect(() => {
    if (phase !== 'guide') return;
    const currentPath = normalizeOnboardingPath(path);
    if (stepRef.current === 'intro' && currentPath === ONBOARDING_MODEL_CONFIG_PATH) {
      setStep('entry');
    }
    if (stepRef.current === 'projectIntro' && currentPath === ONBOARDING_PROJECTS_PATH) {
      setPageOrder(projectGuideOrder(ONBOARDING_PROJECTS_PATH));
      setStep('projectCreateEntry');
    }
  }, [phase, path]);

  /* 对话形象不是某个地址而是账号设置弹窗里的一个分区：弹窗打开并停在「对话形象」时，
     引导若还停在导航步骤（quickchatIntro）就推进到入口位置步骤——用户自己从头像菜单点进去也算。
     除了订阅，挂载时先同步看一眼弹窗此刻的状态：弹窗打开与这里订阅可能落在同一次提交里，只靠事件会漏。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform) return undefined;
    const advanceFromIntro = () => {
      if (phaseRef.current !== 'guide' || stepRef.current !== 'quickchatIntro') return;
      setPageOrder(quickchatGuideOrder(ONBOARDING_QUICKCHAT_CONFIG_PATH));
      setStep('quickchatPosition');
    };
    if (openedPersonalSettingsSection() === 'quickchat') advanceFromIntro();
    return subscribePersonalSettingsOpened((section) => {
      if (section === 'quickchat') advanceFromIntro();
    });
  }, [phase, isPlatform]);

  /* 快捷对话入口设置完成：账号设置弹窗随之收起，完成步骤去高亮真正生效的快捷对话入口。 */
  useEffect(() => {
    if (phase === 'guide' && step === 'quickchatDone') requestPersonalSettingsClose();
  }, [phase, step]);

  /* 项目名称步骤：自动切页签事件保证「基本信息」页签激活；目标出现后把项目名称输入框聚焦一次。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform || step !== 'projectName') return undefined;
    let focused = false;
    const focusNameInput = () => {
      if (focused) return;
      const field = document.querySelector<HTMLElement>(
        ONBOARDING_TARGETS.projectNameField,
      );
      const input = field?.querySelector<HTMLInputElement>('input');
      if (!input || input.disabled) return;
      focused = true;
      input.focus();
    };
    focusNameInput();
    const observer = new MutationObserver(focusNameInput);
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [phase, isPlatform, step]);

  /* 观察模型服务商弹窗（ProviderDialog 的 form）：打开时进入弹窗内分步指引，关闭后重新查询模型池。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform) {
      setProviderDialogOpen(false);
      setDialogCheckPending(false);
      return undefined;
    }
    const hasDialog = () =>
      Boolean(document.querySelector(ONBOARDING_TARGETS.providerDialog));
    let open =
      isQuickchatStep(stepRef.current) || isProjectStep(stepRef.current)
        ? false
        : hasDialog();
    setProviderDialogOpen(open);
    if (open) enterProviderDialogSteps();
    const observer = new MutationObserver(() => {
      if (isQuickchatStep(stepRef.current) || isProjectStep(stepRef.current)) return;
      const nextOpen = hasDialog();
      if (nextOpen === open) return;
      open = nextOpen;
      setProviderDialogOpen(nextOpen);
      if (nextOpen) {
        enterProviderDialogSteps();
        return;
      }
      setDialogCheckPending(true);
      void applyPoolResult('dialog-close').finally(() => {
        if (aliveRef.current) setDialogCheckPending(false);
      });
    });
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [phase, isPlatform, applyPoolResult, enterProviderDialogSteps]);

  /* 观察新建项目弹窗（ProjectDialog 的表单）：仅在项目引导步骤启用。
   * 弹窗打开时进入第一个页签步骤；关闭且未创建成功时回到「新建项目」入口并解除暂停。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform || !isProjectStep(stepRef.current)) {
      return undefined;
    }
    const hasDialog = () =>
      Boolean(document.querySelector(ONBOARDING_TARGETS.projectDialog));
    let open = hasDialog();
    const sync = () => {
      if (phaseRef.current !== 'guide' || !isProjectStep(stepRef.current)) return;
      const nextOpen = hasDialog();
      if (nextOpen === open) return;
      open = nextOpen;
      const current = stepRef.current;
      if (nextOpen) {
        if (current === 'projectCreateEntry') setStep('projectBasic');
        return;
      }
      // 创建成功事件已切到 projectDone；其余关闭都按取消处理，回到入口重新展示引导。
      if (current === 'projectDone') return;
      setOverlayPaused(false);
      setStep('projectCreateEntry');
    };
    if (open && stepRef.current === 'projectCreateEntry') setStep('projectBasic');
    const observer = new MutationObserver(sync);
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [phase, isPlatform, step]);

  /* 进入项目弹窗内的页签步骤时派发切换事件，让 ProjectDialog 自动展示对应页签面板。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform) return;
    const tab = onboardingProjectTabForStep(step);
    if (!tab) return;
    window.dispatchEvent(
      new CustomEvent(ONBOARDING_PROJECT_TAB_EVENT, { detail: { tab } }),
    );
  }, [phase, isPlatform, step]);

  /* 新建项目创建成功后：记录 projectCreation=completed 并切到最终完成步（同时解除暂停）。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform || !isProjectStep(step)) return undefined;
    const handleProjectCreated = () => {
      if (phaseRef.current !== 'guide' || !isProjectStep(stepRef.current)) return;
      const next = markOnboardingStep(prefsRef.current, PROJECT_CREATION_STEP, 'completed');
      commitPrefs(next);
      writeOnboardingPrefs(next);
      setOverlayPaused(false);
      setStep('projectDone');
    };
    window.addEventListener(ONBOARDING_PROJECT_CREATED_EVENT, handleProjectCreated);
    return () =>
      window.removeEventListener(ONBOARDING_PROJECT_CREATED_EVENT, handleProjectCreated);
  }, [phase, isPlatform, step]);

  /* 处于「拉取模型列表」步骤时，远端模型列表渲染出现即自动进入勾选步骤。
   * 进入该步骤时已有列表则不自动跳过（从勾选步骤回退时保留回退能力）。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform || step !== 'providerFetch') {
      return undefined;
    }
    const selector = ONBOARDING_TARGETS.providerModels;
    if (document.querySelector(selector)) return undefined;
    const observer = new MutationObserver(() => {
      if (!document.querySelector(selector)) return;
      observer.disconnect();
      if (stepRef.current === 'providerFetch') setStep('providerModels');
    });
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [phase, isPlatform, step]);

  /* 弹窗内下拉框（预设 / 协议）选择后自动推进到下一步（providerName / providerBaseUrl），无需再点「下一步」。
   * 仅在引导中且当前步骤与下拉框对应时监听（切步即清理防重复触发），正常表单编辑不受影响。
   * 值变化时 antd Select 的 onChange 与 onSelect 会先后派发两次同名事件：这里按注册时固定的 step
   * 计算下一步并校验 stepRef，同一轮重复事件只会重复 setStep 同一个下一步，不会连跳两步。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform) return undefined;
    if (step !== 'providerPreset' && step !== 'providerProtocol') return undefined;
    const expectedField: OnboardingSelectField =
      step === 'providerPreset' ? 'preset' : 'protocol';
    const handleSelect = (event: Event) => {
      if (phaseRef.current !== 'guide') return;
      const detail = parseOnboardingSelectDetail(
        (event as CustomEvent<unknown>).detail,
      );
      if (!detail || detail.field !== expectedField) return;
      if (stepRef.current !== step) return;
      const next = onboardingSelectAdvance(step, detail.field);
      if (next) setStep(next);
    };
    window.addEventListener(ONBOARDING_SELECT_EVENT, handleSelect);
    return () => window.removeEventListener(ONBOARDING_SELECT_EVENT, handleSelect);
  }, [phase, isPlatform, step]);

  /* 快捷对话入口位置选择（onChange / 点击当前已选项）后自动推进到保存步骤；
   * 仅在引导中且当前步骤为 quickchatPosition 时监听，重复事件只重复 setStep 同一个下一步。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform || step !== 'quickchatPosition') return undefined;
    const handleQuickchatMode = () => {
      if (phaseRef.current !== 'guide' || stepRef.current !== 'quickchatPosition') return;
      setStep('quickchatSave');
    };
    window.addEventListener(ONBOARDING_QUICKCHAT_MODE_EVENT, handleQuickchatMode);
    return () =>
      window.removeEventListener(ONBOARDING_QUICKCHAT_MODE_EVENT, handleQuickchatMode);
  }, [phase, isPlatform, step]);

  /* 保存确认弹窗联动：quickchatSave 检测到确认按钮出现 → 自动切 quickchatConfirm（重看已完成 / 已跳过项时也必须推进）；
   * 弹窗取消关闭（确认按钮消失且本轮尚未保存）→ 回到 quickchatSave。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform) return undefined;
    if (step !== 'quickchatSave' && step !== 'quickchatConfirm') return undefined;
    if (step === 'quickchatSave') {
      quickchatSavedInRunRef.current = false;
    }
    const hasConfirm = () =>
      Boolean(document.querySelector(ONBOARDING_TARGETS.quickchatSaveConfirm));
    const sync = () => {
      if (phaseRef.current !== 'guide') return;
      const current = stepRef.current;
      if (current === 'quickchatSave' && hasConfirm()) {
        setStep('quickchatConfirm');
        return;
      }
      if (current === 'quickchatConfirm' && !hasConfirm()) {
        if (quickchatSavedInRunRef.current && isQuickchatEntryResolved(prefsRef.current)) return;
        // 暂停后取消确认弹窗：解除暂时隐藏并回到保存步骤重新展示引导。
        setOverlayPaused(false);
        setStep('quickchatSave');
      }
    };
    sync();
    const observer = new MutationObserver(sync);
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [phase, isPlatform, step]);

  /* 快捷对话设置保存成功后：记录 quickchatEntry=completed 并切到完成步骤。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform || !isQuickchatStep(step)) return undefined;
    const handleSaved = () => {
      if (phaseRef.current !== 'guide' || !isQuickchatStep(stepRef.current)) return;
      quickchatSavedInRunRef.current = true;
      const next = markOnboardingStep(prefsRef.current, QUICKCHAT_ENTRY_STEP, 'completed');
      commitPrefs(next);
      writeOnboardingPrefs(next);
      // 暂停态下用户确认保存成功：解除暂时隐藏并进入配置全部完成步骤。
      setOverlayPaused(false);
      setStep('quickchatDone');
    };
    window.addEventListener(ONBOARDING_QUICKCHAT_SAVED_EVENT, handleSaved);
    return () =>
      window.removeEventListener(ONBOARDING_QUICKCHAT_SAVED_EVENT, handleSaved);
  }, [phase, isPlatform, step]);

  /* 弹窗内输入框（名称 / Base URL / API Key / Provider Key）按 Enter 直接进入下一步：
   * 捕获阶段拦下表单默认 submit，避免 ProviderDialog 校验失败报错；仅在引导中且当前步骤对应的
   * 目标输入区域内生效，其他字段、Shift+Enter 与输入法组合态保持原生行为。
   * 切步即清理监听；按注册时固定的 step 计算下一步并校验 stepRef，重复事件只重复 setStep 同一个下一步。 */
  useEffect(() => {
    if (phase !== 'guide' || !isPlatform) return undefined;
    const next = onboardingEnterAdvance(step);
    if (!next) return undefined;
    const selector = onboardingStepTarget(step);
    if (!selector) return undefined;
    const handleKeyDownCapture = (event: KeyboardEvent) => {
      if (event.key !== 'Enter') return;
      if (event.isComposing || event.keyCode === 229) return;
      if (event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return;
      if (phaseRef.current !== 'guide' || stepRef.current !== step) return;
      const origin = event.target instanceof Element ? event.target : null;
      if (!origin?.closest(selector)) return;
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      if (!validateRequiredStepInput(step)) return;
      setStep(next);
    };
    document.addEventListener('keydown', handleKeyDownCapture, true);
    return () => document.removeEventListener('keydown', handleKeyDownCapture, true);
  }, [phase, isPlatform, step, validateRequiredStepInput]);

  /* 兜底：引导未显示（idle）但 pref 仍为新手且模型步未解决时，普通界面成功添加可用模型后补记
   * llmModel=completed，刷新后 resolveOnboardingEntry 会继续到快捷对话引导；已 skipped / completed、
   * 老手或未选择身份的用户不受影响。 */
  const resumeIdleModelStep = useCallback(async () => {
    if (!aliveRef.current || phaseRef.current !== 'idle') return;
    const snapshot = prefsRef.current;
    if (snapshot.choice !== 'novice') return;
    const snapshotState = snapshot.steps[LLM_MODEL_STEP];
    if (snapshotState === 'completed' || snapshotState === 'skipped') return;
    const seq = ++refreshSeqRef.current;
    let items: readonly OnboardingModelLike[] | null = null;
    try {
      const pool = await fetchModelPool();
      if (Array.isArray(pool?.items)) items = pool.items;
    } catch {
      return;
    }
    if (!aliveRef.current || seq !== refreshSeqRef.current) return;
    if (phaseRef.current !== 'idle') return;
    const current = prefsRef.current;
    if (current.choice !== 'novice') return;
    const currentState = current.steps[LLM_MODEL_STEP];
    if (currentState === 'completed' || currentState === 'skipped') return;
    if (!items || !hasEnabledModel(items)) return;
    const next = markOnboardingStep(current, LLM_MODEL_STEP, 'completed');
    commitPrefs(next);
    writeOnboardingPrefs(next);
  }, [commitPrefs]);

  /* 模型池因任意写入发生变化：引导中（含暂时隐藏的暂停态）出现可用模型即进入完成步骤；
   * 引导未显示时对未解决的新手做静默补记兜底。 */
  useEffect(() => {
    if (!eligible) return undefined;
    return subscribeAiModelsChanged(() => {
      if (phaseRef.current === 'guide') {
        void applyPoolResult('event');
        return;
      }
      void resumeIdleModelStep();
    });
  }, [eligible, applyPoolResult, resumeIdleModelStep]);

  const isVeteranHint = phase === 'veteran-hint';
  let targetSelector: string | null = null;
  if (phase === 'guide') targetSelector = onboardingStepTarget(step);
  else if (isVeteranHint) targetSelector = ONBOARDING_TARGETS.searchTrigger;
  /* 目标未渲染时等待 DOM 出现再展示 Tour，避免蒙层与面板居中错位。 */
  useEffect(() => {
    if ((phase !== 'guide' && !isVeteranHint) || !isPlatform || !targetSelector) {
      setTargetState(null);
      return undefined;
    }
    const sync = () => {
      const element = document.querySelector<HTMLElement>(targetSelector);
      setTargetState((prev) => {
        if (!element) return prev === null ? prev : null;
        if (
          prev &&
          prev.selector === targetSelector &&
          prev.element === element
        ) {
          return prev;
        }
        return { selector: targetSelector, element };
      });
    };
    sync();
    const observer = new MutationObserver(sync);
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [phase, isVeteranHint, isPlatform, targetSelector]);

  const currentTarget =
    targetSelector && targetState?.selector === targetSelector
      ? targetState.element
      : null;
  const targetReady =
    (phase === 'guide' &&
      (step === 'done' || step === 'quickchatDone' || step === 'projectDone')) ||
    Boolean(currentTarget);
  const showChooser = phase === 'chooser' && isPlatform && canConfigureModels;
  const showHub = phase === 'hub' && hasAnyGuide;
  const activeOpGuide = activeOpGuideId ? getOperationGuide(activeOpGuideId) : null;
  const totalGuideCount = availableOperationGuides.length;
  const totalCompletedCount = availableOperationGuides.filter(
    (guide) => prefsSnapshot.steps[guide.id] === 'completed',
  ).length;
  const hasNextAfterProject =
    runMode === 'full' && Boolean(nextOperationGuideInQueue(availableOperationGuides, 'projectCreation'));
  const hasNextAfterActiveOp = Boolean(
    activeOpGuide &&
      runMode === 'full' &&
      nextOperationGuideInQueue(availableOperationGuides, activeOpGuide.id),
  );
  // 保留旧函数引用以免未使用告警。
  void availableCoreGuides;
  void resolveFullFlowStartGuide;
  void nextFullFlowGuide;
  const dialogStepActive = isDialogStep(step);
  const projectDialogStepActive = isProjectDialogStep(step);
  const showTour =
    phase === 'guide' &&
    isPlatform &&
    hasAnyGuide &&
    !overlayPaused &&
    !dialogCheckPending &&
    targetReady &&
    (isProjectStep(step)
      ? true
      : dialogStepActive
        ? providerDialogOpen
        : !providerDialogOpen);
  const showVeteranHint =
    isVeteranHint && isPlatform && hasAnyGuide && targetReady;
  const currentIndex = isVeteranHint ? 0 : Math.max(0, order.indexOf(step));
  const showSpotlight = Boolean(currentTarget) && (showTour || showVeteranHint);

  /* 高亮环 Portal 到 body，按目标视口矩形定位；滚动 / 缩放 / 目标变化时重新测量。
   * rc-tour 只监听 window 的 scroll（非捕获），弹窗内部滚动容器（.ant-modal-body / .mcfg-remote-grid）
   * 的 scroll 不会冒泡到 window，蒙版镂空与气泡不会跟随；这里在 rAF 重测高亮环时同步补发一次
   * window scroll，利用 rc-tour 现有监听重算蒙版与气泡。补发期间用 ref 跳过自己的捕获监听，避免递归。 */
  useLayoutEffect(() => {
    if (!showSpotlight || !currentTarget) {
      setSpotlightRect(null);
      return undefined;
    }
    let frame = 0;
    const measure = () => {
      frame = 0;
      if (!currentTarget.isConnected) {
        setSpotlightRect(null);
        return;
      }
      const rect = currentTarget.getBoundingClientRect();
      const next: SpotlightRect = {
        left: rect.left - SPOTLIGHT_RING_OUTSET,
        top: rect.top - SPOTLIGHT_RING_OUTSET,
        width: rect.width + SPOTLIGHT_RING_OUTSET * 2,
        height: rect.height + SPOTLIGHT_RING_OUTSET * 2,
      };
      setSpotlightRect((prev) => {
        if (
          prev &&
          prev.left === next.left &&
          prev.top === next.top &&
          prev.width === next.width &&
          prev.height === next.height
        ) {
          return prev;
        }
        return next;
      });
      if ((showTour || showVeteranHint) && !dispatchingTourScrollRef.current) {
        dispatchingTourScrollRef.current = true;
        try {
          window.dispatchEvent(new Event('scroll'));
        } finally {
          dispatchingTourScrollRef.current = false;
        }
      }
    };
    const scheduleMeasure = () => {
      if (dispatchingTourScrollRef.current || frame !== 0) return;
      frame = requestAnimationFrame(measure);
    };
    measure();
    window.addEventListener('resize', scheduleMeasure);
    document.addEventListener('scroll', scheduleMeasure, true);
    return () => {
      if (frame !== 0) cancelAnimationFrame(frame);
      window.removeEventListener('resize', scheduleMeasure);
      document.removeEventListener('scroll', scheduleMeasure, true);
    };
  }, [showSpotlight, showTour, showVeteranHint, currentTarget]);

  /* 弹窗内步骤进入新目标时把当前字段滚进弹窗可视区居中；进入模型多选步骤时再把弹窗滚动容器
   * 直接滚到底部，保证很长的模型列表与底部区域完整可见。页面步骤与老手提示不主动滚动页面。 */
  useEffect(() => {
    if (!showSpotlight || phase !== 'guide' || !currentTarget || !isDialogStep(step)) return;
    if (step === 'providerModels') {
      currentTarget.scrollIntoView({ block: 'end', inline: 'nearest' });
      const modalBody = currentTarget.closest<HTMLElement>('.ant-modal-body');
      if (modalBody) modalBody.scrollTop = modalBody.scrollHeight;
      return;
    }
    currentTarget.scrollIntoView({ block: 'center', inline: 'nearest' });
  }, [showSpotlight, phase, currentTarget, step]);

  const tourSteps = useMemo<NonNullable<TourProps['steps']>>(() => {
    if (isVeteranHint) {
      return [
        {
          title: copy.veteranHintTitle,
          description: copy.veteranHintDescription,
          target: currentTarget,
        },
      ];
    }
    return order.map((stepKey) => ({
      title: copy.steps[stepKey].title,
      description:
        stepKey === step && stepWarning ? (
          <>
            <div>{copy.steps[stepKey].description}</div>
            <div key={stepWarning.seq} className="wh-onboarding-step-warning" role="alert">
              {stepWarning.text}
            </div>
          </>
        ) : (
          copy.steps[stepKey].description
        ),
      target:
        stepKey === step
          ? stepKey === 'done' || stepKey === 'projectDone'
            ? null
            : currentTarget
          : undefined,
      // 弹窗内步骤同样使用遮罩与镂空高亮；仅把气泡放到目标右侧，避免遮挡下拉与表单控件。
      ...(isDialogStep(stepKey)
        ? { placement: 'rightTop' as const }
        : {}),
    }));
  }, [isVeteranHint, order, step, copy, currentTarget, stepWarning]);

  const handlePrimary = useCallback(
    (stepAt: LlmModelGuideStep) => {
      if (stepAt === 'intro') {
        navigate(ONBOARDING_MODEL_CONFIG_PATH);
        setStep('entry');
        return;
      }
      if (stepAt === 'entry') {
        setStep('create');
        return;
      }
      if (stepAt === 'create') {
        document
          .querySelector<HTMLButtonElement>(ONBOARDING_TARGETS.newProvider)
          ?.click();
        return;
      }
      if (isDialogStep(stepAt)) {
        if (stepAt === 'providerFetch') {
          // 已拉取过模型（从勾选步骤回退）时直接前进，避免列表不变导致无法自动推进。
          if (document.querySelector(ONBOARDING_TARGETS.providerModels)) {
            setStep('providerModels');
            return;
          }
          document
            .querySelector<HTMLButtonElement>(ONBOARDING_TARGETS.providerFetchModels)
            ?.click();
          return;
        }
        if (stepAt === 'providerSubmit') {
          document
            .querySelector<HTMLButtonElement>(ONBOARDING_TARGETS.providerSubmit)
            ?.click();
          return;
        }
        if (!validateRequiredStepInput(stepAt)) return;
        const next = nextDialogStep(stepAt);
        if (next) setStep(next);
        return;
      }
      if (stepAt === 'done') {
        // 模型配置完成过渡步：记录模型完成；单项模式或后续无可用指引时直接结束，否则进入下一项指引。
        if (prefsRef.current.steps[LLM_MODEL_STEP] !== 'completed') {
          const next = markOnboardingStep(prefsRef.current, LLM_MODEL_STEP, 'completed');
          commitPrefs(next);
          writeOnboardingPrefs(next);
        }
        const nextGuide =
          runModeRef.current === 'full'
            ? nextOperationGuideInQueue(availableOperationGuidesRef.current, 'llmModel')
            : null;
        if (!nextGuide) {
          finishGuide('completed');
          return;
        }
        if (nextGuide === 'quickchatEntry') {
          // 引导自己打开账号设置弹窗并停在「对话形象」：不必再走高亮头像的导航步骤，直接从入口位置开始。
          requestPersonalSettings('quickchat');
          startQuickchatGuide(ONBOARDING_QUICKCHAT_CONFIG_PATH);
          return;
        }
        if (nextGuide === 'projectCreation') {
          navigate(ONBOARDING_PROJECTS_PATH);
          startProjectGuide(ONBOARDING_PROJECTS_PATH);
          return;
        }
        launchGuideById(nextGuide, 'full');
        return;
      }
      if (stepAt === 'quickchatIntro') {
        // 对话形象在右上角头像 →「账号设置」弹窗里：停在当前页打开弹窗（停在「对话形象」），不整页跳转。
        requestPersonalSettings('quickchat');
        setPageOrder(quickchatGuideOrder(ONBOARDING_QUICKCHAT_CONFIG_PATH));
        setStep('quickchatPosition');
        return;
      }
      if (stepAt === 'quickchatPosition') {
        setStep('quickchatSave');
        return;
      }
      if (stepAt === 'quickchatSave') {
        const button = document.querySelector<HTMLButtonElement>(
          ONBOARDING_TARGETS.quickchatSaveButton,
        );
        if (button && !button.disabled) {
          button.click();
          return;
        }
        // 无未保存更改时保存按钮被禁用：请求快捷对话页打开保存确认弹窗。
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent(ONBOARDING_QUICKCHAT_SAVE_REQUEST_EVENT));
        }
        return;
      }
      if (stepAt === 'quickchatConfirm') {
        document
          .querySelector<HTMLButtonElement>(ONBOARDING_TARGETS.quickchatSaveConfirm)
          ?.click();
        return;
      }
      if (stepAt === 'quickchatDone') {
        // 快捷对话入口设置完成过渡步：记录 quickchatEntry=completed；完整模式继续下一项指引，否则收尾。
        const current = prefsRef.current;
        if (current.steps[QUICKCHAT_ENTRY_STEP] !== 'completed') {
          const next = markOnboardingStep(current, QUICKCHAT_ENTRY_STEP, 'completed');
          commitPrefs(next);
          writeOnboardingPrefs(next);
        }
        const nextGuide =
          runModeRef.current === 'full'
            ? nextOperationGuideInQueue(availableOperationGuidesRef.current, 'quickchatEntry')
            : null;
        if (!nextGuide) {
          setOverlayPaused(false);
          clearHighlightState();
          setPhase('idle');
          return;
        }
        if (nextGuide === 'projectCreation') {
          navigate(ONBOARDING_PROJECTS_PATH);
          startProjectGuide(ONBOARDING_PROJECTS_PATH);
          return;
        }
        launchGuideById(nextGuide, 'full');
        return;
      }
      if (stepAt === 'projectIntro') {
        navigate(ONBOARDING_PROJECTS_PATH);
        setPageOrder(projectGuideOrder(ONBOARDING_PROJECTS_PATH));
        setStep('projectCreateEntry');
        return;
      }
      if (stepAt === 'projectCreateEntry') {
        document
          .querySelector<HTMLButtonElement>(ONBOARDING_TARGETS.projectCreateButton)
          ?.click();
        return;
      }
      if (isProjectTabStep(stepAt) || stepAt === 'projectName') {
        if (!validateRequiredStepInput(stepAt)) return;
        const next = nextProjectStep(stepAt);
        if (next) setStep(next);
        return;
      }
      if (stepAt === 'projectSubmit') {
        document
          .querySelector<HTMLButtonElement>(ONBOARDING_TARGETS.projectCreateSubmit)
          ?.click();
        return;
      }
      if (stepAt === 'projectDone') {
        if (runModeRef.current === 'full') {
          const current = prefsRef.current;
          if (current.steps[PROJECT_CREATION_STEP] !== 'completed') {
            const next = markOnboardingStep(current, PROJECT_CREATION_STEP, 'completed');
            commitPrefs(next);
            writeOnboardingPrefs(next);
          }
          const nextGuide = nextOperationGuideInQueue(
            availableOperationGuidesRef.current,
            'projectCreation',
          );
          if (nextGuide) {
            launchGuideById(nextGuide, 'full');
            return;
          }
        }
        finishProjectGuide('completed');
        return;
      }
      finishGuide('completed');
    },
    [clearHighlightState, commitPrefs, finishGuide, finishProjectGuide, launchGuideById, startProjectGuide, startQuickchatGuide, validateRequiredStepInput],
  );

  const handleSkip = useCallback(
    (stepAt: LlmModelGuideStep) => {
      // 点击「跳过」直接关闭当前指引（与右上角关闭同口径；重看已完成项时由 preserveCompleted 保留 completed）。
      setOverlayPaused(false);
      clearHighlightState();
      if (isQuickchatStep(stepAt)) {
        finishQuickchatGuide(stepAt === 'quickchatDone' ? 'completed' : 'skipped');
        return;
      }
      if (isProjectStep(stepAt)) {
        finishProjectGuide(stepAt === 'projectDone' ? 'completed' : 'skipped');
        return;
      }
      finishGuide(stepAt === 'done' ? 'completed' : 'skipped');
    },
    [clearHighlightState, finishGuide, finishProjectGuide, finishQuickchatGuide],
  );

  /* 点击高亮目标等价于气泡主按钮「下一步 / 去添加 / 去保存 / 确认保存等」（全流程统一规则）：
   * onboardingTargetClickAdvances 列出导航 / 按钮类步骤，捕获阶段阻止原元素默认行为并统一走 handlePrimary；
   * handlePrimary 对这些步骤会程序化点击同一目标，合成点击（isTrusted=false）不再拦截以免递归。
   * 禁用态按钮不派发 click（如无改动时的保存按钮），用 pointerdown 捕获兜底执行同一主按钮动作；
   * 输入 / 选择类步骤（下拉、输入框、多选、单选）与老手提示保持原生交互，不拦截点击。 */
  useEffect(() => {
    if (!showTour || phase !== 'guide' || !onboardingTargetClickAdvances(step)) {
      return undefined;
    }
    const selector = onboardingStepTarget(step);
    if (!selector) return undefined;
    const activate = (event: Event) => {
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      handlePrimary(step);
    };
    const handleClickCapture = (event: MouseEvent) => {
      if (!event.isTrusted) return;
      const origin = event.target instanceof Element ? event.target : null;
      const hit = origin?.closest(selector);
      if (!hit) return;
      activate(event);
    };
    const handlePointerDownCapture = (event: PointerEvent) => {
      if (event.button !== 0) return;
      const origin = event.target instanceof Element ? event.target : null;
      const hit = origin?.closest(selector);
      if (!(hit instanceof HTMLButtonElement) || !hit.disabled) return;
      activate(event);
    };
    document.addEventListener('click', handleClickCapture, true);
    document.addEventListener('pointerdown', handlePointerDownCapture, true);
    return () => {
      document.removeEventListener('click', handleClickCapture, true);
      document.removeEventListener('pointerdown', handlePointerDownCapture, true);
    };
  }, [showTour, phase, step, handlePrimary]);

  const handleVeteranHintClose = useCallback(() => {
    // 仅收起老手提示蒙层，不写完成 / 跳过标记（choice='veteran' 已在选择时落盘）。
    setOverlayPaused(false);
    clearHighlightState();
    setPhase('idle');
  }, [clearHighlightState]);

  const handleTourClose = useCallback(() => {
    setOverlayPaused(false);
    clearHighlightState();
    if (phaseRef.current === 'veteran-hint') {
      handleVeteranHintClose();
      return;
    }
    const current = stepRef.current;
    if (isQuickchatStep(current)) {
      finishQuickchatGuide(current === 'quickchatDone' ? 'completed' : 'skipped');
      return;
    }
    if (isProjectStep(current)) {
      finishProjectGuide(current === 'projectDone' ? 'completed' : 'skipped');
      return;
    }
    if (current === 'done') {
      if (runModeRef.current === 'single') {
        finishGuide('completed');
        return;
      }
      // 模型已完成、关闭快捷对话过渡步：记为模型完成 + 快捷对话跳过，避免下次重复引导。
      const withModel = markOnboardingStep(prefsRef.current, LLM_MODEL_STEP, 'completed');
      const next = markOnboardingStep(withModel, QUICKCHAT_ENTRY_STEP, 'skipped');
      commitPrefs(next);
      writeOnboardingPrefs(next);
      setPhase('idle');
      return;
    }
    finishGuide('skipped');
  }, [
    clearHighlightState,
    commitPrefs,
    finishGuide,
    finishProjectGuide,
    finishQuickchatGuide,
    handleVeteranHintClose,
  ]);

  const hasNextAfterModel =
    runMode === 'full' && Boolean(nextOperationGuideInQueue(availableOperationGuides, 'llmModel'));
  const hasNextAfterQuickchat =
    runMode === 'full' && Boolean(nextOperationGuideInQueue(availableOperationGuides, 'quickchatEntry'));

  return (
    <>
      <AppDialog
        open={showChooser}
        onClose={handleChooserClose}
        size="sm"
        title={copy.chooserTitle}
        footer={
          <div className="wh-onboarding-chooser-actions">
            <Button
              variant="text"
              color="default"
              className="wh-onboarding-chooser-browse"
              onClick={openHub}
            >
              {copy.chooserBrowse}
            </Button>
            <Button onClick={handleChooseVeteran}>{copy.chooserVeteran}</Button>
            <Button type="primary" data-autofocus onClick={handleChooseNovice}>
              {copy.chooserNovice}
            </Button>
          </div>
        }
      >
        <p className="wh-onboarding-chooser-desc">{copy.chooserDescription}</p>
      </AppDialog>
      <OnboardingHubDialog
        open={showHub}
        language={language}
        layer={layer}
        guides={availableOperationGuides}
        prefs={prefsSnapshot}
        copy={copy}
        showFullAction={availableOperationGuides.length > 0}
        coreCount={totalGuideCount}
        coreCompleted={totalCompletedCount}
        onClose={() => setPhase('idle')}
        onStartFull={handleStartFullFromHub}
        onStartSingle={(id) => launchGuideById(id, 'single')}
      />
      {activeOpGuide && activeOpGuide.engine === 'declarative' ? (
        <OperationGuideTour
          key={activeOpGuide.id}
          guide={activeOpGuide}
          projectId={projectId}
          availableIds={availableOperationIds}
          hasNextInFullFlow={hasNextAfterActiveOp}
          onOpenQuickChat={onOpenQuickChat}
          onFillQuickChatDraft={onFillQuickChatDraft}
          onComplete={(id) => finishOperationGuide(id, 'completed')}
          onDismiss={(id) => finishOperationGuide(id, 'skipped')}
          onStartNext={(nextId) => launchGuideById(nextId, 'single')}
        />
      ) : null}
      {showTour || showVeteranHint ? (
        // 弹窗内步骤低于 Select 下拉层（1050）但高于 Modal（1000），下拉仍可见可点；页面步骤保持默认 1070。
        <Tour
          className="wh-onboarding-tour"
          classNames={{
            root: 'wh-onboarding-root',
            mask: 'wh-onboarding-mask',
            section: 'wh-onboarding-section',
            header: 'wh-onboarding-header',
            title: 'wh-onboarding-title',
            description: 'wh-onboarding-description',
            footer: 'wh-onboarding-footer',
            actions: 'wh-onboarding-actions',
            indicators: 'wh-onboarding-indicators',
            indicator: 'wh-onboarding-indicator',
            close: 'wh-onboarding-close',
          }}
          mask={{ color: 'var(--wh-onboarding-scrim)' }}
          gap={{ offset: 6, radius: 10 }}
          zIndex={dialogStepActive || projectDialogStepActive ? 1040 : undefined}
          open
          current={currentIndex}
          steps={tourSteps}
          onClose={handleTourClose}
          actionsRender={(_originNode, info) => {
            if (isVeteranHint) {
              return (
                <Button type="primary" onClick={handleVeteranHintClose}>
                  {copy.gotIt}
                </Button>
              );
            }
            const stepAt = order[info.current] ?? stepRef.current;
            if (stepAt === 'done') {
              return (
                <Button type="primary" onClick={() => handlePrimary(stepAt)}>
                  {hasNextAfterModel ? copy.next : copy.finish}
                </Button>
              );
            }
            if (stepAt === 'quickchatDone') {
              return (
                <Button type="primary" onClick={() => handlePrimary(stepAt)}>
                  {hasNextAfterQuickchat ? copy.next : copy.finish}
                </Button>
              );
            }
            if (stepAt === 'projectDone') {
              return (
                <Button type="primary" onClick={() => handlePrimary(stepAt)}>
                  {hasNextAfterProject ? copy.next : copy.finish}
                </Button>
              );
            }
            if (stepAt === 'quickchatConfirm') {
              // 确认弹窗已遮住页面：不显示上一步，避免弹窗遮挡导致错位。
              return (
                <>
                  <Button
                    variant="text"
                    color="default"
                    onClick={() => handleSkip(stepAt)}
                  >
                    {copy.skip}
                  </Button>
                  <Button type="primary" onClick={() => handlePrimary(stepAt)}>
                    {copy.confirmSave}
                  </Button>
                </>
              );
            }
            const stepIndex = order.indexOf(stepAt);
            return (
              <>
                <Button
                  variant="text"
                  color="default"
                  onClick={() => handleSkip(stepAt)}
                >
                  {copy.skip}
                </Button>
                {stepIndex > 0 ? (
                  <Button onClick={() => setStep(order[stepIndex - 1])}>
                    {copy.prev}
                  </Button>
                ) : null}
                <Button type="primary" onClick={() => handlePrimary(stepAt)}>
                  {stepAt === 'create'
                    ? copy.goAdd
                    : stepAt === 'providerFetch'
                      ? copy.fetchModels
                      : stepAt === 'providerSubmit'
                        ? copy.createProvider
                        : stepAt === 'quickchatSave'
                          ? copy.goSave
                          : stepAt === 'projectSubmit'
                            ? copy.createProject
                            : copy.next}
                </Button>
              </>
            );
          }}
        />
      ) : null}
      {showSpotlight && spotlightRect
        ? createPortal(
            <div
              className={ONBOARDING_SPOTLIGHT_RING_CLASS}
              aria-hidden="true"
              style={{
                left: spotlightRect.left,
                top: spotlightRect.top,
                width: spotlightRect.width,
                height: spotlightRect.height,
              }}
            />,
            document.body,
          )
        : null}
    </>
  );
}
