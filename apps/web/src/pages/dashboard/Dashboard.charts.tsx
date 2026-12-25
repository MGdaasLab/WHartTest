import { useId, useLayoutEffect, useRef, useState } from 'react';
import { formatCompactCount } from '../../lib/format';
import type { DailyTrendPoint, TokenSegmentKey, TrendMode } from './Dashboard.types';

export function DonutChart({
  size = 120,
  strokeWidth = 13,
  segments,
  centerValue,
  centerUnit,
  activeKey = null,
  onHoverKey,
}: {
  size?: number;
  strokeWidth?: number;
  segments: Array<{ key: string; label?: string; count: number; color: string }>;
  centerValue: string;
  centerUnit: string;
  activeKey?: string | null;
  onHoverKey?: (key: string | null) => void;
}) {
  const half = size / 2;
  const r = half - strokeWidth / 2 - 3;
  const circ = 2 * Math.PI * r;
  const total = segments.reduce((sum, seg) => sum + (seg.count > 0 ? seg.count : 0), 0);

  let offset = 0;
  const arcs =
    total > 0
      ? segments
          .filter((s) => s.count > 0)
          .map((s) => {
            const len = (s.count / total) * circ;
            const dashOffset = -offset;
            const pct = Math.round((s.count / total) * 100);
            offset += len;
            return { ...s, len, dashOffset, pct };
          })
      : [];

  const activeSeg = activeKey ? segments.find((s) => s.key === activeKey) : undefined;
  const activePct = activeSeg && total > 0 ? Math.round((activeSeg.count / total) * 100) : 0;
  const displayVal = activeSeg ? formatCompactCount(activeSeg.count) : centerValue;
  const activeLabel = activeSeg ? activeSeg.label || activeSeg.key : '';
  const activePctText = activeSeg ? `${activePct}%` : null;

  return (
    <div
      className="ap-donut-wrap"
      style={{ width: size, height: size }}
      onMouseLeave={() => onHoverKey?.(null)}
    >
      <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} aria-hidden="true">
        <circle cx={half} cy={half} r={r} fill="none" stroke="var(--viz-track, var(--border-soft))" strokeWidth={strokeWidth} />
        <g transform={`rotate(-90 ${half} ${half})`}>
          {arcs.map((arc) => {
            const isFocused = activeKey === arc.key;
            const isDimmed = activeKey !== null && !isFocused;
            const gap = arcs.length > 1 ? 2.4 : 0;
            const visibleLen = Math.max(1.5, arc.len - gap);
            return (
              <circle
                key={arc.key}
                className="ap-donut-arc"
                cx={half}
                cy={half}
                r={r}
                fill="none"
                stroke={arc.color}
                strokeWidth={isFocused ? strokeWidth + 2 : strokeWidth}
                opacity={isDimmed ? 0.35 : 1}
                strokeDasharray={`${visibleLen} ${circ}`}
                strokeDashoffset={arc.dashOffset - gap / 2}
                onMouseEnter={() => onHoverKey?.(arc.key)}
              />
            );
          })}
        </g>
      </svg>
      <div className="chart-donut-center">
        <span className="ap-donut-val">{displayVal}</span>
        {activeSeg ? (
          <span className="ap-donut-unit is-active">
            <span className="ap-donut-unit-label">{activeLabel}</span>
            <span className="ap-donut-unit-pct">{activePctText}</span>
          </span>
        ) : (
          <span className="ap-donut-unit">{centerUnit}</span>
        )}
      </div>
    </div>
  );
}

