import type { Language } from '../../../types';

/**
 * 执行详情切片文案。
 *
 * 旧 ui/i18n.js 里执行详情相关的键已随公共层迁入 src/i18n 的 Copy 接口（host.t 直接可用），
 * 这里只补本切片新增、公共层没有的键；zh / en 强类型成对，严禁改 src/i18n。已迁移键清单：
 * - 标题与头部：runDetailTitle
 * - KPI / 元信息：colStatus / colTotal / colPassRate / colDuration / durationUnitSec /
 *   runNodeLabel / runEnvLabel / runEngineLabel / runBrowserLabel / runHeadlessShort /
 *   runHeadedShort / enginePlaywright / engineWhartUi
 * - 任务日志分区小标题：sectionCommand / sectionSteps / sectionMeta / sectionFinalUrl /
 *   sectionElapsed / sectionGoal / sectionOutput / logNoOutput
 * - 徽标：runHealedBadge / runGoalBackfilledBadge
 * - 截图：runViewShot / shotTitle
 * - Trace：runDownloadTrace / runReplayTrace / runReplayTitle / runReplayCopy /
 *   runCloseReplay / runReplayUrlLabel / runReplayCopied / runReplayHint / runTraceHint /
 *   runTraceTooLarge
 * - AI 修复转交（t-1208）：runDiagnose / diagnoseTitle / diagnoseHandingOff /
 *   diagnoseHandedOff / diagnoseHandoffHint / diagnoseOpenSession / diagnoseHandoffBusy /
 *   diagnoseHandoffPrompt（键本体在 src/i18n）
 * - 操作与提示：runCancel / downloadHtml / exportDone / loading / close / back / retry
 */
export interface RunDetailSliceCopy {
  /** 详情加载失败（旧版失败时静默停在 loading；重构版给出可重试的错误态）。 */
  detailLoadFailed: string;
  /** 转交成功后的轻量 toast（t-1219：转交弹窗改为后台完成 + toast，不再弹模态框）。 */
  diagnoseHandoffToast: string;
  /** 导出 HTML 报告时，取不到 / 嵌不进 20 MiB 的那张截图用占位图顶上，这是占位图上的文案。 */
  reportShotUnavailable: string;
  /** 步骤可读描述模板（目标=元素名/定位器摘要；值是后端脱敏后的存量字段，前端原样展示）。
   *  插值为空时模板回落到无参形态（如只显示「点击」），保证步骤行不再空白。 */
  stepDescClick: (target: string) => string;
  stepDescDblclick: (target: string) => string;
  stepDescFill: (value: string, target: string) => string;
  stepDescType: (value: string, target: string) => string;
  stepDescClear: (target: string) => string;
  stepDescPress: (value: string) => string;
  stepDescSelect: (value: string, target: string) => string;
  stepDescCheck: (target: string) => string;
  stepDescUncheck: (target: string) => string;
  stepDescHover: (target: string) => string;
  stepDescScroll: () => string;
  /** 旧 CLI 步骤（无 action/name/target/message）的回落标签。 */
  stepDescUnlabelled: (no: number) => string;
  /** 截图图注（WHTEST-2238）：对得回步骤的截图写「步骤 N · 步骤描述」；步骤没有可读描述时只有「步骤 N」。 */
  stepShotCaption: (no: number, label: string) => string;
}

export const RUN_DETAIL_COPIES: Record<Language, RunDetailSliceCopy> = {
  zh: {
    detailLoadFailed: '执行详情加载失败',
    diagnoseHandoffToast: '已转交对话执行，进度与结果在对话里可见',
    reportShotUnavailable: '截图不可用',
    stepDescClick: (target) => (target ? `点击「${target}」` : '点击'),
    stepDescDblclick: (target) => (target ? `双击「${target}」` : '双击'),
    stepDescFill: (value, target) => {
      if (target && value) return `输入「${value}」到「${target}」`;
      if (target) return `输入到「${target}」`;
      return value ? `输入「${value}」` : '输入';
    },
    stepDescType: (value, target) => {
      if (target && value) return `键入「${value}」到「${target}」`;
      if (target) return `键入到「${target}」`;
      return value ? `键入「${value}」` : '键入';
    },
    stepDescClear: (target) => (target ? `清空「${target}」` : '清空输入'),
    stepDescPress: (value) => (value ? `按键「${value}」` : '按键'),
    stepDescSelect: (value, target) => {
      if (target && value) return `在「${target}」中选择「${value}」`;
      if (target) return `在「${target}」中选择`;
      return value ? `选择「${value}」` : '选择';
    },
    stepDescCheck: (target) => (target ? `勾选「${target}」` : '勾选'),
    stepDescUncheck: (target) => (target ? `取消勾选「${target}」` : '取消勾选'),
    stepDescHover: (target) => (target ? `悬停「${target}」` : '悬停'),
    stepDescScroll: () => '滚动页面',
    stepDescUnlabelled: (no) => `步骤 ${no}`,
    stepShotCaption: (no, label) => (label ? `步骤 ${no} · ${label}` : `步骤 ${no}`),
  },
  en: {
    detailLoadFailed: 'Failed to load run detail',
    diagnoseHandoffToast: 'Handed off to chat. Progress and results stay visible in the conversation.',
    reportShotUnavailable: 'Screenshot unavailable',
    stepDescClick: (target) => (target ? `Click "${target}"` : 'Click'),
    stepDescDblclick: (target) => (target ? `Double-click "${target}"` : 'Double-click'),
    stepDescFill: (value, target) => {
      if (target && value) return `Fill "${value}" into "${target}"`;
      if (target) return `Fill into "${target}"`;
      return value ? `Fill "${value}"` : 'Fill';
    },
    stepDescType: (value, target) => {
      if (target && value) return `Type "${value}" into "${target}"`;
      if (target) return `Type into "${target}"`;
      return value ? `Type "${value}"` : 'Type';
    },
    stepDescClear: (target) => (target ? `Clear "${target}"` : 'Clear input'),
    stepDescPress: (value) => (value ? `Press "${value}"` : 'Press key'),
    stepDescSelect: (value, target) => {
      if (target && value) return `Select "${value}" in "${target}"`;
      if (target) return `Select in "${target}"`;
      return value ? `Select "${value}"` : 'Select';
    },
    stepDescCheck: (target) => (target ? `Check "${target}"` : 'Check'),
    stepDescUncheck: (target) => (target ? `Uncheck "${target}"` : 'Uncheck'),
    stepDescHover: (target) => (target ? `Hover over "${target}"` : 'Hover'),
    stepDescScroll: () => 'Scroll the page',
    stepDescUnlabelled: (no) => `Step ${no}`,
    stepShotCaption: (no, label) => (label ? `Step ${no} · ${label}` : `Step ${no}`),
  },
};

export function runDetailSliceCopy(lang: Language): RunDetailSliceCopy {
  return RUN_DETAIL_COPIES[lang] || RUN_DETAIL_COPIES.zh;
}
