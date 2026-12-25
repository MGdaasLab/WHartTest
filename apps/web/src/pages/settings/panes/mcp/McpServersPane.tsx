/**
 * MCP 服务（设置 · settings-mcp，契约 settings.mcp@1）。
 *
 * 接入外部 MCP 服务列表 / 启停 / 连通性测试 / OAuth 授权；平台对外暴露的
 * 「MCP 服务器」已独立迁移至右上角个人账户菜单（settings-mcp-server）。
 * 数据全部来自 /api/v1/ai/mcp/*；写操作先二次确认，结果以提示条反馈，权限由后端裁决。
 */
import { useCallback, useMemo, useState } from 'react';
import { Slot, ToastHost, useComposition, useTheme, useToasts, type Language } from '../../../../host';
import {
  describeMcpError,
  mcpServersApi,
  type ExternalMcpQuery,
  type ExternalStatusFilter,
  type ExternalTransportFilter,
} from './McpServers.api';
import { useDebouncedValue, useExternalMcpServers } from './McpServers.hooks';
import { canTestExternalServer, mcpActionCaps } from './McpServers.caps';
import type { ExternalMcpServer, McpTestRecord } from './McpServers.types';
import { ExternalMcpPanel, type ExternalMcpFilters } from './McpServers.ExternalPanel';
import { AddMcpServerDialog } from './McpServers.AddServerDialog';
import { OAUTH_COPY, OAuthDialog } from './McpServers.OAuthDialog';
import {
  McpConfirmDialog,
  McpDialog,
  type McpConfirmSpec,
  type McpNoticeTone,
} from './McpServers.states';
import './McpServersPane.css';
import { Button, Tag } from 'antd';
import { Plus, RefreshCcw } from 'lucide-react';


/** 确认框与提示条文案双语（WHTEST-2580）；错误正文仍走 describeMcpError（已按语言出文案）。 */
const PANE_COPY: Record<Language, {
  testOk: (name: string, latency: string, tools: number) => string;
  testNoLatency: string;
  testFail: (name: string, message: string) => string;
  testFailLabel: string;
  deleteTitle: (name: string) => string;
  deleteDesc: string;
  deleteConfirm: string;
  deletedToast: (name: string) => string;
  enableTitle: (name: string) => string;
  disableTitle: (name: string) => string;
  enableDesc: (name: string) => string;
  disableDesc: string;
  enableConfirm: string;
  disableConfirm: string;
  toggledToast: (name: string, enabled: boolean) => string;
  savedToast: (name: string, isEdit: boolean) => string;
  toolsTitle: (name: string, count: number) => string;
  refreshTools: string;
  refreshingTools: string;
  close: string;
  emptyTools: string;
}> = {
  zh: {
    testOk: (name, latency, tools) => `${name} 连接正常 · ${latency} · ${tools} 个工具`,
    testNoLatency: '未测延迟',
    testFail: (name, message) => `${name} 连接失败${message ? `：${message}` : ''}`,
    testFailLabel: '连接失败',
    deleteTitle: (name) => `删除 ${name}`,
    deleteDesc: '删除后该外部 MCP 服务配置及已缓存的工具列表将被移除，无法撤销。',
    deleteConfirm: '删除',
    deletedToast: (name) => `已删除 MCP 服务「${name}」`,
    enableTitle: (name) => `启用 ${name}`,
    disableTitle: (name) => `停用 ${name}`,
    enableDesc: (name) => `确认启用 MCP 服务「${name}」？`,
    disableDesc: '停用后该服务的工具不再对对话与任务开放，已配置的地址会保留。',
    enableConfirm: '启用',
    disableConfirm: '停用',
    toggledToast: (name, enabled) => `${name} 已${enabled ? '启用' : '停用'}`,
    savedToast: (name, isEdit) =>
      isEdit ? `已更新 MCP 服务「${name}」` : `已添加 MCP 服务「${name}」，正在检测握手…`,
    toolsTitle: (name, count) => `${name} · 工具清单（${count}）`,
    refreshTools: '刷新工具',
    refreshingTools: '刷新中…',
    close: '关闭',
    emptyTools: '暂无工具，请先点击「刷新工具」完成 MCP 握手拉取。',
  },
  en: {
    testOk: (name, latency, tools) => `${name} connected · ${latency} · ${tools} tools`,
    testNoLatency: 'latency not measured',
    testFail: (name, message) => `${name} connection failed${message ? `: ${message}` : ''}`,
    testFailLabel: 'Connection failed',
    deleteTitle: (name) => `Delete ${name}`,
    deleteDesc: 'The external MCP service configuration and its cached tool list will be removed. This cannot be undone.',
    deleteConfirm: 'Delete',
    deletedToast: (name) => `MCP service "${name}" deleted`,
    enableTitle: (name) => `Enable ${name}`,
    disableTitle: (name) => `Disable ${name}`,
    enableDesc: (name) => `Enable MCP service "${name}"?`,
    disableDesc: 'After disabling, its tools are no longer available to chats and tasks; the configured URL is kept.',
    enableConfirm: 'Enable',
    disableConfirm: 'Disable',
    toggledToast: (name, enabled) => `${name} ${enabled ? 'enabled' : 'disabled'}`,
    savedToast: (name, isEdit) =>
      isEdit ? `MCP service "${name}" updated` : `MCP service "${name}" added; probing handshake…`,
    toolsTitle: (name, count) => `${name} · Tools (${count})`,
    refreshTools: 'Refresh tools',
    refreshingTools: 'Refreshing…',
    close: 'Close',
    emptyTools: 'No tools yet. Run "Refresh tools" to complete the MCP handshake and fetch them.',
  },
};

