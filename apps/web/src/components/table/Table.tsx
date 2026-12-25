import { useRef, type ComponentRef } from 'react';
import { Table, type TableProps } from 'antd';
import { DEFAULT_PAGE_SIZE, PAGE_SIZE_OPTIONS } from '../pagination';
import { withAutoColumnEllipsis } from './columns';
import { resetNearestTableScrollTop } from './scroll';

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

/** AppTable 的刷新态：顶部细进度线替代大面积 Spin 蒙层，保留已有数据可见。 */
function AppTableLoadingIndicator() {
  return <span className="app-table-loading-bar" aria-hidden="true" />;
}

function resolveTableLoading(loading: AppTableProps['loading']): AppTableProps['loading'] {
  if (!loading) return loading;
  const spinProps = loading === true ? {} : loading;
  const spinning = spinProps.spinning === undefined || spinProps.spinning;
  if (!spinning) return loading;
  const { indicator, wrapperClassName, ...rest } = spinProps;
  return {
    ...rest,
    indicator: indicator ?? <AppTableLoadingIndicator />,
    wrapperClassName: ['app-table-loading', wrapperClassName].filter(Boolean).join(' '),
  };
}

/** 统一数据表格封装：默认禁用内建分页，便于与独立分页组件组合；
 * 启用内建分页时，默认 20 条/页、不满一页也显示页码，选项统一走 PAGE_SIZE_OPTIONS。 */
export function AppTable<RecordType = any>({
  size = 'middle',
  pagination = false,
  columns,
  loading,
  ...props
}: AppTableProps<RecordType>) {
  const tableRef = useRef<ComponentRef<typeof Table> | null>(null);
  const resolvedLoading = resolveTableLoading(loading);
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
      loading={resolvedLoading}
      columns={withAutoColumnEllipsis(columns)}
      size={size}
      pagination={paginationWithScrollReset}
    />
  );
}
