/**
 * MCP 服务器（账号设置弹窗 →「MCP 服务器」分区，原设置页 settings-mcp-server，契约 settings.mcp-server@1）。
 *
 * 分区是混合体：端点、个人访问令牌（按用户隔离，轮换只换自己的）与已授权客户端登录即可；
 * 服务启停与「对外暴露的工具」是全局配置——工具页签按 ai.mcp.view 显隐，启停 / 工具开关
 * 按 ai.mcp.edit 放行（服务端强校验）。写操作先二次确认，权限由后端裁决。
 * 「刷新」经 actionsHost 渲染到账号设置弹窗底部。
 */
import { useCallback, useState } from 'react';
import { createPortal } from 'react-dom';
import { Slot, ToastHost, useComposition, useTheme, useToasts } from '../../../../host';
import { copyText } from '../../../../lib/clipboard';
import { describeMcpError, mcpServersApi } from './McpServers.api';
import { usePlatformMcp, usePlatformMcpGrants } from './McpServers.hooks';
import type {
  PlatformMcpGrant,
  PlatformMcpGrantScope,
  PlatformMcpTool,
} from './McpServers.types';
import { PlatformMcpPanel } from './McpServers.PlatformPanel';
import { PlatformMcpGrantsPanel } from './McpServers.GrantsPanel';
import { McpGrantToolsDialog } from './McpServers.GrantToolsDialog';
import { McpConfirmDialog, type McpConfirmSpec, type McpNoticeTone } from './McpServers.states';
import './McpServersPane.css';
import { Button, Segmented } from 'antd';
import { RefreshCcw } from 'lucide-react';

type McpTab = 'server' | 'tools' | 'grants';

const MCP_TABS: Array<{ value: McpTab; zh: string; en: string }> = [
  { value: 'server', zh: '服务器与客户端接入', en: 'Server & Client' },
  { value: 'tools', zh: '对外暴露的工具', en: 'Exposed Tools' },
  { value: 'grants', zh: '已授权客户端', en: 'Authorized Clients' },
];


export interface McpServerPaneProps {
  /** 账号设置弹窗底部的动作位：「刷新」经 portal 渲染到这里。 */
  actionsHost?: HTMLElement | null;
}

