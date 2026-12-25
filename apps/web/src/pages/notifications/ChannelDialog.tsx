/** 新增 / 编辑通道弹窗（邮件 SMTP、Webhook）。密钥留空表示保留原值；可先测试发送再保存。 */
import { useEffect, useId, useState } from 'react';
import { useAuth, useTheme } from '../../host';
import { AppDialog } from '../../host/AppDialog';
import {
  describeNotificationError,
  notificationsApi,
  type ChannelKind,
  type EmailChannelView,
  type NotificationChannel,
  type NotificationMeta,
  type WebhookChannelView,
} from './Notifications.api';
import { ntfCopy, type NtfCopy } from './Notifications.copy';
import { Notice, type NoticeState } from './Notifications.ui';
import { Button, Form, Input, Select, Switch } from 'antd';


export type ChannelDialogState =
  | { mode: 'create'; kind: ChannelKind }
  | { mode: 'edit'; channel: NotificationChannel };

type Security = 'ssl' | 'starttls' | 'none';

interface ChannelForm {
  kind: ChannelKind;
  name: string;
  host: string;
  port: string;
  security: Security;
  username: string;
  password: string;
  fromAddress: string;
  fromName: string;
  recipients: string;
  url: string;
  secret: string;
  headers: string;
  payloadTemplate: string;
  enabled: boolean;
}

function emptyForm(kind: ChannelKind): ChannelForm {
  return {
    kind,
    name: '',
    host: '',
    port: '465',
    security: 'ssl',
    username: '',
    password: '',
    fromAddress: '',
    fromName: '',
    recipients: '',
    url: '',
    secret: '',
    headers: '',
    payloadTemplate: '',
    enabled: true,
  };
}

/** 编辑时密钥、地址、请求头一律留空：留空提交表示保留原值，也避免把脱敏后的占位值写回库里。 */
function formFromChannel(channel: NotificationChannel): ChannelForm {
  const config = (channel.config ?? {}) as Partial<EmailChannelView & WebhookChannelView>;
  const security: Security =
    config.security === 'starttls' || config.security === 'none' ? config.security : 'ssl';
  return {
    ...emptyForm(channel.kind),
    name: channel.name,
    host: config.host ?? '',
    port: String(config.port ?? 465),
    security,
    username: config.username ?? '',
    fromAddress: config.fromAddress ?? '',
    fromName: config.fromName ?? '',
    recipients: (config.recipients ?? []).join(', '),
    payloadTemplate: config.payloadTemplate ?? '',
    enabled: channel.enabled,
  };
}

function splitAddresses(text: string): string[] {
  return Array.from(
    new Set(
      text
        .split(/[,;\s]+/)
        .map((item) => item.trim())
        .filter(Boolean),
    ),
  );
}

function parseHeaders(text: string): Record<string, string> {
  const headers: Record<string, string> = {};
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    const separator = line.indexOf(':');
    const name = line.slice(0, separator).trim();
    if (separator <= 0 || !name) throw new Error('invalid header line');
    headers[name] = line.slice(separator + 1).trim();
  }
  return headers;
}

function buildConfig(form: ChannelForm): Record<string, unknown> {
  if (form.kind === 'email') {
    return {
      host: form.host.trim(),
      port: Number(form.port),
      security: form.security,
      username: form.username.trim(),
      fromAddress: form.fromAddress.trim(),
      fromName: form.fromName.trim(),
      recipients: splitAddresses(form.recipients),
      ...(form.password ? { password: form.password } : {}),
    };
  }
  const url = form.url.trim();
  const headersText = form.headers.trim();
  return {
    ...(url ? { url } : {}),
    ...(form.secret ? { secret: form.secret } : {}),
    ...(headersText ? { headers: parseHeaders(headersText) } : {}),
    payloadTemplate: form.payloadTemplate,
    // 不发送 timeoutSeconds：页面没有编辑入口，硬编码会把接口配置的 1–30 秒超时在「只改名」时重置成默认值。
  };
}

