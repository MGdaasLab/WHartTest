import type { ReactNode } from 'react';
import { AppPagination } from '../components';

export interface TablePaginationProps {
  /** 已由调用方组装好的双语摘要文案（如「共 48 条 · 第 2 / 5 页」） */
  info?: ReactNode;
  current: number;
  total: number;
  pageSize: number;
  disabled?: boolean;
  onChange: (page: number, pageSize: number) => void;
  /** 需要页面私有布局微调时附加的类名（定位用，不承载视觉规格） */
  className?: string;
  /** 页面确需服务端可变 page size 时显式开启；选项仍由 AppPagination 统一提供。 */
  showSizeChanger?: boolean;
  /** 页面确需大页码跳转时显式开启。 */
  showQuickJumper?: boolean;
}

/**
 * 表格分页脚兼容层：内部统一复用 components/pagination 的 Ant Design Pagination。
 * 保留 host 入口是为了已接入的表格页不改装配关系；分页状态仍由调用方持有。
 */
export function TablePagination({
  info,
  current,
  total,
  pageSize,
  disabled,
  onChange,
  className,
  showSizeChanger = false,
  showQuickJumper = false,
}: TablePaginationProps) {
  return (
    <AppPagination
      className={className}
      current={current}
      total={total}
      pageSize={pageSize}
      disabled={disabled}
      showSizeChanger={showSizeChanger}
      showQuickJumper={showQuickJumper}
      showTotal={info ? () => info : undefined}
      onChange={onChange}
    />
  );
}
