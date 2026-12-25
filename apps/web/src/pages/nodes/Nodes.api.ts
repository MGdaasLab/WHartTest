import { useCallback, useEffect, useState } from 'react';
import type { Language } from '../../host/ThemeProvider';
import { ApiError, apiRequest } from '../../lib/api';
import { subscribeProjectChanged } from '../projects/ProjectsPage.api';
import { nodesCopy } from './Nodes.copy';
import type {
  ExecutionNode,
  ItemScope,
  ItemScopeFilter,
  MintNodeTokenRequest,
  MintNodeTokenResponse,
  NodeEnvInitResult,
  NodeEnvPackage,
  NodeEnvReport,
  NodesListResponse,
} from './Nodes.types';

export const NODES_CHANGED_EVENT = 'wh:nodeschange';

export function notifyNodesChanged(): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(NODES_CHANGED_EVENT));
}

export function subscribeNodesChanged(handler: () => void): () => void {
  if (typeof window === 'undefined') return () => {};
  window.addEventListener(NODES_CHANGED_EVENT, handler);
  return () => window.removeEventListener(NODES_CHANGED_EVENT, handler);
}

export function describeNodeError(err: unknown, language: Language): string {
  const copy = nodesCopy(language).errors;
  if (err instanceof ApiError) {
    if (err.code && copy.codes[err.code]) return copy.codes[err.code];
    if (err.message) return err.message;
  }
  if (err instanceof TypeError) return copy.network;
  return err instanceof Error && err.message ? err.message : copy.fallback;
}

/** 行内可见范围开关的失败文案：public_item_forbidden 说「仅管理员可修改可见范围」（不带「请改为私有」），其余沿用 describeNodeError。 */
export function describeNodeScopeError(err: unknown, language: Language): string {
  if (err instanceof ApiError && err.code === 'public_item_forbidden') return nodesCopy(language).errors.scopeForbidden;
  return describeNodeError(err, language);
}

export interface ListNodesOptions {
  onlineOnly?: boolean;
  projectScope?: boolean;
  chatScope?: boolean;
  /** 可见范围筛选；缺省 / all 由服务端回当前用户可见集合（公共 + 本人私有）。 */
  scope?: ItemScopeFilter;
}

export const nodesApi = {
  list(options: ListNodesOptions = {}): Promise<NodesListResponse> {
    const params = new URLSearchParams();
    if (options.onlineOnly) params.set('online_only', 'true');
    if (options.projectScope) params.set('project_scope', 'true');
    if (options.chatScope) params.set('chat_scope', 'true');
    if (options.scope && options.scope !== 'all') params.set('scope', options.scope);
    const qs = params.toString();
    return apiRequest<NodesListResponse>(`/api/v1/nodes${qs ? `?${qs}` : ''}`);
  },
  mintToken(body: MintNodeTokenRequest): Promise<MintNodeTokenResponse> {
    return apiRequest<MintNodeTokenResponse>('/api/v1/nodes/tokens', {
      method: 'POST',
      json: body,
    });
  },
  /** 切换节点可见范围（公共 ⇄ 私有），返回更新后的节点记录；公共项 / 非管理者改公共项由服务端裁决（403 public_item_forbidden）。 */
  setNodeScope(nodeId: string, scope: ItemScope): Promise<ExecutionNode> {
    return apiRequest<ExecutionNode>(`/api/v1/nodes/${encodeURIComponent(nodeId)}/scope`, {
      method: 'POST',
      json: { scope },
    });
  },
  /** 触发节点重探环境（节点本地只读遥测），返回归一后的最新快照；可见性 404 / 离线 503 由服务端裁决。 */
  async probeEnvironment(nodeId: string): Promise<NodeEnvReport> {
    const res = await apiRequest<{ envReport: NodeEnvReport | null }>(
      `/api/v1/nodes/${encodeURIComponent(nodeId)}/env/probe`,
      { method: 'POST' },
    );
    const report = res?.envReport;
    if (!report) {
      throw new ApiError('environment report missing', 200, res, 'node_env_report_invalid');
    }
    return report;
  },
  /** 包库列表（随节点读面）。 */
  async listPackages(): Promise<NodeEnvPackage[]> {
    const res = await apiRequest<{ items: NodeEnvPackage[] }>('/api/v1/nodes/env-packages');
    return res?.items ?? [];
  },
  /** 上传安装包（node.package.manage；multipart：file + component/os/arch/version/note）。 */
  uploadPackage(
    file: File,
    fields: { component: string; os: string; arch: string; version: string; note?: string },
  ): Promise<NodeEnvPackage> {
    const form = new FormData();
    form.set('file', file);
    form.set('component', fields.component);
    form.set('os', fields.os);
    form.set('arch', fields.arch);
    form.set('version', fields.version);
    if (fields.note) form.set('note', fields.note);
    return apiRequest<NodeEnvPackage>('/api/v1/nodes/env-packages', {
      method: 'POST',
      body: form,
    });
  },
  /** 删除安装包（node.package.manage）：登记与包文件一起消失。 */
  async deletePackage(id: string): Promise<void> {
    await apiRequest(`/api/v1/nodes/env-packages/${encodeURIComponent(id)}`, { method: 'DELETE' });
  },
  /** 发起环境初始化：POST 秒回异步批次号（逐包 env.init 在服务端后台跑，WHTEST-1674）。 */
  async initEnvironment(
    nodeId: string,
    artifactIds: string[],
  ): Promise<{ batchId: string; status: string; planned: number }> {
    return apiRequest(`/api/v1/nodes/${encodeURIComponent(nodeId)}/env/init`, {
      method: 'POST',
      json: { artifactIds },
    });
  },
  /** 轮询初始化批次：running 期间 results 为 null，done 后带逐包结果与最新快照。 */
  async getEnvInitStatus(
    nodeId: string,
    batchId: string,
  ): Promise<{ batchId: string; status: string; results: NodeEnvInitResult[] | null; envReport: NodeEnvReport | null }> {
    return apiRequest(
      `/api/v1/nodes/${encodeURIComponent(nodeId)}/env/init/${encodeURIComponent(batchId)}`,
    );
  },
  async revoke(nodeId: string): Promise<void> {
    await apiRequest(`/api/v1/nodes/${encodeURIComponent(nodeId)}`, { method: 'DELETE' });
    notifyNodesChanged();
  },
};

export function useOnlineNodes(enabled: boolean): {
  nodes: ExecutionNode[];
  refresh: () => void;
} {
  const [nodes, setNodes] = useState<ExecutionNode[]>([]);
  const [tick, setTick] = useState(0);

  const refresh = useCallback(() => setTick((v) => v + 1), []);

  useEffect(() => {
    if (!enabled) {
      setNodes([]);
      return undefined;
    }
    let alive = true;
    const load = () => {
      nodesApi
        .list({ onlineOnly: true, chatScope: true })
        .then((res) => {
          if (alive) setNodes(res.items ?? []);
        })
        .catch(() => {
          /* Keep previous snapshot; chat remains usable without online nodes */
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
  }, [enabled, tick]);

  return { nodes, refresh };
}
