import { useId, useLayoutEffect, useRef, useState } from "react";
import { Card, Segmented, type TableProps } from "antd";
import { AppTable as Table, numberSorter, textSorter } from "../../components/table";
import {
  formatTokenShort,
  type DistMetric,
  type LlmDistBucket,
  type LlmTrendBucket,
} from "./LlmLogs.api";
import type { LlmLogsCopy } from "./LlmLogs.copy";

// 图表系列色统一走 theme.css 的 --viz-*（与 Dashboard 同一套 Chart Palette，禁止借用语义色 --apple-*）
const CHART_PALETTE = [
  "var(--viz-1)",
  "var(--viz-2)",
  "var(--viz-3)",
  "var(--viz-4)",
  "var(--accent-ink)",
  "var(--text-4)",
] as const;

/** Fritsch-Carlson 单调三次样条：平滑过渡且严格不越界（零点不向下凹陷、峰值不向上冲顶）。 */
function buildSmoothPath(points: Array<{ x: number; y: number }>): string {
  const n = points.length;
  if (n === 0) return "";
  if (n === 1) return `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
  if (n === 2) {
    return `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)} L ${points[1].x.toFixed(1)} ${points[1].y.toFixed(1)}`;
  }

  const dx: number[] = [];
  const dy: number[] = [];
  const slope: number[] = [];
  for (let i = 0; i < n - 1; i += 1) {
    const dxi = points[i + 1].x - points[i].x || 1;
    const dyi = points[i + 1].y - points[i].y;
    dx.push(dxi);
    dy.push(dyi);
    slope.push(dyi / dxi);
  }

  const tangents = new Array<number>(n).fill(0);
  tangents[0] = slope[0];
  tangents[n - 1] = slope[n - 2];
  for (let i = 1; i < n - 1; i += 1) {
    if (slope[i - 1] * slope[i] <= 0) {
      tangents[i] = 0;
    } else {
      tangents[i] = (slope[i - 1] + slope[i]) / 2;
    }
  }

  for (let i = 0; i < n - 1; i += 1) {
    if (Math.abs(slope[i]) < 1e-9) {
      tangents[i] = 0;
      tangents[i + 1] = 0;
      continue;
    }
    const alpha = tangents[i] / slope[i];
    const beta = tangents[i + 1] / slope[i];
    const sq = alpha * alpha + beta * beta;
    if (sq > 9) {
      const tau = 3 / Math.sqrt(sq);
      tangents[i] = tau * alpha * slope[i];
      tangents[i + 1] = tau * beta * slope[i];
    }
  }

  let d = `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
  for (let i = 0; i < n - 1; i += 1) {
    const p1 = points[i];
    const p2 = points[i + 1];
    const h = dx[i];
    const cp1x = p1.x + h / 3;
    const cp1y = p1.y + (tangents[i] * h) / 3;
    const cp2x = p2.x - h / 3;
    const cp2y = p2.y - (tangents[i + 1] * h) / 3;
    d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
  }
  return d;
}

