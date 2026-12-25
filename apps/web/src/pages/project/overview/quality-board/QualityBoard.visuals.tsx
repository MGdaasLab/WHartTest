/**
 * 22 条质量指标的定制 SVG / CSS 可视化组件（零 G2 / 图表库依赖，全部颜色走 _theme.scss 语义 Token）。
 *
 * - 实时/每日指标：HeroKpiViz、DonutDistViz、ArcGaugeViz
 * - 每版本指标：BarLineComboViz（#4 #8）、StackedVersionBarViz（#9）、VersionChartViz（其余 10 条，柱状 / 折线一键切换）
 */
import { useState } from 'react';
import type { OverviewMetricData } from '../../shared/types';
import {
  ratioTone,
  summarizeVersionSeries,
  type HealthTone,
  type QualityMetricDef,
  type VersionChartMode,
  type VersionDistPoint,
  type VersionNumberPoint,
} from './QualityBoard.catalog';

function formatNumber(value: number): string {
  if (!Number.isFinite(value)) return '—';
  if (Number.isInteger(value)) return value.toLocaleString('en-US');
  return value.toFixed(Math.abs(value) < 10 ? 1 : 0);
}

function formatPercent(value: number): string {
  if (!Number.isFinite(value)) return '—';
  return Number.isInteger(value) ? `${value}` : value.toFixed(1);
}

function formatValueWithUnit(value: number, unit: string): string {
  return unit === '%' ? `${formatPercent(value)}%` : `${formatNumber(value)} ${unit}`;
}

function shortLabel(label: string, maxLen = 8): string {
  if (label.length <= maxLen) return label;
  return `${label.slice(0, maxLen - 1)}…`;
}

function toneLabel(tone: HealthTone, language: 'zh' | 'en'): string {
  if (tone === 'good') return language === 'en' ? 'Healthy' : '健康';
  if (tone === 'warn') return language === 'en' ? 'Watch' : '关注';
  if (tone === 'bad') return language === 'en' ? 'Low' : '偏低';
  return language === 'en' ? 'Pending' : '待统计';
}

function deltaBadgeText(delta: number, unit: string): string {
  const sign = delta > 0 ? '+' : '';
  const num = Number.isInteger(delta) ? String(delta) : delta.toFixed(1);
  return `${sign}${num}${unit === '%' ? 'pp' : ''}`;
}

function deltaClass(delta: number, invertTone?: boolean): string {
  if (delta === 0) return 'is-flat';
  const improved = invertTone ? delta < 0 : delta > 0;
  return improved ? 'is-up' : 'is-down';
}

function statusLabel(status: string | undefined, language: 'zh' | 'en'): string {
  if (!status) return '';
  if (language === 'en') {
    const map: Record<string, string> = {
      active: 'Active',
      locked: 'Locked',
      released: 'Released',
      archived: 'Archived',
    };
    return map[status] ?? status;
  }
  const map: Record<string, string> = {
    active: '进行中',
    locked: '已锁定',
    released: '已发布',
    archived: '已归档',
  };
  return map[status] ?? status;
}

const SLICE_TONES = [
  'var(--qb-s1)',
  'var(--qb-s2)',
  'var(--qb-s3)',
  'var(--qb-s4)',
  'var(--qb-s5)',
  'var(--qb-s6)',
] as const;

/** 优先级色阶：P0 最深，P1 / P2 依次递减。 */
const PRIORITY_TONES: Record<string, string> = {
  P0: 'var(--qb-p0)',
  P1: 'var(--qb-p1)',
  P2: 'var(--qb-p2)',
};

export function HeroKpiViz({
  def,
  data,
  language,
}: {
  def: QualityMetricDef;
  data: OverviewMetricData;
  language: 'zh' | 'en';
}) {
  const value = data.format === 'number' ? data.value : 0;
  return (
    <div className="qb-hero">
      <div className="qb-hero-main">
        <span className="qb-hero-value">{formatNumber(value)}</span>
        <span className="qb-hero-unit">{def.unit}</span>
      </div>
      <div className="qb-hero-meta">
        <span className="qb-pill">{language === 'en' ? def.periodEn : def.period}</span>
      </div>
    </div>
  );
}

