/**
 * 远程 MCP 的 OAuth 授权对话框（契约 docs/MCP-OAUTH.md §6）。
 *
 * 打开即展示授权状态并生成授权链接：callback 模式在浏览器完成登录后回到本窗口
 * 自动刷新状态；manual 模式展示降级说明与两个粘贴入口（回调 code / 整条回调 URL、
 * 访问令牌）。访问令牌只入后端存储，输入框 type=password 且永不回显已有值。
 *
 * 文案全部双语，颜色只走 theme.css token；授权入口按钮在 ExternalPanel 复用本文件的
 * OAUTH_COPY 与 McpOauthKeyIcon，避免出现第二套文案。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTheme, type Language } from '../../../../host';
import { ApiError } from '../../../../lib/api';
import { copyText } from '../../../../lib/clipboard';
import { mcpServersApi } from './McpServers.api';
import type {
  ExternalMcpOauth,
  ExternalMcpServer,
  McpOauthStartResult,
} from './McpServers.types';
import { McpDialog } from './McpServers.states';
import './McpServers.OAuthDialog.css';
import { Button, Input, Tag, type InputRef } from 'antd';
import { RefreshCcw } from 'lucide-react';


/** 授权服务器 / state 相关的失败原因（契约 §2 oauth.lastError 与 §4.1 reason）。 */
const OAUTH_REASON_CODES = [
  'callback_unreachable',
  'dynamic_registration_failed',
  'token_exchange_failed',
] as const;
type OauthReasonCode = (typeof OAUTH_REASON_CODES)[number];

/** 契约 §4 定义的业务错误码。 */
const OAUTH_ERROR_CODES = [
  'mcp_not_found',
  'mcp_oauth_unsupported',
  'mcp_oauth_failed',
  'mcp_oauth_invalid_code',
  'mcp_oauth_state_expired',
  'mcp_oauth_token_failed',
  'invalid_access_token',
] as const;
type OauthErrorCode = (typeof OAUTH_ERROR_CODES)[number];

function isReasonCode(value: string | null | undefined): value is OauthReasonCode {
  return Boolean(value) && (OAUTH_REASON_CODES as readonly string[]).includes(value as string);
}

function isErrorCode(value: string | null | undefined): value is OauthErrorCode {
  return Boolean(value) && (OAUTH_ERROR_CODES as readonly string[]).includes(value as string);
}

interface OAuthErrorCopy {
  mcp_not_found: string;
  mcp_oauth_unsupported: string;
  mcp_oauth_failed: string;
  mcp_oauth_invalid_code: string;
  mcp_oauth_state_expired: string;
  mcp_oauth_token_failed: string;
  invalid_access_token: string;
  forbidden: string;
  loginExpired: string;
  network: string;
  fallback: (detail: string) => string;
}

export interface OAuthCopy {
  title: (name: string) => string;
  statusAuthorized: string;
  statusNeeded: string;
  expiresAt: (value: string) => string;
  noExpiry: string;
  autoRenew: string;
  refresh: string;
  refreshing: string;
  lastErrorLine: (text: string) => string;
  urlLabel: string;
  urlPlaceholder: string;
  copy: string;
  copied: string;
  copyFailed: string;
  openInBrowser: string;
  regenerate: string;
  generating: string;
  manualTitle: string;
  codeLabel: string;
  codePlaceholder: string;
  exchange: string;
  exchanging: string;
  tokenLabel: string;
  tokenPlaceholder: string;
  saveToken: string;
  savingToken: string;
  disconnect: string;
  disconnecting: string;
  confirmDisconnect: string;
  cancel: string;
  close: string;
  exchangeSuccess: string;
  tokenSaved: string;
  disconnected: string;
  authorize: string;
  authorizedShort: string;
  authorizeTitle: (name: string) => string;
  authorizedTitle: (name: string) => string;
  testNeedsAuth: (name: string) => string;
  reasonLine: (text: string) => string;
  reasons: Record<OauthReasonCode, string>;
  errors: OAuthErrorCopy;
}

