/**
 * 平台层仪表盘（/app/dashboard）：克制的 Apple / Linear 卡片风（零紫色）。
 * 覆盖：Token 总消耗、输入/输出占比、Prompt 缓存命中率、按模型消耗、7 日分项趋势、
 *       工具构成与高频排行、MCP 平均延迟、审批规则、平台模块就绪度、组织治理与工作区动态。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { Slot } from '../../host';
import { AnimatedNumber } from '../../host/AnimatedNumber';
import { useComposition } from '../../host/CompositionProvider';
import { useTheme } from '../../host/ThemeProvider';
import { openChatPanel, useQuickChatPanel } from '../../host/quickChatPanelContext';
import { formatCompactCount } from '../../lib/format';
import { navigate } from '../../router';
import { ROUTE_BY_ID } from '../../routes';
import { subscribeProjectChanged } from '../projects/ProjectsPage.api';
import { fallbackSevenDays, fetchDashboardOverview } from './Dashboard.api';
import { dashboardCaps } from './Dashboard.caps';
import { MultiTrendChart } from './Dashboard.charts';
import { COPY } from './Dashboard.copy';
import {
  buildDashboardKpiCards,
  buildDashboardModules,
  DashboardKpiSection,
  DashboardMidBento,
  DashboardRecentBento,
} from './Dashboard.sections';
import type { DashboardOverview, TokenSegmentKey, TrendMode } from './Dashboard.types';
import {
  buildPresetDateFilter,
  normalizeCustomDateFilter,
  todayIsoDay,
  type DashboardDateFilter,
  type DashboardDatePreset,
} from './DashboardDateRange';
import { computeDashboardTokenComposition } from './DashboardTokenMetrics';
import './DashboardPage.css';
import { Button, Card, DatePicker, Segmented, Tag } from 'antd';
import dayjs, { type Dayjs } from 'dayjs';
import { AppIcon } from '../../components/icon';
import { EmptyData } from '../../components/empty';
import { ChevronRight } from 'lucide-react';


type CompSegmentKey = TokenSegmentKey | 'unsplit';
const DATE_PRESETS: Array<Exclude<DashboardDatePreset, 'custom'>> = ['all', 'today', '7d', '30d'];

export function DashboardPage() {
  const { can } = useComposition();
  const { language } = useTheme();
  const copy = COPY[language];
  // 各模块入口都是只读入口，随对应页面的查看能力位显隐（Dashboard.caps.ts）。
  const {
    canChat,
    canProjects,
    canModels,
    canMcp,
    canSkills,
    canPlugins,
    canNodes,
    canNotifications,
    canOplogs,
    canUsers,
    canOrgs,
    canRoles,
  } = dashboardCaps(can);

  const [data, setData] = useState<DashboardOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [dateFilter, setDateFilter] = useState<DashboardDateFilter>(() =>
    buildPresetDateFilter('all'),
  );
  const [trendMode, setTrendMode] = useState<TrendMode>('tokens');
  const [hoveredDay, setHoveredDay] = useState<number | null>(null);
  const [hoveredSeg, setHoveredSeg] = useState<TokenSegmentKey | null>(null);
  const [pinnedSeg, setPinnedSeg] = useState<TokenSegmentKey | null>(null);
  const [hoveredCompSeg, setHoveredCompSeg] = useState<CompSegmentKey | null>(null);
  const [hoveredToolSource, setHoveredToolSource] = useState<string | null>(null);
  // 「最近对话 · 查看全部」弹的是壳层的快捷对话抽屉（与插件 AI 生成弹出的同一个面板：会话历史 + 输入框）。
  const quickChatPanel = useQuickChatPanel();
  // 抽屉不可用（快捷对话配置未就绪 / 加载失败）时进完整对话页，同样是历史列表 + 输入框。
  const openChats = () =>
    openChatPanel(quickChatPanel, () => navigate(ROUTE_BY_ID['langgraph-chat'].path));
  const ticketRef = useRef(0);
  const todayIso = todayIsoDay();

  const activeTrendSeg = hoveredSeg ?? pinnedSeg;

  const selectDatePreset = useCallback((preset: Exclude<DashboardDatePreset, 'custom'>) => {
    setDateFilter(buildPresetDateFilter(preset, todayIsoDay()));
    setHoveredDay(null);
    setHoveredSeg(null);
  }, []);

  // 起止一次成对写入，交给同一套日期归一化规则，避免范围选择触发两次查询。
  const handleDateRangeChange = useCallback((dates: [Dayjs | null, Dayjs | null] | null) => {
    const [start, end] = dates ?? [null, null];
    const today = todayIsoDay();
    setDateFilter(() =>
      start || end
        ? normalizeCustomDateFilter(
            start ? start.format('YYYY-MM-DD') : '',
            end ? end.format('YYYY-MM-DD') : '',
            today,
          )
        : buildPresetDateFilter('all', today),
    );
    setHoveredDay(null);
    setHoveredSeg(null);
  }, []);


  const handleTrendHover = useCallback((idx: number | null, seg: TokenSegmentKey | null = null) => {
    setHoveredDay(idx);
    setHoveredSeg(idx === null ? null : seg);
  }, []);

  useEffect(() => {
    if (
      hoveredDay === null &&
      pinnedSeg === null &&
      hoveredCompSeg === null &&
      hoveredToolSource === null
    ) {
      return undefined;
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setHoveredDay(null);
        setHoveredSeg(null);
        setPinnedSeg(null);
        setHoveredCompSeg(null);
        setHoveredToolSource(null);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [hoveredDay, pinnedSeg, hoveredCompSeg, hoveredToolSource]);

  const load = useCallback(async () => {
    const ticket = ++ticketRef.current;
    setLoading(true);
    setError(null);
    try {
      const overview = await fetchDashboardOverview(
        dateFilter.startDate || dateFilter.endDate
          ? { startDate: dateFilter.startDate, endDate: dateFilter.endDate }
          : undefined,
      );
      if (ticket === ticketRef.current) setData(overview);
    } catch (err) {
      if (ticket === ticketRef.current) {
        setError(err instanceof Error && err.message ? err.message : String(err));
      }
    } finally {
      if (ticket === ticketRef.current) setLoading(false);
    }
  }, [dateFilter.startDate, dateFilter.endDate]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => subscribeProjectChanged(() => void load()), [load]);

  useEffect(() => {
    if (typeof document === 'undefined') return undefined;
    const onPluginsChange = () => void load();
    document.addEventListener('wh:pluginschange', onPluginsChange);
    return () => document.removeEventListener('wh:pluginschange', onPluginsChange);
  }, [load]);

  const {
    uncachedInputTokens,
    cachedInputTokens,
    unsplitTokens,
    compSum,
    uncachedPct,
    cachePct,
    outPct,
    unsplitPct,
  } = computeDashboardTokenComposition(data?.tokens);
  const maxModelTokens = data
    ? data.ai.modelUsage.reduce((m, item) => Math.max(m, item.totalTokens), 1)
    : 1;

  const trendPoints = data?.dailyTrend ?? fallbackSevenDays();
  const activeDayIdx =
    hoveredDay !== null && hoveredDay < trendPoints.length ? hoveredDay : trendPoints.length - 1;
  const activePoint = trendPoints[activeDayIdx] ?? trendPoints[trendPoints.length - 1];
  const trendSum = trendPoints.reduce((sum, pt) => sum + pt[trendMode], 0);
  const trendDailyAvg = trendPoints.length > 0 ? Math.round(trendSum / trendPoints.length) : 0;
  const latestPoint = trendPoints[trendPoints.length - 1];
  const latestVal = latestPoint?.[trendMode] ?? 0;
  const activeDateRange = data?.dateRange ?? null;
  const trendFirstStatLabel = !activeDateRange
    ? copy.trendToday
    : activeDateRange.days === 1
      ? activeDateRange.endDate === todayIso
        ? copy.trendToday
        : copy.trendSelectedDay
      : activeDateRange.endDate === todayIso
        ? copy.trendToday
        : copy.trendEndDay(latestPoint?.label ?? activeDateRange.endDate);
  const trendTotalLabel = activeDateRange
    ? copy.trendTotalRange(activeDateRange.days)
    : copy.trendTotal7d;
  const trendAvgLabel = activeDateRange
    ? copy.trendDailyAvgRange(activeDateRange.days)
    : copy.trendDailyAvg;

  const kpiCards = data
    ? buildDashboardKpiCards(data, copy, {
        canModels,
        canChat,
        canNodes,
        canNotifications,
        canOplogs,
        canProjects,
      })
    : [];

  const modules = data
    ? buildDashboardModules(data, copy, {
        canModels,
        canMcp,
        canSkills,
        canNodes,
        canProjects,
        canPlugins,
      })
    : [];

  return (
    <div className="page page-dashboard" data-page="dashboard">
      <header className="ap-dash-bar">
        <h1 className="ap-dash-title">{copy.pageTitle}</h1>
        <div className="ap-date-controls" role="group" aria-label={copy.dateFilterAria}>
          <Segmented<Exclude<DashboardDatePreset, 'custom'>>
            className="ap-segmented"
            value={dateFilter.preset === 'custom' ? undefined : dateFilter.preset}
            options={DATE_PRESETS.map((preset) => ({
              value: preset,
              label: copy.datePresetLabels[preset],
            }))}
            onChange={selectDatePreset}
          />
          <div
            className="ap-date-range"
          >
            <DatePicker.RangePicker
              className="ap-date-range-picker"
              value={[
                dateFilter.startDate ? dayjs(dateFilter.startDate) : null,
                dateFilter.endDate ? dayjs(dateFilter.endDate) : null,
              ]}
              format="YYYY-MM-DD"
              placeholder={[copy.dateStartAria, copy.dateEndAria]}
              allowClear={false}
              disabledDate={(current) => current.isAfter(dayjs(todayIso), 'day')}
              onChange={handleDateRangeChange}
            />
            {dateFilter.preset !== 'all' ? (
              <Button
                htmlType="button"
                className="ap-date-clear"
                aria-label={copy.dateClearAria}
                title={copy.dateClearAria}
                onClick={() => selectDatePreset('all')}
              >
                <svg
                  viewBox="0 0 12 12"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.6"
                  strokeLinecap="round"
                  aria-hidden="true"
                >
                  <path d="M3 3l6 6M9 3l-6 6" />
                </svg>
              </Button>
            ) : null}
          </div>
        </div>
      </header>

      {error ? (
        <div className="callout callout--danger ap-error" role="alert">
          {copy.errorPrefix}
          {error}
        </div>
      ) : null}

      {loading && !data ? (
        <section className="ap-kpi-grid" aria-label={copy.kpiAria} aria-busy="true">
          {[0, 1, 2, 3, 4, 5].map((idx) => (
            <Card className="ap-card ap-kpi-card" key={idx} aria-hidden="true">
              <span className="skeleton ap-skel-icon" />
              <span className="skeleton ap-skel-val" />
              <span className="skeleton ap-skel-meta" />
            </Card>
          ))}
        </section>
      ) : null}

      {data ? (
        <div className={`ap-stack${loading ? ' is-refreshing' : ''}`} aria-busy={loading}>
          <DashboardKpiSection cards={kpiCards} ariaLabel={copy.kpiAria} />

          <div className="ap-card ap-panel ap-usage-hero">
            <header className="ap-panel-head">
              <div className="ap-panel-title-group">
                <h2 className="ap-panel-title">{copy.usagePanelTitle}</h2>
                {data.ai.defaultModel ? (
                  <span className="ap-panel-chip ap-panel-chip--model" title={data.ai.defaultModel}>
                    {data.ai.defaultModel}
                  </span>
                ) : null}
                {activePoint ? (
                  <span className="ap-panel-chip">
                    {activePoint.label} ·{' '}
                    {trendMode === 'tokens'
                      ? formatCompactCount(activePoint.tokens)
                      : activePoint[trendMode].toLocaleString()}
                  </span>
                ) : null}
              </div>
              <div className="ap-panel-actions">
                <Segmented<TrendMode>
                  className="ap-segmented"
                  aria-label={copy.trendModeAria}
                  value={trendMode}
                  options={(['tokens', 'aiCalls', 'toolCalls'] as TrendMode[]).map((mode) => ({
                    value: mode,
                    label: copy.trendModeLabels[mode],
                  }))}
                  onChange={(value) => {
                    setTrendMode(value);
                    setHoveredDay(null);
                    setHoveredSeg(null);
                    setPinnedSeg(null);
                  }}
                />
                {canModels ? (
                  <Button
                    htmlType="button"
                    onClick={() => navigate(ROUTE_BY_ID['settings-models'].path)}
                    variant="link"
                    size="small"
                    color='primary'
                  >
                    {copy.gotoModels}
                    <AppIcon icon={ChevronRight} size={14} />
                  </Button>
                ) : null}
              </div>
            </header>

            <div className="ap-usage-split">
              <div className="ap-usage-breakdown">
                <div className="ap-comp-block" onMouseLeave={() => setHoveredCompSeg(null)}>
                  <div className="ap-sub-head">
                    <span>{copy.tokenBreakdownTitle}</span>
                    {hoveredCompSeg ? (
                      <Tag color="default" className="ap-comp-hover-pill" role="status">
                        {hoveredCompSeg === 'in'
                          ? `${copy.uncachedInput} ${formatCompactCount(uncachedInputTokens)} (${uncachedPct.toFixed(1)}%)`
                          : hoveredCompSeg === 'cache'
                            ? `${copy.cacheRead} ${formatCompactCount(cachedInputTokens)} (${cachePct.toFixed(1)}%)`
                            : hoveredCompSeg === 'unsplit'
                              ? `${copy.unsplitTokensLabel} ${formatCompactCount(unsplitTokens)} (${unsplitPct.toFixed(1)}%)`
                              : `${copy.tokenOutput} ${formatCompactCount(data.tokens.output)} (${outPct.toFixed(1)}%)`}
                      </Tag>
                    ) : unsplitTokens > 0 ? (
                      <span className="ap-comp-extra">
                        {copy.unsplitInline(
                          formatCompactCount(unsplitTokens),
                          data.tokens.unsplitRatio.toFixed(1),
                        )}
                      </span>
                    ) : data.tokens.cacheWrite > 0 ? (
                      <span className="ap-comp-extra">
                        {copy.cacheWriteInline(formatCompactCount(data.tokens.cacheWrite))}
                      </span>
                    ) : null}
                  </div>
                  <div className="ap-comp-bar">
                    {compSum > 0 ? (
                      <>
                        {uncachedPct > 0 ? (
                          <span
                            className={`ap-comp-seg is-slate${
                              hoveredCompSeg && hoveredCompSeg !== 'in' ? ' is-dimmed' : ''
                            }`}
                            style={{ inlineSize: `${uncachedPct}%` }}
                            onMouseEnter={() => setHoveredCompSeg('in')}
                          />
                        ) : null}
                        {cachePct > 0 ? (
                          <span
                            className={`ap-comp-seg is-blue${
                              hoveredCompSeg && hoveredCompSeg !== 'cache' ? ' is-dimmed' : ''
                            }`}
                            style={{ inlineSize: `${cachePct}%` }}
                            onMouseEnter={() => setHoveredCompSeg('cache')}
                          />
                        ) : null}
                        {outPct > 0 ? (
                          <span
                            className={`ap-comp-seg is-green${
                              hoveredCompSeg && hoveredCompSeg !== 'out' ? ' is-dimmed' : ''
                            }`}
                            style={{ inlineSize: `${outPct}%` }}
                            onMouseEnter={() => setHoveredCompSeg('out')}
                          />
                        ) : null}
                        {unsplitPct > 0 ? (
                          <span
                            className={`ap-comp-seg is-muted${
                              hoveredCompSeg && hoveredCompSeg !== 'unsplit' ? ' is-dimmed' : ''
                            }`}
                            style={{ inlineSize: `${unsplitPct}%` }}
                            onMouseEnter={() => setHoveredCompSeg('unsplit')}
                          />
                        ) : null}
                      </>
                    ) : null}
                  </div>
                  <div className="ap-comp-metrics">
                    <div
                      className={`ap-comp-stat${hoveredCompSeg === 'in' ? ' is-active' : ''}`}
                      onMouseEnter={() => setHoveredCompSeg('in')}
                    >
                      <span className="ap-comp-lbl">
                        <span className="ap-dot is-slate" aria-hidden="true" />
                        {copy.tokenInput}
                      </span>
                      <div className="ap-comp-val">
                        <b title={data.tokens.input.toLocaleString()}>
                          {formatCompactCount(data.tokens.input)}
                        </b>
                        <small>{data.tokens.inputRatio}%</small>
                      </div>
                    </div>
                    <div
                      className={`ap-comp-stat${hoveredCompSeg === 'cache' ? ' is-active' : ''}`}
                      onMouseEnter={() => setHoveredCompSeg('cache')}
                    >
                      <span className="ap-comp-lbl">
                        <span className="ap-dot is-blue" aria-hidden="true" />
                        {copy.cacheRead}
                      </span>
                      <div className="ap-comp-val">
                        <b title={data.tokens.cacheRead.toLocaleString()}>
                          {formatCompactCount(data.tokens.cacheRead)}
                        </b>
                        <small>{data.tokens.cacheHitRate.toFixed(1)}%</small>
                      </div>
                    </div>
                    <div
                      className={`ap-comp-stat${hoveredCompSeg === 'out' ? ' is-active' : ''}`}
                      onMouseEnter={() => setHoveredCompSeg('out')}
                    >
                      <span className="ap-comp-lbl">
                        <span className="ap-dot is-green" aria-hidden="true" />
                        {copy.tokenOutput}
                      </span>
                      <div className="ap-comp-val">
                        <b title={data.tokens.output.toLocaleString()}>
                          {formatCompactCount(data.tokens.output)}
                        </b>
                        <small>{data.tokens.outputRatio}%</small>
                      </div>
                    </div>
                  </div>
                </div>

                <div className="ap-sub-block ap-models-block">
                  <div className="ap-sub-head">
                    <span>{copy.modelUsageTitle}</span>
                    <b>{data.ai.modelUsage.length}</b>
                  </div>
                  {data.ai.modelUsage.length > 0 ? (
                    <ul className="plain-list">
                      {data.ai.modelUsage.map((m) => {
                        const sharePct = Math.min(
                          100,
                          Math.max(4, Math.round((m.totalTokens / maxModelTokens) * 100)),
                        );
                        return (
                          <li className="ap-model-row" key={m.name}>
                            <div className="ap-model-top">
                              <div className="ap-model-left">
                                <span className="ap-model-name" title={m.name}>
                                  {m.name}
                                </span>
                                <Tag color="default" className="ap-source-pill">{copy.callsUnit(m.calls)}</Tag>
                                {m.cacheReadTokens > 0 ? (
                                  <Tag color="processing" className="ap-hit-pill">
                                    {copy.hitShort(m.cacheHitRate.toFixed(1))}
                                  </Tag>
                                ) : null}
                              </div>
                              <div className="ap-model-right">
                                <span className="ap-model-io">
                                  {formatCompactCount(m.inputTokens)} / {formatCompactCount(m.outputTokens)}
                                </span>
                                <b className="ap-model-total" title={m.totalTokens.toLocaleString()}>
                                  {formatCompactCount(m.totalTokens)}
                                </b>
                              </div>
                            </div>
                            <div className="ap-bar-track ap-model-bar" aria-hidden="true">
                              <span
                                className="ap-bar-fill"
                                style={{ inlineSize: `${sharePct}%`, background: 'var(--viz-bar-ink)' }}
                              />
                            </div>
                          </li>
                        );
                      })}
                    </ul>
                  ) : (
                    <EmptyData
                      variant="plain"
                      title={data.ai.modelUsageIncomplete ? copy.modelUsageIncompleteNote : copy.noModelUsage}
                      description=""
                    />
                  )}
                  {data.ai.modelUsageIncomplete && data.ai.modelUsage.length > 0 ? (
                    <div className="ap-rules-note">{copy.modelUsageIncompleteNote}</div>
                  ) : null}
                </div>
              </div>

              <div className="ap-usage-trend">
                <MultiTrendChart
                  points={trendPoints}
                  mode={trendMode}
                  hoveredIdx={hoveredDay}
                  hoveredSeg={activeTrendSeg}
                  labels={{
                    total: copy.tooltipTotal,
                    uncachedInput: copy.uncachedInput,
                    cacheRead: copy.cacheRead,
                    tokenOutput: copy.tokenOutput,
                    cacheWrite: copy.cacheWriteLabel,
                    aiCalls: copy.trendModeLabels.aiCalls,
                    toolCalls: copy.trendModeLabels.toolCalls,
                    tokens: copy.trendModeLabels.tokens,
                  }}
                  onHover={handleTrendHover}
                />

                {trendMode === 'tokens' ? (
                  <div className="ap-trend-legend" onMouseLeave={() => setHoveredSeg(null)}>
                    {(
                      [
                        { key: 'in', tone: 'is-slate', label: copy.uncachedInput },
                        { key: 'cache', tone: 'is-blue', label: copy.cacheRead },
                        { key: 'out', tone: 'is-green', label: copy.tokenOutput },
                      ] as const
                    ).map((item) => {
                      const isActive = activeTrendSeg === item.key;
                      const isDimmed = activeTrendSeg !== null && !isActive;
                      return (
                        <Button
                          key={item.key}
                          htmlType="button"
                          className={`ap-tleg${isActive ? ' is-active' : ''}${isDimmed ? ' is-dimmed' : ''}`}
                          aria-pressed={pinnedSeg === item.key}
                          onMouseEnter={() => setHoveredSeg(item.key)}
                          onFocus={() => setHoveredSeg(item.key)}
                          onBlur={() => setHoveredSeg(null)}
                          onClick={() =>
                            setPinnedSeg((prev) => (prev === item.key ? null : item.key))
                          }
                        >
                          <span className={`ap-tleg-line ${item.tone}`} aria-hidden="true" />
                          <span>{item.label}</span>
                        </Button>
                      );
                    })}
                  </div>
                ) : null}

                <div className="ap-trend-foot">
                  <div className="ap-trend-stat">
                    <span>{trendFirstStatLabel}</span>
                    <b title={latestVal >= 1000 ? latestVal.toLocaleString() : undefined}>
                      <AnimatedNumber value={latestVal} format={formatCompactCount} durationMs={340} />
                    </b>
                  </div>
                  <div className="ap-trend-stat">
                    <span>{trendTotalLabel}</span>
                    <b title={trendSum >= 1000 ? trendSum.toLocaleString() : undefined}>
                      <AnimatedNumber value={trendSum} format={formatCompactCount} durationMs={340} />
                    </b>
                  </div>
                  <div className="ap-trend-stat">
                    <span>{trendAvgLabel}</span>
                    <b title={trendDailyAvg >= 1000 ? trendDailyAvg.toLocaleString() : undefined}>
                      <AnimatedNumber value={trendDailyAvg} format={formatCompactCount} durationMs={340} />
                    </b>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <DashboardMidBento
            data={data}
            copy={copy}
            modules={modules}
            canUsers={canUsers}
            canOrgs={canOrgs}
            canRoles={canRoles}
            hoveredToolSource={hoveredToolSource}
            setHoveredToolSource={setHoveredToolSource}
          />

          <DashboardRecentBento
            data={data}
            copy={copy}
            canProjects={canProjects}
            canChat={canChat}
            onOpenChats={openChats}
          />
        </div>
      ) : null}

      <Slot id="dashboard.card" contextData={{ page: 'dashboard' }} />
    </div>
  );
}
