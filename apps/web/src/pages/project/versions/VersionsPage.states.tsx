/**
 * 版本控制页的加载骨架、空态、错误态、「列表可能不是最新」的内联提示，
 * 以及解锁 / 发布 / 归档 / 删除共用的确认框（锁定走锚点核对弹窗）。
 * 文案一律取自 VersionsPage.copy.ts（通用按钮文案取 shellCopy）。
 */
import { shellCopy } from '../../../host/i18n';
import { useTheme } from '../../../host/ThemeProvider';
import { configErrorMessage } from '../shared/configErrors';
import { ConfirmDialog } from '../shared/ConfirmDialog';
import type { Version } from '../shared/types';
import type { ConfirmAction } from './VersionsPage.actions';
import { versionsCopy } from './VersionsPage.copy';
import { Button } from 'antd';
import { EmptyData } from '../../../components/empty';
import { Plus } from 'lucide-react';


export function VersionsSkeleton() {
  const { language } = useTheme();
  return (
    <div className="versions-skeleton" aria-busy="true">
      <span className="versions-loading-text">{versionsCopy(language).loading}</span>
      {[0, 1, 2].map((row) => (
        <div className="table-skeleton-row versions-skeleton-row" key={row}>
          <span className="skeleton versions-skeleton-name" />
          <span className="skeleton versions-skeleton-chip" />
          <span className="skeleton versions-skeleton-anchors" />
          <span className="skeleton versions-skeleton-chip" />
          <span className="skeleton versions-skeleton-chip" />
        </div>
      ))}
    </div>
  );
}

/** 版本列表加载失败：一句事实 + 原因 + 重试。失败时不显示空态，否则会把「没加载到」说成「还没有」。 */
export function VersionsError({ failure, onRetry }: { failure: unknown; onRetry: () => void }) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  return (
    <div className="callout callout--danger versions-callout" role="alert">
      <div className="versions-callout-text">
        <span>{copy.loadFailed}</span>
        <div>{configErrorMessage(failure, language)}</div>
      </div>
      <Button className="btn btn-sm" htmlType="button" onClick={onRetry} size="small">
        {copy.retry}
      </Button>
    </div>
  );
}

/** 空态：一句事实 + 一个按钮；只读用户没有按钮。 */
export function VersionsEmpty({ canVersion, onCreate }: { canVersion: boolean; onCreate: () => void }) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  return (
    <EmptyData variant="plain" title={copy.empty}>
      {canVersion ? (
        <Button className="btn btn-primary btn-sm" htmlType="button" onClick={onCreate} type="primary" size="small">
          <Plus size={15} /> {copy.newVersion}
        </Button>
      ) : null}
    </EmptyData>
  );
}

/**
 * 有数据但最近一次重拉失败：列表照常可用（旧行保留），只在上方给一条提示 + 原因 + 重试。
 * 不用 role="alert"：它不是需要立刻处理的错误，重试成功后自行消失。
 */
export function VersionsStale({ failure, onRetry }: { failure: unknown; onRetry: () => void }) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  return (
    <div className="callout callout--warning versions-callout versions-stale" role="status">
      <div className="versions-callout-text">
        <span>{copy.stale}</span>
        <div>{configErrorMessage(failure, language)}</div>
      </div>
      <Button className="btn btn-sm" htmlType="button" onClick={onRetry} size="small">
        {copy.retry}
      </Button>
    </div>
  );
}

/** 确认框的目标：一个版本动作与它作用的那一行。 */
export interface VersionActionTarget {
  action: ConfirmAction;
  version: Version;
}

export interface VersionActionConfirmProps {
  /** 要执行的动作与目标版本；null = 关闭。组件保持挂载，关闭时由 AppDialog 把焦点还给触发按钮。 */
  target: VersionActionTarget | null;
  /** 执行动作：成功 resolve（组件随后自动关闭），失败 reject（原因留在弹窗内）。 */
  run: (action: ConfirmAction, version: Version) => Promise<void>;
  onClose: () => void;
}

/** 推进动作（解锁 / 发布）用主色，逆向动作（归档 / 删除）用危险色；焦点都在「取消」上。 */
export function VersionActionConfirm({ target, run, onClose }: VersionActionConfirmProps) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  // 关闭状态下 ConfirmDialog 仍需字符串 props（AppDialog 关闭后到 close 事件之间还会渲染一帧）；文案按动作名查表只认自有键（写法同 rowActions）。
  const spec = target && Object.prototype.hasOwnProperty.call(copy.confirm, target.action) ? copy.confirm[target.action] : copy.confirm.unlock;
  const name = target?.version.name ?? '';
  const forward = target?.action === 'unlock' || target?.action === 'release';
  return (
    <ConfirmDialog
      open={target !== null}
      title={spec.title(name)}
      message={spec.message}
      confirmLabel={spec.confirmLabel}
      cancelLabel={shellCopy(language).cancel}
      tone={forward ? 'primary' : 'danger'}
      className="versions-dialog"
      onConfirm={async () => {
        if (target) await run(target.action, target.version);
      }}
      onClose={onClose}
    />
  );
}
