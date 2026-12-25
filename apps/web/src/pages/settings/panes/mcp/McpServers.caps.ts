import type { ExternalMcpServer, ItemScope } from './McpServers.types';

/**
 * MCP 的按钮级能力位（docs/PERMISSION-ACTIONS.md §2「智能中心 · ai.mcp」，冻结清单，不得另起名字）。
 *
 * 前端只装配、不判权（CONTRACTS-v1 C1）：这里只把服务端下发的 uiCapabilities 读成布尔位来决定按钮显隐，
 * 写操作与连接测试的最终判定仍在服务端。旧模块级点 `ai.mcp.manage` 由服务端在角色加载 / 保存时换算成
 * 这些操作级点并发布，前端不再读别名。
 *
 * 私有项是登录用户的自助能力（AGENTS §3.10，不设点）：严格私有，列表里看得到的私有项必然是本人的，
 * 所以对私有项的修改 / 删除 / 测试 / OAuth 一律放行；公共项才按动作点收口。
 */
export interface McpActionCaps {
  /** ai.mcp.create：新增 MCP。把私有项改为公共等于新建公共项，同样需要它。 */
  canCreate: boolean;
  /** ai.mcp.edit：修改、启停、调整范围；平台 MCP 的开关 / 令牌 / 工具开关。 */
  canEdit: boolean;
  /** ai.mcp.delete：删除 MCP。 */
  canDelete: boolean;
  /** ai.mcp.test：连接测试、OAuth 状态与断开。 */
  canTest: boolean;
}

/** 能力位读取函数的形状（即 useComposition().can）。 */
export type CapabilityReader = (flag: string) => boolean;

export function mcpActionCaps(can: CapabilityReader): McpActionCaps {
  return {
    canCreate: can('ai.mcp.create'),
    canEdit: can('ai.mcp.edit'),
    canDelete: can('ai.mcp.delete'),
    canTest: can('ai.mcp.test'),
  };
}

function ownPrivate(item: Pick<ExternalMcpServer, 'scope'>): boolean {
  return item.scope === 'private';
}

/** 修改（名称 / 地址 / 令牌）与启停。 */
export function canEditExternalServer(
  server: Pick<ExternalMcpServer, 'scope'>,
  caps: McpActionCaps,
): boolean {
  return ownPrivate(server) || caps.canEdit;
}

/** 删除。 */
export function canDeleteExternalServer(
  server: Pick<ExternalMcpServer, 'scope'>,
  caps: McpActionCaps,
): boolean {
  return ownPrivate(server) || caps.canDelete;
}

/** 连接测试、刷新工具清单与 OAuth 授权。 */
export function canTestExternalServer(
  server: Pick<ExternalMcpServer, 'scope'>,
  caps: McpActionCaps,
): boolean {
  return ownPrivate(server) || caps.canTest;
}

/**
 * 行内可见范围开关：私有改公共等于新建公共项（ai.mcp.create），公共改私有是调整范围（ai.mcp.edit）。
 * 私有项的所有者也不能自行把项改成公共（公共项需管理点，口径同服务端 public_item_forbidden）。
 */
export function canSwitchExternalScope(
  server: Pick<ExternalMcpServer, 'scope'>,
  caps: McpActionCaps,
): boolean {
  return server.scope === 'private' ? caps.canCreate : caps.canEdit;
}

/**
 * 弹窗里的可见范围单选：编辑态始终保留该项的当前范围（不然无法原样保存），
 * 「公共」只在可新建公共项（ai.mcp.create）时提供；没有时只剩「私有」，提交也只会带 private。
 */
export function externalScopeOptions(canCreate: boolean, current?: ItemScope | null): ItemScope[] {
  const options: ItemScope[] = [];
  if (canCreate || current === 'public') options.push('public');
  options.push('private');
  return options;
}
