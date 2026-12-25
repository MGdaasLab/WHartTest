import {
  forwardRef,
  isValidElement,
  useMemo,
  useState,
  type ChangeEventHandler,
  type ElementRef,
  type Key,
  type ReactNode,
} from 'react';
import { Tree, type TreeProps } from 'antd';
import { AppSearch } from '../search';

export type AppTreeRef = ElementRef<typeof Tree>;

export interface AppTreeProps extends TreeProps {
  /** 是否在树上方显示搜索框；默认关闭，由调用方按场景开启。 */
  showSearch?: boolean;
  /** 搜索框占位文案；开启搜索时应由调用方传入双语文案。 */
  searchPlaceholder?: string;
  /** 搜索词变化回调；树数据默认按节点标题过滤。 */
  onSearchChange?: (value: string) => void;
}

type TreeDataNode = NonNullable<TreeProps['treeData']>[number];

/** ReactNode 标题抽成纯文本；简单节点可被内置搜索匹配。 */
function getNodeText(value: ReactNode, data?: TreeDataNode): string {
  if (value === null || value === undefined || typeof value === 'boolean') return '';
  if (typeof value === 'string' || typeof value === 'number') return String(value);
  if (Array.isArray(value)) return value.map((item) => getNodeText(item, data)).join(' ');

  if (isValidElement(value)) {
    return getNodeText((value.props as { children?: ReactNode }).children, data);
  }
  return '';
}

function nodeText(node: TreeDataNode): string {
  const customText = (node as { searchText?: unknown }).searchText;
  if (typeof customText === 'string') return customText;

  const title = node.title;
  if (typeof title === 'function') {
    return getNodeText((title as (data: TreeDataNode) => ReactNode)(node), node);
  }
  return getNodeText(title, node);
}

function filterTree(nodes: TreeDataNode[], query: string): TreeDataNode[] {
  const result: TreeDataNode[] = [];

  for (const node of nodes) {
    const children = Array.isArray(node.children) ? filterTree(node.children, query) : undefined;
    const matched = nodeText(node).toLowerCase().includes(query) || (children?.length ?? 0) > 0;
    if (matched) result.push(children?.length ? { ...node, children } : node);
  }

  return result;
}

function collectParentKeys(nodes: TreeDataNode[]): Key[] {
  const keys: Key[] = [];

  for (const node of nodes) {
    if (Array.isArray(node.children) && node.children.length > 0) {
      keys.push(node.key);
      keys.push(...collectParentKeys(node.children));
    }
  }

  return keys;
}

/** 统一树封装：默认占满整行，便于点击与键盘操作；可选内置标题搜索。 */
export const AppTree = forwardRef<AppTreeRef, AppTreeProps>(function AppTree(
  {
    showSearch = false,
    searchPlaceholder,
    onSearchChange,
    blockNode = true,
    treeData = [],
    className,
    ...props
  },
  ref,
) {
  const [searchValue, setSearchValue] = useState('');
  const query = searchValue.trim().toLowerCase();

  const visibleTreeData = useMemo(() => {
    if (!showSearch || !query) return treeData;
    return filterTree(treeData, query);
  }, [showSearch, query, treeData]);

  // Search results must reveal all ancestor branches, including when the caller normally keeps
  // expansion controlled. Once the query is cleared, the caller's own expansion state resumes.
  const searchActive = showSearch && query.length > 0;
  const searchExpandedKeys = useMemo(
    () => (searchActive ? collectParentKeys(visibleTreeData) : undefined),
    [searchActive, visibleTreeData],
  );
  const externalExpandedKeys = props.expandedKeys;
  const expandedKeys = useMemo(() => {
    if (!searchActive) return undefined;
    if (!externalExpandedKeys) return searchExpandedKeys;
    return Array.from(new Set([...externalExpandedKeys, ...(searchExpandedKeys ?? [])]));
  }, [searchActive, externalExpandedKeys, searchExpandedKeys]);

  const handleSearchChange: ChangeEventHandler<HTMLInputElement> = (event) => {
    const value = event.currentTarget.value;
    setSearchValue(value);
    onSearchChange?.(value);
  };

  const wrapperClassName = ['app-tree-shell', showSearch && 'app-tree-shell--search']
    .filter(Boolean)
    .join(' ');

  return (
    <div className={wrapperClassName}>
      {showSearch && (
        <div className="app-tree-search">
          <AppSearch
            className="app-tree-search__input"
            block
            aria-label={searchPlaceholder}
            placeholder={searchPlaceholder}
            onChange={handleSearchChange}
          />
        </div>
      )}
      <Tree
        ref={ref}
        {...props}
        {...(expandedKeys ? { expandedKeys } : {})}
        treeData={visibleTreeData}
        className={className}
        blockNode={blockNode}
      />
    </div>
  );
});