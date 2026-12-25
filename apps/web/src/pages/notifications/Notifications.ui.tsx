/** 通知管理页面内共用的小组件：结果提示、多选清单、二次确认弹窗、骨架行。 */
import React, { useEffect, useId, useLayoutEffect, useMemo, useState } from 'react';
import { AppDialog } from '../../host/AppDialog';
import { Search } from 'lucide-react';
import { useTheme } from '../../host/ThemeProvider';
import { describeNotificationError } from './Notifications.api';
import { ntfCopy } from './Notifications.copy';
import { Button, Checkbox, Input } from 'antd';


export type NoticeTone = 'success' | 'danger' | 'warning';

export interface NoticeState {
  tone: NoticeTone;
  text: string;
}

export function Notice({ notice, onDismiss }: { notice: NoticeState; onDismiss?: () => void }) {
  const { language } = useTheme();
  const className =
    notice.tone === 'danger'
      ? 'callout callout--danger ntf-notice'
      : notice.tone === 'warning'
        ? 'callout callout--warning ntf-notice'
        : 'callout ntf-notice';
  return (
    <div className={className} role={notice.tone === 'success' ? 'status' : 'alert'}>
      <span>{notice.text}</span>
      {onDismiss ? (
        <Button
          htmlType="button"
          className="btn btn-sm btn-ghost"
          aria-label={ntfCopy(language).dismiss}
          onClick={onDismiss}
         type="text" size="small">
          ×
        </Button>
      ) : null}
    </div>
  );
}

/** 加载失败但页面上还有旧数据时的提示：保留旧列表，同时明确告诉用户「这不是最新数据」并给出重试。 */
export function ErrorNotice({
  message,
  retryLabel,
  onRetry,
}: {
  message: string;
  retryLabel: string;
  onRetry: () => void;
}) {
  return (
    <div className="callout callout--danger ntf-notice" role="alert">
      <span>{message}</span>
      <Button htmlType="button" className="btn btn-sm btn-ghost" onClick={onRetry} type="text" size="small">
        {retryLabel}
      </Button>
    </div>
  );
}

export interface PickerItem {
  id: string;
  label: string;
  /** 次要说明（如事件键），等宽字体显示在名称后面。 */
  hint?: string;
  /** 归属分组；不传则归入「其他」。 */
  group?: string;
}

export interface PickerGroup {
  key: string;
  label: string;
}

interface PickerListProps {
  ariaLabel: string;
  groups: PickerGroup[];
  items: PickerItem[];
  selected: string[];
  onChange: (ids: string[]) => void;
  searchPlaceholder?: string;
  emptyText: string;
  disabled?: boolean;
  /**
   * 搜索词同时交给父组件（由它改成服务端搜索）：候选可能超过单次返回上限时，
   * 只在已加载的清单里过滤会漏掉后面的人。传入后搜索框始终显示。
   */
  onKeywordChange?: (keyword: string) => void;
}

function toggleAll(current: string[], ids: string[], select: boolean): string[] {
  const next = new Set(current);
  ids.forEach((id) => (select ? next.add(id) : next.delete(id)));
  return Array.from(next);
}

/**
 * 带搜索与分组全选的多选清单（原生 checkbox，键盘可达）。
 * 选项超过 8 个时才显示搜索框；分组标题上的复选框支持整组勾选 / 取消。
 */
