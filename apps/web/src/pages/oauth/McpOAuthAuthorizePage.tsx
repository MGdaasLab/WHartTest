/**
 * 平台 MCP OAuth 2.1 浏览器授权确认页（/app/oauth/authorize）。
 *
 * 外部 MCP 客户端经 GET /oauth/authorize 校验后重定向至此：
 * - 未登录用户由 App.tsx 自动导向登录页并在登录后原样回跳；
 * - 已登录用户在此确认客户端、授权范围（mcp:tools / mcp:read）与有效期，
 *   提交后由服务端签发一次性 PKCE 授权码并跳回客户端回调地址。
 */
import React, { useEffect, useId, useState } from 'react';
import logoUrl from '../../assets/logo.svg';
import { useAuth } from '../../host/AuthProvider';
import { UserAvatar } from '../../host/UserAvatar';
import { useTheme, type Language } from '../../host/ThemeProvider';
import { ApiError, apiRequest } from '../../lib/api';
import { navigate } from '../../router';
import { ROUTE_BY_ID } from '../../routes';
import './McpOAuthAuthorizePage.css';
import { Button, Card, Checkbox, Form, Radio } from 'antd';
import { McpChevronIcon } from '../settings/panes/mcp/McpServers.icons';
import { groupPlatformTools } from '../settings/panes/mcp/McpServers.toolGroups';
import type { PlatformMcpTool } from '../settings/panes/mcp/McpServers.types';


interface ConsentAvailableTool {
  name: string;
  mcpName: string;
  mode: string;
  description: string;
  domain: string;
  exposed: boolean;
}

interface ConsentRequestInfo {
  clientId: string;
  clientName: string;
  clientUri: string;
  redirectUri: string;
  requestedScope: string;
  state: string;
  resource: string;
  allowedTtlDays: number[];
  defaultTtlDays: number;
  exposedToolsCount: number;
  readOnlyToolsCount: number;
  writeToolsCount: number;
  availableTools?: ConsentAvailableTool[];
  user: {
    id: string;
    name: string;
    email: string;
  };
}

interface ConsentDecisionResult {
  ok: boolean;
  approved: boolean;
  redirectTo: string;
}

interface ConsentCopy {
  title: string;
  subtitle: (client: string) => React.ReactNode;
  loading: string;
  invalidTitle: string;
  backToServer: string;
  scopeLegend: string;
  scopeToolsTitle: string;
  scopeToolsDesc: (total: number) => string;
  scopeReadTitle: string;
  scopeReadDesc: (readOnly: number) => string;
  toolsLegend: string;
  toolsHint: string;
  defaultPermissionLabel: string;
  allowAll: string;
  allowNone: string;
  selectedSummary: (selected: number, total: number) => string;
  atLeastOneTool: string;
  ttlLegend: string;
  ttlDays: (days: number) => string;
  redirectLabel: string;
  deny: string;
  approve: string;
  submitting: string;
  loadFailed: string;
  submitFailed: string;
}

