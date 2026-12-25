/**
 * 项目概览页（/app/projects/:projectId/overview）：底座提供一张**自由网格**——12 列、方形格子（行高 = 实测列宽）的画布上，
 * 每张卡片有自己的格子位置与跨格数（`{x, y, w, h}`），底座两卡（版本 / 代码仓库）与图表卡在同一画布上混排。
 * 数据分两层（2026-12-21 起）：**卡片集合**（有哪些卡：底座两卡恒在 + 图表卡定义）是项目级共享文档，
 * 按项目存一行，添加 / 删除图表卡要求 `project.overview.manage`（服务端强校验；前端按 composition 下发的
 * 同一能力位显隐入口）；**摆放偏好**（位置 / 尺寸 / 隐藏）按用户存服务端。位置完全由用户摆放，但**卡片不允许重叠**：
 * 拖动 / 缩放撞到别的卡片时，对方按阅读顺序向下让到最近的空行（`settleAround`）；指针手势里每次落格都从手势起点重算，
 * 拖开 / 缩回时对方会回到原位。
 *
 * - 两种状态（规则都是纯函数，在 OverviewPage.layout.ts）：**查看态**（默认）卡片干净展示、没有任何操作按钮，页头一个「自定义」；
 *   **自定义态**栅格里只有可见卡片，每张显示拖动手柄、缩放手柄（右 / 下 / 右下角）与隐藏（图表卡且有管理权时另有删除）；
 *   **画布显示底座的格子线**（淡虚线、向下方渐隐），下方多留几行空白画布供拖放；隐藏的卡片列在工具条「添加卡片」的浮层里
 *   （OverviewPage.addCards.tsx），添加即落到第一个空位。
 *   页头变成「添加卡片」「添加图表组件」「恢复默认」「取消」「完成」（「添加图表组件」只有卡片集合管理权才显示）。
 *   自定义态里的改动只改本地草稿；「完成」PUT 一次并回查看态，失败留在自定义态并提示；「取消」丢掉草稿。
 *   查看态显示的始终是服务端最后一次确认的那份，所以什么都不用回滚。
 *   点「完成」后进入**保存中**（LayoutState.saving）：卡片操作与工具条全部禁用、按钮显示「保存中…」，这期间的编辑动作在 reducer 里一律忽略。
 *   卡片集合的添加 / 删除不走草稿：添加图表组件弹框确认 / 删除确认框后立即 PUT `/overview/cards`（乐观锁，冲突刷新重试），
 *   成功后才进画布（新卡落到第一个空位）——它对全员即时生效，与个人的摆放保存是两份资源。
 * - **图表卡由基座统一绘制**（OverviewPage.chartGallery.tsx）：工具条「添加图表组件」打开一个预览与配置并排的弹窗——
 *   选数据来源（系统与有指标的插件，目录来自 GET …/overview/metrics）→ 勾选该来源的指标（按自己的数据格式列可用类型）
 *   → 选图表类型与调样式，左侧按所选指标实时预览；
 *   卡片正文按它的 `metric` 从 GET …/overview/metrics/data 取真实数据——目录与取数都在页面级缓存
 *   （目录按项目一次；数据按「指标 × 版本范围」，隐藏的卡不取数、隐藏再显示用回缓存，版本切换重取）。
 *   旧存档里不带 `metric` 的图表卡照旧渲染固定样例；被管理员删掉 / 已下线插件卡的遗留 id 在合并规则里丢弃（layout.ts）。
 * - 网格列数随窗口（1180 / 860 断点 = 12 / 2 / 1 列）：保存的坐标以 12 列画布为基准；标准画布上格子是正方形，
 *   行高按栅格实测列宽写进 `--ov-row-h`；窄屏只改变**显示**（按阅读顺序重新打包、固定行高），
 *   拖动 / 缩放在窄屏里不可用（工具条给一句说明），隐藏 / 添加 / 恢复默认 / 保存照常。
 * - 动效（OverviewPage.motion.ts 的 useGridMotion，几何在 OverviewPage.geom.ts）：隐藏 / 添加 / 换位 / 缩放都是一次布局变化 +
 *   FLIP 过渡（卡片从旧位置 / 旧尺寸滑到新的，只动 transform）；隐藏的卡片按最后的格子留在栅格里淡出（ghost，整张 inert：
 *   aria-hidden 只管无障碍树，里面的按钮不能再聚焦），过渡完卸掉。焦点原本在被隐藏的卡里时（「隐藏」是键盘触发的时候）
 *   提交后交给下一张可见卡片（focusAfterHide）的第一个可用按钮，没有下一张就交给「添加卡片」；不在就不用管。
 *   拖动是指针事件的小组件式：按下手柄（或卡上按住不动）拿起、跟指针走，左上角吸附到最近的格子（草稿实时更新，
 *   拖着的卡片始终停在指针下），松手落格；缩放手柄按下即开始，宽高按格子吸附、不小于卡片的最小尺寸。
 *   手柄还是键盘替代：方向键移动一格、Shift+方向键缩放。
 * - 卡片尺寸：最小尺寸由卡片定义（底座卡写死 1×1，图表卡 2×2），最大尺寸与宽高比不限制
 *   （宽度不超过画布列数）；新卡片按默认尺寸落到第一个空位。
 * - 卡片的数据在页面级（useCardData）：隐藏再显示直接出内容——不重新请求、不出骨架。
 * - 摆放偏好 `{items: [{id, x, y, w, h}], hidden}`（docs/项目配置规范.md §11）。合并规则见 layout.ts；这里只接线：挂载时
 *   GET 布局与卡片集合各一次。**两份都落定前不渲染任何卡片**：否则会先按默认布局渲染全部卡片（已隐藏的也带着加载骨架出现），
 *   等响应回来再摘掉——隐藏的卡片因此不挂载、不取数。GET 失败回落默认值照常显示。
 * - `project.page.tab` 在页底；contextData 只带范围键（不传权限 / 角色，C1）。
 */
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
  type RefObject,
} from 'react';
import { routeLabel, shellCopy } from '../../../host/i18n';
import { AppDialog } from '../../../host/AppDialog';
import { useComposition } from '../../../host/CompositionProvider';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { Slot } from '../../../host/SlotRenderer';
import { useTheme } from '../../../host/ThemeProvider';
import { ToastHost, useToasts } from '../../../host/Toast';
import { useCurrentVersion } from '../../../host/versionContext';
import { projectModuleLabel } from '../../../projectRouteMeta';
import { configErrorMessage, configErrorCode } from '../shared/configErrors';
import { overviewApi } from '../shared/overview.api';
import type {
  OverviewCardSet,
  OverviewChartConfig,
  OverviewMetricData,
  OverviewMetricMeta,
  OverviewMetricsMeta,
  OverviewSummary,
} from '../shared/types';
import { AddCardsPanel } from './OverviewPage.addCards';
import { ChartGalleryPanel, OverviewChartCard, type ChartCardState } from './OverviewPage.chartGallery';
import {
  CardShell,
  ReposCard,
  VersionsCard,
  type SummaryState,
} from './OverviewPage.cards';
import { overviewCopy } from './OverviewPage.copy';
import { FLIP_MS, type Box } from './OverviewPage.geom';
import {
  addableCards,
  chartCards,
  arrange,
  BASE_CARDS,
  BASE_IDS,
  CANVAS_COLS,
  columnsFor,
  committedLayout,
  focusAfterHide,
  isDefaultLayout,
  LAYOUT_INITIAL,
  layoutToSave,
  reduceLayout,
  shownLayout,
  visibleItems,
  type CardDef,
  type Placement,
} from './OverviewPage.layout';
import { cardBox, findCard, useGridMotion } from './OverviewPage.motion';
import { QualityBoard } from './quality-board/QualityBoard';
import './OverviewPage.css';
import { Button } from 'antd';
import { ChartPie, LayoutGrid, RotateCcw, X } from 'lucide-react';
import { AppCheckMark } from '../../../components';