export function PickerList({
  ariaLabel,
  groups,
  items,
  selected,
  onChange,
  searchPlaceholder,
  emptyText,
  disabled = false,
  onKeywordChange,
}: PickerListProps) {
  const listId = useId();
  const [keyword, setKeyword] = useState('');
  const needle = keyword.trim().toLowerCase();
  const chosen = new Set(selected);
  const visible = useMemo(() => {
    if (!needle) return items;
    return items.filter(
      (item) => item.label.toLowerCase().includes(needle) || (item.hint ?? '').toLowerCase().includes(needle),
    );
  }, [items, needle]);
  const knownGroups = new Set(groups.map((group) => group.key));
  const sectionOf = (item: PickerItem) => (item.group && knownGroups.has(item.group) ? item.group : '');
  const orderedGroups = [
    ...groups,
    ...Array.from(new Set(visible.map((item) => sectionOf(item)).filter((key) => !knownGroups.has(key)))).map(
      (key) => ({ key, label: '' }),
    ),
  ];
  const showSearch = Boolean(onKeywordChange) || items.length > 8;

  return (
    <div className="ntf-picker">
      {showSearch ? (
        <Input
          className="input ntf-picker-search"
          id={`${listId}-search`}
          name={`${listId}-search`}
          type="search"
          prefix={<Search size={15} style={{ color: 'var(--text-ph)' }} />}
          value={keyword}
          placeholder={searchPlaceholder}
          aria-label={searchPlaceholder}
          onChange={(event) => {
            setKeyword(event.target.value);
            onKeywordChange?.(event.target.value);
          }}
          disabled={disabled}
        />
      ) : null}
      <div className="ntf-picker-list" role="group" aria-label={ariaLabel}>
        {visible.length === 0 ? <div className="ntf-picker-empty">{emptyText}</div> : null}
        {orderedGroups.map((group) => {
          const groupItems = visible.filter((item) => sectionOf(item) === group.key);
          if (groupItems.length === 0) return null;
          const groupIds = groupItems.map((item) => item.id);
          const picked = groupIds.filter((id) => chosen.has(id)).length;
          const headerId = group.label ? `${listId}-${group.key}-group` : undefined;
          return (
            <div className="ntf-picker-group" key={group.key || 'other'}>
              {group.label ? (
                <div className="ntf-picker-head">
                  <label>
                    <Checkbox

                      id={`${listId}-${group.key || 'other'}-all`}
                      name={`${listId}-${group.key || 'other'}`}
                      checked={picked === groupIds.length}
                      indeterminate={picked > 0 && picked < groupIds.length}
                      disabled={disabled}
                      onChange={(event) =>
                        onChange(toggleAll(selected, groupIds, event.target.checked))
                      }
                    />
                    <span id={headerId}>{group.label}</span>
                  </label>
                  <span className="ntf-picker-count">
                      {picked}/{groupIds.length}
                  </span>
                </div>
              ) : null}
              {groupItems.map((item) => {
                const itemId = `${listId}-${item.id}`;
                return (
                  <label
                    className={chosen.has(item.id) ? 'ntf-picker-item is-selected' : 'ntf-picker-item'}
                    key={item.id}
                    htmlFor={itemId}
                  >
                    <Checkbox

                      id={itemId}
                      name={`${listId}-item`}
                      checked={chosen.has(item.id)}
                      disabled={disabled}
                      aria-describedby={headerId}
                      onChange={(event) => onChange(toggleAll(selected, [item.id], event.target.checked))}
                    />
                    <span className="ntf-picker-label">{item.label}</span>
                    {item.hint ? <code className="ntf-picker-hint">{item.hint}</code> : null}
                  </label>
                );
              })}
            </div>
          );
        })}
      </div>
    </div>
  );
}

export interface ConfirmSpec {
  title: string;
  description: string;
  confirmLabel: string;
  run: () => Promise<void>;
}

/** 破坏性操作的二次确认：焦点落在「取消」上；执行失败保留弹窗并展示原因。 */
export function ConfirmDialog({
  spec,
  onClose,
}: {
  spec: ConfirmSpec | null;
  onClose: () => void;
}) {
  const { language } = useTheme();
  const copy = ntfCopy(language);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const errorId = useId();

  const isOpen = spec !== null;
  // 只在「打开」时重置：spec 是父组件每次渲染新建的对象，若把它放进依赖，
  // 提交途中父组件一重渲染就会清掉「提交中」状态和错误提示（可能被重复提交）。
  useEffect(() => {
    if (isOpen) {
      setBusy(false);
      setFailure(null);
    }
  }, [isOpen]);

  const confirm = async () => {
    if (!spec) return;
    setBusy(true);
    setFailure(null);
    try {
      await spec.run();
      onClose();
    } catch (err) {
      setFailure(describeNotificationError(err, language).message);
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open={isOpen}
      onClose={onClose}
      title={spec?.title ?? ''}
      size="sm"
      busy={busy}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy} data-autofocus>
            {copy.cancel}
          </Button>
          <Button
            htmlType="button"
            className="btn btn-danger"
            onClick={() => void confirm()}
            disabled={busy}
            aria-describedby={failure ? errorId : undefined}
           danger>
            {busy ? copy.saving : (spec?.confirmLabel ?? copy.confirm.remove)}
          </Button>
        </>
      }
    >
      <p className="ntf-confirm-text">{spec?.description}</p>
      {failure ? (
        <div className="callout callout--danger ntf-dialog-alert" id={errorId} role="alert">
          <span>{failure}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}

export function SkeletonRows({ rows = 4, columns = 4 }: { rows?: number; columns?: number }) {
  return (
    <>
      {Array.from({ length: rows }, (_, rowIndex) => (
        <tr key={`skeleton-${rowIndex}`} aria-hidden="true">
          {Array.from({ length: columns }, (_, cellIndex) => (
            <td key={cellIndex}>
              <span
                className="skeleton skeleton-line ntf-skeleton-line"
                style={{ width: cellIndex === 0 ? '62%' : '44%' }}
              />
            </td>
          ))}
        </tr>
      ))}
    </>
  );
}

/** 元素的内容区宽度（ResizeObserver；首帧用 layout effect 量一次，避免先按宽屏渲染再跳变）。 */
export function useElementWidth(ref: React.RefObject<HTMLElement>): number {
  const [width, setWidth] = useState(0);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return undefined;
    const measure = () => setWidth(element.clientWidth);
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref]);
  return width;
}

export function EmptyState({
  title,
  description,
  action,
}: {
  title: string;
  description?: string;
  action?: React.ReactNode;
}) {
  return (
    <div className="empty ntf-empty">
      <div className="empty-title">{title}</div>
      {description ? <div className="empty-desc">{description}</div> : null}
      {action}
    </div>
  );
}
