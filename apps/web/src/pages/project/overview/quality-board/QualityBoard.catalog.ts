/**
 * 项目层「质量指标看板」22 条内置指标目录与布局状态纯函数（零依赖，node --test 可直跑）。
 *
 * 指标名称、分组、定义、公式、单位与统计周期严格对齐《质量指标》表：
 * - 项目 (2)：#1 版本总数、#2 版本状态分布
 * - 需求 (4)：#3 需求总数、#4 每个版本的需求数、#5 需求覆盖率、#6 需求变更率
 * - 用例 (5)：#7 用例总数、#8 每个版本的用例数、#9 用例优先级分布、#10 用例评审覆盖率、#11 用例采纳率
 * - 接口自动化 (8)：#12 接口总数、#13 单接口用例总数、#14 平均每单接口用例数、#15 单接口用例覆盖率、
 *   #16 接口场景用例总数、#17 接口场景用例覆盖率、#18 单接口自动化执行通过率、#19 接口场景用例执行通过率
 * - UI自动化 (3)：#20 UI自动化用例总数、#21 UI自动化用例覆盖率、#22 UI自动化执行通过率
 *
 * 可视化策略（按统计周期区分）：
 * - 实时 / 每日（9 条）：Hero KPI 数字卡（7）、实时环形分布（1）、每日半圆仪表（1）
 * - 每版本（13 条）：全部按多版本横向展开为柱状图 / 折线图 / 堆叠柱状图 / 柱线组合图，
 *   并在每张柱/折线卡上支持一键切换「柱状 / 折线」。
 */

export type QualityCategory = 'project' | 'requirements' | 'test-cases' | 'api-testing' | 'ui-automation';

export type QualityVizKind =
  | 'hero-kpi'
  | 'ring'
  | 'arc'
  | 'meter'
  | 'bar-line'
  | 'donut'
  | 'stacked-bar'
  | 'version-bar'
  | 'version-line';

export type VersionChartMode = 'bar' | 'line';

export type QualityFetchMode =
  /** 实时 / 每日单次请求（不随版本拆开多条）。 */
  | 'single'
  /** 原生返回多版本 `format: 'series'`（#4、#8）。 */
  | 'series'
  /** 按每个版本分别取单值比率/均值（#5 #6 #10 #14 #15 #17 #18 #19 #21 #22）。 */
  | 'per-version-number'
  /** 按每个版本分别取分布构成（#9 用例优先级分布 → 堆叠柱状图）。 */
  | 'per-version-distribution';

export interface QualityMetricDef {
  readonly id: string;
  readonly index: number;
  readonly category: QualityCategory;
  readonly metricKey: string;
  readonly name: string;
  readonly nameEn: string;
  readonly definition: string;
  readonly definitionEn: string;
  readonly formula: string;
  readonly formulaEn: string;
  readonly unit: string;
  readonly period: string;
  readonly periodEn: string;
  readonly viz: QualityVizKind;
  readonly fetchMode: QualityFetchMode;
  /** 比率类指标是否「越低越健康」（例如需求变更率）。 */
  readonly invertTone?: boolean;
  /** 可选目标参考线值（百分比，如覆盖率 / 通过率 80，变更率 15）。 */
  readonly targetRef?: number;
  readonly defaultW: number;
  readonly defaultH: number;
  readonly minW: number;
  readonly minH: number;
}

export interface QualityCategoryMeta {
  readonly id: QualityCategory;
  readonly label: string;
  readonly labelEn: string;
}

export interface QualityBoardItem {
  id: string;
  w: number;
  h: number;
  /** 仅 `version-bar` / `version-line` 卡片有效：用户切换的展示形式（柱状 / 折线）。 */
  chartMode?: VersionChartMode;
}

export interface BoardVersionEntry {
  id: string;
  name: string;
  status?: string;
  createdAt?: string;
}

export interface VersionNumberPoint {
  versionId: string;
  label: string;
  status?: string;
  /** 数值；`null` 表示该版本暂无分母/待统计（避免误导画成 0）。 */
  value: number | null;
  total: number | null;
}

export interface VersionDistItem {
  label: string;
  labelEn?: string;
  value: number;
}

export interface VersionDistPoint {
  versionId: string;
  label: string;
  status?: string;
  items: VersionDistItem[];
}

