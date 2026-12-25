import { useRef, type ComponentRef } from 'react';
import { Table, type TableProps } from 'antd';
import { resetNearestTableScrollTop } from './scroll';
import { DEFAULT_PAGE_SIZE, PAGE_SIZE_OPTIONS } from '../pagination';
import { withAutoColumnEllipsis } from './columns';

export type AppTableProps<RecordType = any> = TableProps<RecordType>;

type TablePaginationConfig = Exclude<TableProps<any>['pagination'], boolean | undefined>;

function resolveTablePagination(
  pagination: TableProps<any>['pagination'],
): TableProps<any>['pagination'] {
  const config: TablePaginationConfig = typeof pagination === 'boolean' || !pagination ? {} : pagination;
  if (!pagination) return false;
  return {
    ...config,
    pageSize: config.pageSize ?? DEFAULT_PAGE_SIZE,
    hideOnSinglePage: config.hideOnSinglePage ?? false,
    pageSizeOptions: config.pageSizeOptions ?? PAGE_SIZE_OPTIONS,
  };
}

/** 统一数据表格封装：默认禁用内建分页，便于与独立分页组件组合；
 * 启用内建分页时，默认 20 条/页、不满一页也显示页码，选项统一走 PAGE_SIZE_OPTIONS。 */
export function AppTable<RecordType = any>({
  size = 'middle',
  pagination = false,
  columns,
  ...props
}: AppTableProps<RecordType>) {
  const tableRef = useRef<ComponentRef<typeof Table> | null>(null);
  const resolvedPagination = resolveTablePagination(pagination);
  // 换页前先回到表格顶部；独立分页脚的同一规则在 AppPagination 里。
  const paginationWithScrollReset = resolvedPagination
    ? {
        ...resolvedPagination,
        onChange: (page: number, pageSize: number) => {
          resetNearestTableScrollTop(tableRef.current?.nativeElement ?? null);
          resolvedPagination.onChange?.(page, pageSize);
        },
      }
    : false;

  return (
    <Table<RecordType>
      {...props}
      ref={tableRef}
      columns={withAutoColumnEllipsis(columns)}
      size={size}
      pagination={paginationWithScrollReset}
    />
  );
}
