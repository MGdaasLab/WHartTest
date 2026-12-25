import { Search } from 'lucide-react';
import { Input, type InputProps } from 'antd';
import type { KeyboardEvent as ReactKeyboardEvent, ReactNode } from 'react';
import './Search.css';

export interface AppSearchProps extends Omit<InputProps, 'size' | 'prefix' | 'suffix'> {
  /** 控件宽度；默认 256px，`block` 时占满父容器。 */
  width?: number | string;
  /** 是否占满父容器，默认 false。 */
  block?: boolean;
  /** 输入框内的快捷键提示，例如 `⌘K`。 */
  shortcut?: ReactNode;
  /** 按下 Enter 时触发；这里不是 `Input.Search` 的按钮搜索。 */
  onSearch?: (value: string) => void;
  /** 控件高度档；默认 middle（32px）。 */
  size?: 'small' | 'middle' | 'large';
}

/** 统一搜索区域封装：外层是语义 `<search>`，内部是 Ant Design `Input`，不使用 `Input.Search`。 */
export function AppSearch({
  width = 256,
  block = false,
  shortcut,
  onSearch,
  onPressEnter,
  size = 'middle',
  className,
  style,
  ...props
}: AppSearchProps) {
  const handlePressEnter = (event: ReactKeyboardEvent<HTMLInputElement>) => {
    onPressEnter?.(event);
    if (!event.defaultPrevented) onSearch?.(event.currentTarget.value);
  };

  const classes = ['app-search', block && 'app-search--block', className]
    .filter(Boolean)
    .join(' ');

  return (
    <search className={classes} style={block ? style : { width, ...style }}>
      <Input
        {...props}
        className="app-search__input"
        size={size}
        allowClear={props.allowClear ?? true}
        enterKeyHint="search"
        prefix={<Search size={15} style={{ color: 'var(--text-ph)' }} />}
        suffix={shortcut ? <span className="app-search__shortcut">{shortcut}</span> : undefined}
        onPressEnter={handlePressEnter}
      />
    </search>
  );
}