const CONSENT_COPY: Record<Language, ConsentCopy> = {
  zh: {
    title: '授权访问 MCP 服务器',
    subtitle: (client) => (
      <>
        外部客户端 <span className="mcp-auth-client-name">{client}</span> 请求访问您的 WHartTest
        MCP 服务器，授权后可随时在「MCP 服务器 → 已授权客户端」中撤销。
      </>
    ),
    loading: '正在校验授权请求…',
    invalidTitle: '授权请求无效',
    backToServer: '返回 MCP 服务器',
    scopeLegend: '授权范围',
    scopeToolsTitle: '全部已暴露工具（mcp:tools）',
    scopeToolsDesc: (total) => `允许调用当前已暴露的全部读/写工具（共 ${total} 个），最终权限由下方勾选的工具决定。`,
    scopeReadTitle: '仅只读工具（mcp:read）',
    scopeReadDesc: (readOnly) => `仅允许查询类只读工具（共 ${readOnly} 个），自动拦截所有写入类工具。`,
    toolsLegend: '允许该客户端调用的工具',
    toolsHint: '默认全部勾选；可取消模块或单个工具来收窄权限。授权后这些勾选就是该客户端的工具权限，平台显式「禁止」规则仍会拦截。',
    defaultPermissionLabel: '工具的默认权限',
    allowAll: '全部允许',
    allowNone: '全部取消',
    selectedSummary: (selected, total) => `已选 ${selected}/${total}`,
    atLeastOneTool: '至少选择一个允许的工具',
    ttlLegend: '授权有效期',
    ttlDays: (days) => `${days} 天`,
    redirectLabel: '授权完成后将跳转至：',
    deny: '拒绝',
    approve: '允许授权',
    submitting: '正在处理…',
    loadFailed: '无法校验此次授权请求，请回到客户端重新发起授权。',
    submitFailed: '提交授权决定失败，请重试。',
  },
  en: {
    title: 'Authorize MCP Server Access',
    subtitle: (client) => (
      <>
        External client <span className="mcp-auth-client-name">{client}</span> is requesting access
        to your WHartTest MCP server. You can revoke access anytime in MCP Server → Authorized Clients.
      </>
    ),
    loading: 'Verifying authorization request…',
    invalidTitle: 'Invalid Authorization Request',
    backToServer: 'Back to MCP Server',
    scopeLegend: 'Permission Scope',
    scopeToolsTitle: 'All exposed tools (mcp:tools)',
    scopeToolsDesc: (total) =>
      `Allow read and write tools currently exposed (${total} total); final access is defined by the tools selected below.`,
    scopeReadTitle: 'Read-only tools (mcp:read)',
    scopeReadDesc: (readOnly) =>
      `Allow read-only query tools only (${readOnly} total); all write tools are blocked.`,
    toolsLegend: 'Tools allowed for this client',
    toolsHint: 'All tools are selected by default; uncheck modules or individual tools to narrow access. These selections become the client’s permissions; explicit platform Deny rules still apply.',
    defaultPermissionLabel: 'Default tool permission',
    allowAll: 'Allow all',
    allowNone: 'Clear all',
    selectedSummary: (selected, total) => `${selected}/${total} selected`,
    atLeastOneTool: 'Select at least one allowed tool',
    ttlLegend: 'Authorization Validity',
    ttlDays: (days) => `${days}d`,
    redirectLabel: 'After authorization, you will be redirected to: ',
    deny: 'Deny',
    approve: 'Authorize',
    submitting: 'Processing…',
    loadFailed: 'Unable to validate this authorization request. Please restart from your MCP client.',
    submitFailed: 'Failed to submit authorization decision. Please try again.',
  },
};