export const OAUTH_COPY: Record<Language, OAuthCopy> = {
  zh: {
    title: (name) => name + ' · OAuth 授权',
    statusAuthorized: '已授权',
    statusNeeded: '需要授权',
    expiresAt: (value) => '有效期至 ' + value,
    noExpiry: '长期有效',
    autoRenew: '可自动续期',
    refresh: '刷新状态',
    refreshing: '刷新中…',
    lastErrorLine: (text) => '上次失败原因：' + text,
    urlLabel: '授权地址',
    urlPlaceholder: '尚未生成授权链接',
    copy: '复制',
    copied: '已复制',
    copyFailed: '复制失败，请手动选择地址后复制',
    openInBrowser: '在浏览器打开',
    regenerate: '重新生成',
    generating: '生成中…',
    manualTitle: '手动完成授权',
    codeLabel: '回调 code 或整条回调 URL',
    codePlaceholder: 'code=… 或 https://…/callback?code=…',
    exchange: '用 code 换令牌',
    exchanging: '兑换中…',
    tokenLabel: '访问令牌',
    tokenPlaceholder: '粘贴访问令牌，保存后不再回显',
    saveToken: '保存令牌',
    savingToken: '保存中…',
    disconnect: '断开授权',
    disconnecting: '断开中…',
    confirmDisconnect: '确认断开',
    cancel: '取消',
    close: '关闭',
    exchangeSuccess: '授权成功，服务列表已刷新。',
    tokenSaved: '访问令牌已保存。',
    disconnected: '已断开授权。',
    authorize: '授权',
    authorizedShort: '已授权',
    authorizeTitle: (name) => '为 ' + name + ' 配置 OAuth 授权',
    authorizedTitle: (name) => name + ' 已授权，查看或断开',
    testNeedsAuth: (name) => name + ' 需要 OAuth 授权，点击行内「授权」完成授权。',
    reasonLine: (text) => '已降级为手动授权：' + text,
    reasons: {
      callback_unreachable: '平台无法推导出浏览器可访问的回调地址。',
      dynamic_registration_failed: '授权服务器不支持动态客户端注册。',
      token_exchange_failed: '回调换取访问令牌失败。',
    },
    errors: {
      mcp_not_found: 'MCP 服务不存在，可能已被删除。',
      mcp_oauth_unsupported: '该服务未声明 OAuth 元数据，请直接粘贴访问令牌。',
      mcp_oauth_failed: '请求授权服务器失败，请稍后重试。',
      mcp_oauth_invalid_code: '授权码无效或已过期，请重新复制回调地址里的 code。',
      mcp_oauth_state_expired: '授权会话已过期，请重新生成授权链接。',
      mcp_oauth_token_failed: '换取访问令牌失败，请检查授权服务器后重试。',
      invalid_access_token: '请填写访问令牌。',
      forbidden: '没有权限执行该操作。',
      loginExpired: '登录状态已失效，请重新登录。',
      network: '请求失败，请检查网络后重试。',
      fallback: (detail) => detail,
    },
  },
  en: {
    title: (name) => name + ' · OAuth authorization',
    statusAuthorized: 'Authorized',
    statusNeeded: 'Authorization required',
    expiresAt: (value) => 'Expires ' + value,
    noExpiry: 'No expiry',
    autoRenew: 'Auto-refreshes',
    refresh: 'Refresh status',
    refreshing: 'Refreshing…',
    lastErrorLine: (text) => 'Last failure: ' + text,
    urlLabel: 'Authorization URL',
    urlPlaceholder: 'No authorization URL yet',
    copy: 'Copy',
    copied: 'Copied',
    copyFailed: 'Copy failed — select the URL and copy it manually',
    openInBrowser: 'Open in browser',
    regenerate: 'Regenerate',
    generating: 'Generating…',
    manualTitle: 'Finish manually',
    codeLabel: 'Callback code or full callback URL',
    codePlaceholder: 'code=… or https://…/callback?code=…',
    exchange: 'Exchange code',
    exchanging: 'Exchanging…',
    tokenLabel: 'Access token',
    tokenPlaceholder: 'Paste an access token; it is never shown again',
    saveToken: 'Save token',
    savingToken: 'Saving…',
    disconnect: 'Disconnect',
    disconnecting: 'Disconnecting…',
    confirmDisconnect: 'Confirm disconnect',
    cancel: 'Cancel',
    close: 'Close',
    exchangeSuccess: 'Authorized. Server list refreshed.',
    tokenSaved: 'Access token saved.',
    disconnected: 'Authorization disconnected.',
    authorize: 'Authorize',
    authorizedShort: 'Authorized',
    authorizeTitle: (name) => 'Configure OAuth for ' + name,
    authorizedTitle: (name) => name + ' is authorized; view or disconnect',
    testNeedsAuth: (name) => name + ' requires OAuth authorization — click Authorize in its row.',
    reasonLine: (text) => 'Fell back to manual authorization: ' + text,
    reasons: {
      callback_unreachable: 'The platform cannot derive a browser-reachable callback address.',
      dynamic_registration_failed: 'The authorization server does not support dynamic client registration.',
      token_exchange_failed: 'Exchanging the callback for an access token failed.',
    },
    errors: {
      mcp_not_found: 'The MCP server no longer exists.',
      mcp_oauth_unsupported: 'This server does not declare OAuth metadata; paste an access token instead.',
      mcp_oauth_failed: 'Requesting the authorization server failed. Try again later.',
      mcp_oauth_invalid_code: 'The code is invalid or expired; copy it from the callback address again.',
      mcp_oauth_state_expired: 'The authorization session expired; regenerate the authorization link.',
      mcp_oauth_token_failed: 'Token exchange failed; check the authorization server and retry.',
      invalid_access_token: 'Enter an access token.',
      forbidden: 'You do not have permission for this action.',
      loginExpired: 'Your session expired; sign in again.',
      network: 'Request failed. Check your network and try again.',
      fallback: (detail) => detail,
    },
  },
};