export function LlmDistributionCard({
  title,
  items,
  formatName,
  t,
  onPickKey,
}: {
  title: string;
  items: LlmDistBucket[];
  formatName?: (bucket: LlmDistBucket) => string;
  t: LlmLogsCopy;
  onPickKey?: (key: string) => void;
}) {
  const [metric, setMetric] = useState<DistMetric>("tokens");
  const [hoverKey, setHoverKey] = useState<string | null>(null);

  const sorted = [...items].sort((a, b) =>
    metric === "tokens"
      ? b.totalTokens - a.totalTokens || b.requests - a.requests
      : b.requests - a.requests || b.totalTokens - a.totalTokens,
  );
  const total = sorted.reduce(
    (sum, item) =>
      sum + (metric === "tokens" ? item.totalTokens : item.requests),
    0,
  );

  const size = 136;
  const strokeWidth = 22;
  const half = size / 2;
  const r = half - strokeWidth / 2 - 2;
  const circ = 2 * Math.PI * r;

  let offset = 0;
  const arcs =
    total > 0
      ? sorted
          .map((item, idx) => {
            const val = metric === "tokens" ? item.totalTokens : item.requests;
            const len = (val / total) * circ;
            const dashOffset = -offset;
            offset += len;
            return {
              key: item.key,
              label: formatName ? formatName(item) : item.label || item.key,
              val,
              len,
              dashOffset,
              color: CHART_PALETTE[idx % CHART_PALETTE.length],
            };
          })
          .filter((seg) => seg.val > 0)
      : [];

  const activeArc = hoverKey
    ? (arcs.find((a) => a.key === hoverKey) ?? null)
    : null;

  return (
    <Card className="llml-card llml-dist-card">
      <div className="llml-card-head">
        <h2 className="llml-card-title">{title}</h2>
        <Segmented<DistMetric>
          aria-label={title}
          value={metric}
          options={[
            { value: "tokens", label: t.byTokens },
            { value: "requests", label: t.byRequests },
          ]}
          onChange={setMetric}
        />
      </div>

      {sorted.length === 0 ? (
        <div className="llml-chart-empty">{t.noChartData}</div>
      ) : (
        <div className="llml-dist-body" onMouseLeave={() => setHoverKey(null)}>
          <div
            className="llml-donut-wrap"
            style={{ width: size, height: size }}
          >
            <svg
              width={size}
              height={size}
              viewBox={`0 0 ${size} ${size}`}
              aria-hidden="true"
            >
              <circle
                cx={half}
                cy={half}
                r={r}
                fill="none"
                stroke="var(--viz-track, var(--border-soft))"
                strokeWidth={strokeWidth}
              />
              <g transform={`rotate(-90 ${half} ${half})`}>
                {arcs.map((arc) => {
                  const focused = hoverKey === arc.key;
                  const dimmed = hoverKey !== null && !focused;
                  const gap = arcs.length > 1 ? 2 : 0;
                  const visibleLen = Math.max(1.5, arc.len - gap);
                  return (
                    <circle
                      key={arc.key}
                      className="llml-donut-arc"
                      cx={half}
                      cy={half}
                      r={r}
                      fill="none"
                      stroke={arc.color}
                      strokeWidth={focused ? strokeWidth + 3 : strokeWidth}
                      opacity={dimmed ? 0.35 : 1}
                      strokeDasharray={`${visibleLen} ${circ}`}
                      strokeDashoffset={arc.dashOffset - gap / 2}
                      onMouseEnter={() => setHoverKey(arc.key)}
                      onClick={() => onPickKey?.(arc.key)}
                    />
                  );
                })}
              </g>
            </svg>
            <div className="chart-donut-center llml-donut-center">
              <span className="llml-donut-val">
                {activeArc
                  ? metric === "tokens"
                    ? formatTokenShort(activeArc.val)
                    : activeArc.val.toLocaleString()
                  : metric === "tokens"
                    ? formatTokenShort(total)
                    : total.toLocaleString()}
              </span>
              <span className="llml-donut-sub">
                {activeArc && total > 0
                  ? `${Math.round((activeArc.val / total) * 100)}%`
                  : metric === "tokens"
                    ? "Tokens"
                    : t.distColReqs}
              </span>
            </div>
          </div>

          <div className="llml-dist-table-wrap">
            <Table<LlmDistBucket>
              className="llml-dist-table"
              rowKey="key"
              columns={
                [
                  {
                    title: t.distColName,
                    key: "name",
                    sorter: textSorter<LlmDistBucket>((item) =>
                      formatName ? formatName(item) : item.label || item.key,
                    ),
                    render: (_, item, idx) => {
                      const displayName = formatName
                        ? formatName(item)
                        : item.label || item.key;
                      return (
                        <span className="llml-dist-name">
                          <span
                            className="llml-swatch"
                            style={{
                              background:
                                CHART_PALETTE[idx % CHART_PALETTE.length],
                            }}
                            aria-hidden="true"
                          />
                          <span className="llml-dist-label" title={displayName}>
                            {displayName}
                          </span>
                        </span>
                      );
                    },
                  },
                  {
                    title: t.distColReqs,
                    key: "reqs",
                    className: "is-num",
                    align: "right",
                    sorter: numberSorter<LlmDistBucket>((item) => item.requests),
                    render: (_, item) => item.requests.toLocaleString(),
                  },
                  {
                    title: t.distColTokens,
                    key: "tokens",
                    className: "is-num",
                    align: "right",
                    sorter: numberSorter<LlmDistBucket>((item) => item.totalTokens),
                    render: (_, item) => formatTokenShort(item.totalTokens),
                  },
                  {
                    title: t.distColCache,
                    key: "cache",
                    className: "is-num is-cache",
                    align: "right",
                    sorter: numberSorter<LlmDistBucket>((item) => item.cacheHitRate),
                    render: (_, item) => `${item.cacheHitRate.toFixed(1)}%`,
                  },
                ] satisfies NonNullable<TableProps<LlmDistBucket>["columns"]>
              }
              dataSource={sorted.slice(0, 6)}
              pagination={false}
              /* 键盘聚焦 + 回车/空格选中与 hover 同步环形图：main 的无障碍行为原样保留在 onRow 上。 */
              onRow={(item) =>
                ({
                  tabIndex: 0,
                  className: hoverKey === item.key ? "is-hovered" : undefined,
                  onMouseEnter: () => setHoverKey(item.key),
                  onFocus: () => setHoverKey(item.key),
                  onBlur: () => setHoverKey(null),
                  onClick: () => onPickKey?.(item.key),
                  onKeyDown: (event: React.KeyboardEvent) => {
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      onPickKey?.(item.key);
                    }
                  },
                }) as React.HTMLAttributes<HTMLElement>
              }
            />
          </div>
        </div>
      )}
    </Card>
  );
}