/** 只做「必填是否为空」的本地检查；格式校验以服务端为准（它按字段报错）。 */
function missingField(form: ChannelForm, isEdit: boolean): ChannelFieldKey | null {
  if (!form.name.trim()) return 'name';
  if (form.kind === 'email') {
    if (!form.host.trim()) return 'host';
    if (!form.fromAddress.trim()) return 'fromAddress';
    return null;
  }
  if (!form.url.trim() && !isEdit) return 'url';
  if (form.headers.trim()) {
    try {
      parseHeaders(form.headers);
    } catch {
      return 'headers';
    }
  }
  return null;
}

type ChannelFieldKey = keyof NtfCopy['channelFields'];

export function ChannelDialog({
  state,
  meta,
  onClose,
  onSaved,
}: {
  state: ChannelDialogState | null;
  meta: NotificationMeta | null;
  onClose: () => void;
  onSaved: (saved: NotificationChannel) => void;
}) {
  const { language } = useTheme();
  const { user } = useAuth();
  const copy = ntfCopy(language);
  const formId = useId();
  const isEdit = state?.mode === 'edit';
  const editing = state?.mode === 'edit' ? state.channel : null;
  const [form, setForm] = useState<ChannelForm>(() =>
    state?.mode === 'edit' ? formFromChannel(state.channel) : emptyForm(state?.kind ?? 'email'),
  );
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const [testNotice, setTestNotice] = useState<NoticeState | null>(null);

  useEffect(() => {
    if (!state) return;
    setForm(state.mode === 'edit' ? formFromChannel(state.channel) : emptyForm(state.kind));
    setFailure(null);
    setTestNotice(null);
    setBusy(false);
    setTesting(false);
  }, [state]);

  const set = <K extends keyof ChannelForm>(key: K, value: ChannelForm[K]) => {
    setForm((prev) => ({ ...prev, [key]: value }));
  };

  const kinds = (meta?.channelKinds ?? []).filter((kind) => kind.key !== 'inapp');
  const view = (editing?.config ?? {}) as Partial<EmailChannelView & WebhookChannelView>;

  const validate = (): boolean => {
    const missing = missingField(form, Boolean(isEdit));
    if (!missing) return true;
    setFailure(copy.channelFields[missing]);
    return false;
  };

  const runTest = async () => {
    if (!validate()) return;
    const config = buildConfig(form);
    const draftEmail = form.kind === 'email' && !(view.recipients ?? []).length && !splitAddresses(form.recipients).length;
    if (draftEmail && !user?.email) {
      setTestNotice({ tone: 'warning', text: copy.channelDialog.noTestRecipient });
      return;
    }
    setTesting(true);
    setTestNotice(null);
    setFailure(null);
    try {
      // 编辑中：带 channelId，服务端把当前表单（草稿）覆盖在已保存的配置上再测——留空的密钥 / 地址 /
      // 请求头沿用已存值，所以「改了主机再点测试」测的就是眼前这份表单，且不会改动已存配置。
      const result = await notificationsApi.testChannel(
        editing
          ? { channelId: editing.id, name: form.name, config }
          : { kind: form.kind, name: form.name, config },
      );
      setTestNotice({ tone: 'success', text: copy.channelDialog.testOk(result.latencyMs) });
    } catch (err) {
      setTestNotice({ tone: 'danger', text: describeNotificationError(err, language).message });
    } finally {
      setTesting(false);
    }
  };

  const submit = async () => {
    if (!validate()) return;
    setBusy(true);
    setFailure(null);
    try {
      const payload = {
        kind: form.kind,
        name: form.name.trim(),
        config: buildConfig(form),
        enabled: form.enabled,
      };
      const saved = editing
        ? await notificationsApi.updateChannel(editing.id, payload)
        : await notificationsApi.createChannel(payload);
      onSaved(saved);
    } catch (err) {
      setFailure(describeNotificationError(err, language).message);
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open={Boolean(state)}
      onClose={onClose}
      title={isEdit ? copy.channelDialog.editTitle : copy.channelDialog.createTitle}
      busy={busy}
      footer={
        <>
          <Button htmlType="button" className="btn btn-ghost ntf-test-button" onClick={() => void runTest()} disabled={busy || testing} type="text">
            {testing ? copy.channelDialog.testing : copy.channelDialog.test}
          </Button>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
            {copy.cancel}
          </Button>
          <Button htmlType="submit" form={formId} className="btn btn-primary" data-onboarding="ntf-channel-save" disabled={busy || testing} type="primary">
            {busy ? copy.saving : copy.save}
          </Button>
        </>
      }
    >
      <Form id={formId} className="form-grid" noValidate onFinish={() => void submit()}>
        {!isEdit ? (
          <div className="field col-span-2" data-onboarding="ntf-channel-kind-field">
            <label className="field-label" htmlFor="ntf-channel-kind">
              {copy.channelDialog.kind}
            </label>
              <Select
                className="select"
                id="ntf-channel-kind"
                value={form.kind}
                disabled={busy || testing}
                onChange={(value) => setForm((prev) => ({ ...emptyForm(value as ChannelKind), name: prev.name, enabled: prev.enabled }))}
              >
                {kinds.map((kind) => (
                  <Select.Option key={kind.key} value={kind.key}>
                    {language === 'en' ? kind.label.en : kind.label.zh}
                  </Select.Option>
                ))}
              </Select>
          </div>
        ) : null}

        <div className="field col-span-2" data-onboarding="ntf-channel-name-field">
          <label className="field-label" htmlFor="ntf-channel-name">
            {copy.channelDialog.name} <span className="req">*</span>
          </label>
          <Input
            className="input"
            id="ntf-channel-name"
            type="text"
            autoComplete="off"
            placeholder={copy.channelDialog.namePlaceholder}
            value={form.name}
            onChange={(event) => set('name', event.target.value)}
            disabled={busy || testing}
            data-autofocus
          />
        </div>

        {form.kind === 'email' ? (
          <>
            <div className="field" data-onboarding="ntf-channel-config">
              <label className="field-label" htmlFor="ntf-channel-host">
                {copy.channelDialog.host} <span className="req">*</span>
              </label>
              <Input className="input" id="ntf-channel-host" type="text" autoComplete="off" spellCheck={false} placeholder={copy.channelDialog.hostPlaceholder} value={form.host} onChange={(event) => set('host', event.target.value)} disabled={busy || testing} />
            </div>
            <div className="field">
              <label className="field-label" htmlFor="ntf-channel-port">
                {copy.channelDialog.port}
              </label>
              <Input className="input" id="ntf-channel-port" type="number" min={1} max={65535} value={form.port} onChange={(event) => set('port', event.target.value)} disabled={busy || testing} />
            </div>
            <div className="field col-span-2">
              <label className="field-label" htmlFor="ntf-channel-security">
                {copy.channelDialog.security}
              </label>
                <Select  id="ntf-channel-security" value={form.security} onChange={(value) => set('security', value as Security)} disabled={busy || testing}>
                  {(['ssl', 'starttls', 'none'] as const).map((value) => (
                    <Select.Option key={value} value={value}>
                      {copy.channels.security[value]}
                    </Select.Option>
                  ))}
                </Select>
            </div>
            <div className="field col-span-2">
              <label className="field-label" htmlFor="ntf-channel-from">
                {copy.channelDialog.fromAddress} <span className="req">*</span>
              </label>
              <Input className="input" id="ntf-channel-from" type="email" autoComplete="off" spellCheck={false} value={form.fromAddress} onChange={(event) => set('fromAddress', event.target.value)} disabled={busy || testing} />
            </div>
            <div className="field col-span-2">
              <label className="field-label" htmlFor="ntf-channel-from-name">
                {copy.channelDialog.fromName}
              </label>
              <Input className="input" id="ntf-channel-from-name" type="text" autoComplete="off" value={form.fromName} onChange={(event) => set('fromName', event.target.value)} disabled={busy || testing} />
            </div>
            <div className="field">
              <label className="field-label" htmlFor="ntf-channel-username">
                {copy.channelDialog.username}
              </label>
              <Input className="input" id="ntf-channel-username" type="text" autoComplete="off" value={form.username} onChange={(event) => set('username', event.target.value)} disabled={busy || testing} />
            </div>
            <div className="field">
              <label className="field-label" htmlFor="ntf-channel-password">
                {copy.channelDialog.password}
              </label>
              <Input.Password
                className="input"
                id="ntf-channel-password"

                autoComplete="new-password"
                spellCheck={false}
                placeholder={view.hasPassword ? copy.channelDialog.passwordKeep(view.passwordMasked ?? '') : copy.channelDialog.passwordPlaceholder}
                value={form.password}
                onChange={(event) => set('password', event.target.value)}
                disabled={busy || testing}
              />
            </div>
            <div className="field col-span-2">
              <label className="field-label" htmlFor="ntf-channel-recipients">
                {copy.channelDialog.recipients}
              </label>
              <Input className="input" id="ntf-channel-recipients" type="text" autoComplete="off" spellCheck={false} placeholder={copy.channelDialog.recipientsPlaceholder} value={form.recipients} onChange={(event) => set('recipients', event.target.value)} disabled={busy || testing} />
            </div>
          </>
        ) : (
          <>
            <div className="field col-span-2" data-onboarding="ntf-channel-config">
              <label className="field-label" htmlFor="ntf-channel-url">
                {copy.channelDialog.url} {!isEdit ? <span className="req">*</span> : null}
              </label>
              <Input
                className="input ntf-mono"
                id="ntf-channel-url"
                type="url"
                autoComplete="off"
                spellCheck={false}
                placeholder={isEdit && view.url ? copy.channelDialog.urlKeep(view.url) : copy.channelDialog.urlPlaceholder}
                value={form.url}
                onChange={(event) => set('url', event.target.value)}
                disabled={busy || testing}
              />
            </div>
            <div className="field col-span-2">
              <label className="field-label" htmlFor="ntf-channel-secret">
                {copy.channelDialog.secret}
              </label>
              <Input.Password
                className="input ntf-mono"
                id="ntf-channel-secret"

                autoComplete="new-password"
                spellCheck={false}
                placeholder={view.hasSecret ? copy.channelDialog.passwordKeep(view.secretMasked ?? '') : copy.channelDialog.secretPlaceholder}
                value={form.secret}
                onChange={(event) => set('secret', event.target.value)}
                disabled={busy || testing}
              />
            </div>
            <div className="field col-span-2">
              <label className="field-label" htmlFor="ntf-channel-headers">
                {copy.channelDialog.headers}
              </label>
              <Input.TextArea
                className="textarea ntf-mono"
                id="ntf-channel-headers"
                rows={3}
                spellCheck={false}
                placeholder={view.hasHeaders ? copy.channelDialog.headersKeep(view.headerNames?.length ?? 0) : copy.channelDialog.headersPlaceholder}
                value={form.headers}
                onChange={(event) => set('headers', event.target.value)}
                disabled={busy || testing}
              />
            </div>
            <div className="field col-span-2">
              <label className="field-label" htmlFor="ntf-channel-template">
                {copy.channelDialog.template}
              </label>
              <Input.TextArea className="textarea ntf-mono" id="ntf-channel-template" rows={4} spellCheck={false} placeholder={copy.channelDialog.templatePlaceholder} value={form.payloadTemplate} onChange={(event) => set('payloadTemplate', event.target.value)} disabled={busy || testing} />
            </div>
          </>
        )}

        <div className="col-span-2 ntf-switch-field" data-onboarding="ntf-channel-enabled">
          <Switch checked={form.enabled} aria-label={copy.channelDialog.enabled} disabled={busy || testing} onChange={(checked) => set('enabled', checked)} />
          <span>{copy.channelDialog.enabled}</span>
        </div>
      </Form>

      {testNotice ? <Notice notice={testNotice} onDismiss={() => setTestNotice(null)} /> : null}
      {failure ? (
        <div className="callout callout--danger ntf-dialog-alert" role="alert">
          <span>{failure}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
