import { Children, isValidElement } from 'react';
import type { ReactNode } from 'react';
import { Menu, type MenuProps } from 'antd';
import './Menu.css';

export interface AppMenuProps extends MenuProps {
  /**
   * `nav` 用于壳层导航：
   * 依然渲染 Ant Design Menu，但把宿主自定义节点转成 `items`，
   * 并用 `display: contents` 保持原布局、宽度和拖拽交互。
   */
  variant?: 'default' | 'nav';
}

type NavMenuItem = NonNullable<NonNullable<MenuProps['items']>[number]> & {
  role?: 'none';
};

function toNavItems(children: ReactNode): NavMenuItem[] {
  return Children.toArray(children).map((child, index) => {
    const key = isValidElement(child) ? child.key : undefined;
    return {
      key: key ?? `app-menu-nav-${index}`,
      label: child,
      role: 'none',
    };
  });
}

/** 统一菜单封装；`variant="nav"` 使用 AntD Menu 但不改变宿主导航布局。 */
export function AppMenu({
  variant = 'default',
  className,
  mode = 'inline',
  selectable = variant === 'nav' ? false : undefined,
  disabledOverflow = variant === 'nav' ? true : undefined,
  tabIndex = variant === 'nav' ? -1 : undefined,
  inlineIndent = variant === 'nav' ? 0 : undefined,
  role = variant === 'nav' ? 'none' : undefined,
  children,
  items,
  ...props
}: AppMenuProps) {
  const classes = ['app-menu', variant === 'nav' && 'app-menu--nav', className]
    .filter(Boolean)
    .join(' ');

  const navItems = variant === 'nav' ? toNavItems(children) : undefined;

  return (
    <Menu
      {...props}
      className={classes}
      mode={mode}
      selectable={selectable}
      disabledOverflow={disabledOverflow}
      tabIndex={tabIndex}
      inlineIndent={inlineIndent}
      role={role}
      items={variant === 'nav' ? navItems : items}
    >
      {variant === 'nav' ? null : children}
    </Menu>
  );
}