function buildSmoothPath(points: Array<{ x: number; y: number }>): string {
  if (points.length === 0) return '';
  if (points.length === 1) return `M ${points[0].x} ${points[0].y}`;
  let d = `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
  for (let i = 0; i < points.length - 1; i += 1) {
    const curr = points[i];
    const next = points[i + 1];
    const midX = ((curr.x + next.x) / 2).toFixed(1);
    d += ` C ${midX} ${curr.y.toFixed(1)}, ${midX} ${next.y.toFixed(1)}, ${next.x.toFixed(1)} ${next.y.toFixed(1)}`;
  }
  return d;
}

export interface TrendTooltipLabels {
  total: string;
  uncachedInput: string;
  cacheRead: string;
  tokenOutput: string;
  cacheWrite: string;
  aiCalls: string;
  toolCalls: string;
  tokens: string;
}

export function MultiTrendChart({
  points,
  mode,
  hoveredIdx,
  hoveredSeg,
  labels,
  onHover,
}: {
  points: DailyTrendPoint[];
  mode: TrendMode;
  hoveredIdx: number | null;
  hoveredSeg: TokenSegmentKey | null;
  labels: TrendTooltipLabels;
  onHover: (idx: number | null, seg?: TokenSegmentKey | null) => void;
}) {
  const gradId = useId();
  const wrapRef = useRef<HTMLDivElement>(null);
  const [wrapSize, setWrapSize] = useState({ width: 560, height: 186 });

  useLayoutEffect(() => {
    const el = wrapRef.current;
    if (!el) return undefined;
    const syncSize = () => {
      const nextWidth = Math.round(el.clientWidth);
      const nextHeight = Math.max(186, Math.round(el.clientHeight));
      setWrapSize((prev) => {
        if (nextWidth < 240) return prev;
        return prev.width === nextWidth && prev.height === nextHeight
          ? prev
          : { width: nextWidth, height: nextHeight };
      });
    };
    syncSize();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(syncSize);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  const width = Math.max(360, wrapSize.width);
  const height = Math.max(186, wrapSize.height);
  const padX = 28;
  const padTop = 18;
  const padBottom = 30;
  const plotW = width - padX * 2;
  const plotH = height - padTop - padBottom;
  const baselineY = padTop + plotH;

  const totals = points.map((p) => {
    if (mode === 'tokens') {
      const uncached = Math.max(0, p.inputTokens - p.cacheReadTokens);
      const cacheRead = Math.min(p.cacheReadTokens, p.inputTokens || p.cacheReadTokens);
      const split = p.inputTokens + p.outputTokens;
      return Math.max(p.tokens, split, uncached + cacheRead + p.outputTokens);
    }
    return p[mode];
  });

  const seriesMax =
    mode === 'tokens'
      ? Math.max(
          1,
          ...points.flatMap((p) => {
            const uncached = Math.max(0, p.inputTokens - p.cacheReadTokens);
            const cacheRead = Math.min(p.cacheReadTokens, p.inputTokens || p.cacheReadTokens);
            return [uncached, cacheRead, p.outputTokens];
          }),
        )
      : Math.max(1, ...totals);
  const stepX = points.length > 1 ? plotW / (points.length - 1) : 0;

  const coords = points.map((p, idx) => {
    const total = totals[idx];
    const x = points.length > 1 ? padX + idx * stepX : padX + plotW / 2;
    const uncachedIn = Math.max(0, p.inputTokens - p.cacheReadTokens);
    const cacheRead = Math.min(p.cacheReadTokens, p.inputTokens || p.cacheReadTokens);
    const outTok = p.outputTokens;
    const y = baselineY - (total / seriesMax) * plotH;
    const yIn = baselineY - (uncachedIn / seriesMax) * plotH;
    const yCache = baselineY - (cacheRead / seriesMax) * plotH;
    const yOut = baselineY - (outTok / seriesMax) * plotH;
    return {
      x,
      y,
      yIn,
      yCache,
      yOut,
      total,
      uncachedIn,
      cacheRead,
      outTok,
      cacheWrite: p.cacheWriteTokens,
      aiCalls: p.aiCalls,
      toolCalls: p.toolCalls,
      tokens: p.tokens,
      date: p.date || p.label,
      label: p.label,
    };
  });

  const buildAreaPath = (pathD: string) =>
    pathD && coords.length > 0
      ? `${pathD} L ${coords[coords.length - 1].x.toFixed(1)} ${baselineY.toFixed(1)} L ${coords[0].x.toFixed(1)} ${baselineY.toFixed(1)} Z`
      : '';

  const linePath = buildSmoothPath(coords);
  const areaPath = buildAreaPath(linePath);

  const tokenSeries: Array<{
    key: TokenSegmentKey;
    label: string;
    color: string;
    gradId: string;
    points: Array<{ x: number; y: number; value: number }>;
    linePath: string;
    areaPath: string;
  }> =
    mode === 'tokens'
      ? (
          [
            {
              key: 'in' as const,
              label: labels.uncachedInput,
              color: 'var(--dash-slate, var(--text-3))',
              getY: (c: (typeof coords)[number]) => c.yIn,
              getVal: (c: (typeof coords)[number]) => c.uncachedIn,
            },
            {
              key: 'cache' as const,
              label: labels.cacheRead,
              color: 'var(--dash-blue, var(--accent))',
              getY: (c: (typeof coords)[number]) => c.yCache,
              getVal: (c: (typeof coords)[number]) => c.cacheRead,
            },
            {
              key: 'out' as const,
              label: labels.tokenOutput,
              color: 'var(--dash-spring, var(--success))',
              getY: (c: (typeof coords)[number]) => c.yOut,
              getVal: (c: (typeof coords)[number]) => c.outTok,
            },
          ] as const
        ).map((s) => {
          const pts = coords.map((c) => ({ x: c.x, y: s.getY(c), value: s.getVal(c) }));
          const lp = buildSmoothPath(pts);
          return {
            key: s.key,
            label: s.label,
            color: s.color,
            gradId: `${gradId}-tok-${s.key}`,
            points: pts,
            linePath: lp,
            areaPath: buildAreaPath(lp),
          };
        })
      : [];

  const lineGradId = `${gradId}-stroke`;
  const lineColor =
    mode === 'toolCalls'
      ? 'var(--dash-azure, var(--accent-active))'
      : 'var(--dash-blue, var(--viz-line))';
  const lineEndColor = 'var(--dash-sky, var(--viz-line-end))';
  const rgbToken = 'var(--viz-1-rgb)';
  const activeIdx = hoveredIdx ?? coords.length - 1;
  const hoveredCoord = hoveredIdx !== null && coords[hoveredIdx] ? coords[hoveredIdx] : null;
  const isSingleDay = coords.length === 1;
  // 热区宽不得超过 stepX：长区间密集时最小宽会让相邻列重叠，SVG 后绘者覆盖前者，
  // 指针会命中更晚的日期（WHTEST-767）。取 stepX 时各列首尾相接，命中即最近一天。
  const colHitW = coords.length > 1 ? stepX : Math.max(80, plotW * 0.45);
  const maxXLabels = Math.max(2, Math.floor(plotW / 66));
  const xLabelStride =
    coords.length <= maxXLabels ? 1 : Math.ceil((coords.length - 1) / (maxXLabels - 1));

  const pctText = (part: number, sum: number): string => {
    if (sum <= 0 || part <= 0) return '0%';
    const raw = (part / sum) * 100;
    return raw >= 10 ? `${Math.round(raw)}%` : `${raw.toFixed(1)}%`;
  };

  return (
    <div ref={wrapRef} className="ap-chart-wrap" onMouseLeave={() => onHover(null, null)}>
      <svg
        className="ap-chart-svg"
        viewBox={`0 0 ${width} ${height}`}
        role="group"
        aria-label={
          mode === 'tokens'
            ? `${labels.tokens} (${labels.uncachedInput}, ${labels.cacheRead}, ${labels.tokenOutput})`
            : mode === 'aiCalls'
              ? labels.aiCalls
              : labels.toolCalls
        }
      >
        <defs>
          <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={`rgb(${rgbToken})`} stopOpacity="0.20" />
            <stop offset="100%" stopColor={`rgb(${rgbToken})`} stopOpacity="0.00" />
          </linearGradient>
          <linearGradient id={lineGradId} gradientUnits="userSpaceOnUse" x1={padX} y1={0} x2={width - padX} y2={0}>
            <stop offset="0%" stopColor={lineColor} />
            <stop offset="100%" stopColor={lineEndColor} />
          </linearGradient>
          {tokenSeries.map((s) => (
            <linearGradient key={s.gradId} id={s.gradId} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={s.color} stopOpacity={hoveredSeg === s.key ? '0.18' : '0.09'} />
              <stop offset="100%" stopColor={s.color} stopOpacity="0.00" />
            </linearGradient>
          ))}
        </defs>

        {[0, 0.5, 1].map((ratio) => {
          const gy = padTop + plotH * ratio;
          return (
            <line
              key={ratio}
              x1={padX}
              x2={width - padX}
              y1={gy}
              y2={gy}
              stroke="var(--border-soft)"
              strokeDasharray="3 4"
            />
          );
        })}

        {/* 背景列热区：支持鼠标滑入与键盘 Tab 聚焦切换每日浮层 */}
        {coords.map((pt, idx) => (
          <rect
            key={`col-bg-${pt.label}-${idx}`}
            x={pt.x - colHitW / 2}
            y={0}
            width={colHitW}
            height={height}
            fill="transparent"
            tabIndex={0}
            role="group"
            aria-label={
              mode === 'tokens'
                ? `${pt.date}: ${labels.total} ${formatCompactCount(pt.total)}, ${labels.uncachedInput} ${formatCompactCount(pt.uncachedIn)}, ${labels.cacheRead} ${formatCompactCount(pt.cacheRead)}, ${labels.tokenOutput} ${formatCompactCount(pt.outTok)}`
                : `${pt.date}: ${formatCompactCount(pt.total)}`
            }
            className="ap-chart-col-hit"
            onMouseEnter={() => onHover(idx, null)}
            onFocus={() => onHover(idx, null)}
            onBlur={() => onHover(null, null)}
          />
        ))}

        {hoveredCoord || isSingleDay ? (
          <line
            x1={(hoveredCoord ?? coords[0]).x}
            x2={(hoveredCoord ?? coords[0]).x}
            y1={padTop - 4}
            y2={baselineY}
            stroke={mode === 'tokens' ? 'var(--border)' : lineColor}
            strokeOpacity={hoveredCoord ? (mode === 'tokens' ? 0.95 : 0.35) : 0.7}
            strokeWidth={1.2}
            strokeDasharray="3 3"
            pointerEvents="none"
          />
        ) : null}

        {mode === 'tokens' ? (
          <>
            {tokenSeries.map((s) => {
              const isDimmed = hoveredSeg !== null && hoveredSeg !== s.key;
              return s.areaPath ? (
                <path
                  key={`area-${s.key}`}
                  className="ap-chart-series-area"
                  d={s.areaPath}
                  fill={`url(#${s.gradId})`}
                  opacity={isDimmed ? 0.15 : 1}
                  pointerEvents="none"
                />
              ) : null;
            })}

            {tokenSeries.map((s) => {
              const isFocused = hoveredSeg === s.key;
              const isDimmed = hoveredSeg !== null && !isFocused;
              return s.linePath ? (
                <path
                  key={`line-${s.key}`}
                  className="ap-chart-series-line"
                  d={s.linePath}
                  fill="none"
                  stroke={s.color}
                  strokeWidth={isFocused ? 2.6 : 2.1}
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  opacity={isDimmed ? 0.22 : 1}
                  pointerEvents="none"
                />
              ) : null;
            })}

            {tokenSeries.map((s) => {
              const isFocused = hoveredSeg === s.key;
              const isDimmed = hoveredSeg !== null && !isFocused;
              return s.points.map((pt, idx) => {
                const isHoveredCol = hoveredIdx === idx;
                if (!isHoveredCol && !isFocused && !isSingleDay) return null;
                return (
                  <circle
                    key={`node-${s.key}-${idx}`}
                    className="ap-chart-node"
                    cx={pt.x}
                    cy={pt.y}
                    r={isHoveredCol ? (isFocused ? 4.8 : 4) : isSingleDay ? 4.2 : 3.2}
                    fill="var(--apple-card-bg-solid, var(--surface))"
                    stroke={s.color}
                    strokeWidth={isHoveredCol || isFocused || isSingleDay ? 2.2 : 1.9}
                    opacity={isDimmed ? 0.22 : 1}
                    style={{ cursor: 'default' }}
                    onMouseEnter={() => onHover(idx, s.key)}
                    onMouseLeave={() => onHover(idx, null)}
                  />
                );
              });
            })}
          </>
        ) : (
          <>
            {areaPath ? (
              <path d={areaPath} fill={`url(#${gradId})`} pointerEvents="none" />
            ) : null}
            {linePath ? (
              <path
                d={linePath}
                fill="none"
                stroke={`url(#${lineGradId})`}
                strokeWidth={2.2}
                strokeLinecap="round"
                strokeLinejoin="round"
                pointerEvents="none"
              />
            ) : null}
            {coords.map((pt, idx) => {
              const isActive = idx === activeIdx;
              const isHovered = hoveredIdx === idx;
              if (!isHovered && !isActive && coords.length > 14) return null;
              return (
                <circle
                  key={`pt-${pt.label}-${idx}`}
                  className="ap-chart-node"
                  cx={pt.x}
                  cy={pt.y}
                  r={isHovered ? 4.8 : isActive ? 3.8 : 2.8}
                  fill="var(--apple-card-bg-solid, var(--surface))"
                  stroke={lineColor}
                  strokeWidth={isHovered ? 2.4 : isActive ? 2.2 : 1.9}
                  style={{ cursor: 'default' }}
                  onMouseEnter={() => onHover(idx, null)}
                />
              );
            })}
          </>
        )}

        {coords.map((pt, idx) => {
          const isLast = idx === coords.length - 1;
          const isHovered = hoveredIdx === idx;
          const showTick =
            xLabelStride === 1 ||
            idx === 0 ||
            isLast ||
            (idx % xLabelStride === 0 && coords.length - 1 - idx >= Math.ceil(xLabelStride / 2));
          if (!showTick) return null;
          return (
            <text
              key={`xlabel-${pt.label}-${idx}`}
              x={pt.x}
              y={height - 8}
              textAnchor="middle"
              className={
                isHovered
                  ? 'ap-chart-xlabel is-hovered'
                  : isLast
                    ? 'ap-chart-xlabel is-today'
                    : 'ap-chart-xlabel'
              }
              pointerEvents="none"
            >
              {pt.label}
            </text>
          );
        })}
      </svg>

      {hoveredCoord && hoveredIdx !== null ? (
        <div
          className="ap-chart-tooltip"
          role="tooltip"
          data-chart-tooltip="true"
          style={
            hoveredIdx >= Math.ceil(coords.length / 2)
              ? {
                  insetInlineEnd: `${Math.round(
                    Math.max(8, Math.min(width - 252, width - hoveredCoord.x + 14)),
                  )}px`,
                }
              : {
                  insetInlineStart: `${Math.round(
                    Math.max(8, Math.min(width - 252, hoveredCoord.x + 14)),
                  )}px`,
                }
          }
        >
          <div className="ap-tt-head">
            <span className="ap-tt-date">{hoveredCoord.date}</span>
            <span className="ap-tt-total">
              {mode === 'tokens'
                ? `${labels.total} ${formatCompactCount(hoveredCoord.total)}`
                : hoveredCoord.total.toLocaleString()}
            </span>
          </div>
          {mode === 'tokens' ? (
            <div className="ap-tt-rows">
              {(() => {
                const stackSum =
                  hoveredCoord.uncachedIn + hoveredCoord.cacheRead + hoveredCoord.outTok;
                const rows: Array<{
                  key: TokenSegmentKey;
                  dot: string;
                  label: string;
                  val: number;
                }> = [
                  {
                    key: 'in',
                    dot: 'is-slate',
                    label: labels.uncachedInput,
                    val: hoveredCoord.uncachedIn,
                  },
                  {
                    key: 'cache',
                    dot: 'is-blue',
                    label: labels.cacheRead,
                    val: hoveredCoord.cacheRead,
                  },
                  {
                    key: 'out',
                    dot: 'is-green',
                    label: labels.tokenOutput,
                    val: hoveredCoord.outTok,
                  },
                ];
                return rows.map((row) => (
                  <div
                    key={row.key}
                    className={`ap-tt-row${hoveredSeg === row.key ? ' is-focused' : ''}`}
                    data-segment={row.key}
                  >
                    <span className="ap-tt-lbl">
                      <span className={`ap-dot ${row.dot}`} aria-hidden="true" />
                      <span>{row.label}</span>
                    </span>
                    <span className="ap-tt-val">
                      <b>{formatCompactCount(row.val)}</b>
                      <small>{pctText(row.val, stackSum)}</small>
                    </span>
                  </div>
                ));
              })()}
              {hoveredCoord.cacheWrite > 0 ? (
                <div className="ap-tt-row">
                  <span className="ap-tt-lbl">
                    <span className="ap-dot is-orange" aria-hidden="true" />
                    <span>{labels.cacheWrite}</span>
                  </span>
                  <span className="ap-tt-val">
                    <b>{formatCompactCount(hoveredCoord.cacheWrite)}</b>
                  </span>
                </div>
              ) : null}
            </div>
          ) : (
            <div className="ap-tt-rows">
              <div className="ap-tt-row is-focused">
                <span className="ap-tt-lbl">
                  <span
                    className={`ap-dot ${mode === 'toolCalls' ? 'is-orange' : 'is-blue'}`}
                    aria-hidden="true"
                  />
                  <span>{mode === 'aiCalls' ? labels.aiCalls : labels.toolCalls}</span>
                </span>
                <span className="ap-tt-val">
                  <b>{hoveredCoord.total.toLocaleString()}</b>
                </span>
              </div>
              <div className="ap-tt-row">
                <span className="ap-tt-lbl">
                  <span
                    className={`ap-dot ${mode === 'aiCalls' ? 'is-orange' : 'is-blue'}`}
                    aria-hidden="true"
                  />
                  <span>{mode === 'aiCalls' ? labels.toolCalls : labels.aiCalls}</span>
                </span>
                <span className="ap-tt-val">
                  <b>
                    {(mode === 'aiCalls'
                      ? hoveredCoord.toolCalls
                      : hoveredCoord.aiCalls
                    ).toLocaleString()}
                  </b>
                </span>
              </div>
              <div className="ap-tt-row">
                <span className="ap-tt-lbl">
                  <span className="ap-dot is-cyan" aria-hidden="true" />
                  <span>{labels.tokens}</span>
                </span>
                <span className="ap-tt-val">
                  <b>{formatCompactCount(hoveredCoord.tokens)}</b>
                </span>
              </div>
            </div>
          )}
        </div>
      ) : null}
    </div>
  );
}