function nowLabel(language: Language): string {
  return new Date().toLocaleTimeString(language === 'en' ? 'en-US' : 'zh-CN', { hour12: false });
}

export function McpServersPane() {
  const { can } = useComposition();
  const { language } = useTheme();
  const oauthCopy = OAUTH_COPY[language];
  const paneCopy = PANE_COPY[language];
  /** 操作级能力位（composition.uiCapabilities，docs/PERMISSION-ACTIONS.md §2）：公共项按动作点显隐，私有项自助；
   *  写操作仍由后端校验。 */
  const caps = mcpActionCaps(can);

  const [keyword, setKeyword] = useState('');
  const [transportFilter, setTransportFilter] = useState<ExternalTransportFilter>('');
  const [statusFilter, setStatusFilter] = useState<ExternalStatusFilter>('');
  const debouncedKeyword = useDebouncedValue(keyword.trim());

  const query = useMemo<ExternalMcpQuery>(
    () => ({ keyword: debouncedKeyword, transport: transportFilter, status: statusFilter }),
    [debouncedKeyword, transportFilter, statusFilter],
  );
  const external = useExternalMcpServers(query);

  const { items: toasts, push: pushToast, dismiss: dismissToast } = useToasts();
  const notify = useCallback(
    (tone: McpNoticeTone, text: string) => {
      pushToast(text, tone);
    },
    [pushToast],
  );

  const [addOpen, setAddOpen] = useState(false);
  const [editingServer, setEditingServer] = useState<ExternalMcpServer | null>(null);
  const [inspectingServer, setInspectingServer] = useState<ExternalMcpServer | null>(null);
  const [authServer, setAuthServer] = useState<ExternalMcpServer | null>(null);
  const [confirm, setConfirm] = useState<McpConfirmSpec | null>(null);
  const [rowBusy, setRowBusy] = useState<{ id: string; kind: 'test' | 'toggle' | 'delete' } | null>(null);
  const [testResults, setTestResults] = useState<Record<string, McpTestRecord>>({});
  const en = language === 'en';

  const filters: ExternalMcpFilters = {
    keyword,
    transport: transportFilter,
    status: statusFilter,
  };
  const hasFilters = Boolean(keyword.trim() || transportFilter || statusFilter);
  const resetFilters = () => {
    setKeyword('');
    setTransportFilter('');
    setStatusFilter('');
  };

  const testExternal = async (server: ExternalMcpServer) => {
    setRowBusy({ id: server.id, kind: 'test' });
    try {
      const result = await mcpServersApi.testExternal(server.id);
      setTestResults((prev) => ({
        ...prev,
        [server.id]: {
          ok: result.ok,
          latencyMs: result.latencyMs,
          status: result.status,
          at: nowLabel(language),
        },
      }));
      // 401/403 且服务端声明了 OAuth 时，契约保证 oauth.authorized=false：引导去行内「授权」。
      let needsOauth = false;
      if (!result.ok) {
        try {
          const oauth = await mcpServersApi.getOauthStatus(server.id);
          needsOauth =
            !oauth.authorized &&
            Boolean(
              oauth.authorizationServer ||
                oauth.lastError ||
                /401|403|oauth|authoriz/i.test(result.message ?? ''),
            );
        } catch {
          needsOauth = /401|403|oauth|authoriz/i.test(result.message ?? '');
        }
      }
      notify(
        result.ok ? 'success' : 'danger',
        result.ok
          ? paneCopy.testOk(
              server.name,
              result.latencyMs !== null ? `${result.latencyMs}ms` : paneCopy.testNoLatency,
              result.toolsCount,
            )
          : needsOauth
            ? oauthCopy.testNeedsAuth(server.name)
            : paneCopy.testFail(server.name, result.message ?? ''),
      );
      await external.reload();
      if (inspectingServer?.id === server.id) {
        setInspectingServer((prev) =>
          prev
            ? {
                ...prev,
                tools: result.tools,
                toolsCount: result.toolsCount,
                status: result.status,
              }
            : prev,
        );
      }
    } catch (err) {
      setTestResults((prev) => ({
        ...prev,
        [server.id]: { ok: false, latencyMs: null, status: paneCopy.testFailLabel, at: nowLabel(language) },
      }));
      notify('danger', describeMcpError(err));
    } finally {
      setRowBusy(null);
    }
  };

  const deleteExternal = (server: ExternalMcpServer) => {
    setConfirm({
      title: paneCopy.deleteTitle(server.name),
      description: paneCopy.deleteDesc,
      confirmLabel: paneCopy.deleteConfirm,
      danger: true,
      run: async () => {
        setRowBusy({ id: server.id, kind: 'delete' });
        try {
          await mcpServersApi.deleteExternal(server.id);
          if (inspectingServer?.id === server.id) setInspectingServer(null);
          await external.reload();
          notify('success', paneCopy.deletedToast(server.name));
        } catch (err) {
          throw new Error(describeMcpError(err));
        } finally {
          setRowBusy(null);
        }
      },
    });
  };

  const toggleExternal = (server: ExternalMcpServer) => {
    const nextEnabled = !server.enabled;
    setConfirm({
      title: nextEnabled ? paneCopy.enableTitle(server.name) : paneCopy.disableTitle(server.name),
      description: nextEnabled ? paneCopy.enableDesc(server.name) : paneCopy.disableDesc,
      confirmLabel: nextEnabled ? paneCopy.enableConfirm : paneCopy.disableConfirm,
      danger: !nextEnabled,
      run: async () => {
        setRowBusy({ id: server.id, kind: 'toggle' });
        try {
          await mcpServersApi.toggleExternal(server.id, nextEnabled);
          await external.reload();
          notify('success', paneCopy.toggledToast(server.name, nextEnabled));
        } catch (err) {
          throw new Error(describeMcpError(err));
        } finally {
          setRowBusy(null);
        }
      },
    });
  };

  return (
    <div className="page page--fixed mcp-page" data-page="settings-mcp">
      <header className="page-head">
        <h1 className="page-title">MCP</h1>
        <div className="page-actions">
          {/* 私有 MCP 任何登录用户可自建（弹窗按 ai.mcp.create 决定能否选「公共」），入口不设点 */}
          <Button
            htmlType="button"
            onClick={() => {
              setEditingServer(null);
              setAddOpen(true);
            }}
           type="primary">
            <Plus size={15} />
            {en ? 'Add Server' : '添加服务'}
          </Button>
        </div>
      </header>

      <div className="mcp-body">
        <ExternalMcpPanel
          state={external}
          filters={filters}
          hasFilters={hasFilters}
          busy={rowBusy}
          testResults={testResults}
          caps={caps}
          onAdd={() => {
            setEditingServer(null);
            setAddOpen(true);
          }}
          onEdit={(server) => {
            setEditingServer(server);
            setAddOpen(true);
          }}
          onDelete={deleteExternal}
          onInspectTools={(server) => setInspectingServer(server)}
          onFilterChange={(patch) => {
            if (patch.keyword !== undefined) setKeyword(patch.keyword);
            if (patch.transport !== undefined) setTransportFilter(patch.transport);
            if (patch.status !== undefined) setStatusFilter(patch.status);
          }}
          onResetFilters={resetFilters}
          onTest={(server) => void testExternal(server)}
          onToggle={toggleExternal}
          onAuthorize={(server) => setAuthServer(server)}
        />
      </div>

      <Slot id="settings.section" contextData={{ scope: 'mcp' }} />

      <AddMcpServerDialog
        open={addOpen}
        server={editingServer}
        canCreate={caps.canCreate}
        onClose={() => {
          setAddOpen(false);
          setEditingServer(null);
        }}
        onSaved={(saved, isEdit) => {
          setAddOpen(false);
          setEditingServer(null);
          notify('success', paneCopy.savedToast(saved.name, isEdit));
          void external.reload().then(() => {
            // 新建后的自动握手是连接测试：公共项需 ai.mcp.test，没有就不发（否则只会吃到 403）。
            if (!isEdit && canTestExternalServer(saved, caps)) void testExternal(saved);
          });
        }}
      />

      {inspectingServer ? (
        <McpDialog
          open
          size="lg"
          title={paneCopy.toolsTitle(inspectingServer.name, inspectingServer.tools.length)}
          onClose={() => setInspectingServer(null)}
          footer={
            <>
              <Button
                htmlType="button"
                onClick={() => void testExternal(inspectingServer)}
                disabled={rowBusy?.id === inspectingServer.id && rowBusy.kind === 'test'}
              >
                <RefreshCcw size={15} /> {rowBusy?.id === inspectingServer.id && rowBusy.kind === 'test' ? paneCopy.refreshingTools : paneCopy.refreshTools}
              </Button>
              <Button htmlType="button" className="btn btn-primary" onClick={() => setInspectingServer(null)} type="primary">
                {paneCopy.close}
              </Button>
            </>
          }
        >
          {inspectingServer.tools.length === 0 ? (
            <p className="mcp-confirm-text">{paneCopy.emptyTools}</p>
          ) : (
            <div className="mcp-tool-list">
              {inspectingServer.tools.map((tool) => {
                const props =
                  tool.inputSchema && typeof tool.inputSchema.properties === 'object' && tool.inputSchema.properties
                    ? Object.keys(tool.inputSchema.properties as Record<string, unknown>)
                    : [];
                return (
                  <div className="mcp-tool-item" key={tool.name}>
                    <div className="mcp-tool-item-head">{tool.name}</div>
                    {tool.description ? <div className="mcp-tool-item-desc">{tool.description}</div> : null}
                    {props.length > 0 ? (
                      <div className="mcp-tool-params">
                        {props.map((param) => (
                          <Tag color="default" className="tag tag--outline mcp-mono" key={param}>
                            {param}
                          </Tag>
                        ))}
                      </div>
                    ) : null}
                  </div>
                );
              })}
            </div>
          )}
        </McpDialog>
      ) : null}

      {authServer ? (
        <OAuthDialog
          open
          server={authServer}
          onClose={() => setAuthServer(null)}
          onOauthChanged={external.reload}
          onNotify={notify}
        />
      ) : null}

      {confirm ? <McpConfirmDialog spec={confirm} onClose={() => setConfirm(null)} /> : null}

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
