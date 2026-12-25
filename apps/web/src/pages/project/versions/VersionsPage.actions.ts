/**
 * 版本控制页版本动作的纯数据（设计稿 §1.2 / §8.5）：每种状态下行内给出哪些动作、动作调哪个接口。
 * 表格（VersionsPage.parts.tsx）按 rowActionsFor 渲染，页面（VersionsPage.tsx）按 ACTION_API 调接口——
 * 这里是唯一的事实源，apps/web/tests 对它断言。零运行时依赖。
 *
 * 落点（§8.5）：行内给出「详情」、同步、推进动作与逆向的归档 / 删除（归档 / 删除经确认框，详情弹窗不放写操作）；
 * 同步直接执行、不经确认框（结果经行内错误与 Toast 反馈）；锁定先经锚点核对弹窗确认。
 */
import type { VersionStatus } from '../shared/types';

/** 行内走接口的动作：同步直接调 syncVersion；锁定经锚点核对弹窗确认后调 lockVersion；解锁 / 发布 / 归档 / 删除经确认框。 */
export type RowApiAction = 'sync' | 'lock' | 'unlock' | 'release' | 'archive' | 'delete';

/** 走接口的版本动作全部在行内（不再有「详情页脚」这一类落点）。 */
export type VersionAction = RowApiAction;

/** 确认框承接的动作：解锁 / 发布 / 归档 / 删除。同步与锁定不经确认框（同步直接执行，锁定走锚点核对弹窗）。 */
export type ConfirmAction = Exclude<VersionAction, 'sync' | 'lock'>;

/** 行内按钮：详情与编辑打开弹窗、不走接口；其余是走接口的动作。 */
export type RowAction = 'detail' | 'edit' | RowApiAction;

/** 只读用户也有的行内动作：只有「详情」（能看详情与对比、能切换当前版本）。 */
export type ReadOnlyRowAction = 'detail';

const NO_ACTIONS: readonly never[] = [];

/**
 * 每种状态下行内给出的动作，按渲染顺序：进行中 = 详情 · 编辑 · 同步 · 锁定 · 归档 · 删除（同步在锁定前——先同步再锁定）；
 * 已锁定 = 详情 · 解锁 · 发布 · 归档 · 删除；已发布 = 详情 · 归档 · 删除；已归档 = 详情 · 删除（已归档不再归档、也不能同步）。
 */
export const ROW_ACTIONS: Record<VersionStatus, readonly RowAction[]> = {
  active: ['detail', 'edit', 'sync', 'lock', 'archive', 'delete'],
  locked: ['detail', 'unlock', 'release', 'archive', 'delete'],
  released: ['detail', 'archive', 'delete'],
  archived: ['detail', 'delete'],
};

/**
 * 表外的状态（服务端新增、脏数据）没有动作：这一行照常渲染、详情照常打开，只是行内没有按钮。
 * 查表只认表里的自有键——`constructor` 这类键用中括号查会取到原型上的成员；不用 `Object.hasOwn`
 * （Vite 6 默认构建目标里的 Chrome 87 / Safari 14 没有它，构建工具不补内置）。
 */
export function rowActions(status: VersionStatus): readonly RowAction[] {
  return Object.prototype.hasOwnProperty.call(ROW_ACTIONS, status) ? ROW_ACTIONS[status] : NO_ACTIONS;
}

/** 行内实际渲染的动作：有 project.version.manage 才给写动作，只读用户只剩「详情」。 */
export function rowActionsFor(status: VersionStatus, canVersion: boolean): readonly RowAction[] {
  const actions = rowActions(status);
  return canVersion ? actions : actions.filter((action): action is ReadOnlyRowAction => action === 'detail');
}

/** 某动作在某状态下是否给出（状态机允许的迁移；删除对每种状态可用）。表外的状态没有任何动作。 */
export function canRun(action: VersionAction, status: VersionStatus): boolean {
  return rowActions(status).some((item) => item === action);
}

/** 每个走接口的动作对应 projectConfigApi 上的方法（签名都是 (projectId, versionId)；同步返回逐仓库结果，其余返回版本项）。 */
export type VersionActionApi =
  | 'syncVersion'
  | 'lockVersion'
  | 'unlockVersion'
  | 'releaseVersion'
  | 'archiveVersion'
  | 'deleteVersion';

export const ACTION_API: Record<VersionAction, VersionActionApi> = {
  sync: 'syncVersion',
  lock: 'lockVersion',
  unlock: 'unlockVersion',
  release: 'releaseVersion',
  archive: 'archiveVersion',
  delete: 'deleteVersion',
};
