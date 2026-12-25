import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Button, Tour } from 'antd';
import type { TourProps } from 'antd';
import { navigate } from '../../router';
import { useTheme } from '../ThemeProvider';
import { ONBOARDING_SPOTLIGHT_RING_CLASS } from './onboarding';
import {
  getOperationGuide,
  resolveGuidePath,
  type OperationGuideId,
  type OperationGuideSpec,
} from './operationGuides';

const SPOTLIGHT_RING_OUTSET = 4;
const TARGET_FALLBACK_TIMEOUT_MS = 2500;
const TARGET_WAIT_GRACE_MS = 300;
const SIDEBAR_TOGGLE_SELECTOR = 'button[aria-controls="qc-session-sidebar"]';
const SIDEBAR_TOGGLE_MAX_FRAMES = 60;

/** 主按钮「下一步」触发的目标：仅 button / [role="button"] / [role="menuitem"] / 单入口侧栏分组头，跳过链接与禁用控件。 */
function findAdvanceClickTarget(node: HTMLElement): HTMLElement | null {
  if (node.closest('a')) return null;
  const candidates: HTMLElement[] = [];
  if (node.matches('button, [role="button"], [role="menuitem"], [data-nav-group]')) {
    candidates.push(node);
  } else {
    candidates.push(...node.querySelectorAll<HTMLElement>('button, [role="button"], [role="menuitem"]'));
  }
  return (
    candidates.find(
      (candidate) =>
        !(candidate instanceof HTMLButtonElement && candidate.disabled) &&
        candidate.getAttribute('aria-disabled') !== 'true',
    ) ?? null
  );
}

interface SpotlightRect {
  left: number;
  top: number;
  width: number;
  height: number;
}

export interface OperationGuideTourProps {
  guide: OperationGuideSpec;
  projectId: string | null;
  availableIds: ReadonlySet<OperationGuideId>;
  hasNextInFullFlow?: boolean;
  onOpenQuickChat?: () => void;
  onFillQuickChatDraft?: (prompt: string) => void;
  onComplete: (guideId: OperationGuideId) => void;
  onDismiss: (guideId: OperationGuideId) => void;
  onStartNext: (nextId: OperationGuideId) => void;
}

/**
 * 通用声明式用户操作指引执行器：
 * - 驱动除 3 条核心初始化流程（llmModel / quickchatEntry / projectCreation）外的全部操作指引；
 * - 进入步骤时自动按 :projectId 解析并导航到目标页面；
 * - 目标元素若 2.5s 内未渲染，自动退回居中卡片展示，禁止静默卡死；
 * - 末步展示完成确认与推荐下一步指引入口。
 */
