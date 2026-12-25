/**
 * 全项目统一的「选中 / 完成」对号。
 * 选中的语义用同一套字形与线宽（Check，线宽略粗于普通功能图标），尺寸按场景传；
 * 不要在业务里再写 ✓ 字符、自定义 SVG 或另 import lucide Check。
 */
import { Check } from 'lucide-react';

export interface AppCheckMarkProps {
  /** 对号边长；默认 14。 */
  size?: number;
  className?: string;
}

export function AppCheckMark({ size = 14, className }: AppCheckMarkProps) {
  return (
    <Check
      size={size}
      strokeWidth={2.2}
      className={className}
      aria-hidden="true"
      focusable="false"
    />
  );
}