export const BOARD_COLS = 12;
export const BOARD_MAX_H = 4;
export const DEFAULT_VERSION_WINDOW = 8;

export const QUALITY_CATEGORIES: readonly QualityCategoryMeta[] = [
  { id: 'project', label: '项目', labelEn: 'Project' },
  { id: 'requirements', label: '需求', labelEn: 'Requirements' },
  { id: 'test-cases', label: '用例', labelEn: 'Test Cases' },
  { id: 'api-testing', label: '接口自动化', labelEn: 'API Testing' },
  { id: 'ui-automation', label: 'UI自动化', labelEn: 'UI Automation' },
];

/**
 * 22 条质量指标的默认排布（12 列网格，逐行恰好铺满 12 列）：
 * - 行 1 (h=1): 实时核心总量 #1 #3 #7 #12 (3×4)
 * - 行 2 (h=1): 实时自动化总量 #13 #16 #20 (4×3)
 * - 行 3 (h=2): 实时状态 & 每日采纳率 #2 版本状态分布 (6) + #11 用例采纳率 (6)
 * - 行 4 (h=2): 每版本规模趋势 #4 每个版本的需求数 (6) + #8 每个版本的用例数 (6)
 * - 行 5 (h=2): 每版本构成 & 均值 #9 用例优先级分布 (8, 堆叠柱) + #14 平均每单接口用例数 (4, 柱)
 * - 行 6 (h=2): 每版本需求质量 #5 需求覆盖率 (6, 折线) + #6 需求变更率 (6, 折线)
 * - 行 7 (h=2): 每版本评审/单接口覆盖 #10 用例评审覆盖率 (6, 柱) + #15 单接口用例覆盖率 (6, 柱)
 * - 行 8 (h=2): 每版本自动化覆盖 #17 接口场景用例覆盖率 (6, 柱) + #21 UI自动化用例覆盖率 (6, 柱)
 * - 行 9 (h=2): 每版本执行通过率 #18 单接口 (4, 折线) + #19 接口场景 (4, 折线) + #22 UI自动化 (4, 折线)
 */
