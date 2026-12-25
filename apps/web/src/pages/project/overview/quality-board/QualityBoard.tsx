/**
 * 项目层「质量指标看板」：内置 22 条质量指标卡片看板（独立于现有 G2 图表画布）。
 *
 * - 实时 / 每日指标（9 条）：单次拉取，呈核心 KPI、实时环形分布与每日半圆仪表
 * - 每版本指标（13 条）：按项目多个版本横向展开为柱状图 / 折线图 / 堆叠柱状图 / 柱线组合图
 *   - 原生 series（#4 #8）：单次拉取多版本序列
 *   - 按版本单值（#5 #6 #10 #14 #15 #17 #18 #19 #21 #22）：按版本窗口并发拉取，每张卡支持一键切换「柱状 / 折线」
 *   - 按版本分布（#9 用例优先级）：按版本窗口并发拉取，堆叠柱状图展示各版本 P0 / P1 / P2 构成
 * - 顶栏选中单个版本时，多版本图仍保留完整趋势，仅高亮聚焦该版本并显示其与上一版的差值
 * - 支持按类型筛选、自由拖拽排序、右下角拖拽放大放小 + 快捷按钮，按项目持久化到 localStorage
 */
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type PointerEvent as ReactPointerEvent } from 'react';
import { Button, Tooltip } from 'antd';
import {
  BarChart2,
  GripVertical,
  Info,
  Layers,
  LayoutGrid,
  Maximize2,
  Minimize2,
  RefreshCw,
  RotateCcw,
  TrendingUp,
} from 'lucide-react';
import { AppCheckMark } from '../../../../components';
import { useTheme } from '../../../../host/ThemeProvider';
import { useCurrentVersion, useProjectVersions } from '../../../../host/versionContext';
import { overviewApi } from '../../shared/overview.api';
import type { OverviewMetricData } from '../../shared/types';
import {
  BOARD_COLS,
  DEFAULT_VERSION_WINDOW,
  QUALITY_CATEGORIES,
  QUALITY_METRICS,
  QUALITY_METRIC_BY_ID,
  defaultBoardItems,
  displayBoardSpan,
  effectiveChartMode,
  isDefaultBoardLayout,
  isToggleableVersionChart,
  loadBoardLayout,
  reorderBoardItems,
  resizeBoardItem,
  saveBoardLayout,
  selectBoardVersions,
  setBoardItemChartMode,
  type BoardVersionEntry,
  type QualityBoardItem,
  type QualityCategory,
  type QualityMetricDef,
  type VersionDistPoint,
  type VersionNumberPoint,
} from './QualityBoard.catalog';
import {
  ArcGaugeViz,
  BarLineComboViz,
  DonutDistViz,
  HeroKpiViz,
  StackedVersionBarViz,
  VersionChartViz,
} from './QualityBoard.visuals';
import './QualityBoard.css';

interface MetricLoadState {
  status: 'loading' | 'ready' | 'unavailable' | 'error';
  data?: OverviewMetricData;
  versionPoints?: VersionNumberPoint[];
  versionDistPoints?: VersionDistPoint[];
}

const FETCH_CONCURRENCY = 6;
const BOARD_ROW_PX = 108;
const BOARD_GAP_PX = 14;

export interface QualityBoardProps {
  title?: string;
  projectId: string | null;
  versionId: string | null;
}

function failureCode(error: unknown): string {
  if (error && typeof error === 'object' && 'code' in error) {
    return String((error as { code?: unknown }).code ?? '');
  }
  return '';
}

function isUnavailableError(error: unknown): boolean {
  const code = failureCode(error);
  return code === 'metric_not_found' || code === 'plugin_not_active' || code === 'plugin_disabled';
}

function categoryLabel(cat: QualityCategory, language: 'zh' | 'en'): string {
  const found = QUALITY_CATEGORIES.find((c) => c.id === cat);
  return found ? (language === 'en' ? found.labelEn : found.label) : cat;
}

