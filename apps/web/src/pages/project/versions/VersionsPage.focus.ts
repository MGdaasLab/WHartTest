/**
 * 行内动作成功后焦点落点的纯数据（零依赖，apps/web/tests 对它断言）。
 *
 * 确认框关闭时浏览器把焦点还给触发按钮，但触发行被删掉（或列表重拉后已不在）时按钮没了，焦点落到 body。
 * 这时焦点要落到最近的活行：触发行在动作前的列表里位置之后的行（下一行；它也不在了就继续往后找），
 * 位置之后没有活行就往位置之前找（上一行）；两头都没有（列表空了 / 触发行从不在列表里）返回 null，
 * 页面把焦点落到页头的「刷新」。DOM 聚焦在 VersionsPage.tsx：这里只决定落到哪一行。
 */

/** 动作前的列表（含触发行）、动作后的列表（重拉落定的）、触发行的 id → 该聚焦的行 id 或 null。 */
export function focusRowAfterRemoval(
  before: readonly { id: string }[],
  removedId: string,
  after: readonly { id: string }[],
): string | null {
  const index = before.findIndex((item) => item.id === removedId);
  if (index < 0) return null;
  const alive = new Set(after.map((item) => item.id));
  for (let i = index + 1; i < before.length; i += 1) {
    if (before[i].id !== removedId && alive.has(before[i].id)) return before[i].id;
  }
  for (let i = index - 1; i >= 0; i -= 1) {
    if (alive.has(before[i].id)) return before[i].id;
  }
  return null;
}
