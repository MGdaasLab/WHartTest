/** 添加 / 编辑外部 MCP 服务（Streamable HTTP / SSE，暂不支持 stdio）。 */
import { useEffect, useId, useState } from 'react';
import { useComposition, useTheme, type Language } from '../../../../host';
import { mcpServersApi, describeMcpError } from './McpServers.api';
import { externalScopeOptions } from './McpServers.caps';
import { MCP_SCOPE_COPY } from './McpServers.ExternalPanel';
import {
  MCP_TRANSPORT_OPTIONS,
  apiTransportValue,
  type ExternalMcpServer,
  type ItemScope,
  type McpTransportOption,
} from './McpServers.types';
import { McpDialog } from './McpServers.states';
import { Button, Form, Input, Radio, Select } from 'antd';


export interface AddMcpServerDialogProps {
  open: boolean;
  server?: ExternalMcpServer | null;
  /**
   * ai.mcp.create（composition.uiCapabilities）：可新建公共项，决定默认可见范围与能否选「公共」；
   * 未传时组件自行读取。私有项任何登录用户可自建，入口本身不设点。
   */
  canCreate?: boolean;
  onClose: () => void;
  onSaved: (saved: ExternalMcpServer, isEdit: boolean) => void;
}

/** 弹窗文案双语（WHTEST-2580）：范围（scope）文案在 MCP_SCOPE_COPY，错误经 describeMcpError。 */
const DIALOG_COPY: Record<Language, {
  addTitle: string;
  editTitle: string;
  cancel: string;
  save: string;
  saving: string;
  nameLabel: string;
  namePlaceholder: string;
  transportLabel: string;
  urlLabel: string;
  tokenLabel: string;
  tokenConfigured: (masked: string) => string;
  tokenOptional: string;
  keepToken: string;
  clearToken: string;
  errNameRequired: string;
  errUrlInvalid: string;
}> = {
  zh: {
    addTitle: '添加 MCP 服务',
    editTitle: '编辑 MCP 服务',
    cancel: '取消',
    save: '保存',
    saving: '保存中…',
    nameLabel: '名称',
    namePlaceholder: '例如 gitlab',
    transportLabel: '传输',
    urlLabel: '服务 URL',
    tokenLabel: '访问令牌（Bearer Token）',
    tokenConfigured: (masked) => `已配置（${masked}），留空保持不变`,
    tokenOptional: '可选，留空表示无需认证',
    keepToken: '保留原令牌',
    clearToken: '清除已存令牌',
    errNameRequired: '请填写服务名称。',
    errUrlInvalid: '服务 URL 必须以 http:// 或 https:// 开头。',
  },
  en: {
    addTitle: 'Add MCP service',
    editTitle: 'Edit MCP service',
    cancel: 'Cancel',
    save: 'Save',
    saving: 'Saving…',
    nameLabel: 'Name',
    namePlaceholder: 'e.g. gitlab',
    transportLabel: 'Transport',
    urlLabel: 'Service URL',
    tokenLabel: 'Access token (Bearer Token)',
    tokenConfigured: (masked) => `Configured (${masked}); leave blank to keep`,
    tokenOptional: 'Optional; leave blank for unauthenticated access',
    keepToken: 'Keep saved token',
    clearToken: 'Clear saved token',
    errNameRequired: 'Enter a service name.',
    errUrlInvalid: 'Service URL must start with http:// or https://.',
  },
};

function toTransportOption(raw?: string): McpTransportOption {
  return (raw || '').trim().toLowerCase() === 'sse' ? 'sse' : 'streamable-http';
}

/** 新建默认：可新建公共项 → 公共，否则私有；编辑时沿用该项当前范围。 */
function initialScope(canCreate: boolean, server?: ExternalMcpServer | null): ItemScope {
  if (server) return server.scope === 'private' ? 'private' : 'public';
  return canCreate ? 'public' : 'private';
}