function MetricViz({
  def,
  item,
  state,
  focusVersionId,
  focusVersionName,
  versionNameById,
  versionOrder,
  language,
  onRetry,
}: {
  def: QualityMetricDef;
  item: QualityBoardItem;
  state: MetricLoadState | undefined;
  focusVersionId: string | null;
  focusVersionName: string | null;
  versionNameById: Readonly<Record<string, string>>;
  versionOrder: readonly string[];
  language: 'zh' | 'en';
  onRetry: () => void;
}) {
  if (!state || state.status === 'loading') {
    return (
      <div className="qb-skeleton" aria-busy="true">
        <span className="skeleton qb-sk-line qb-sk-line--lg" />
        <span className="skeleton qb-sk-line qb-sk-line--sm" />
      </div>
    );
  }
  if (state.status === 'unavailable') {
    return (
      <div className="qb-empty-viz">
        <span>{language === 'en' ? 'Plugin inactive' : '插件未启用'}</span>
      </div>
    );
  }
  if (state.status === 'error') {
    return (
      <div className="qb-empty-viz qb-empty-viz--err">
        <span>{language === 'en' ? 'Load failed' : '加载失败'}</span>
        <button type="button" className="qb-retry-link" onClick={onRetry}>
          {language === 'en' ? 'Retry' : '重试'}
        </button>
      </div>
    );
  }
  switch (def.viz) {
    case 'hero-kpi':
      return state.data ? <HeroKpiViz def={def} data={state.data} language={language} /> : null;
    case 'arc':
      return state.data ? <ArcGaugeViz def={def} data={state.data} language={language} /> : null;
    case 'donut':
      return state.data ? <DonutDistViz data={state.data} language={language} /> : null;
    case 'bar-line':
      return state.data ? (
        <BarLineComboViz
          def={def}
          data={state.data}
          focusVersionName={focusVersionName}
          versionNameById={versionNameById}
          versionOrder={versionOrder}
          language={language}
        />
      ) : null;
    case 'stacked-bar':
      return (
        <StackedVersionBarViz
          def={def}
          points={state.versionDistPoints ?? []}
          focusVersionId={focusVersionId}
          language={language}
        />
      );
    case 'version-bar':
    case 'version-line':
      return (
        <VersionChartViz
          def={def}
          points={state.versionPoints ?? []}
          mode={effectiveChartMode(def, item.chartMode)}
          focusVersionId={focusVersionId}
          language={language}
        />
      );
    default:
      return null;
  }
}