function errorText(error: unknown, language: Language): string {
  const t = OAUTH_COPY[language];
  if (error instanceof ApiError) {
    if (isErrorCode(error.code)) return t.errors[error.code];
    if (error.status === 403) return t.errors.forbidden;
    if (error.status === 401) return t.errors.loginExpired;
    if (error.status >= 500) return t.errors.network;
    return t.errors.fallback(error.message || 'HTTP ' + error.status);
  }
  if (error instanceof Error && error.message) return error.message;
  return t.errors.network;
}

function reasonText(value: string, language: Language): string {
  const t = OAUTH_COPY[language];
  return isReasonCode(value) ? t.reasons[value] : value;
}

function formatMoment(value: string, language: Language): string {
  const timestamp = Date.parse(value);
  if (Number.isNaN(timestamp)) return value;
  return new Date(timestamp).toLocaleString(language === 'zh' ? 'zh-CN' : 'en-US', { hour12: false });
}

/** 授权入口图标（钥匙）：行内按钮与状态区共用，继承 currentColor。 */
export function McpOauthKeyIcon() {
  return (
    <svg className="ic" viewBox="0 0 16 16" aria-hidden="true">
      <circle cx="5.6" cy="10.4" r="3.1" fill="none" stroke="currentColor" strokeWidth="1.4" />
      <path d="M7.8 8.2 13 3M11 5l2 2M12.4 3.6l2 2" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
    </svg>
  );
}

export interface OAuthDialogProps {
  open: boolean;
  server: ExternalMcpServer;
  onClose: () => void;
  /** 授权成功 / 断开后刷新列表状态。 */
  onOauthChanged: () => void;
  onNotify: (tone: 'success' | 'danger' | 'info', text: string) => void;
}

