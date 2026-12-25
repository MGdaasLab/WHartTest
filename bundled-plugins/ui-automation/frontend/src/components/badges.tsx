/**
 * 状态徽标：圆点 + 文案的轻量胶囊（WHTEST-2413 与接口测试执行记录的 at-pill 同一视觉口径）。
 * 类名保持 ua-* 前缀（styles.css 拥有 Token 值），kind 不在 PILL_KINDS 时落回中性样式。
 */
import type { ReactNode } from 'react';
import { PILL_KINDS } from '../constants';

export function Pill({ kind, label }: { kind: string; label: ReactNode }) {
  const cls = PILL_KINDS.has(kind) ? kind : 'neutral';
  return <span className={`ua-pill ua-pill--${cls}`}>{label}</span>;
}
