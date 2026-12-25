/**
 * 通知策略表的行模型与列形态：零运行时依赖（只用到类型），可单测。
 * 页面把两份数据合成一张表——平台内置的默认通知（只能开关）与管理员自定义的策略（可编辑、删除），用「类型」列区分。
 */
import type { NotificationPolicyItem, NotificationRule } from './Notifications.api';

export type PolicyRow =
  | { kind: 'builtin'; item: NotificationPolicyItem }
  | { kind: 'custom'; rule: NotificationRule };

/** 内置行在前（按目录顺序）、自定义行在后（按接口顺序）。 */
export function buildPolicyRows(
  items: readonly NotificationPolicyItem[],
  rules: readonly NotificationRule[],
): PolicyRow[] {
  return [
    ...items.map((item) => ({ kind: 'builtin' as const, item })),
    ...rules.map((rule) => ({ kind: 'custom' as const, rule })),
  ];
}

/** 内容区宽度（px）达到这个值才单独出「说明」列；更窄时说明并入「事件」格的第二行。 */
export const POLICY_NOTE_COLUMN_WIDTH = 1100;
/** 内容区宽度（px）低于这个值用紧凑列宽：窗口比 1024×900 更窄时内容区会掉到 800px 以下（WHTEST-1030）。 */
export const POLICY_COMPACT_WIDTH = 800;

export type PolicyLayout = 'compact' | 'medium' | 'wide';

/** 表格形态：宽（≥1100，出「说明」列）/ 中（800–1099）/ 窄（<800，紧凑列宽）。首帧没量到宽度按窄算。 */
export function policyLayout(width: number): PolicyLayout {
  if (width >= POLICY_NOTE_COLUMN_WIDTH) return 'wide';
  if (width >= POLICY_COMPACT_WIDTH) return 'medium';
  return 'compact';
}

export function showsNoteColumn(width: number): boolean {
  return policyLayout(width) === 'wide';
}

/** 插件事件的键是「<插件 id>/<事件键>」；静态事件的键是点分、不含斜杠。 */
export function isPluginEvent(key: string): boolean {
  return key.includes('/');
}
