import { useTheme, type Language } from '../../../../host';
import { Button, type TableProps } from 'antd';
import { AppTable as Table } from "../../../../components/table";

const SKELETON_COLUMNS: NonNullable<TableProps<number>['columns']> = Array.from(
  { length: 5 },
  (_, cellIndex) => ({
    key: `cell-${cellIndex}`,
    render: () => (
      <span
        className="skeleton"
        style={{ display: 'block', height: 12, width: cellIndex === 0 ? '72%' : '46%' }}
      />
    ),
  }),
);


const PANE_STATE_COPY: Record<Language, { loadFailed: string; retry: string }> = {
  zh: { loadFailed: '角色数据加载失败', retry: '重试' },
  en: { loadFailed: 'Failed to load roles', retry: 'Retry' },
};

export type NoticeTone = 'success' | 'error' | 'info';

export interface NoticeState {
  tone: NoticeTone;
  text: string;
}

export function PaneErrorState({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { language } = useTheme();
  const copy = PANE_STATE_COPY[language];
  return (
    <div className="panel">
      <div className="empty">
        <div className="empty-title">{copy.loadFailed}</div>
        <div className="empty-desc">{message}</div>
        <Button htmlType="button" className="btn btn-sm" onClick={onRetry} size="small">
          {copy.retry}
        </Button>
      </div>
    </div>
  );
}

export function TableSkeleton({ rows = 6 }: { rows?: number }) {
  return (
    <div className="panel">
      <div className="table-wrap">
        <Table<number>
          className="table table--auto table-skeleton"
          rowKey={(row) => `row-${row}`}
          columns={SKELETON_COLUMNS}
          dataSource={Array.from({ length: rows }, (_, index) => index)}
          pagination={false}
          showHeader={false}
          tableLayout="fixed"
          onRow={() => ({ 'aria-hidden': true })}
        />
      </div>
    </div>
  );
}
