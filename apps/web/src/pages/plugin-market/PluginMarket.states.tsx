/** 插件市场的加载骨架、空态、错误态与弹窗外壳。 */
import type React from 'react';
import { AppDialog } from '../../host/AppDialog';
import { useTheme } from '../../host/ThemeProvider';
import { marketCopy } from './PluginMarket.i18n';
import { Button, Card } from 'antd';
import { EmptyData } from '../../components/empty';


export function MarketSkeleton() {
  const { language } = useTheme();
  const t = marketCopy(language);
  return (
    <div className="pmk-skeleton" aria-busy="true" aria-label={t.loadingText}>
      {[0, 1, 2, 3, 4, 5].map((index) => (
        <Card className="pmk-skeleton-card" key={index}>
          <span className="skeleton pmk-skeleton-icon" />
          <div className="pmk-skeleton-lines">
            <span className="skeleton pmk-skeleton-title" />
            <span className="skeleton pmk-skeleton-sub" />
            <span className="skeleton pmk-skeleton-meta" />
          </div>
        </Card>
      ))}
    </div>
  );
}

export function MarketError({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { language } = useTheme();
  const t = marketCopy(language);
  return (
    <div className="callout callout--danger pmk-callout" role="alert">
      <div>
        <b>{t.errorLoadTitle}</b>
        <div className="pmk-callout-text">{message}</div>
      </div>
      <Button className="btn btn-sm" htmlType="button" onClick={onRetry} size="small">
        {t.retry}
      </Button>
    </div>
  );
}

export function MarketEmpty({
  filtered,
  onReset,
  title,
  description,
  action,
}: {
  filtered: boolean;
  onReset: () => void;
  title?: string;
  description?: string;
  action?: React.ReactNode;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  return (
    <EmptyData
      variant="plain"
      title={title || (filtered ? t.empty.filteredTitle : t.empty.marketTitle)}
      description={description || (filtered ? t.empty.filteredDesc : t.empty.marketDesc)}
    >
      {filtered ? (
        <Button className="btn btn-sm" htmlType="button" onClick={onReset} size="small">
          {t.empty.clearFilters}
        </Button>
      ) : (
        action ?? null
      )}
    </EmptyData>
  );
}

/** 弹窗外壳：基于 AppDialog（Ant Design Modal 渲染，自动位于抽屉之上）。 */
export function ModalShell({
  title,
  subtitle,
  onClose,
  children,
  footer,
  busy,
  size = 'md',
}: {
  title: React.ReactNode;
  subtitle?: React.ReactNode;
  onClose: () => void;
  children: React.ReactNode;
  footer: React.ReactNode;
  busy?: boolean;
  size?: 'sm' | 'md' | 'lg';
}) {
  return (
    <AppDialog
      open
      onClose={onClose}
      size={size}
      busy={Boolean(busy)}
      title={
        <div className="pmk-modal-head">
          <span>{title}</span>
          {subtitle ? <span className="pmk-modal-sub">{subtitle}</span> : null}
        </div>
      }
      footer={footer}
    >
      {children}
    </AppDialog>
  );
}

/** 弹窗内的错误提示（提交失败时保留弹窗，便于修正后重试）。 */
export function DialogError({ message }: { message: string | null }) {
  if (!message) return null;
  return <div className="callout callout--danger pmk-dialog-error">{message}</div>;
}
