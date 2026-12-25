import { useRef } from 'react';
import { Pagination, type PaginationProps } from 'antd';
import { resetNearestListScrollTop } from '../table/scroll';
import './Pagination.css';

export type AppPaginationProps = PaginationProps;

/** 全局统一的每页条数选项：所有分页 size changer（ant-pagination-options）固定用这组。 */
export const DEFAULT_PAGE_SIZE = 20;
export const PAGE_SIZE_OPTIONS: number[] = [10, 20, 50, 100, 200];

/** 统一分页封装：默认紧凑尺寸与统一每页条数选项，便于与表格/列表组合。 */
export function AppPagination({
  size = 'small',
  pageSize,
  pageSizeOptions = PAGE_SIZE_OPTIONS,
  hideOnSinglePage = false,
  className,
  ...props
}: AppPaginationProps) {
  const paginationRef = useRef<HTMLDivElement | null>(null);
  const classes = ['app-pagination', className].filter(Boolean).join(' ');

  return (
    <div ref={paginationRef} className="app-pagination-scope">
      <Pagination
        {...props}
        pageSize={pageSize}
        defaultPageSize={DEFAULT_PAGE_SIZE}
        hideOnSinglePage={hideOnSinglePage}
        pageSizeOptions={pageSizeOptions}
        size={size}
        className={classes}
        onChange={(page, nextPageSize) => {
          // 表格页回到表格顶部；卡片 / 列表页回到最近的页面滚动容器顶部。
          resetNearestListScrollTop(paginationRef.current);
          props.onChange?.(page, nextPageSize);
        }}
      />
    </div>
  );
}