export function OperationGuideTour({
  guide,
  projectId,
  availableIds,
  hasNextInFullFlow = false,
  onOpenQuickChat,
  onFillQuickChatDraft,
  onComplete,
  onDismiss,
  onStartNext,
}: OperationGuideTourProps) {
  const { language } = useTheme();
  const [stepIndex, setStepIndex] = useState(0);
  const [targetEl, setTargetEl] = useState<HTMLElement | null>(null);
  const [targetTimedOut, setTargetTimedOut] = useState(false);
  const [targetWaitFallbackShown, setTargetWaitFallbackShown] = useState(false);
  const [stepWarning, setStepWarning] = useState<{ text: string; seq: number } | null>(null);
  const [spotlightRect, setSpotlightRect] = useState<SpotlightRect | null>(null);
  const dispatchingScrollRef = useRef(false);
  const filledDraftKeyRef = useRef<string | null>(null);
  const onCompleteRef = useRef(onComplete);
  onCompleteRef.current = onComplete;

  const steps = guide.steps;
  const activeStep = steps[Math.min(stepIndex, Math.max(0, steps.length - 1))];
  const isLast = stepIndex >= steps.length - 1;
  const targetSelector = activeStep?.target ?? null;

  // 切换新指引时重置到第一步，并清空必填校验提醒。
  useEffect(() => {
    setStepIndex(0);
    setStepWarning(null);
  }, [guide.id]);

  // 切换步骤时清空上一条必填提醒。
  useEffect(() => {
    setStepWarning(null);
  }, [stepIndex]);

  // 用户在当前步骤输入非空内容后自动收起警告。
  useEffect(() => {
    if (!stepWarning) return undefined;
    const onInput = (event: Event) => {
      const target = event.target;
      if (!(target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement)) return;
      if (targetSelector && !target.closest(targetSelector)) return;
      if (target.value.trim().length > 0) setStepWarning(null);
    };
    document.addEventListener('input', onInput, true);
    return () => document.removeEventListener('input', onInput, true);
  }, [stepWarning, targetSelector]);

  const validateRequiredInput = (): boolean => {
    const hint = activeStep?.requiredInput;
    if (!hint || !targetSelector) return true;
    const container = document.querySelector<HTMLElement>(targetSelector);
    if (!container) return true;
    const input = container.matches('input, textarea')
      ? (container as HTMLInputElement | HTMLTextAreaElement)
      : container.querySelector<HTMLInputElement | HTMLTextAreaElement>(
          'input:not([type="checkbox"]):not([type="radio"]):not([type="hidden"]), textarea',
        );
    if (!input || input.disabled) return true;
    if (input.value.trim().length > 0) {
      setStepWarning(null);
      return true;
    }
    input.focus();
    setStepWarning((prev) => ({ text: hint[language], seq: (prev?.seq ?? 0) + 1 }));
    return false;
  };

  // 单行必填输入框内按 Enter 时若为空也拦住提示（避免误提交表单或无输入跳过）。
  useEffect(() => {
    const hint = activeStep?.requiredInput;
    if (!hint || !targetSelector) return undefined;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Enter') return;
      if (event.isComposing || event.keyCode === 229) return;
      if (event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return;
      const origin = event.target;
      if (!(origin instanceof HTMLInputElement)) return;
      if (!origin.closest(targetSelector)) return;
      if (origin.value.trim().length > 0) return;
      event.preventDefault();
      event.stopPropagation();
      origin.focus();
      setStepWarning((prev) => ({ text: hint[language], seq: (prev?.seq ?? 0) + 1 }));
    };
    document.addEventListener('keydown', onKeyDown, true);
    return () => document.removeEventListener('keydown', onKeyDown, true);
  }, [activeStep?.id, activeStep?.requiredInput, language, targetSelector]);

  // 进入步骤时如声明了目标路径，自动导航过去；需要打开抽屉或预填示例草稿时，同样处理 /chat 回落。
  useEffect(() => {
    const opensDrawer = activeStep?.action === 'openQuickChatDrawer';
    const draftPrompt = activeStep?.draftPrompt;
    if (!draftPrompt) filledDraftKeyRef.current = null;
    if (opensDrawer || draftPrompt) {
      const currentBare = window.location.pathname.replace(/^\/app(?=\/|$)/, '') || '/';
      if (currentBare === '/chat') {
        navigate('/dashboard');
      }
      if (draftPrompt) {
        const draftKey = `${guide.id}:${activeStep?.id ?? ''}`;
        if (onFillQuickChatDraft && filledDraftKeyRef.current !== draftKey) {
          filledDraftKeyRef.current = draftKey;
          onFillQuickChatDraft(draftPrompt[language]);
        }
      } else {
        onOpenQuickChat?.();
      }
      if (!opensDrawer) return undefined;
      // 窄抽屉默认收起会话侧栏：等抽屉挂载后，仅当侧栏处于收起态时点一次切换按钮，避免反复点击抖动。
      let frame = 0;
      let attempts = 0;
      const ensureSidebarOpen = () => {
        const toggle = document.querySelector<HTMLButtonElement>(SIDEBAR_TOGGLE_SELECTOR);
        if (!toggle) {
          attempts += 1;
          if (attempts < SIDEBAR_TOGGLE_MAX_FRAMES) {
            frame = requestAnimationFrame(ensureSidebarOpen);
          }
          return;
        }
        if (toggle.getAttribute('aria-expanded') === 'false') {
          toggle.click();
        }
      };
      frame = requestAnimationFrame(ensureSidebarOpen);
      return () => cancelAnimationFrame(frame);
    }
    if (!activeStep?.path) return undefined;
    const resolved = resolveGuidePath(activeStep.path, projectId);
    if (!resolved) return undefined;
    const currentBare = window.location.pathname.replace(/^\/app(?=\/|$)/, '') || '/';
    if (currentBare !== resolved) {
      navigate(resolved);
    }
    return undefined;
  }, [
    guide.id,
    activeStep?.id,
    activeStep?.path,
    activeStep?.action,
    activeStep?.draftPrompt,
    language,
    projectId,
    onOpenQuickChat,
    onFillQuickChatDraft,
  ]);

  // 若当前步骤声明了 advanceOnAppear，检测到对应元素出现（包括进入时已存在）即自动推进到下一步。
  useEffect(() => {
    const selector = activeStep?.advanceOnAppear;
    if (!selector || isLast) return undefined;
    const check = () => {
      if (!document.querySelector(selector)) return false;
      setStepIndex((prev) => (prev === stepIndex ? Math.min(prev + 1, steps.length - 1) : prev));
      return true;
    };
    if (check()) return undefined;
    const observer = new MutationObserver(() => {
      if (check()) observer.disconnect();
    });
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [guide.id, activeStep?.id, activeStep?.advanceOnAppear, stepIndex, steps.length, isLast]);

  // 声明 advanceOnClick 的步骤：点击高亮目标内的按钮/链接后推进（不阻止原生交互），一次点击只推进一次。
  useEffect(() => {
    if (!activeStep?.advanceOnClick) return undefined;
    let advanced = false;
    let timer = 0;
    const handleDocumentClick = (event: MouseEvent) => {
      // 主按钮触发的程序化 click 由主按钮自己推进，这里只响应真实用户点击，避免跳两步。
      if (!event.isTrusted || advanced) return;
      const eventTarget = event.target;
      if (!(eventTarget instanceof Element) || !targetSelector) return;
      // 点击时动态查询目标：导航重渲染卸载目标节点时不要清理掉待推进的定时器。
      const targetNode = document.querySelector<HTMLElement>(targetSelector);
      if (!targetNode || !targetNode.contains(eventTarget)) return;
      // 账号设置弹窗左列的分区条目（antd Menu li[role="menuitem"]）也算可点交互：用户点它即推进。
      const interactiveSelector = 'button, a, [role="button"], [role="menuitem"], [data-nav-group]';
      const interactive = targetNode.matches(interactiveSelector)
        ? targetNode
        : eventTarget.closest(interactiveSelector);
      if (!interactive || !targetNode.contains(interactive)) return;
      advanced = true;
      // 延后一拍推进，让按钮的原生点击（打开弹窗 / 切换）先执行。
      timer = window.setTimeout(() => {
        if (isLast) {
          onCompleteRef.current(guide.id);
          return;
        }
        setStepIndex((prev) => Math.min(prev + 1, steps.length - 1));
      }, 0);
    };
    document.addEventListener('click', handleDocumentClick, true);
    return () => {
      document.removeEventListener('click', handleDocumentClick, true);
      if (timer) window.clearTimeout(timer);
    };
  }, [guide.id, activeStep?.id, activeStep?.advanceOnClick, targetSelector, isLast, steps.length]);

  // 追踪目标 DOM 元素：短暂等待仍不可见时先以居中卡片保留引导（避免整段消失），超时则标注兜底说明避免卡死。
  useEffect(() => {
    setTargetEl(null);
    setTargetTimedOut(false);
    setTargetWaitFallbackShown(false);
    if (!targetSelector) return undefined;

    const shouldAdvanceOnDisappear = Boolean(activeStep?.advanceOnDisappear);
    let seenTarget = false;
    let advancedOnDisappear = false;
    let advanceTimer = 0;
    let graceTimer = 0;
    const clearGraceTimer = () => {
      if (graceTimer) {
        window.clearTimeout(graceTimer);
        graceTimer = 0;
      }
    };
    const clearAdvanceTimer = () => {
      if (advanceTimer) {
        window.clearTimeout(advanceTimer);
        advanceTimer = 0;
      }
    };
    const findVisibleTarget = () => {
      const node = document.querySelector<HTMLElement>(targetSelector);
      if (node && node.isConnected) {
        clearGraceTimer();
        if (advanceTimer) {
          clearAdvanceTimer();
          advancedOnDisappear = false;
        }
        seenTarget = true;
        setTargetEl((prev) => (prev === node ? prev : node));
        return true;
      }
      setTargetEl((prev) => (prev === null ? prev : null));
      if (shouldAdvanceOnDisappear && seenTarget && !advancedOnDisappear) {
        advancedOnDisappear = true;
        // 延后一拍推进，避免 DOM 短暂重排时同步打断关闭 / 保存流程。
        advanceTimer = window.setTimeout(() => {
          if (isLast) {
            onCompleteRef.current(guide.id);
            return;
          }
          setStepIndex((prev) => Math.min(prev + 1, steps.length - 1));
        }, 0);
      }
      return false;
    };

    if (!findVisibleTarget()) {
      graceTimer = window.setTimeout(() => setTargetWaitFallbackShown(true), TARGET_WAIT_GRACE_MS);
    }
    const observer = new MutationObserver(findVisibleTarget);
    observer.observe(document.body, { childList: true, subtree: true });
    const timer = window.setTimeout(() => {
      if (!findVisibleTarget()) {
        setTargetTimedOut(true);
      }
    }, TARGET_FALLBACK_TIMEOUT_MS);

    return () => {
      observer.disconnect();
      window.clearTimeout(timer);
      clearGraceTimer();
      clearAdvanceTimer();
    };
  }, [guide.id, activeStep?.id, activeStep?.advanceOnDisappear, targetSelector, isLast, steps.length]);

  // 声明 triggerTargetOnComplete 的步骤：用户直接点击高亮目标也视为完成指引，不阻止其默认行为。
  useEffect(() => {
    if (!activeStep?.triggerTargetOnComplete || !targetEl) return undefined;
    const handleTargetClick = () => onComplete(guide.id);
    targetEl.addEventListener('click', handleTargetClick, true);
    return () => targetEl.removeEventListener('click', handleTargetClick, true);
  }, [activeStep?.id, activeStep?.triggerTargetOnComplete, guide.id, targetEl, onComplete]);

  // 原生 Top Layer（popover="auto"，如右上角账户菜单）层级恒高于普通 z-index 蒙版与高亮环：
  // 目标位于 popover 内时在宿主 popover 与目标自身挂标记，用裁剪阴影在菜单内部画出一致的暗色蒙版与蓝色聚焦框。
  useEffect(() => {
    const popoverHost = targetEl?.closest<HTMLElement>('[popover]');
    if (!targetEl || !popoverHost) return undefined;
    popoverHost.setAttribute('data-onboarding-popover-host', 'true');
    targetEl.setAttribute('data-onboarding-active', 'true');
    return () => {
      targetEl.removeAttribute('data-onboarding-active');
      popoverHost.removeAttribute('data-onboarding-popover-host');
    };
  }, [targetEl]);

  const waitForTarget = Boolean(targetSelector) && !targetEl && !targetTimedOut;
  const suspendForTargetWait = waitForTarget && !targetWaitFallbackShown;
  const showSpotlight = Boolean(targetEl) && !waitForTarget;
  // 弹窗内字段步骤使用较低层级（1040）：高于 Modal（1000）、低于 Select 下拉（1050），下拉可正常展开选择。
  const layerTarget = targetSelector
    ? targetEl ?? document.querySelector<HTMLElement>(targetSelector)
    : null;
  const targetInModal = Boolean(layerTarget?.closest('.ant-modal'));
  // popover 处于原生 Top Layer，z-index 1039 的独立高亮环永远压在它下面：
  // 环会只在弹层边缘外露出一截，弹层内部则由 [data-onboarding-active] 的内嵌描边承担高亮。
  const targetInPopover = Boolean(targetEl?.closest('[popover]'));

  useLayoutEffect(() => {
    if (!showSpotlight || !targetEl) {
      setSpotlightRect(null);
      return undefined;
    }
    let frame = 0;
    const measure = () => {
      frame = 0;
      if (!targetEl.isConnected) {
        setSpotlightRect(null);
        return;
      }
      const rect = targetEl.getBoundingClientRect();
      const next: SpotlightRect = {
        left: rect.left - SPOTLIGHT_RING_OUTSET,
        top: rect.top - SPOTLIGHT_RING_OUTSET,
        width: rect.width + SPOTLIGHT_RING_OUTSET * 2,
        height: rect.height + SPOTLIGHT_RING_OUTSET * 2,
      };
      setSpotlightRect((prev) =>
        prev &&
        prev.left === next.left &&
        prev.top === next.top &&
        prev.width === next.width &&
        prev.height === next.height
          ? prev
          : next,
      );
      if (!dispatchingScrollRef.current) {
        dispatchingScrollRef.current = true;
        try {
          window.dispatchEvent(new Event('scroll'));
        } finally {
          dispatchingScrollRef.current = false;
        }
      }
    };
    const scheduleMeasure = () => {
      if (dispatchingScrollRef.current || frame !== 0) return;
      frame = requestAnimationFrame(measure);
    };
    measure();
    window.addEventListener('resize', scheduleMeasure);
    document.addEventListener('scroll', scheduleMeasure, true);
    document.addEventListener('animationend', scheduleMeasure, true);
    document.addEventListener('transitionend', scheduleMeasure, true);
    return () => {
      if (frame !== 0) cancelAnimationFrame(frame);
      window.removeEventListener('resize', scheduleMeasure);
      document.removeEventListener('scroll', scheduleMeasure, true);
      document.removeEventListener('animationend', scheduleMeasure, true);
      document.removeEventListener('transitionend', scheduleMeasure, true);
    };
  }, [showSpotlight, targetEl]);

  const nextRecommendations = useMemo(() => {
    if (!isLast || !guide.nextGuides?.length) return [];
    return guide.nextGuides
      .filter((nextId) => availableIds.has(nextId))
      .map((nextId) => getOperationGuide(nextId))
      .filter((item): item is OperationGuideSpec => Boolean(item));
  }, [isLast, guide.nextGuides, availableIds]);

  const tourSteps = useMemo<NonNullable<TourProps['steps']>>(() => {
    return steps.map((step, idx) => {
      const isCurrent = idx === stepIndex;
      const isFinal = idx === steps.length - 1;
      const descriptionText = step.description[language];
      const prereq = idx === 0 && guide.prerequisite ? guide.prerequisite[language] : '';
      const completion = isFinal && guide.completionNote ? guide.completionNote[language] : '';
      const fallbackNote =
        isCurrent && step.target && targetTimedOut && !targetEl
          ? language === 'zh'
            ? '（当前页面未找到该操作入口，可能受权限或数据状态影响。）'
            : '(This control is not visible right now—it may depend on permissions or empty data.)'
          : '';
      return {
        title: step.title[language],
        description: (
          <div className="wh-onboarding-op-body">
            {prereq ? <p className="wh-onboarding-op-meta">{prereq}</p> : null}
            <p className="wh-onboarding-op-desc">{descriptionText}</p>
            {isCurrent && stepWarning ? (
              <div key={stepWarning.seq} className="wh-onboarding-step-warning" role="alert">
                {stepWarning.text}
              </div>
            ) : null}
            {fallbackNote ? <p className="wh-onboarding-op-meta">{fallbackNote}</p> : null}
            {completion ? <p className="wh-onboarding-op-meta">{completion}</p> : null}
            {isFinal && nextRecommendations.length > 0 ? (
              <div className="wh-onboarding-op-next">
                <span className="wh-onboarding-op-next-label">
                  {language === 'zh' ? '推荐下一步：' : 'Suggested next:'}
                </span>
                <div className="wh-onboarding-op-next-links">
                  {nextRecommendations.map((nextGuide) => (
                    <Button
                      key={nextGuide.id}
                      type="link"
                      className="wh-onboarding-op-next-btn"
                      onClick={() => onStartNext(nextGuide.id)}
                    >
                      {nextGuide.title[language]}
                    </Button>
                  ))}
                </div>
              </div>
            ) : null}
          </div>
        ),
        target: isCurrent ? (targetEl ?? null) : undefined,
        placement: step.placement,
      };
    });
  }, [
    steps,
    stepIndex,
    language,
    guide.prerequisite,
    guide.completionNote,
    targetTimedOut,
    targetEl,
    stepWarning,
    nextRecommendations,
    onStartNext,
  ]);

  if (!activeStep || suspendForTargetWait) return null;

  const primaryLabel = isLast && hasNextInFullFlow && !activeStep.triggerTargetOnComplete
    ? language === 'zh'
      ? '下一步'
      : 'Next'
    : activeStep.primaryLabel?.[language] ??
      (isLast ? (language === 'zh' ? '完成' : 'Done') : language === 'zh' ? '下一步' : 'Next');

  return (
    <>
      <Tour
        className="wh-onboarding-tour"
        classNames={{
          root: 'wh-onboarding-root',
          // popover 内目标由弹层自身的裁剪蒙版压暗，页面级遮罩不再按目标镂空，
          // 否则镂空会从 popover 边缘漏出一圈未遮罩的白边。
          mask: `wh-onboarding-mask${targetInPopover ? ' wh-onboarding-mask--popover' : ''}`,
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
        zIndex={targetInModal ? 1040 : undefined}
        open
        current={stepIndex}
        steps={tourSteps}
        onClose={() => onDismiss(guide.id)}
        actionsRender={() => (
          <>
            {!isLast ? (
              <Button
                variant="text"
                color="default"
                onClick={() => onDismiss(guide.id)}
              >
                {language === 'zh' ? '跳过' : 'Skip'}
              </Button>
            ) : null}
            {stepIndex > 0 ? (
              <Button onClick={() => setStepIndex((prev) => Math.max(prev - 1, 0))}>
                {language === 'zh' ? '上一步' : 'Previous'}
              </Button>
            ) : null}
            <Button
              type="primary"
              onClick={() => {
                if (!validateRequiredInput()) return;
                if (isLast) {
                  if (activeStep.triggerTargetOnComplete && targetEl) {
                    // 触发高亮目标的真实点击（如发送按钮），由目标点击监听完成指引。
                    targetEl.click();
                    return;
                  }
                  onComplete(guide.id);
                  return;
                }
                if (activeStep.advanceOnClick) {
                  // 只点高亮目标里的按钮（打开弹窗 / 执行动作）；侧栏链接由 path 导航，不重复点。
                  const targetNode = targetSelector
                    ? document.querySelector<HTMLElement>(targetSelector)
                    : targetEl;
                  const clickTarget = targetNode ? findAdvanceClickTarget(targetNode) : null;
                  clickTarget?.click();
                }
                setStepIndex((prev) => Math.min(prev + 1, steps.length - 1));
              }}
            >
              {primaryLabel}
            </Button>
          </>
        )}
      />
      {showSpotlight && !targetInPopover && spotlightRect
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
