/**
 * 版本对比详情的纯逻辑（pages/project/versions/VersionsPage.compare.ts，零运行时依赖）：
 * - 两个版本的锚点怎样对齐成行：先按 repoId，任一侧对不上再按 repoUrl（与服务端同一规则）；行键取目标锚点的 repoId，
 *   没有再取起始侧的，再没有取 `url:<repoUrl>`；只有两端锚点都在且 sha 不同的行才取数。
 * - 取到的变更集怎样按仓库分给各行：分组键是 `repoId ?? repoName`（仓库已解除关联时 repoId 为 null）；行先按目标锚点的
 *   repoId 找、没有再按仓名；行状态（取到 / 没取到 / 响应里没有）与「差异」列标签后面跟哪一句。
 * - 哪些行能展开、展开区此刻开不开：只有取数在途或已经取到的行；没取到的行不展开（原因与重试在表上方的提示里）。
 * - 默认展开哪一行、此刻比的是哪几段提交（取数那一块的 key）、响应在边界的归一化、对比文案 zh / en 对称。
 *
 * 弹窗、展开与重试的接线在仓外浏览器冒烟里验；这里跑的是它们依据的纯函数。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import type { Anchor, Changeset, ChangesetCommit, ChangesetFailed, Version } from '../src/pages/project/shared/types.ts';
import {
  compareRangeKey,
  compareRowChanges,
  compareRowExpandable,
  compareRowNote,
  compareRowOpen,
  compareRowResult,
  compareVersions,
  defaultExpandedRows,
  indexCompareChangeset,
  normalizeChangeset,
  repoGroupKey,
  type CompareRow,
} from '../src/pages/project/versions/VersionsPage.compare.ts';
import { versionsCopy } from '../src/pages/project/versions/VersionsPage.copy.ts';

const U = (name: string) => `https://git.example/${name}.git`;
const sha = (ch: string) => ch.repeat(40);

const anchor = (
  repoId: string | null,
  name: string,
  commit: string,
  { ref = 'refs/heads/main', url = U(name) }: { ref?: string; url?: string } = {},
): Anchor => ({ repoId, repoName: name, repoUrl: url, ref, sha: commit });

const version = (id: string, anchors: Anchor[]): Version => ({
  createdBy: 'u',
  createdByName: 'u',
  createdAt: '2026-11-30T00:00:00+00:00',
  updatedAt: '2026-11-30T00:00:00+00:00',
  id,
  name: id,
  note: '',
  status: 'active',
  anchors,
  lockedAt: null,
  lockedByName: '',
  releasedAt: null,
  archivedAt: null,
  rev: 0,
});

/** 每行「键 · 结论 · 是否取数」的速写（deepEqual 比较用）。 */
const outline = (rows: CompareRow[]) => rows.map((row) => `${row.key} ${row.kind} ${row.ranged ? 'ranged' : '-'}`);

test('anchors of the two versions line up by repoId first: paired rows keep the starting version order, to-only rows follow', () => {
  const from = version('v1', [anchor('api', 'api', sha('1')), anchor('web', 'web', sha('2')), anchor('lib', 'lib', sha('3'))]);
  const to = version('v2', [anchor('web', 'web', sha('9')), anchor('lib', 'lib', sha('3'), { ref: 'refs/tags/v1' }), anchor('api', 'api', sha('1')), anchor('svc', 'svc', sha('4'))]);
  const rows = compareVersions(from, to);
  // api：提交与引用都相同；web：提交不同（取数）；lib：提交相同、引用不同（不取数）；svc：只在目标版本里。
  assert.deepEqual(outline(rows), ['api same -', 'web changed ranged', 'lib changed -', 'svc onlyTo -']);
  // 行里两侧的锚点各是各的；仓名取起始侧的（只在目标版本里的取目标侧的）。
  assert.equal(rows[1].from?.sha, sha('2'));
  assert.equal(rows[1].to?.sha, sha('9'));
  assert.equal(rows[3].from, null);
  assert.equal(rows[3].repoName, 'svc');
  // 反过来比：svc 成了「仅起始版本」，行序仍跟着起始版本。
  assert.deepEqual(outline(compareVersions(to, from)), ['web changed ranged', 'lib changed -', 'api same -', 'svc onlyFrom -']);
  // 两个版本都没有锚点：没有行。
  assert.deepEqual(compareVersions(version('v1', []), version('v2', [])), []);
});

