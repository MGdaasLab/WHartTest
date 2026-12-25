/** 新增 / 编辑规则弹窗：事件 → 通道 → 接收人，外加级别、去重窗口与可选的自定义文案。 */
import { useEffect, useId, useState } from 'react';
import { useTheme } from '../../host';
import { AppDialog } from '../../host/AppDialog';
import {
  bilingual,
  describeNotificationError,
  notificationsApi,
  useMissingRecipients,
  useNotificationMeta,
  useRecipientOptions,
  type NotificationChannel,
  type NotificationRule,
  type RecipientMode,
} from './Notifications.api';
import { channelDisplayName, ntfCopy, type NtfCopy } from './Notifications.copy';
import { ErrorNotice, PickerList, type PickerItem } from './Notifications.ui';
import { Button, Collapse, Form, Input, Select, Switch } from 'antd';


export type RuleDialogState =
  | { mode: 'create' }
  | { mode: 'edit'; rule: NotificationRule };

type RuleFieldKey = keyof NtfCopy['ruleFields'];

/** 新建规则的默认去重窗口（与后端一致）；显式设成同一个值的存量规则无法与默认区分。 */
const DEFAULT_DEDUPE_MINUTES = 10;

/** 级别 / 去重窗口 / 自定义文案任一偏离新建默认值：编辑器打开「高级」区。 */
function hasAdvancedCustomization(rule: NotificationRule): boolean {
  return (
    (rule.level || 'default') !== 'default' ||
    rule.dedupeMinutes !== DEFAULT_DEDUPE_MINUTES ||
    rule.title.trim() !== '' ||
    rule.body.trim() !== ''
  );
}

interface RuleForm {
  name: string;
  events: string[];
  channels: string[];
  mode: RecipientMode;
  users: string[];
  roles: string[];
  orgs: string[];
  level: string;
  dedupeMinutes: string;
  title: string;
  body: string;
  enabled: boolean;
}

function emptyRule(): RuleForm {
  return {
    name: '',
    events: [],
    channels: [],
    mode: 'all',
    users: [],
    roles: [],
    orgs: [],
    level: 'default',
    dedupeMinutes: '10',
    title: '',
    body: '',
    enabled: true,
  };
}

function formFromRule(rule: NotificationRule): RuleForm {
  const recipients = rule.recipients ?? { mode: 'all', users: [], roles: [], orgs: [] };
  return {
    name: rule.name,
    events: [...rule.events],
    channels: [...rule.channels],
    mode: recipients.mode,
    users: [...recipients.users],
    roles: [...recipients.roles],
    orgs: [...recipients.orgs],
    level: rule.level || 'default',
    dedupeMinutes: String(rule.dedupeMinutes),
    title: rule.title,
    body: rule.body,
    enabled: rule.enabled,
  };
}

function validate(form: RuleForm): RuleFieldKey | null {
  if (!form.name.trim()) return 'name';
  if (form.events.length === 0) return 'events';
  if (form.channels.length === 0) return 'channels';
  if (form.mode === 'users' && form.users.length === 0) return 'recipients';
  if (form.mode === 'roles' && form.roles.length === 0) return 'recipients';
  if (form.mode === 'orgs' && form.orgs.length === 0) return 'recipients';
  if (!/^\d+$/.test(form.dedupeMinutes.trim()) || Number(form.dedupeMinutes) > 1440) return 'dedupeMinutes';
  return null;
}

