export type NodeStatus = 'online' | 'offline';
export type NodeStatusFilter = 'all' | 'online' | 'offline';

/** 节点环境快照的组件名（与服务端封闭词表一致：nodejs / playwright / browser）。 */
export type NodeEnvComponentName = 'nodejs' | 'playwright' | 'browser';
export type NodeEnvComponentStatus = 'ok' | 'missing';

export interface NodeEnvComponent {
  name: string;
  status: NodeEnvComponentStatus;
  version?: string;
  path?: string;
  /** 仅 browser 组件：chrome / edge / chromium / playwright-chromium。 */
  kind?: string;
}

/** 节点环境初始化包（包库登记记录；storage 路径不出服务端）。 */
export interface NodeEnvPackage {
  id: string;
  component: string;
  os: string;
  arch: string;
  version: string;
  filename: string;
  sizeBytes: number;
  sha256: string;
  note: string;
  createdBy: string;
  createdAt: string;
}

/** 一次 env.init 的单组件结果（节点回报，失败带 message）。 */
export interface NodeEnvInitResult {
  component: string;
  ok: boolean;
  version?: string;
  path?: string;
  message?: string;
  artifactId?: string;
}

/** 节点环境探测快照（握手后 node.environment 上报 / env.probe 重探）；该节点从未上报过为 null。 */
export interface NodeEnvReport {
  components: NodeEnvComponent[];
  probedAt: string;
}

/** 节点的可见范围：公共对全员可见；严格私有——只有创建者本人可见（管理员也看不到）。 */
export type ItemScope = 'public' | 'private';
export type ItemScopeFilter = 'all' | ItemScope;

export interface ExecutionNode {
  nodeId: string;
  tenantId: string;
  projectId: string;
  name: string;
  osName: string;
  /** runtime.GOOS（windows/linux/darwin；旧节点为空）：环境初始化包按它精确匹配平台。 */
  goos: string;
  distro: string;
  arch: string;
  shells: string[];
  workdir: string;
  allowedRoots: string[];
  readOnly: boolean;
  capabilities: string[];
  envReport: NodeEnvReport | null;
  status: NodeStatus;
  createdAt: string;
  connectedAt: string;
  lastSeenAt: string;
  scope: ItemScope;
  /** 私有项的创建者；公共项为 null。 */
  ownerUserId: string | null;
}

/** 严格私有：列表里能看到的私有项必然是本人的，所以没有 node.delete 也可吊销自己的节点（自助能力）。 */
export function canModifyNode(node: Pick<ExecutionNode, 'scope'>, canDelete: boolean): boolean {
  return canDelete || node.scope === 'private';
}

export interface NodesListResponse {
  items: ExecutionNode[];
  total: number;
  onlineCount: number;
  backend: string;
}

export interface MintNodeTokenRequest {
  label?: string;
  ttlSeconds?: number;
  /** 连接令牌按 scope 签发：接入的节点归入该可见范围（private 只需 node.exec）。 */
  scope?: ItemScope;
}

export interface MintNodeTokenResponse {
  registrationToken: string;
  tenantId: string;
  projectId: string;
  label: string;
  expiresAt: string;
  ttlSeconds: number;
}
