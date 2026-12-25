/** 加载骨架、错误态与空态。文案一律取自 ApiKeyManagement.copy.ts。 */
import { useTheme } from '../../../../host/ThemeProvider';
import { apikeysCopy } from './ApiKeyManagement.copy';
import { Button } from 'antd';
import { EmptyData } from '../../../../components/empty';
import { KeyRound } from 'lucide-react';


/** 四行骨架；加载状态由调用方在容器上用 role="status" + aria-label 播报。 */
export function ApikeysSkeleton() {
  return (
    <div className="apikeys-skeleton" aria-hidden="true">
      {[0, 1, 2, 3].map((row) => (
        <div className="table-skeleton-row apikeys-skeleton-row" key={row}>
          <span className="skeleton apikeys-skeleton-name" />
          <span className="skeleton apikeys-skeleton-chip" />
          <span className="skeleton apikeys-skeleton-chip" />
          <span className="skeleton apikeys-skeleton-chip" />
        </div>
      ))}
    </div>
  );
}

/**
 * 列表加载失败：原因 + 重试。失败时不显示空态，否则会把「没加载到」说成「还没有」。
 */
export function ApikeysError({
  message,
  onRetry,
}: {
  message: string;
  onRetry: () => void;
}) {
  const { language } = useTheme();
  const copy = apikeysCopy(language);
  return (
    <div className="callout callout--danger state-callout" role="alert">
      <div>
        <b>{copy.loadFailed}</b>
        <div className="state-callout-text">{message}</div>
      </div>
      <Button className="btn btn-sm" htmlType="button" onClick={onRetry} size="small">
        {copy.retry}
      </Button>
    </div>
  );
}

/** 空态：一句事实 + 一个「新建」按钮。 */
export function ApikeysEmpty({ onCreate }: { onCreate: () => void }) {
  const { language } = useTheme();
  const copy = apikeysCopy(language);
  return (
    <EmptyData variant="plain" title={copy.emptyTitle} description={copy.emptyDesc}>
      <Button className="btn btn-primary btn-sm" htmlType="button" onClick={onCreate} type="primary" size="small">
        <KeyRound size={15} /> {copy.create}
      </Button>
    </EmptyData>
  );
}
