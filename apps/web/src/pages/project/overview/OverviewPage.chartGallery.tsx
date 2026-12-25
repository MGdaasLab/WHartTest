/**
 * 概览图表卡：添加图表组件的弹框（一个弹窗里左侧实时预览、右侧配置：数据来源 → 勾选指标 → 图表类型 → 样式）
 * 与卡片里的图表正文。
 * 图表卡由基座统一绘制：绑定了指标的卡片按指标取真实数据（`GET …/overview/metrics/data`，
 * 页面级缓存后经 props 传入）；旧存档里不带指标的样例图照旧渲染前端固定样例（向后兼容）。
 * 卡片位置与尺寸由概览的自由网格管；颜色从 :root 语义 Token 取实际值（G2 解析不了 CSS 变量）。
 */
import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type ComponentType,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react';
import { Area, Bar, Column, Gauge, Line, Pie, Radar, Scatter, Tiny } from '@ant-design/charts';
import { Button, Checkbox, ColorPicker, Input, InputNumber, Segmented, Select, Slider, Switch, Tag } from 'antd';
import { Trash2 } from 'lucide-react';
import { EmptyData } from '../../../components/empty';
import { AppForm, AppFormItem } from '../../../components/form';
import { AnimatedNumber } from '../../../host/AnimatedNumber';
import { AppDialog } from '../../../host/AppDialog';
import { shellCopy } from '../../../host/i18n';
import { useTheme } from '../../../host/ThemeProvider';
import type {
  OverviewChartConfig,
  OverviewChartType,
  OverviewChartVariant,
  OverviewMetricData,
  OverviewMetricMeta,
  OverviewMetricsMeta,
} from '../shared/types';
import { overviewApi } from '../shared/overview.api';
import { overviewCopy } from './OverviewPage.copy';
import {
  chartSourceMetrics,
  chartSourceOptions,
  chartTypesForMetric,
  displayText,
  gaugeDatum,
  METRIC_FORMAT_TYPES,
  metricDistributionRows,
  metricSharePercent,
} from './OverviewPage.chartSources';
import { CANVAS_COLS, defaultChartCells, firstFreeSpot } from './OverviewPage.layout';
import { CardError, CardNote, CardSkeleton } from './OverviewPage.cards';

type ChartProps = Record<string, unknown>;

/** 组件目录：donut 复用 Pie，只换内半径；组件级的差异在 chartComponent 里按示例切换。 */
const CHART_COMPONENTS: Record<OverviewChartType, ComponentType<ChartProps>> = {
  stat: Line, // 不会走到：stat 不是 G2 图，ChartFigure 在这之前就分流到 StatFigure；表必须全键，放 Line 占位。
  line: Line,
  area: Area,
  column: Column,
  bar: Bar,
  pie: Pie,
  donut: Pie,
  scatter: Scatter,
  radar: Radar,
  gauge: Gauge,
  progress: Tiny.Progress,
};

interface ChartVariantPreset {
  variant: OverviewChartVariant;
  smooth?: boolean;
  stack?: boolean;
  legend?: boolean;
  lineWidth?: number;
  barWidth?: number;
  pointSize?: number;
  ringWidth?: number;
  gaugeWidth?: number;
  progressHeight?: number;
}

/** 每个图表类型给 4 个官方站风格的固定示例；stat 只有一个形态；选中后再调颜色和形状参数。 */
const CHART_VARIANTS: Record<OverviewChartType, readonly ChartVariantPreset[]> = {
  stat: [{ variant: 'stat-basic' }],
  line: [
    { variant: 'line-basic' },
    { variant: 'line-smooth', smooth: true, lineWidth: 3 },
    { variant: 'line-square', smooth: false, pointSize: 4 },
    { variant: 'line-filled', smooth: true, legend: true },
  ],
  area: [
    { variant: 'area-basic', legend: true },
    { variant: 'area-gradient', legend: false },
    { variant: 'area-percent', stack: true, legend: true },
    { variant: 'area-stack', stack: true, legend: true },
  ],
  column: [
    { variant: 'column-basic' },
    { variant: 'column-background' },
    { variant: 'column-value' },
    { variant: 'column-stack', stack: true, legend: true },
  ],
  bar: [
    { variant: 'bar-basic' },
    { variant: 'bar-background' },
    { variant: 'bar-shadow' },
    { variant: 'bar-spacing', legend: true },
  ],
  pie: [
    { variant: 'pie-basic' },
    { variant: 'pie-label' },
    { variant: 'pie-quarter' },
    { variant: 'pie-pattern' },
  ],
  donut: [
    { variant: 'donut-basic', ringWidth: 38 },
    { variant: 'donut-thick', ringWidth: 56 },
    { variant: 'donut-half', ringWidth: 32 },
    { variant: 'donut-label', ringWidth: 38 },
  ],
  scatter: [
    { variant: 'scatter-basic', pointSize: 5 },
    { variant: 'scatter-bubble', pointSize: 7 },
    { variant: 'scatter-soft', pointSize: 6 },
    { variant: 'scatter-grid', pointSize: 5 },
  ],
  radar: [
    { variant: 'radar-basic', legend: true },
    { variant: 'radar-points', legend: true, pointSize: 5 },
    { variant: 'radar-filled', legend: true, lineWidth: 2 },
    { variant: 'radar-smooth', smooth: true, legend: true },
  ],
  gauge: [
    { variant: 'gauge-basic', gaugeWidth: 24 },
    { variant: 'gauge-segment', gaugeWidth: 28 },
    { variant: 'gauge-gradient', gaugeWidth: 30 },
    { variant: 'gauge-thick', gaugeWidth: 40 },
  ],
  progress: [
    { variant: 'progress-bar', progressHeight: 55 },
    { variant: 'progress-ring', progressHeight: 38 },
    { variant: 'progress-area', progressHeight: 45 },
    { variant: 'progress-column', progressHeight: 55 },
  ],
};

function variantPreset(type: OverviewChartType, variant: OverviewChartVariant): ChartVariantPreset {
  return CHART_VARIANTS[type].find((preset) => preset.variant === variant) ?? CHART_VARIANTS[type][0];
}

/** 颜色框数量跟着图例分类走：数字 / 仪表 / 进度图一项，饼 / 环图四项，序列图两项。 */
function chartColorCount(config: Pick<OverviewChartConfig, 'type'>): number {
  if (config.type === 'stat' || config.type === 'gauge' || config.type === 'progress') return 1;
  if (config.type === 'pie' || config.type === 'donut') return 4;
  return 2;
}

function chartPalette(primaryToken: string): string[] {
  const primary = primaryToken || cssToken('--accent') || cssToken('--primary-6');
  return [
    cssToken('--chart-1') || primary,
    cssToken('--chart-2') || cssToken('--accent-hover') || primary,
    cssToken('--chart-3') || cssToken('--warning') || primary,
    cssToken('--chart-4') || cssToken('--success') || primary,
  ];
}

function normalizeColors(
  colors: readonly unknown[],
  count: number,
  palette: readonly string[],
): string[] {
  const saved = colors.filter((color): color is string => typeof color === 'string' && color.length > 0);
  return Array.from({ length: count }, (_, index) => saved[index] || palette[index % palette.length]);
}

function chartColorLabels(config: Pick<OverviewChartConfig, 'type' | 'variant'>, language: 'zh' | 'en'): string[] {
  const copy = overviewCopy(language).chartGallery;
  if (config.type === 'stat' || config.type === 'gauge' || config.type === 'progress') return [copy.color];
  if (config.type === 'pie' || config.type === 'donut') return copy.pieLabels;
  return copy.sampleSeries;
}

function chartSizePercent(value: number | undefined): number {
  return Math.min(100, Math.max(40, value ?? 100));
}