export function McpOAuthAuthorizePage() {
  const { language } = useTheme();
  const { user } = useAuth();
  const copy = CONSENT_COPY[language] ?? CONSENT_COPY.zh;
  const headingId = useId();
  const scopeToolsId = useId();
  const scopeReadId = useId();

  const [info, setInfo] = useState<ConsentRequestInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedScope, setSelectedScope] = useState<'mcp:tools' | 'mcp:read'>('mcp:read');
  const [selectedTtl, setSelectedTtl] = useState<number>(30);
  const [selectedToolNames, setSelectedToolNames] = useState<string[]>([]);
  const [expandedGroups, setExpandedGroups] = useState<Record<string, boolean>>({});
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const rawParams = new URLSearchParams(window.location.search);
  const queryParams = {
    responseType: rawParams.get('response_type') || 'code',
    clientId: rawParams.get('client_id') || '',
    redirectUri: rawParams.get('redirect_uri') || '',
    codeChallenge: rawParams.get('code_challenge') || '',
    codeChallengeMethod: rawParams.get('code_challenge_method') || 'S256',
    scope: rawParams.get('scope') || '',
    state: rawParams.get('state') || '',
    resource: rawParams.get('resource') || '',
  };

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    const qs = new URLSearchParams({
      response_type: queryParams.responseType,
      client_id: queryParams.clientId,
      redirect_uri: queryParams.redirectUri,
      code_challenge: queryParams.codeChallenge,
      code_challenge_method: queryParams.codeChallengeMethod,
      scope: queryParams.scope,
      state: queryParams.state,
      resource: queryParams.resource,
    });
    void apiRequest<ConsentRequestInfo>(`/api/v1/ai/mcp/platform/oauth/request?${qs.toString()}`)
      .then((payload) => {
        if (!active) return;
        setInfo(payload);
        // 最小权限默认：仅客户端显式请求 mcp:tools 时才预选全量工具，其余一律预选只读。
        const requestedScope = payload.requestedScope === 'mcp:tools' ? 'mcp:tools' : 'mcp:read';
        setSelectedScope(requestedScope);
        const tools = payload.availableTools || [];
        setSelectedToolNames(
          tools
            .filter((item) => requestedScope === 'mcp:tools' || item.mode !== '写')
            .map((item) => item.name),
        );
        setSelectedTtl(payload.defaultTtlDays || 30);
      })
      .catch((err) => {
        if (!active) return;
        setError(err instanceof ApiError ? err.message : copy.loadFailed);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [window.location.search]);

  const availableTools = info?.availableTools ?? [];
  const toolGroups = groupPlatformTools(
    availableTools.map((tool) => ({ ...tool, exposed: true })) as PlatformMcpTool[],
    language,
  );

  const eligibleMode = (mode: string): boolean => selectedScope === 'mcp:tools' || mode !== '写';

  const changeScope = (nextScope: 'mcp:tools' | 'mcp:read') => {
    setSelectedScope(nextScope);
    setSelectedToolNames(
      (info?.availableTools || [])
        .filter((tool) => nextScope === 'mcp:tools' || tool.mode !== '写')
        .map((tool) => tool.name),
    );
  };

  const toggleModuleTools = (names: string[], checked: boolean) => {
    setSelectedToolNames((prev) =>
      checked ? Array.from(new Set([...prev, ...names])) : prev.filter((name) => !names.includes(name)),
    );
  };

  const eligibleToolNames = availableTools
    .filter((tool) => eligibleMode(tool.mode))
    .map((tool) => tool.name);

  const selectAllEligible = (checked: boolean) => {
    setSelectedToolNames((prev) => {
      if (checked) return Array.from(new Set([...prev, ...eligibleToolNames]));
      return prev.filter((name) => !eligibleToolNames.includes(name));
    });
  };

  const toggleGroupExpanded = (key: string) => {
    setExpandedGroups((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const toggleTool = (name: string, checked: boolean) => {
    setSelectedToolNames((prev) =>
      checked ? (prev.includes(name) ? prev : [...prev, name]) : prev.filter((item) => item !== name),
    );
  };

  const submitDecision = async (decision: 'approve' | 'deny') => {
    if (!info || submitting) return;
    if (decision === 'approve' && availableTools.length > 0 && selectedToolNames.length === 0) {
      setSubmitError(copy.atLeastOneTool);
      return;
    }
    setSubmitting(true);
    setSubmitError(null);
    try {
      const res = await apiRequest<ConsentDecisionResult>('/api/v1/ai/mcp/platform/oauth/decision', {
        method: 'POST',
        json: {
          responseType: queryParams.responseType,
          clientId: info.clientId,
          redirectUri: info.redirectUri,
          codeChallenge: queryParams.codeChallenge,
          codeChallengeMethod: queryParams.codeChallengeMethod,
          scope: selectedScope,
          state: info.state,
          resource: info.resource,
          decision,
          ttlDays: selectedTtl,
          ...(availableTools.length > 0 ? { allowedTools: selectedToolNames } : {}),
        },
      });
      window.location.assign(res.redirectTo);
    } catch (err) {
      setSubmitError(err instanceof ApiError ? err.message : copy.submitFailed);
      setSubmitting(false);
    }
  };

  const handleSubmit = () => {
        void submitDecision('approve');
  };

  const displayName = info?.user.name || user?.name || '';
  const displayEmail = info?.user.email || user?.email || '';

  return (
    <main className="mcp-auth-shell" data-page="oauth-authorize">
      <Card className="mcp-auth-card" aria-labelledby={headingId}>
        <div className="mcp-auth-brand">
          <img className="mcp-auth-logo" src={logoUrl} alt="" />
          <span className="mcp-auth-brand-name">WHartTest</span>
        </div>

        {loading ? (
          <div className="mcp-auth-state" role="status" aria-live="polite">
            <h1 id={headingId} className="mcp-auth-title">
              {copy.title}
            </h1>
            <p className="mcp-auth-sub">{copy.loading}</p>
          </div>
        ) : error || !info ? (
          <div className="mcp-auth-state">
            <h1 id={headingId} className="mcp-auth-title">
              {copy.invalidTitle}
            </h1>
            <div className="callout callout--danger" role="alert">
              <span>{error || copy.loadFailed}</span>
            </div>
            <div className="mcp-auth-actions">
              <Button
                htmlType="button"
                className="btn btn-primary"
                onClick={() => navigate(ROUTE_BY_ID['settings-mcp-server']?.path || '/settings/mcp-server')}
               type="primary">
                {copy.backToServer}
              </Button>
            </div>
          </div>
        ) : (
          <>
            <h1 id={headingId} className="mcp-auth-title">
              {copy.title}
            </h1>
            <p className="mcp-auth-sub">{copy.subtitle(info.clientName)}</p>

            <div className="mcp-auth-account">
              <UserAvatar
                userId={info.user.id || user?.id}
                displayName={displayName}
                email={displayEmail}
                avatarUrl={user?.avatarUrl}
                avatarSeed={user?.avatarSeed}
                role={user?.role}
                size="sm"
              />
              <div className="mcp-auth-account-meta">
                <span className="ellipsis-title ellipsis-title--sm">{displayName}</span>
                {displayEmail ? <span className="ellipsis-sub">{displayEmail}</span> : null}
              </div>
            </div>

            <Form
              className="mcp-auth-form"
              method="POST"
              aria-labelledby={headingId}
              onFinish={handleSubmit}
            >
              <fieldset className="mcp-auth-fieldset">
                <legend className="mcp-auth-legend">{copy.scopeLegend}</legend>
                <div className="mcp-auth-options">
                  <div className="mcp-auth-option">
                    <Radio
                      id={scopeToolsId}
                      name="scope"
                      value="mcp:tools"
                      checked={selectedScope === 'mcp:tools'}
                      disabled={submitting}
                      onChange={() => changeScope('mcp:tools')}
                    />
                    <label className="mcp-auth-option-label" htmlFor={scopeToolsId}>
                      <span className="mcp-auth-option-title">{copy.scopeToolsTitle}</span>
                      <span className="mcp-auth-option-desc">
                        {copy.scopeToolsDesc(info.exposedToolsCount)}
                      </span>
                    </label>
                  </div>
                  <div className="mcp-auth-option">
                    <Radio
                      id={scopeReadId}
                      name="scope"
                      value="mcp:read"
                      checked={selectedScope === 'mcp:read'}
                      disabled={submitting}
                      onChange={() => changeScope('mcp:read')}
                    />
                    <label className="mcp-auth-option-label" htmlFor={scopeReadId}>
                      <span className="mcp-auth-option-title">{copy.scopeReadTitle}</span>
                      <span className="mcp-auth-option-desc">
                        {copy.scopeReadDesc(info.readOnlyToolsCount)}
                      </span>
                    </label>
                  </div>
                </div>
              </fieldset>

              {toolGroups.length > 0 ? (
                <fieldset className="mcp-auth-fieldset">
                  <legend className="mcp-auth-legend">{copy.toolsLegend}</legend>
                  <p className="mcp-auth-tools-hint">{copy.toolsHint}</p>
                  <div className="mcp-auth-tools-batch">
                    <span className="mcp-auth-tools-batch-label">
                      {copy.defaultPermissionLabel}
                      <span className="mcp-auth-tools-batch-count">
                        {copy.selectedSummary(selectedToolNames.length, eligibleToolNames.length)}
                      </span>
                    </span>
                    <div className="mcp-auth-tools-batch-actions">
                      <Button
                        htmlType="button"
                        size="small"
                        disabled={submitting || eligibleToolNames.length === 0}
                        onClick={() => selectAllEligible(true)}
                      >
                        {copy.allowAll}
                      </Button>
                      <Button
                        htmlType="button"
                        size="small"
                        disabled={submitting || selectedToolNames.length === 0}
                        onClick={() => selectAllEligible(false)}
                      >
                        {copy.allowNone}
                      </Button>
                    </div>
                  </div>
                  <div className="mcp-auth-module-list">
                    {toolGroups.map((group) => {
                      const eligibleTools = group.tools.filter((tool) => eligibleMode(tool.mode));
                      const names = eligibleTools.map((tool) => tool.name);
                      const selectedCount = names.filter((name) => selectedToolNames.includes(name)).length;
                      const allSelected = names.length > 0 && selectedCount === names.length;
                      const expanded = expandedGroups[group.key] === true;
                      return (
                        <div className="mcp-auth-module" key={group.key}>
                          <div className="mcp-auth-module-row">
                            <Checkbox
                              checked={allSelected}
                              indeterminate={selectedCount > 0 && !allSelected}
                              disabled={submitting || names.length === 0}
                              onChange={(event) => toggleModuleTools(names, event.target.checked)}
                            />
                            <Button
                              htmlType="button"
                              variant="text"
                              color="default"
                              className="mcp-auth-module-toggle"
                              aria-expanded={expanded}
                              onClick={() => toggleGroupExpanded(group.key)}
                            >
                              <McpChevronIcon open={expanded} />
                              <span className="mcp-auth-module-name">{group.label}</span>
                              <span className="mcp-auth-module-count">
                                {selectedCount}/{names.length}
                              </span>
                            </Button>
                          </div>
                          {expanded ? (
                            <div className="mcp-auth-tool-list">
                              {group.tools.map((tool) => {
                                const blocked =
                                  selectedScope === 'mcp:read' && tool.mode === '写';
                                return (
                                  <label className="mcp-auth-tool-row" key={tool.name}>
                                    <Checkbox
                                      checked={!blocked && selectedToolNames.includes(tool.name)}
                                      disabled={submitting || blocked}
                                      onChange={(event) => toggleTool(tool.name, event.target.checked)}
                                    />
                                    <span className="mcp-auth-tool-name" title={tool.name}>
                                      {tool.name}
                                    </span>
                                    <span className="mcp-auth-tool-mode">{tool.mode}</span>
                                  </label>
                                );
                              })}
                            </div>
                          ) : null}
                        </div>
                      );
                    })}
                  </div>
                </fieldset>
              ) : null}

              <fieldset className="mcp-auth-fieldset">
                <legend className="mcp-auth-legend">{copy.ttlLegend}</legend>
                <div className="mcp-auth-ttl-grid">
                  {(info.allowedTtlDays.length ? info.allowedTtlDays : [7, 30, 90, 365]).map(
                    (days) => {
                      const radioId = `mcp-ttl-${days}`;
                      return (
                        <div className="mcp-auth-ttl-pill" key={days}>
                          <Radio
                            id={radioId}
                            name="ttlDays"
                            value={String(days)}
                            checked={selectedTtl === days}
                            disabled={submitting}
                            onChange={() => setSelectedTtl(days)}
                          />
                          <label htmlFor={radioId}>{copy.ttlDays(days)}</label>
                        </div>
                      );
                    },
                  )}
                </div>
              </fieldset>

              <div className="mcp-auth-redirect">
                <span>{copy.redirectLabel}</span>
                <code>{info.redirectUri}</code>
              </div>

              {submitError ? (
                <div className="callout callout--danger" role="alert">
                  <span>{submitError}</span>
                </div>
              ) : null}

              <div className="mcp-auth-actions">
                <Button
                  htmlType="button"
                  className="btn"
                  disabled={submitting}
                  onClick={() => void submitDecision('deny')}
                >
                  {copy.deny}
                </Button>
                <Button
                  htmlType="submit"
                  className="btn btn-primary"
                  disabled={submitting || (availableTools.length > 0 && selectedToolNames.length === 0)}
                  type="primary"
                >
                  {submitting ? copy.submitting : copy.approve}
                </Button>
              </div>
            </Form>
          </>
        )}
      </Card>
    </main>
  );
}