test('a repository unlinked and linked again (same URL, new id) still lines up by URL, whichever side carries the id', () => {
  // 起始版本的锚点已解除关联（repoId null），目标版本里是重新关联后的仓库（新 id）：repoId 对不上，按地址对上；行键取目标锚点的 repoId。
  const fromUnlinked = compareVersions(version('v1', [anchor(null, 'api', sha('1'))]), version('v2', [anchor('r-new', 'api', sha('2'))]));
  assert.deepEqual(outline(fromUnlinked), ['r-new changed ranged']);
  assert.equal(fromUnlinked[0].from?.repoId, null);
  assert.equal(fromUnlinked[0].repoName, 'api');
  // 目标版本的锚点已解除关联（服务端对这一对按 repo_unlinked 记失败，不出站）：行键取起始侧的 repoId。
  const toUnlinked = compareVersions(version('v1', [anchor('r-old', 'api', sha('1'))]), version('v2', [anchor(null, 'api', sha('2'))]));
  assert.deepEqual(outline(toUnlinked), ['r-old changed ranged']);
  // 两侧都没有仓库：行键是 `url:<repoUrl>`。
  const bothUnlinked = compareVersions(version('v1', [anchor(null, 'api', sha('1'))]), version('v2', [anchor(null, 'api', sha('2'))]));
  assert.deepEqual(outline(bothUnlinked), [`url:${U('api')} changed ranged`]);
  // 只在一侧、且没有仓库的锚点，行键同样落到地址上。
  const toOnly = compareVersions(version('v1', []), version('v2', [anchor(null, 'api', sha('1'))]));
  assert.deepEqual(outline(toOnly), [`url:${U('api')} onlyTo -`]);
  // 对上了的行即便提交相同也不取数。
  const sameCommit = compareVersions(version('v1', [anchor(null, 'api', sha('1'))]), version('v2', [anchor('r-new', 'api', sha('1'))]));
  assert.deepEqual(outline(sameCommit), ['r-new same -']);
  // 地址不同、仓库也不同的两个锚点不对齐：各是一行。
  const different = compareVersions(version('v1', [anchor(null, 'api', sha('1'))]), version('v2', [anchor(null, 'web', sha('2'))]));
  assert.deepEqual(outline(different), [`url:${U('api')} onlyFrom -`, `url:${U('web')} onlyTo -`]);
});

test('repoId wins over repoUrl: an anchor already paired by id is never paired again by URL', () => {
  const from = version('v1', [anchor('1', 'one', sha('1'), { url: U('shared') })]);
  // 仓库 1 改过地址（起始在 shared、目标在 moved），新关联的仓库 2 用了它原来的地址：1 仍按 id 对上，2 是「仅目标版本」。
  const to = version('v2', [anchor('1', 'one', sha('2'), { url: U('moved') }), anchor('2', 'two', sha('3'), { url: U('shared') })]);
  assert.deepEqual(outline(compareVersions(from, to)), ['1 changed ranged', '2 onlyTo -']);
  // 目标版本里另有一个仓库的地址恰好等于仓库 1 的地址：带 id 的那个先对上，另一个不会按地址再抢同一个起始锚点。
  const rows = compareVersions(from, version('v2', [anchor('x', 'x', sha('3'), { url: U('shared') }), anchor('1', 'one', sha('4'))]));
  assert.deepEqual(outline(rows), ['1 changed ranged', 'x onlyTo -']);
  assert.equal(rows[0].to?.repoId, '1');
});

