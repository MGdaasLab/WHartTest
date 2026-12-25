/**
 * 「关于 WHartTest」弹窗与账户菜单里展示的产品版本（WHTEST-815）。
 *
 * 版本以服务端为唯一事实源：壳层挂载后读一次 `GET /api/health` 的 `version`（与「数据存储」页同一来源），
 * 前端不再写死——服务端升级后界面随之更新，不会停留在过期版本号。
 *
 * 零运行时依赖的叶子模块：响应归一化与展示格式是纯函数，apps/web/tests 用 node:test 直接驱动；
 * 取数与 React 接线在 host/AppShell.tsx。
 */

/** 读不到版本时的占位符（与弹窗里其余「未知值」的口径一致）。 */
export const PRODUCT_VERSION_PLACEHOLDER = '—';

/** 服务端版本号归一成展示文案：空 / 非字符串 → 占位符；已带 V / v 前缀的原样展示，否则补 `V`。 */
export function formatProductVersion(raw: unknown): string {
  if (typeof raw !== 'string') return PRODUCT_VERSION_PLACEHOLDER;
  const trimmed = raw.trim();
  if (!trimmed) return PRODUCT_VERSION_PLACEHOLDER;
  return /^[vV]/.test(trimmed) ? trimmed : `V${trimmed}`;
}

/** 从 `GET /api/health` 的响应体里取 `version`；响应不是对象或没有该字段（老服务端）时给占位符。 */
export function readProductVersion(health: unknown): string {
  const body = health && typeof health === 'object' ? (health as Record<string, unknown>) : {};
  return formatProductVersion(body.version);
}
