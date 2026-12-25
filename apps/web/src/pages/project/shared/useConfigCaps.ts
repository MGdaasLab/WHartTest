/**
 * 项目层配置模块的写入口门控：只读服务端下发的 uiCapabilities，前端不判角色 / 权限（CONTRACTS-v1 C1）。
 *
 * 能力位就是操作级权限点本身（docs/PERMISSION-ACTIONS.md §2「项目管理」，冻结清单，不得另起名字）；
 * 旧模块级点 `project.write` 由服务端在角色加载 / 保存时换算成这些操作级点并发布，前端不再读别名，
 * 也不叠加 `project.write` 判断。`project.secret.manage` 没有超集，必须显式授予。
 * 只读用户（仅持同资源 `.view`）看到的是没有写按钮的页面：列表照常展示，写入口整块不渲染。
 */
import { useComposition } from '../../../host/CompositionProvider';

export interface ConfigCaps {
  /** project.repo.manage：代码仓库的写操作（关联 / 编辑 / 同步 / 解除关联）。 */
  canRepo: boolean;
  /** project.secret.manage：密钥的写操作（新建 / 轮换 / 编辑 / 删除）。 */
  canSecret: boolean;
  /** project.version.manage：版本的写操作（新建 / 编辑 / 锁定 / 发布 / 归档 / 删除 / Webhook），以及出网读（refs / anchors）。 */
  canVersion: boolean;
  /** project.edit：基本信息页的写入口（PUT /projects/{id}）。 */
  canEditProject: boolean;
  /** project.member.manage：成员与角色页的写入口（成员增删改、移交所有者）。 */
  canManageMembers: boolean;
  /** project.policy.manage：策略配置页的写入口（策略、插件规则、出网白名单与项目模型池）。 */
  canManagePolicy: boolean;
}

export function useConfigCaps(): ConfigCaps {
  const { can } = useComposition();
  return {
    canRepo: can('project.repo.manage'),
    canSecret: can('project.secret.manage'),
    canVersion: can('project.version.manage'),
    canEditProject: can('project.edit'),
    canManageMembers: can('project.member.manage'),
    canManagePolicy: can('project.policy.manage'),
  };
}