export function QualityBoard({ title, projectId, versionId }: QualityBoardProps) {
  const { language } = useTheme();
  const isEn = language === 'en';
  const { versions, loading: versionsLoading } = useProjectVersions();
  const { scope, selectedId } = useCurrentVersion();

  const focusVersionId = scope === 'version' ? selectedId : null;
  const boardVersions = useMemo<BoardVersionEntry[]>(
    () =>
      selectBoardVersions(
        versions.map((v) => ({
          id: v.id,
          name: v.name,
          status: v.status,
          createdAt: v.createdAt,
        })),
        focusVersionId,
        DEFAULT_VERSION_WINDOW,
      ),
    [versions, focusVersionId],
  );
  const versionWindowKey = useMemo(
    () => boardVersions.map((v) => v.id).join(','),
    [boardVersions],
  );
  const focusVersionName = useMemo(() => {
    if (!focusVersionId) return null;
    return versions.find((v) => v.id === focusVersionId)?.name ?? null;
  }, [versions, focusVersionId]);
  const versionNameById = useMemo(() => {
    const map: Record<string, string> = {};
    for (const v of versions) map[v.id] = v.name;
    return map;
  }, [versions]);
  const versionOrder = useMemo(() => boardVersions.map((v) => v.name), [boardVersions]);

  const [items, setItems] = useState<QualityBoardItem[]>(() => loadBoardLayout(projectId));
  const [filter, setFilter] = useState<QualityCategory | 'all'>('all');
  const [editing, setEditing] = useState(false);
  const [refreshTick, setRefreshTick] = useState(0);
  const [catalogState, setCatalogState] = useState<{
    loaded: boolean;
    /** `null` = 目录接口异常，回退按单指标探测结果决定显隐。 */
    keys: ReadonlySet<string> | null;
  }>({ loaded: false, keys: null });
  const [metricStates, setMetricStates] = useState<Record<string, MetricLoadState>>({});
  const [dragId, setDragId] = useState<string | null>(null);
  const [dragOverId, setDragOverId] = useState<string | null>(null);
  const [resizingInfo, setResizingInfo] = useState<{ id: string; w: number; h: number } | null>(null);

  const gridRef = useRef<HTMLDivElement | null>(null);
  const itemsRef = useRef(items);
  itemsRef.current = items;
  const boardVersionsRef = useRef(boardVersions);
  boardVersionsRef.current = boardVersions;

  // 项目切换时重新加载该项目的看板布局并重置目录状态
  useEffect(() => {
    setItems(loadBoardLayout(projectId));
    setMetricStates({});
    setCatalogState({ loaded: false, keys: null });
  }, [projectId]);

  // 先拉取本项目可用指标目录：未启用插件的指标不会出现在目录中，可直接隐藏且不发 404 请求
  useEffect(() => {
    if (!projectId) return undefined;
    let alive = true;
    overviewApi
      .metricsMeta(projectId)
      .then((meta) => {
        if (!alive) return;
        const keys = new Set<string>();
        for (const m of meta.system) keys.add(m.key);
        for (const p of meta.plugins) {
          for (const m of p.metrics) keys.add(m.key);
        }
        setCatalogState({ loaded: true, keys });
      })
      .catch(() => {
        if (!alive) return;
        setCatalogState({ loaded: true, keys: null });
      });
    return () => {
      alive = false;
    };
  }, [projectId, refreshTick]);

  const updateItems = useCallback(
    (updater: (prev: QualityBoardItem[]) => QualityBoardItem[]) => {
      setItems((prev) => {
        const next = updater(prev);
        saveBoardLayout(projectId, next);
        return next;
      });
    },
    [projectId],
  );

  const fetchOneMetric = useCallback(
    async (
      def: QualityMetricDef,
      targetVersions: readonly BoardVersionEntry[],
      isCurrent: () => boolean,
    ) => {
      if (!projectId) return;
      setMetricStates((prev) => ({ ...prev, [def.id]: { status: 'loading' } }));

      // 单次请求指标（实时 / 每日 / 原生 series）
      if (def.fetchMode === 'single' || def.fetchMode === 'series') {
        try {
          const data = await overviewApi.metricData(
            projectId,
            def.metricKey,
            def.fetchMode === 'series' ? null : versionId,
          );
          if (!isCurrent()) return;
          setMetricStates((prev) => ({ ...prev, [def.id]: { status: 'ready', data } }));
        } catch (err) {
          if (!isCurrent()) return;
          setMetricStates((prev) => ({
            ...prev,
            [def.id]: { status: isUnavailableError(err) ? 'unavailable' : 'error' },
          }));
        }
        return;
      }

      // 每版本指标：没有版本时直接展示空态
      if (targetVersions.length === 0) {
        if (!isCurrent()) return;
        setMetricStates((prev) => ({
          ...prev,
          [def.id]: { status: 'ready', versionPoints: [], versionDistPoints: [] },
        }));
        return;
      }

      // 先探测第一个版本；若插件未启用则立即短路，避免其余版本重复 404
      const probe = async (v: BoardVersionEntry) =>
        overviewApi.metricData(projectId, def.metricKey, v.id);

      let firstData: OverviewMetricData;
      try {
        firstData = await probe(targetVersions[0]);
      } catch (err) {
        if (!isCurrent()) return;
        setMetricStates((prev) => ({
          ...prev,
          [def.id]: { status: isUnavailableError(err) ? 'unavailable' : 'error' },
        }));
        return;
      }

      const rest = await Promise.allSettled(targetVersions.slice(1).map((v) => probe(v)));
      if (!isCurrent()) return;

      const allData: (OverviewMetricData | null)[] = [
        firstData,
        ...rest.map((r) => (r.status === 'fulfilled' ? r.value : null)),
      ];

      if (def.fetchMode === 'per-version-distribution') {
        const versionDistPoints: VersionDistPoint[] = targetVersions.map((v, idx) => {
          const d = allData[idx];
          return {
            versionId: v.id,
            label: v.name,
            status: v.status,
            items:
              d && d.format === 'distribution'
                ? d.items.map((it) => ({
                    label: it.label,
                    labelEn: it.labelEn,
                    value: it.value,
                  }))
                : [],
          };
        });
        setMetricStates((prev) => ({
          ...prev,
          [def.id]: { status: 'ready', versionDistPoints },
        }));
        return;
      }

      const versionPoints: VersionNumberPoint[] = targetVersions.map((v, idx) => {
        const d = allData[idx];
        if (!d || d.format !== 'number') {
          return { versionId: v.id, label: v.name, status: v.status, value: null, total: null };
        }
        // 对于百分比指标：total === null 代表分母为 0 / 待统计，用 null 避免画成误导性的 0%
        const pending = def.unit === '%' && (d.total === null || d.total <= 0);
        return {
          versionId: v.id,
          label: v.name,
          status: v.status,
          value: pending ? null : d.value,
          total: d.total,
        };
      });
      setMetricStates((prev) => ({
        ...prev,
        [def.id]: { status: 'ready', versionPoints },
      }));
    },
    [projectId, versionId],
  );

  // 当前项目可用指标（目录过滤；运行中探测到不可用的也一并隐藏，避免出现「插件未启用」空壳卡）
  const catalogDefs = useMemo(() => {
    if (!catalogState.loaded) return [];
    if (catalogState.keys === null) return QUALITY_METRICS;
    return QUALITY_METRICS.filter((def) => catalogState.keys!.has(def.metricKey));
  }, [catalogState]);

  const catalogDefIds = useMemo(
    () => new Set(catalogDefs.map((def) => def.id)),
    [catalogDefs],
  );

  // 目录与版本列表都就绪后，并发受控地拉取当前可用指标（跳过未启用插件，零 404 请求）
  useEffect(() => {
    if (!projectId || versionsLoading || !catalogState.loaded) return undefined;
    let alive = true;
    const targetVersions = boardVersionsRef.current;

    const loadingMap: Record<string, MetricLoadState> = {};
    for (const def of catalogDefs) loadingMap[def.id] = { status: 'loading' };
    setMetricStates(loadingMap);

    let cursor = 0;
    const workers = Array.from({ length: Math.min(FETCH_CONCURRENCY, catalogDefs.length) }, async () => {
      while (alive && cursor < catalogDefs.length) {
        const def = catalogDefs[cursor];
        cursor += 1;
        await fetchOneMetric(def, targetVersions, () => alive);
      }
    });
    void Promise.all(workers);
    return () => {
      alive = false;
    };
  }, [fetchOneMetric, projectId, versionsLoading, catalogState.loaded, catalogDefs, versionWindowKey, refreshTick]);

  const availableDefs = useMemo(
    () =>
      catalogDefs.filter(
        (def) => catalogDefIds.has(def.id) && metricStates[def.id]?.status !== 'unavailable',
      ),
    [catalogDefs, catalogDefIds, metricStates],
  );

  const availableDefIds = useMemo(
    () => new Set(availableDefs.map((def) => def.id)),
    [availableDefs],
  );

  const categoryCounts = useMemo(() => {
    const counts: Record<string, number> = { all: availableDefs.length };
    for (const m of availableDefs) {
      counts[m.category] = (counts[m.category] ?? 0) + 1;
    }
    return counts;
  }, [availableDefs]);

  const availableCategories = useMemo(
    () => QUALITY_CATEGORIES.filter((cat) => (categoryCounts[cat.id] ?? 0) > 0),
    [categoryCounts],
  );

  // 切换项目后若原先选中的分类已因插件停用而消失，自动回到「全部」
  useEffect(() => {
    if (!catalogState.loaded || filter === 'all') return;
    if (!availableCategories.some((cat) => cat.id === filter)) {
      setFilter('all');
    }
  }, [availableCategories, catalogState.loaded, filter]);

  const visibleItems = useMemo(() => {
    const active = items.filter((item) => availableDefIds.has(item.id));
    if (filter === 'all') return active;
    return active.filter((item) => QUALITY_METRIC_BY_ID.get(item.id)?.category === filter);
  }, [availableDefIds, filter, items]);

  const startResize = useCallback(
    (event: ReactPointerEvent<HTMLElement>, item: QualityBoardItem, def: QualityMetricDef) => {
      const grid = gridRef.current;
      if (!grid) return;
      event.preventDefault();
      event.stopPropagation();

      const gridWidth = grid.getBoundingClientRect().width;
      const colStep = (gridWidth + BOARD_GAP_PX) / BOARD_COLS;
      const rowStep = BOARD_ROW_PX + BOARD_GAP_PX;
      const startX = event.clientX;
      const startY = event.clientY;
      const startW = item.w;
      const startH = item.h;
      const target = event.currentTarget;
      target.setPointerCapture(event.pointerId);

      setResizingInfo({ id: item.id, w: startW, h: startH });

      const onMove = (moveEvent: PointerEvent) => {
        const dw = Math.round((moveEvent.clientX - startX) / Math.max(24, colStep));
        const dh = Math.round((moveEvent.clientY - startY) / rowStep);
        const nextW = Math.min(BOARD_COLS, Math.max(def.minW, startW + dw));
        const nextH = Math.min(4, Math.max(def.minH, startH + dh));
        setResizingInfo({ id: item.id, w: nextW, h: nextH });
        updateItems((prev) => resizeBoardItem(prev, item.id, nextW, nextH));
      };

      const onUp = () => {
        target.removeEventListener('pointermove', onMove);
        target.removeEventListener('pointerup', onUp);
        target.removeEventListener('pointercancel', onUp);
        if (target.hasPointerCapture(event.pointerId)) {
          target.releasePointerCapture(event.pointerId);
        }
        setResizingInfo(null);
      };

      target.addEventListener('pointermove', onMove);
      target.addEventListener('pointerup', onUp);
      target.addEventListener('pointercancel', onUp);
    },
    [updateItems],
  );

  const nudgeSize = useCallback(
    (id: string, dw: number, dh: number) => {
      const cur = itemsRef.current.find((i) => i.id === id);
      if (!cur) return;
      updateItems((prev) => resizeBoardItem(prev, id, cur.w + dw, cur.h + dh));
    },
    [updateItems],
  );

  const isDefault = useMemo(() => isDefaultBoardLayout(items), [items]);
  const anyLoading = useMemo(
    () =>
      versionsLoading ||
      !catalogState.loaded ||
      Object.values(metricStates).some((s) => s.status === 'loading'),
    [catalogState.loaded, metricStates, versionsLoading],
  );

  const versionWindowLabel = useMemo(() => {
    if (versions.length === 0) return isEn ? 'No versions' : '暂无版本';
    if (versions.length > DEFAULT_VERSION_WINDOW) {
      return isEn
        ? `Latest ${boardVersions.length} / ${versions.length} versions`
        : `近 ${boardVersions.length} 个版本（共 ${versions.length}）`;
    }
    return isEn ? `${versions.length} versions` : `${versions.length} 个版本`;
  }, [boardVersions.length, isEn, versions.length]);

  return (
    <section className={`qb-root${editing ? ' is-editing' : ''}`} aria-label={isEn ? 'Quality Metrics Board' : '质量指标看板'}>
      <header className="qb-toolbar">
        <div className="qb-toolbar-left">
          {title ? <h1 className="page-title qb-page-title">{title}</h1> : null}
          <div className="qb-filters" role="tablist" aria-label={isEn ? 'Metric category' : '指标分类'}>
            <button
              type="button"
              role="tab"
              aria-selected={filter === 'all'}
              className={`qb-filter-pill${filter === 'all' ? ' is-active' : ''}`}
              onClick={() => setFilter('all')}
            >
              {isEn ? 'All' : '全部'}
              <span className="qb-filter-count">{categoryCounts.all}</span>
            </button>
            {availableCategories.map((cat) => (
              <button
                key={cat.id}
                type="button"
                role="tab"
                aria-selected={filter === cat.id}
                className={`qb-filter-pill is-cat-${cat.id}${filter === cat.id ? ' is-active' : ''}`}
                onClick={() => setFilter(cat.id)}
              >
                <span className={`qb-cat-dot is-cat-${cat.id}`} />
                {isEn ? cat.labelEn : cat.label}
                <span className="qb-filter-count">{categoryCounts[cat.id] ?? 0}</span>
              </button>
            ))}
          </div>
        </div>

        <div className="qb-toolbar-actions">
          <span className="qb-window-pill">
            <Layers size={12} />
            <span>{versionWindowLabel}</span>
            {focusVersionName ? (
              <>
                <span className="qb-window-sep">·</span>
                <strong className="qb-window-focus">{focusVersionName}</strong>
              </>
            ) : null}
          </span>
          <Button
            htmlType="button"
            size="small"
            disabled={anyLoading || !projectId}
            onClick={() => setRefreshTick((t) => t + 1)}
          >
            <RefreshCw size={13} className={anyLoading ? 'qb-spin' : undefined} />
            {isEn ? 'Refresh' : '刷新'}
          </Button>
          {editing ? (
            <>
              <Button
                htmlType="button"
                size="small"
                disabled={isDefault}
                onClick={() => updateItems(() => defaultBoardItems())}
              >
                <RotateCcw size={13} />
                {isEn ? 'Reset' : '恢复默认'}
              </Button>
              <Button htmlType="button" size="small" type="primary" onClick={() => setEditing(false)}>
                <AppCheckMark size={13} />
                {isEn ? 'Done' : '完成'}
              </Button>
            </>
          ) : (
            <Button htmlType="button" size="small" onClick={() => setEditing(true)}>
              <LayoutGrid size={13} />
              {isEn ? 'Customize' : '排序与缩放'}
            </Button>
          )}
        </div>
      </header>

      {editing ? (
        <div className="qb-edit-hint">
          {isEn
            ? 'Drag cards to reorder · Drag bottom-right corner or use + / − to resize · Toggle bar/line per metric · Saved automatically per project.'
            : '拖动卡片自由排序 · 拖拽右下角或点放大 / 缩小调整尺寸 · 每版本指标支持柱状 / 折线切换 · 自动按项目保存。'}
        </div>
      ) : null}

      <div className="qb-grid" ref={gridRef}>
        {visibleItems.map((item) => {
          const def = QUALITY_METRIC_BY_ID.get(item.id);
          if (!def) return null;
          const isResizing = resizingInfo?.id === item.id;
          const isDragging = dragId === item.id;
          const isOver = dragOverId === item.id && dragId !== item.id;
          const title = isEn ? def.nameEn : def.name;
          const toggleable = isToggleableVersionChart(def);
          const activeMode = toggleable ? effectiveChartMode(def, item.chartMode) : null;
          const isPerVersion = def.fetchMode !== 'single';
          const span = displayBoardSpan(item, filter, editing);
          const tooltipBody = (
            <div className="qb-tip">
              <div className="qb-tip-title">{title}</div>
              <div className="qb-tip-row">{isEn ? def.definitionEn : def.definition}</div>
              <div className="qb-tip-formula">
                <span>{isEn ? 'Formula: ' : '公式：'}</span>
                {isEn ? def.formulaEn : def.formula}
              </div>
              <div className="qb-tip-meta">
                {isEn ? `Unit: ${def.unit} · Period: ${def.periodEn}` : `单位：${def.unit} · 周期：${def.period}`}
              </div>
            </div>
          );

          return (
            <article
              key={item.id}
              className={`qb-card is-cat-${def.category} is-viz-${def.viz}${isPerVersion ? ' is-per-version' : ''}${isDragging ? ' is-dragging' : ''}${isOver ? ' is-drag-over' : ''}${isResizing ? ' is-resizing' : ''}`}
              style={
                {
                  gridColumn: `span ${span.w}`,
                  gridRow: `span ${span.h}`,
                } as CSSProperties
              }
              draggable={editing && !isResizing}
              onDragStart={(e) => {
                if (!editing) {
                  e.preventDefault();
                  return;
                }
                setDragId(item.id);
                e.dataTransfer.effectAllowed = 'move';
                e.dataTransfer.setData('text/plain', item.id);
              }}
              onDragOver={(e) => {
                if (!editing || !dragId || dragId === item.id) return;
                e.preventDefault();
                e.dataTransfer.dropEffect = 'move';
                if (dragOverId !== item.id) setDragOverId(item.id);
              }}
              onDragLeave={() => {
                if (dragOverId === item.id) setDragOverId(null);
              }}
              onDrop={(e) => {
                e.preventDefault();
                const from = dragId || e.dataTransfer.getData('text/plain');
                if (from && from !== item.id) {
                  updateItems((prev) => reorderBoardItems(prev, from, item.id));
                }
                setDragId(null);
                setDragOverId(null);
              }}
              onDragEnd={() => {
                setDragId(null);
                setDragOverId(null);
              }}
            >
              <header className="qb-card-head">
                <div className="qb-card-title-wrap">
                  {editing ? (
                    <span className="qb-drag-grip" aria-hidden="true">
                      <GripVertical size={14} />
                    </span>
                  ) : (
                    <span className={`qb-cat-dot is-cat-${def.category}`} aria-hidden="true" />
                  )}
                  <h3 className="qb-card-title" title={title}>
                    {title}
                  </h3>
                  {isPerVersion ? (
                    <span className="qb-period-tag">{isEn ? 'Per ver' : '每版本'}</span>
                  ) : null}
                </div>

                <div className="qb-card-tools">
                  {editing ? (
                    <div className="qb-size-btns">
                      <button
                        type="button"
                        className="qb-icon-btn"
                        title={isEn ? 'Shrink' : '缩小'}
                        disabled={item.w <= def.minW && item.h <= def.minH}
                        onClick={() => nudgeSize(item.id, -1, item.w <= def.minW ? -1 : 0)}
                      >
                        <Minimize2 size={12} />
                      </button>
                      <button
                        type="button"
                        className="qb-icon-btn"
                        title={isEn ? 'Enlarge' : '放大'}
                        disabled={item.w >= BOARD_COLS && item.h >= 4}
                        onClick={() => nudgeSize(item.id, 1, item.w >= BOARD_COLS ? 1 : 0)}
                      >
                        <Maximize2 size={12} />
                      </button>
                    </div>
                  ) : (
                    <>
                      {toggleable && activeMode ? (
                        <div className="qb-mode-switch" role="group" aria-label={isEn ? 'Chart type' : '图表类型'}>
                          <button
                            type="button"
                            className={`qb-mode-btn${activeMode === 'bar' ? ' is-active' : ''}`}
                            title={isEn ? 'Bar chart' : '柱状图'}
                            aria-pressed={activeMode === 'bar'}
                            onClick={() => updateItems((prev) => setBoardItemChartMode(prev, item.id, 'bar'))}
                          >
                            <BarChart2 size={12} />
                          </button>
                          <button
                            type="button"
                            className={`qb-mode-btn${activeMode === 'line' ? ' is-active' : ''}`}
                            title={isEn ? 'Line chart' : '折线图'}
                            aria-pressed={activeMode === 'line'}
                            onClick={() => updateItems((prev) => setBoardItemChartMode(prev, item.id, 'line'))}
                          >
                            <TrendingUp size={12} />
                          </button>
                        </div>
                      ) : null}
                      <span className="qb-cat-tag">{categoryLabel(def.category, isEn ? 'en' : 'zh')}</span>
                      <Tooltip title={tooltipBody} placement="topRight">
                        <span className="qb-info-btn" tabIndex={0} aria-label={isEn ? 'Metric formula' : '指标说明'}>
                          <Info size={13} />
                        </span>
                      </Tooltip>
                    </>
                  )}
                </div>
              </header>

              <div className="qb-card-body">
                <MetricViz
                  def={def}
                  item={item}
                  state={metricStates[def.id]}
                  focusVersionId={focusVersionId}
                  focusVersionName={focusVersionName}
                  versionNameById={versionNameById}
                  versionOrder={versionOrder}
                  language={isEn ? 'en' : 'zh'}
                  onRetry={() => void fetchOneMetric(def, boardVersionsRef.current, () => true)}
                />
              </div>

              {editing ? (
                <>
                  {isResizing ? (
                    <span className="qb-size-badge" aria-hidden="true">
                      {resizingInfo.w} × {resizingInfo.h}
                    </span>
                  ) : null}
                  <span
                    className="qb-resize-handle"
                    role="presentation"
                    title={isEn ? 'Drag to resize' : '拖拽调整大小'}
                    onPointerDown={(e) => startResize(e, item, def)}
                  />
                </>
              ) : null}
            </article>
          );
        })}
      </div>
    </section>
  );
}
