/**
 * 版本对比的纯函数（对比详情设计稿 §1.4）：两个版本的锚点怎样对齐成行、取到的变更集怎样按仓库分给各行。
 * 对比弹窗（VersionsPage.dialogs.tsx 的 CompareDialog）与对比详情（VersionsPage.compareDetails.tsx）只按这里的结论渲染；
 * 零运行时依赖，apps/web/tests 在 node 里直接驱动。
 *
 * - 对齐与服务端同一规则：先按 `repoId`，任一侧对不上再按 `repoUrl`（仓库解除后重新关联、id 变了）。
 *   找不到同仓库的锚点就是「仅起始版本」/「仅目标版本」。
 * - 「有范围」的行 = 两端锚点都在且 `sha` 不同：只有这些行要取数（服务端也只对这些对出站）；
 *   提交相同、只有引用不同的行不取数。
 * - 响应里的条目按仓库分组，键与服务端同一个：`repoId` 非空按 `repoId`，为空（仓库已解除关联）按 `repoName`。
 */
import type {
  Anchor,
  Changeset,
  ChangesetCommit,
  ChangesetFailed,
  ChangesetFile,
  ConfigError,
  Version,
} from '../shared/types';
import type { CompareKind } from './VersionsPage.copy';

export interface CompareRow {
  /** 目标锚点的 `repoId`，没有再取起始侧的，再没有取 `url:<repoUrl>`。 */
  key: string;
  repoName: string;
  from: Anchor | null;
  to: Anchor | null;
  kind: CompareKind;
  /** 两端锚点都在且 `sha` 不同：这一行要取数。 */
  ranged: boolean;
}

function compareRow(from: Anchor | null, to: Anchor | null): CompareRow {
  const kind: CompareKind = !to
    ? 'onlyFrom'
    : !from
      ? 'onlyTo'
      : from.sha !== to.sha || from.ref !== to.ref
        ? 'changed'
        : 'same';
  return {
    key: to?.repoId ?? from?.repoId ?? `url:${(to ?? from)?.repoUrl ?? ''}`,
    repoName: from?.repoName ?? to?.repoName ?? '',
    from,
    to,
    kind,
    ranged: from !== null && to !== null && from.sha !== to.sha,
  };
}

/**
 * 锚点级对比：目标版本的每个锚点在起始版本里找同仓库的锚点（与服务端同一规则）——先按 `repoId`，
 * 对不上的再按 `repoUrl`；一个起始锚点最多对上一个目标锚点。行按起始版本的锚点顺序排，只在目标版本里的排在后面。
 * `sha` 或 `ref` 任一不同即「已变化」。
 */
export function compareVersions(from: Version, to: Version): CompareRow[] {
  const byId = new Map<string, number>();
  const byUrl = new Map<string, number>();
  from.anchors.forEach((anchor, index) => {
    if (anchor.repoId) byId.set(anchor.repoId, index);
    if (anchor.repoUrl) byUrl.set(anchor.repoUrl, index);
  });
  /** 起始侧下标 → 目标侧下标。 */
  const match = new Map<number, number>();
  /** 已对上起始锚点的目标侧下标。 */
  const claimed = new Set<number>();
  const take = (target: number, candidate: number | undefined) => {
    if (candidate === undefined || match.has(candidate)) return;
    match.set(candidate, target);
    claimed.add(target);
  };
  to.anchors.forEach((anchor, index) => {
    if (anchor.repoId) take(index, byId.get(anchor.repoId));
  });
  to.anchors.forEach((anchor, index) => {
    if (!claimed.has(index) && anchor.repoUrl) take(index, byUrl.get(anchor.repoUrl));
  });
  const paired = from.anchors.map((anchor, index): CompareRow => {
    const target = match.get(index);
    return compareRow(anchor, target === undefined ? null : to.anchors[target]);
  });
  const rest = to.anchors.flatMap((anchor, index): CompareRow[] =>
    claimed.has(index) ? [] : [compareRow(null, anchor)],
  );
  return [...paired, ...rest];
}

/** 与服务端同一个分组键：`repoId` 非空按 `repoId`，为空（仓库已解除关联）按 `repoName`。 */
export function repoGroupKey(item: { repoId: string | null; repoName: string }): string {
  return item.repoId ?? item.repoName;
}

export interface CompareRepoChanges {
  commits: ChangesetCommit[];
  files: ChangesetFile[];
  /** 按反向取到数（目标版本在这个仓库上落后于起始版本）。 */
  reversed: boolean;
  /** 这一对没取到时的那一行；null = 没有失败记录。 */
  failed: ChangesetFailed | null;
}

/** 变更集按仓库分好组，键是 repoGroupKey。 */
export type CompareChangesIndex = Map<string, CompareRepoChanges>;

export function indexCompareChangeset(data: Changeset): CompareChangesIndex {
  const index: CompareChangesIndex = new Map();
  const group = (item: { repoId: string | null; repoName: string }) => {
    const key = repoGroupKey(item);
    let entry = index.get(key);
    if (!entry) {
      entry = { commits: [], files: [], reversed: false, failed: null };
      index.set(key, entry);
    }
    return entry;
  };
  for (const commit of data.commits) group(commit).commits.push(commit);
  for (const file of data.files) group(file).files.push(file);
  for (const item of data.reversed) group(item).reversed = true;
  for (const failed of data.failed) group(failed).failed = failed;
  return index;
}

/**
 * 一行在分组里的那一组：先按目标锚点的 `repoId`，没有再按仓名——版本列表比响应旧、仓库在两者之间被解除关联时，
 * 响应里的 `repoId` 已经是 null。只有「有范围」的行才有目标锚点。
 */
