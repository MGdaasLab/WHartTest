/** 加载骨架、错误态与空态。文案一律取自 ReposPage.copy.ts。 */
import { useTheme } from '../../../host/ThemeProvider';
import { reposCopy } from './ReposPage.copy';
import { Button } from 'antd';
import { EmptyData } from '../../../components/empty';
import { Plus } from 'lucide-react';


/** 四行骨架；加载状态由调用方在容器上用 role="status" + aria-label 播报。 */
export function ReposSkeleton() {
  return (
    <div className="repos-skeleton" aria-hidden="true">
      {[0, 1, 2, 3].map((row) => (
        <div className="table-skeleton-row repos-skeleton-row" key={row}>
          <span className="skeleton repos-skeleton-name" />
          <span className="skeleton repos-skeleton-line" />
          <span className="skeleton repos-skeleton-chip" />
          <span className="skeleton repos-skeleton-status" />
          <span className="skeleton repos-skeleton-actions" />
        </div>
      ))}
    </div>
  );
}

/** 列表加载失败：原因 + 重试。失败时不显示空态，否则会把「没加载到」说成「还没有」。 */
export function ReposError({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { language } = useTheme();
  const copy = reposCopy(language);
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

/** 空态：一句事实 + 一个按钮；只读用户没有按钮。 */
export function ReposEmpty({ canManage, onCreate }: { canManage: boolean; onCreate: () => void }) {
  const { language } = useTheme();
  const copy = reposCopy(language);
  return (
    <EmptyData variant="plain" title={copy.emptyTitle}>
      {canManage ? (
        <Button className="btn btn-primary btn-sm" htmlType="button" onClick={onCreate} type="primary" size="small">
          <Plus size={15} /> {copy.link}
        </Button>
      ) : null}
    </EmptyData>
  );
}
