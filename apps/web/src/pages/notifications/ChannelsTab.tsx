/** 通道页签：站内信内置卡片 + 邮件 / Webhook 通道卡片（启停、测试发送、编辑、删除）。 */
import React, { useCallback, useEffect, useState } from "react";
import { Button, Card, Switch, Tag } from "antd";
import {
  ToastHost,
  useComposition,
  useTheme,
  useToasts,
  type Language,
} from "../../host";
import {
  describeNotificationError,
  formatNotificationTs,
  notificationsApi,
  useNotificationMeta,
  type EmailChannelView,
  type NotificationChannel,
  type WebhookChannelView,
} from "./Notifications.api";
import { ntfCopy } from "./Notifications.copy";
import { ChannelDialog, type ChannelDialogState } from "./ChannelDialog";
import {
  ConfirmDialog,
  EmptyState,
  ErrorNotice,
  type ConfirmSpec,
} from "./Notifications.ui";
import {
  BookText,
  Clock,
  PencilLine,
  Plus,
  Send,
  Trash,
} from "lucide-react";

function Fact({
  label,
  value,
  title,
  mono = false,
}: {
  label: string;
  value: React.ReactNode;
  title?: string;
  mono?: boolean;
}) {
  return (
    <div className="ntf-fact">
      <dt className="ntf-fact-label">{label}</dt>
      <dd
        className={mono ? "ntf-fact-value ntf-mono" : "ntf-fact-value"}
        title={title}
      >
        {value}
      </dd>
    </div>
  );
}

function ChannelFacts({
  channel,
  language,
}: {
  channel: NotificationChannel;
  language: Language;
}) {
  const copy = ntfCopy(language).channels;
  if (channel.kind === "email") {
    const config = channel.config as EmailChannelView;
    const sender = config.fromName
      ? `${config.fromName} <${config.fromAddress}>`
      : config.fromAddress;
    const extra = config.recipients.length
      ? config.recipients.length === 1
        ? config.recipients[0]
        : copy.recipientsCount(config.recipients.length)
      : copy.recipientsNone;
    return (
      <>
        <Fact label={copy.sender} value={sender} title={sender} />
        <Fact
          label={copy.smtp}
          value={`${config.host}:${config.port} · ${copy.security[config.security as "ssl"] ?? config.security}`}
        />
        <Fact label={copy.extraRecipients} value={extra} />
      </>
    );
  }
  if (channel.kind === "webhook") {
    const config = channel.config as WebhookChannelView;
    return (
      <>
        <Fact label={copy.address} value={config.url} title={config.url} mono />
        <Fact
          label={copy.headers}
          value={
            config.hasHeaders
              ? copy.headersCount(config.headerNames.length)
              : copy.recipientsNone
          }
        />
        <Fact
          label={copy.signature}
          value={config.hasSecret ? "HMAC-SHA256" : copy.signatureOff}
        />
        <Fact
          label={copy.body}
          value={config.payloadTemplate ? copy.bodyCustom : copy.bodyDefault}
        />
      </>
    );
  }
  return null;
}

