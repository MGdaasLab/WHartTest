/**
 * 插件市场「配置生效项目」批量 opt-in 弹窗的保存逻辑（WHTEST-752）。
 * 零依赖叶子（只 import 类型）：apps/web/tests/pluginOptInSave.test.ts 直接驱动。
 *
 * 逐项目只提交增量插件规则变更（服务端按现值合并，不整包覆盖策略）；中途失败时
 * 重拉项目列表对账——重试按最新数据算差量，已写入的项目不会重复提交；成功计数
 * 以实际写入数为准，而不是勾选数。
 */
import type { Project } from '../projects/ProjectsPage.types';

/** 该插件 opt-in 状态与勾选目标不一致的项目（需要提交变更的集合）。 */
export function diffOptInProjects(
  projects: readonly Project[],
  pluginId: string,
  selected: ReadonlySet<string>,
): Project[] {
  return projects.filter((p) => {
    const wasEnabled = Boolean(p.policy.plugins.pluginRules[pluginId]?.enabled);
    return wasEnabled !== selected.has(p.id);
  });
}

export interface OptInSaveApi {
  updatePluginRule(projectId: string, pluginId: string, enabled: boolean): Promise<unknown>;
  listActiveProjects(): Promise<Project[]>;
}

export interface OptInSaveResult {
  /** 实际写入成功的项目数（成功提示用它，不用勾选数）。 */
  applied: number;
  failed: boolean;
  /** 失败后重拉到的最新项目列表；重拉本身失败为 null（调用方保留旧列表）。 */
  refreshed: Project[] | null;
  /** 导致失败的第一个错误；成功为 null。 */
  error: unknown;
}

export async function saveOptInChanges(
  changed: readonly Project[],
  pluginId: string,
  selected: ReadonlySet<string>,
  api: OptInSaveApi,
): Promise<OptInSaveResult> {
  let applied = 0;
  try {
    for (const proj of changed) {
      await api.updatePluginRule(proj.id, pluginId, selected.has(proj.id));
      applied += 1;
    }
    return { applied, failed: false, refreshed: null, error: null };
  } catch (error) {
    // 部分失败对账：重拉最新列表，让重试只按现值算差量。重拉失败就保留旧列表——
    // 增量写只动这一条插件规则且幂等，重试也不会覆盖其他治理域，不掩盖原始保存错误。
    let refreshed: Project[] | null = null;
    try {
      refreshed = await api.listActiveProjects();
    } catch {
      refreshed = null;
    }
    return { applied, failed: true, refreshed, error };
  }
}
