/**
 * 「锚点」列自定义提交下拉的纯逻辑（WHTEST-1110）：清单项的合成，以及「滚到清单末尾才追加下一页」的判定。
 *
 * 原来的原生 `<select>` 把「更早的提交…」做成一个动作项：选中它，select 必然关闭，追加的一页要重新打开才看得到——
 * 连翻几页就得反复点开（WHTEST-1110）。现在改成滚动懒加载：清单滚到距底部不足一档时，按 `nextOffset`
 * 自动追加下一页，清单保持打开、滚动位置不动。该不该再取（有没有下一页、是不是在途 / 刚失败、这一页是不是已经
 * 请求过）在这里判定；组件只负责渲染与滚动事件的接线。
 *
 * 零运行时依赖，apps/web/tests 在 node 里直接驱动。
 */

import type { CommitPageItem } from '../shared/types';

/** 下拉里的一项：`value` 空串 = 「保持当前锚点」/「分支最新提交」；其余是提交 SHA。 */
export interface CommitPickOption {
  value: string;
  label: string;
}

/** 文案模板（中英由调用方给，规则不看语言）。 */
export interface CommitPickLabels {
  /** 「保持当前锚点 <短 SHA>」：编辑且该仓库的引用没改。 */
  keep: (sha: string) => string;
  /** 「分支最新提交」：新建，或引用改过（value 空串 = 提交时取分支顶端）。 */
  latest: string;
  /** 「分支最新提交 <短 SHA>」：实时解析给出的当前提交与库里的锚点不同。 */
  newest: (sha: string) => string;
  /** 一页提交里的一项：短 SHA · 标题 · 日期。 */
  commit: (sha: string, summary: string, date: string) => string;
}

export interface CommitPickInput {
  /** 编辑、该仓库已是锚点且引用没改：第一项是「保持当前锚点」并带上库里的提交；null = 第一项「分支最新提交」。 */
  keepSha: string | null;
  /** 实时解析给出的该引用当前提交，且与库里的锚点不同时补一项「分支最新提交 <sha>」；null = 不补。 */
  newestSha: string | null;
  /** 已取到的提交（新到旧）。 */
  items: readonly CommitPageItem[];
  shortSha: (sha: string) => string;
  clipSummary: (summary: string) => string;
  formatDay: (epochSeconds: number) => string;
  labels: CommitPickLabels;
}

/**
 * 下拉的全部项：第一项是「保持当前锚点」或「分支最新提交」，其后（编辑且锚点落后时）是「分支最新提交 <sha>」，
 * 再其后是取到的提交。同名 / 同 SHA 只留第一次出现（`value` 决定选中与提交，重复项没有意义）。
 */
export function commitPickOptions({
  keepSha,
  newestSha,
  items,
  shortSha,
  clipSummary,
  formatDay,
  labels,
}: CommitPickInput): CommitPickOption[] {
  const options: CommitPickOption[] = [
    keepSha !== null
      ? { value: '', label: labels.keep(shortSha(keepSha)) }
      : { value: '', label: labels.latest },
  ];
  if (newestSha !== null) options.push({ value: newestSha, label: labels.newest(shortSha(newestSha)) });
  const seen = new Set(options.map((option) => option.value));
  for (const item of items) {
    if (seen.has(item.sha)) continue;
    seen.add(item.sha);
    options.push({
      value: item.sha,
      label: labels.commit(shortSha(item.sha), clipSummary(item.summary), formatDay(item.authorTime)),
    });
  }
  return options;
}

/** 清单距底部不足这么多像素就追加下一页：留一档余量，别等真的滚到底才发请求。 */
export const COMMIT_MENU_LOAD_MORE_GAP = 24;

export interface CommitMenuMoreInput {
  /** 服务端的下一页游标；null = 没有更早的提交。 */
  nextOffset: number | null;
  /** 已经为哪一页发过请求：成功前 `nextOffset` 不变，用它挡住连续滚动事件的重复请求。 */
  requestedOffset: number | null;
  /** 追加在途。 */
  loading: boolean;
  /** 上一次取数失败：先不自动追加（行内已有原因与「重试」，重试是显式动作）。 */
  failed: boolean;
  scrollHeight: number;
  scrollTop: number;
  clientHeight: number;
}

/** 这份滚动位置与取数状态要不要追加下一页。 */
export function menuWantsMore({
  nextOffset,
  requestedOffset,
  loading,
  failed,
  scrollHeight,
  scrollTop,
  clientHeight,
}: CommitMenuMoreInput): boolean {
  if (nextOffset === null || loading || failed || requestedOffset === nextOffset) return false;
  return scrollHeight - scrollTop - clientHeight <= COMMIT_MENU_LOAD_MORE_GAP;
}