export function ArcGaugeViz({
  def,
  data,
  language,
}: {
  def: QualityMetricDef;
  data: OverviewMetricData;
  language: 'zh' | 'en';
}) {
  const hasDenom = data.format === 'number' && data.total !== null && data.total > 0;
  const rawPct = data.format === 'number' ? data.value : 0;
  const clamped = hasDenom ? Math.max(0, Math.min(100, rawPct)) : 0;
  const tone = ratioTone(hasDenom ? rawPct : null, def.invertTone);

  const cx = 64;
  const cy = 62;
  const r = 46;
  const arcLen = Math.PI * r;
  const dashOffset = arcLen * (1 - clamped / 100);
  const angle = Math.PI - (clamped / 100) * Math.PI;
  const dotX = cx + r * Math.cos(angle);
  const dotY = cy - r * Math.sin(angle);

  return (
    <div className={`qb-arc-wrap is-tone-${tone}`}>
      <div className="qb-arc-stage">
        <svg className="qb-arc-svg" viewBox="0 0 128 74" aria-hidden="true">
          <path
            className="qb-arc-track"
            d={`M ${cx - r} ${cy} A ${r} ${r} 0 0 1 ${cx + r} ${cy}`}
          />
          <path
            className="qb-arc-fill"
            d={`M ${cx - r} ${cy} A ${r} ${r} 0 0 1 ${cx + r} ${cy}`}
            strokeDasharray={arcLen}
            strokeDashoffset={hasDenom ? dashOffset : arcLen}
          />
          {hasDenom ? <circle className="qb-arc-knob" cx={dotX} cy={dotY} r="4.5" /> : null}
        </svg>
        <div className="qb-arc-readout">
          {hasDenom ? (
            <>
              <span className="qb-arc-num">{formatPercent(rawPct)}</span>
              <span className="qb-arc-pct">%</span>
            </>
          ) : (
            <span className="qb-ring-empty">—</span>
          )}
        </div>
        <div className="qb-arc-bounds" aria-hidden="true">
          <span>0%</span>
          <span>100%</span>
        </div>
      </div>
      <div className="qb-viz-foot">
        <span className={`qb-status-dot is-tone-${tone}`} />
        <span className="qb-status-text">{toneLabel(tone, language)}</span>
        <span className="qb-viz-sep">·</span>
        <span className="qb-viz-period">{language === 'en' ? def.periodEn : def.period}</span>
      </div>
    </div>
  );
}