type TrendSeriesKey =
  | "input"
  | "output"
  | "cacheWrite"
  | "cacheRead"
  | "hitRate";

export function LlmTokenTrendCard({
  points,
  t,
}: {
  points: LlmTrendBucket[];
  t: LlmLogsCopy;
}) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const gradId = useId();
  const [width, setWidth] = useState(460);
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const [visible, setVisible] = useState<Record<TrendSeriesKey, boolean>>({
    input: true,
    output: true,
    cacheWrite: true,
    cacheRead: true,
    hitRate: true,
  });

  useLayoutEffect(() => {
    const el = hostRef.current;
    if (!el) return;
    const sync = () => {
      const next = Math.round(el.getBoundingClientRect().width);
      if (next > 0) setWidth(next);
    };
    sync();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(sync);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const toggleSeries = (key: TrendSeriesKey) => {
    setVisible((prev) => {
      const next = { ...prev, [key]: !prev[key] };
      if (!Object.values(next).some(Boolean)) return prev;
      return next;
    });
  };

  const height = 260;
  const padL = 44;
  const padR = 38;
  const padT = 14;
  const padB = 30;
  const plotW = Math.max(120, width - padL - padR);
  const plotH = height - padT - padB;
  const baseY = padT + plotH;

  const maxTokens = Math.max(
    1,
    ...points.flatMap((p) => [
      visible.input ? p.uncachedInputTokens : 0,
      visible.output ? p.outputTokens : 0,
      visible.cacheWrite ? p.cacheWriteTokens : 0,
      visible.cacheRead ? p.cacheReadTokens : 0,
    ]),
  );

  const coords = points.map((p, idx) => {
    const x =
      points.length > 1
        ? padL + (idx / (points.length - 1)) * plotW
        : padL + plotW / 2;
    const yTok = (val: number) => baseY - (val / maxTokens) * plotH;
    const yRate = (pct: number) =>
      baseY - (Math.min(100, Math.max(0, pct)) / 100) * plotH;
    return {
      x,
      yIn: yTok(p.uncachedInputTokens),
      yOut: yTok(p.outputTokens),
      yCw: yTok(p.cacheWriteTokens),
      yCr: yTok(p.cacheReadTokens),
      yRate: yRate(p.cacheHitRate),
      point: p,
    };
  });

  const pathIn = buildSmoothPath(coords.map((c) => ({ x: c.x, y: c.yIn })));
  const pathOut = buildSmoothPath(coords.map((c) => ({ x: c.x, y: c.yOut })));
  const pathCw = buildSmoothPath(coords.map((c) => ({ x: c.x, y: c.yCw })));
  const pathCr = buildSmoothPath(coords.map((c) => ({ x: c.x, y: c.yCr })));
  const pathRate = buildSmoothPath(coords.map((c) => ({ x: c.x, y: c.yRate })));
  const areaCr =
    coords.length > 1
      ? `${pathCr} L ${coords[coords.length - 1].x.toFixed(1)} ${baseY.toFixed(1)} L ${coords[0].x.toFixed(1)} ${baseY.toFixed(1)} Z`
      : "";

  const labelStep = Math.max(1, Math.ceil(points.length / 6));
  const hovered =
    hoverIdx !== null && coords[hoverIdx] ? coords[hoverIdx] : null;
  const tipOnRight = hovered ? hovered.x < width * 0.56 : true;

  const seriesMeta: Array<{
    key: TrendSeriesKey;
    label: string;
    color: string;
    dashed?: boolean;
  }> = [
    { key: "input", label: t.seriesInput, color: "var(--viz-1)" },
    { key: "output", label: t.seriesOutput, color: "var(--viz-2)" },
    { key: "cacheWrite", label: t.seriesCacheWrite, color: "var(--viz-3)" },
    { key: "cacheRead", label: t.seriesCacheRead, color: "var(--viz-4)" },
    {
      key: "hitRate",
      label: t.seriesCacheHitRate,
      color: "var(--text-2)",
      dashed: true,
    },
  ];

  return (
    <Card className="llml-card llml-trend-card">
      <div className="llml-card-head">
        <h2 className="llml-card-title">{t.trendTitle}</h2>
        <div className="llml-legend">
          {seriesMeta.map((s) => (
            <button
              key={s.key}
              type="button"
              className={`llml-legend-btn${visible[s.key] ? "" : " is-off"}`}
              aria-pressed={visible[s.key]}
              onClick={() => toggleSeries(s.key)}
            >
              <span
                className={`llml-legend-line${s.dashed ? " is-dashed" : ""}`}
                style={{ borderColor: s.color }}
                aria-hidden="true"
              />
              <span>{s.label}</span>
            </button>
          ))}
        </div>
      </div>

      <div
        className="llml-trend-stage"
        ref={hostRef}
        onMouseLeave={() => setHoverIdx(null)}
      >
        {points.length === 0 ||
        points.every((p) => p.requests === 0 && p.totalTokens === 0) ? (
          <div className="llml-chart-empty">{t.noChartData}</div>
        ) : (
          <>
            <svg
              width={width}
              height={height}
              viewBox={`0 0 ${width} ${height}`}
              aria-hidden="true"
            >
              <defs>
                <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
                  <stop
                    offset="0%"
                    stopColor="var(--viz-4)"
                    stopOpacity="0.22"
                  />
                  <stop
                    offset="100%"
                    stopColor="var(--viz-4)"
                    stopOpacity="0.01"
                  />
                </linearGradient>
              </defs>

              {[0, 0.5, 1].map((frac) => {
                const y = baseY - frac * plotH;
                const tokTick = formatTokenShort(Math.round(maxTokens * frac));
                const pctTick = `${Math.round(frac * 100)}%`;
                return (
                  <g key={frac}>
                    <line
                      x1={padL}
                      y1={y}
                      x2={width - padR}
                      y2={y}
                      stroke="var(--viz-grid, var(--border-soft))"
                      strokeDasharray={frac > 0 ? "3 3" : undefined}
                    />
                    <text
                      x={padL - 6}
                      y={y + 3}
                      textAnchor="end"
                      className="llml-axis-text"
                    >
                      {tokTick}
                    </text>
                    {visible.hitRate ? (
                      <text
                        x={width - padR + 6}
                        y={y + 3}
                        textAnchor="start"
                        className="llml-axis-text"
                      >
                        {pctTick}
                      </text>
                    ) : null}
                  </g>
                );
              })}

              {visible.cacheRead && areaCr ? (
                <path d={areaCr} fill={`url(#${gradId})`} />
              ) : null}
              {visible.cacheRead ? (
                <path
                  d={pathCr}
                  fill="none"
                  stroke="var(--viz-4)"
                  strokeWidth="2"
                />
              ) : null}
              {visible.input ? (
                <path
                  d={pathIn}
                  fill="none"
                  stroke="var(--viz-1)"
                  strokeWidth="1.9"
                />
              ) : null}
              {visible.output ? (
                <path
                  d={pathOut}
                  fill="none"
                  stroke="var(--viz-2)"
                  strokeWidth="1.9"
                />
              ) : null}
              {visible.cacheWrite ? (
                <path
                  d={pathCw}
                  fill="none"
                  stroke="var(--viz-3)"
                  strokeWidth="1.6"
                />
              ) : null}
              {visible.hitRate ? (
                <path
                  d={pathRate}
                  fill="none"
                  stroke="var(--text-2)"
                  strokeWidth="1.6"
                  strokeDasharray="4 3"
                />
              ) : null}

              {coords.map((c, idx) =>
                idx % labelStep === 0 || idx === coords.length - 1 ? (
                  <text
                    key={c.point.bucket}
                    x={c.x}
                    y={height - 8}
                    textAnchor="middle"
                    className="llml-axis-text"
                  >
                    {c.point.label}
                  </text>
                ) : null,
              )}

              {hovered ? (
                <g>
                  <line
                    x1={hovered.x}
                    y1={padT}
                    x2={hovered.x}
                    y2={baseY}
                    stroke="var(--border-strong)"
                    strokeDasharray="3 3"
                  />
                  {visible.cacheRead ? (
                    <circle
                      cx={hovered.x}
                      cy={hovered.yCr}
                      r="3.5"
                      fill="var(--viz-4)"
                    />
                  ) : null}
                  {visible.input ? (
                    <circle
                      cx={hovered.x}
                      cy={hovered.yIn}
                      r="3.5"
                      fill="var(--viz-1)"
                    />
                  ) : null}
                  {visible.output ? (
                    <circle
                      cx={hovered.x}
                      cy={hovered.yOut}
                      r="3.5"
                      fill="var(--viz-2)"
                    />
                  ) : null}
                  {visible.hitRate ? (
                    <circle
                      cx={hovered.x}
                      cy={hovered.yRate}
                      r="3"
                      fill="var(--text-2)"
                    />
                  ) : null}
                </g>
              ) : null}

              {coords.map((c, idx) => {
                const sliceW =
                  coords.length > 1 ? plotW / (coords.length - 1) : plotW;
                return (
                  <rect
                    key={c.point.bucket}
                    x={c.x - sliceW / 2}
                    y={padT}
                    width={sliceW}
                    height={plotH}
                    fill="transparent"
                    onMouseEnter={() => setHoverIdx(idx)}
                  />
                );
              })}
            </svg>

            {hovered ? (
              <div
                className="llml-tooltip"
                style={
                  tipOnRight
                    ? {
                        insetInlineStart: `${Math.min(width - 190, Math.max(8, Math.round(hovered.x + 12)))}px`,
                      }
                    : {
                        insetInlineEnd: `${Math.min(width - 190, Math.max(8, Math.round(width - hovered.x + 12)))}px`,
                      }
                }
              >
                <div className="llml-tooltip-head">
                  <span>{hovered.point.bucket}</span>
                  <span>
                    {hovered.point.requests} {t.distColReqs}
                  </span>
                </div>
                <div className="llml-tooltip-row">
                  <span>{t.seriesInput}</span>
                  <strong>
                    {formatTokenShort(hovered.point.uncachedInputTokens)}
                  </strong>
                </div>
                <div className="llml-tooltip-row">
                  <span>{t.seriesOutput}</span>
                  <strong>
                    {formatTokenShort(hovered.point.outputTokens)}
                  </strong>
                </div>
                <div className="llml-tooltip-row">
                  <span>{t.seriesCacheRead}</span>
                  <strong>
                    {formatTokenShort(hovered.point.cacheReadTokens)}
                  </strong>
                </div>
                <div className="llml-tooltip-row">
                  <span>{t.seriesCacheHitRate}</span>
                  <strong>{hovered.point.cacheHitRate.toFixed(1)}%</strong>
                </div>
              </div>
            ) : null}
          </>
        )}
      </div>
    </Card>
  );
}
