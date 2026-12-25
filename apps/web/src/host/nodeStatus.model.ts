/**
 * 侧栏「节点」入口的在线状态纯模型（零依赖，node:test 直接可测）。
 *
 * 输入按最小结构取节点列表（与 ExecutionNode 结构兼容），输出面板条目与在线计数摘要：
 * - 展示名与对话节点选择器同口径：名称优先，无名称回落 nodeId（WHTEST-1052）；
 * - online = 是否有在线节点，决定入口亮绿点 + 弹浮层，还是保持原有跳转行为。
 */
export interface NodeStatusItem {
  nodeId: string;
  /** 展示名：名称优先（WHTEST-1052 同口径），无名称回落 nodeId。 */
  label: string;
  status: 'online' | 'offline';
}

export interface NodeStatusSummary {
  /** 全部可见节点（在线 + 离线），按服务端返回顺序展示。 */
  items: NodeStatusItem[];
  onlineCount: number;
  totalCount: number;
  online: boolean;
}

/** 输入的最小结构：ExecutionNode 满足该形状。 */
export type NodeStatusInput = {
  nodeId: string;
  name: string;
  status: string;
};

export function summarizeNodeStatus(nodes: readonly NodeStatusInput[]): NodeStatusSummary {
  const items: NodeStatusItem[] = nodes.map((node) => ({
    nodeId: node.nodeId,
    label: node.name || node.nodeId,
    status: node.status === 'online' ? 'online' : 'offline',
  }));
  const onlineCount = items.filter((item) => item.status === 'online').length;
  return {
    items,
    onlineCount,
    totalCount: items.length,
    online: onlineCount > 0,
  };
}