export function AddMcpServerDialog({
  open,
  server,
  canCreate: canCreateProp,
  onClose,
  onSaved,
}: AddMcpServerDialogProps) {
  const { language } = useTheme();
  const copy = DIALOG_COPY[language];
  const formId = useId();
  const { can } = useComposition();
  const canCreate = canCreateProp ?? can('ai.mcp.create');
  const scopeCopy = MCP_SCOPE_COPY[language];
  /** 不能新建公共项时只能建 / 保持私有：不渲染「公共」选项，提交时也只会带 private。 */
  const scopeOptions: ReadonlyArray<ItemScope> = externalScopeOptions(canCreate, server?.scope ?? null);
  const isEdit = Boolean(server);
  const [name, setName] = useState('');
  const [transport, setTransport] = useState<McpTransportOption>('streamable-http');
  const [target, setTarget] = useState('');
  const [authToken, setAuthToken] = useState('');
  const [clearToken, setClearToken] = useState(false);
  const [scope, setScope] = useState<ItemScope>('private');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setName(server?.name ?? '');
    setTransport(toTransportOption(server?.transport));
    setTarget(server?.command ?? '');
    setAuthToken('');
    setClearToken(false);
    setScope(initialScope(canCreate, server));
    setError(null);
    setSubmitting(false);
  }, [open, server, canCreate]);

  const submit = async () => {
    const trimmedName = name.trim();
    const trimmedTarget = target.trim();
    const trimmedToken = authToken.trim();
    if (!trimmedName) {
      setError(copy.errNameRequired);
      return;
    }
    if (!/^https?:\/\/[^/\s]+/i.test(trimmedTarget)) {
      setError(copy.errUrlInvalid);
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const saved = isEdit && server
        ? await mcpServersApi.updateExternal(server.id, {
            name: trimmedName,
            transport: apiTransportValue(transport),
            command: trimmedTarget,
            ...(clearToken ? { authToken: '' } : trimmedToken ? { authToken: trimmedToken } : {}),
            scope,
          })
        : await mcpServersApi.createExternal({
            name: trimmedName,
            transport: apiTransportValue(transport),
            command: trimmedTarget,
            ...(trimmedToken ? { authToken: trimmedToken } : {}),
            scope,
          });
      onSaved(saved, isEdit);
    } catch (err) {
      setError(describeMcpError(err, language));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <McpDialog
      open={open}
      title={isEdit ? copy.editTitle : copy.addTitle}
      busy={submitting}
      onClose={onClose}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={submitting}>
            {copy.cancel}
          </Button>
          <Button
            htmlType="submit"
            form={formId}
            className="btn btn-primary"
            data-onboarding="mcp-add-save"
            disabled={submitting}
           type="primary">
            {submitting ? copy.saving : copy.save}
          </Button>
        </>
      }
    >
      <Form id={formId} className="form-grid" noValidate onFinish={() => void submit()}>
        <div className="field col-span-2" data-onboarding="mcp-add-name-field">
          <label className="field-label" htmlFor="mcp-add-name">
            {copy.nameLabel} <span className="req">*</span>
          </label>
          <Input
            className="input"
            id="mcp-add-name"
            type="text"
            autoComplete="off"
            placeholder={copy.namePlaceholder}
            value={name}
            onChange={(event) => setName(event.target.value)}
            disabled={submitting}
          />
        </div>
        <div className="field col-span-2" data-onboarding="mcp-add-transport-field">
          <label className="field-label" htmlFor="mcp-add-transport">
            {copy.transportLabel}
          </label>
            <Select
              className="select"
              id="mcp-add-transport"
              value={transport}
              onChange={(value) => setTransport(value as McpTransportOption)}
              disabled={submitting}
            >
              {MCP_TRANSPORT_OPTIONS.map((option) => (
                <Select.Option key={option.value} value={option.value}>
                  {option.value}
                </Select.Option>
              ))}
            </Select>
        </div>
        <div className="field col-span-2" data-onboarding="mcp-add-url-field">
          <label className="field-label" htmlFor="mcp-add-target">
            {copy.urlLabel} <span className="req">*</span>
          </label>
          <Input
            className="input mcp-mono"
            id="mcp-add-target"
            type="url"
            autoComplete="off"
            spellCheck={false}
            placeholder={
              transport === 'sse'
                ? 'https://mcp.example.com/sse'
                : 'https://mcp.example.com/mcp'
            }
            value={target}
            onChange={(event) => setTarget(event.target.value)}
            disabled={submitting}
          />
        </div>
        <div className="field col-span-2" data-onboarding="mcp-add-token-field">
          <label className="field-label" htmlFor="mcp-add-token">
            {copy.tokenLabel}
          </label>
          <Input.Password
            className="input mcp-mono"
            id="mcp-add-token"

            autoComplete="new-password"
            spellCheck={false}
            placeholder={
              isEdit && server?.hasAuthToken && !clearToken
                ? copy.tokenConfigured(server.authTokenMasked)
                : copy.tokenOptional
            }
            value={authToken}
            onChange={(event) => {
              setClearToken(false);
              setAuthToken(event.target.value);
            }}
            disabled={submitting || clearToken}
          />
          {isEdit && server?.hasAuthToken ? (
            <Button
              htmlType="button"
              className="btn btn-sm btn-ghost mcp-token-clear"
              onClick={() => {
                setClearToken((prev) => !prev);
                setAuthToken('');
              }}
              disabled={submitting}
             type="text" size="small">
              {clearToken ? copy.keepToken : copy.clearToken}
            </Button>
          ) : null}
        </div>
        <fieldset className="mcp-scope-field col-span-2" data-onboarding="mcp-add-scope-field">
          <legend className="field-label">{scopeCopy.scopeLabel}</legend>
          <Radio.Group
            className="radio-option-list mcp-scope-options"
            value={scope}
            disabled={submitting}
            onChange={(event) => setScope(event.target.value as ItemScope)}
          >
            {scopeOptions.map((option) => (
              <Radio key={option} value={option}>
                {option === 'public' ? scopeCopy.scopePublic : scopeCopy.scopePrivate}
              </Radio>
            ))}
          </Radio.Group>
          {!canCreate ? <span className="field-hint">{scopeCopy.scopePublicOnlyAdmins}</span> : null}
        </fieldset>
      </Form>
      {error ? (
        <div className="callout callout--danger mcp-dialog-alert" role="alert">
          <span>{error}</span>
        </div>
      ) : null}
    </McpDialog>
  );
}
