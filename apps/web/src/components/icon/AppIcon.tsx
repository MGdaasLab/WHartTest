import { forwardRef } from 'react';
import type { SVGProps } from 'react';
import type { LucideIcon } from 'lucide-react';
import type { TablerIcon } from '@tabler/icons-react';

export type AppIconSize = 12 | 14 | 16 | 20;

/** Lucide 与 Tabler 图标组件的联合：两者都是 forwardRef 的 24×24 SVG 组件，公共属性兼容。 */
export type AppIconGlyph = LucideIcon | TablerIcon;

export interface AppIconProps
  extends Omit<
    SVGProps<SVGSVGElement>,
    'ref' | 'size' | 'strokeWidth' | 'aria-hidden' | 'focusable'
  > {
  /** 字形组件：Lucide（如 `Search`）或 Tabler（如 `IconFilter`）。 */
  icon: AppIconGlyph;
  /** 图标尺寸档；对应 UI-DESIGN-SPEC §4.8。 */
  size?: AppIconSize;
}

/** 功能图标的统一入口：尺寸分档、标准线宽、currentColor 与 aria-hidden；Lucide / Tabler 字形均可。 */
export const AppIcon = forwardRef<SVGSVGElement, AppIconProps>(function AppIcon(
  { icon: Icon, size = 16, ...props },
  ref,
) {
  return (
    <Icon
      ref={ref}
      size={size}
      strokeWidth={1.5}
      aria-hidden="true"
      focusable={false}
      {...props}
    />
  );
});