export function compareRowChanges(index: CompareChangesIndex, row: CompareRow): CompareRepoChanges | undefined {
  const { to } = row;
  if (!to) return undefined;
  const byId = to.repoId ? index.get(to.repoId) : undefined;
  return byId ?? (to.repoName ? index.get(to.repoName) : undefined);
}

/** 一行取数后的结论。`failed`：这一对没取到，`error` 是行内错误（经 configErrorMessage 翻译），可能缺失；
 *  `missing`：响应里没有这一行（服务端没把它算作可比较的一对）。 */
export type CompareRowResult =
  | { state: 'done'; commits: ChangesetCommit[]; files: ChangesetFile[]; reversed: boolean }
  | { state: 'failed'; error: ConfigError | null }
  | { state: 'missing' };

/** 只有「有范围」的行才有结论：不取数的行（相同 / 只在一侧 / 提交相同）恒为 null，不会被当成「没取到」。 */
export function compareRowResult(index: CompareChangesIndex, row: CompareRow): CompareRowResult | null {
  if (!row.ranged) return null;
  const changes = compareRowChanges(index, row);
  if (!changes) return { state: 'missing' };
  if (changes.failed) return { state: 'failed', error: changes.failed.error ?? null };
  return { state: 'done', commits: changes.commits, files: changes.files, reversed: changes.reversed };
}

/** 「差异」列标签后面跟的那一句；null = 只有标签（加载中、整单失败、相同、只在一侧）。 */
export type CompareRowNote =
  | { kind: 'counts'; commits: number; files: number }
  | { kind: 'notFetched' }
  | { kind: 'sameCommit' };

export function compareRowNote(row: CompareRow, result: CompareRowResult | null): CompareRowNote | null {
  // 两端都在、提交相同、只有引用不同的行没有范围（不取数），点明提交相同——否则与加载中分不清。
  if (!row.ranged) return row.kind === 'changed' ? { kind: 'sameCommit' } : null;
  if (!result) return null;
  if (result.state === 'done') return { kind: 'counts', commits: result.commits.length, files: result.files.length };
  return { kind: 'notFetched' };
}

/**
 * 这一行此刻能不能展开：取数在途（看加载态），或者已经取到。没取到的行不展开——原因与重试在表上方的提示里，
 * 展开区里再放一遍是重复的。
 */
export function compareRowExpandable(row: CompareRow, result: CompareRowResult | null, loading: boolean): boolean {
  return row.ranged && (loading || result?.state === 'done');
}

/**
 * 展开区此刻是否打开：用户展开过，且这一行此刻能展开。结果变成没取到时展开区自己收起；
 * 之后又能展开（重试在途、重试后取到）时恢复，不必再点一次。
 */
export function compareRowOpen(
  row: CompareRow,
  result: CompareRowResult | null,
  loading: boolean,
  expanded: ReadonlySet<string>,
): boolean {
  return expanded.has(row.key) && compareRowExpandable(row, result, loading);
}

/** 默认展开的行：只有一个有范围的行时就是它（不必再点一下），否则都不展开。 */
export function defaultExpandedRows(rows: readonly CompareRow[]): ReadonlySet<string> {
  const ranged = rows.filter((row) => row.ranged);
  return new Set(ranged.length === 1 ? [ranged[0].key] : []);
}

/**
 * 此刻比的是哪几段提交：有范围的行各自的「行键 + 起始 sha → 目标 sha」。锚点随同步前移之后它就变了——
 * 调用方拿它作取数那一块的 key：取数与展开状态从头来，旧的迟到回包落在已卸载的实例上。
 */
export function compareRangeKey(rows: readonly CompareRow[]): string {
  return rows
    .filter((row) => row.ranged)
    .map((row) => `${row.key}\u0000${row.from?.sha ?? ''}\u0000${row.to?.sha ?? ''}`)
    .join('\u0001');
}

const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null;

/** 清单不是数组按空清单；不是对象的条目丢弃。 */
function listOf<T extends object>(value: T[] | null | undefined): T[] {
  return Array.isArray(value) ? value.filter((item): item is T => isRecord(item)) : [];
}

type RepoRef = { repoId: string | null; repoName: string };

/** 带仓库的条目：`repoId` 只认非空字符串，其余一律 null（仓库已解除关联），分组时才不会拿它当键。 */
function withRepo<T extends RepoRef>(items: T[] | null | undefined): T[] {
  return listOf(items).map((item) => ({
    ...item,
    repoId: typeof item.repoId === 'string' && item.repoId ? item.repoId : null,
    repoName: typeof item.repoName === 'string' ? item.repoName : '',
  }));
}

function count(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

/**
 * 取到的变更集在边界归一化（只认契约里的形状，不依赖字段的非空）：清单不是数组按空清单（旧服务端没有 `reversed`），
 * 不是对象的条目丢弃；`repoId` 只认非空字符串；合计里的数不是有限数按 0；认不出的状态按 `unavailable`。
 */
export function normalizeChangeset(raw?: Partial<Changeset> | null): Changeset {
  const source: Partial<Changeset> = isRecord(raw) ? raw : {};
  const status = source.status;
  return {
    versionId: source.versionId ?? '',
    status: status === 'ready' || status === 'unavailable' || status === 'no_baseline' ? status : 'unavailable',
    baseline: source.baseline ?? null,
    summary: {
      commits: count(source.summary?.commits),
      files: count(source.summary?.files),
      contributors: count(source.summary?.contributors),
    },
    commits: withRepo(source.commits),
    files: withRepo(source.files),
    contributors: listOf(source.contributors),
    failed: withRepo(source.failed),
    withoutBaseline: withRepo(source.withoutBaseline),
    reversed: withRepo(source.reversed),
    truncated: source.truncated === true,
    computedAt: source.computedAt ?? null,
  };
}
