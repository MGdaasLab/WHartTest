import { useTheme } from '../../../../host';
import { PROVIDER_COPY } from './ProviderCopy';
import { Card, Button, type TableProps } from 'antd';
import { AppTable as Table } from "../../../../components/table";
import { EmptyData } from '../../../../components/empty';
import { Plus } from 'lucide-react';

const SKELETON_COLUMNS: NonNullable<TableProps<number>['columns']> = Array.from(
  { length: 5 },
  (_, cellIndex) => ({
    key: `cell-${cellIndex}`,
    render: () => <span className="skeleton mcfg-skel-line" style={{ width: cellIndex === 0 ? '70%' : '46%' }} />,
  }),
);

export function ModelConfigGridSkeleton({ cards = 3 }: { cards?: number }) {
  const { language } = useTheme();
  const copy = PROVIDER_COPY[language] ?? PROVIDER_COPY.zh;
  return (
    <div className="mcfg-pvdr-list" aria-hidden="true" aria-label={copy.poolLoading}>
      {Array.from({ length: cards }).map((_, index) => (
        <Card className="mcfg-pvdr mcfg-pvdr--skeleton" key={index}>
          <div className="mcfg-pvdr-head">
            <span className="skeleton mcfg-skel-logo" />
            <span className="skeleton mcfg-skel-line" style={{ width: '52%' }} />
            <span className="skeleton mcfg-skel-line" style={{ width: '18%' }} />
          </div>
        </Card>
      ))}
    </div>
  );
}

export function ModelConfigTableSkeleton({ rows = 6 }: { rows?: number }) {
  return (
    <div className="table-wrap" aria-hidden="true">
      <Table<number>
        className="table table--auto"
        rowKey={(row) => `row-${row}`}
        columns={SKELETON_COLUMNS}
        dataSource={Array.from({ length: rows }, (_, index) => index)}
        pagination={false}
        showHeader={false}
        tableLayout="fixed"
      />
    </div>
  );
}

export function ModelConfigErrorState({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { language } = useTheme();
  const copy = PROVIDER_COPY[language] ?? PROVIDER_COPY.zh;
  return (
    <div className="empty">
      <div className="empty-title">{copy.loadFailed}</div>
      <div className="empty-desc">{message}</div>
      <Button htmlType="button" className="btn btn-sm" onClick={onRetry} size="small">
        {copy.retry}
      </Button>
    </div>
  );
}

export interface ModelConfigEmptyPoolProps {
  title: string;
  desc: string;
  actionLabel: string;
  /** ai.model.create：空态里的「新建服务商」只对持有者渲染。 */
  canCreate: boolean;
  onCreate: () => void;
}

/** 空态引导：文案由页面按当前语言传入（这里不复制第二套词条）。 */
export function ModelConfigEmptyPool({ title, desc, actionLabel, canCreate, onCreate }: ModelConfigEmptyPoolProps) {
  return (
    <EmptyData variant="plain" title={title} description={desc}>
      {canCreate ? (
        <Button htmlType="button" className="btn btn-sm btn-primary" onClick={onCreate} type="primary" size="small">
          <Plus size={15} /> {actionLabel}
        </Button>
      ) : null}
    </EmptyData>
  );
}

export function ModelConfigBanner({
  tone,
  text,
  onRetry,
}: {
  tone: 'success' | 'danger';
  text: string;
  onRetry?: () => void;
}) {
  const { language } = useTheme();
  const copy = PROVIDER_COPY[language] ?? PROVIDER_COPY.zh;
  return (
    <div
      className={tone === 'danger' ? 'callout callout--danger mcfg-feedback' : 'callout mcfg-feedback'}
      role={tone === 'danger' ? 'alert' : 'status'}
    >
      <span>{text}</span>
      {onRetry ? (
        <Button className="btn btn-sm btn-ghost" htmlType="button" onClick={onRetry} type="text" size="small">
          {copy.retry}
        </Button>
      ) : null}
    </div>
  );
}
