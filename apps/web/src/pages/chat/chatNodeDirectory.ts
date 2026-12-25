/**
 * 对话执行节点目录（WHTEST-1052，零 React 页面依赖的取数 hook）。
 *
 * 选择器既要列在线节点，也要在已选节点离线时显示其「名称」而非裸 id。
 * 因此这里拉取当前用户可见的全部 chat_scope 节点（含离线），派生：
 * - onlineNodes：在线子集（供选择器列表与发送校验）；
 * - nameById：nodeId → 名称 映射（离线 / 已删除回落 id 时用）。
 * 复用 nodesApi.list 与项目 / 节点变更订阅，不改动 pages/nodes 域。
 */
import { useEffect, useMemo, useState } from 'react';
import { nodesApi, subscribeNodesChanged } from '../nodes/Nodes.api';
import { subscribeProjectChanged } from '../projects/ProjectsPage.api';
import type { ExecutionNode } from '../nodes/Nodes.types';

export interface ChatNodeDirectory {
  nodes: ExecutionNode[];
  onlineNodes: ExecutionNode[];
  nameById: ReadonlyMap<string, string>;
}

export function useChatNodeDirectory(enabled: boolean): ChatNodeDirectory {
  const [nodes, setNodes] = useState<ExecutionNode[]>([]);

  useEffect(() => {
    if (!enabled) {
      setNodes([]);
      return undefined;
    }
    let alive = true;
    const load = () => {
      nodesApi
        .list({ chatScope: true })
        .then((res) => {
          if (alive) setNodes(res.items ?? []);
        })
        .catch(() => {
          /* 节点目录不可用时保留旧快照，对话仍可用 */
        });
    };
    load();
    const unsubProject = subscribeProjectChanged(load);
    const unsubNodes = subscribeNodesChanged(load);
    return () => {
      alive = false;
      unsubProject();
      unsubNodes();
    };
  }, [enabled]);

  return useMemo(() => {
    const onlineNodes = nodes.filter((node) => node.status === 'online');
    const nameById = new Map<string, string>();
    for (const node of nodes) {
      if (node.name) nameById.set(node.nodeId, node.name);
    }
    return { nodes, onlineNodes, nameById };
  }, [nodes]);
}