test('only rows whose two anchors sit on different commits have a range — the pairs the server fetches', () => {
  const from = version('v1', [anchor('api', 'api', sha('a')), anchor('web', 'web', sha('b')), anchor('lib', 'lib', sha('c'))]);
  const to = version('v2', [anchor('api', 'api', sha('a')), anchor('web', 'web', sha('b'), { ref: 'refs/tags/v1' }), anchor('svc', 'svc', sha('d'))]);
  const rows = compareVersions(from, to);
  // 提交与引用都相同 → 相同；提交相同、引用不同 → 已变化但没有范围；只有一侧有锚点 → 没有范围。
  assert.deepEqual(
    rows.map((row) => [row.kind, row.ranged]),
    [
      ['same', false],
      ['changed', false],
      ['onlyFrom', false],
      ['onlyTo', false],
    ],
  );
  // 只有起始版本有锚点：同样没有有范围的行，调用方不出网。
  assert.equal(compareVersions(from, version('v2', [])).some((row) => row.ranged), false);
});

const commit = (repoId: string | null, name: string, id: string): ChangesetCommit => ({
  sha: sha(id),
  parents: [],
  authorName: 'u',
  authorEmail: 'u@example.com',
  authorTime: 0,
  committerName: 'u',
  committerEmail: 'u@example.com',
  commitTime: 0,
  summary: id,
  repoId,
  repoName: name,
});
const failure = (repoId: string | null, name: string): ChangesetFailed => ({
  repoId,
  repoName: name,
  ref: 'refs/heads/main',
  error: { code: 'remote_auth_required', message: 'remote' },
});

const data: Changeset = {
  versionId: 'v2',
  status: 'ready',
  baseline: { versionId: 'v1', name: 'v1' },
  summary: { commits: 3, files: 2, contributors: 1 },
  // lib 的仓库在取数之后被解除关联：条目里 repoId 为 null，只剩名字。
  commits: [commit('r-api', 'api', '1'), commit('r-api', 'api', '2'), commit(null, 'lib', '3')],
  files: [
    { path: 'a.ts', status: 'modified', repoId: 'r-api', repoName: 'api' },
    { path: 'b.ts', status: 'added', repoId: null, repoName: 'lib' },
  ],
  contributors: [{ name: 'u', email: 'u@example.com', commits: 3 }],
  failed: [failure('r-svc', 'svc')],
  withoutBaseline: [],
  reversed: [{ repoId: null, repoName: 'lib', ref: 'refs/heads/main' }],
  truncated: false,
  computedAt: '2026-11-30T00:00:00+00:00',
};

test('response entries are grouped per repository: by repoId, or by repoName once the repository is unlinked (repoId null)', () => {
  assert.equal(repoGroupKey({ repoId: 'r-api', repoName: 'api' }), 'r-api');
  assert.equal(repoGroupKey({ repoId: null, repoName: 'lib' }), 'lib');
  const index = indexCompareChangeset(data);
  assert.deepEqual([...index.keys()].sort(), ['lib', 'r-api', 'r-svc']);
  assert.deepEqual(index.get('r-api'), { commits: [data.commits[0], data.commits[1]], files: [data.files[0]], reversed: false, failed: null });
  assert.deepEqual(index.get('lib'), { commits: [data.commits[2]], files: [data.files[1]], reversed: true, failed: null });
  // 没取到的仓库只有失败记录，没有清单。
  assert.deepEqual(index.get('r-svc'), { commits: [], files: [], reversed: false, failed: data.failed[0] });
  // 同一个仓库改过名：条目带的是哪个名字都无关，键是 repoId。
  const renamed = indexCompareChangeset({ ...data, commits: [commit('r-api', 'api-renamed', '1')], files: [], reversed: [], failed: [] });
  assert.equal(renamed.get('r-api')?.commits.length, 1);
  assert.equal(renamed.size, 1);
});

/** 以 `target` 为目标锚点的一行（起始侧是一个提交不同的占位锚点）。 */
const rowFor = (target: Anchor): CompareRow =>
  compareVersions(version('v1', [anchor('r-base', target.repoName, sha('0'), { url: target.repoUrl })]), version('v2', [target]))[0];