/** G2 画布不能解析 CSS 变量；从 :root 读语义 Token 的实际值，避免在这里写字面色。 */
function cssToken(name: string): string {
  if (typeof window === 'undefined' || typeof getComputedStyle !== 'function') return '';
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

/** 指标图也只用固定假数据（旧样例图与样式预览的兜底）；接了指标的卡片用真实数据。 */
const SAMPLE_GAUGE_DATA = { target: 72, total: 100, name: 'sample' };
const SAMPLE_PROGRESS_PERCENT = 0.68;
const SAMPLE_STAT_VALUE = 72;
const SAMPLE_STAT_TOTAL: number | null = 100;
const SAMPLE_MINI_VALUES = [34, 58, 42, 76, 52, 88] as const;

/** 其余序列图共用一组假数据；折线与柱状图各给一组更有形态感的样例。 */
const SAMPLE_SERIES_VALUES = [
  [46, 32], [58, 38], [52, 44], [68, 50],
  [62, 56], [78, 62], [72, 68], [88, 74],
] as const;
const SAMPLE_LINE_VALUES = [
  [68, 58], [76, 66], [70, 61], [84, 73],
  [79, 70], [92, 82], [88, 78], [98, 87],
] as const;
const SAMPLE_COLUMN_VALUES = [
  [34, 22], [52, 36], [42, 30], [66, 48],
  [58, 44], [78, 62], [72, 55], [90, 72],
] as const;

function sampleSeriesData(
  language: 'zh' | 'en',
  values: readonly (readonly [number, number])[] = SAMPLE_SERIES_VALUES,
  latestOnly = false,
) {
  const copy = overviewCopy(language).chartGallery;
  return values.flatMap(([value, previous], index) => [
    { label: copy.sampleLabels[index], value, series: copy.sampleSeries[0] },
    ...(latestOnly ? [] : [{ label: copy.sampleLabels[index], value: previous, series: copy.sampleSeries[1] }]),
  ]);
}

function sampleLineData(language: 'zh' | 'en') {
  return sampleSeriesData(language, SAMPLE_LINE_VALUES);
}

function sampleColumnData(language: 'zh' | 'en') {
  return sampleSeriesData(language, SAMPLE_COLUMN_VALUES);
}

function samplePieData(language: 'zh' | 'en') {
  const copy = overviewCopy(language).chartGallery;
  return copy.pieLabels.map((label, index) => ({ label, value: [38, 27, 20, 15][index] }));
}

function sampleScatterData(language: 'zh' | 'en') {
  const series = overviewCopy(language).chartGallery.sampleSeries;
  const points = [
    [12, 52, 24, 0], [18, 62, 36, 0], [24, 48, 30, 0],
    [31, 72, 48, 0], [38, 64, 40, 0], [45, 78, 58, 1],
    [52, 70, 46, 1], [59, 84, 64, 1], [66, 76, 52, 1],
    [73, 90, 72, 1], [81, 82, 58, 1], [88, 92, 66, 1],
  ];
  return points.map(([x, y, size, seriesIndex]) => ({ x, y, size, series: series[seriesIndex] }));
}

/** 序列指标的点 → G2 行：双语标签按界面取；有点带 `series` 就全部归一（缺的落兜底序列名），否则单序列不带 series 键。 */
function metricSeriesRows(
  language: 'zh' | 'en',
  points: readonly { label: string; labelEn?: string; value: number; series?: string; seriesEn?: string }[],
): { rows: Record<string, unknown>[]; seriesNames: string[] } {
  const hasSeries = points.some((point) => typeof point.series === 'string' && point.series.trim());
  const fallback = overviewCopy(language).chartGallery.seriesDefault;
  const names: string[] = [];
  const rows = points.map((point) => {
    const label = displayText(language, point.label, point.labelEn);
    if (!hasSeries) return { label, value: point.value };
    const name = displayText(language, point.series ?? '', point.seriesEn) || fallback;
    if (!names.includes(name)) names.push(name);
    return { label, value: point.value, series: name };
  });
  return { rows, seriesNames: names };
}

function chartComponent(config: OverviewChartConfig): ComponentType<ChartProps> {
  const { type, variant } = config;
  if (type === 'progress') {
    if (variant === 'progress-ring') return Tiny.Ring;
    if (variant === 'progress-area') return Tiny.Area;
    if (variant === 'progress-column') return Tiny.Column;
  }
  if (type === 'line' && variant === 'line-filled') return Area;
  return CHART_COMPONENTS[type];
}

/** 现代化示例统一使用低噪声坐标轴：只保留淡网格与弱化标签。 */
function modernAxes(gridColor: string, textColor: string, scatterGrid = false): Record<string, unknown> {
  const label = { labelFill: textColor, labelFillOpacity: 0.62, labelFontSize: 10, labelFontWeight: 500 };
  return {
    x: { title: false, tick: false, line: false, grid: scatterGrid, ...label, gridLineWidth: 0 },
    y: { title: false, tick: false, line: false, grid: true, gridLineWidth: 0.6, gridStroke: gridColor, gridStrokeOpacity: 0.7, gridLineDash: [3, 5], ...label },
  };
}

function vizGradient(from: string, to: string): string {
  return `l(270) 0:${from}d9 1:${to}12`;
}

function chartOptions(
  config: OverviewChartConfig,
  language: 'zh' | 'en',
  compact: boolean,
  primaryToken: string,
  metric: OverviewMetricData | null | undefined,
): ChartProps {
  const variant = config.variant ?? `${config.type}-basic` as OverviewChartVariant;
  const palette = normalizeColors(
    config.colors ?? (config.color ? [config.color] : []),
    chartColorCount(config),
    chartPalette(primaryToken),
  );
  const primary = palette[0] || primaryToken || cssToken('--accent') || cssToken('--primary-6');
  const nextColor = palette[1] || cssToken('--accent-hover') || primary;
  const softColor = cssToken('--chart-3') || cssToken('--warning') || nextColor;
  const deepColor = cssToken('--chart-4') || cssToken('--success') || softColor;
  const trackColor = cssToken('--viz-grid') || cssToken('--border-soft') || cssToken('--border-strong') || nextColor;
  const textColor = cssToken('--viz-axis') || cssToken('--text-4') || cssToken('--text-secondary') || primary;
  const surfaceColor = cssToken('--surface') || '#fff';
  const isGauge = config.type === 'gauge';
  const isProgress = config.type === 'progress';
  const isPie = config.type === 'pie' || config.type === 'donut';
  const isScatter = config.type === 'scatter';
  const numberData = metric && metric.format === 'number' ? metric : null;
  const seriesMetric = metric && metric.format === 'series' ? metric : null;
  const distMetric = metric && metric.format === 'distribution' ? metric : null;

  if (isGauge) {
    // 真实数据带 total（ChartFigure 已把 total 缺失的情况回落到数字卡）；样例兜底照旧。
    const gaugeRows = numberData ? gaugeDatum(numberData.value, numberData.total) : SAMPLE_GAUGE_DATA;
    // 文字写真实的百分比：value 超过 total 时指针停在弧的末端，数字不跟着钳位。
    const gaugePercent = Math.round(numberData ? numberData.value : SAMPLE_GAUGE_DATA.target);
    // 弧带厚度按半径百分比配置：24% 对应 G2 radial 坐标的 innerRadius 0.76。
    const gaugeWidth = Math.min(40, Math.max(10, config.gaugeWidth ?? 24));
    const colorRange = variant === 'gauge-segment'
      ? [primary, nextColor, softColor, deepColor]
      : [primary, trackColor];
    const arcFill = variant === 'gauge-gradient'
      ? `l(90) 0:${softColor} 0.58:${primary} 1:${deepColor}`
      : undefined;
    return {
      autoFit: true,
      data: variant === 'gauge-segment'
        ? { ...gaugeRows, thresholds: [45, 75, 100] }
        : gaugeRows,
      animation: false,
      scale: { color: { range: colorRange } },
      coordinate: {
        type: 'radial',
        innerRadius: 1 - gaugeWidth / 100,
        outerRadius: 0.98,
        startAngle: (-11 / 10) * Math.PI,
        endAngle: (1 / 10) * Math.PI,
      },
      style: {
        arcShape: 'round',
        ...(arcFill ? { arcFill } : {}),
        pointerStroke: primary,
        pointerLineWidth: compact ? 3 : 4,
        pointerLineCap: 'round',
        pinR: compact ? 4 : 6,
        pinFill: surfaceColor,
        pinStroke: trackColor,
        textContent: () => `${gaugePercent}%`,
        textFill: textColor,
        textFillOpacity: 0.9,
        textFontSize: compact ? 17 : 24,
        textFontWeight: 700,
        textY: '68%',
      },
    };
  }

  if (isProgress) {
    const percent =
      numberData && numberData.total !== null && numberData.total > 0
        ? Math.min(1, Math.max(0, numberData.value / numberData.total))
        : SAMPLE_PROGRESS_PERCENT;
    if (variant === 'progress-area' || variant === 'progress-column') {
      // Tiny 迷你图只吃数值数组：绑了序列指标就取值列，否则用样例。
      const miniValues = seriesMetric ? seriesMetric.points.map((point) => point.value) : null;
      return {
        autoFit: true,
        padding: 0,
        data: miniValues && miniValues.length > 0 ? miniValues : [...SAMPLE_MINI_VALUES],
        animation: false,
        color: primary,
        smooth: variant === 'progress-area',
        style: {
          ...(variant === 'progress-area'
            ? { lineWidth: 2, fill: vizGradient(primary, nextColor) }
            : { radiusTopLeft: 3, radiusTopRight: 3, fillOpacity: 0.94, columnWidthRatio: Math.min(90, Math.max(20, config.progressHeight ?? 55)) / 100 }),
        },
      };
    }
    if (variant === 'progress-ring') {
      return {
        autoFit: true,
        padding: 0,
        percent,
        color: [primary, trackColor],
        animation: false,
        style: {
          lineWidth: Math.min(40, Math.max(8, config.progressHeight ?? 38)),
          lineCap: 'round',
        },
      };
    }
    return {
      autoFit: true,
      padding: 0,
      percent,
      color: [primary, trackColor],
      animation: false,
      style: { columnWidthRatio: Math.min(90, Math.max(20, config.progressHeight ?? 55)) / 100, radius: 3 },
    };
  }

  const latestOnly = config.type === 'area' && variant === 'area-gradient';
  // 分布指标的行：双语标签按界面取；饼 / 环与绑定分布指标的柱 / 条共用同一映射（柱 / 条不再回落样例数据）。
  const distRows = distMetric ? metricDistributionRows(language, distMetric.items) : null;
  // 饼 / 环图标签写占比：分布项的 value 是数量，占比按各项之和折算（样例数据本身就是百分比、合计 100）。
  const shareTotal = distRows
    ? distRows.reduce((sum, row) => sum + Number(row.value), 0)
    : 100;
  const rows: Record<string, unknown>[] = isPie
    ? (distRows ?? samplePieData(language))
    : isScatter
      ? sampleScatterData(language)
      : (seriesMetric ? metricSeriesRows(language, seriesMetric.points).rows : distRows)
        ?? (config.type === 'line' ? sampleLineData(language) : config.type === 'column' ? sampleColumnData(language) : sampleSeriesData(language, SAMPLE_SERIES_VALUES, latestOnly));
  const seriesNames = rows.flatMap((row) => (typeof row.series === 'string' && row.series ? [row.series] : []));
  const valueColor = config.type === 'column' && variant === 'column-value';
  const colorField = isPie ? 'label' : valueColor ? 'value' : seriesNames.length > 0 ? 'series' : undefined;
  // 颜色按类目数量取：饼 / 环按项数循环调色板；序列图按序列数（单序列落主色）；样例维持原来的两色 / 四色。
  const range = isPie
    ? rows.map((_, index) => palette[index % palette.length])
    : seriesNames.length > 1
      ? seriesNames.map((_, index) => palette[index % palette.length])
      : [primary, nextColor];
  const scale: Record<string, unknown> = { color: { range } };
  if (config.type === 'column' || config.type === 'bar') {
    scale.x = {
      padding: variant === 'bar-spacing' ? 0.62 : config.stack ? 0.52 : 0.44,
    };
  }
  if (isScatter && variant === 'scatter-bubble') scale.size = { range: [4, 18] };

  const options: ChartProps = {
    autoFit: true,
    padding: compact ? 8 : 'auto',
    margin: compact ? 0 : 12,
    data: rows,
    colorField,
    scale,
    // 预览与卡片都跟着网格尺寸走；关闭入场动画可避免缩放 / 弹窗切换时的抖动。
    animation: false,
    axis: compact ? false : modernAxes(trackColor, textColor, isScatter && variant === 'scatter-grid'),
    // G2 v5 的图例按 channel 配置：扁平 legend 不会生效，默认图例会侵入预览边界。
    legend: compact || !config.legend
      ? false
      : {
          color: {
            position: 'top',
            itemLabelFontSize: 11,
            itemLabelFill: textColor,
            itemLabelFillOpacity: 0.72,
            itemMarkerSize: 8,
            itemSpacing: [10, 10, 4],
            rowPadding: 0,
            colPadding: 12,
          },
        },
  };

  if (config.type === 'column' && variant === 'column-background') {
    options.columnBackground = {
      style: { fill: trackColor, fillOpacity: 0.18, radius: compact ? 4 : 7 },
    };
  }
  if (config.type === 'bar' && variant === 'bar-background') {
    options.barBackground = {
      style: { fill: trackColor, fillOpacity: 0.18, radius: compact ? 4 : 7 },
    };
  }
  // 分布类（饼 / 环，以及绑定分布指标的柱 / 条）的悬浮跟随项标签：G2 默认 tooltip item 用 y 通道的
  // 字段名「value」，而饼 / 环没有 x 标题，气泡只剩「value 39」；item 名称取行标签（已按界面语言取 labelEn）。
  if (isPie || distMetric) {
    options.tooltip = {
      items: [(datum: { label?: unknown; value?: unknown }) => ({ name: String(datum.label ?? ''), value: datum.value })],
    };
  }
  if (isPie) {
    // 外部标签不计入 G2 的 auto padding：顶部图例会压住第一条外部标签（版本状态分布最明显）。
    // 图例开启时单独补顶部 padding；关闭图例仍走 auto。compact 预览没有图例和外部标签。
    if (!compact && config.legend) options.paddingTop = 32;
    options.angleField = 'value';
    options.radius = 0.82; // 给外部标签留出上下空间，避免 100% 单项时贴边被裁。
    options.style = {
      radius: compact ? 3 : 6,
      fillOpacity: 0.94,
      lineWidth: 2,
      stroke: surfaceColor,
    };
    if (config.type === 'donut') {
      // 环宽按半径百分比配置：38% 对应 G2 的 innerRadius 0.62。
      options.innerRadius = 1 - Math.min(70, Math.max(15, config.ringWidth ?? 38)) / 100;
    }
    if (variant === 'pie-quarter' || variant === 'donut-half') {
      options.coordinate = { startAngle: -Math.PI, endAngle: 0 };
    }
    // 分布指标常有 0 值项：它们没有弧面，外侧标签会全部挤在同一条起始半径上并叠成一团。
    // 保留 0 值行是为了图例完整，但隐藏这些外侧标签与引导线；非 0 项照常显示。
    options.label = compact
      ? false
      : {
          text: (datum: { label?: string; value?: number }) => {
            if (!(Number(datum.value ?? 0) > 0)) return '';
            return `${datum.label ?? ''} ${metricSharePercent(Number(datum.value ?? 0), shareTotal)}%`;
          },
          position: 'outside',
          connector: (datum: { value?: number }) => Number(datum.value ?? 0) > 0,
          style: {
            fontSize: 11,
            fontWeight: 600,
            fill: textColor,
            fillOpacity: 0.74,
            lineHeight: 1,
            visibility: (datum: { value?: number }) => (Number(datum.value ?? 0) > 0 ? 'visible' : 'hidden'),
          },
        };
    return options;
  }

  options.xField = isScatter ? 'x' : 'label';
  options.yField = isScatter ? 'y' : 'value';
  const isFilledLine = config.type === 'line' && variant === 'line-filled';
  const isArea = config.type === 'area' || isFilledLine;
  const smooth = config.type !== 'line' || variant !== 'line-square' ? true : Boolean(config.smooth);
  if (smooth && (config.type === 'line' || isArea || config.type === 'radar')) options.shape = 'smooth';
  if ((config.type === 'area' && (config.stack || variant === 'area-stack' || variant === 'area-percent')) ||
    (config.type === 'column' && config.stack) ||
    (config.type === 'bar' && config.stack)) options.stack = true;
  if (config.type === 'area' && variant === 'area-percent') options.normalize = true;

  if (isScatter) {
    const radius = Math.min(10, Math.max(3, config.pointSize ?? 5));
    options.style = {
      r: radius,
      fillOpacity: variant === 'scatter-soft' ? 0.5 : 0.82,
      lineWidth: 1.4,
      stroke: surfaceColor,
    };
    if (variant === 'scatter-bubble') {
      options.sizeField = 'size';
      options.shape = 'point';
    }
    if (variant === 'scatter-grid') {
      options.point = { shape: 'hollow', style: { lineWidth: 1.2, stroke: primary } };
    }
  } else if (config.type === 'line' || isArea || config.type === 'radar') {
    const lineWidth = Math.min(8, Math.max(1.6, config.lineWidth ?? 2.4));
    const fillOpacity = variant === 'area-gradient' ? 0.9 : variant === 'area-basic' || isFilledLine ? 0.22 : 0.15;
    options.style = isArea
      ? {
          lineWidth,
          fillOpacity,
          lineCap: 'round',
          lineJoin: 'round',
          ...(variant === 'area-gradient'
            ? { fill: vizGradient(primary, nextColor) }
            : variant === 'area-percent' || config.stack
              ? { fillOpacity: 0.2 }
              : {}),
        }
      : { lineWidth, lineCap: 'round', lineJoin: 'round' };
    if (config.type === 'radar' && (variant === 'radar-filled' || isFilledLine)) {
      (options.style as Record<string, unknown>).fillOpacity = 0.18;
    }
    if (config.type === 'radar' && variant === 'radar-points') {
      options.point = {
        shape: 'circle',
        style: { r: Math.min(8, Math.max(3, config.pointSize ?? 4)), lineWidth: 2, fillOpacity: 1 },
      };
    }
    if (config.type === 'line') {
      if (variant === 'line-square') {
        options.point = {
          shape: 'square',
          style: { r: Math.min(10, Math.max(3, config.pointSize ?? 4)), fillOpacity: 0.95, lineWidth: 2 },
        };
      } else if (variant !== 'line-smooth') {
        options.point = { shape: 'circle', style: { r: compact ? 2 : 3, fillOpacity: 1, lineWidth: 2 } };
      }
    }
  } else {
    const widthRatio = Math.min(90, Math.max(20, config.barWidth ?? 58)) / 100;
    const radius = compact ? 4 : 7;
    options.columnWidthRatio = config.type === 'bar' ? undefined : widthRatio;
    options.barWidthRatio = config.type === 'bar' ? widthRatio : undefined;
    options.style = {
      fillOpacity: 0.94,
      inset: compact ? 1 : 2,
      ...(config.type === 'bar'
        ? { radius }
        : { radiusTopLeft: radius, radiusTopRight: radius }),
    };
    if (config.type === 'column' && variant === 'column-stack') {
      (options.style as Record<string, unknown>).radiusTopLeft = 0;
      (options.style as Record<string, unknown>).radiusTopRight = 0;
    }
    if (config.type === 'bar' && variant === 'bar-shadow') {
      options.style = {
        ...(options.style as Record<string, unknown>),
        shadowColor: cssToken('--text-1') || primary,
        shadowBlur: compact ? 7 : 12,
        shadowOffsetY: compact ? 2 : 4,
        shadowOpacity: 0.16,
      };
    }
  }
  return options;
}

/** 数字指标卡（stat）：大数字 + 可选的「／ 总数」；仪表盘 / 进度条在没有 total 时也回落到它。 */
function StatFigure({
  config,
  metric,
  compact = false,
}: {
  config: OverviewChartConfig;
  metric: OverviewMetricData | null | undefined;
  compact?: boolean;
}) {
  const { token } = useTheme();
  const number = metric?.format === 'number' ? metric : null;
  const value = number ? number.value : SAMPLE_STAT_VALUE;
  const total = number ? number.total : SAMPLE_STAT_TOTAL;
  const palette = normalizeColors(
    config.colors ?? (config.color ? [config.color] : []),
    1,
    chartPalette(token('--primary-6')),
  );
  return (
    <div className={`ov-chart-stat${compact ? ' ov-chart-stat--compact' : ''}`}>
      <span className="ov-stat">
        <span className="ov-stat-value" style={palette[0] ? { color: palette[0] } : undefined}>
          <AnimatedNumber value={value} />
        </span>
        {total !== null ? <span className="ov-stat-label">／ {total}</span> : null}
      </span>
    </div>
  );
}

function ChartFigure({
  config,
  metric = null,
  compact = false,
}: {
  config: OverviewChartConfig;
  /** 绑定指标的当前值（页面 / 弹框取数后传入）；undefined = 旧样例图，渲染固定样例。 */
  metric?: OverviewMetricData | null;
  compact?: boolean;
}) {
  const { language, token } = useTheme();
  const primaryToken = token('--primary-6');
  const options = useMemo(
    () => chartOptions(config, language, compact, primaryToken, metric),
    [compact, config, language, primaryToken, metric],
  );
  // 数字指标没有 total（定不了百分比）：仪表盘 / 进度条回落数字卡视觉（卡片与预览一致）。
  const numberNoTotal =
    (config.type === 'gauge' || config.type === 'progress') && metric?.format === 'number' && metric.total === null;
  if (config.type === 'stat' || numberNoTotal) {
    return <StatFigure config={config} metric={metric} compact={compact} />;
  }
  const Chart = chartComponent(config);
  return <Chart {...options} />;
}

/** 图表卡的数据状态（页面级按「指标 × 版本」缓存后传入；undefined = 还在加载）。 */
export interface ChartCardState {
  data?: OverviewMetricData;
  failure?: unknown;
}

/** 添加弹框里预览区的取数状态（按「指标 × 版本范围」缓存）。 */
type PreviewState =
  | { key: string; status: 'loading' }
  | { key: string; status: 'ready'; data: OverviewMetricData }
  | { key: string; status: 'error'; failure: unknown };

/** 取数失败里的错误码（404 metric_not_found 在预览区按空态说，不报错）。 */
function failureCodeOf(failure: unknown): string {
  return failure instanceof Error && 'code' in failure
    ? String((failure as { code?: unknown }).code ?? '')
    : '';
}

/** 栅格卡片里的图表正文；外层卡片负责标题、拖动 / 缩放手柄与格子尺寸。 */
export function OverviewChartCard({
  config,
  state,
  onRetry,
}: {
  config: OverviewChartConfig;
  /** 绑定指标的取数状态；不带指标（旧样例图）忽略。 */
  state?: ChartCardState | null;
  onRetry?: () => void;
}) {
  const { language } = useTheme();
  const copy = overviewCopy(language).chartGallery;
  const loading = Boolean(config.metric) && (!state || (state.data === undefined && state.failure === undefined));
  if (loading) return <CardSkeleton label={overviewCopy(language).loading} />;
  if (config.metric && state?.failure !== undefined) {
    // 404 metric_not_found：指标已不存在（插件停用 / 声明移除）——按空态说，不报错。
    const code = state.failure instanceof Error && 'code' in state.failure
      ? String((state.failure as { code?: unknown }).code ?? '')
      : '';
    if (code === 'metric_not_found') return <CardNote title={copy.metricUnavailable} />;
    return (
      <CardError text={copy.metricDataFailed} failure={state.failure} onRetry={onRetry ?? (() => {})} language={language} />
    );
  }
  const data = state?.data ?? null;
  if (
    data &&
    ((data.format === 'series' && data.points.length === 0) || (data.format === 'distribution' && data.items.length === 0))
  ) {
    return <CardNote title={copy.noData} />;
  }
  return (
    <div className="ov-chart-body">
      <div
        className="ov-chart-size"
        style={{
          width: `${chartSizePercent(config.chartWidth)}%`,
          height: `${chartSizePercent(config.chartHeight)}%`,
        }}
      >
        <ChartFigure config={config} metric={config.metric ? data : undefined} />
      </div>
    </div>
  );
}

export interface ChartGalleryPanelProps {
  open: boolean;
  disabled?: boolean;
  /** 指标目录由页面统一取一次后传入（标题与弹框共用同一份；失败经 `onMetricsRetry` 重试）。 */
  metricsMeta: OverviewMetricsMeta | null;
  metricsFailure: unknown;
  onMetricsRetry: () => void;
  /** 预览取数要项目上下文；null 时弹框不取数（不应出现：本面板只在项目层挂载）。 */
  projectId: string | null;
  /** 顶栏版本范围的生效版本：指标预览按它取数（系统指标忽略）。 */
  versionId: string | null;
  /** 画布预览上下文（null = 页面没量到格子，窄屏）：`cell` 是页面实测的格子边长（正方形格），
   *  `cards` 是画布上现有卡的占位（格坐标）——预览按所选图表类型的默认尺寸动态算落位并复现。 */
  canvas: {
    cell: number;
    cards: readonly { x: number; y: number; w: number; h: number }[];
  } | null;
  onClose: () => void;
  onConfirm: (config: OverviewChartConfig) => void;
}

export function ChartGalleryPanel({
  open,
  disabled = false,
  metricsMeta,
  metricsFailure,
  onMetricsRetry,
  projectId,
  versionId,
  canvas,
  onClose,
  onConfirm,
}: ChartGalleryPanelProps) {
  const { language, token } = useTheme();
  const copy = overviewCopy(language).chartGallery;
  const defaultPalette = useMemo(
    () => chartPalette(token('--primary-6')),
    [token],
  );
  const meta = metricsMeta;
  const metaFailure = metricsFailure;

  const previewSurfaceRef = useRef<HTMLDivElement | null>(null);
  const replicaBodyRef = useRef<HTMLDivElement | null>(null);
  /** 复刻预览的底座格子线：竖线 / 横线两层（与自定义态画布同一套虚线 + 向下方渐隐的口径）。
   *  放在世界坐标层里绘制，与现有卡 / 新卡共享同一份 `pitch` 与缩放原点，杜绝像素错位。 */
  const canvasLayerStyle = useCallback(
    (axis: 'v' | 'h', pitch: number, gap: number): CSSProperties => {
      const dash =
        axis === 'v'
          ? 'repeating-linear-gradient(to bottom, #000 0 5px, transparent 5px 11px)'
          : 'repeating-linear-gradient(to right, #000 0 5px, transparent 5px 11px)';
      const fade = 'linear-gradient(to bottom, #000 60%, transparent 100%)';
      const line =
        axis === 'v'
          ? 'linear-gradient(to right, var(--border-strong) 0 1px, transparent 1px)'
          : 'linear-gradient(to bottom, var(--border-strong) 0 1px, transparent 1px)';
      // 单条 1px 虚线落在卡片间距正中（卡片占 [k*pitch, k*pitch + cell]）。
      return {
        backgroundImage: line,
        backgroundSize: `${pitch}px ${pitch}px`,
        backgroundPosition: axis === 'v' ? `${-gap / 2}px 0` : `0 ${-gap / 2}px`,
        maskImage: `${dash}, ${fade}`,
        maskComposite: 'intersect',
        WebkitMaskImage: `${dash}, ${fade}`,
        WebkitMaskComposite: 'source-in',
      };
    },
    [],
  );
  const uid = useId();
  const formId = `${uid}-form`;
  const fieldId = (name: string) => `${uid}-${name}`;
  /** 弹框打开期间按「指标 × 版本」缓存预览取数：换指标 / 切回来不重取；重开弹框清空。 */
  const previewCache = useRef(new Map<string, PreviewState>());
  /** 用户选中的数据来源；没选过（或选项已消失）时落到第一个可用来源（系统在最前）。 */
  const [chosenSource, setChosenSource] = useState<string | null>(null);
  const [selectedMetric, setSelectedMetric] = useState<OverviewMetricMeta | null>(null);
  const [selected, setSelected] = useState<OverviewChartType | null>(null);
  const [selectedVariant, setSelectedVariant] = useState<OverviewChartVariant | null>(null);
  const [title, setTitle] = useState('');
  const [colors, setColors] = useState<string[]>(defaultPalette);
  const [chartWidth, setChartWidth] = useState(100);
  const [chartHeight, setChartHeight] = useState(100);
  const [smooth, setSmooth] = useState(true);
  const [stack, setStack] = useState(false);
  const [legend, setLegend] = useState(false);
  const [lineWidth, setLineWidth] = useState(2);
  const [barWidth, setBarWidth] = useState(55);
  const [pointSize, setPointSize] = useState(5);
  const [ringWidth, setRingWidth] = useState(38);
  const [gaugeWidth, setGaugeWidth] = useState(24);
  const [progressHeight, setProgressHeight] = useState(55);
  const [preview, setPreview] = useState<PreviewState | null>(null);
  const [previewTick, setPreviewTick] = useState(0);

  // 打开弹框时同步复位（渲染阶段调整状态）：首帧就是干净的选择，不闪上一轮的内容。
  const [wasOpen, setWasOpen] = useState(open);
  if (wasOpen !== open) {
    setWasOpen(open);
    if (open) {
      setChosenSource(null);
      setSelectedMetric(null);
      setSelected(null);
      setSelectedVariant(null);
      setTitle('');
      setColors(defaultPalette);
      setChartWidth(100);
      setChartHeight(100);
      setSmooth(true);
      setStack(false);
      setLegend(false);
      setLineWidth(2);
      setBarWidth(55);
      setPointSize(5);
      setRingWidth(38);
      setGaugeWidth(24);
      setProgressHeight(55);
      setPreview(null);
      setPreviewTick(0);
      previewCache.current.clear();
    }
  }

  const sourceOptions = useMemo(
    () => (meta ? chartSourceOptions(meta, language, copy.sourceSystem) : []),
    [copy.sourceSystem, language, meta],
  );
  const selectedSource = useMemo(() => {
    if (sourceOptions.length === 0) return null;
    return chosenSource && sourceOptions.some((option) => option.value === chosenSource)
      ? chosenSource
      : sourceOptions[0].value;
  }, [chosenSource, sourceOptions]);
  /** 所选来源的指标清单（来源为空时为空）。 */
  const sourceMetricList = useMemo(
    () => chartSourceMetrics(meta, selectedSource),
    [meta, selectedSource],
  );
  /** 还在当前来源指标清单里的已选指标（目录刷新后消失的指标按未选处理）。 */
  const activeMetric = useMemo(
    () =>
      selectedMetric && sourceMetricList.some((metric) => metric.key === selectedMetric.key)
        ? selectedMetric
        : null,
    [selectedMetric, sourceMetricList],
  );
  const metricKey = activeMetric?.key ?? null;
  const dataKey = metricKey ? `${metricKey}@${versionId ?? ''}` : null;
  /** 预览取数状态（指标 × 版本范围命中的一份；数据 ready 才能收窄类型选项）。 */
  const previewMatch =
    dataKey && preview?.key === dataKey ? preview : dataKey ? previewCache.current.get(dataKey) ?? null : null;
  /** 真实画布取景的复刻几何：按所选图表类型的默认格数（紧凑图 2×2 / 宽轴图 4×2，与 addChartCard
   *  共用 defaultChartCells）动态计算 firstFreeSpot 真实落位，保持浮点 pitch = cell + gap 不取整。
   *  null = 页面没量到格子（窄屏），回退撑满画布的旧预览。 */
  const replica = useMemo(() => {
    if (canvas === null || canvas.cell <= 0) return null;
    const gap = 14;
    const pitch = canvas.cell + gap;
    const cells = defaultChartCells(selected ?? undefined);
    const spot = firstFreeSpot(canvas.cards, cells.w, cells.h, CANVAS_COLS);
    return {
      gap,
      pitch,
      left: spot.x * pitch,
      top: spot.y * pitch,
      width: canvas.cell * cells.w + gap * (cells.w - 1),
      height: canvas.cell * cells.h + gap * (cells.h - 1),
    };
  }, [canvas, selected]);
  /** 复刻预览视口的实测尺寸：首帧同步量一次，随后由 ResizeObserver 跟随。 */
  const [canvasViewSize, setCanvasViewSize] = useState<{ w: number; h: number } | null>(null);
  const canvasViewObserver = useRef<ResizeObserver | null>(null);
  const attachCanvasView = useCallback((node: HTMLDivElement | null) => {
    canvasViewObserver.current?.disconnect();
    canvasViewObserver.current = null;
    if (!node) return;
    const rect = node.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      setCanvasViewSize({ w: rect.width, h: rect.height });
    }
    if (typeof ResizeObserver !== 'undefined') {
      const observer = new ResizeObserver((entries) => {
        const next = entries[0]?.contentRect;
        if (next && next.width > 0 && next.height > 0) {
          setCanvasViewSize({ w: next.width, h: next.height });
        }
      });
      observer.observe(node);
      canvasViewObserver.current = observer;
    }
  }, []);
  /** 视口取景（缩放 + 原点）：保证新卡完整呈现且四周留有呼吸边距，不被视口边缘裁掉；
   *  画布装得下时尽量居中新卡，并在可能时露出相邻卡片边缘以表明真实落位。 */
  const canvasFrame = useMemo(() => {
    if (canvas === null || replica === null) return { scale: 1, originX: 0, originY: 0, worldW: 0, worldH: 0 };
    const pad = 24;
    const viewW = canvasViewSize?.w ?? 0;
    const viewH = canvasViewSize?.h ?? 0;
    if (viewW <= 0 || viewH <= 0) {
      return {
        scale: 1,
        originX: replica.left - pad,
        originY: replica.top - pad,
        worldW: replica.width + pad * 2,
        worldH: replica.height + pad * 2,
      };
    }
    // 至少把新卡本体 + 四周 pad 完整放进视口（绝不贴边裁切）；放得下时保持 1:1 真实字号与线宽。
    const scale = Math.min(1, Math.max(0.3, Math.min((viewW - pad * 2) / replica.width, (viewH - pad * 2) / replica.height)));
    const worldW = viewW / scale;
    const worldH = viewH / scale;
    const originX = replica.left - (worldW - replica.width) / 2;
    const originY = Math.min(replica.top - pad, replica.top - (worldH - replica.height) / 2);
    return { scale, originX, originY, worldW, worldH };
  }, [canvas, canvasViewSize, replica]);
  /** 图表类型选项：按目录声明（指标适配图表）+ 已加载数据双重收窄——计数类 number 只给数字卡。 */
  const metricTypes = useMemo(
    () =>
      chartTypesForMetric(
        activeMetric?.format,
        previewMatch?.status === 'ready' && previewMatch.data.format === 'number'
          ? previewMatch.data.total !== null
          : undefined,
        activeMetric?.charts,
      ),
    [activeMetric, previewMatch],
  );

  /** 预览取数：同一指标 × 版本范围在本次弹框打开期间只取一次；失败落缓存后可点重试清掉重取。 */
  useEffect(() => {
    if (!open || !projectId || !metricKey || !dataKey) return undefined;
    const cached = previewCache.current.get(dataKey);
    if (cached) {
      setPreview(cached);
      return undefined;
    }
    let active = true;
    setPreview({ key: dataKey, status: 'loading' });
    overviewApi.metricData(projectId, metricKey, versionId).then(
      (data) => {
        if (!active) return;
        const next: PreviewState = { key: dataKey, status: 'ready', data };
        previewCache.current.set(dataKey, next);
        setPreview(next);
      },
      (failure: unknown) => {
        if (!active) return;
        const next: PreviewState = { key: dataKey, status: 'error', failure };
        previewCache.current.set(dataKey, next);
        setPreview(next);
      },
    );
    return () => {
      active = false;
    };
  }, [dataKey, metricKey, open, previewTick, projectId, versionId]);
  const retryPreview = useCallback(() => {
    if (dataKey) previewCache.current.delete(dataKey);
    setPreviewTick((value) => value + 1);
  }, [dataKey]);

  const choose = useCallback(
    (type: OverviewChartType, variant: OverviewChartVariant) => {
      const preset = variantPreset(type, variant);
      setSelected(type);
      setSelectedVariant(preset.variant);
      setSmooth(Boolean(preset.smooth));
      setStack(Boolean(preset.stack));
      setLegend(Boolean(preset.legend));
      setLineWidth(preset.lineWidth ?? 2);
      setBarWidth(preset.barWidth ?? 55);
      setPointSize(preset.pointSize ?? 5);
      setRingWidth(preset.ringWidth ?? 38);
      setGaugeWidth(preset.gaugeWidth ?? 24);
      setProgressHeight(preset.progressHeight ?? 55);
      setColors((current) => normalizeColors(current, chartColorCount({ type }), defaultPalette));
    },
    [defaultPalette],
  );
  const pickSource = useCallback((source: string) => {
    setChosenSource(source);
    // 换来源后指标清单随之变化：已选指标与图表样式作废。
    setSelectedMetric(null);
    setSelected(null);
    setSelectedVariant(null);
  }, []);
  /** 勾选指标：图表类型若与新指标格式兼容就保留，否则落到该格式的第一种类型（variant 取基础示例）。 */
  const pickMetric = useCallback(
    (metric: OverviewMetricMeta) => {
      setSelectedMetric(metric);
      const allowed = METRIC_FORMAT_TYPES[metric.format];
      if (selected && allowed.includes(selected)) return;
      const fallback = allowed[0];
      if (fallback) choose(fallback, `${fallback}-basic` as OverviewChartVariant);
    },
    [choose, selected],
  );
  // 目录刷新后已选指标格式变化、或预览数据揭示计数类只支持数字卡：当前类型不在可用清单时回落第一种。
  useEffect(() => {
    if (!activeMetric) return;
    if (selected && metricTypes.includes(selected)) return;
    const fallback = metricTypes[0];
    if (fallback) choose(fallback, `${fallback}-basic` as OverviewChartVariant);
  }, [activeMetric, choose, metricTypes, selected]);

  const previewConfig = useMemo<OverviewChartConfig | null>(() => {
    if (!activeMetric || !selected) return null;
    const variant =
      selectedVariant ?? variantPreset(selected, `${selected}-basic` as OverviewChartVariant).variant;
    return {
      id: 'preview',
      type: selected,
      variant,
      metric: activeMetric.key,
      colors,
      chartWidth,
      chartHeight,
      smooth,
      stack,
      legend,
      lineWidth,
      barWidth,
      pointSize,
      ringWidth,
      gaugeWidth,
      progressHeight,
    };
  }, [
    activeMetric,
    barWidth,
    chartHeight,
    chartWidth,
    colors,
    gaugeWidth,
    legend,
    lineWidth,
    pointSize,
    progressHeight,
    ringWidth,
    selected,
    selectedVariant,
    smooth,
    stack,
  ]);
  // 样式滑杆的某些参数走 G2 的 sugar 配置；样式变化时重建图表，确保预览一定重绘。
  const previewKey = useMemo(
    () => (previewConfig ? JSON.stringify(previewConfig) : ''),
    [previewConfig],
  );

  const startPreviewResize = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      // 复刻预览里百分比相对复刻卡体；旧的撑满画布回退里相对画布。
      const surface = replicaBodyRef.current ?? previewSurfaceRef.current;
      if (!surface || disabled) return;
      event.preventDefault();
      const rect = surface.getBoundingClientRect();
      const startX = event.clientX;
      const startY = event.clientY;
      const startWidth = chartWidth;
      const startHeight = chartHeight;
      const target = event.currentTarget;
      target.setPointerCapture(event.pointerId);
      const onPointerMove = (moveEvent: PointerEvent) => {
        setChartWidth(chartSizePercent(startWidth + ((moveEvent.clientX - startX) / rect.width) * 100));
        setChartHeight(chartSizePercent(startHeight + ((moveEvent.clientY - startY) / rect.height) * 100));
      };
      const stop = () => {
        target.removeEventListener('pointermove', onPointerMove);
        target.removeEventListener('pointerup', stop);
        target.removeEventListener('pointercancel', stop);
        if (target.hasPointerCapture(event.pointerId)) target.releasePointerCapture(event.pointerId);
      };
      target.addEventListener('pointermove', onPointerMove);
      target.addEventListener('pointerup', stop);
      target.addEventListener('pointercancel', stop);
    },
    [chartHeight, chartWidth, disabled],
  );

  const confirm = useCallback(() => {
    if (disabled || !selected || !activeMetric) return;
    const random = Math.random().toString(36).slice(2, 8);
    const variant = selectedVariant ?? variantPreset(selected, `${selected}-basic` as OverviewChartVariant).variant;
    const trimmedTitle = title.trim();
    const palette = normalizeColors(colors, chartColorCount({ type: selected }), defaultPalette);
    onConfirm({
      id: `chart-${selected}-${random}`,
      type: selected,
      variant,
      metric: activeMetric.key,
      ...(trimmedTitle ? { title: trimmedTitle } : {}),
      colors: palette,
      chartWidth,
      chartHeight,
      ...(smooth ? { smooth: true } : {}),
      ...(stack ? { stack: true } : {}),
      legend,
      ...(selected === 'line' || selected === 'area' || selected === 'radar' ? { lineWidth } : {}),
      ...(selected === 'column' || selected === 'bar' ? { barWidth } : {}),
      ...(selected === 'scatter' ? { pointSize } : {}),
      ...(selected === 'donut' ? { ringWidth } : {}),
      ...(selected === 'gauge' ? { gaugeWidth } : {}),
      ...(selected === 'progress' ? { progressHeight } : {}),
    });
  }, [
    activeMetric,
    barWidth,
    chartHeight,
    chartWidth,
    colors,
    defaultPalette,
    disabled,
    gaugeWidth,
    legend,
    lineWidth,
    onConfirm,
    pointSize,
    progressHeight,
    ringWidth,
    selected,
    selectedVariant,
    smooth,
    stack,
    title,
  ]);

  const colorLabels = previewConfig ? chartColorLabels(previewConfig, language) : [];
  const typeOptions = activeMetric
    ? metricTypes.map((type) => ({ value: type, label: copy.types[type] }))
    : [];
  const metricName = activeMetric ? displayText(language, activeMetric.name, activeMetric.nameEn) : '';
  const previewTitle = title.trim() || metricName || (selected ? copy.types[selected] : '');
  const previewReady = previewMatch?.status === 'ready' ? previewMatch : null;
  const previewLoading = Boolean(dataKey) && (!previewMatch || previewMatch.status === 'loading');
  const previewEmpty = previewReady
    ? (previewReady.data.format === 'series' && previewReady.data.points.length === 0) ||
      (previewReady.data.format === 'distribution' && previewReady.data.items.length === 0)
    : false;
  const sourceId = fieldId('source');
  const titleId = fieldId('title');
  const widthId = fieldId('chart-width');
  const heightId = fieldId('chart-height');
  const lineWidthId = fieldId('line-width');
  const barWidthId = fieldId('bar-width');
  const pointSizeId = fieldId('point-size');
  const gaugeWidthId = fieldId('gauge-width');
  const progressHeightId = fieldId('progress-height');
  const ringWidthId = fieldId('ring-width');

  let previewBody: ReactNode;
  if (!activeMetric || !selected) {
    previewBody = (
      <div className="ov-chart-preview-center">
        <EmptyData
          module="project-overview"
          variant="plain"
          title={copy.previewEmptyTitle}
          description={copy.previewEmptyDesc}
        />
      </div>
    );
  } else if (previewLoading) {
    previewBody = (
      <div className="ov-chart-preview-center" aria-busy="true">
        <div className="ov-chart-loading">
          <span className="skeleton ov-chart-loading-line ov-chart-loading-line--title" />
          <span className="skeleton ov-chart-loading-line" />
          <span className="skeleton ov-chart-loading-line ov-chart-loading-line--short" />
        </div>
      </div>
    );
  } else if (previewMatch?.status === 'error') {
    previewBody =
      failureCodeOf(previewMatch.failure) === 'metric_not_found' ? (
        <div className="ov-chart-preview-center">
          <CardNote title={copy.metricUnavailable} />
        </div>
      ) : (
        <div className="ov-chart-preview-center">
          <CardError
            text={copy.metricDataFailed}
            failure={previewMatch.failure}
            onRetry={retryPreview}
            language={language}
          />
        </div>
      );
  } else if (previewReady && previewEmpty) {
    previewBody = (
      <div className="ov-chart-preview-center">
        <CardNote title={copy.noData} />
      </div>
    );
  } else if (previewConfig && previewReady) {
    const chartBox = {
      width: `${chartSizePercent(previewConfig.chartWidth)}%`,
      height: `${chartSizePercent(previewConfig.chartHeight)}%`,
    };
    previewBody =
      replica !== null ? (
        // 画布即真实卡片：复用与栅格卡完全相同的 .ov-chart-body > .ov-chart-size DOM 结构。
        <div className="ov-chart-body">
          <div className="ov-chart-size" style={chartBox}>
            <ChartFigure key={previewKey} config={previewConfig} metric={previewReady.data} />
            <span className="ov-chart-resize" aria-hidden="true" onPointerDown={startPreviewResize} />
          </div>
        </div>
      ) : (
        <div className="ov-chart-preview-surface" ref={previewSurfaceRef}>
          <div className="ov-chart-size" style={chartBox}>
            <ChartFigure key={previewKey} config={previewConfig} metric={previewReady.data} />
            <span className="ov-chart-resize" aria-hidden="true" onPointerDown={startPreviewResize} />
          </div>
        </div>
      );
  } else {
    previewBody = null;
  }

  return (
    <AppDialog
      className="ov-chart-dialog"
      open={open}
      onClose={onClose}
      title={copy.dialogTitle}
      size="lg"
      busy={disabled}
      footer={
        <>
          <Button htmlType="button" disabled={disabled} onClick={onClose}>
            {shellCopy(language).cancel}
          </Button>
          <Button
            htmlType="submit"
            form={formId}
            type="primary"
            disabled={disabled || !activeMetric || !selected}
          >
            {copy.confirm}
          </Button>
        </>
      }
    >
      <div className="ov-chart-studio">
        <section className="ov-chart-stage" aria-label={copy.preview}>
          <div className="ov-chart-stage-head">
            <span className="ov-chart-section-title">{copy.preview}</span>
          </div>
          <div
            className={
              replica !== null
                ? 'ov-chart-preview-center ov-chart-preview-center--canvas'
                : 'ov-chart-preview-center'
            }
            ref={replica !== null ? attachCanvasView : undefined}
          >
            {replica !== null && canvas !== null ? (
              // 真实画布：缩放舞台层统一承载底座虚线格子、现有卡占位框与新卡（保证留白、零裁切、零像素错位）。
              <div
                className="ov-chart-canvas-stage"
                style={{
                  width: canvasFrame.worldW,
                  height: canvasFrame.worldH,
                  transform: `scale(${canvasFrame.scale})`,
                  transformOrigin: '0 0',
                }}
              >
                <div
                  className="ov-chart-canvas-bg"
                  style={{
                    ...canvasLayerStyle('v', replica.pitch, replica.gap),
                    backgroundPosition: `${-canvasFrame.originX - replica.gap / 2}px ${-canvasFrame.originY}px`,
                  }}
                />
                <div
                  className="ov-chart-canvas-bg ov-chart-canvas-bg--h"
                  style={{
                    ...canvasLayerStyle('h', replica.pitch, replica.gap),
                    backgroundPosition: `${-canvasFrame.originX}px ${-canvasFrame.originY - replica.gap / 2}px`,
                  }}
                />
                {canvas.cards.map((card, index) => (
                  <div
                    key={`${card.x}-${card.y}-${index}`}
                    className="ov-chart-canvas-card"
                    style={{
                      left: card.x * replica.pitch - canvasFrame.originX,
                      top: card.y * replica.pitch - canvasFrame.originY,
                      width: card.w * replica.pitch - replica.gap,
                      height: card.h * replica.pitch - replica.gap,
                    }}
                  />
                ))}
                <div
                  key="chart-new"
                  className="ov-chart-preview-card"
                  style={{
                    position: 'absolute',
                    left: replica.left - canvasFrame.originX,
                    top: replica.top - canvasFrame.originY,
                    width: replica.width,
                    height: replica.height,
                    zIndex: 1,
                  }}
                >
                  <div className="ov-chart-preview-card-head ov-chart-preview-card-head--customizing">
                    <span className="ov-chart-preview-handle" aria-hidden="true">
                      <svg className="ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                        <circle cx="9" cy="6" r="1.7" />
                        <circle cx="15" cy="6" r="1.7" />
                        <circle cx="9" cy="12" r="1.7" />
                        <circle cx="15" cy="12" r="1.7" />
                        <circle cx="9" cy="18" r="1.7" />
                        <circle cx="15" cy="18" r="1.7" />
                      </svg>
                    </span>
                    <span className="ov-chart-preview-title">{previewTitle}</span>
                    <span className="ov-chart-preview-tools" aria-hidden="true">
                      <span className="ov-chart-preview-tool">
                        <svg className="ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                          <line x1="18" y1="6" x2="6" y2="18" />
                          <line x1="6" y1="6" x2="18" y2="18" />
                        </svg>
                      </span>
                      <span className="ov-chart-preview-tool">
                        <Trash2 className="ic" aria-hidden="true" focusable="false" />
                      </span>
                    </span>
                  </div>
                  <div className="ov-chart-preview-body" ref={replicaBodyRef}>
                    {previewBody}
                  </div>
                </div>
              </div>
            ) : (
              // 拿不到格子实测值（窄屏）：回退旧的撑满画布行为。
              <div className="ov-chart-preview-card">
                <div className="ov-chart-preview-card-head ov-chart-preview-card-head--customizing">
                  <span className="ov-chart-preview-handle" aria-hidden="true">
                    <svg className="ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                      <circle cx="9" cy="6" r="1.7" />
                      <circle cx="15" cy="6" r="1.7" />
                      <circle cx="9" cy="12" r="1.7" />
                      <circle cx="15" cy="12" r="1.7" />
                      <circle cx="9" cy="18" r="1.7" />
                      <circle cx="15" cy="18" r="1.7" />
                    </svg>
                  </span>
                  <span className="ov-chart-preview-title">{previewTitle}</span>
                  <span className="ov-chart-preview-tools" aria-hidden="true">
                    <span className="ov-chart-preview-tool">
                      <svg className="ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                        <line x1="18" y1="6" x2="6" y2="18" />
                        <line x1="6" y1="6" x2="18" y2="18" />
                      </svg>
                    </span>
                    <span className="ov-chart-preview-tool">
                      <Trash2 className="ic" aria-hidden="true" focusable="false" />
                    </span>
                  </span>
                </div>
                <div className="ov-chart-preview-body">{previewBody}</div>
              </div>
            )}
          </div>
        </section>
        <div className="ov-chart-config">
          <AppForm id={formId} className="ov-chart-config-form" layout="vertical" noValidate onFinish={confirm}>
            {metaFailure ? (
              <div className="callout callout--danger ov-callout" role="alert">
                <span className="ov-callout-text">{copy.metricLoadFailed}</span>
                <Button className="btn btn-sm" htmlType="button" size="small" onClick={onMetricsRetry}>
                  {overviewCopy(language).retry}
                </Button>
              </div>
            ) : null}
            {!meta && !metaFailure ? (
              <section className="ov-chart-section" aria-busy="true">
                <div className="ov-chart-loading ov-chart-loading--rail">
                  <span className="skeleton ov-chart-loading-line ov-chart-loading-line--label" />
                  <span className="skeleton ov-chart-loading-line" />
                  <span className="skeleton ov-chart-loading-line ov-chart-loading-line--short" />
                </div>
              </section>
            ) : meta ? (
              <>
                <section className="ov-chart-section">
                  <AppFormItem id={sourceId} htmlFor={sourceId} label={copy.sourceLabel}>
                    <Select
                      id={sourceId}
                      aria-label={copy.sourceLabel}
                      value={selectedSource ?? undefined}
                      placeholder={copy.sourcePlaceholder}
                      options={sourceOptions}
                      optionFilterProp="label"
                      showSearch
                      disabled={disabled}
                      onChange={pickSource}
                    />
                  </AppFormItem>
                </section>
                {sourceOptions.length === 0 ? (
                  <section className="ov-chart-section">
                    <EmptyData module="project-overview" variant="plain" title={copy.sourceEmpty} />
                  </section>
                ) : (
                  <>
                    <section className="ov-chart-section">
                      <div className="ov-chart-section-head">
                        <span className="ov-chart-section-title">{copy.metricLabel}</span>
                      </div>
                      {sourceMetricList.length === 0 ? (
                        <EmptyData module="project-overview" variant="plain" title={copy.metricsEmpty} />
                      ) : (
                        <div className="ov-chart-metric-list" role="group" aria-label={copy.metricLabel}>
                          {sourceMetricList.map((metric) => {
                            const checked = activeMetric?.key === metric.key;
                            return (
                              <Checkbox
                                key={metric.key}
                                className={`ov-chart-metric-row${checked ? ' is-selected' : ''}`}
                                checked={checked}
                                disabled={disabled}
                                onChange={() => pickMetric(metric)}
                              >
                                <span className="ov-chart-metric-name">
                                  {displayText(language, metric.name, metric.nameEn)}
                                </span>
                                <Tag color="default" className="status no-circle ov-chart-format">
                                  {copy.formats[metric.format]}
                                </Tag>
                              </Checkbox>
                            );
                          })}
                        </div>
                      )}
                    </section>
                    {activeMetric && selected ? (
                      <>
                        <section className="ov-chart-section">
                          <div className="ov-chart-section-head">
                            <span className="ov-chart-section-title">{copy.typeLabel}</span>
                          </div>
                          <Segmented<OverviewChartType>
                            className="ov-chart-type"
                            block
                            aria-label={copy.typeLabel}
                            value={selected}
                            disabled={disabled}
                            options={typeOptions}
                            onChange={(value) =>
                              choose(value, `${value}-basic` as OverviewChartVariant)
                            }
                          />
                        </section>
                        <section className="ov-chart-section">
                          <div className="ov-chart-section-head">
                            <span className="ov-chart-section-title">{copy.styleLabel}</span>
                          </div>
                          <AppFormItem id={titleId} htmlFor={titleId} label={copy.title}>
                            <Input
                              id={titleId}
                              value={title}
                              maxLength={60}
                              placeholder={copy.titlePlaceholder}
                              disabled={disabled}
                              onChange={(event) => setTitle(event.target.value)}
                            />
                          </AppFormItem>
                          <div className="ov-chart-color-grid">
                            {colors.map((color, index) => (
                              <AppFormItem key={colorLabels[index] ?? index} label={colorLabels[index] ?? copy.color}>
                                <ColorPicker
                                  value={color}
                                  format="hex"
                                  disabledAlpha
                                  showText
                                  disabled={disabled}
                                  aria-label={`${copy.color}: ${colorLabels[index] ?? ''}`}
                                  onChange={(value) =>
                                    setColors((current) =>
                                      current.map((item, itemIndex) =>
                                        itemIndex === index ? value.toHexString() : item,
                                      ),
                                    )
                                  }
                                />
                              </AppFormItem>
                            ))}
                          </div>
                          <div className="ov-chart-size-grid">
                            <AppFormItem id={widthId} htmlFor={widthId} label={copy.chartWidth}>
                              <InputNumber
                                min={40}
                                max={100}
                                step={5}
                                id={widthId}
                                value={chartWidth}
                                disabled={disabled}
                                aria-label={copy.chartWidth}
                                onChange={(value) => setChartWidth(chartSizePercent(Number(value ?? 100)))}
                              />
                            </AppFormItem>
                            <AppFormItem id={heightId} htmlFor={heightId} label={copy.chartHeight}>
                              <InputNumber
                                min={40}
                                max={100}
                                step={5}
                                id={heightId}
                                value={chartHeight}
                                disabled={disabled}
                                aria-label={copy.chartHeight}
                                onChange={(value) => setChartHeight(chartSizePercent(Number(value ?? 100)))}
                              />
                            </AppFormItem>
                          </div>
                          {(selected === 'line' || selected === 'area' || selected === 'radar') && (
                            <AppFormItem id={lineWidthId} htmlFor={lineWidthId} label={copy.lineWidth}>
                              <div className="ov-chart-slider">
                                <Slider
                                  min={1}
                                  max={8}
                                  step={1}
                                  id={lineWidthId}
                                  value={lineWidth}
                                  disabled={disabled}
                                  onChange={setLineWidth}
                                  aria-label={copy.lineWidth}
                                />
                                <span className="ov-chart-slider-value">{lineWidth}px</span>
                              </div>
                            </AppFormItem>
                          )}
                          {(selected === 'column' || selected === 'bar') && (
                            <AppFormItem id={barWidthId} htmlFor={barWidthId} label={copy.barWidth}>
                              <div className="ov-chart-slider">
                                <Slider
                                  min={20}
                                  max={90}
                                  step={5}
                                  id={barWidthId}
                                  value={barWidth}
                                  disabled={disabled}
                                  onChange={setBarWidth}
                                  aria-label={copy.barWidth}
                                />
                                <span className="ov-chart-slider-value">{barWidth}%</span>
                              </div>
                            </AppFormItem>
                          )}
                          {selected === 'scatter' && (
                            <AppFormItem id={pointSizeId} htmlFor={pointSizeId} label={copy.pointSize}>
                              <div className="ov-chart-slider">
                                <Slider
                                  min={3}
                                  max={10}
                                  step={1}
                                  id={pointSizeId}
                                  value={pointSize}
                                  disabled={disabled}
                                  onChange={setPointSize}
                                  aria-label={copy.pointSize}
                                />
                                <span className="ov-chart-slider-value">{pointSize}px</span>
                              </div>
                            </AppFormItem>
                          )}
                          {selected === 'gauge' && (
                            <AppFormItem id={gaugeWidthId} htmlFor={gaugeWidthId} label={copy.gaugeWidth}>
                              <div className="ov-chart-slider">
                                <Slider
                                  min={10}
                                  max={40}
                                  step={2}
                                  id={gaugeWidthId}
                                  value={gaugeWidth}
                                  disabled={disabled}
                                  onChange={setGaugeWidth}
                                  aria-label={copy.gaugeWidth}
                                />
                                <span className="ov-chart-slider-value">{gaugeWidth}%</span>
                              </div>
                            </AppFormItem>
                          )}
                          {selected === 'progress' && (
                            <AppFormItem id={progressHeightId} htmlFor={progressHeightId} label={copy.progressHeight}>
                              <div className="ov-chart-slider">
                                <Slider
                                  min={20}
                                  max={90}
                                  step={5}
                                  id={progressHeightId}
                                  value={progressHeight}
                                  disabled={disabled}
                                  onChange={setProgressHeight}
                                  aria-label={copy.progressHeight}
                                />
                                <span className="ov-chart-slider-value">{progressHeight}%</span>
                              </div>
                            </AppFormItem>
                          )}
                          {selected === 'donut' && (
                            <AppFormItem id={ringWidthId} htmlFor={ringWidthId} label={copy.ringWidth}>
                              <div className="ov-chart-slider">
                                <Slider
                                  min={15}
                                  max={70}
                                  step={5}
                                  id={ringWidthId}
                                  value={ringWidth}
                                  disabled={disabled}
                                  onChange={setRingWidth}
                                  aria-label={copy.ringWidth}
                                />
                                <span className="ov-chart-slider-value">{ringWidth}%</span>
                              </div>
                            </AppFormItem>
                          )}
                          <AppFormItem label={copy.displayLabel}>
                            <div className="ov-chart-checks">
                              {(selected === 'line' || selected === 'area' || selected === 'radar') && (
                                <div className="ov-chart-check">
                                  <Switch
                                    checked={smooth}
                                    disabled={disabled}
                                    onChange={setSmooth}
                                    aria-label={copy.smooth}
                                  />
                                  <span>{copy.smooth}</span>
                                </div>
                              )}
                              {(selected === 'area' || selected === 'column' || selected === 'bar') && (
                                <div className="ov-chart-check">
                                  <Switch
                                    checked={stack}
                                    disabled={disabled}
                                    onChange={setStack}
                                    aria-label={copy.stack}
                                  />
                                  <span>{copy.stack}</span>
                                </div>
                              )}
                              {!(selected === 'gauge' || selected === 'progress' || selected === 'stat') && (
                                <div className="ov-chart-check">
                                  <Switch
                                    checked={legend}
                                    disabled={disabled}
                                    onChange={setLegend}
                                    aria-label={copy.legend}
                                  />
                                  <span>{copy.legend}</span>
                                </div>
                              )}
                            </div>
                          </AppFormItem>
                        </section>
                      </>
                    ) : null}
                  </>
                )}
              </>
            ) : null}
          </AppForm>
        </div>
      </div>
    </AppDialog>
  );
}

