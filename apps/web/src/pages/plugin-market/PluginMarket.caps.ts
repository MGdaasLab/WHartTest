/**
 * 插件市场的写入口能力（docs/PERMISSION-ACTIONS.md §2「插件市场」）。
 *
 * - 安装、离线上传、回滚 = plugin.install；
 * - 启停、配置、插件工坊（用 AI 修改）、导出插件包 = plugin.edit；
 * - 卸载 = plugin.delete。
 * 批量处理入口对任一写能力开放，批量条里的按钮再各按自己的点显隐。
 * 项目级插件的「配置生效项目」写的是项目策略（project.policy.manage），由调用方单独判定。
 * 前端只读服务端 uiCapabilities、不判权（CONTRACTS-v1 C1）。
 */
import { CAP, holds, type CapabilityReader } from '../../host/capabilities';

export interface PluginMarketCaps {
  canInstall: boolean;
  canEdit: boolean;
  canDelete: boolean;
  /** 批量处理（任一写能力持有者可用）。 */
  canBulk: boolean;
}

export function pluginMarketCaps(can: CapabilityReader): PluginMarketCaps {
  const canInstall = holds(can, CAP.plugin.install);
  const canEdit = holds(can, CAP.plugin.edit);
  const canDelete = holds(can, CAP.plugin.delete);
  return { canInstall, canEdit, canDelete, canBulk: canInstall || canEdit || canDelete };
}
