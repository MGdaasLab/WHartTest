/**
 * 项目配置模块的接口调用：密钥 / 代码仓库 / 版本控制（设计稿 §7）。
 *
 * 一律经 lib/api.ts 的 `apiRequest`（同源会话、非 2xx 抛 `ApiError`、写成功后派发 WRITE_SUCCEEDED_EVENT）；
 * 这里只拼路径，响应原样返回（wire 约定见 types.ts）。路径前缀 `/api/v1/projects/{projectId}`。
 * 四个出网读（`POST …/repos/refs`、`POST …/repos/commits`、`POST …/versions/{id}/anchors`、`POST …/environments/database/test`）
 * 用 POST 只为沿用留痕，自身不改状态：以 `readOnly` 调用，不派发 WRITE_SUCCEEDED_EVENT。
 */
import { apiRequest } from '../../../lib/api';
import { VERSION_HOOK_METHOD, versionHookPath } from '../versions/VersionsPage.hookRules';
import type {
  AnchorRow,
  ChangeDocInput,
  ChangeDocLang,
  ChangeDocState,
  Changeset,
  CommitPage,
  DatabaseProbeResult,
  Environment,
  EnvironmentGlobal,
  EnvironmentGlobalInput,
  EnvironmentInput,
  EnvironmentList,
  ListResponse,
  RefsRow,
  Repo,
  RepoCommitsInput,
  RepoInput,
  Secret,
  SecretInput,
  SecretUpdateInput,
  Version,
  VersionHookResult,
  VersionInput,
  VersionSyncResult,
} from './types';

const BASE = '/api/v1/projects';
const enc = encodeURIComponent;

const projectPath = (pid: string) => `${BASE}/${enc(pid)}`;

/** 删除类接口的返回：`deleted` 是 id 字符串。 */
export interface DeletedResult {
  deleted: string;
  name: string;
}

/** 解除关联：`affectedVersions` 是被移除锚点的进行中版本。 */
export interface UnlinkRepoResult extends DeletedResult {
  affectedVersions: { versionId: string; versionName: string }[];
}

/** 接口签名：实现对象按它做类型检查，返回类型写错即编译错误。 */
interface ProjectConfigApi {
  listSecrets(pid: string): Promise<ListResponse<Secret>>;
  /** 两类密文共用四条 `/secrets`：请求体的 `kind` 决定类别（缺省令牌）。 */
  createSecret(pid: string, input: SecretInput): Promise<Secret>;
  updateSecret(pid: string, id: string, input: SecretUpdateInput): Promise<Secret>;
  deleteSecret(pid: string, id: string): Promise<DeletedResult>;
  listRepos(pid: string): Promise<ListResponse<Repo>>;
  createRepo(pid: string, input: RepoInput): Promise<Repo>;
  updateRepo(pid: string, id: string, input: RepoInput): Promise<Repo>;
  deleteRepo(pid: string, id: string): Promise<UnlinkRepoResult>;
  repoRefs(pid: string): Promise<{ items: RefsRow[] }>;
  /** 出网读：某仓库某引用最近的提交（分页）；`refresh: true` 给「重试」用（穿透一次组合冷却）。 */
  repoCommits(pid: string, input: RepoCommitsInput): Promise<CommitPage>;
  listVersions(pid: string): Promise<ListResponse<Version>>;
  createVersion(pid: string, input: VersionInput): Promise<Version>;
  updateVersion(pid: string, id: string, input: VersionInput): Promise<Version>;
  versionAnchors(pid: string, id: string): Promise<{ items: AnchorRow[] }>;
  /** 开启 / 重新生成这个「版本 × 仓库」的 Webhook（开过则地址与令牌都换新）；明文令牌只在这个响应里出现一次。 */
  enableVersionHook(pid: string, versionId: string, repoId: string): Promise<VersionHookResult>;
  /** 关闭这个「版本 × 仓库」的 Webhook；重复关闭按幂等成功。 */
  disableVersionHook(pid: string, versionId: string, repoId: string): Promise<{ enabled: false }>;
  /** 版本级同步：同步该版本绑定的全部仓库的指定分支，推进这个版本的锚点；解析失败不算请求失败（行内 `error`）。 */
  syncVersion(pid: string, id: string): Promise<VersionSyncResult>;
  /** 目标版本相对显式起始版本的变更（`?base=`，对比详情用；同样会写缓存，首次可能现算几十秒）。 */
  versionCompareChangeset(pid: string, id: string, baseId: string, refresh?: boolean): Promise<Changeset>;
  /** 差异说明此刻的状态（对比详情下方那一块，`?base=`）；这一对的变更集还没算过时服务端会先现算。 */
  versionChangeDoc(pid: string, id: string, baseId: string, lang: ChangeDocLang): Promise<ChangeDocState>;
  /** 取差异说明或生成它：已有未过期的文档且 `regenerate` 为 false 时服务端不调模型；生成是一次请求等到结果，可能要 30–90 秒。 */
  generateVersionChangeDoc(pid: string, id: string, input: ChangeDocInput): Promise<ChangeDocState>;
  lockVersion(pid: string, id: string): Promise<Version>;
  unlockVersion(pid: string, id: string): Promise<Version>;
  releaseVersion(pid: string, id: string): Promise<Version>;
  archiveVersion(pid: string, id: string): Promise<Version>;
  deleteVersion(pid: string, id: string): Promise<DeletedResult>;
  listEnvironments(pid: string): Promise<EnvironmentList>;
  /** 「测试连接」：按数据库配置出网真实连接一次。只读出网探测（200 回探测结论），不派发写成功事件。 */
  testEnvironmentDatabase(pid: string, database: NonNullable<EnvironmentInput['database']>): Promise<DatabaseProbeResult>;
  createEnvironment(pid: string, input: EnvironmentInput): Promise<Environment>;
  updateEnvironment(pid: string, id: string, input: EnvironmentInput): Promise<Environment>;
  deleteEnvironment(pid: string, id: string): Promise<DeletedResult & { remainingTotal: number }>;
  setDefaultEnvironment(pid: string, id: string): Promise<Environment>;
  updateEnvironmentGlobal(pid: string, input: EnvironmentGlobalInput): Promise<EnvironmentGlobal>;
}

