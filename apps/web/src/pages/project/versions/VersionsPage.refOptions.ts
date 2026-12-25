/**
 * 「引用」列下拉的纯逻辑（WHTEST-1097）：把 `/repos/refs` 给的分支 / 标签合成一张建议清单、
 * 按输入过滤（2026-12-17 起下拉本体是 antd Select，渲染交给它，本模块仍是过滤 / 去重 / 分组规则的唯一出处）。
 *
 * 过滤权在调用方手里：展开清单（query 空串）恒列出全部建议，只有用户真的在输入时才按包含关系过滤——
 * 这是为了躲开原生 `<input list>` + `<datalist>` 的毛病（按输入框当前值过滤，框里是 `main` 时只列得出 `main`）。
 *
 * 零运行时依赖，apps/web/tests 在 node 里直接驱动。
 */

export type RefKind = 'branch' | 'tag';

export interface RefOption {
  value: string;
  kind: RefKind;
}

/**
 * 建议清单：分支在前、标签在后（服务端通告顺序），同名只留第一次出现。
 * `query` 为空串是「点箭头」的全部建议；非空时按不区分大小写的包含关系过滤，
 * 当前输入框里的值本身不参与过滤（那正是 datalist 的毛病）。
 */
export function refOptions(branches: readonly string[], tags: readonly string[], query: string): RefOption[] {
  const needle = query.trim().toLowerCase();
  const matches = (name: string) => needle === '' || name.toLowerCase().includes(needle);
  const seen = new Set<string>();
  const items: RefOption[] = [];
  for (const name of branches) {
    if (!matches(name) || seen.has(name)) continue;
    seen.add(name);
    items.push({ value: name, kind: 'branch' });
  }
  for (const name of tags) {
    if (!matches(name) || seen.has(name)) continue;
    seen.add(name);
    items.push({ value: name, kind: 'tag' });
  }
  return items;
}

/** 两种都有才出「分支 / 标签」分组标题：只有一种时整张清单就是它，标题是多余信息。 */
export function showRefGroupHeads(items: readonly RefOption[]): boolean {
  return items.some((item) => item.kind === 'branch') && items.some((item) => item.kind === 'tag');
}

/** 「引用」的客户端长度上限（与服务端 255 校验一致）：antd Select 的搜索框没有 maxLength，截断收在这里。 */
export const REF_MAX_LENGTH = 255;

/** 手输长度截断：超长引用在客户端就拦下，而不是等到保存才被服务端拒绝。 */
export function clampRefInput(value: string): string {
  return value.length > REF_MAX_LENGTH ? value.slice(0, REF_MAX_LENGTH) : value;
}
