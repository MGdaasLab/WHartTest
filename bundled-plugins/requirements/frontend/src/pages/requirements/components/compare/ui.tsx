import type { ReactNode } from 'react';
import { Spin } from 'antd';
import { EmptyData } from '../../../../components/empty';
import type { Copy } from '../../../../i18n';

/**
 * 对照工作台共享的展示小件：沿用 legacy CSS 类（.tag--* / .prio 等），
 * 空态统一走 EmptyData；其余图标一律用 antd 图标组件，不依赖 legacy 的 SVG sprite。
 */

export function TagOk({ children }: { children: ReactNode }) {
  return <span className="tag tag--success">{children}</span>;
}

export function TagWarn({ children }: { children: ReactNode }) {
  return <span className="tag tag--warning">{children}</span>;
}

export function TagDanger({ children }: { children: ReactNode }) {
  return <span className="tag tag--danger">{children}</span>;
}

export function TagAccent({ children }: { children: ReactNode }) {
  return <span className="tag tag--accent">{children}</span>;
}

export function TagPlain({ children }: { children: ReactNode }) {
  return <span className="tag">{children}</span>;
}

export function PrioBadge({ priority }: { priority: unknown }) {
  const p = priority === 'P0' || priority === 'P2' ? priority : 'P1';
  return <span className={"prio prio--" + p}>{p}</span>;
}

/** 风险 / 严重度分档 → legacy tag 配色（与 renderCompareAlignPanel 的 sevCls 同口径）。 */
export function severityTagClass(level: unknown): string {
  if (level === 'high') return 'tag tag--danger';
  if (level === 'medium') return 'tag tag--warning';
  return 'tag tag--success';
}

export function SeverityTag({ level, copy, fallback }: { level: unknown; copy: Copy; fallback: string }) {
  const key = level === 'high' || level === 'medium' || level === 'low' ? level : null;
  const label = key ? copy.severityLabels[key] : String(level || '') || fallback;
  return <span className={severityTagClass(level)}>{label}</span>;
}

interface EmptyStateProps {
  icon: ReactNode;
  title: string;
  desc?: string;
  actions?: ReactNode;
}

export function EmptyState({ title, desc, actions }: EmptyStateProps) {
  return (
    <EmptyData module="requirements" variant="plain" title={title} description={desc ?? ""}>
      {actions}
    </EmptyData>
  );
}

/** AI 运行中状态（与 legacy renderAiRunningHtml 同构）：转圈 + 标题 + 提示。 */
export function AiRunningState({ title, hint }: { title: string; hint: string }) {
  return (
    <div className="ai-running-state" role="status" aria-live="polite">
      <Spin size="large" aria-label={title} />
      <div className="ai-running-title">{title}</div>
      <div className="ai-running-hint">{hint}</div>
    </div>
  );
}
