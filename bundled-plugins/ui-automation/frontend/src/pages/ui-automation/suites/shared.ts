/*
 * 测试套件切片的局部纯函数（旧 ui/suites.js 的行为事实源）：
 * - 统一用例列表的展示排序（按编号 localeCompare numeric）；
 * - 勾选语义：勾选 = 追加到已选末尾（勾选顺序即执行顺序），取消 = 移除并自动前移；
 * - 上移 / 下移 = 在已选数组内与相邻已选用例交换（展示上跨过未勾选行）；
 * - 搜索 = 纯前端过滤，不改已选集合与执行顺序。
 */
import type { UiCase } from "../../../types";

/** 弹窗用例池行只需要 id / code / name 三个字段。 */
export type SuitePickCase = Pick<UiCase, "id" | "code" | "name">;

/** 统一列表一次拉取的用例池页大小（旧 suites.js openEditor：cases/list page 1 pageSize 200）。 */
export const CASE_POOL_PAGE_SIZE = 200;

export function sortCasesByCode<T extends SuitePickCase>(pool: T[]): T[] {
  return [...pool].sort((a, b) =>
    String(a.code || "").localeCompare(String(b.code || ""), undefined, { numeric: true }),
  );
}

/** 顶部搜索框按编号 / 名称纯前端过滤（大小写不敏感的包含匹配）。 */
export function filterPickCases<T extends SuitePickCase>(rows: T[], keyword: string): T[] {
  const kw = String(keyword || "").trim().toLowerCase();
  if (!kw) return rows;
  return rows.filter(
    (c) => String(c.code || "").toLowerCase().includes(kw) || String(c.name || "").toLowerCase().includes(kw),
  );
}

/** 勾选 = 追加到已选末尾（不重复加入）；取消 = 移除。返回新数组，不原地修改。 */
export function togglePickedCase(selected: string[], id: string, on: boolean): string[] {
  if (on) return selected.includes(id) ? selected : [...selected, id];
  return selected.filter((item) => item !== id);
}

export type PickMoveDir = "up" | "down";

/** 上移 / 下移 = 在已选数组内与相邻已选用例交换执行顺序；越界原样返回。 */
export function movePickedCase(selected: string[], idx: number, dir: PickMoveDir): string[] {
  const next = idx + (dir === "up" ? -1 : 1);
  if (next < 0 || next >= selected.length) return selected;
  const out = [...selected];
  [out[idx], out[next]] = [out[next], out[idx]];
  return out;
}

/** 行内删除：移除并让后续顺序号自动前移（splice 语义）。 */
export function removePickedCase(selected: string[], idx: number): string[] {
  if (idx < 0 || idx >= selected.length) return selected;
  const out = [...selected];
  out.splice(idx, 1);
  return out;
}

/** 已选 id → 执行顺序下标（0 起）；未选 id 不在表里。 */
export function orderIndexOf(selected: string[], id: string): number {
  return selected.indexOf(id);
}