/** 本页的模块 id（= 项目路由 id）：标题、data-page 与插槽 contextData 都以它为准。 */
const moduleId = 'project-overview';

/**
 * 窗口宽度 → 画布列数（`columnsFor`，与 CSS 的 1180 / 860 断点是同一组）。只影响显示：窄屏卡片按顺序重新打包，
 * 拖动 / 缩放手柄不出现；保存的坐标始终是 12 列画布上的。
 */
function useGridColumns(): number {
  const read = () => columnsFor(window.innerWidth);
  const [cols, setCols] = useState(read);
  useEffect(() => {
    const small = window.matchMedia('(max-width: 860px)');
    const medium = window.matchMedia('(max-width: 1180px)');
    const update = () => setCols(read());
    small.addEventListener('change', update);
    medium.addEventListener('change', update);
    update();
    return () => {
      small.removeEventListener('change', update);
      medium.removeEventListener('change', update);
    };
  }, []);
  return cols;
}

/**
 * 标准画布上的行高：格子是正方形（行高 = 列宽），所以量栅格的实际宽换算出行高、写进内联的 `--ov-row-h`。
 * 侧栏拖宽 / 窗口缩放都经 ResizeObserver 跟一次；窄屏不用它（`active` 为 false，行高走 CSS 的固定值）。
 * useLayoutEffect 在绘制前落定，首帧不会先按 CSS 默认行高画一遍再跳。
 */
