/**
 * 添加图表组件弹框「数据来源 → 勾选指标 → 图表类型 / 样式」的纯函数（零依赖，不 import React / antd / 图表库，node --test 直接跑）：
 * - METRIC_FORMAT_TYPES：指标数据格式 → 可选的图表类型（docs/前端插件契约.md §9.3）。
 * - chartTypesForMetric：在 format 白名单内按已加载数据收窄——计数类 number（total 空）只保留数字卡。
 * - chartSourceOptions：数据来源清单——系统在最前，其后按目录顺序列出有指标的插件（双语名）；
 *   没有任何指标的来源不列。
 * - chartSourceMetrics：所选来源的全部指标，每条指标按它的 format 映射可用类型。
 * - metricDistributionRows：分布指标项 → G2 行（双语标签按界面取），悬浮 / 图例跟随项标签，不透出原始字段名。
 * - metricSharePercent：饼 / 环图标签里的占比（分布项是数量，按各项之和折算）。
 * - gaugeDatum：仪表盘的数据行（指针按 value / total 停在弧上，超过 total 时停在末端）。
 * 卡片落库口径不变：仍按 metric + type + variant 存（variant 取类型的基础示例）。
 */
import type { Language } from '../../../host/i18n';
import type {
  OverviewChartType,
  OverviewMetricFormat,
  OverviewMetricMeta,
  OverviewMetricsMeta,
} from '../shared/types';

/** 指标数据格式 → 可选的图表类型：number → 数字卡 / 仪表盘 / 进度条；series → 折线 / 面积 / 柱状 / 条形；
 * distribution → 饼 / 环 / 柱状 / 条形。scatter / radar 没有对应的指标格式，不出现在选择器里（存量样例图仍可渲染）。 */
export const METRIC_FORMAT_TYPES: Record<OverviewMetricFormat, readonly OverviewChartType[]> = {
  number: ['stat', 'gauge', 'progress'],
  series: ['line', 'area', 'column', 'bar'],
  distribution: ['pie', 'donut', 'column', 'bar'],
};

/** 一条指标当前可用的图表类型：format 白名单之内，先按目录声明（`declared`，前端插件契约 §9.1
 *  的逐指标适配图表）收窄，再按已加载的数据收窄——计数类 number（total 为空，定不了百分比，
 *  仪表盘 / 进度条与数字卡是同一个视觉）只保留数字卡；数据还没加载或加载失败（hasTotal 未知）时
 *  只做声明收窄，比率指标加载完成后再放开仪表盘 / 进度条。指标未选时为空。顺序跟 format 白名单。 */
export function chartTypesForMetric(
  format: OverviewMetricFormat | undefined,
  hasTotal: boolean | undefined,
  declared?: readonly OverviewChartType[],
): readonly OverviewChartType[] {
  if (!format) return [];
  const base =
    format === 'number' && hasTotal === false
      ? METRIC_FORMAT_TYPES[format].filter((type) => type === 'stat')
      : METRIC_FORMAT_TYPES[format];
  if (!declared || declared.length === 0) return base;
  const declaredSet = new Set(declared);
  return base.filter((type) => declaredSet.has(type));
}

/** 数据来源里「系统」的来源值；插件来源的值就是插件 id。 */
export const SYSTEM_SOURCE = 'system';

/** 显示文本：英文界面优先 `labelEn` / `nameEn`（系统与插件都给双语，缺省回退）。 */
export function displayText(language: Language, label: string, labelEn?: string): string {
  return language === 'en' && typeof labelEn === 'string' && labelEn.trim() ? labelEn.trim() : label;
}

/** 数据来源选项：系统在最前，其后按目录顺序列出有指标的插件；没有任何指标的来源不列（systemLabel 走双语词典）。 */
export function chartSourceOptions(
  meta: OverviewMetricsMeta,
  language: Language,
  systemLabel: string,
): { value: string; label: string }[] {
  const options: { value: string; label: string }[] = [];
  if (meta.system.length > 0) options.push({ value: SYSTEM_SOURCE, label: systemLabel });
  for (const group of meta.plugins) {
    if (group.metrics.length === 0) continue;
    options.push({ value: group.pluginId, label: displayText(language, group.name, group.nameEn) });
  }
  return options;
}

/** 指标清单：所选来源的全部指标（系统段或某个插件段；来源 / 目录缺失时为空）。 */
export function chartSourceMetrics(meta: OverviewMetricsMeta | null, source: string | null): OverviewMetricMeta[] {
  if (!meta || source === null) return [];
  if (source === SYSTEM_SOURCE) return meta.system;
  return meta.plugins.find((group) => group.pluginId === source)?.metrics ?? [];
}

/** 分布指标项 → G2 行：双语标签按界面取（`labelEn` 缺省回退中文）；值原样透传。 */
export function metricDistributionRows(
  language: Language,
  items: readonly { label: string; labelEn?: string; value: number }[],
): { label: string; value: number }[] {
  return items.map((item) => ({ label: displayText(language, item.label, item.labelEn), value: item.value }));
}

/** 饼 / 环图外侧标签里的占比（%）：分布指标的 `value` 是各项的**数量**，占比按各项之和折算、四舍五入到整数。
 *  合计为 0（还没有数据）时没有占比可言，给 0。样例数据的 value 本身就是百分比、合计恰为 100，折算结果不变。 */
export function metricSharePercent(value: number, total: number): number {
  return total > 0 ? Math.round((value / total) * 100) : 0;
}

/** 仪表盘的数据行：指针按 value / total 的比例停在弧上。比率指标的 value 是百分比、total 是 100；两个计数相除的
 *  覆盖率可以超过 100%（如自动化用例数多于功能用例），这时指针停在弧的末端——G2 的 target 一旦越过 total，
 *  弧带与指针都会画到弧外；真实百分比由调用方写进文字，不跟着钳位。没有 total 时指针停在满格。 */
export function gaugeDatum(value: number, total: number | null): { target: number; total: number; name: string } {
  const whole = total !== null && total > 0 ? total : value || 1;
  return { target: Math.min(value, whole), total: whole, name: 'metric' };
}