function ChannelCard({
  channel,
  language,
  dateFormat,
  busy,
  canEdit,
  onToggle,
  onTest,
  onEdit,
  onRemove,
  onOpenLog,
}: {
  channel: NotificationChannel;
  language: Language;
  dateFormat: string;
  busy: boolean;
  /** 没有编辑点（notification.edit）的角色不渲染启停 / 测试 / 编辑 / 删除入口，写仍由服务端裁决。 */
  canEdit: boolean;
  onToggle: () => void;
  onTest: () => void;
  onEdit: () => void;
  onRemove: () => void;
  onOpenLog: () => void;
}) {
  const all = ntfCopy(language);
  const copy = all.channels;
  const kindLabel =
    all.kinds[channel.kind as keyof typeof all.kinds] ?? channel.kind;
  const last = channel.lastTriggeredAt
    ? `${copy.lastTriggered(formatNotificationTs(channel.lastTriggeredAt, dateFormat))}${
        channel.triggerCount
          ? ` · ${copy.triggerCount(channel.triggerCount)}`
          : ""
      }`
    : all.neverTriggered;

  return (
    <Card
      className={channel.enabled ? "ntf-card" : "ntf-card is-off"}
      data-channel-id={channel.id}
      data-channel-kind={channel.kind}
    >
      <header className="ntf-card-head">
        <div className="ntf-card-main">
          {/* <span className="ntf-card-ic" aria-hidden="true">
            {channel.kind === "email" ? (
              <Mail size={20} />
            ) : channel.kind === "webhook" ? (
              <Webhook size={20} />
            ) : (
              <Bell size={20} />
            )}
          </span> */}
          <div className="ntf-card-title">
            <span
              className="ntf-card-name"
              title={channel.builtin ? channel.name : undefined}
            >
              {/* 站内信是内置单例：标题直接用本地化的类型名，避免「站内信 + 站内信标签」重复。 */}
              {channel.builtin ? kindLabel : channel.name}
            </span>
            {channel.builtin ? (
              <span className="tag tag--outline">{copy.builtin}</span>
            ) : (
              <span className="tag">{kindLabel}</span>
            )}
          </div>
        </div>
        <div className="ntf-card-state">
          <Tag
            className={
              channel.enabled ? "status status--success" : "status status--idle"
            }
            color={channel.enabled ? "success" : "default"}
          >
            {channel.enabled ? copy.enabled : copy.disabled}
          </Tag>
          {channel.builtin || !canEdit ? null : (
            <Switch
              checked={channel.enabled}
              aria-label={copy.toggleAria(channel.name, channel.enabled)}
              disabled={busy}
              onChange={onToggle}
            />
          )}
        </div>
      </header>
      <div className="ntf-card-body">
        {channel.kind !== "inapp" ? (
          <dl className="ntf-facts">
            <ChannelFacts channel={channel} language={language} />
          </dl>
        ) : null}
      </div>
      <footer className="ntf-card-foot">
        <div className="ntf-card-meta" title={last}>
          <div className="ntf-card-meta-left">
            <Clock size={14} aria-hidden="true" />
            <span className="ntf-card-meta-text">
              {copy.lastTriggered(
                formatNotificationTs(channel.lastTriggeredAt, dateFormat),
              )}
            </span>
          </div>
          <span className="ntf-card-meta-text">
            {copy.triggerCount(channel.triggerCount)}
          </span>
        </div>
        <div className="app-card-actions">
          {canEdit ? (
            <Button
              className="app-card-action app-card-action--lead app-card-action--accent"
              onClick={onTest}
              disabled={busy}
              variant="text"
              color="default"
            >
              <Send size={14} aria-hidden="true" />
              <span>{copy.test}</span>
            </Button>
          ) : null}
          <div className="app-card-actions-right">
            {channel.builtin || !canEdit ? null : (
              <>
                <Button
                  className="app-card-action"
                  onClick={onEdit}
                  disabled={busy}
                  variant="text"
                  color="default"
                >
                  <PencilLine size={14} aria-hidden="true" />
                  <span>{copy.edit}</span>
                </Button>
                <Button
                  className="app-card-action btn-text-danger"
                  onClick={onRemove}
                  disabled={busy}
                  variant="text"
                  color="default"
                >
                  <Trash size={14} aria-hidden="true" />
                  <span>{copy.remove}</span>
                </Button>
              </>
            )}
            <Button
              className="app-card-action"
              onClick={onOpenLog}
              disabled={busy}
              variant="text"
              color="default"
            >
              <BookText size={14} aria-hidden="true" />
              <span>{copy.log}</span>
            </Button>
          </div>
        </div>
      </footer>
    </Card>
  );
}