test('a row finds its group by the target anchor repoId, falling back to the name when the version list is older than the response', () => {
  const index = indexCompareChangeset(data);
  // 列表与响应一致：按目标锚点的 repoId 找。
  assert.equal(compareRowChanges(index, rowFor(anchor('r-api', 'api', sha('1')))), index.get('r-api'));
  // 版本列表比响应旧：列表里 lib 的仓库还在（repoId 'r-lib'），响应里它已解除关联（按名字分组）——按仓名兜底找到。
  assert.equal(compareRowChanges(index, rowFor(anchor('r-lib', 'lib', sha('1')))), index.get('lib'));
  // 目标锚点已解除关联：直接按仓名。
  assert.equal(compareRowChanges(index, rowFor(anchor(null, 'lib', sha('1')))), index.get('lib'));
  // 响应里没有这个仓库：找不到；没有目标锚点的行（仅起始版本）也找不到。
  assert.equal(compareRowChanges(index, rowFor(anchor('r-ghost', 'ghost', sha('1')))), undefined);
  const onlyFrom: CompareRow = { key: 'lib', repoName: 'lib', from: anchor('r-lib', 'lib', sha('0')), to: null, kind: 'onlyFrom', ranged: false };
  assert.equal(compareRowChanges(index, onlyFrom), undefined);
  // 按 repoId 找不到时不拿别的东西顶替：仓名也对不上就是没有。
  const bare = indexCompareChangeset({ ...data, commits: [], files: [], reversed: [] });
  assert.equal(compareRowChanges(bare, rowFor(anchor('r-lib', 'lib', sha('1')))), undefined);
});

test('row result once loaded: fetched (with or without rollback), not fetched, or absent from the response', () => {
  const index = indexCompareChangeset(data);
  assert.deepEqual(compareRowResult(index, rowFor(anchor('r-api', 'api', sha('1')))), {
    state: 'done',
    commits: [data.commits[0], data.commits[1]],
    files: [data.files[0]],
    reversed: false,
  });
  // 回退的仓库：清单照给，带 reversed 标记。
  assert.deepEqual(compareRowResult(index, rowFor(anchor('r-lib', 'lib', sha('1')))), {
    state: 'done',
    commits: [data.commits[2]],
    files: [data.files[1]],
    reversed: true,
  });
  // 没取到：带上行内错误（界面经 configErrorMessage 翻译）。
  assert.deepEqual(compareRowResult(index, rowFor(anchor('r-svc', 'svc', sha('1')))), { state: 'failed', error: data.failed[0].error });
  // 有范围的行在响应里没有：服务端没把它算作可比较的一对。
  assert.deepEqual(compareRowResult(index, rowFor(anchor('r-ghost', 'ghost', sha('1')))), { state: 'missing' });
  // 失败记录缺 error（不该有）：给 null，界面用自己的那句话，不抛。
  const noError = indexCompareChangeset({ ...data, failed: [{ ...failure('r-svc', 'svc'), error: undefined as unknown as ChangesetFailed['error'] }] });
  assert.deepEqual(compareRowResult(noError, rowFor(anchor('r-svc', 'svc', sha('1')))), { state: 'failed', error: null });
  // 不取数的行没有结论（相同 / 只在一侧 / 提交相同）：不会被当成「没取到」，哪怕它的仓库恰好在响应里。
  const onlyFrom: CompareRow = { key: 'api', repoName: 'api', from: anchor('r-api', 'api', sha('0')), to: null, kind: 'onlyFrom', ranged: false };
  const sameCommit: CompareRow = { key: 'r-api', repoName: 'api', from: anchor('r-api', 'api', sha('1')), to: anchor('r-api', 'api', sha('1')), kind: 'same', ranged: false };
  assert.equal(compareRowResult(index, onlyFrom), null);
  assert.equal(compareRowResult(index, sameCommit), null);
});

