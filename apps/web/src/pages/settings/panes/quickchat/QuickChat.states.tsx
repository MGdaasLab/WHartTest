/** 对话形象分区的加载骨架 / 加载失败 / 空态（与弹窗共享的设置行同形）。 */
import { useTheme, type Language } from '../../../../host';
import { Button } from 'antd';
import { EmptyData } from '../../../../components/empty';
import { RefreshCcw } from 'lucide-react';


const STATES_COPY: Record<
  Language,
  {
    loadErrorTitle: string;
    retry: string;
    emptyAvatarsTitle: string;
    emptyAvatarsDesc: string;
    refresh: string;
  }
> = {
  zh: {
    loadErrorTitle: '对话形象配置加载失败',
    retry: '重试',
    emptyAvatarsTitle: '暂无可用的对话形象',
    emptyAvatarsDesc: '内置形象没有下发，可刷新重试或先通过下方描述生成一个形象。',
    refresh: '刷新',
  },
  en: {
    loadErrorTitle: 'Failed to load chat avatar settings',
    retry: 'Retry',
    emptyAvatarsTitle: 'No chat avatar available',
    emptyAvatarsDesc: 'Built-in avatars are unavailable. Refresh to retry or describe one below.',
    refresh: 'Refresh',
  },
};

/** 骨架与加载后的设置行一一对应：入口位置（两张卡）/ 对话形象（卡片网格）/ 入口预览（画布）/ 默认模型。 */
export function QuickChatSkeleton() {
  return (
    <div className="ps-rows" aria-hidden="true">
      <div className="ps-row">
        <span className="skeleton qc-skel-label" />
        <div className="ps-row-body qc-skeleton-split">
          <span className="skeleton qc-skel-card" />
          <span className="skeleton qc-skel-card" />
        </div>
      </div>
      <div className="ps-row">
        <span className="skeleton qc-skel-label" />
        <span className="skeleton qc-skel-control" />
        <div className="ps-row-body qc-skeleton-grid">
          {Array.from({ length: 3 }).map((_, index) => (
            <span className="skeleton qc-skel-avatar" key={index} />
          ))}
        </div>
      </div>
      <div className="ps-row">
        <span className="skeleton qc-skel-label" />
        <span className="skeleton qc-skel-stage ps-row-body" />
      </div>
      <div className="ps-row">
        <span className="skeleton qc-skel-label" />
        <div className="ps-row-body qc-skel-lines">
          <span className="skeleton qc-skel-line" style={{ width: '72%' }} />
          <span className="skeleton qc-skel-line" style={{ width: '54%' }} />
        </div>
      </div>
    </div>
  );
}

export function QuickChatLoadError({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { language } = useTheme();
  const copy = STATES_COPY[language] ?? STATES_COPY.zh;

  return (
    <div className="qc-fallback">
      <EmptyData variant="plain" title={copy.loadErrorTitle} description={message}>
        <Button htmlType="button" onClick={onRetry}>
          <RefreshCcw size={15} /> {copy.retry}
        </Button>
      </EmptyData>
    </div>
  );
}

export function QuickChatEmptyAvatars({ onRetry }: { onRetry: () => void }) {
  const { language } = useTheme();
  const copy = STATES_COPY[language] ?? STATES_COPY.zh;

  return (
    <EmptyData variant="plain" title={copy.emptyAvatarsTitle} description={copy.emptyAvatarsDesc}>
      <Button htmlType="button" onClick={onRetry}>
        <RefreshCcw size={15} /> {copy.refresh}
      </Button>
    </EmptyData>
  );
}
