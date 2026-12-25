/**
 * 侧栏「节点」入口的在线状态取数：复用节点域既有接口与管理页同口径的可见集合
 * （GET /api/v1/nodes，服务端按公共 ∪ 本人私有过滤），并订阅节点 / 项目变更事件刷新；
 * 与对话节点目录（chatNodeDirectory）同一套订阅口径，不新增高频轮询。
 * 取数失败时保留旧快照：入口行为（跳转 / 浮层）不受瞬时错误影响。
 */
import { useEffect, useMemo, useState } from 'react';
import { nodesApi, subscribeNodesChanged } from '../pages/nodes/Nodes.api';
import { subscribeProjectChanged } from '../pages/projects/ProjectsPage.api';
import type { ExecutionNode } from '../pages/nodes/Nodes.types';
import { summarizeNodeStatus } from './nodeStatus.model';
import type { NodeStatusSummary } from './nodeStatus.model';

export function useNodeStatusSummary(enabled: boolean): NodeStatusSummary {
  const [nodes, setNodes] = useState<ExecutionNode[]>([]);

  useEffect(() => {
    if (!enabled) {
      setNodes([]);
      return undefined;
    }
    let alive = true;
    const load = () => {
      nodesApi
        .list()
        .then((res) => {
          if (alive) setNodes(res.items ?? []);
        })
        .catch(() => {
          /* 节点目录不可用时保留旧快照，入口行为不受影响 */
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

  return useMemo(() => summarizeNodeStatus(nodes), [nodes]);
}