test('what follows the tag in the difference column: counts once fetched, not fetched, same commit, or nothing', () => {
  const index = indexCompareChangeset(data);
  const pair = (target: Anchor, base: string = sha('0')): CompareRow =>
    compareVersions(version('v1', [anchor('r-base', target.repoName, base, { url: target.repoUrl })]), version('v2', [target]))[0];
  // 加载中（还没有结论）：只有标签——修前不取数的行会被当成「没取到」。
  const fetched = pair(anchor('r-api', 'api', sha('1')));
  assert.equal(compareRowNote(fetched, null), null);
  assert.deepEqual(compareRowNote(fetched, compareRowResult(index, fetched)), { kind: 'counts', commits: 2, files: 1 });
  // 没取到 / 响应里没有：标注「未取到」。
  const failed = pair(anchor('r-svc', 'svc', sha('1')));
  assert.deepEqual(compareRowNote(failed, compareRowResult(index, failed)), { kind: 'notFetched' });
  const missing = pair(anchor('r-ghost', 'ghost', sha('1')));
  assert.deepEqual(compareRowNote(missing, compareRowResult(index, missing)), { kind: 'notFetched' });
  // 两端都在、提交相同、只有引用不同：点明提交相同。
  const sameCommit = compareVersions(version('v1', [anchor('api', 'api', sha('a'))]), version('v2', [anchor('api', 'api', sha('a'), { ref: 'refs/tags/v1' })]))[0];
  assert.deepEqual(compareRowNote(sameCommit, compareRowResult(index, sameCommit)), { kind: 'sameCommit' });
  // 相同 / 仅在一侧：只有标签，哪怕响应里恰好有这个仓库的数据。
  const same = pair(anchor('r-api', 'api', sha('1')), sha('1'));
  assert.equal(same.kind, 'same');
  assert.equal(compareRowNote(same, compareRowResult(index, same)), null);
  const from = version('v1', [anchor('r-api', 'api', sha('0'))]);
  const to = version('v2', [anchor('r-api', 'api', sha('1')), anchor('r-svc', 'svc', sha('2'))]);
  const rows = compareVersions(from, to);
  assert.deepEqual(
    rows.map((row) => [row.kind, compareRowNote(row, compareRowResult(index, row))]),
    [
      ['changed', { kind: 'counts', commits: 2, files: 1 }],
      ['onlyTo', null],
    ],
  );
});

test('only a single ranged row is expanded by default', () => {
  const from = version('v1', [anchor('api', 'api', sha('a')), anchor('web', 'web', sha('b')), anchor('lib', 'lib', sha('c'))]);
  // 两个仓库都有范围：都不展开，由用户自己点。
  assert.deepEqual(defaultExpandedRows(compareVersions(from, version('v2', [anchor('api', 'api', sha('x')), anchor('web', 'web', sha('y'))]))), new Set());
  // 只有一个有范围的行（另一个提交相同）：默认展开它。
  const rows = compareVersions(from, version('v2', [anchor('api', 'api', sha('x')), anchor('web', 'web', sha('b'))]));
  assert.deepEqual([...defaultExpandedRows(rows)], ['api']);
  // 没有有范围的行：没有可展开的。
  assert.deepEqual(defaultExpandedRows(compareVersions(from, version('v2', [anchor('api', 'api', sha('a'))]))), new Set());
  assert.deepEqual(defaultExpandedRows([]), new Set());
});