export const QUALITY_METRICS: readonly QualityMetricDef[] = [
  // Row 1: 实时核心总量 (4 × 3 = 12)
  {
    id: 'versions-total',
    index: 1,
    category: 'project',
    metricKey: 'system:versions-total',
    name: '版本总数',
    nameEn: 'Total Versions',
    definition: '当前项目下的全部版本数量。',
    definitionEn: 'Total number of versions in this project.',
    formula: '项目版本个数',
    formulaEn: 'Count of project versions',
    unit: '个',
    period: '实时',
    periodEn: 'Live',
    viz: 'hero-kpi',
    fetchMode: 'single',
    defaultW: 3,
    defaultH: 1,
    minW: 2,
    minH: 1,
  },
  {
    id: 'requirements-total',
    index: 3,
    category: 'requirements',
    metricKey: 'plugin:com.wharttest.requirements:requirements-total',
    name: '需求总数',
    nameEn: 'Total Requirements',
    definition: '全部版本下未删除的需求条目总数。',
    definitionEn: 'Active (non-deleted) requirements across all versions.',
    formula: '未删除所有需求数（全部版本）',
    formulaEn: 'Non-deleted requirements (all versions)',
    unit: '个',
    period: '实时',
    periodEn: 'Live',
    viz: 'hero-kpi',
    fetchMode: 'single',
    defaultW: 3,
    defaultH: 1,
    minW: 2,
    minH: 1,
  },
  {
    id: 'cases-total',
    index: 7,
    category: 'test-cases',
    metricKey: 'plugin:com.wharttest.test-cases:cases-total',
    name: '用例总数',
    nameEn: 'Total Test Cases',
    definition: '全部版本下的功能测试用例总数。',
    definitionEn: 'Total functional test cases across all versions.',
    formula: '所有用例总数（全部版本）',
    formulaEn: 'All test cases (all versions)',
    unit: '个',
    period: '实时',
    periodEn: 'Live',
    viz: 'hero-kpi',
    fetchMode: 'single',
    defaultW: 3,
    defaultH: 1,
    minW: 2,
    minH: 1,
  },
  {
    id: 'apis-total',
    index: 12,
    category: 'api-testing',
    metricKey: 'plugin:com.wharttest.api-testing:apis-total',
    name: '接口总数',
    nameEn: 'Total APIs',
    definition: '项目已录入的接口定义总数。',
    definitionEn: 'Total registered API definitions.',
    formula: '接口总数',
    formulaEn: 'Count of APIs',
    unit: '个',
    period: '实时',
    periodEn: 'Live',
    viz: 'hero-kpi',
    fetchMode: 'single',
    defaultW: 3,
    defaultH: 1,
    minW: 2,
    minH: 1,
  },
  // Row 2: 实时自动化总量 (3 × 4 = 12)
  {
    id: 'api-cases-single-total',
    index: 13,
    category: 'api-testing',
    metricKey: 'plugin:com.wharttest.api-testing:api-cases-single-total',
    name: '单接口用例总数',
    nameEn: 'Single-API Cases',
    definition: '单接口层面的自动化测试用例总数。',
    definitionEn: 'Total single-endpoint API test cases.',
    formula: '单接口用例总数',
    formulaEn: 'Count of single-API cases',
    unit: '个',
    period: '实时',
    periodEn: 'Live',
    viz: 'hero-kpi',
    fetchMode: 'single',
    defaultW: 4,
    defaultH: 1,
    minW: 2,
    minH: 1,
  },
  {
    id: 'api-cases-scenario-total',
    index: 16,
    category: 'api-testing',
    metricKey: 'plugin:com.wharttest.api-testing:api-cases-scenario-total',
    name: '接口场景用例总数',
    nameEn: 'API Scenario Cases',
    definition: '多步骤接口场景编排用例总数。',
    definitionEn: 'Total multi-step API scenario cases.',
    formula: '接口场景用例总数',
    formulaEn: 'Count of API scenario cases',
    unit: '个',
    period: '实时',
    periodEn: 'Live',
    viz: 'hero-kpi',
    fetchMode: 'single',
    defaultW: 4,
    defaultH: 1,
    minW: 2,
    minH: 1,
  },
  {
    id: 'ui-cases-total',
    index: 20,
    category: 'ui-automation',
    metricKey: 'plugin:com.wharttest.ui-automation:cases-total',
    name: 'UI自动化用例总数',
    nameEn: 'UI Auto Cases',
    definition: 'UI 自动化层面的测试用例总数。',
    definitionEn: 'Total UI automation test cases.',
    formula: 'UI自动化用例总数',
    formulaEn: 'Count of UI automation cases',
    unit: '个',
    period: '实时',
    periodEn: 'Live',
    viz: 'hero-kpi',
    fetchMode: 'single',
    defaultW: 4,
    defaultH: 1,
    minW: 2,
    minH: 1,
  },
  // Row 3: 实时分布 & 每日采纳率 (6 + 6 = 12)
  {
    id: 'versions-by-status',
    index: 2,
    category: 'project',
    metricKey: 'system:versions-by-status',
    name: '版本状态分布',
    nameEn: 'Versions by Status',
    definition: '按版本生命周期状态统计分布情况。',
    definitionEn: 'Distribution of versions across lifecycle statuses.',
    formula: '按 进行中 / 已锁定 / 已发布 / 已归档 分别计数',
    formulaEn: 'Grouped count: Active / Locked / Released / Archived',
    unit: '个',
    period: '实时',
    periodEn: 'Live',
    viz: 'donut',
    fetchMode: 'single',
    defaultW: 6,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  {
    id: 'case-adoption-rate',
    index: 11,
    category: 'test-cases',
    metricKey: 'plugin:com.wharttest.test-cases:case-adoption-rate',
    name: '用例采纳率',
    nameEn: 'AI Case Adoption Rate',
    definition: 'AI 生成用例中被人工一次评审通过采纳的比例，衡量 AI 用例实际价值。',
    definitionEn: 'Share of AI-generated cases accepted on first human review.',
    formula: '一次评审通过的 AI 生成用例数 ÷ AI 生成用例总数 × 100%',
    formulaEn: 'First-pass accepted AI cases ÷ Total AI cases × 100%',
    unit: '%',
    period: '每日',
    periodEn: 'Daily',
    viz: 'arc',
    fetchMode: 'single',
    defaultW: 6,
    defaultH: 2,
    minW: 3,
    minH: 2,
  },
  // Row 4: 每版本规模趋势（原生 series，柱+折线组合图，6 + 6 = 12）
  {
    id: 'requirements-by-version',
    index: 4,
    category: 'requirements',
    metricKey: 'plugin:com.wharttest.requirements:requirements-by-version',
    name: '每个版本的需求数',
    nameEn: 'Requirements / Version',
    definition: '各版本沉淀的需求条目规模与演进趋势。',
    definitionEn: 'Requirement count and trend across project versions.',
    formula: '每个版本的需求数',
    formulaEn: 'Requirement count per version',
    unit: '个',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'bar-line',
    fetchMode: 'series',
    defaultW: 6,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  {
    id: 'cases-by-version',
    index: 8,
    category: 'test-cases',
    metricKey: 'plugin:com.wharttest.test-cases:cases-by-version',
    name: '每个版本的用例数',
    nameEn: 'Cases / Version',
    definition: '各版本功能测试用例的规模与演进趋势。',
    definitionEn: 'Test case count and trend across project versions.',
    formula: '每个版本的用例数',
    formulaEn: 'Test case count per version',
    unit: '个',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'bar-line',
    fetchMode: 'series',
    defaultW: 6,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  // Row 5: 每版本优先级构成（堆叠柱状图）+ 每版本平均每单接口用例数（柱状图）(8 + 4 = 12)
  {
    id: 'cases-by-priority',
    index: 9,
    category: 'test-cases',
    metricKey: 'plugin:com.wharttest.test-cases:cases-by-priority',
    name: '用例优先级分布',
    nameEn: 'Cases by Priority',
    definition: '对比各版本 P0 / P1 / P2 优先级用例构成变化。',
    definitionEn: 'Stacked P0 / P1 / P2 test case distribution across versions.',
    formula: '按版本分别统计 P0 / P1 / P2 用例数',
    formulaEn: 'Grouped count per version: P0 / P1 / P2',
    unit: '个',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'stacked-bar',
    fetchMode: 'per-version-distribution',
    defaultW: 8,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  {
    id: 'api-cases-per-api',
    index: 14,
    category: 'api-testing',
    metricKey: 'plugin:com.wharttest.api-testing:api-cases-per-api',
    name: '平均每单接口用例数',
    nameEn: 'Avg Cases / API',
    definition: '各版本平均每个接口对应的单接口用例数量对比。',
    definitionEn: 'Average single-API test cases per endpoint across versions.',
    formula: '接口用例数 ÷ 接口总数',
    formulaEn: 'API cases ÷ Total APIs',
    unit: '个',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'version-bar',
    fetchMode: 'per-version-number',
    defaultW: 4,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  // Row 6: 每版本需求质量趋势（默认折线图，可切柱状图，6 + 6 = 12）
  {
    id: 'requirement-coverage',
    index: 5,
    category: 'requirements',
    metricKey: 'plugin:com.wharttest.test-cases:requirement-coverage',
    name: '需求覆盖率',
    nameEn: 'Requirement Coverage',
    definition: '跟踪各版本已有用例的需求占比变化，衡量需求用例设计的覆盖完整度。',
    definitionEn: 'Share of requirements covered by test cases per version.',
    formula: '已存在用例的需求点 ÷ 需求点总数 × 100%',
    formulaEn: 'Covered requirements ÷ Total requirements × 100%',
    unit: '%',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'version-line',
    fetchMode: 'per-version-number',
    targetRef: 80,
    defaultW: 6,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  {
    id: 'requirement-change-rate',
    index: 6,
    category: 'requirements',
    metricKey: 'plugin:com.wharttest.requirements:requirement-change-rate',
    name: '需求变更率',
    nameEn: 'Requirement Change Rate',
    definition: '跟踪各版本发生变更（新增/删除/修改）的需求占比，反映需求稳定性。',
    definitionEn: 'Share of requirements modified/added/deleted per version.',
    formula: '变更需求数 ÷ 需求总数 × 100%',
    formulaEn: 'Changed requirements ÷ Total requirements × 100%',
    unit: '%',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'version-line',
    fetchMode: 'per-version-number',
    invertTone: true,
    targetRef: 15,
    defaultW: 6,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  // Row 7: 每版本评审 & 单接口覆盖（默认柱状图，可切折线图，6 + 6 = 12）
  {
    id: 'case-review-coverage',
    index: 10,
    category: 'test-cases',
    metricKey: 'plugin:com.wharttest.test-cases:case-review-coverage',
    name: '用例评审覆盖率',
    nameEn: 'Case Review Coverage',
    definition: '对比各版本经过人工评审的用例占比。',
    definitionEn: 'Share of test cases reviewed by a human per version.',
    formula: '已评审用例数 ÷ 用例总数 × 100%',
    formulaEn: 'Reviewed cases ÷ Total cases × 100%',
    unit: '%',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'version-bar',
    fetchMode: 'per-version-number',
    targetRef: 80,
    defaultW: 6,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  {
    id: 'api-single-case-coverage',
    index: 15,
    category: 'api-testing',
    metricKey: 'plugin:com.wharttest.api-testing:api-single-case-coverage',
    name: '单接口用例覆盖率',
    nameEn: 'Single-API Coverage',
    definition: '对比各版本已有单接口用例覆盖的接口占比。',
    definitionEn: 'Share of APIs with single-API test cases per version.',
    formula: '已有单接口用例的接口数 ÷ 接口总数 × 100%',
    formulaEn: 'Covered APIs ÷ Total APIs × 100%',
    unit: '%',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'version-bar',
    fetchMode: 'per-version-number',
    targetRef: 80,
    defaultW: 6,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  // Row 8: 每版本场景 & UI 自动化覆盖（默认柱状图，可切折线图，6 + 6 = 12）
  {
    id: 'api-automation-coverage',
    index: 17,
    category: 'api-testing',
    metricKey: 'plugin:com.wharttest.api-testing:api-automation-coverage',
    name: '接口场景用例覆盖率',
    nameEn: 'API Auto Coverage',
    definition: '对比各版本接口自动化用例占功能用例的比例，衡量接口层自动化建设程度。',
    definitionEn: 'API automation cases relative to functional cases per version.',
    formula: '接口自动化用例数 ÷ 功能用例总数 × 100%',
    formulaEn: 'API auto cases ÷ Functional cases × 100%',
    unit: '%',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'version-bar',
    fetchMode: 'per-version-number',
    targetRef: 80,
    defaultW: 6,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  {
    id: 'ui-automation-coverage',
    index: 21,
    category: 'ui-automation',
    metricKey: 'plugin:com.wharttest.ui-automation:ui-automation-coverage',
    name: 'UI自动化用例覆盖率',
    nameEn: 'UI Auto Coverage',
    definition: '对比各版本 UI 自动化用例占功能用例的比例，衡量 UI 层自动化建设程度。',
    definitionEn: 'UI automation cases relative to functional cases per version.',
    formula: 'UI自动化用例数 ÷ 功能用例总数 × 100%',
    formulaEn: 'UI auto cases ÷ Functional cases × 100%',
    unit: '%',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'version-bar',
    fetchMode: 'per-version-number',
    targetRef: 80,
    defaultW: 6,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  // Row 9: 每版本自动化执行通过率（默认折线图，可切柱状图，4 × 3 = 12）
  {
    id: 'api-single-run-pass-rate',
    index: 18,
    category: 'api-testing',
    metricKey: 'plugin:com.wharttest.api-testing:api-single-run-pass-rate',
    name: '单接口自动化执行通过率',
    nameEn: 'Single-API Pass Rate',
    definition: '跟踪各版本单接口自动化执行通过率，反映脚本稳定性与被测质量。',
    definitionEn: 'Pass rate of single-API automated executions per version.',
    formula: '单接口通过数 ÷ 已执行数 × 100%',
    formulaEn: 'Passed ÷ Executed × 100%',
    unit: '%',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'version-line',
    fetchMode: 'per-version-number',
    targetRef: 80,
    defaultW: 4,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  {
    id: 'api-scenario-run-pass-rate',
    index: 19,
    category: 'api-testing',
    metricKey: 'plugin:com.wharttest.api-testing:api-scenario-run-pass-rate',
    name: '接口场景用例执行通过率',
    nameEn: 'API Scenario Pass Rate',
    definition: '跟踪各版本接口场景自动化执行通过率，反映业务链路稳定性。',
    definitionEn: 'Pass rate of API scenario automated executions per version.',
    formula: '场景通过数 ÷ 已执行数 × 100%',
    formulaEn: 'Passed ÷ Executed × 100%',
    unit: '%',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'version-line',
    fetchMode: 'per-version-number',
    targetRef: 80,
    defaultW: 4,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
  {
    id: 'ui-run-pass-rate',
    index: 22,
    category: 'ui-automation',
    metricKey: 'plugin:com.wharttest.ui-automation:ui-run-pass-rate',
    name: 'UI自动化执行通过率',
    nameEn: 'UI Auto Pass Rate',
    definition: '跟踪各版本 UI 自动化执行通过率，反映端到端流程稳定性与被测质量。',
    definitionEn: 'Pass rate of UI automated executions per version.',
    formula: 'UI通过数 ÷ 已执行数 × 100%',
    formulaEn: 'Passed ÷ Executed × 100%',
    unit: '%',
    period: '每版本',
    periodEn: 'Per version',
    viz: 'version-line',
    fetchMode: 'per-version-number',
    targetRef: 80,
    defaultW: 4,
    defaultH: 2,
    minW: 4,
    minH: 2,
  },
];

export const QUALITY_METRIC_BY_ID: ReadonlyMap<string, QualityMetricDef> = new Map(
  QUALITY_METRICS.map((m) => [m.id, m]),
);

export function isToggleableVersionChart(def: QualityMetricDef): boolean {
  return def.viz === 'version-bar' || def.viz === 'version-line';
}

export function effectiveChartMode(def: QualityMetricDef, override?: VersionChartMode): VersionChartMode {
  if (override === 'bar' || override === 'line') return override;
  return def.viz === 'version-line' ? 'line' : 'bar';
}

export function defaultBoardItems(): QualityBoardItem[] {
  return QUALITY_METRICS.map((m) => ({ id: m.id, w: m.defaultW, h: m.defaultH }));
}

/**
 * 单独筛选某个模块时，按 12 列网格逐行铺满（避免沿用「全部」跨模块宽度导致右侧留白参差不齐）。
 * 切换回「全部」或进入编辑态时仍使用用户自定义的排序与尺寸。
 */
const CATEGORY_FILTER_SPANS: Readonly<Record<string, { w: number; h: number }>> = {
  // 项目 (2)：4 + 8 = 12
  'versions-total': { w: 4, h: 2 },
  'versions-by-status': { w: 8, h: 2 },
  // 需求 (4)：(3 + 9 = 12) + (6 + 6 = 12)
  'requirements-total': { w: 3, h: 2 },
  'requirements-by-version': { w: 9, h: 2 },
  'requirement-coverage': { w: 6, h: 2 },
  'requirement-change-rate': { w: 6, h: 2 },
  // 用例 (5)：(3 + 3 + 6 = 12) + (6 + 6 = 12)
  'cases-total': { w: 3, h: 2 },
  'case-adoption-rate': { w: 3, h: 2 },
  'cases-by-version': { w: 6, h: 2 },
  'cases-by-priority': { w: 6, h: 2 },
  'case-review-coverage': { w: 6, h: 2 },
  // 接口自动化 (8)：(4 + 4 + 4 = 12) + (4 + 4 + 4 = 12) + (6 + 6 = 12)
  'apis-total': { w: 4, h: 1 },
  'api-cases-single-total': { w: 4, h: 1 },
  'api-cases-scenario-total': { w: 4, h: 1 },
  'api-cases-per-api': { w: 4, h: 2 },
  'api-single-case-coverage': { w: 4, h: 2 },
  'api-automation-coverage': { w: 4, h: 2 },
  'api-single-run-pass-rate': { w: 6, h: 2 },
  'api-scenario-run-pass-rate': { w: 6, h: 2 },
  // UI自动化 (3)：2 + 5 + 5 = 12（单行铺满）
  'ui-cases-total': { w: 2, h: 2 },
  'ui-automation-coverage': { w: 5, h: 2 },
  'ui-run-pass-rate': { w: 5, h: 2 },
};

export function displayBoardSpan(
  item: QualityBoardItem,
  filter: QualityCategory | 'all',
  editing: boolean,
): { w: number; h: number } {
  if (filter === 'all' || editing) {
    return { w: item.w, h: item.h };
  }
  return CATEGORY_FILTER_SPANS[item.id] ?? { w: item.w, h: item.h };
}

export function clampBoardSize(
  def: QualityMetricDef,
  w: number,
  h: number,
): { w: number; h: number } {
  return {
    w: Math.min(BOARD_COLS, Math.max(def.minW, Math.round(w))),
    h: Math.min(BOARD_MAX_H, Math.max(def.minH, Math.round(h))),
  };
}

/** 合并已存的排序、尺寸与柱/折线切换偏好（丢弃未知 ID，补齐新增指标，钳制尺寸）。 */
export function normalizeBoardItems(saved: unknown): QualityBoardItem[] {
  const result: QualityBoardItem[] = [];
  const seen = new Set<string>();
  if (Array.isArray(saved)) {
    for (const raw of saved) {
      if (!raw || typeof raw !== 'object') continue;
      const rec = raw as Record<string, unknown>;
      const id = typeof rec.id === 'string' ? rec.id : '';
      const def = QUALITY_METRIC_BY_ID.get(id);
      if (!def || seen.has(id)) continue;
      const w = typeof rec.w === 'number' && Number.isFinite(rec.w) ? rec.w : def.defaultW;
      const h = typeof rec.h === 'number' && Number.isFinite(rec.h) ? rec.h : def.defaultH;
      const clamped = clampBoardSize(def, w, h);
      const chartMode =
        isToggleableVersionChart(def) && (rec.chartMode === 'bar' || rec.chartMode === 'line')
          ? rec.chartMode
          : undefined;
      seen.add(id);
      result.push(chartMode ? { id, ...clamped, chartMode } : { id, ...clamped });
    }
  }
  for (const def of QUALITY_METRICS) {
    if (!seen.has(def.id)) {
      result.push({ id: def.id, w: def.defaultW, h: def.defaultH });
    }
  }
  return result;
}

/** 拖拽排序：把 `fromId` 挪到 `toId` 的位置（保序重排，不原地改数组）。 */
export function reorderBoardItems(
  items: readonly QualityBoardItem[],
  fromId: string,
  toId: string,
): QualityBoardItem[] {
  if (fromId === toId) return [...items];
  const fromIdx = items.findIndex((i) => i.id === fromId);
  const toIdx = items.findIndex((i) => i.id === toId);
  if (fromIdx < 0 || toIdx < 0) return [...items];
  const next = [...items];
  const [moved] = next.splice(fromIdx, 1);
  next.splice(toIdx, 0, moved);
  return next;
}

export function resizeBoardItem(
  items: readonly QualityBoardItem[],
  id: string,
  w: number,
  h: number,
): QualityBoardItem[] {
  const def = QUALITY_METRIC_BY_ID.get(id);
  if (!def) return [...items];
  const clamped = clampBoardSize(def, w, h);
  return items.map((item) => (item.id === id ? { ...item, ...clamped } : item));
}

export function setBoardItemChartMode(
  items: readonly QualityBoardItem[],
  id: string,
  mode: VersionChartMode,
): QualityBoardItem[] {
  const def = QUALITY_METRIC_BY_ID.get(id);
  if (!def || !isToggleableVersionChart(def)) return [...items];
  const defaultMode: VersionChartMode = def.viz === 'version-line' ? 'line' : 'bar';
  return items.map((item) => {
    if (item.id !== id) return item;
    if (mode === defaultMode) {
      const { chartMode: _removed, ...rest } = item;
      return rest;
    }
    return { ...item, chartMode: mode };
  });
}

export function isDefaultBoardLayout(items: readonly QualityBoardItem[]): boolean {
  const defaults = defaultBoardItems();
  if (items.length !== defaults.length) return false;
  return items.every(
    (item, i) =>
      item.id === defaults[i].id &&
      item.w === defaults[i].w &&
      item.h === defaults[i].h &&
      item.chartMode === undefined,
  );
}

/**
 * 选取多版本趋势窗口：按创建时间正序（旧 → 新），最多保留 `maxCount` 个最近版本；
 * 若顶栏选中的 `selectedVersionId` 落在窗口外，替换掉最早的未选中版本以确保始终可见。
 */
export function selectBoardVersions<T extends BoardVersionEntry>(
  versions: readonly T[],
  selectedVersionId: string | null,
  maxCount = DEFAULT_VERSION_WINDOW,
): T[] {
  if (versions.length === 0 || maxCount <= 0) return [];
  const sorted = [...versions].sort((a, b) => {
    const ta = a.createdAt ? Date.parse(a.createdAt) : NaN;
    const tb = b.createdAt ? Date.parse(b.createdAt) : NaN;
    if (Number.isFinite(ta) && Number.isFinite(tb) && ta !== tb) return ta - tb;
    return a.name.localeCompare(b.name, 'zh-CN', { numeric: true });
  });
  if (sorted.length <= maxCount) return sorted;
  const tail = sorted.slice(-maxCount);
  if (!selectedVersionId || tail.some((v) => v.id === selectedVersionId)) return tail;
  const picked = sorted.find((v) => v.id === selectedVersionId);
  if (!picked) return tail;
  const next = [picked, ...tail.slice(1)];
  return next.sort((a, b) => {
    const ta = a.createdAt ? Date.parse(a.createdAt) : NaN;
    const tb = b.createdAt ? Date.parse(b.createdAt) : NaN;
    if (Number.isFinite(ta) && Number.isFinite(tb) && ta !== tb) return ta - tb;
    return a.name.localeCompare(b.name, 'zh-CN', { numeric: true });
  });
}

/** 比率健康色调（语义名，对应 CSS `.is-tone-*`）。 */
export type HealthTone = 'good' | 'warn' | 'bad' | 'neutral';

export function ratioTone(value: number | null, invert = false): HealthTone {
  if (value === null || !Number.isFinite(value)) return 'neutral';
  if (invert) {
    if (value <= 15) return 'good';
    if (value <= 35) return 'warn';
    return 'bad';
  }
  if (value >= 80) return 'good';
  if (value >= 50) return 'warn';
  return 'bad';
}

/** 为多版本折线/柱状图计算焦点版本数值、与上一有效版本的差值及坐标轴上限。 */
export function summarizeVersionSeries(
  points: readonly VersionNumberPoint[],
  focusVersionId: string | null,
  unit: string,
): {
  focusedIdx: number;
  focusedValue: number | null;
  focusedLabel: string;
  delta: number | null;
  yMax: number;
} {
  let focusedIdx = -1;
  if (focusVersionId) {
    focusedIdx = points.findIndex((p) => p.versionId === focusVersionId);
  }
  if (focusedIdx < 0) {
    for (let i = points.length - 1; i >= 0; i -= 1) {
      if (points[i].value !== null) {
        focusedIdx = i;
        break;
      }
    }
  }
  if (focusedIdx < 0 && points.length > 0) focusedIdx = points.length - 1;

  const focused = focusedIdx >= 0 ? points[focusedIdx] : null;
  const focusedValue = focused?.value ?? null;
  let delta: number | null = null;
  if (focusedIdx > 0 && focusedValue !== null) {
    for (let i = focusedIdx - 1; i >= 0; i -= 1) {
      const prevVal = points[i].value;
      if (prevVal !== null) {
        delta = Number((focusedValue - prevVal).toFixed(1));
        break;
      }
    }
  }

  const maxVal = points.reduce((m, p) => Math.max(m, p.value ?? 0), 0);
  let yMax = 100;
  if (unit === '%') {
    yMax = maxVal <= 100 ? 100 : Math.ceil(maxVal / 20) * 20;
  } else {
    yMax = maxVal <= 0 ? 4 : maxVal <= 4 ? Math.ceil(maxVal + 1) : Math.ceil(maxVal * 1.2);
  }

  return {
    focusedIdx,
    focusedValue,
    focusedLabel: focused?.label ?? '',
    delta,
    yMax,
  };
}

const STORAGE_PREFIX = 'wharttest.qualityBoard.v2:';

export function loadBoardLayout(projectId: string | null): QualityBoardItem[] {
  if (!projectId || typeof window === 'undefined' || !window.localStorage) {
    return defaultBoardItems();
  }
  try {
    const raw = window.localStorage.getItem(`${STORAGE_PREFIX}${projectId}`);
    if (!raw) return defaultBoardItems();
    const parsed = JSON.parse(raw) as { v?: number; items?: unknown };
    if (!parsed || parsed.v !== 2) return defaultBoardItems();
    return normalizeBoardItems(parsed.items);
  } catch {
    return defaultBoardItems();
  }
}

export function saveBoardLayout(projectId: string | null, items: readonly QualityBoardItem[]): void {
  if (!projectId || typeof window === 'undefined' || !window.localStorage) return;
  try {
    window.localStorage.setItem(
      `${STORAGE_PREFIX}${projectId}`,
      JSON.stringify({ v: 2, items }),
    );
  } catch {
    // 隐私模式或配额满时静默忽略
  }
}
