/**
 * 账号级状态的清理登记（零依赖模块）。
 *
 * 登录账号变化（登出 / 会话失效 / `/auth/me` 返回的是另一个账号）时必须清掉的模块级状态在这里登记：
 * 持有这些状态的模块，导入链会绕回 AuthProvider（AuthProvider 只能依赖零依赖模块），所以清理钩子不能直接挂在那条链上，
 * 由各模块在加载时自己登记，AuthProvider 只调 clearAccountScopedState()。
 */

type Reset = () => void;

const resets = new Set<Reset>();

/** 登记一个清理函数（重复登记同一个函数只算一次），返回取消登记函数。 */
export function onAccountCleared(reset: Reset): () => void {
  resets.add(reset);
  return () => {
    resets.delete(reset);
  };
}

/** 账号变了：依次调用已登记的清理函数（登记方自己保证可重入）。 */
export function clearAccountScopedState(): void {
  for (const reset of [...resets]) reset();
}