export function ChannelsTab({
  onOpenLog,
}: {
  onOpenLog: (channelId: string) => void;
}) {
  const { language, dateFormat } = useTheme();
  const { can } = useComposition();
  // 写入口（新建 / 启停 / 测试 / 编辑 / 删除）按 notification.edit 显隐（docs/PERMISSION-ACTIONS.md §2）。
  const canEdit = can("notification.edit");
  const copy = ntfCopy(language);
  const meta = useNotificationMeta(language);
  const [channels, setChannels] = useState<NotificationChannel[] | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [tick, setTick] = useState(0);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [dialog, setDialog] = useState<ChannelDialogState | null>(null);
  const [removing, setRemoving] = useState<NotificationChannel | null>(null);
  const { items: toasts, push: toast, dismiss: dismissToast } = useToasts();

  const reload = useCallback(() => setTick((value) => value + 1), []);

  const metaError = meta.error;
  // meta 没拿到时不请求通道清单（类型下拉、新增都依赖它）。meta 失败时连清单一起放掉，回到带重试的
  // 失败态：否则清单还在、失败态却被压掉，页面就没有出口了。重试修好 meta 后本效果重新执行。
  useEffect(() => {
    if (metaError) {
      setChannels(null);
      return undefined;
    }
    let alive = true;
    setFailure(null);
    notificationsApi
      .channels()
      .then((result) => {
        if (alive) setChannels(result.items);
      })
      .catch((err: unknown) => {
        if (alive) setFailure(err);
      });
    return () => {
      alive = false;
    };
  }, [tick, metaError]);

  const patch = (
    channelId: string,
    patchValue: Partial<NotificationChannel>,
  ) => {
    setChannels((items) =>
      (items ?? []).map((item) =>
        item.id === channelId ? { ...item, ...patchValue } : item,
      ),
    );
  };

  const toggle = async (channel: NotificationChannel) => {
    setBusyId(channel.id);
    const previous = channel.enabled;
    patch(channel.id, { enabled: !previous });
    try {
      await notificationsApi.toggleChannel(channel.id, !previous);
    } catch (err) {
      patch(channel.id, { enabled: previous });
      toast(describeNotificationError(err, language).message, "danger");
    } finally {
      setBusyId(null);
    }
  };

  const test = async (channel: NotificationChannel) => {
    setBusyId(channel.id);
    try {
      const result = await notificationsApi.testChannel({
        channelId: channel.id,
      });
      toast(copy.channels.testOk(result.latencyMs), "success");
      reload();
    } catch (err) {
      toast(describeNotificationError(err, language).message, "danger");
      reload();
    } finally {
      setBusyId(null);
    }
  };

  const error =
    metaError ??
    (failure ? describeNotificationError(failure, language) : null);
  const ordered = [...(channels ?? [])].sort(
    (a, b) => Number(b.builtin) - Number(a.builtin),
  );
  const removeSpec: ConfirmSpec | null = removing
    ? {
        title: copy.confirm.removeChannelTitle,
        description: copy.confirm.removeChannelDesc(
          removing.name,
          removing.ruleCount,
        ),
        confirmLabel: copy.confirm.remove,
        run: async () => {
          await notificationsApi.deleteChannel(removing.id);
          setChannels((items) =>
            (items ?? []).filter((item) => item.id !== removing.id),
          );
        },
      }
    : null;

  return (
    <section
      className="panel page-panel ntf-panel"
      aria-label={copy.tabs.channels}
    >
      <header className="panel-header">
        <h2 className="panel-title">{copy.tabs.channels}</h2>
        <div className="panel-actions">
          {/* 类型下拉来自 meta：meta 没就绪（加载中或已失败）时禁用，失败原因与重试由下方失败态给出。 */}
          {canEdit ? (
            <Button
              className="btn btn-primary"
              data-onboarding="ntf-add-channel"
              onClick={() => setDialog({ mode: "create", kind: "email" })}
              disabled={!meta.data}
            >
              <Plus size={15} />
              {copy.channels.add}
            </Button>
          ) : null}
        </div>
      </header>
      {error && channels !== null ? (
        <div className="ntf-panel-notice">
          <ErrorNotice
            message={error.message}
            retryLabel={copy.retry}
            onRetry={metaError ? meta.retry : reload}
          />
        </div>
      ) : null}
      {error && channels === null ? (
        <EmptyState
          title={copy.channels.loadFailed}
          description={error.message}
          action={
            <Button
              htmlType="button"
              className="btn btn-sm"
              onClick={metaError ? meta.retry : reload}
            >
              {copy.retry}
            </Button>
          }
        />
      ) : null}
      {channels === null && !error ? (
        <div className="ntf-cards ntf-cards--loading" aria-hidden="true">
          {Array.from({ length: 3 }, (_, index) => (
            <Card className="ntf-card ntf-skeleton-card" key={index}>
              <span
                className="skeleton skeleton-line ntf-skeleton-line"
                style={{ width: "38%" }}
              />
              <span
                className="skeleton skeleton-line ntf-skeleton-line"
                style={{ width: "72%" }}
              />
              <span
                className="skeleton skeleton-line ntf-skeleton-line"
                style={{ width: "56%" }}
              />
            </Card>
          ))}
        </div>
      ) : null}
      {channels ? (
        <div className="ntf-cards">
          {ordered.map((channel) => (
            <ChannelCard
              key={channel.id}
              channel={channel}
              language={language}
              dateFormat={dateFormat}
              busy={busyId === channel.id}
              canEdit={canEdit}
              onToggle={() => void toggle(channel)}
              onTest={() => void test(channel)}
              onEdit={() => setDialog({ mode: "edit", channel })}
              onRemove={() => setRemoving(channel)}
              onOpenLog={() => onOpenLog(channel.id)}
            />
          ))}
        </div>
      ) : null}

      <ChannelDialog
        state={dialog}
        meta={meta.data}
        onClose={() => setDialog(null)}
        onSaved={(saved) => {
          setDialog(null);
          toast(copy.channels.saved(saved.name), "success");
          reload();
        }}
      />
      <ConfirmDialog spec={removeSpec} onClose={() => setRemoving(null)} />

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </section>
  );
}