function useSquareRowHeight(gridRef: RefObject<HTMLDivElement>, active: boolean): number | null {
  const [rowH, setRowH] = useState<number | null>(null);
  useLayoutEffect(() => {
    const grid = gridRef.current;
    if (!active || !grid) {
      setRowH(null);
      return undefined;
    }
    const measure = () => {
      const style = getComputedStyle(grid);
      const gap = Number.parseFloat(style.columnGap || style.gap || '') || 0;
      const width = grid.clientWidth;
      if (width <= 0) return;
      setRowH((width - gap * (CANVAS_COLS - 1)) / CANVAS_COLS);
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(grid);
    return () => observer.disconnect();
  }, [gridRef, active]);
  return rowH;
}

/**
 * 路由组件。页面本体按项目 id 重挂：切换项目时目标项目若已在缓存里，门控直接放行、路由组件不会重挂，
 * 上一个项目的汇总、布局与开着的 Toast 就会留下来。用 key 把整页状态归到当前项目名下。
 */
export function OverviewPage() {
  const { projectId } = useProjectLayer();
  return <OverviewPageBody key={projectId ?? ''} />;
}

/**
 * 卡片数据的页面级缓存：`key` 标识这份数据（汇总 = 项目，变更集 = 当前版本），`enabled` 且还没有这个 key 的结果就取一次；
 * 卡片隐藏再显示（enabled 翻转）不重取、直接出内容；只有 key 变了或 `reload()` 才再发。失败不缓存——再启用等于重试。
 * 响应落在已切走的 key 或已卸载的实例上时丢弃。
 */
function useCardData<T>(key: string | null, enabled: boolean, load: (key: string) => Promise<T>) {
  const [entry, setEntry] = useState<{ key: string | null; data: T | null; failure: unknown }>({
    key: null,
    data: null,
    failure: null,
  });
  const done = useRef<string | null>(null);
  const [tick, setTick] = useState(0);
  const loader = useRef(load);
  loader.current = load;
  useEffect(() => {
    const job = loader.current;
    if (key === null || !enabled || done.current === key) return undefined;
    let active = true;
    job(key).then(
      (data) => {
        if (active) {
          done.current = key;
          setEntry({ key, data, failure: null });
        }
      },
      (failure: unknown) => {
        if (active) setEntry({ key, data: null, failure });
      },
    );
    return () => {
      active = false;
    };
  }, [key, enabled, tick]);
  const reload = useCallback(() => {
    done.current = null;
    setTick((value) => value + 1);
  }, []);
  return {
    data: entry.key === key ? entry.data : null,
    failure: entry.key === key ? entry.failure : null,
    reload,
  };
}

/** 刚被隐藏、还在淡出的卡片：按它最后的格子留在栅格里，过渡完卸掉。 */
interface Leaving {
  id: string;
  box: Box;
  placement: Placement;
}

/** 一条指标的取数结果（页面级缓存项）。 */
interface MetricEntry extends ChartCardState {}

/**
 * 指标目录（页面级）：首次出现绑定了指标的图表卡时取一次、按项目缓存；失败可重试（添加弹框与卡片标题共用）。
 */
function useMetricsMeta(projectId: string | null, needed: boolean) {
  const [state, setState] = useState<{ meta: OverviewMetricsMeta | null; failure: unknown }>({
    meta: null,
    failure: null,
  });
  const [tick, setTick] = useState(0);
  const loadedFor = useRef<string | null>(null);
  useEffect(() => {
    if (!needed || !projectId || loadedFor.current === projectId) return undefined;
    let active = true;
    overviewApi.metricsMeta(projectId).then(
      (meta) => {
        if (!active) return;
        loadedFor.current = projectId;
        setState({ meta, failure: null });
      },
      (failure: unknown) => {
        // 失败不缓存：重试（或下一次挂载有需要时）再取；目录只影响标题回退与添加弹框，失败不打扰卡片。
        if (active) setState((current) => ({ ...current, failure }));
      },
    );
    return () => {
      active = false;
    };
  }, [needed, projectId, tick]);
  const reload = useCallback(() => {
    loadedFor.current = null;
    setTick((value) => value + 1);
  }, []);
  return { ...state, reload };
}

/**
 * 图表卡的指标取数：页面级按「指标 × 版本范围」缓存成 Map（隐藏再显示用回缓存、不重取；版本切换是新键、重取）。
 * 只取当前布局里**在场**的图表卡绑定的指标（隐藏的卡不挂载、不取数——与底座卡同一语义）；失败也落缓存，
 * 卡片上给失败态与重试（重试清空整个缓存重取，量级很小）。
 */
function useMetricData(projectId: string | null, versionId: string | null, configs: readonly OverviewChartConfig[]) {
  const [entries, setEntries] = useState<Map<string, MetricEntry>>(new Map());
  const entriesRef = useRef(entries);
  entriesRef.current = entries;
  const inflight = useRef(new Set<string>());
  const [tick, setTick] = useState(0);
  const keys = useMemo(
    () => Array.from(new Set(configs.flatMap((config) => (config.metric ? [config.metric] : [])))),
    [configs],
  );
  const version = versionId ?? '';
  useEffect(() => {
    if (!projectId) return undefined;
    let active = true;
    for (const key of keys) {
      const cacheKey = `${key}@${version}`;
      if (entriesRef.current.has(cacheKey) || inflight.current.has(cacheKey)) continue;
      inflight.current.add(cacheKey);
      overviewApi.metricData(projectId, key, versionId).then(
        (data: OverviewMetricData) => {
          if (!active) return;
          setEntries((current) => new Map(current).set(cacheKey, { data }));
        },
        (failure: unknown) => {
          if (!active) return;
          setEntries((current) => new Map(current).set(cacheKey, { failure }));
        },
      ).finally(() => {
        inflight.current.delete(cacheKey);
      });
    }
    return () => {
      active = false;
    };
  }, [projectId, keys, version, tick]);
  const reload = useCallback(() => {
    setEntries(new Map());
    inflight.current.clear();
    setTick((value) => value + 1);
  }, []);
  return { entries, reload };
}

function OverviewPageBody() {
  const { language } = useTheme();
  const copy = overviewCopy(language);
  const { projectId } = useProjectLayer();
  const { scope, versionId, current } = useCurrentVersion();
  const { toast, toasts } = useToasts();
  const cols = useGridColumns();

  /* ---------- 布局：服务端那份 + 自定义态的本地草稿（reduceLayout） ---------- */
  const [layoutState, dispatch] = useReducer(reduceLayout, LAYOUT_INITIAL);
  const alive = useRef(true);
  useEffect(() => {
    // StrictMode 下挂载 → 卸载 → 再挂载：setup 要把标记立回来。
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  useEffect(() => {
    if (!projectId) return undefined;
    let mounted = true;
    overviewApi
      .getLayout(projectId)
      .then((result) => {
        if (mounted) dispatch({ type: 'loaded', layout: result?.layout ?? null });
      })
      .catch(() => {
        // 读不到布局（如 503）按「没存过」回落默认布局，页面照常显示；这是视图偏好，不打扰用户，之后的保存失败另有提示。
        if (mounted) dispatch({ type: 'loaded', layout: null });
      });
    return () => {
      mounted = false;
    };
  }, [projectId]);

  /* ---------- 卡片集合：项目级共享文档（图表卡定义）+ 乐观锁版本 ---------- */
  const [cardSet, setCardSet] = useState<{ loaded: boolean; charts: OverviewChartConfig[]; version: number | null }>({
    loaded: false,
    charts: [],
    version: null,
  });
  useEffect(() => {
    if (!projectId) return undefined;
    let mounted = true;
    overviewApi
      .getCards(projectId)
      .then((result) => {
        if (mounted) setCardSet({ loaded: true, charts: result.cards?.charts ?? [], version: result.version });
      })
      .catch(() => {
        // 读不到卡片集合（如 503）按「没存过」回落：底座两卡照常显示；之后的保存失败另有提示。
        if (mounted) setCardSet({ loaded: true, charts: [], version: null });
      });
    return () => {
      mounted = false;
    };
  }, [projectId]);

  /** 卡片集合写入口（添加 / 删除图表卡）按服务端下发的 project.overview.manage 显隐；写操作在服务端强校验（C1）。 */
  const { can } = useComposition();
  const canManageCards = can('project.overview.manage');

  /** 图表卡定义来自项目级卡片集合（查看态与自定义态同一份，不走草稿）；卡片定义随之进入合并规则。 */
  const activeCharts = cardSet.charts;
  const chartById = useMemo(() => new Map((activeCharts ?? []).map((config) => [config.id, config])), [activeCharts]);
  const cards = useMemo<CardDef[]>(() => [...BASE_CARDS, ...chartCards(activeCharts)], [activeCharts]);
  /** 卡片集合与布局都落定才渲染（否则图表卡会先空着、等响应回来再冒出来）。 */
  const ready = layoutState.loaded && cardSet.loaded;
  const committed = useMemo(() => (ready ? committedLayout(layoutState, cards) : null), [ready, layoutState, cards]);
  /** 现在要显示的布局；null = 两份都还没到，不渲染任何卡片。 */
  const layout = useMemo(() => (ready ? shownLayout(layoutState, cards) : null), [ready, layoutState, cards]);
  /** 栅格里实际显示的那部分（布局里在场的条目）。 */
  const visible = useMemo(() => (layout ? visibleItems(layout, cards) : []), [layout, cards]);
  /** 显示用的矩形（窄屏是重新打包后的）：渲染 / 拖动 / 缩放都按它。 */
  const placements = useMemo(() => (layout ? arrange(layout, cards, cols) : []), [layout, cards, cols]);
  const placementById = useMemo(() => {
    const map = new Map<string, Placement>();
    for (const placement of placements) map.set(placement.id, placement);
    return map;
  }, [placements]);
  /** 显示顺序（阅读顺序）：隐藏之后的焦点交接用它。 */
  const order = useMemo(() => placements.map((placement) => placement.id), [placements]);
  const customizing = layoutState.draft !== null;
  /** 「完成」的 PUT 在途：卡片操作与工具条全部锁住（reducer 同时忽略这期间的编辑动作）。 */
  const saving = layoutState.saving;
  /** 窄屏里卡片是重新打包的、位置只读：不出拖动 / 缩放手柄。 */
  const canPlace = cols >= CANVAS_COLS;

  /* ---------- 卡片数据：页面级缓存，隐藏再显示不重取 ---------- */
  const needsSummary = layout !== null && layout.items.some((item) => item.id === 'versions' || item.id === 'repos');
  const summaryData = useCardData<OverviewSummary>(projectId, needsSummary, (key) => overviewApi.summary(key));
  const summary: SummaryState = { data: summaryData.data, failure: summaryData.failure };

  /* ---------- 指标：目录（标题回退与添加弹框共用）与图表卡取数（页面级按「指标 × 版本」缓存） ---------- */
  /** 工具条「添加图表组件」弹框的开关；目录取数以它为触发之一（声明在 needsMetrics 之前）。 */
  const [chartGalleryOpen, setChartGalleryOpen] = useState(false);
  /** 项目概览默认且仅展示内置 22 指标「质量看板」（「自定义画布」入口已移除；底层代码与既有单测暂保留）。 */
  const boardView = 'quality' as 'quality' | 'custom';
  // 弹框打开也算「需要」：页面还没有指标卡时，添加弹框是目录的第一个消费者——不取它，下拉就永远停在 loading。
  const needsMetrics = useMemo(
    () => chartGalleryOpen || (activeCharts ?? []).some((config) => config.metric),
    [chartGalleryOpen, activeCharts],
  );
  const metrics = useMetricsMeta(projectId, needsMetrics);
  const metricById = useMemo(() => {
    const map = new Map<string, OverviewMetricMeta>();
    for (const metric of metrics.meta?.system ?? []) map.set(metric.key, metric);
    for (const group of metrics.meta?.plugins ?? []) for (const metric of group.metrics) map.set(metric.key, metric);
    return map;
  }, [metrics.meta]);
  /** 在场的图表卡配置（布局 items 里的 chart id）：指标只取在场卡片绑定的那些；隐藏再显示用回缓存。 */
  const visibleChartConfigs = useMemo(() => {
    if (!layout) return [];
    const ids = new Set(layout.items.map((item) => item.id));
    return (activeCharts ?? []).filter((config) => ids.has(config.id));
  }, [activeCharts, layout]);
  const metricDataState = useMetricData(projectId, versionId, visibleChartConfigs);
  const metricEntryOf = (chart: OverviewChartConfig): MetricEntry | undefined =>
    chart.metric ? metricDataState.entries.get(`${chart.metric}@${versionId ?? ''}`) : undefined;

  /* ---------- 动效：FLIP + 自由网格里的拖动 / 缩放（只在自定义态、标准画布上） ---------- */
  const gridRef = useRef<HTMLDivElement>(null);
  /** 标准画布的行高（= 实测列宽，方形格）；窄屏为 null，走 CSS 的固定值。 */
  const rowH = useSquareRowHeight(gridRef, canPlace && layout !== null);
  /** 画布实测格子边长与现有卡占位：概览弹窗按所选图表类型的默认尺寸动态算真实落位并复现预览。 */
  const canvasPreview = useMemo(() => {
    if (rowH === null || layout === null) return null;
    return {
      cell: rowH,
      cards: layout.items.map(({ x, y, w, h }) => ({ x, y, w, h })),
    };
  }, [rowH, layout]);
  const [leaving, setLeaving] = useState<Leaving[]>([]);
  const motion = useGridMotion(
    gridRef,
    layout,
    placementById,
    cols,
    (id, x, y) => dispatch({ type: 'place', id, x, y, cols: CANVAS_COLS }),
    // 草稿里的坐标始终是标准画布（12 列）上的：窄屏只影响显示，写回的部位也按 CANVAS_COLS 算。
    (id, w, h) => dispatch({ type: 'resize', id, w, h, cards, cols: CANVAS_COLS }),
    // 手势起点 / 结束：落格从起点重算，让位的卡片会随指针离开而回到原位。
    (id) => dispatch({ type: 'grab', id }),
    () => dispatch({ type: 'release' }),
  );
  /** 工具条「添加卡片」的触发器：最后一张可见卡被隐藏后，焦点交给它（隐藏的卡就列在它里面）。 */
  const addCardsTrigger = useRef<HTMLButtonElement>(null);
  /**
   * 刚隐藏的卡里原来有焦点：这次提交后要把焦点交给哪张卡（focusAfterHide 的结果；null = 没有可接的卡，交给「添加卡片」）。
   * undefined = 没有待转的焦点。
   */
  const refocus = useRef<string | null | undefined>(undefined);

  /** 隐藏：卡片按最后的格子留在栅格里淡出（ghost），过渡完卸掉；自由摆放里别的卡片不动。 */
  const hide = (id: string) => {
    const box = cardBox(gridRef.current, id);
    const placement = placementById.get(id);
    if (box && placement) {
      setLeaving((list) => [...list, { id, box, placement }]);
      window.setTimeout(() => {
        if (alive.current) setLeaving((list) => list.filter((entry) => entry.id !== id));
      }, FLIP_MS + 60);
    }
    // 焦点就在这张卡里（「隐藏」是键盘触发的时候）：它正随卡片变成 ghost（aria-hidden + inert，留不住焦点），记下该交给哪张卡
    if (findCard(gridRef.current, id)?.contains(document.activeElement)) refocus.current = focusAfterHide(order, id);
    dispatch({ type: 'hide', id });
  };

  /** 隐藏那次提交后把焦点转过去：该接的那张卡的第一个可用按钮（提交后才找——在边缘的方向键本来也到不了别的卡），没有可接的卡就交给「添加卡片」。 */
  useLayoutEffect(() => {
    const target = refocus.current;
    if (target === undefined) return;
    refocus.current = undefined;
    const button =
      target === null
        ? null
        : findCard(gridRef.current, target)?.querySelector<HTMLElement>('.ov-card-tools button:not(:disabled)');
    (button ?? addCardsTrigger.current)?.focus();
  });

  /* ---------- 完成：一次 PUT；在途期间锁住编辑（reduceLayout 的 saving），失败留在自定义态并提示 ---------- */
  const draft = layoutState.draft;
  const finish = () => {
    if (!projectId || !draft || saving) return;
    const toSave = layoutToSave(draft, cards);
    dispatch({ type: 'save' });
    overviewApi.putLayout(projectId, toSave).then(
      () => {
        if (!alive.current) return;
        setLeaving([]);
        dispatch({ type: 'saved', layout: toSave });
      },
      (error: unknown) => {
        if (!alive.current) return;
        dispatch({ type: 'saveFailed' });
        toast(copy.layout.saveFailed(configErrorMessage(error, language)), 'danger');
      },
    );
  };
  const cancel = () => {
    setLeaving([]);
    dispatch({ type: 'cancel' });
  };

  /* ---------- 卡片集合写操作（仅 project.overview.manage）：添加图表组件弹框确认 / 删除确认框后立即 PUT，乐观锁冲突刷新重试 ---------- */
  /** 卡片集合的 PUT 在途：工具条与卡片操作同样锁住（它与摆放保存是两份资源，但写入口共用一套禁用态）。 */
  const [savingCards, setSavingCards] = useState(false);
  /** 待删除确认的图表卡（确认框的 open 依附于它）。 */
  const [deleteTarget, setDeleteTarget] = useState<OverviewChartConfig | null>(null);
  /** 失败文案：乐观锁冲突给专门的话（别人刚改过、已刷新）；其余走保存失败。 */
  const cardsFailureCopy = (error: unknown) =>
    configErrorCode(error) === 'cards_version_conflict'
      ? copy.layout.cardsConflict
      : copy.layout.cardsSaveFailed(configErrorMessage(error, language));
  /** 冲突 / 失败后把本地卡片集合与服务器对齐（本次改动作废）；读失败保持现状，不打扰。 */
  const refreshCards = () => {
    if (!projectId) return;
    overviewApi
      .getCards(projectId)
      .then((fresh) => {
        if (alive.current) setCardSet({ loaded: true, charts: fresh.cards?.charts ?? [], version: fresh.version });
      })
      .catch(() => {});
  };
  /** 添加图表卡：定义进项目级卡片集合（对全员即时生效），成功后才让卡片进画布（落第一个空位）。 */
  const addChartFromGallery = (config: OverviewChartConfig) => {
    setChartGalleryOpen(false);
    if (!projectId || savingCards) return;
    const next: OverviewCardSet = { charts: [...cardSet.charts.filter((chart) => chart.id !== config.id), config] };
    setSavingCards(true);
    overviewApi.putCards(projectId, next, cardSet.version).then(
      (result) => {
        if (!alive.current) return;
        setCardSet({ loaded: true, charts: result.cards?.charts ?? next.charts, version: result.version });
        dispatch({
          type: 'addChartCard',
          id: config.id,
          cards: [...BASE_CARDS, ...chartCards(next.charts)],
          cols: CANVAS_COLS,
        });
      },
      (error: unknown) => {
        if (!alive.current) return;
        toast(cardsFailureCopy(error), 'danger');
        refreshCards();
      },
    ).finally(() => {
      if (alive.current) setSavingCards(false);
    });
  };
  /** 删除图表卡（确认框确认后）：从项目级卡片集合移掉，全员不再显示；自己草稿里的项一并清掉。 */
  const removeChartCard = () => {
    const target = deleteTarget;
    setDeleteTarget(null);
    if (!target || !projectId || savingCards) return;
    const next: OverviewCardSet = { charts: cardSet.charts.filter((chart) => chart.id !== target.id) };
    setSavingCards(true);
    overviewApi.putCards(projectId, next, cardSet.version).then(
      (result) => {
        if (!alive.current) return;
        setCardSet({ loaded: true, charts: result.cards?.charts ?? next.charts, version: result.version });
        dispatch({ type: 'chartRemoved', id: target.id });
      },
      (error: unknown) => {
        if (!alive.current) return;
        toast(cardsFailureCopy(error), 'danger');
        refreshCards();
      },
    ).finally(() => {
      if (alive.current) setSavingCards(false);
    });
  };

  /* ---------- 渲染 ---------- */
  const baseTitle = new Map<string, string>([
    ['versions', copy.cards.versions.title],
    ['repos', copy.cards.repos.title],
  ]);
  /** 卡片标题：底座卡按 id 查表（Map：没有原型成员可撞），图表卡优先用户配置的标题、没填用指标名（双语随界面）、再退图表类型名。 */
  const titleOf = (id: string): string => {
    const base = baseTitle.get(id);
    if (base !== undefined) return base;
    const chart = chartById.get(id);
    if (chart) {
      if (chart.title) return chart.title;
      const metric = chart.metric ? metricById.get(chart.metric) : null;
      if (metric) return language === 'en' && metric.nameEn ? metric.nameEn : metric.name;
      return copy.chartGallery.types[chart.type];
    }
    return id;
  };
  /** 「添加卡片」的候选：草稿里隐藏、现在还存在的卡片。 */
  const addable = draft ? addableCards(draft.hidden, cards) : [];
  /** 还在淡出的卡片；期间又被加回来的不列（同一个 key 不能在栅格里出现两次）。 */
  const ghosts = leaving.filter((entry) => !order.includes(entry.id));
  /** 正在拖 / 缩放的卡片：显示落点预览（它自己的槽位，卡片视觉在指针下）。 */
  const dragged = motion.dragId ? placementById.get(motion.dragId) ?? null : null;

  const shell = (
    id: string,
    title: string,
    index: number,
    placement: Placement,
    children: ReactNode,
    flush = false,
    ghost?: Box,
  ) => {
    /** 删除入口只给图表卡（底座两卡恒在）：自定义态 + 卡片集合管理权；ghost 淡出中的卡不放写操作。 */
    const deletable = !ghost && customizing && canManageCards ? chartById.get(id) ?? null : null;
    return (
      <CardShell
        key={id}
        id={id}
        title={title}
        customizing={customizing}
        locked={saving}
        placement={placement}
        cols={cols}
        canPlace={canPlace}
        dragging={!ghost && motion.dragId === id}
        z={ghost ? 1 : index + 1}
        onHandlePointerDown={motion.onHandlePointerDown}
        onCardPointerDown={motion.onCardPointerDown}
        onResizePointerDown={motion.onResizePointerDown}
        onCardClickCapture={motion.onCardClickCapture}
        onPlace={(x, y) => dispatch({ type: 'place', id, x, y, cols: CANVAS_COLS })}
        onResize={(w, h) => dispatch({ type: 'resize', id, w, h, cards, cols: CANVAS_COLS })}
        // 键盘手势：手柄上首次按键记起点、失焦丢掉——与指针手势的起点 / 结束同一对动作。
        onGrab={() => dispatch({ type: 'grab', id })}
        onRelease={() => dispatch({ type: 'release', id })}
        onHide={() => hide(id)}
        onDelete={deletable ? () => setDeleteTarget(deletable) : undefined}
        flush={flush}
        ghost={ghost}
      >
        {children}
      </CardShell>
    );
  };
  const baseBody = (id: string): ReactNode => {
    if (id === 'versions') return <VersionsCard state={summary} current={current} scope={scope} onRetry={summaryData.reload} />;
    if (id === 'repos') return <ReposCard state={summary} onRetry={summaryData.reload} />;
    const chart = chartById.get(id);
    if (chart) return <OverviewChartCard config={chart} state={metricEntryOf(chart)} onRetry={metricDataState.reload} />;
    return null;
  };

  return (
    <div
      className={`page project-overview-page${customizing ? ' is-customizing' : ''}${saving ? ' is-saving' : ''}${
        canPlace ? ' is-placeable' : ''
      }`}
      data-page={moduleId}
    >
      {boardView === 'quality' ? null : (
        <header className="page-head">
          <h1 className="page-title">{routeLabel(language, moduleId, projectModuleLabel(moduleId))}</h1>
          <div className="page-actions">
            {boardView === 'custom' ? (
              draft ? (
                <>
                  {canPlace ? null : <span className="ov-hint">{copy.layout.narrow}</span>}
                  {canManageCards ? (
                    /* 添加图表卡 = 项目级卡片集合写操作：只有卡片集合管理权才出现（删除同理，在图表卡工具上）。 */
                    <Button
                      htmlType="button"
                      disabled={saving || savingCards}
                      onClick={() => setChartGalleryOpen(true)}
                    >
                      <ChartPie size={15} /> {copy.chartGallery.addButton}
                    </Button>
                  ) : null}
                  <AddCardsPanel
                    cards={addable.map((id) => ({ id, title: titleOf(id) }))}
                    onAdd={(id) => dispatch({ type: 'show', id, cards, cols: CANVAS_COLS })}
                    disabled={saving || savingCards}
                    triggerRef={addCardsTrigger}
                  />
                  <Button
                    htmlType="button"
                    disabled={saving || isDefaultLayout(draft, cards)}
                    onClick={() => dispatch({ type: 'reset', cards })}
                  >
                    <RotateCcw size={15} /> {copy.layout.reset}
                  </Button>
                  <Button htmlType="button" disabled={saving} onClick={cancel}>
                    <X size={15} /> {shellCopy(language).cancel}
                  </Button>
                  <Button htmlType="button" disabled={saving} onClick={finish} type="primary">
                    {/* 保存在途：按钮自己就是状态（「保存中…」），卡片与工具条的其余操作都禁用。 */}
                    <AppCheckMark size={15} /> {saving ? shellCopy(language).saving : copy.layout.done}
                  </Button>
                </>
              ) : (
                <Button
                  htmlType="button"
                  disabled={committed === null}
                  onClick={() => committed && dispatch({ type: 'enter', current: committed })}
                >
                  <LayoutGrid size={15} /> {copy.layout.customize}
                </Button>
              )
            ) : null}
          </div>
        </header>
      )}

      <ChartGalleryPanel
        open={chartGalleryOpen}
        disabled={saving || savingCards}
        projectId={projectId}
        versionId={versionId}
        canvas={canvasPreview}
        metricsMeta={metrics.meta}
        metricsFailure={metrics.failure}
        onMetricsRetry={metrics.reload}
        onClose={() => setChartGalleryOpen(false)}
        onConfirm={addChartFromGallery}
      />

      {/* 删除图表卡的确认框：项目级写操作、对全员生效，先确认再 PUT 卡片集合。 */}
      <AppDialog
        open={deleteTarget !== null}
        onClose={() => setDeleteTarget(null)}
        title={copy.layout.deleteCardTitle}
        size="sm"
        footer={(
          <>
            <Button data-autofocus htmlType="button" onClick={() => setDeleteTarget(null)}>
              {shellCopy(language).cancel}
            </Button>
            <Button htmlType="button" type="primary" danger onClick={removeChartCard}>
              {copy.layout.deleteCardConfirm}
            </Button>
          </>
        )}
      >
        <p className="ov-delete-note">
          {deleteTarget ? copy.layout.deleteCardDesc(titleOf(deleteTarget.id)) : ''}
        </p>
      </AppDialog>

      {boardView === 'quality' ? (
        <QualityBoard
          title={routeLabel(language, moduleId, projectModuleLabel(moduleId))}
          projectId={projectId}
          versionId={versionId}
        />
      ) : layout ? (
        <div
          className="ov-grid"
          ref={gridRef}
          aria-busy={saving || undefined}
          style={
            {
              gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))`,
              '--ov-cols': String(cols),
              // 标准画布的行高 = 实测列宽（正方形格子）；窄屏不内联，走 CSS 的固定行高。
              ...(canPlace && rowH !== null ? { '--ov-row-h': `${rowH}px` } : {}),
            } as CSSProperties
          }
        >
          {/* 拖动 / 缩放中的落点预览：卡片视觉在指针下，格子这里空着——画一个虚线框告诉用户会落在哪。 */}
          {dragged && canPlace ? (
            <div
              className="ov-drop-preview"
              aria-hidden="true"
              style={{
                gridColumn: `${dragged.x + 1} / span ${dragged.w}`,
                gridRow: `${dragged.y + 1} / span ${dragged.h}`,
              }}
            />
          ) : null}
          {/* 底座卡与图表卡都由页面直接渲染，标题 / 手柄共用同一张卡壳；栅格项按保存的矩形定位。 */}
          {visible.map((item, index) => {
            if (BASE_IDS.has(item.id) || chartById.has(item.id)) {
              const placement = placementById.get(item.id);
              return placement ? shell(item.id, titleOf(item.id), index, placement, baseBody(item.id)) : null;
            }
            return null;
          })}
          {/* 刚被隐藏、还在淡出的底座卡 / 图表卡（ghost）。 */}
          {ghosts.map((entry) =>
            shell(entry.id, titleOf(entry.id), -1, entry.placement, baseBody(entry.id), false, entry.box),
          )}
        </div>
      ) : null}

      {/* 项目层的页签槽位（与版本 / 仓库 / 密钥页同）：没有贡献时 Slot 什么都不渲染。 */}
      {projectId ? <Slot id="project.page.tab" contextData={{ page: 'project-overview', projectId }} /> : null}

      <ToastHost items={toasts} />
    </div>
  );
}
