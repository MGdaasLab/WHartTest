import { Button } from 'antd';
import { AppDialog } from '../AppDialog';
import { AppCheckMark } from '../../components';
import { NavIcon } from '../NavIcon';
import type { Language } from '../i18n';
import type { OnboardingCopy } from './onboardingCopy';
import { normalizeOnboardingPrefs, type OnboardingPrefs } from './onboarding';
import {
  GUIDE_CATEGORY_LABELS,
  GUIDE_ICONS,
  orderedCategoriesForLayer,
  type OperationGuideId,
  type OperationGuideLayer,
  type OperationGuideSpec,
} from './operationGuides';

export interface OnboardingHubDialogProps {
  open: boolean;
  language: Language;
  layer: OperationGuideLayer;
  guides: readonly OperationGuideSpec[];
  prefs: OnboardingPrefs;
  copy: OnboardingCopy;
  onClose: () => void;
  onStartFull: () => void;
  onStartSingle: (id: OperationGuideId) => void;
  showFullAction: boolean;
  coreCount: number;
  coreCompleted: number;
}

function resolveStatus(prefs: OnboardingPrefs, id: string): 'todo' | 'completed' | 'skipped' {
  const state = normalizeOnboardingPrefs(prefs).steps[id];
  if (state === 'completed' || state === 'skipped') return state;
  return 'todo';
}

/**
 * 全站用户操作指引目录弹窗：
 * - 顶部提供完整主线进度与「开始 / 继续 / 重走完整指引」；
 * - 下方按 4 大任务域分组展示所有有权限的操作指引（项目层优先展示「项目与研发协作」）。
 */
export function OnboardingHubDialog({
  open,
  language,
  layer,
  guides,
  prefs,
  copy,
  onClose,
  onStartFull,
  onStartSingle,
  showFullAction,
  coreCount,
  coreCompleted,
}: OnboardingHubDialogProps) {
  const total = guides.length;
  const allCompleted = coreCount > 0 && coreCompleted >= coreCount;
  const fullActionLabel = allCompleted
    ? copy.hubRestartFull
    : coreCompleted > 0
      ? copy.hubContinueFull
      : copy.hubStartFull;
  const progressPercent = coreCount > 0 ? Math.round((coreCompleted / coreCount) * 100) : 0;

  const grouped = orderedCategoriesForLayer(layer)
    .map((category) => ({
      category,
      label: GUIDE_CATEGORY_LABELS[category][language],
      items: guides.filter((guide) => guide.category === category),
    }))
    .filter((group) => group.items.length > 0);

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      size="md"
      title={copy.hubTitle}
      footer={<Button onClick={onClose}>{copy.gotIt}</Button>}
    >
      <div className="wh-onboarding-hub">
        <p className="wh-onboarding-hub-desc">{copy.hubDescription}</p>
        {total > 0 ? (
          <>
            {showFullAction && coreCount > 0 ? (
              <div className="wh-onboarding-hub-hero">
                <div className="wh-onboarding-hub-progress">
                  <span className="wh-onboarding-hub-progress-text">
                    {copy.hubProgress(coreCompleted, coreCount)}
                  </span>
                  <div className="wh-onboarding-hub-progress-track" aria-hidden="true">
                    <div
                      className="wh-onboarding-hub-progress-bar"
                      style={{ width: `${progressPercent}%` }}
                    />
                  </div>
                </div>
                <Button type="primary" data-autofocus onClick={onStartFull}>
                  {fullActionLabel}
                </Button>
              </div>
            ) : null}
            <div className="wh-onboarding-hub-groups">
              {grouped.map((group) => (
                <div key={group.category} className="wh-onboarding-hub-group">
                  <div className="wh-onboarding-hub-section-label">{group.label}</div>
                  <div className="wh-onboarding-hub-list">
                    {group.items.map((guide) => {
                      const status = resolveStatus(prefs, guide.id);
                      const isCompleted = status === 'completed';
                      const statusText = isCompleted
                        ? copy.statusCompleted
                        : status === 'skipped'
                          ? copy.statusSkipped
                          : copy.statusTodo;
                      return (
                        <div
                          key={guide.id}
                          className="wh-onboarding-hub-item"
                          data-onboarding-guide-item={guide.id}
                        >
                          <span className="wh-onboarding-hub-item-icon">
                            <NavIcon id={GUIDE_ICONS[guide.id]} />
                          </span>
                          <div className="wh-onboarding-hub-item-body">
                            <div className="wh-onboarding-hub-item-head">
                              <span className="wh-onboarding-hub-item-title">
                                {guide.title[language]}
                              </span>
                              <span
                                className={
                                  isCompleted
                                    ? 'wh-onboarding-hub-status wh-onboarding-hub-status--completed'
                                    : 'wh-onboarding-hub-status'
                                }
                              >
                                {isCompleted ? (
                                  <AppCheckMark size={12} />
                                ) : null}
                                {statusText}
                              </span>
                            </div>
                            <p className="wh-onboarding-hub-item-summary">
                              {guide.summary[language]}
                            </p>
                          </div>
                          <Button size="small" onClick={() => onStartSingle(guide.id)}>
                            {isCompleted ? copy.actionReplay : copy.actionStart}
                          </Button>
                        </div>
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          </>
        ) : (
          <p className="wh-onboarding-hub-empty">{copy.hubEmpty}</p>
        )}
      </div>
    </AppDialog>
  );
}
