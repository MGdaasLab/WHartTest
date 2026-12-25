/**
 * 版本详情里「版本 × 仓库」Webhook 的纯规则（零依赖叶子：apps/web/tests/versionsPageHook.test.ts 由 node --test 直接执行）。
 *
 * 管的是什么：哪个版本能管（有写能力位且版本在进行中——后端只对进行中的版本开放）、开关打哪条接口与用哪个方法、
 * 弹窗这一趟的显示态（一次性明文令牌只在开启 / 重新生成的那一次响应之后出现，关掉与重新生成的请求途中都不显示）。
 * 组件接线（弹窗自己持有显示态、写成功后由页面重拉列表并收起已不在进行中的弹窗）在 VersionsPage.hook.tsx 与仓外浏览器冒烟里验；
 * 这里跑的是它们依据的纯函数。
 */
import type { VersionStatus } from '../shared/types';

/** 能管这个版本的 Webhook 的两个条件：有 project.version.manage，且版本在进行中（其余状态后端一律 409）。 */
export function canManageVersionHook(canVersion: boolean, status: VersionStatus): boolean {
  return canVersion && status === 'active';
}

/** 管理接口在项目路径之后的相对路径（POST 开启 / 重新生成，DELETE 关闭）。 */
export function versionHookPath(versionId: string, repoId: string): string {
  return `/versions/${encodeURIComponent(versionId)}/hooks/${encodeURIComponent(repoId)}`;
}

/** 两个动作的方法（路径相同）：POST 开启 / 重新生成（开过则换新地址与令牌）、DELETE 关闭（幂等）。 */
export const VERSION_HOOK_METHOD = { enable: 'POST', disable: 'DELETE' } as const;

/** 弹窗这一趟的显示态：只在打开期间有效，不跨趟保留。 */
export interface HookPanel {
  /** 通知地址（站内根相对路径）；空串 = 未开启。 */
  url: string;
  /** 本趟打开期间刚签发的明文令牌（只显示一次）；null = 没有可显示的令牌。 */
  issued: string | null;
}

/** 打开弹窗：按锚点里的状态给初值。令牌不跨趟——关掉再开就没有了（库里只有哈希）。 */
export function hookPanelFrom(hookUrl: string | null): HookPanel {
  return { url: hookUrl ?? '', issued: null };
}

/** 开启 / 重新生成成功：地址与令牌都换新（这是唯一会显示明文令牌的时刻）。 */
export function hookPanelEnabled(result: { url: string; secret: string }): HookPanel {
  return { url: result.url, issued: result.secret };
}

/** 重新生成发出之前先收起旧令牌：请求途中与失败之后都不显示一个马上作废的令牌。 */
export function hookPanelRegenerating(panel: HookPanel): HookPanel {
  return { url: panel.url, issued: null };
}

/** 关闭成功：地址清空、令牌收起。 */
export function hookPanelClosed(): HookPanel {
  return { url: '', issued: null };
}

/** 开启态以「有地址」为准（地址只由本弹窗的开 / 关结果改，不随列表刷新变）。 */
export function hookPanelOn(panel: HookPanel): boolean {
  return panel.url !== '';
}

/** 站内根相对路径 → 完整通知地址（按调用方给的访问源拼）。 */
export function hookAddress(origin: string, url: string): string {
  return url ? `${origin}${url}` : '';
}