test('a row expands only while its changes are loading or once they arrived: a row that was not fetched never expands', () => {
  const index = indexCompareChangeset(data);
  // api 取到；lib 回退着取到（在索引里按名字分组）；svc 没取到；ghost 在响应里没有；same 提交相同、只有引用不同（不取数）。
  const [api, lib, svc, ghost, same] = compareVersions(
    version('v1', [
      anchor('r-api', 'api', sha('0')),
      anchor('r-lib', 'lib', sha('0')),
      anchor('r-svc', 'svc', sha('0')),
      anchor('r-ghost', 'ghost', sha('0')),
      anchor('r-same', 'same', sha('1')),
    ]),
    version('v2', [
      anchor('r-api', 'api', sha('1')),
      anchor('r-lib', 'lib', sha('1')),
      anchor('r-svc', 'svc', sha('1')),
      anchor('r-ghost', 'ghost', sha('1')),
      anchor('r-same', 'same', sha('1'), { ref: 'refs/tags/v1' }),
    ]),
  );
  assert.deepEqual(
    [api, lib, svc, ghost, same].map((row) => [row.kind, row.ranged]),
    [
      ['changed', true],
      ['changed', true],
      ['changed', true],
      ['changed', true],
      ['changed', false],
    ],
  );
  const expanded = new Set([api.key, lib.key, svc.key, ghost.key, same.key]);
  // 取数在途：有范围的行能展开（看加载态），用户展开过的就开着。
  for (const row of [api, lib, svc, ghost]) {
    assert.equal(compareRowExpandable(row, null, true), true, `${row.key} 在途可展开`);
    assert.equal(compareRowOpen(row, null, true, expanded), true, `${row.key} 在途开着`);
    assert.equal(compareRowOpen(row, null, true, new Set()), false, `${row.key} 没展开过`);
  }
  // 整单失败（不在途、没有结论）：没有可看的，不可展开。
  assert.equal(compareRowExpandable(api, null, false), false);
  assert.equal(compareRowOpen(api, null, false, expanded), false);
  // 取到了：可展开。
  for (const row of [api, lib]) {
    const done = compareRowResult(index, row);
    assert.equal(done?.state, 'done');
    assert.equal(compareRowExpandable(row, done, false), true, `${row.key} 取到可展开`);
    assert.equal(compareRowOpen(row, done, false, expanded), true, `${row.key} 取到后展开区还开着`);
    assert.equal(compareRowOpen(row, done, false, new Set()), false, `${row.key} 没展开过`);
  }
  // 没取到（响应里有失败记录）与响应里没有：不可展开；展开着的这时候自己收起——原因与重试在表上方的提示里。
  for (const [row, state] of [
    [svc, 'failed'],
    [ghost, 'missing'],
  ] as const) {
    const result = compareRowResult(index, row);
    assert.equal(result?.state, state);
    assert.equal(compareRowExpandable(row, result, false), false, `${row.key} 没取到不可展开`);
    assert.equal(compareRowOpen(row, result, false, expanded), false, `${row.key} 没取到时展开区收起`);
    assert.equal(compareRowOpen(row, result, true, expanded), true, `${row.key} 重试在途又能看了`);
  }
  // 不取数的行（提交相同 / 只在一侧）任何时候都不可展开，哪怕它在展开集合里。
  const onlyFrom = compareVersions(version('v1', [anchor('r-x', 'x', sha('0'))]), version('v2', []))[0];
  assert.equal(onlyFrom.kind, 'onlyFrom');
  for (const row of [same, onlyFrom]) {
    const result = compareRowResult(index, row);
    assert.equal(result, null);
    assert.equal(compareRowExpandable(row, result, true), false, `${row.key} 不取数`);
    assert.equal(compareRowOpen(row, result, true, expanded), false, `${row.key} 不取数`);
  }
});

test('the range key follows the commits being compared: it moves when an anchor moves, not when rows that fetch nothing change', () => {
  const from = version('v1', [anchor('api', 'api', sha('a')), anchor('web', 'web', sha('b'))]);
  const before = compareRangeKey(compareVersions(from, version('v2', [anchor('api', 'api', sha('x')), anchor('web', 'web', sha('b'))])));
  // 加一行「仅目标版本」、或改一个不取数的行的引用：比的范围没变。
  const same = compareVersions(
    from,
    version('v2', [anchor('api', 'api', sha('x')), anchor('web', 'web', sha('b'), { ref: 'refs/tags/v1' }), anchor('lib', 'lib', sha('z'))]),
  );
  assert.equal(compareRangeKey(same), before);
  // 目标锚点随同步前移、多了一个有范围的行、或一个都没有：范围变了。
  const moved = compareRangeKey(compareVersions(from, version('v2', [anchor('api', 'api', sha('y')), anchor('web', 'web', sha('b'))])));
  const wider = compareRangeKey(compareVersions(from, version('v2', [anchor('api', 'api', sha('x')), anchor('web', 'web', sha('w'))])));
  const none = compareRangeKey(compareVersions(from, version('v2', [anchor('api', 'api', sha('a')), anchor('web', 'web', sha('b'))])));
  assert.notEqual(moved, before);
  assert.notEqual(wider, before);
  assert.notEqual(none, before);
  assert.equal(none, compareRangeKey([]));
});

