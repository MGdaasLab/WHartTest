/**
 * 概览「添加图表组件」选择器的「数据来源 → 勾选指标 → 图表类型 / 样式 + 实时预览」回归（纯函数为对象 + 源码断言）：
 * - chartSourceOptions：数据来源——系统在最前，其后按目录顺序列出有指标的插件（双语名），
 *   没有任何指标的来源不列。
 * - chartSourceMetrics：只列所选来源的指标；每条指标按 format 映射可用图表类型（METRIC_FORMAT_TYPES）。
 * - 接线（源码断言）：单一弹窗（无分步向导）、来源默认第一个可用项、复选行勾选指标、换来源作废旧选择、
 *   勾选指标自动落到兼容类型（variant 取基础示例）、预览取数与重试 / 缓存、
 *   确认落库仍是 metric + type + variant（metric key 口径不变）、样例兜底不动。
 * - 文案：中英两语言对称成立，图表类型名沿用既有词典。
 * - 真实数据的两处口径：饼 / 环图标签按各项之和折算占比（分布项是数量）；仪表盘的指针不越过 total、文字写真实百分比。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  chartSourceMetrics,
  chartSourceOptions,
  chartTypesForMetric,
  gaugeDatum,
  METRIC_FORMAT_TYPES,
  metricDistributionRows,
  metricSharePercent,
} from '../src/pages/project/overview/OverviewPage.chartSources.ts';
import { overviewCopy } from '../src/pages/project/overview/OverviewPage.copy.ts';
import type { OverviewMetricsMeta } from '../src/pages/project/shared/types.ts';

const overviewDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src/pages/project/overview');
const source = (name: string) => fs.readFileSync(path.join(overviewDir, name), 'utf8');

const meta: OverviewMetricsMeta = {
  system: [
    { key: 'system:tests-total', format: 'number', name: '用例总数', nameEn: 'Total tests' },
    { key: 'system:result-dist', format: 'distribution', name: '结果分布', nameEn: 'Result distribution' },
  ],
  plugins: [
    {
      pluginId: 'api-testing',
      name: '接口测试',
      nameEn: 'API testing',
      metrics: [
        { key: 'plugin:api-testing:success-rate', format: 'number', name: '成功率', nameEn: 'Success rate' },
        { key: 'plugin:api-testing:duration-trend', format: 'series', name: '耗时趋势' },
      ],
    },
    { pluginId: 'empty-plugin', name: '空插件', nameEn: 'Empty plugin', metrics: [] },
  ],
};

test('step 1 lists the system first, then plugins that have metrics, bilingual labels', () => {
  const zh = chartSourceOptions(meta, 'zh', '系统');
  assert.deepEqual(zh.map((option) => option.value), ['system', 'api-testing']);
  assert.deepEqual(zh.map((option) => option.label), ['系统', '接口测试']);
  const en = chartSourceOptions(meta, 'en', 'System');
  assert.deepEqual(en.map((option) => option.value), ['system', 'api-testing']);
  assert.deepEqual(en.map((option) => option.label), ['System', 'API testing']);
  // 没有任何指标的来源不列
  assert.ok(!zh.some((option) => option.value === 'empty-plugin'));
});

test('step 2 lists only the chosen source metrics with their supported chart types', () => {
  assert.deepEqual(chartSourceMetrics(meta, 'system').map((metric) => metric.key), [
    'system:tests-total',
    'system:result-dist',
  ]);
  assert.deepEqual(chartSourceMetrics(meta, 'api-testing').map((metric) => metric.key), [
    'plugin:api-testing:success-rate',
    'plugin:api-testing:duration-trend',
  ]);
  // 没选来源 / 目录缺失时为空
  assert.deepEqual(chartSourceMetrics(meta, null), []);
  assert.deepEqual(chartSourceMetrics(null, 'system'), []);
  // 每条指标按 format 的可用类型（docs/前端插件契约.md §9.3 的映射不变）
  assert.deepEqual([...METRIC_FORMAT_TYPES.number], ['stat', 'gauge', 'progress']);
  assert.deepEqual([...METRIC_FORMAT_TYPES.series], ['line', 'area', 'column', 'bar']);
  assert.deepEqual([...METRIC_FORMAT_TYPES.distribution], ['pie', 'donut', 'column', 'bar']);
});

test('the dialog is one studio view: source select → metric checklist → type/style with live preview', () => {
  const gallery = source('OverviewPage.chartGallery.tsx');
  // 单一弹窗：不再有分步向导的状态机与「下一步 / 上一步」
  assert.doesNotMatch(gallery, /setStep\(/);
  assert.doesNotMatch(gallery, /copy\.next|copy\.back/);
  // 数据来源下拉（目录一次传入）；没选过时默认落到第一个可用来源（系统优先）
  assert.match(gallery, /chartSourceOptions\(meta, language, copy\.sourceSystem\)/);
  assert.match(gallery, /value=\{selectedSource \?\? undefined\}/);
  assert.match(gallery, /placeholder=\{copy\.sourcePlaceholder\}/);
  assert.match(gallery, /const selectedSource = useMemo\(\(\) => \{/);
  // 所选来源的指标用复选行勾选（单选语义：只勾当前指标），行尾标数据格式
  assert.match(gallery, /chartSourceMetrics\(meta, selectedSource\)/);
  assert.match(gallery, /<Checkbox/);
  assert.match(gallery, /className=\{`ov-chart-metric-row\$\{checked \? ' is-selected' : ''\}`\}/);
  assert.match(gallery, /copy\.formats\[metric\.format\]/);
  assert.match(gallery, /const pickMetric = useCallback\(/);
  // 换来源作废旧选择；勾选指标后保留兼容类型，否则落到该格式的第一种类型（variant 取基础示例）
  assert.match(gallery, /const pickSource = useCallback\(\(source: string\) =>/);
  assert.match(gallery, /const allowed = METRIC_FORMAT_TYPES\[metric\.format\];/);
  assert.match(gallery, /choose\(fallback, `\$\{fallback\}-basic` as OverviewChartVariant\)/);
  // 图表类型与样式都在同一配置栏，预览与配置并排在一起
  assert.match(gallery, /<Segmented<OverviewChartType>/);
  assert.match(gallery, /className="ov-chart-studio"/);
  assert.match(gallery, /className="ov-chart-preview-card"/);
  // 确认落库口径不变：卡片仍按 metric + type + variant 存
  assert.match(gallery, /id: `chart-\$\{selected\}-\$\{random\}`,/);
  assert.match(gallery, /metric: activeMetric\.key,/);
  // 预览取数沿同一 data 接口（弹框内按「指标 × 版本」缓存、失败可重试）；样例兜底仍在卡片渲染侧
  assert.match(gallery, /overviewApi\.metricData\(projectId, metricKey, versionId\)/);
  assert.match(gallery, /const previewCache = useRef\(new Map<string, PreviewState>\(\)\);/);
  assert.match(gallery, /const SAMPLE_GAUGE_DATA = \{ target: 72, total: 100, name: 'sample' \};/);
});

test('the page fetches the catalog when the add-chart dialog opens even without bound chart cards', () => {
  const page = source('OverviewPage.tsx');
  // 目录拉取条件（needsMetrics）必须包含弹框打开状态：弹框一打开选数据来源 / 勾选指标就要目录，而布局里还没有绑定指标的图表卡
  assert.match(page, /chartGalleryOpen \|\| \(activeCharts \?\? \[\]\)\.some\(\(config\) => config\.metric\)/);
  // 依赖数组同步包含 chartGalleryOpen：弹框一开就重算并触发取目录
  assert.match(page, /\[chartGalleryOpen, activeCharts\]/);
  // 状态声明在 needsMetrics 计算之前（引用顺序需要）
  assert.ok(
    page.indexOf('const [chartGalleryOpen, setChartGalleryOpen] = useState(false);') <
      page.indexOf('const needsMetrics = useMemo('),
  );
});

test('distribution rows and tooltips follow the item label, bilingual and shared by pie and column/bar', () => {
  // 分布项 → G2 行：中文界面用 label，英文界面取 labelEn（缺省回退中文），值原样透传。
  const items = [
    { label: '已评审', labelEn: 'Approved', value: 39 },
    { label: '待评审', value: 12 },
  ];
  assert.deepEqual(metricDistributionRows('zh', items), [
    { label: '已评审', value: 39 },
    { label: '待评审', value: 12 },
  ]);
  assert.deepEqual(metricDistributionRows('en', items), [
    { label: 'Approved', value: 39 },
    { label: '待评审', value: 12 },
  ]);
  // 接线：饼 / 环与绑定分布指标的柱 / 条共用同一 distRows 映射（柱 / 条不再回落样例数据），
  // tooltip item 名称取行标签——G2 默认用 y 通道字段名「value」，饼 / 环气泡只剩「value 39」。
  // 系统分布指标（system:versions-by-status 等）与插件分布指标走同一条 distMetric 路径。
  const gallery = source('OverviewPage.chartGallery.tsx');
  assert.match(gallery, /const distRows = distMetric \? metricDistributionRows\(language, distMetric\.items\) : null;/);
  assert.match(gallery, /\? \(distRows \?\? samplePieData\(language\)\)/);
  assert.match(gallery, /metricSeriesRows\(language, seriesMetric\.points\)\.rows : distRows\)/);
  assert.match(gallery, /if \(isPie \|\| distMetric\) \{/);
  assert.match(gallery, /options\.tooltip = \{/);
  assert.match(gallery, /items: \[\(datum: \{ label\?: unknown; value\?: unknown \}\) => \(\{ name: String\(datum\.label \?\? ''\), value: datum\.value \}\)\],/);
});

test('number chart types follow the loaded data: count metrics only offer the stat card', () => {
  // 计数类 number（total 空，画不了百分比）只给数字卡：仪表盘 / 进度条与它是同一个视觉，不作为选项出现。
  assert.deepEqual(chartTypesForMetric('number', false), ['stat']);
  // 比率类（total = 100）与数据未加载 / 加载失败（hasTotal 未知）时按 format 白名单给全。
  assert.deepEqual(chartTypesForMetric('number', true), ['stat', 'gauge', 'progress']);
  assert.deepEqual(chartTypesForMetric('number', undefined), ['stat', 'gauge', 'progress']);
  assert.deepEqual(chartTypesForMetric('series', false), ['line', 'area', 'column', 'bar']);
  assert.deepEqual(chartTypesForMetric('distribution', undefined), ['pie', 'donut', 'column', 'bar']);
  assert.deepEqual(chartTypesForMetric(undefined, undefined), []);
});

test('declared charts narrow the options inside the format whitelist, order follows the whitelist', () => {
  // 目录声明的逐指标适配图表（前端插件契约 §9.1）再收窄：声明之外的不出现，顺序跟 format 白名单。
  assert.deepEqual(chartTypesForMetric('number', true, ['gauge', 'stat', 'progress']), ['stat', 'gauge', 'progress']);
  // 数据收窄与声明收窄叠加：计数类声明了仪表盘也不出（画不了百分比）。
  assert.deepEqual(chartTypesForMetric('number', false, ['gauge', 'stat']), ['stat']);
  // 离散版本序列声明不含面积图。
  assert.deepEqual(chartTypesForMetric('series', undefined, ['column', 'bar', 'line']), ['line', 'column', 'bar']);
  assert.deepEqual(chartTypesForMetric('distribution', undefined, ['pie']), ['pie']);
});

test('pie labels show the share of the total and the gauge keeps values above the total inside the arc', () => {
  // 分布项的 value 是数量：占比按各项之和折算（四舍五入），合计为 0 时给 0；样例数据（合计 100）折算后不变。
  assert.equal(metricSharePercent(130, 150), 87);
  assert.equal(metricSharePercent(20, 150), 13);
  assert.equal(metricSharePercent(38, 100), 38);
  assert.equal(metricSharePercent(0, 0), 0);
  // 仪表盘：指针按 value / total 停在弧上；比率超过 100%（计数比）时停在弧的末端，没有 total 时停在满格。
  assert.deepEqual(gaugeDatum(87, 100), { target: 87, total: 100, name: 'metric' });
  assert.deepEqual(gaugeDatum(150, 100), { target: 100, total: 100, name: 'metric' });
  assert.deepEqual(gaugeDatum(0, 100), { target: 0, total: 100, name: 'metric' });
  assert.deepEqual(gaugeDatum(12, null), { target: 12, total: 12, name: 'metric' });
  // 接线：饼 / 环图标签走占比（分布项不再被当成百分比直接显示）；仪表盘文字写真实的百分比，不随指针钳位。
  const gallery = source('OverviewPage.chartGallery.tsx');
  assert.match(
    gallery,
    /const gaugeRows = numberData \? gaugeDatum\(numberData\.value, numberData\.total\) : SAMPLE_GAUGE_DATA;/,
  );
  assert.match(
    gallery,
    /const gaugePercent = Math\.round\(numberData \? numberData\.value : SAMPLE_GAUGE_DATA\.target\);/,
  );
  assert.match(gallery, /textContent: \(\) => `\$\{gaugePercent\}%`,/);
  assert.match(
    gallery,
    /const shareTotal = distRows\s*\? distRows\.reduce\(\(sum, row\) => sum \+ Number\(row\.value\), 0\)\s*: 100;/,
  );
  assert.match(gallery, /return `\$\{datum\.label \?\? ''\} \$\{metricSharePercent\(Number\(datum\.value \?\? 0\), shareTotal\)\}%`;/);
});

test('the new selector copy stays symmetric across zh and en', () => {
  const zh = overviewCopy('zh').chartGallery;
  const en = overviewCopy('en').chartGallery;
  const keys = [
    'addButton',
    'dialogTitle',
    'confirm',
    'sourceLabel',
    'sourcePlaceholder',
    'sourceSystem',
    'sourceEmpty',
    'metricLabel',
    'metricsEmpty',
    'typeLabel',
    'styleLabel',
    'displayLabel',
    'preview',
    'previewEmptyTitle',
    'previewEmptyDesc',
    'metricLoadFailed',
    'metricUnavailable',
    'metricDataFailed',
  ] as const;
  for (const key of keys) {
    assert.equal(typeof zh[key], 'string');
    assert.equal(typeof en[key], 'string');
    assert.notEqual(zh[key], '');
    assert.notEqual(en[key], '');
  }
  assert.equal(zh.sourceSystem, '项目');
  assert.equal(en.sourceSystem, 'Project');
  assert.equal(zh.metricLabel, '指标');
  assert.equal(en.metricLabel, 'Metrics');
  assert.equal(zh.preview, '预览');
  assert.equal(en.preview, 'Preview');
  assert.deepEqual(Object.keys(zh.formats).sort(), Object.keys(en.formats).sort());
  for (const format of ['number', 'series', 'distribution'] as const) {
    assert.notEqual(zh.formats[format], '');
    assert.notEqual(en.formats[format], '');
  }
  // 分步向导的旧文案已随设计移除
  assert.equal('back' in zh, false);
  assert.equal('next' in zh, false);
  assert.equal('galleryAria' in zh, false);
  // 图表类型名沿用既有词典，双语都在
  for (const type of ['stat', 'line', 'area', 'column', 'bar', 'pie', 'donut', 'gauge', 'progress'] as const) {
    assert.notEqual(zh.types[type], '');
    assert.notEqual(en.types[type], '');
  }
});