export function McpServerPane({ actionsHost }: McpServerPaneProps) {
  const { can } = useComposition();
  const { language } = useTheme();
  const en = language === 'en';
  /** 操作级能力位（composition.uiCapabilities，docs/PERMISSION-ACTIONS.md §2）：全局配置的门控——
   *  「对外暴露的工具」页签 = ai.mcp.view，服务启停 / 工具开关 = ai.mcp.edit，「测试调用」= ai.mcp.test；
   *  端点与个人令牌（查看 / 轮换）登录即可，写操作仍由后端校验。 */
  const canView = can('ai.mcp.view');
  const canEdit = can('ai.mcp.edit');
  const canTest = can('ai.mcp.test');

  const [grantScope, setGrantScope] = useState<PlatformMcpGrantScope>('mine');
  const [activeTab, setActiveTab] = useState<McpTab>('server');
  const platform = usePlatformMcp(true);
  const grants = usePlatformMcpGrants(grantScope);
  const { items: toasts, push: pushToast, dismiss: dismissToast } = useToasts();
  const notify = useCallback(
    (tone: McpNoticeTone, text: string) => {
      pushToast(text, tone);
    },
    [pushToast],
  );

  const [confirm, setConfirm] = useState<McpConfirmSpec | null>(null);
  const [rawToken, setRawToken] = useState<string | null>(null);
  const [regenerating, setRegenerating] = useState(false);
  const [togglingPlatform, setTogglingPlatform] = useState(false);
  const [testingPlatform, setTestingPlatform] = useState(false);
  const [busyTool, setBusyTool] = useState<string | null>(null);
  const [busyGrantId, setBusyGrantId] = useState<string | null>(null);
  const [toolGrant, setToolGrant] = useState<PlatformMcpGrant | null>(null);

  const copy = useCallback(
    async (text: string, label: string) => {
      const ok = await copyText(text);
      notify(
        ok ? 'success' : 'danger',
        ok
          ? en
            ? `Copied ${label}`
            : `已复制${label}`
          : en
            ? `Failed to copy ${label}; please copy manually`
            : `复制${label}失败，请手动选择`,
      );
    },
    [en, notify],
  );

  const togglePlatformServer = () => {
    const enabledNow = platform.data?.enabled ?? true;
    const nextEnabled = !enabledNow;
    setConfirm({
      title: en
        ? nextEnabled
          ? 'Enable MCP Server'
          : 'Disable MCP Server'
        : nextEnabled
          ? '启用 MCP 服务器'
          : '停用 MCP 服务器',
      description: en
        ? nextEnabled
          ? 'Enable MCP Server (/mcp)?'
          : 'External MCP clients will immediately receive HTTP 503 when calling /mcp.'
        : nextEnabled
          ? '确认启用 MCP 服务器（/mcp）？'
          : '停用后，/mcp 端点将立即拒绝外部客户端连接（返回 503），访问令牌配置会保留。',
      confirmLabel: en ? (nextEnabled ? 'Enable' : 'Disable') : nextEnabled ? '启用' : '停用',
      danger: !nextEnabled,
      run: async () => {
        setTogglingPlatform(true);
        try {
          const next = await mcpServersApi.togglePlatform(nextEnabled);
          platform.apply(next);
          notify(
            'success',
            en
              ? `MCP Server ${nextEnabled ? 'enabled' : 'disabled'}`
              : `MCP 服务器已${nextEnabled ? '启用' : '停用'}`,
          );
        } catch (err) {
          throw new Error(describeMcpError(err));
        } finally {
          setTogglingPlatform(false);
        }
      },
    });
  };

  const regenerateToken = () => {
    setConfirm({
      title: en ? 'Rotate Access Token' : '重新生成访问令牌',
      description: en
        ? 'The old token stops working immediately; connected MCP clients must update their Authorization header.'
        : '旧令牌立即失效，已在使用它的 MCP 客户端需要更新配置后才能继续调用。',
      confirmLabel: en ? 'Rotate' : '重新生成',
      danger: true,
      run: async () => {
        setRegenerating(true);
        try {
          const result = await mcpServersApi.regeneratePlatformToken();
          setRawToken(result.rawToken);
          await platform.reload();
          notify(
            'success',
            en ? 'Token rotated. Copy it before leaving this page.' : '访问令牌已轮换，请立即复制新令牌',
          );
        } catch (err) {
          throw new Error(describeMcpError(err));
        } finally {
          setRegenerating(false);
        }
      },
    });
  };

  const testPlatform = async () => {
    setTestingPlatform(true);
    try {
      const result = await mcpServersApi.testPlatform();
      notify(
        result.ok ? 'success' : 'danger',
        result.ok
          ? en
            ? `Endpoint ready · ${result.exposedTools.length} exposed tool(s)${result.latencyMs !== null ? ` · ${result.latencyMs}ms` : ''}`
            : `端点可用 · 已暴露 ${result.exposedTools.length} 个工具${result.latencyMs !== null ? ` · ${result.latencyMs}ms` : ''}`
          : en
            ? 'MCP Server is currently disabled'
            : '端点不可用，MCP 服务器已停用或状态异常',
      );
    } catch (err) {
      notify('danger', describeMcpError(err));
    } finally {
      setTestingPlatform(false);
    }
  };

  const toggleTool = (tool: PlatformMcpTool) => {
    const nextExposed = !tool.exposed;
    setConfirm({
      title: en
        ? `${nextExposed ? 'Expose' : 'Disable'} ${tool.name}`
        : `${nextExposed ? '暴露' : '关闭'} ${tool.name}`,
      description: en
        ? nextExposed
          ? `Expose "${tool.name}" to external MCP clients?`
          : 'This tool will be hidden from tools/list and rejected on tools/call.'
        : nextExposed
          ? `确认向外部 MCP 客户端暴露「${tool.name}」？`
          : '关闭后该工具不再出现在 tools/list，正在调用它的客户端会失败。',
      confirmLabel: en ? (nextExposed ? 'Expose' : 'Disable') : nextExposed ? '暴露' : '关闭',
      danger: !nextExposed,
      run: async () => {
        setBusyTool(tool.name);
        try {
          const next = await mcpServersApi.togglePlatformTool(tool.name, nextExposed);
          platform.apply(next);
          notify(
            'success',
            en
              ? `${tool.name} ${nextExposed ? 'exposed' : 'disabled'}`
              : `${tool.name} 已${nextExposed ? '暴露' : '关闭'}`,
          );
        } catch (err) {
          throw new Error(describeMcpError(err));
        } finally {
          setBusyTool(null);
        }
      },
    });
  };

  const toggleToolGroup = (groupKey: string, tools: PlatformMcpTool[], nextExposed: boolean) => {
    const count = tools.length;
    setConfirm({
      title: en
        ? `${nextExposed ? 'Expose' : 'Disable'} all tools in this module`
        : `${nextExposed ? '全部开启' : '全部关闭'}该模块工具`,
      description: en
        ? nextExposed
          ? `Expose all ${count} tools in this module to external MCP clients?`
          : `All ${count} tools in this module will be hidden from tools/list and rejected on tools/call.`
        : nextExposed
          ? `确认向外部 MCP 客户端暴露该模块全部 ${count} 个工具？`
          : `关闭后该模块 ${count} 个工具都不再出现在 tools/list，正在调用它们的客户端会失败。`,
      confirmLabel: en ? (nextExposed ? 'Expose all' : 'Disable all') : nextExposed ? '全部开启' : '全部关闭',
      danger: !nextExposed,
      run: async () => {
        setBusyTool(`__group__:${groupKey}`);
        try {
          const next = await mcpServersApi.togglePlatformTools(
            tools.map((tool) => tool.name),
            nextExposed,
          );
          platform.apply(next);
          notify(
            'success',
            en
              ? `${count} tools in this module ${nextExposed ? 'exposed' : 'disabled'}`
              : `该模块 ${count} 个工具已${nextExposed ? '全部开启' : '全部关闭'}`,
          );
        } catch (err) {
          throw new Error(describeMcpError(err));
        } finally {
          setBusyTool(null);
        }
      },
    });
  };

  const revokeGrant = (grant: PlatformMcpGrant) => {
    setConfirm({
      title: en ? `Revoke ${grant.clientName}` : `撤销「${grant.clientName}」的授权`,
      description: en
        ? 'The client’s access and refresh tokens will stop working immediately and it must re-authorize in the browser.'
        : '撤销后该客户端的访问令牌与刷新令牌将立即失效，后续需要重新在浏览器中完成授权。',
      confirmLabel: en ? 'Revoke' : '撤销授权',
      danger: true,
      run: async () => {
        setBusyGrantId(grant.id);
        try {
          await mcpServersApi.revokePlatformGrant(grant.id);
          await grants.reload();
          notify(
            'success',
            en
              ? `Revoked authorization for ${grant.clientName}`
              : `已撤销「${grant.clientName}」的授权`,
          );
        } catch (err) {
          throw new Error(describeMcpError(err));
        } finally {
          setBusyGrantId(null);
        }
      },
    });
  };

  const deleteGrant = (grant: PlatformMcpGrant) => {
    setConfirm({
      title: en ? `Delete authorization for ${grant.clientName}` : `删除「${grant.clientName}」的授权记录`,
      description: en
        ? 'This removes the authorization record from the list. Revoked/expired tokens are already invalid.'
        : '删除后该授权记录将从列表移除，原令牌已撤销或过期，不会影响其他授权。',
      confirmLabel: en ? 'Delete' : '删除',
      danger: true,
      run: async () => {
        setBusyGrantId(grant.id);
        try {
          await mcpServersApi.deletePlatformGrant(grant.id);
          await grants.reload();
          notify(
            'success',
            en
              ? `Deleted authorization for ${grant.clientName}`
              : `已删除「${grant.clientName}」的授权记录`,
          );
        } catch (err) {
          throw new Error(describeMcpError(err));
        } finally {
          setBusyGrantId(null);
        }
      },
    });
  };

  const refreshAll = () => {
    void Promise.all([platform.reload(), grants.reload()]);
  };

  const refreshing = platform.loading || grants.loading;

  return (
    <div className="mcp-page" data-page="settings-mcp-server">
      {/* 「刷新」经 portal 渲染到账号设置弹窗底部的动作位。 */}
      {actionsHost
        ? createPortal(
            <Button
              htmlType="button"
              onClick={refreshAll}
              disabled={refreshing}
            >
              <RefreshCcw size={15} />
              {refreshing ? (en ? 'Refreshing…' : '刷新中…') : en ? 'Refresh' : '刷新'}
            </Button>,
            actionsHost,
          )
        : null}

      <div className="mcp-tabs">
        <Segmented<McpTab>
          aria-label={en ? 'MCP Server sections' : 'MCP 服务器分区'}
          value={activeTab}
          options={MCP_TABS.filter((tab) => tab.value !== 'tools' || canView).map((tab) => ({
            value: tab.value,
            label: en ? tab.en : tab.zh,
          }))}
          onChange={setActiveTab}
        />
      </div>

      <div className="mcp-body">
        {activeTab === 'grants' ? (
          <PlatformMcpGrantsPanel
            state={grants}
            scope={grantScope}
            busyGrantId={busyGrantId}
            onChangeScope={setGrantScope}
            onRevoke={revokeGrant}
            onDelete={deleteGrant}
            onManageTools={setToolGrant}
          />
        ) : (
          <PlatformMcpPanel
            state={platform}
            view={activeTab}
          canEdit={canEdit}
          canTest={canTest}
          rawToken={rawToken}
          busyTool={busyTool}
          togglingPlatform={togglingPlatform}
          testing={testingPlatform}
          regenerating={regenerating}
          onCopy={(text, label) => void copy(text, label)}
          onTest={() => void testPlatform()}
          onTogglePlatform={togglePlatformServer}
          onRegenerate={regenerateToken}
          onToggleTool={toggleTool}
            onToggleGroup={toggleToolGroup}
            onDismissToken={() => setRawToken(null)}
          />
        )}
      </div>

      <Slot id="settings.section" contextData={{ scope: 'mcp-server' }} />

      {toolGrant ? (
        <McpGrantToolsDialog
          grant={toolGrant}
          availableTools={platform.data?.tools ?? []}
          onClose={() => setToolGrant(null)}
          onSaved={async (nextGrant) => {
            await grants.reload();
            setToolGrant(nextGrant);
            notify(
              'success',
              en
                ? `Updated tool access for ${nextGrant.clientName}`
                : `已更新「${nextGrant.clientName}」的工具权限`,
            );
          }}
        />
      ) : null}

      {confirm ? <McpConfirmDialog spec={confirm} onClose={() => setConfirm(null)} /> : null}

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