test('the response is normalised at the boundary: legacy server, non-array lists, repoId that is not a string, totals that are not numbers', () => {
  const { reversed: _reversed, ...legacy } = data;
  // 旧服务端不带 reversed：按空清单，其余原样。
  assert.deepEqual(normalizeChangeset(legacy).reversed, []);
  assert.deepEqual(normalizeChangeset(data), data);
  const broken = normalizeChangeset({
    versionId: 'v2',
    status: 'ready',
    summary: { commits: Number.NaN, files: '3', contributors: 2 },
    commits: [commit('', 'api', '1'), commit(7 as unknown as string, 'web', '2'), null, 'x'],
    files: 'nope',
    failed: [failure(undefined as unknown as string, 'svc')],
    truncated: 'yes',
  } as unknown as Partial<Changeset>);
  // 不是数组的清单按空清单；不是对象的条目丢弃；repoId 只认非空字符串（'' 与数字都算仓库已解除关联）。
  assert.deepEqual(
    broken.commits.map((item) => [item.repoId, item.repoName]),
    [
      [null, 'api'],
      [null, 'web'],
    ],
  );
  assert.deepEqual(broken.files, []);
  assert.deepEqual(broken.failed.map((item) => item.repoId), [null]);
  assert.deepEqual(broken.summary, { commits: 0, files: 0, contributors: 2 });
  assert.equal(broken.truncated, false);
  assert.equal(broken.baseline, null);
  assert.deepEqual(broken.reversed, []);
  // 没有响应体、认不出的状态：全部按空 / unavailable，不抛。
  const empty = {
    versionId: '',
    status: 'unavailable',
    baseline: null,
    summary: { commits: 0, files: 0, contributors: 0 },
    commits: [],
    files: [],
    contributors: [],
    failed: [],
    withoutBaseline: [],
    reversed: [],
    truncated: false,
    computedAt: null,
  };
  assert.deepEqual(normalizeChangeset(undefined), empty);
  assert.deepEqual(normalizeChangeset(null), empty);
  assert.equal(normalizeChangeset({ versionId: 'v2', status: 'paused' as Changeset['status'] }).status, 'unavailable');
});

const LANGUAGES = ['zh', 'en'] as const;
const CJK = /[一-鿿]/;

test('the compare copy is symmetric in zh / en and carries its variables', () => {
  const texts = ['total', 'commits', 'files', 'contributors', 'loading', 'loadFailed', 'unavailable', 'truncated', 'sameCommit', 'notFetched', 'reversed', 'reversedNote', 'noChanges'] as const;
  for (const language of LANGUAGES) {
    const t = versionsCopy(language).compare;
    for (const key of texts) {
      const text: string = t[key];
      assert.equal(typeof text, 'string', `${language} compare.${key} 不是字符串`);
      assert.ok(text.trim().length > 0, `${language} compare.${key} 为空`);
      assert.equal(CJK.test(text), language === 'zh', `${language} compare.${key} 的语言不对`);
    }
    assert.ok(t.expand('api').includes('api'), `${language} expand 带上仓库名`);
    for (const [commits, files] of [
      [12, 34],
      [1, 1],
    ]) {
      const counts = t.counts(commits, files);
      assert.ok(counts.includes(String(commits)) && counts.includes(String(files)), `${language} counts(${commits}, ${files}) 带上两个数`);
    }
    assert.ok(t.partial(2).includes('2'), `${language} partial 带上个数`);
    assert.equal(t.failedLine('api · main', ''), 'api · main');
    assert.ok(t.failedLine('api · main', 'why').endsWith('why'), `${language} failedLine 接上原因`);
  }
  const en = versionsCopy('en').compare;
  // 英文按个数变形，单复数不折叠成同一句。
  assert.notEqual(en.counts(1, 1), en.counts(2, 2));
  assert.notEqual(en.partial(1), en.partial(2));
});
