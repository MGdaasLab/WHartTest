/**
 * 代码仓库页的行状态（零依赖叶子：apps/web/tests/reposPageRows.test.ts 由 node --test 直接执行）。
 *
 * 仓库行只读服务端回写的同步状态（正常 / 异常 + 原因）；同步与 Webhook 都已挪到版本控制页，
 * 仓库行不再有页面内的写回（原来的 withHook 随仓库级 Webhook 一起删除）。
 */
import type { ConfigError, Repo } from '../shared/types';

/** 「状态」格的结论：异常时才有原因（错误码，文案由页面按语言映射）。 */
export interface RepoStatusView {
  failed: boolean;
  error: ConfigError | null;
}

/**
 * 行的同步状态（只有 ok / failed 两档，保存即解析保证新建的仓库一定有一档）：
 * 成功给「正常」，失败给「异常」+ 服务端回写的错误码；成功行上残留的旧错误码不展示。
 */
export function repoStatus(repo: Pick<Repo, 'syncStatus' | 'syncError'>): RepoStatusView {
  const failed = repo.syncStatus === 'failed';
  return { failed, error: failed ? repo.syncError : null };
}
