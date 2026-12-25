/**
 * 通知策略页签：一张表，列出平台内置的默认通知（只能开关）与管理员自定义的策略（可编辑、删除），用「类型」列区分。
 * 两类行回答同一件事——哪个事件、通知给谁、用什么方式、开没开。页签整页上下滚动，表格按内容自然撑开。
 * 开关与写入口只按 notification.edit 显隐，写仍由服务端裁决。
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { Button, type TableProps, Switch } from "antd";
import { AppTable as Table, numberSorter, textSorter } from "../../components/table";
import { EmptyData } from "../../components/empty";
import {
  ToastHost,
  useComposition,
  useTheme,
  useToasts,
  type Language,
} from "../../host";
import {
  bilingual,
  describeNotificationError,
  notificationsApi,
  useNotificationMeta,
  useRecipientNameMap,
  useRecipientOptions,
  type NotificationChannel,
  type NotificationMeta,
  type NotificationPolicyItem,
  type NotificationRule,
} from "./Notifications.api";
import { channelDisplayName, ntfCopy } from "./Notifications.copy";
import { RuleDialog, type RuleDialogState } from "./RuleDialog";
import {
  buildPolicyRows,
  isPluginEvent,
  policyLayout,
  type PolicyLayout,
  type PolicyRow,
} from "./PolicyTab.model";
import {
  ConfirmDialog,
  EmptyState,
  ErrorNotice,
  Notice,
  useElementWidth,
  type ConfirmSpec,
} from "./Notifications.ui";
import { Plus } from "lucide-react";

/** 事件列最多直接显示的事件数，其余折叠成「+N」；宽形态事件列固定 360px，3 个标签仍是单行。 */
const MAX_EVENT_CHIPS = 6;
const MAX_EVENT_CHIPS_WIDE = 3;

/** 三档列宽（WHTEST-1030）：内容区不足 800px 时用紧凑列宽。event 不给宽度 = 吃剩余宽度。
   表格不设最小宽度——`.table--auto` 会把表级 min-width 归零，更窄的容器里事件列跟着收窄、不出表内横向滚动；
   操作列 132px 是英文 Edit / Delete 两个按钮加格内边距的最小值。 */
const COLUMNS: Record<
  PolicyLayout,
  {
    kind: number;
    event?: number;
    subject: number;
    channels: number;
    enabled: number;
    actions: number;
  }
> = {
  wide: {
    kind: 76,
    event: 360,
    subject: 150,
    channels: 190,
    enabled: 76,
    actions: 116,
  },
  medium: { kind: 76, subject: 150, channels: 190, enabled: 76, actions: 116 },
  compact: { kind: 64, subject: 116, channels: 128, enabled: 64, actions: 132 },
};

const EMPTY_META: NotificationMeta = {
  channelKinds: [],
  inappChannelId: "inapp",
  recipientModes: [],
  levels: [],
  events: { groups: [], events: [], levels: [] },
  limits: {
    maxAttempts: 0,
    retryDelaysSeconds: [],
    maxRecipients: 0,
    retentionDays: 0,
  },
};

type NameMaps = {
  users: Map<string, { name: string; email?: string }>;
  roles: Map<string, { name: string }>;
  orgs: Map<string, { name: string }>;
};

function joinNames(
  ids: string[],
  map: Map<string, { name: string }>,
  missing: string,
  language: Language,
): string {
  const names = ids.map((id) => map.get(id)?.name || missing);
  return names.join(language === "en" ? ", " : "、");
}

function recipientText(
  rule: NotificationRule,
  meta: NotificationMeta,
  maps: NameMaps,
  missing: string,
  language: Language,
): string {
  const recipients = rule.recipients;
  if (recipients.mode === "users")
    return joinNames(recipients.users, maps.users, missing, language);
  if (recipients.mode === "roles")
    return joinNames(recipients.roles, maps.roles, missing, language);
  if (recipients.mode === "orgs")
    return joinNames(recipients.orgs, maps.orgs, missing, language);
  const mode = meta.recipientModes.find((item) => item.key === recipients.mode);
  return bilingual(language, mode?.label, recipients.mode);
}