export function RuleDialog({
  state,
  channels,
  onClose,
  onSaved,
}: {
  state: RuleDialogState | null;
  /** 当前全部通道（含已停用）：规则可以引用已停用的通道，重新启用后恢复投递。 */
  channels: NotificationChannel[];
  onClose: () => void;
  onSaved: (saved: NotificationRule) => void;
}) {
  const { language } = useTheme();
  const copy = ntfCopy(language);
  const formId = useId();
  const meta = useNotificationMeta(language);
  const isEdit = state?.mode === 'edit';
  const editing = state?.mode === 'edit' ? state.rule : null;
  const [form, setForm] = useState<RuleForm>(() =>
    state?.mode === 'edit' ? formFromRule(state.rule) : emptyRule(),
  );
  const [advancedOpen, setAdvancedOpen] = useState(() => state?.mode === 'edit' && hasAdvancedCustomization(state.rule));
  const [busy, setBusy] = useState(false);
  const [userKeyword, setUserKeyword] = useState('');
  const [failure, setFailure] = useState<string | null>(null);

  useEffect(() => {
    if (!state) return;
    setForm(state.mode === 'edit' ? formFromRule(state.rule) : emptyRule());
    setAdvancedOpen(state.mode === 'edit' && hasAdvancedCustomization(state.rule));
    setFailure(null);
    setBusy(false);
    // 搜索词随弹窗重置：弹窗重开时搜索框是空的，清单不能仍按上一次的关键词过滤。
    setUserKeyword('');
  }, [state]);

  const set = <K extends keyof RuleForm>(key: K, value: RuleForm[K]) => {
    setForm((prev) => ({ ...prev, [key]: value }));
  };

  const optionKind = form.mode === 'users' || form.mode === 'roles' ? form.mode : 'orgs';
  // 成员可能很多：按关键词改为服务端搜索；角色与组织数量有限，取全量后本地过滤即可。
  const options = useRecipientOptions(
    optionKind,
    language,
    optionKind === 'users' ? userKeyword : '',
  );
  const needsPick = form.mode === 'users' || form.mode === 'roles' || form.mode === 'orgs';
  const picked = form[optionKind];
  const setPicked = (ids: string[]) => set(optionKind, ids);
  const missing = useMissingRecipients(optionKind, picked);

  const eventGroups = (meta.data?.events.groups ?? []).map((group) => ({
    key: group.key,
    label: bilingual(language, group.label),
  }));
  const eventItems: PickerItem[] = (meta.data?.events.events ?? []).map((event) => ({
    id: event.key,
    label: bilingual(language, event.label),
    hint: event.key,
    group: event.group,
  }));
  // 规则引用的通道可能已被删除：保留引用并以「已删除」显示，避免编辑时静默丢掉。
  const knownChannelIds = new Set(channels.map((channel) => channel.id));
  const channelItems: PickerItem[] = [
    ...channels.map((channel) => ({
      id: channel.id,
      label: channelDisplayName(channel, copy),
      hint: channel.enabled ? undefined : copy.channels.disabled,
    })),
    ...form.channels
      .filter((id) => !knownChannelIds.has(id))
      .map((id) => ({ id, label: copy.rules.missing, hint: id })),
  ];
  // 规则引用的成员 / 角色 / 组织可能已被删除：保留引用并以「已删除」显示，用户才能取消勾选，否则每次保存都被服务端拒绝。
  const recipientOptions = options.data ?? [];
  const knownRecipientIds = new Set(recipientOptions.map((option) => option.id));
  const recipientItems: PickerItem[] = [
    // 已删除的排在最前：它们正是保存被拒的原因，不能埋在可能很长的成员列表末尾。
    // 关键词搜索刚返回的 id 此刻仍然存在（完整清单可能是本会话早期缓存的），不算已删除。
    ...missing
      .filter((id) => !knownRecipientIds.has(id))
      .map((id) => ({ id, label: copy.rules.missing, hint: id })),
    ...recipientOptions.map((option) => ({
      id: option.id,
      label: option.name || option.email || option.id,
      hint: optionKind === 'users' ? option.email : undefined,
    })),
  ];

  const submit = async () => {
    const invalid = validate(form);
    if (invalid) {
      setFailure(copy.ruleFields[invalid]);
      return;
    }
    setBusy(true);
    setFailure(null);
    try {
      const payload = {
        name: form.name.trim(),
        events: form.events,
        channels: form.channels,
        recipients: {
          mode: form.mode,
          users: form.mode === 'users' ? form.users : [],
          roles: form.mode === 'roles' ? form.roles : [],
          orgs: form.mode === 'orgs' ? form.orgs : [],
        },
        level: form.level,
        dedupeMinutes: Number(form.dedupeMinutes),
        title: form.title.trim(),
        body: form.body.trim(),
        enabled: form.enabled,
      };
      const saved = editing
        ? await notificationsApi.updateRule(editing.id, payload)
        : await notificationsApi.createRule(payload);
      onSaved(saved);
    } catch (err) {
      setFailure(describeNotificationError(err, language).message);
      setBusy(false);
    }
  };

  const t = copy.ruleDialog;
  const modes = meta.data?.recipientModes ?? [];

  return (
    <AppDialog
      open={Boolean(state)}
      onClose={onClose}
      title={isEdit ? t.editTitle : t.createTitle}
      size="lg"
      busy={busy}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
            {copy.cancel}
          </Button>
          <Button htmlType="submit" form={formId} className="btn btn-primary" disabled={busy} type="primary">
            {busy ? copy.saving : copy.save}
          </Button>
        </>
      }
    >
      <Form id={formId} className="ntf-rule-form" noValidate onFinish={() => void submit()}>
      <div className="form-grid">
        <div className="field col-span-2">
          <label className="field-label" htmlFor="ntf-rule-name">
            {t.name} <span className="req">*</span>
          </label>
          <Input
            className="input"
            id="ntf-rule-name"
            type="text"
            autoComplete="off"
            placeholder={t.namePlaceholder}
            value={form.name}
            onChange={(event) => set('name', event.target.value)}
            disabled={busy}
            data-autofocus
          />
        </div>

        <div className="field col-span-2">
          <span className="field-label">
            {t.events} <span className="req">*</span>
            <span className="ntf-picker-selected">{t.selected(form.events.length)}</span>
          </span>
          <PickerList
            ariaLabel={t.events}
            groups={eventGroups}
            items={eventItems}
            selected={form.events}
            onChange={(ids) => set('events', ids)}
            searchPlaceholder={t.eventsSearch}
            emptyText={t.noMatch}
            disabled={busy}
          />
        </div>

        <div className="field col-span-2">
          <span className="field-label">
            {t.channels} <span className="req">*</span>
            <span className="ntf-picker-selected">{t.selected(form.channels.length)}</span>
          </span>
          <PickerList
            ariaLabel={t.channels}
            groups={[]}
            items={channelItems}
            selected={form.channels}
            onChange={(ids) => set('channels', ids)}
            emptyText={t.channelsNone}
            disabled={busy}
          />
        </div>

        <div className="field">
          <label className="field-label" htmlFor="ntf-rule-mode">
            {t.recipients}
          </label>
            <Select
              className="select"
              id="ntf-rule-mode"
              value={form.mode}
              disabled={busy}
              onChange={(value) => {
                // 接收人方式一变，旧关键词对新清单没有意义：清掉，避免清单被一个看不见的搜索词过滤。
                setUserKeyword('');
                set('mode', value as RecipientMode);
              }}
            >
              {modes.map((mode) => (
                <Select.Option key={mode.key} value={mode.key}>
                  {bilingual(language, mode.label)}
                </Select.Option>
              ))}
            </Select>
        </div>

        {needsPick ? (
          <div className="field col-span-2">
            <span className="field-label">
              {t.recipients}
              <span className="ntf-picker-selected">{t.selected(picked.length)}</span>
            </span>
            <PickerList
              key={optionKind}
              ariaLabel={t.recipients}
              groups={[]}
              items={recipientItems}
              selected={picked}
              onChange={setPicked}
              searchPlaceholder={t.recipientSearch}
              onKeywordChange={optionKind === 'users' ? setUserKeyword : undefined}
              emptyText={t.noMatch}
              disabled={busy}
            />
            {options.error ? (
              <div className="ntf-panel-notice">
                <ErrorNotice
                  message={options.error.message}
                  retryLabel={copy.retry}
                  onRetry={options.retry}
                />
              </div>
            ) : null}
          </div>
        ) : null}

        <div className="col-span-2 ntf-switch-field">
          <Switch checked={form.enabled} aria-label={t.enabled} disabled={busy} onChange={(checked) => set('enabled', checked)} />
          <span>{t.enabled}</span>
        </div>
      </div>

      {/* 级别 / 去重窗口 / 自定义文案收进「高级」：默认折叠，编辑已设置的规则时自动展开。 */}
      <Collapse
        className="ntf-details"
        activeKey={advancedOpen ? ['advanced'] : []}
        onChange={(keys) => setAdvancedOpen(Array.isArray(keys) ? keys.includes('advanced') : keys === 'advanced')}
        items={[
          {
            key: 'advanced',
            label: t.advanced,
            children: <div className="form-grid ntf-details-body">
          <div className="field">
            <label className="field-label" htmlFor="ntf-rule-level">
              {t.level}
            </label>
              <Select
                className="select"
                id="ntf-rule-level"
                value={form.level}
                disabled={busy}
                onChange={(value) => set('level', value)}
              >
                {(meta.data?.levels ?? []).map((level) => (
                  <Select.Option key={level.key} value={level.key}>
                    {bilingual(language, level.label)}
                  </Select.Option>
                ))}
              </Select>
          </div>

          <div className="field">
            <label className="field-label" htmlFor="ntf-rule-dedupe">
              {t.dedupe}
            </label>
            <Input
              className="input"
              id="ntf-rule-dedupe"
              type="number"
              min={0}
              max={1440}
              value={form.dedupeMinutes}
              onChange={(event) => set('dedupeMinutes', event.target.value)}
              disabled={busy}
              aria-describedby="ntf-rule-dedupe-hint"
            />
            <span className="field-hint" id="ntf-rule-dedupe-hint">
              {t.dedupeHint}
            </span>
          </div>

          <div className="field col-span-2">
            <label className="field-label" htmlFor="ntf-rule-title">
              {t.titleTemplate}
            </label>
            <Input
              className="input"
              id="ntf-rule-title"
              type="text"
              autoComplete="off"
              placeholder={t.titleTemplatePlaceholder}
              value={form.title}
              onChange={(event) => set('title', event.target.value)}
              disabled={busy}
            />
          </div>
          <div className="field col-span-2">
            <label className="field-label" htmlFor="ntf-rule-body">
              {t.bodyTemplate}
            </label>
            <Input.TextArea
              className="textarea"
              id="ntf-rule-body"
              rows={3}
              placeholder={t.bodyTemplatePlaceholder}
              value={form.body}
              onChange={(event) => set('body', event.target.value)}
              disabled={busy}
              aria-describedby="ntf-rule-template-hint"
            />
            <span className="field-hint" id="ntf-rule-template-hint">
              {t.templateHint}
            </span>
          </div>
          </div>,
          },
        ]}
      />
      </Form>

      {failure ? (
        <div className="callout callout--danger ntf-dialog-alert" role="alert">
          <span>{failure}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