export function OAuthDialog({ open, server, onClose, onOauthChanged, onNotify }: OAuthDialogProps) {
  const { language } = useTheme();
  const t = OAUTH_COPY[language];

  const [status, setStatus] = useState<ExternalMcpOauth>(server.oauth);
  const [start, setStart] = useState<McpOauthStartResult | null>(null);
  const [starting, setStarting] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [codeDraft, setCodeDraft] = useState('');
  const [tokenDraft, setTokenDraft] = useState('');
  const [exchanging, setExchanging] = useState(false);
  const [savingToken, setSavingToken] = useState(false);
  const [disconnecting, setDisconnecting] = useState(false);
  const [confirmDisconnect, setConfirmDisconnect] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const urlRef = useRef<InputRef>(null);
  const copyTimer = useRef<number | null>(null);
  const authorizedRef = useRef(server.oauth.authorized);
  /** start 响应可能乱序回来（快速重开 / 重复点击），只采用最新一次。 */
  const startTicket = useRef(0);

  useEffect(
    () => () => {
      if (copyTimer.current) window.clearTimeout(copyTimer.current);
    },
    [],
  );

  const applyOauth = useCallback((next: ExternalMcpOauth) => {
    setStatus(next);
    authorizedRef.current = next.authorized;
  }, []);

  const refreshStatus = useCallback(
    async (announce: boolean) => {
      setRefreshing(true);
      try {
        const next = await mcpServersApi.getOauthStatus(server.id);
        const becameAuthorized = next.authorized && !authorizedRef.current;
        applyOauth(next);
        if (becameAuthorized) {
          onOauthChanged();
          onNotify('success', OAUTH_COPY[language].exchangeSuccess);
        }
      } catch (err) {
        if (announce) setError(errorText(err, language));
      } finally {
        setRefreshing(false);
      }
    },
    [applyOauth, language, onNotify, onOauthChanged, server.id],
  );

  const runStart = useCallback(async () => {
    const ticket = ++startTicket.current;
    setStarting(true);
    setError(null);
    try {
      const result = await mcpServersApi.startOauth(server.id);
      if (ticket === startTicket.current) setStart(result);
    } catch (err) {
      if (ticket === startTicket.current) {
        setStart(null);
        setError(errorText(err, language));
      }
    } finally {
      if (ticket === startTicket.current) setStarting(false);
    }
  }, [language, server.id]);

  // 打开对话框时重置本地草稿；语言切换不重跑，避免清空已粘贴内容。
  useEffect(() => {
    if (!open) return;
    setStatus(server.oauth);
    authorizedRef.current = server.oauth.authorized;
    setStart(null);
    setCodeDraft('');
    setTokenDraft('');
    setError(null);
    setCopied(false);
    setConfirmDisconnect(false);
    setRefreshing(false);
    if (server.oauth.authorized) void refreshStatus(false);
    else void runStart();
    // 只随打开状态 / 服务切换重置，语言切换不重跑。
  }, [open, server.id]);

  // callback 模式：浏览器授权完成回到本窗口后自动同步状态。
  useEffect(() => {
    if (!open) return;
    const sync = () => void refreshStatus(false);
    const onVisibility = () => {
      if (document.visibilityState === 'visible') sync();
    };
    window.addEventListener('focus', sync);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.removeEventListener('focus', sync);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [open, refreshStatus]);

  const copyUrl = async () => {
    const url = start?.authorizeUrl ?? '';
    if (!url) return;
    const ok = await copyText(url);
    if (ok) {
      setCopied(true);
      setError(null);
      if (copyTimer.current) window.clearTimeout(copyTimer.current);
      copyTimer.current = window.setTimeout(() => setCopied(false), 2000);
      return;
    }
    setError(t.copyFailed);
    urlRef.current?.focus();
    urlRef.current?.select();
  };

  const submitCode = async () => {
    const value = codeDraft.trim();
    if (!value) {
      setError(t.errors.mcp_oauth_invalid_code);
      return;
    }
    setExchanging(true);
    setError(null);
    try {
      const saved = await mcpServersApi.exchangeCode(server.id, value, start?.redirectUri ?? null);
      applyOauth(saved.oauth);
      setCodeDraft('');
      setStart(null);
      setConfirmDisconnect(false);
      onOauthChanged();
      onNotify('success', t.exchangeSuccess);
    } catch (err) {
      setError(errorText(err, language));
    } finally {
      setExchanging(false);
    }
  };

  const submitToken = async () => {
    const value = tokenDraft.trim();
    if (!value) {
      setError(t.errors.invalid_access_token);
      return;
    }
    setSavingToken(true);
    setError(null);
    try {
      const saved = await mcpServersApi.saveToken(server.id, { accessToken: value });
      applyOauth(saved.oauth);
      setTokenDraft('');
      setConfirmDisconnect(false);
      onOauthChanged();
      onNotify('success', t.tokenSaved);
    } catch (err) {
      setError(errorText(err, language));
    } finally {
      setSavingToken(false);
    }
  };

  const disconnect = async () => {
    setDisconnecting(true);
    setError(null);
    try {
      const saved = await mcpServersApi.disconnectOauth(server.id);
      applyOauth(saved.oauth);
      setStart(null);
      setConfirmDisconnect(false);
      onOauthChanged();
      onNotify('success', t.disconnected);
    } catch (err) {
      setError(errorText(err, language));
    } finally {
      setDisconnecting(false);
    }
  };

  const canOpen = Boolean(start?.authorizeUrl && /^https?:\/\//i.test(start.authorizeUrl));
  const busy = starting || exchanging || savingToken || disconnecting;

  return (
    <McpDialog
      open={open}
      title={t.title(server.name)}
      busy={busy}
      onClose={onClose}
      footer={
        <>
          {status.authorized ? (
            confirmDisconnect ? (
              <>
                <Button
                  htmlType="button"
                  className="btn btn-sm btn-ghost"
                  onClick={() => setConfirmDisconnect(false)}
                  disabled={disconnecting}
                 type="text" size="small">
                  {t.cancel}
                </Button>
                <Button
                  htmlType="button"
                  className="btn btn-sm btn-danger"
                  onClick={() => void disconnect()}
                  disabled={disconnecting}
                 danger size="small">
                  {disconnecting ? t.disconnecting : t.confirmDisconnect}
                </Button>
              </>
            ) : (
              <Button
                htmlType="button"
                className="btn btn-sm btn-ghost mcp-oauth-disconnect"
                onClick={() => setConfirmDisconnect(true)}
                disabled={busy}
               type="text" size="small">
                {t.disconnect}
              </Button>
            )
          ) : null}
          <span className="mcp-oauth-footer-spacer" />
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
            {t.close}
          </Button>
        </>
      }
    >
      <div className="mcp-oauth">
        <div className="mcp-oauth-head">
          <Tag className={status.authorized ? 'status status--success' : 'status status--warning'} color={status.authorized ? 'success' : 'warning'}>
            {status.authorized ? t.statusAuthorized : t.statusNeeded}
          </Tag>
          {status.authorized ? (
            <span className="mcp-oauth-meta">
              {status.expiresAt ? t.expiresAt(formatMoment(status.expiresAt, language)) : t.noExpiry}
              {status.hasRefreshToken ? ' · ' + t.autoRenew : ''}
            </span>
          ) : null}
          <Button
            htmlType="button"
            className="mcp-oauth-refresh"
            onClick={() => void refreshStatus(true)}
            disabled={refreshing || busy}
          >
            <RefreshCcw size={15} />
            {refreshing ? t.refreshing : t.refresh}
          </Button>
        </div>

        {status.lastError ? (
          <div className="callout callout--warning mcp-oauth-callout" role="status">
            <span>{t.lastErrorLine(reasonText(status.lastError, language))}</span>
          </div>
        ) : null}

        <div className="mcp-oauth-section">
          <div className="field">
            <label className="field-label" htmlFor="mcp-oauth-url">
              {t.urlLabel}
            </label>
            <div className="input-group">
              <Input
                ref={urlRef}
                className="input mcp-mono"
                id="mcp-oauth-url"
                type="text"
                readOnly
                spellCheck={false}
                value={start?.authorizeUrl ?? ''}
                placeholder={starting ? t.generating : t.urlPlaceholder}
                onFocus={(event) => event.currentTarget.select()}
              />
              <Button
                htmlType="button"
                className="btn btn-sm"
                onClick={() => void copyUrl()}
                disabled={!start?.authorizeUrl}
               size="small">
                {copied ? t.copied : t.copy}
              </Button>
            </div>
          </div>
          <div className="mcp-oauth-btns">
            {canOpen ? (
              <a
                className="btn btn-sm"
                href={start?.authorizeUrl}
                target="_blank"
                rel="noopener noreferrer"
              >
                {t.openInBrowser}
              </a>
            ) : null}
            <Button
              onClick={() => void runStart()}
              disabled={busy}>
              {starting ? t.generating : t.regenerate}
            </Button>
          </div>
          {start?.reason ? (
            <div className="callout callout--warning mcp-oauth-callout" role="status">
              <span>{t.reasonLine(reasonText(start.reason, language))}</span>
            </div>
          ) : null}
        </div>

        <div className="mcp-oauth-section">
          <div className="mcp-oauth-section-title">{t.manualTitle}</div>
          <div className="field">
            <label className="field-label" htmlFor="mcp-oauth-code">
              {t.codeLabel}
            </label>
            <div className="input-group">
              <Input
                className="input mcp-mono"
                id="mcp-oauth-code"
                type="text"
                autoComplete="off"
                spellCheck={false}
                value={codeDraft}
                placeholder={t.codePlaceholder}
                onChange={(event) => setCodeDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') void submitCode();
                }}
                disabled={exchanging}
              />
              <Button
                htmlType="button"
                className="btn btn-sm"
                onClick={() => void submitCode()}
                disabled={exchanging || !codeDraft.trim()}
               size="small">
                {exchanging ? t.exchanging : t.exchange}
              </Button>
            </div>
          </div>
          <div className="field">
            <label className="field-label" htmlFor="mcp-oauth-token">
              {t.tokenLabel}
            </label>
            <div className="input-group">
              <Input.Password
                className="input mcp-mono"
                id="mcp-oauth-token"

                autoComplete="new-password"
                spellCheck={false}
                value={tokenDraft}
                placeholder={t.tokenPlaceholder}
                onChange={(event) => setTokenDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') void submitToken();
                }}
                disabled={savingToken}
              />
              <Button
                htmlType="button"
                className="btn btn-sm"
                onClick={() => void submitToken()}
                disabled={savingToken || !tokenDraft.trim()}
               size="small">
                {savingToken ? t.savingToken : t.saveToken}
              </Button>
            </div>
          </div>
        </div>

        {error ? (
          <div className="callout callout--danger mcp-dialog-alert" role="alert">
            <span>{error}</span>
          </div>
        ) : null}
      </div>
    </McpDialog>
  );
}