export function PolicyTab() {
  const { language } = useTheme();
  const { can } = useComposition();
  // 只读角色（notification.view）只看表：开关置灰、编辑 / 删除 / 新增不渲染，写由服务端裁决。
  const canEdit = can("notification.edit");
  const copy = ntfCopy(language);
  const meta = useNotificationMeta(language);
  const t = copy.policy;
  const users = useRecipientOptions("users", language);
  const roles = useRecipientOptions("roles", language);
  const orgs = useRecipientOptions("orgs", language);
  const userMap = useRecipientNameMap(users);
  const roleMap = useRecipientNameMap(roles);
  const orgMap = useRecipientNameMap(orgs);
  const [policy, setPolicy] = useState<NotificationPolicyItem[] | null>(null);
  const [rules, setRules] = useState<NotificationRule[] | null>(null);
  const [channels, setChannels] = useState<NotificationChannel[]>([]);
  const [policyFailure, setPolicyFailure] = useState<unknown>(null);
  const [customFailure, setCustomFailure] = useState<unknown>(null);
  const [tick, setTick] = useState(0);
  /** 正在提交开关的行：`builtin:<事件键>` 或 `custom:<规则 id>`；可能同时有多行在途。 */
  const [busyKeys, setBusyKeys] = useState<readonly string[]>([]);
  /** 内置行开关提交失败的提示：下一次操作或手动关闭消失。 */
  const [notice, setNotice] = useState<string | null>(null);
  const [dialog, setDialog] = useState<RuleDialogState | null>(null);
  const [removing, setRemoving] = useState<NotificationRule | null>(null);
  const { items: toasts, push: toast, dismiss: dismissToast } = useToasts();
  const panelRef = useRef<HTMLElement>(null);
  const panelWidth = useElementWidth(panelRef);
  const layout = policyLayout(panelWidth);
  const showNote = layout === "wide";
  const widths = COLUMNS[layout];

  const reload = useCallback(() => setTick((value) => value + 1), []);

  // 内置段与自定义段分开取数（WHTEST-1031）：任一段失败只影响自己那几行，另一段照常展示与操作（各自重试）。
  useEffect(() => {
    let alive = true;
    // 每次重载都先清掉上一次的失败：重试成功后不能还停在错误态（否则一段空行会一直空着）。
    setPolicyFailure(null);
    notificationsApi
      .policy()
      .then((result) => {
        if (alive) setPolicy(result.items);
      })
      .catch((err: unknown) => {
        if (alive) setPolicyFailure(err);
      });
    return () => {
      alive = false;
    };
  }, [tick]);

  useEffect(() => {
    let alive = true;
    setCustomFailure(null);
    Promise.all([notificationsApi.rules(), notificationsApi.channels()])
      .then(([ruleResult, channelResult]) => {
        if (!alive) return;
        setRules(ruleResult.items);
        setChannels(channelResult.items);
      })
      .catch((err: unknown) => {
        if (alive) setCustomFailure(err);
      });
    return () => {
      alive = false;
    };
  }, [tick]);

  const policyError = policyFailure
    ? describeNotificationError(policyFailure, language)
    : null;
  const customError = customFailure
    ? describeNotificationError(customFailure, language)
    : null;
  const metaReady = meta.data ?? EMPTY_META;
  const channelById = new Map(channels.map((channel) => [channel.id, channel]));
  // 内置通道（站内信单例）按界面语言出本地化类型名（channelDisplayName，同 ChannelsTab）；其余显示管理员起的名字（WHTEST-2580）。
  const channelLabel = (channel: NotificationChannel | undefined): string =>
    channel ? channelDisplayName(channel, copy) : copy.rules.missing;
  const eventById = new Map(
    metaReady.events.events.map((event) => [event.key, event]),
  );
  const maps: NameMaps = { users: userMap, roles: roleMap, orgs: orgMap };
  // 内置行在前（按目录顺序）、自定义行在后（按接口顺序），同一张表里连续排。
  const rows = buildPolicyRows(policy ?? [], rules ?? []);
  const columnCount = 5 + (showNote ? 1 : 0) + (canEdit ? 1 : 0);
  const chipLimit = showNote ? MAX_EVENT_CHIPS_WIDE : MAX_EVENT_CHIPS;

  const groupLabel = (key: string) => {
    const group = meta.data?.events.groups.find((entry) => entry.key === key);
    return bilingual(language, group?.label, key);
  };
  const subjectLabel = (item: NotificationPolicyItem) => {
    const subjects = t.subjects as Record<string, string>;
    return subjects[item.subject] ?? item.subject;
  };
  const builtinNote = (item: NotificationPolicyItem): string => {
    if (isPluginEvent(item.key)) {
      // 插件事件的分组键是 plugin:<插件 id>，分组名就是插件名（目录里登记的）。
      return t.pluginNote(groupLabel(item.group));
    }
    return (t.notes as Record<string, string | undefined>)[item.key] ?? "";
  };

  const patchRule = (ruleId: string, value: Partial<NotificationRule>) => {
    setRules((items) =>
      (items ?? []).map((item) =>
        item.id === ruleId ? { ...item, ...value } : item,
      ),
    );
  };

  const toggleBuiltin = async (item: NotificationPolicyItem) => {
    const key = `builtin:${item.key}`;
    setBusyKeys((current) => [...current, key]);
    setNotice(null);
    const previous = item.enabled;
    const flip = (enabled: boolean) =>
      setPolicy((current) =>
        (current ?? []).map((row) =>
          row.key === item.key ? { ...row, enabled } : row,
        ),
      );
    flip(!previous);
    try {
      // PUT 只带这一个键。
      const view = await notificationsApi.updatePolicy({
        [item.key]: !previous,
      });
      // 只合入自己这一行：整表替换会把别的在途行已乐观翻转的开关拨回旧值（那一行自己的响应还没回来）。
      const saved = view.items.find((row) => row.key === item.key);
      setPolicy((current) =>
        (current ?? []).map((row) =>
          row.key === item.key
            ? { ...row, enabled: saved ? saved.enabled : !previous }
            : row,
        ),
      );
    } catch (err) {
      flip(previous);
      setNotice(describeNotificationError(err, language).message);
    } finally {
      // 只清自己的键：多行并行在途，先落定的一行不能把别行还在途的标记一并清掉。
      setBusyKeys((current) => current.filter((item) => item !== key));
    }
  };

  const toggleRule = async (rule: NotificationRule) => {
    const key = `custom:${rule.id}`;
    setBusyKeys((current) => [...current, key]);
    const previous = rule.enabled;
    patchRule(rule.id, { enabled: !previous });
    try {
      await notificationsApi.toggleRule(rule.id, !previous);
    } catch (err) {
      patchRule(rule.id, { enabled: previous });
      toast(describeNotificationError(err, language).message, "danger");
    } finally {
      // 只清自己的键：多行并行在途，先落定的一行不能把别行还在途的标记一并清掉。
      setBusyKeys((current) => current.filter((item) => item !== key));
    }
  };

  const removeSpec: ConfirmSpec | null = removing
    ? {
        title: copy.confirm.removeRuleTitle,
        description: copy.confirm.removeRuleDesc(removing.name),
        confirmLabel: copy.confirm.remove,
        run: async () => {
          await notificationsApi.deleteRule(removing.id);
          setRules((items) =>
            (items ?? []).filter((item) => item.id !== removing.id),
          );
        },
      }
    : null;

  /** 占位行：两段各自的骨架 / 错误空态，以及整表为空的兜底空态（错误行整行跨列）。 */
  type PolicyEntry =
    | {
        kind: "placeholder";
        ph: "error-policy" | "error-custom" | "empty";
        sk: number;
      }
    | { kind: "skeleton"; source: "policy" | "custom"; sk: number }
    | PolicyRow;

  const entryKey = (entry: PolicyEntry): string => {
    if (entry.kind === "skeleton") return `sk:${entry.source}:${entry.sk}`;
    if (entry.kind === "placeholder") return `ph:${entry.ph}:${entry.sk}`;
    return entry.kind === "builtin"
      ? `builtin:${entry.item.key}`
      : `custom:${entry.rule.id}`;
  };

  const skeletonCell = (
    <span className="skeleton skeleton-line ntf-skeleton-line" />
  );

  const eventChips = (entry: PolicyRow) => {
    if (entry.kind !== "custom") {
      return (
        <div className="ntf-chips">
          <span className="tag">{copy.kinds.inapp}</span>
          <span
            className="tag tag--outline ntf-policy-method-opt"
            title={t.builtinMethods.emailOptionalTitle}
          >
            {t.builtinMethods.emailOptional}
          </span>
        </div>
      );
    }
    const rule = entry.rule;
    const eventLabels = rule.events.map((key) =>
      bilingual(language, eventById.get(key)?.label, key),
    );
    const hiddenEvents = eventLabels.length - chipLimit;
    return (
      <div
        className="ntf-chips"
        title={eventLabels.join(language === "en" ? ", " : "、")}
      >
        {eventLabels.slice(0, chipLimit).map((eventLabel, index) => (
          <span className="tag" key={rule.events[index]}>
            {eventLabel}
          </span>
        ))}
        {hiddenEvents > 0 ? (
          <span className="tag tag--outline">
            {copy.rules.moreEvents(hiddenEvents)}
          </span>
        ) : null}
      </div>
    );
  };

  const eventCell = (entry: PolicyRow) => {
    // 窄容器不出「说明」列：说明 / 规则名称并入「事件」格。
    if (entry.kind === "builtin") {
      const label = bilingual(language, entry.item.label, entry.item.key);
      const note = builtinNote(entry.item);
      if (showNote) {
        return (
          <span className="ntf-cell-title" title={label}>
            {label}
          </span>
        );
      }
      return (
        <div className="ntf-rule-cell">
          <span className="ntf-cell-title" title={label}>
            {label}
          </span>
          {note ? (
            // 允许换行：说明是整句文案，单行省略会把「（执行归档的人除外）」这类限定词截掉。
            <span className="ntf-cell-sub ntf-policy-caption" title={note}>
              {note}
            </span>
          ) : null}
        </div>
      );
    }
    const rule = entry.rule;
    return (
      <div className="ntf-rule-cell">
        {showNote ? null : (
          <span className="ntf-cell-title" title={rule.name}>
            {rule.name}
          </span>
        )}
        {eventChips(entry)}
      </div>
    );
  };

  const policyColumns: NonNullable<TableProps<PolicyEntry>["columns"]> = [
    {
      title: t.columns.kind,
      key: "kind",
      width: widths.kind,
      sorter: textSorter<PolicyEntry>((entry) =>
        entry.kind === "builtin" || entry.kind === "custom" ? entry.kind : "",
      ),
      render: (_, entry) => {
        if (entry.kind === "skeleton") return skeletonCell;
        if (entry.kind === "placeholder") return null;
        return entry.kind === "builtin" ? (
          <span className="tag tag--outline ntf-policy-kind">
            {t.kinds.builtin}
          </span>
        ) : (
          <span className="tag ntf-policy-kind">{t.kinds.custom}</span>
        );
      },
    },
    {
      title: t.columns.event,
      key: "event",
      ...(widths.event ? { width: widths.event } : {}),
      sorter: textSorter<PolicyEntry>((entry) =>
        entry.kind === "builtin"
          ? bilingual(language, entry.item.label, entry.item.key)
          : entry.kind === "custom"
            ? entry.rule.events
                .map((key) => bilingual(language, eventById.get(key)?.label, key))
                .join(" ")
            : "",
      ),
      render: (_, entry) =>
        entry.kind === "skeleton"
          ? skeletonCell
          : entry.kind === "placeholder"
            ? null
            : eventCell(entry),
    },
    ...(showNote
      ? [
          {
            title: t.columns.note,
            key: "note",
            sorter: textSorter<PolicyEntry>((entry) =>
              entry.kind === "builtin"
                ? builtinNote(entry.item)
                : entry.kind === "custom"
                  ? entry.rule.name
                  : "",
            ),
            render: (_: unknown, entry: PolicyEntry) => {
              if (entry.kind === "skeleton") return skeletonCell;
              if (entry.kind === "placeholder") return null;
              if (entry.kind === "builtin") {
                const note = builtinNote(entry.item);
                return note ? (
                  <span className="ntf-policy-note" title={note}>
                    {note}
                  </span>
                ) : (
                  <span className="ntf-policy-na">{t.notApplicable}</span>
                );
              }
              return (
                <span className="ntf-policy-note" title={entry.rule.name}>
                  {entry.rule.name}
                </span>
              );
            },
          },
        ]
      : []),
    {
      title: t.columns.subject,
      key: "subject",
      width: widths.subject,
      className: "ntf-policy-subject",
      sorter: textSorter<PolicyEntry>((entry) =>
        entry.kind === "builtin"
          ? subjectLabel(entry.item)
          : entry.kind === "custom"
            ? recipientText(
                entry.rule,
                metaReady,
                maps,
                copy.rules.missing,
                language,
              )
            : "",
      ),
      render: (_, entry) =>
        entry.kind === "skeleton" ? (
          skeletonCell
        ) : entry.kind === "placeholder" ? null : entry.kind === "builtin" ? (
          <span className="ntf-policy-subject">{subjectLabel(entry.item)}</span>
        ) : (
          (() => {
            const recipients = recipientText(
              entry.rule,
              metaReady,
              maps,
              copy.rules.missing,
              language,
            );
            return (
              <span className="ntf-cell-ellipsis" title={recipients}>
                {recipients}
              </span>
            );
          })()
        ),
    },
    {
      title: t.columns.channels,
      key: "channels",
      width: widths.channels,
      sorter: textSorter<PolicyEntry>((entry) =>
        entry.kind === "custom"
          ? entry.rule.channels
              .map((channelId) => channelLabel(channelById.get(channelId)))
              .join(" ")
          : "",
      ),
      render: (_, entry) => {
        if (entry.kind === "skeleton") return skeletonCell;
        if (entry.kind === "placeholder") return null;
        if (entry.kind === "builtin") return eventChips(entry);
        return (
          <div className="ntf-chips">
            {entry.rule.channels.map((channelId) => {
              const channel = channelById.get(channelId);
              return (
                <span
                  key={channelId}
                  className={
                    channel && channel.enabled ? "tag" : "tag tag--outline"
                  }
                  title={channelLabel(channel)}
                >
                  {channelLabel(channel)}
                </span>
              );
            })}
          </div>
        );
      },
    },
    {
      title: t.columns.enabled,
      key: "enabled",
      width: widths.enabled,
      sorter: numberSorter<PolicyEntry>((entry) =>
        entry.kind === "builtin"
          ? entry.item.enabled
          : entry.kind === "custom"
            ? entry.rule.enabled
            : null,
      ),
      render: (_, entry) => {
        if (entry.kind === "skeleton") return skeletonCell;
        if (entry.kind === "placeholder") return null;
        if (entry.kind === "builtin") {
          const label = bilingual(language, entry.item.label, entry.item.key);
          const busy = busyKeys.includes(`builtin:${entry.item.key}`);
          return (
            <Switch
              checked={entry.item.enabled}
              aria-label={t.toggleAria(label, entry.item.enabled)}
              disabled={busy || !canEdit}
              onChange={() => void toggleBuiltin(entry.item)}
            />
          );
        }
        const busy = busyKeys.includes(`custom:${entry.rule.id}`);
        return (
          <Switch
            checked={entry.rule.enabled}
            aria-label={copy.rules.toggleAria(entry.rule.name, entry.rule.enabled)}
            disabled={busy || !canEdit}
            onChange={() => void toggleRule(entry.rule)}
          />
        );
      },
    },
    ...(canEdit
      ? [
          {
            title: t.columns.actions,
            key: "actions",
            width: widths.actions,
            align: "center" as const,
            className: "ntf-col-actions",
            render: (_: unknown, entry: PolicyEntry) => {
              if (entry.kind !== "custom") {
                return entry.kind === "builtin" ? (
                  <span className="ntf-policy-na">{t.notApplicable}</span>
                ) : null;
              }
              const busy = busyKeys.includes(`custom:${entry.rule.id}`);
              return (
                <>
                  <Button
                    htmlType="button"
                    className="btn btn-sm btn-ghost"
                    onClick={() =>
                      setDialog({ mode: "edit", rule: entry.rule })
                    }
                    disabled={busy}
                    type="text"
                    size="small"
                  >
                    {copy.rules.edit}
                  </Button>
                  <Button
                    htmlType="button"
                    className="btn btn-sm btn-ghost ntf-danger"
                    onClick={() => setRemoving(entry.rule)}
                    disabled={busy}
                    type="text"
                    size="small"
                  >
                    {copy.rules.remove}
                  </Button>
                </>
              );
            },
          },
        ]
      : []),
  ];

  // 两段独立取数（WHTEST-1031）：各自的骨架 / 错误行只影响自己那一段，另一段照常展示。
  const tableEntries: PolicyEntry[] = [];
  if (policy === null && !policyError) {
    for (let i = 0; i < 4; i += 1)
      tableEntries.push({ kind: "skeleton", source: "policy", sk: i });
  }
  if (policyError && policy === null)
    tableEntries.push({ kind: "placeholder", ph: "error-policy", sk: 0 });
  if (policy !== null)
    for (const item of policy) tableEntries.push({ kind: "builtin", item });
  if (rules === null && !customError) {
    for (let i = 0; i < 4; i += 1)
      tableEntries.push({ kind: "skeleton", source: "custom", sk: i });
  }
  if (customError && rules === null)
    tableEntries.push({ kind: "placeholder", ph: "error-custom", sk: 0 });
  if (rules !== null)
    for (const rule of rules) tableEntries.push({ kind: "custom", rule });
  if (
    policy !== null &&
    rules !== null &&
    rows.length === 0 &&
    !policyError &&
    !customError
  ) {
    tableEntries.push({ kind: "placeholder", ph: "empty", sk: 0 });
  }

  return (
    <section
      className="panel page-panel ntf-panel ntf-policy-panel"
      aria-label={t.title}
      ref={panelRef}
    >
      <header className="panel-header">
        <h2 className="panel-title">{t.title}</h2>
        <div className="panel-actions">
          {canEdit ? (
            <Button
              className="btn btn-primary"
              onClick={() => setDialog({ mode: "create" })}
            >
              <Plus size={15} />
              {t.add}
            </Button>
          ) : null}
        </div>
      </header>
      {notice ? (
        <div className="ntf-panel-notice">
          <Notice
            notice={{ tone: "danger", text: notice }}
            onDismiss={() => setNotice(null)}
          />
        </div>
      ) : null}
      {policyError && policy !== null ? (
        <div className="ntf-panel-notice">
          <ErrorNotice
            message={policyError.message}
            retryLabel={copy.retry}
            onRetry={reload}
          />
        </div>
      ) : null}
      {customError && rules !== null ? (
        <div className="ntf-panel-notice">
          <ErrorNotice
            message={customError.message}
            retryLabel={copy.retry}
            onRetry={reload}
          />
        </div>
      ) : null}
      <div className="table-wrap">
        <Table<PolicyEntry>
          className="table ntf-table ntf-policy-table"
          rowKey={(entry) => entryKey(entry)}
          columns={policyColumns}
          dataSource={tableEntries}
          pagination={false}
          scroll={{ x: true, y: 'auto' }}
          components={{
            body: {
              row: (
                props: React.HTMLAttributes<HTMLTableRowElement> & {
                  "data-ph"?: string;
                },
              ) => {
                const ph = props["data-ph"];
                if (ph === "error-policy" && policyError && policy === null) {
                  return (
                    <tr>
                      <td colSpan={columnCount}>
                        <EmptyState
                          title={
                            policyError.status === 403
                              ? copy.permissionDenied
                              : t.loadFailed
                          }
                          description={
                            policyError.status === 403
                              ? undefined
                              : policyError.message
                          }
                          action={
                            policyError.status === 403 ? undefined : (
                              <Button
                                htmlType="button"
                                className="btn btn-sm"
                                onClick={reload}
                                size="small"
                              >
                                {copy.retry}
                              </Button>
                            )
                          }
                        />
                      </td>
                    </tr>
                  );
                }
                if (ph === "error-custom" && customError && rules === null) {
                  return (
                    <tr>
                      <td colSpan={columnCount}>
                        <EmptyState
                          title={
                            customError.status === 403
                              ? copy.permissionDenied
                              : t.customLoadFailed
                          }
                          description={
                            customError.status === 403
                              ? undefined
                              : customError.message
                          }
                          action={
                            customError.status === 403 ? undefined : (
                              <Button
                                htmlType="button"
                                className="btn btn-sm"
                                onClick={reload}
                                size="small"
                              >
                                {copy.retry}
                              </Button>
                            )
                          }
                        />
                      </td>
                    </tr>
                  );
                }
                if (ph === "empty") {
                  return (
                    <tr>
                      <td colSpan={columnCount}>
                        <EmptyData variant="plain" title={t.emptyTitle}>
                          {canEdit ? (
                            <Button
                              htmlType="button"
                              className="btn btn-sm btn-primary"
                              onClick={() => setDialog({ mode: "create" })}
                              size="small"
                            >
                              {t.add}
                            </Button>
                          ) : undefined}
                        </EmptyData>
                      </td>
                    </tr>
                  );
                }
                return <tr {...props} />;
              },
            },
          }}
          onRow={(entry) => {
            if (entry.kind === "placeholder")
              return {
                "data-ph": entry.ph,
              } as React.HTMLAttributes<HTMLTableRowElement>;
            if (entry.kind === "custom") {
              return {
                "data-rule-id": entry.rule.id,
                className: entry.rule.enabled ? undefined : "is-off",
              } as React.HTMLAttributes<HTMLTableRowElement>;
            }
            return {};
          }}
        />
      </div>

      <RuleDialog
        state={dialog}
        channels={channels}
        onClose={() => setDialog(null)}
        onSaved={(saved) => {
          setDialog(null);
          if (rules === null) {
            // 清单本身没加载成功：不能只拿这一条新策略把表格填上，那会把其余策略全部藏起来。改为重新拉取。
            reload();
          } else {
            setRules((items) => {
              const current = items ?? [];
              // PUT 的响应不带派生统计（lastTriggeredAt = ""、triggerCount = 0），编辑时沿用表格里已有的值。
              return current.some((item) => item.id === saved.id)
                ? current.map((item) =>
                    item.id === saved.id
                      ? {
                          ...item,
                          ...saved,
                          lastTriggeredAt: item.lastTriggeredAt,
                          triggerCount: item.triggerCount,
                        }
                      : item,
                  )
                : [...current, saved];
            });
          }
          toast(copy.rules.saved(saved.name), "success");
        }}
      />
      <ConfirmDialog spec={removeSpec} onClose={() => setRemoving(null)} />

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </section>
  );
}
