import { forwardRef } from 'react';
import type { LucideIcon, LucideProps } from 'lucide-react';

export type AppIconSize = 12 | 14 | 16 | 20;

export interface AppIconProps
  extends Omit<
    LucideProps,
    'ref' | 'size' | 'strokeWidth' | 'aria-hidden' | 'focusable'
  > {
  /** Lucide 字形组件，例如 `Search`、`GitBranch`。 */
  icon: LucideIcon;
  /** 图标尺寸档；对应 UI-DESIGN-SPEC §4.8。 */
  size?: AppIconSize;
}

/** Lucide 图标的统一入口：尺寸分档、标准线宽、currentColor 与 aria-hidden。 */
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