export const projectConfigApi: ProjectConfigApi = {
  /* ---------- 密钥 /secrets（写请求体整体不进操作日志） ---------- */
  listSecrets(pid) {
    return apiRequest<ListResponse<Secret>>(`${projectPath(pid)}/secrets`);
  },
  createSecret(pid, input) {
    return apiRequest<Secret>(`${projectPath(pid)}/secrets`, { method: 'POST', json: input });
  },
  updateSecret(pid, id, input) {
    return apiRequest<Secret>(`${projectPath(pid)}/secrets/${enc(id)}`, { method: 'PUT', json: input });
  },
  deleteSecret(pid, id) {
    return apiRequest<DeletedResult>(`${projectPath(pid)}/secrets/${enc(id)}`, { method: 'DELETE' });
  },

  /* ---------- 代码仓库 /repos（保存即解析：创建与改地址 / 凭据会出网） ---------- */
  listRepos(pid) {
    return apiRequest<ListResponse<Repo>>(`${projectPath(pid)}/repos`);
  },
  createRepo(pid, input) {
    return apiRequest<Repo>(`${projectPath(pid)}/repos`, { method: 'POST', json: input });
  },
  updateRepo(pid, id, input) {
    return apiRequest<Repo>(`${projectPath(pid)}/repos/${enc(id)}`, { method: 'PUT', json: input });
  },
  /** 解除关联：随时可解除，一并移除进行中版本里的锚点（§2.4）。 */
  deleteRepo(pid, id) {
    return apiRequest<UnlinkRepoResult>(`${projectPath(pid)}/repos/${enc(id)}`, { method: 'DELETE' });
  },
  /** 出网读：对项目全部仓库各解析一次，逐行返回（不可达的仓库 `ok: false`，不拖垮整单）。只读，不派发写成功事件。 */
  repoRefs(pid) {
    return apiRequest<{ items: RefsRow[] }>(`${projectPath(pid)}/repos/refs`, {
      method: 'POST',
      readOnly: true,
    });
  },
  /** 出网读：某仓库某引用最近的提交（分页，新建 / 编辑弹窗的「锚点」下拉取数）。只读，不派发写成功事件。 */
  repoCommits(pid, input) {
    return apiRequest<CommitPage>(`${projectPath(pid)}/repos/commits`, { method: 'POST', json: input, readOnly: true });
  },

  /* ---------- 版本 /versions ---------- */
  listVersions(pid) {
    return apiRequest<ListResponse<Version>>(`${projectPath(pid)}/versions`);
  },
  createVersion(pid, input) {
    return apiRequest<Version>(`${projectPath(pid)}/versions`, { method: 'POST', json: input });
  },
  updateVersion(pid, id, input) {
    return apiRequest<Version>(`${projectPath(pid)}/versions/${enc(id)}`, { method: 'PUT', json: input });
  },
  /** 出网读：锚点实时解析（不落库）。只读，不派发写成功事件。 */
  versionAnchors(pid, id) {
    return apiRequest<{ items: AnchorRow[] }>(`${projectPath(pid)}/versions/${enc(id)}/anchors`, {
      method: 'POST',
      readOnly: true,
    });
  },
  /** 开启 / 重新生成（同一个接口）：地址与令牌都换新、旧的立即失效；明文令牌只在这次响应里出现一次。 */
  enableVersionHook(pid, versionId, repoId) {
    return apiRequest<VersionHookResult>(`${projectPath(pid)}${versionHookPath(versionId, repoId)}`, {
      method: VERSION_HOOK_METHOD.enable,
    });
  },
  /** 关闭；重复关闭按幂等成功。 */
  disableVersionHook(pid, versionId, repoId) {
    return apiRequest<{ enabled: false }>(`${projectPath(pid)}${versionHookPath(versionId, repoId)}`, {
      method: VERSION_HOOK_METHOD.disable,
    });
  },
  /** 版本级同步：同步该版本绑定的全部仓库的指定分支（手动同步，穿透一次组合冷却）。解析失败不算请求失败。 */
  syncVersion(pid, id) {
    return apiRequest<VersionSyncResult>(`${projectPath(pid)}/versions/${enc(id)}/sync`, { method: 'POST' });
  },
  versionCompareChangeset(pid, id, baseId, refresh = false) {
    return apiRequest<Changeset>(
      `${projectPath(pid)}/versions/${enc(id)}/changeset?base=${enc(baseId)}${refresh ? '&refresh=true' : ''}`,
    );
  },
  versionChangeDoc(pid, id, baseId, lang) {
    return apiRequest<ChangeDocState>(
      `${projectPath(pid)}/versions/${enc(id)}/changeset/doc?base=${enc(baseId)}&lang=${lang}`,
    );
  },
  generateVersionChangeDoc(pid, id, input) {
    return apiRequest<ChangeDocState>(`${projectPath(pid)}/versions/${enc(id)}/changeset/doc`, {
      method: 'POST',
      json: input,
    });
  },
  lockVersion(pid, id) {
    return apiRequest<Version>(`${projectPath(pid)}/versions/${enc(id)}/lock`, { method: 'POST' });
  },
  unlockVersion(pid, id) {
    return apiRequest<Version>(`${projectPath(pid)}/versions/${enc(id)}/unlock`, { method: 'POST' });
  },
  releaseVersion(pid, id) {
    return apiRequest<Version>(`${projectPath(pid)}/versions/${enc(id)}/release`, { method: 'POST' });
  },
  archiveVersion(pid, id) {
    return apiRequest<Version>(`${projectPath(pid)}/versions/${enc(id)}/archive`, { method: 'POST' });
  },
  deleteVersion(pid, id) {
    return apiRequest<DeletedResult>(`${projectPath(pid)}/versions/${enc(id)}`, { method: 'DELETE' });
  },

  /* ---------- 环境 /environments（数据库账号密码只引用密钥，不回显值） ---------- */
  listEnvironments(pid) {
    return apiRequest<EnvironmentList>(`${projectPath(pid)}/environments`);
  },
  testEnvironmentDatabase(pid, database) {
    // 只读出网探测（POST 表达、自身不改状态，服务端 /database/test 免落 L1 快照），不派发写成功事件。
    return apiRequest<DatabaseProbeResult>(`${projectPath(pid)}/environments/database/test`, {
      method: 'POST',
      json: { database },
      readOnly: true,
    });
  },
  createEnvironment(pid, input) {
    return apiRequest<Environment>(`${projectPath(pid)}/environments`, { method: 'POST', json: input });
  },
  updateEnvironment(pid, id, input) {
    return apiRequest<Environment>(`${projectPath(pid)}/environments/${enc(id)}`, {
      method: 'PUT',
      json: input,
    });
  },
  deleteEnvironment(pid, id) {
    return apiRequest<DeletedResult & { remainingTotal: number }>(
      `${projectPath(pid)}/environments/${enc(id)}`,
      { method: 'DELETE' },
    );
  },
  setDefaultEnvironment(pid, id) {
    return apiRequest<Environment>(`${projectPath(pid)}/environments/${enc(id)}/default`, {
      method: 'POST',
    });
  },
  updateEnvironmentGlobal(pid, input) {
    return apiRequest<EnvironmentGlobal>(`${projectPath(pid)}/environments/global`, {
      method: 'PUT',
      json: input,
    });
  },
};
