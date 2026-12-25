import React from 'react';
import { Card, Button, type TableProps } from 'antd';
import { AppTable as Table } from "../../../../components/table";
import { EmptyData } from '../../../../components/empty';

const SKELETON_COLUMNS: NonNullable<TableProps<number>['columns']> = [
  { key: 'name', render: () => <span className="skeleton skeleton-line skl-skeleton-line" style={{ width: '68%' }} /> },
  { key: 'id', render: () => <span className="skeleton skeleton-line skl-skeleton-line" style={{ width: '54%' }} /> },
  { key: 'version', render: () => <span className="skeleton skeleton-line skl-skeleton-line" style={{ width: 56 }} /> },
  { key: 'source', render: () => <span className="skeleton skeleton-line skl-skeleton-line" style={{ width: 44 }} /> },
  { key: 'time', render: () => <span className="skeleton skeleton-line skl-skeleton-line" style={{ width: 34 }} /> },
  { key: 'scope', className: 'skl-col-scope', render: () => <span className="skeleton skl-skeleton-switch" /> },
  { key: 'state', className: 'skl-col-state', render: () => <span className="skeleton skl-skeleton-switch" /> },
  { key: 'actions', align: 'center' as const, className: 'skl-col-actions', render: () => <span className="skeleton skeleton-line skl-skeleton-line" style={{ width: 56 }} /> },
];


export function SkillsTableSkeleton({ rows = 5 }: { rows?: number }) {
  return (
    <div className="table-wrap">
      <Table<number>
        className="table table--auto skl-table"
        rowKey={(row) => `row-${row}`}
        columns={SKELETON_COLUMNS}
        dataSource={Array.from({ length: rows }, (_, index) => index)}
        pagination={false}
        showHeader={false}
        tableLayout="fixed"
        onRow={() => ({ 'aria-hidden': true })}
      />
    </div>
  );
}

export function SkillsStoreSkeleton({ cards = 3 }: { cards?: number }) {
  return (
    <div className="skl-store-grid" aria-hidden="true">
      {Array.from({ length: cards }).map((_, index) => (
        <Card className="skl-store-card skl-store-card--skeleton" key={index}>
          <span className="skeleton skeleton-line skl-skeleton-line" style={{ width: '56%' }} />
          <span className="skeleton skeleton-line skl-skeleton-line" style={{ width: '34%' }} />
          <span className="skeleton skeleton-line skl-skeleton-line" style={{ width: '92%' }} />
          <span className="skeleton skeleton-line skl-skeleton-line" style={{ width: '76%' }} />
        </Card>
      ))}
    </div>
  );
}

export function SkillsEmpty({
  title,
  description,
  action,
}: {
  title: string;
  description: string;
  action?: React.ReactNode;
}) {
  return (
    <EmptyData variant="plain" title={title} description={description}>
      {action}
    </EmptyData>
  );
}

export function SkillsError({
  title,
  message,
  retryLabel = '重试',
  onRetry,
}: {
  title: string;
  message: string;
  retryLabel?: string;
  onRetry: () => void;
}) {
  return (
    <div className="empty skl-empty">
      <div className="empty-title">{title}</div>
      <div className="empty-desc">{message}</div>
      <Button className="btn btn-sm" htmlType="button" onClick={onRetry} size="small">
        {retryLabel}
      </Button>
    </div>
  );
}