/** 跨版本柱线组合图（#4 每个版本的需求数、#8 每个版本的用例数）。 */
export function BarLineComboViz({
  def,
  data,
  focusVersionName,
  versionNameById,
  versionOrder,
  language,
}: {
  def: QualityMetricDef;
  data: OverviewMetricData;
  focusVersionName: string | null;
  versionNameById: Readonly<Record<string, string>>;
  versionOrder: readonly string[];
  language: 'zh' | 'en';
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const rawPoints = data.format === 'series' ? data.points : [];
  if (rawPoints.length === 0) {
    return (
      <div className="qb-empty-viz">
        <span>{language === 'en' ? 'No version data yet' : '暂无版本数据'}</span>
      </div>
    );
  }
  const resolveLabel = (pt: { label?: string; labelEn?: string }): string => {
    const raw = (language === 'en' && pt.labelEn ? pt.labelEn : pt.label) || '';
    return versionNameById[raw] ?? raw;
  };
  const orderMap = new Map(versionOrder.map((name, idx) => [name, idx]));
  const points =
    orderMap.size > 0 && rawPoints.some((p) => orderMap.has(resolveLabel(p)))
      ? [...rawPoints].sort((a, b) => {
          const ia = orderMap.get(resolveLabel(a)) ?? Number.MAX_SAFE_INTEGER;
          const ib = orderMap.get(resolveLabel(b)) ?? Number.MAX_SAFE_INTEGER;
          return ia - ib;
        })
      : rawPoints;
  const visible = points.slice(-12);
  const maxVal = Math.max(1, ...visible.map((p) => Number(p.value) || 0));
  const lastIdx = visible.length - 1;
  const focusIdx = focusVersionName
    ? visible.findIndex((p) => resolveLabel(p) === focusVersionName)
    : lastIdx;
  const summaryIdx = focusIdx >= 0 ? focusIdx : lastIdx;
  const summaryVal = Number(visible[summaryIdx]?.value) || 0;
  const prevVal = summaryIdx > 0 ? Number(visible[summaryIdx - 1]?.value) || 0 : null;
  const delta = prevVal !== null ? summaryVal - prevVal : null;
  const summaryLabel = visible[summaryIdx] ? resolveLabel(visible[summaryIdx]) : '';

  const vbW = 440;
  const vbH = 148;
  const padL = 32;
  const padR = 14;
  const padT = 20;
  const padB = 26;
  const innerW = vbW - padL - padR;
  const innerH = vbH - padT - padB;
  const slotW = innerW / visible.length;
  const barW = Math.min(34, Math.max(12, slotW * 0.54));
  const gradId = `qb-bar-grad-${def.id}`;
  const gradFocusId = `qb-bar-grad-focus-${def.id}`;

  const coords = visible.map((pt, i) => {
    const val = Math.max(0, Number(pt.value) || 0);
    const x = padL + i * slotW + slotW / 2;
    const h = (val / maxVal) * innerH;
    const y = padT + innerH - h;
    const label = resolveLabel(pt);
    const prev = i > 0 ? Math.max(0, Number(visible[i - 1]?.value) || 0) : null;
    return { x, y, h, val, label, delta: prev !== null ? val - prev : null };
  });

  const linePath = coords
    .map((c, i) => `${i === 0 ? 'M' : 'L'} ${c.x.toFixed(1)} ${c.y.toFixed(1)}`)
    .join(' ');
  const active = hoverIdx !== null ? coords[hoverIdx] : null;
  const yTicks = [0, 0.5, 1].map((frac) => ({
    y: padT + innerH * (1 - frac),
    val: Math.round(maxVal * frac),
  }));

  return (
    <div className="qb-vchart">
      <div className="qb-vchart-head">
        <div className="qb-vchart-stat">
          <span className="qb-vchart-num">{formatNumber(summaryVal)}</span>
          <span className="qb-vchart-unit">{def.unit}</span>
          {delta !== null ? (
            <span className={`qb-delta-pill ${deltaClass(delta)}`}>
              {deltaBadgeText(delta, def.unit)}
            </span>
          ) : null}
        </div>
        <div className="qb-vchart-meta">
          <span className="qb-vchart-ver">{shortLabel(summaryLabel, 14)}</span>
          <span className="qb-vchart-sep">·</span>
          <span>{language === 'en' ? `${visible.length} vers` : `${visible.length} 个版本`}</span>
        </div>
      </div>

      <div className="qb-vchart-stage">
        <svg className="qb-combo-svg" viewBox={`0 0 ${vbW} ${vbH}`} preserveAspectRatio="xMidYMid meet">
          <defs>
            <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" className="qb-bar-stop-top" />
              <stop offset="100%" className="qb-bar-stop-bot" />
            </linearGradient>
            <linearGradient id={gradFocusId} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" className="qb-bar-stop-focus-top" />
              <stop offset="100%" className="qb-bar-stop-focus-bot" />
            </linearGradient>
          </defs>
          {yTicks.map((t, idx) => (
            <g key={idx}>
              <line className="qb-combo-grid" x1={padL} y1={t.y} x2={vbW - padR} y2={t.y} />
              <text className="qb-axis-y" x={padL - 6} y={t.y + 3} textAnchor="end">
                {formatNumber(t.val)}
              </text>
            </g>
          ))}
          {coords.map((c, i) => {
            const isFocus = i === summaryIdx;
            return (
              <g
                key={`${c.label}-${i}`}
                className={`qb-combo-col${hoverIdx === i ? ' is-hovered' : ''}${isFocus ? ' is-focused' : ''}`}
                onMouseEnter={() => setHoverIdx(i)}
                onMouseLeave={() => setHoverIdx(null)}
              >
                <rect
                  className="qb-combo-hit"
                  x={padL + i * slotW}
                  y={padT - 8}
                  width={slotW}
                  height={innerH + padB + 8}
                />
                <rect
                  className="qb-combo-bar"
                  x={c.x - barW / 2}
                  y={c.y}
                  width={barW}
                  height={Math.max(2, c.h)}
                  rx="4"
                  fill={`url(#${isFocus ? gradFocusId : gradId})`}
                />
                {visible.length <= 10 ? (
                  <text className="qb-combo-val" x={c.x} y={Math.max(10, c.y - 6)} textAnchor="middle">
                    {formatNumber(c.val)}
                  </text>
                ) : null}
                <text
                  className={`qb-combo-label${isFocus ? ' is-focused' : ''}`}
                  x={c.x}
                  y={vbH - 8}
                  textAnchor="middle"
                >
                  {shortLabel(c.label, visible.length > 7 ? 6 : 8)}
                </text>
              </g>
            );
          })}
          {coords.length > 1 ? <path className="qb-combo-line" d={linePath} /> : null}
          {coords.map((c, i) => (
            <circle
              key={`dot-${i}`}
              className={`qb-combo-dot${hoverIdx === i ? ' is-hovered' : ''}${i === summaryIdx ? ' is-focused' : ''}`}
              cx={c.x}
              cy={c.y}
              r={hoverIdx === i ? 4.2 : i === summaryIdx ? 3.5 : 2.5}
            />
          ))}
        </svg>
        {active ? (
          <div className="qb-combo-tip">
            <span className="qb-combo-tip-name">{active.label}</span>
            <span className="qb-combo-tip-val">
              {formatNumber(active.val)} {def.unit}
            </span>
            {active.delta !== null ? (
              <span className={`qb-tip-delta ${deltaClass(active.delta)}`}>
                {deltaBadgeText(active.delta, def.unit)}
              </span>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

/**
 * 通用多版本指标看板（#5 #6 #10 #14 #15 #17 #18 #19 #21 #22）。
 * 支持一键切换 `bar`（柱状图）与 `line`（折线图+柔和渐变底）。
 */
export function VersionChartViz({
  def,
  points,
  mode,
  focusVersionId,
  language,
}: {
  def: QualityMetricDef;
  points: readonly VersionNumberPoint[];
  mode: VersionChartMode;
  focusVersionId: string | null;
  language: 'zh' | 'en';
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  if (points.length === 0) {
    return (
      <div className="qb-empty-viz">
        <span>{language === 'en' ? 'No version data yet' : '暂无版本数据'}</span>
      </div>
    );
  }

  const summary = summarizeVersionSeries(points, focusVersionId, def.unit);
  const focusedTone = ratioTone(
    def.unit === '%' ? summary.focusedValue : null,
    def.invertTone,
  );
  const toneClass = def.unit === '%' ? `is-tone-${focusedTone}` : 'is-tone-neutral';

  const vbW = 440;
  const vbH = 148;
  const padL = def.unit === '%' ? 36 : 32;
  const padR = def.targetRef !== undefined ? 42 : 14;
  const padT = 20;
  const padB = 26;
  const innerW = vbW - padL - padR;
  const innerH = vbH - padT - padB;
  const slotW = innerW / points.length;
  const barW = Math.min(36, Math.max(12, slotW * 0.52));
  const yMax = summary.yMax;
  const gradBarId = `qb-vbar-${def.id}`;
  const gradBarDimId = `qb-vbar-dim-${def.id}`;
  const gradAreaId = `qb-varea-${def.id}`;

  const coords = points.map((pt, i) => {
    const x = padL + i * slotW + slotW / 2;
    const val = pt.value;
    const clamped = val === null ? 0 : Math.max(0, Math.min(yMax, val));
    const h = val === null ? 0 : (clamped / yMax) * innerH;
    const y = padT + innerH - h;
    let delta: number | null = null;
    if (val !== null && i > 0) {
      for (let j = i - 1; j >= 0; j -= 1) {
        if (points[j].value !== null) {
          delta = Number((val - (points[j].value ?? 0)).toFixed(1));
          break;
        }
      }
    }
    return {
      x,
      y,
      h,
      val,
      label: pt.label,
      status: pt.status,
      delta,
      isFocused: i === summary.focusedIdx,
    };
  });

  // 折线分段：遇到 null（无分母/待统计）断开，不伪造跨版本直线
  const lineSegments: { line: string; area: string }[] = [];
  let run: typeof coords = [];
  const flushRun = () => {
    if (run.length === 0) return;
    const base = padT + innerH;
    const line = run
      .map((c, idx) => `${idx === 0 ? 'M' : 'L'} ${c.x.toFixed(1)} ${c.y.toFixed(1)}`)
      .join(' ');
    const area =
      run.length > 1
        ? `${line} L ${run[run.length - 1].x.toFixed(1)} ${base.toFixed(1)} L ${run[0].x.toFixed(1)} ${base.toFixed(1)} Z`
        : '';
    lineSegments.push({ line, area });
    run = [];
  };
  for (const c of coords) {
    if (c.val === null) flushRun();
    else run.push(c);
  }
  flushRun();

  const yTickFracs = [0, 0.5, 1];
  const targetY =
    def.targetRef !== undefined && def.targetRef <= yMax
      ? padT + innerH * (1 - def.targetRef / yMax)
      : null;

  const active = hoverIdx !== null ? coords[hoverIdx] : null;
  const maxLabelChars = points.length > 7 ? 6 : 9;
  const hasAnyValid = points.some((p) => p.value !== null);

  return (
    <div className={`qb-vchart ${toneClass}`}>
      <div className="qb-vchart-head">
        <div className="qb-vchart-stat">
          {summary.focusedValue !== null ? (
            <>
              <span className="qb-vchart-num">
                {def.unit === '%' ? formatPercent(summary.focusedValue) : formatNumber(summary.focusedValue)}
              </span>
              <span className="qb-vchart-unit">{def.unit}</span>
            </>
          ) : (
            <span className="qb-vchart-num is-muted">—</span>
          )}
          {summary.delta !== null ? (
            <span className={`qb-delta-pill ${deltaClass(summary.delta, def.invertTone)}`}>
              {deltaBadgeText(summary.delta, def.unit)}
            </span>
          ) : null}
          {def.unit === '%' ? (
            <span className={`qb-status-chip ${toneClass}`}>
              <span className={`qb-status-dot ${toneClass}`} />
              {toneLabel(focusedTone, language)}
            </span>
          ) : null}
        </div>
        <div className="qb-vchart-meta">
          {summary.focusedLabel ? (
            <span className="qb-vchart-ver">{shortLabel(summary.focusedLabel, 14)}</span>
          ) : null}
          <span className="qb-vchart-sep">·</span>
          <span>{language === 'en' ? `${points.length} vers` : `${points.length} 个版本`}</span>
        </div>
      </div>

      <div className="qb-vchart-stage">
        <svg className="qb-combo-svg" viewBox={`0 0 ${vbW} ${vbH}`} preserveAspectRatio="xMidYMid meet">
          <defs>
            <linearGradient id={gradBarId} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" className="qb-bar-stop-focus-top" />
              <stop offset="100%" className="qb-bar-stop-focus-bot" />
            </linearGradient>
            <linearGradient id={gradBarDimId} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" className="qb-bar-stop-top" />
              <stop offset="100%" className="qb-bar-stop-bot" />
            </linearGradient>
            <linearGradient id={gradAreaId} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" className="qb-area-stop-top" />
              <stop offset="100%" className="qb-area-stop-bot" />
            </linearGradient>
          </defs>

          {yTickFracs.map((frac) => {
            const gy = padT + innerH * (1 - frac);
            const val = yMax * frac;
            return (
              <g key={frac}>
                <line className="qb-combo-grid" x1={padL} y1={gy} x2={vbW - padR} y2={gy} />
                <text className="qb-axis-y" x={padL - 6} y={gy + 3} textAnchor="end">
                  {def.unit === '%' ? `${Math.round(val)}%` : formatNumber(Number(val.toFixed(1)))}
                </text>
              </g>
            );
          })}

          {targetY !== null ? (
            <g className="qb-target-ref">
              <line
                className="qb-target-line"
                x1={padL}
                y1={targetY}
                x2={vbW - padR}
                y2={targetY}
              />
              <text className="qb-target-label" x={vbW - padR + 5} y={targetY + 3} textAnchor="start">
                {`${def.targetRef}%`}
              </text>
            </g>
          ) : null}

          {mode === 'line' ? (
            <>
              {lineSegments.map((seg, idx) => (
                <g key={`seg-${idx}`}>
                  {seg.area ? <path d={seg.area} fill={`url(#${gradAreaId})`} /> : null}
                  {seg.line ? <path className="qb-vline-path" d={seg.line} /> : null}
                </g>
              ))}
              {hoverIdx !== null ? (
                <line
                  className="qb-crosshair"
                  x1={coords[hoverIdx].x}
                  y1={padT - 4}
                  x2={coords[hoverIdx].x}
                  y2={padT + innerH}
                />
              ) : null}
            </>
          ) : null}

          {coords.map((c, i) => {
            const isHovered = hoverIdx === i;
            return (
              <g
                key={`${c.label}-${i}`}
                className={`qb-combo-col${isHovered ? ' is-hovered' : ''}${c.isFocused ? ' is-focused' : ''}`}
                onMouseEnter={() => setHoverIdx(i)}
                onMouseLeave={() => setHoverIdx(null)}
              >
                <rect
                  className="qb-combo-hit"
                  x={padL + i * slotW}
                  y={padT - 8}
                  width={slotW}
                  height={innerH + padB + 8}
                />
                {mode === 'bar' ? (
                  c.val === null ? (
                    <rect
                      className="qb-bar-placeholder"
                      x={c.x - barW / 2}
                      y={padT + innerH - 6}
                      width={barW}
                      height={6}
                      rx="2"
                    />
                  ) : (
                    <rect
                      className="qb-combo-bar"
                      x={c.x - barW / 2}
                      y={c.y}
                      width={barW}
                      height={Math.max(2, c.h)}
                      rx="4"
                      fill={`url(#${c.isFocused ? gradBarId : gradBarDimId})`}
                    />
                  )
                ) : c.val !== null ? (
                  <>
                    {c.isFocused ? (
                      <circle className="qb-vline-halo" cx={c.x} cy={c.y} r="7.5" />
                    ) : null}
                    <circle
                      className={`qb-vline-dot${isHovered ? ' is-hovered' : ''}${c.isFocused ? ' is-focused' : ''}`}
                      cx={c.x}
                      cy={c.y}
                      r={isHovered ? 4.8 : c.isFocused ? 4.2 : 3.2}
                    />
                  </>
                ) : (
                  <circle className="qb-vline-null" cx={c.x} cy={padT + innerH} r="2.2" />
                )}

                {c.val !== null && points.length <= 8 ? (
                  <text
                    className={`qb-combo-val${c.isFocused ? ' is-focused' : ''}`}
                    x={c.x}
                    y={Math.max(10, c.y - (mode === 'line' ? 9 : 6))}
                    textAnchor="middle"
                  >
                    {def.unit === '%' ? `${formatPercent(c.val)}%` : formatNumber(c.val)}
                  </text>
                ) : null}

                <text
                  className={`qb-combo-label${c.isFocused ? ' is-focused' : ''}`}
                  x={c.x}
                  y={vbH - 8}
                  textAnchor="middle"
                >
                  {shortLabel(c.label, maxLabelChars)}
                </text>
              </g>
            );
          })}

          {!hasAnyValid ? (
            <text className="qb-chart-no-data" x={padL + innerW / 2} y={padT + innerH / 2} textAnchor="middle">
              {language === 'en' ? 'Awaiting data across versions' : '各版本暂无有效数据'}
            </text>
          ) : null}
        </svg>

        {active ? (
          <div className="qb-combo-tip">
            <span className="qb-combo-tip-name">
              {active.label}
              {active.status ? ` · ${statusLabel(active.status, language)}` : ''}
            </span>
            <span className="qb-combo-tip-val">
              {active.val === null ? (language === 'en' ? 'Pending' : '待统计') : formatValueWithUnit(active.val, def.unit)}
            </span>
            {active.delta !== null ? (
              <span className={`qb-tip-delta ${deltaClass(active.delta, def.invertTone)}`}>
                {deltaBadgeText(active.delta, def.unit)}
              </span>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

/** 每版本堆叠柱状图（#9 用例优先级分布 P0 / P1 / P2）。 */
export function StackedVersionBarViz({
  def,
  points,
  focusVersionId,
  language,
}: {
  def: QualityMetricDef;
  points: readonly VersionDistPoint[];
  focusVersionId: string | null;
  language: 'zh' | 'en';
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const [spotSeries, setSpotSeries] = useState<string | null>(null);

  if (points.length === 0) {
    return (
      <div className="qb-empty-viz">
        <span>{language === 'en' ? 'No version data yet' : '暂无版本数据'}</span>
      </div>
    );
  }

  // 汇总全部版本里出现过的优先级键（保持 P0 / P1 / P2 顺序）
  const seriesKeys: { key: string; label: string; color: string }[] = [];
  const seenKey = new Set<string>();
  for (const pt of points) {
    for (const item of pt.items) {
      if (!seenKey.has(item.label)) {
        seenKey.add(item.label);
        seriesKeys.push({
          key: item.label,
          label: (language === 'en' && item.labelEn ? item.labelEn : item.label) || item.label,
          color:
            PRIORITY_TONES[item.label.toUpperCase()] ??
            SLICE_TONES[seriesKeys.length % SLICE_TONES.length],
        });
      }
    }
  }
  if (seriesKeys.length === 0) {
    return (
      <div className="qb-empty-viz">
        <span>{language === 'en' ? 'No distribution data yet' : '暂无分布数据'}</span>
      </div>
    );
  }

  const maxTotal = Math.max(
    1,
    ...points.map((pt) => pt.items.reduce((sum, item) => sum + Math.max(0, Number(item.value) || 0), 0)),
  );
  const focusIdx = focusVersionId
    ? points.findIndex((p) => p.versionId === focusVersionId)
    : points.length - 1;
  const summaryIdx = focusIdx >= 0 ? focusIdx : points.length - 1;

  const vbW = 540;
  const vbH = 146;
  const padL = 32;
  const padR = 14;
  const padT = 20;
  const padB = 26;
  const innerW = vbW - padL - padR;
  const innerH = vbH - padT - padB;
  const slotW = innerW / points.length;
  const barW = Math.min(44, Math.max(14, slotW * 0.56));

  const cols = points.map((pt, i) => {
    const x = padL + i * slotW + slotW / 2;
    const total = pt.items.reduce((sum, item) => sum + Math.max(0, Number(item.value) || 0), 0);
    let yCursor = padT + innerH;
    const segments = seriesKeys.map((sk) => {
      const found = pt.items.find((it) => it.label === sk.key);
      const value = Math.max(0, Number(found?.value) || 0);
      const h = total > 0 && value > 0 ? Math.max(2, (value / maxTotal) * innerH) : 0;
      const y = yCursor - h;
      yCursor = y;
      const pct = total > 0 ? Math.round((value / total) * 100) : 0;
      return { ...sk, value, pct, y, h };
    });
    return {
      x,
      topY: yCursor,
      total,
      label: pt.label,
      status: pt.status,
      segments,
      isFocused: i === summaryIdx,
    };
  });

  const active = hoverIdx !== null ? cols[hoverIdx] : null;
  const yTicks = [0, 0.5, 1].map((frac) => ({
    y: padT + innerH * (1 - frac),
    val: Math.round(maxTotal * frac),
  }));

  return (
    <div className="qb-vchart">
      <div className="qb-vchart-head">
        <div className="qb-stack-legend">
          {seriesKeys.map((sk) => (
            <button
              key={sk.key}
              type="button"
              className={`qb-stack-legend-btn${spotSeries === sk.key ? ' is-active' : ''}${spotSeries && spotSeries !== sk.key ? ' is-dim' : ''}`}
              onMouseEnter={() => setSpotSeries(sk.key)}
              onMouseLeave={() => setSpotSeries(null)}
              onClick={() => setSpotSeries((prev) => (prev === sk.key ? null : sk.key))}
            >
              <span className="qb-legend-dot" style={{ background: sk.color }} />
              {sk.label}
            </button>
          ))}
        </div>
        <div className="qb-vchart-meta">
          <span className="qb-vchart-ver">{shortLabel(cols[summaryIdx]?.label ?? '', 14)}</span>
          <span className="qb-vchart-sep">·</span>
          <span>
            {formatNumber(cols[summaryIdx]?.total ?? 0)} {def.unit}
          </span>
        </div>
      </div>

      <div className="qb-vchart-stage">
        <svg className="qb-combo-svg" viewBox={`0 0 ${vbW} ${vbH}`} preserveAspectRatio="xMidYMid meet">
          {yTicks.map((t, idx) => (
            <g key={idx}>
              <line className="qb-combo-grid" x1={padL} y1={t.y} x2={vbW - padR} y2={t.y} />
              <text className="qb-axis-y" x={padL - 6} y={t.y + 3} textAnchor="end">
                {formatNumber(t.val)}
              </text>
            </g>
          ))}

          {cols.map((col, i) => {
            const isHovered = hoverIdx === i;
            return (
              <g
                key={`${col.label}-${i}`}
                className={`qb-combo-col${isHovered ? ' is-hovered' : ''}${col.isFocused ? ' is-focused' : ''}`}
                onMouseEnter={() => setHoverIdx(i)}
                onMouseLeave={() => setHoverIdx(null)}
              >
                <rect
                  className="qb-combo-hit"
                  x={padL + i * slotW}
                  y={padT - 8}
                  width={slotW}
                  height={innerH + padB + 8}
                />
                {col.isFocused ? (
                  <rect
                    className="qb-stack-focus-bg"
                    x={col.x - barW / 2 - 4}
                    y={padT - 2}
                    width={barW + 8}
                    height={innerH + 4}
                    rx="6"
                  />
                ) : null}
                {col.segments.map((seg) =>
                  seg.h > 0 ? (
                    <rect
                      key={seg.key}
                      className={`qb-stack-seg${spotSeries && spotSeries !== seg.key ? ' is-dim' : ''}`}
                      x={col.x - barW / 2}
                      y={seg.y}
                      width={barW}
                      height={seg.h}
                      rx="2"
                      fill={seg.color}
                    />
                  ) : null,
                )}
                {col.total > 0 && points.length <= 10 ? (
                  <text
                    className={`qb-combo-val${col.isFocused ? ' is-focused' : ''}`}
                    x={col.x}
                    y={Math.max(10, col.topY - 6)}
                    textAnchor="middle"
                  >
                    {formatNumber(col.total)}
                  </text>
                ) : null}
                <text
                  className={`qb-combo-label${col.isFocused ? ' is-focused' : ''}`}
                  x={col.x}
                  y={vbH - 8}
                  textAnchor="middle"
                >
                  {shortLabel(col.label, points.length > 7 ? 6 : 9)}
                </text>
              </g>
            );
          })}
        </svg>

        {active ? (
          <div className="qb-combo-tip qb-stack-tip">
            <span className="qb-combo-tip-name">{active.label}</span>
            <span className="qb-stack-tip-items">
              {active.segments.map((s) => (
                <span key={s.key} className="qb-stack-tip-item">
                  <span className="qb-legend-dot" style={{ background: s.color }} />
                  {s.label}: <strong>{formatNumber(s.value)}</strong>
                </span>
              ))}
            </span>
          </div>
        ) : null}
      </div>
    </div>
  );
}

/** 实时环形分布图（#2 版本状态分布）。 */
export function DonutDistViz({
  data,
  language,
}: {
  data: OverviewMetricData;
  language: 'zh' | 'en';
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const rawItems = data.format === 'distribution' ? data.items : [];
  const total = rawItems.reduce((sum, item) => sum + Math.max(0, Number(item.value) || 0), 0);
  if (rawItems.length === 0) {
    return (
      <div className="qb-empty-viz">
        <span>{language === 'en' ? 'No data yet' : '暂无分布数据'}</span>
      </div>
    );
  }

  const slices = rawItems.map((item, idx) => {
    const value = Math.max(0, Number(item.value) || 0);
    const pct = total > 0 ? Math.round((value / total) * 100) : 0;
    const label = (language === 'en' && item.labelEn ? item.labelEn : item.label) || '';
    const color = SLICE_TONES[idx % SLICE_TONES.length];
    return { label, value, pct, color };
  });

  const radius = 39;
  const circ = 2 * Math.PI * radius;
  const gap = slices.filter((s) => s.value > 0).length > 1 ? 2.5 : 0;
  let offsetAcc = 0;

  const active = hoverIdx !== null ? slices[hoverIdx] : null;

  return (
    <div className="qb-donut">
      <div className="qb-donut-ring">
        <svg className="qb-donut-svg" viewBox="0 0 100 100" aria-hidden="true">
          <circle className="qb-donut-track" cx="50" cy="50" r={radius} />
          {slices.map((s, idx) => {
            if (total <= 0 || s.value <= 0) return null;
            const segLen = Math.max(1, (s.value / total) * circ - gap);
            const dashOffset = -offsetAcc;
            offsetAcc += (s.value / total) * circ;
            return (
              <circle
                key={`${s.label}-${idx}`}
                className={`qb-donut-seg${hoverIdx === idx ? ' is-hovered' : ''}`}
                cx="50"
                cy="50"
                r={radius}
                stroke={s.color}
                strokeDasharray={`${segLen} ${circ}`}
                strokeDashoffset={dashOffset}
                transform="rotate(-90 50 50)"
                onMouseEnter={() => setHoverIdx(idx)}
                onMouseLeave={() => setHoverIdx(null)}
              />
            );
          })}
        </svg>
        <div className="qb-donut-center">
          <span className="qb-donut-total">{formatNumber(active ? active.value : total)}</span>
          <span className="qb-donut-sub">
            {active ? `${active.label} · ${active.pct}%` : language === 'en' ? 'Total' : '总计'}
          </span>
        </div>
      </div>
      <div className="qb-donut-legend">
        {slices.map((s, idx) => (
          <div
            key={`${s.label}-${idx}`}
            className={`qb-legend-row${hoverIdx === idx ? ' is-hovered' : ''}`}
            onMouseEnter={() => setHoverIdx(idx)}
            onMouseLeave={() => setHoverIdx(null)}
          >
            <div className="qb-legend-top">
              <span className="qb-legend-dot" style={{ background: s.color }} />
              <span className="qb-legend-name">{s.label}</span>
              <span className="qb-legend-val">{formatNumber(s.value)}</span>
              <span className="qb-legend-pct">{s.pct}%</span>
            </div>
            <div className="qb-legend-bar">
              <span
                className="qb-legend-bar-fill"
                style={{ width: `${s.pct}%`, background: s.color }}
              />
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
