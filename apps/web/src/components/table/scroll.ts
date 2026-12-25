const TABLE_WRAPPER_SELECTOR = '.ant-table-wrapper';
const TABLE_SCROLL_SELECTOR = '.ant-table-body, .ant-table-content';

function findTableWrapperForPagination(anchor: Element | null): HTMLElement | null {
  // 内建分页本身就在 antd 表格根节点里，先取当前这张表。
  const ownedTable = anchor?.closest<HTMLElement>(TABLE_WRAPPER_SELECTOR);
  if (ownedTable) return ownedTable;

  // 独立分页脚可能在「表格包裹层 + 信息/分页页脚」的公共容器里：沿祖先向上扫描每个节点
  // 之前的兄弟子树，取最近的表格，避免多层页脚容器时漏找，也不会跳到更早的无关表。
  let node: Element | null = anchor ?? null;
  while (node) {
    let sibling = node.previousElementSibling;
    while (sibling) {
      const table = sibling.matches(TABLE_WRAPPER_SELECTOR)
        ? (sibling as HTMLElement)
        : sibling.querySelector<HTMLElement>(TABLE_WRAPPER_SELECTOR);
      if (table) return table;
      sibling = sibling.previousElementSibling;
    }
    node = node.parentElement;
  }

  return null;
}

/** 将表格垂直滚动位置和视口锚点都回到表格顶部（不改横向滚动位置）。 */
export function resetTableScrollTop(table: HTMLElement | null): void {
  if (!table) return;

  for (const scroller of table.querySelectorAll<HTMLElement>(TABLE_SCROLL_SELECTOR)) {
    scroller.scrollTop = 0;
  }

  if (typeof table.scrollIntoView === 'function') {
    table.scrollIntoView({ block: 'start', inline: 'nearest', behavior: 'auto' });
  }
}

function findScrollableAncestor(anchor: Element | null): HTMLElement | null {
  // 卡片 / 自由列表没有表格包裹层：独立分页只沿祖先找最近的纵向滚动容器。
  let node = anchor?.parentElement ?? null;
  while (node) {
    const scroller = node as HTMLElement;
    const overflowY = window.getComputedStyle(scroller).overflowY;
    if ((overflowY === 'auto' || overflowY === 'scroll') && scroller.scrollHeight > scroller.clientHeight) {
      return scroller;
    }
    node = node.parentElement;
  }

  return null;
}

/** 全局换页回顶：接受分页组件的锚点，找到同一装配块里的表格后重置滚动。 */
export function resetNearestTableScrollTop(anchor: Element | null): void {
  resetTableScrollTop(findTableWrapperForPagination(anchor));
}

/** 卡片 / 列表页的换页回顶：表格优先，否则重置最近的页面纵向滚动容器。 */
export function resetNearestListScrollTop(anchor: Element | null): void {
  const table = findTableWrapperForPagination(anchor);
  if (table) {
    resetTableScrollTop(table);
    return;
  }

  const scroller = findScrollableAncestor(anchor);
  if (scroller) {
    scroller.scrollTop = 0;
    return;
  }

  const doc = anchor?.ownerDocument ?? (typeof document === 'undefined' ? null : document);
  (doc?.scrollingElement as HTMLElement | null)?.scrollTo({ top: 0, left: 0, behavior: 'auto' });
}
