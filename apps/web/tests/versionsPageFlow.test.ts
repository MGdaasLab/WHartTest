/**
 * 版本控制页（pages/project/versions）的流程逻辑，以纯函数 / 纯数据为对象：
 * - 保存失败后的处置（planSaveFailure）：409 弹窗保持打开 + 立刻重拉列表；404 repo_not_found 同 409（已填内容不丢）；
 *   404 version_not_found 关闭弹窗 + 重拉 + 提示；其它只显示原因。新建 / 编辑、锁定核对与确认框承接的行内动作共用一个决定点——
 *   这个事实由 tests/test_project_layer_current_project_sync.py 的结构用例锁（每个发起处只有一处调用），node 用例不再声称它。
 * - 版本动作的落点与状态流转（ROW_ACTIONS / rowActionsFor / canRun / ACTION_API）：行内给出「详情」、同步、推进动作与归档 / 删除
 *   （同步直接执行、归档 / 删除经确认框，详情弹窗不放写操作）、只读用户只剩「详情」；每种状态给出哪些动作、动作调哪个接口；表外的状态（含原型上的键）没有动作。
 * - 行内动作成功后的焦点落点（focusRowAfterRemoval，VersionsPage.focus.ts）：触发行被删掉后落到原位置之后的行（没有就之前的行），
 *   列表空了返回 null（页面把焦点落到页头「刷新」）。
 * - 弹窗锚点表的行（anchorRows / detachedAnchors，VersionsPage.formRows.ts）：404 repo_not_found 之后仓库列表重取到货，已不在列表里的
 *   锚点仓库的行不再保留；编辑时撞过一次之后版本打开那一刻的锚点快照一并核对，前一次移出的行不会在下一次 404 后复活；
 *   快照里 repoId 为 null 的锚点（并发解除关联的残留）既不进表也不被点名。行只认仓库列表：重取的引用解析里多出来的仓库不出行。
 * - 「当前提交」列取所选引用在解析结果里的 SHA（refSha）：改选分支 / 标签后跟着变，解析规则与服务端一致；没有的引用不回退到默认分支；
 *   与提交用同一个引用名——已有标签锚点不改引用时按完整标签名取，不落到同名分支上。
 * - 编辑保存撞 409 version_stale（打开之后被别人改过）：按 kind 'stale' 处置——弹窗保持打开、列表立刻重拉，弹窗给「载入最新内容」与「保留我的修改」。
 * - 悄悄换基线的唯一情形（baselineIntact / saveRev）：列表重拉到货的最新版本恰好等于「打开那一刻去掉已解除关联的锚点」时保存带它的 rev，
 *   其余差异都交给 409 的提示；编辑保存的请求体只带这次真正要写的字段（editPayload）：名称 / 备注没改就不发，锚点的规则不变，rev 总是带。
 * - 「引用」列的自定义下拉（WHTEST-1097，规则在零依赖的 VersionsPage.refOptions.ts）：点箭头列出全部分支 / 标签，
 *   当前输入值不参与过滤（原生 datalist 的毛病：框里是 main 时只列得出 main）；只有真的在输入时才按包含关系过滤；
 *   两种都有才出分组标题；弹层优先向下、下方放不下翻到上方，并夹在视口内。
 * - 「锚点」列的自定义提交下拉（WHTEST-1110，规则在零依赖的 VersionsPage.commitOptions.ts）：第一项是「保持当前锚点」/「分支最新提交」，
 *   其后是「分支最新提交 <sha>」与已取到的提交（同 SHA 只留一次）；滚到清单底部不足一档才按 nextOffset 追加下一页，
 *   在途 / 失败 / 这一页已经请求过都不重复发（原生 select 的「更早的提交…」选中后必然关闭，追加的一页要重新打开才看得到）。
 * 组件只渲染这些结论，绝不自动写入（任何 PUT 都只由用户点「保存」触发）；弹窗、Toast 与列表重拉的接线在仓外浏览器冒烟里验，
 * 「没有自动再存的 effect」「保留我的修改」「状态冲突分支」「重试」由 tests/test_project_layer_current_project_sync.py 的结构用例锁。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  ACTION_API,
  ROW_ACTIONS,
  canRun,
  rowActions,
  rowActionsFor,
} from '../src/pages/project/versions/VersionsPage.actions.ts';
import { focusRowAfterRemoval } from '../src/pages/project/versions/VersionsPage.focus.ts';
import { anchorRows, baselineIntact, detachedAnchors, editPayload, refSha, sameAnchors, saveRev, shaAfterRefInput } from '../src/pages/project/versions/VersionsPage.formRows.ts';
import { planSaveFailure } from '../src/pages/project/versions/VersionsPage.saveFailure.ts';
import { REF_MAX_LENGTH, clampRefInput, refOptions, showRefGroupHeads } from '../src/pages/project/versions/VersionsPage.refOptions.ts';
import {
  COMMIT_MENU_LOAD_MORE_GAP,
  commitPickOptions,
  menuWantsMore,
  type CommitPickLabels,
} from '../src/pages/project/versions/VersionsPage.commitOptions.ts';
import type { Version, VersionStatus } from '../src/pages/project/shared/types.ts';

const httpError = (status: number, code?: string) => ({ status, code, message: code ? `${code} (${status})` : `HTTP ${status}` });
/** 动作名的副本（deepEqual 比较用；与下方锚点表行 id 的 ids 区分）。 */
const names = (actions: readonly string[]) => actions.slice();

test('409 keeps the dialog open and refetches the list at once, whatever the conflict code', () => {
  for (const code of ['version_state_conflict', 'repo_address_changed', 'version_name_conflict', 'sync_in_progress', 'repo_in_use']) {
    const plan = planSaveFailure(httpError(409, code));
    assert.deepEqual(plan, { kind: 'conflict', closeDialog: false, refetch: true, notice: 'dialog' }, code);
  }
  // 没有码的 409 同样是冲突。
  assert.equal(planSaveFailure(httpError(409)).kind, 'conflict');
});

test('404 repo_not_found (a repository in the anchors was unlinked) is handled like a conflict: dialog stays, list refetched at once', () => {
  // 已填的版本号、备注、锚点选择不丢：原因落在锚点字段下、仓库列表在弹窗里重取（弹窗按 code 做，这里只锁分类）。
  assert.deepEqual(planSaveFailure(httpError(404, 'repo_not_found')), { kind: 'conflict', closeDialog: false, refetch: true, notice: 'dialog' });
});

test('404 version_not_found (the version itself is gone) closes the dialog, refetches the list and raises a readable notice', () => {
  assert.deepEqual(planSaveFailure(httpError(404, 'version_not_found')), { kind: 'gone', closeDialog: true, refetch: true, notice: 'toast' });
});

test('any other failure only shows the reason in the dialog: it stays open, list untouched', () => {
  // 不确定什么不在了的 404（没有码、project_not_found、不认识的码）也在这里：不替用户丢掉已填内容，也不重拉。
  const others: unknown[] = [
    httpError(400, 'project_config_invalid'),
    httpError(400, 'version_anchors_unresolved'),
    httpError(401, 'unauthenticated'),
    httpError(403, 'permission_denied'),
    httpError(404),
    httpError(404, 'project_not_found'),
    httpError(404, 'something_else'),
    httpError(502, 'remote_unreachable'),
    httpError(503, 'project_config_unavailable'),
    { message: '请填写版本号' },
    new TypeError('Failed to fetch'),
    undefined,
  ];
  for (const error of others) {
    assert.deepEqual(
      planSaveFailure(error),
      { kind: 'other', closeDialog: false, refetch: false, notice: 'dialog' },
      String(error),
    );
  }
});

test('row actions per status offer details, sync, the forward moves, archive and delete (§8.5)', () => {
  // 行内：进行中 = 详情 · 编辑 · 同步 · 锁定 · 归档 · 删除（同步在锁定前——先同步再锁定）；
  // 已锁定 = 详情 · 解锁 · 发布 · 归档 · 删除；已发布 = 详情 · 归档 · 删除；已归档 = 详情 · 删除（已归档不再归档、也不能同步）。
  assert.deepEqual(rowActions('active'), ['detail', 'edit', 'sync', 'lock', 'archive', 'delete']);
  assert.deepEqual(rowActions('locked'), ['detail', 'unlock', 'release', 'archive', 'delete']);
  assert.deepEqual(rowActions('released'), ['detail', 'archive', 'delete']);
  assert.deepEqual(rowActions('archived'), ['detail', 'delete']);

  // 同步只对进行中版本开放（先同步再锁定）
  assert.equal(canRun('sync', 'active'), true);
  for (const status of ['locked', 'released', 'archived'] as const) {
    assert.equal(canRun('sync', status), false, status);
  }
  // 进行中 → 锁定 → 已锁定 → 解锁 → 进行中
  assert.equal(canRun('lock', 'active'), true);
  assert.equal(canRun('lock', 'locked'), false, '已锁定不能再锁定');
  assert.equal(canRun('unlock', 'locked'), true);
  assert.equal(canRun('unlock', 'active'), false, '进行中不能解锁');
  assert.equal(canRun('unlock', 'released'), false, '已发布不能解锁');
  // 已锁定 → 发布 → 已发布
  assert.equal(canRun('release', 'locked'), true);
  assert.equal(canRun('release', 'released'), false);
  assert.equal(canRun('release', 'active'), false, '进行中不能直接发布');
  // → 归档 → 已归档（已归档不再归档）：归档在行内给出
  assert.equal(canRun('archive', 'active'), true);
  assert.equal(canRun('archive', 'locked'), true);
  assert.equal(canRun('archive', 'released'), true);
  assert.equal(canRun('archive', 'archived'), false);
  // 删除对每种状态可用
  for (const status of ['active', 'locked', 'released', 'archived'] as const) {
    assert.equal(canRun('delete', status), true, status);
  }
  // 编辑与同步只在进行中
  assert.equal(rowActions('active').includes('edit'), true);
  for (const status of ['locked', 'released', 'archived'] as const) {
    assert.equal(rowActions(status).includes('edit'), false, status);
    assert.equal(rowActions(status).includes('sync'), false, status);
  }
});

test('read-only users keep only the details button in the row', () => {
  // 只读用户有操作列但只有「详情」（能看详情与对比、能切换当前版本）；有 project.version.manage 才给写动作。
  for (const status of ['active', 'locked', 'released', 'archived'] as const) {
    assert.deepEqual(names(rowActionsFor(status, false)), ['detail'], status);
    assert.deepEqual(names(rowActionsFor(status, true)), names(rowActions(status)), status);
  }
  // 表外的状态：只读与可写都没有按钮。
  assert.deepEqual(names(rowActionsFor('paused' as VersionStatus, true)), []);
});

test('every version action maps onto the one API method that performs it', () => {
  assert.deepEqual(ACTION_API, {
    sync: 'syncVersion',
    lock: 'lockVersion',
    unlock: 'unlockVersion',
    release: 'releaseVersion',
    archive: 'archiveVersion',
    delete: 'deleteVersion',
  });
  // 行内表覆盖全部走接口的动作，没有孤儿条目（详情 / 编辑不走接口，只打开弹窗）。
  const offered = new Set(['active', 'locked', 'released', 'archived'].flatMap((status) => [...rowActions(status)]));
  assert.deepEqual(
    [...offered].filter((action) => action !== 'detail' && action !== 'edit').sort(),
    Object.keys(ACTION_API).sort(),
  );
});

/* ---------- 行内动作成功后的焦点落点（VersionsPage.focus.ts；DOM 聚焦在 VersionsPage.tsx）---------- */

test('after a row action removed its row, focus lands on the next row that is still in the list', () => {
  // 只删了触发行：它原位置的下一行就是落在原位的行。
  const before = [{ id: 'v1' }, { id: 'v2' }, { id: 'v3' }];
  assert.equal(focusRowAfterRemoval(before, 'v2', [{ id: 'v1' }, { id: 'v3' }]), 'v3');
  // 重拉前后别的行也有进出：原位置之后的行都不在了 → 落到上一行。
  assert.equal(focusRowAfterRemoval(before, 'v2', [{ id: 'v1' }, { id: 'v4' }]), 'v1');
  // 触发行是最后一行：落到上一行。
  assert.equal(focusRowAfterRemoval(before, 'v3', [{ id: 'v1' }, { id: 'v2' }]), 'v2');
  // 只剩一行也照删（删的是唯一一行）：上一行也没有 → null，页面把焦点落到页头「刷新」。
  assert.equal(focusRowAfterRemoval([{ id: 'v1' }], 'v1', []), null);
  // 列表空了 → null。
  assert.equal(focusRowAfterRemoval(before, 'v1', []), null);
  // 触发行从不在动作前的列表里（不该发生的调用）：不猜位置 → null。
  assert.equal(focusRowAfterRemoval(before, 'v9', [{ id: 'v1' }]), null);
});

test('the detail dialog has no archive or delete entry: the writes live in the row, the confirm is mounted by the page', () => {
  // 归档 / 删除挪到列表操作列后，详情弹窗只读：页脚只有「复制全部」与复制反馈，源码里不再有页脚动作表、
  // 也不再自带确认框（全页唯一一份 VersionActionConfirm 由 VersionsPage.tsx 挂载）。
  const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
  const dialogs = fs.readFileSync(path.join(webSrc, 'pages/project/versions/VersionsPage.dialogs.tsx'), 'utf8');
  assert.equal(dialogs.includes('footerActions'), false, '详情弹窗不再按表渲染页脚动作');
  assert.equal(dialogs.includes('detailFooterActions'), false);
  assert.equal(dialogs.includes('DetailFooterAction'), false);
  assert.equal(dialogs.includes('VersionActionConfirm'), false, '详情弹窗不再自带确认框');
});

test('a status outside the table offers no action instead of breaking the table', () => {
  // 服务端新增状态或脏数据：这一行照常渲染、详情照常打开，只是行内没有按钮（表格直接 rowActions(status).map，undefined 会抛 TypeError）。
  // 原型上的成员（constructor / __proto__ / toString …）同样不是数组：查表只认表里的自有键。
  const outside = ['paused', 'future_state', '', 'ACTIVE', 'constructor', '__proto__', 'toString', 'hasOwnProperty', 'valueOf', 'isPrototypeOf'];
  for (const status of outside) {
    assert.deepEqual(rowActions(status as VersionStatus), [], status);
    assert.equal(canRun('delete', status as VersionStatus), false, status);
    // 只读用户同样没有按钮（rowActionsFor 经 rowActions）。
    assert.deepEqual(rowActionsFor(status as VersionStatus, true), [], status);
  }
});

const repo = (id: string) => ({ id, name: id, url: `https://git.example/${id}.git` });
const anchor = (repoId: string) => ({ repoId, repoName: repoId, repoUrl: `https://git.example/${repoId}.git`, ref: 'refs/heads/main' });
const picked = (...ids: string[]) => ids.map((id) => ({ repoId: id, repoName: id }));
const ids = (rows: { id: string }[]) => rows.map((row) => row.id);

test('after a 404 repo_not_found the rows of the unlinked anchored repositories are not kept any more', () => {
  const anchors = [anchor('alpha'), anchor('delta')];
  const list = [repo('alpha'), repo('beta')];
  // 404 之前：列表到货后 delta 已不在列表里，但它是版本打开那一刻已锚定的仓库——行保留、排在列表之后，由保存时的服务端校验报出来。
  assert.deepEqual(ids(anchorRows({ repos: list, anchors, detached: [] })), ['alpha', 'beta', 'delta']);
  // 404 之后：delta 被确认解除关联，它的行不再保留（再保存时提交的锚点也就不含它）。
  assert.deepEqual(ids(anchorRows({ repos: list, anchors, detached: picked('delta') })), ['alpha', 'beta']);
  // 列表没到货（在途 / 整单失败）：表里就是版本已有的锚点（保存按钮禁用），这时还没有可确认的结论，不摘除。
  assert.deepEqual(ids(anchorRows({ repos: null, anchors, detached: [] })), ['alpha', 'delta']);
  // 新建：没有已锚定的仓库，行只来自列表（与编辑同一张函数）。
  assert.deepEqual(ids(anchorRows({ repos: list, anchors: null, detached: [] })), ['alpha', 'beta']);
});

test('which anchored repositories are unlinked is decided by the refetched list, never before it arrives', () => {
  const list = [repo('alpha'), repo('beta')];
  // 提交那一刻勾选的锚点里，重取到的列表已经没有的仓库就是被解除关联的（新建与编辑同一条规则）。
  assert.deepEqual(detachedAnchors(picked('alpha', 'delta'), list), picked('delta'));
  assert.deepEqual(detachedAnchors(picked('beta', 'delta'), list), picked('delta'));
  // 全都还在列表里：什么都没移除。
  assert.deepEqual(detachedAnchors(picked('alpha', 'beta'), list), []);
  // 列表没到货不下结论；没撞过 404（没有记下提交）也没有要移除的选择。
  assert.deepEqual(detachedAnchors(picked('alpha', 'delta'), null), []);
  assert.deepEqual(detachedAnchors(null, list), []);
});

test('in the edit dialog a row removed by an earlier 404 does not come back on a later one: after a 404 the open-time snapshot is not trusted', () => {
  // 版本打开那一刻锚点 = alpha、delta、epsilon；两次保存之间各自有一个仓库被解除关联（人尺度的间隔，不是毫秒竞态）。
  const anchors = [anchor('alpha'), anchor('delta'), anchor('epsilon')];
  // 第一次：delta 已解除关联 → 保存带上三个 → 404 → 重取（列表里没有 delta）→ delta 的行移出、点名 delta。
  const round1 = detachedAnchors(picked('alpha', 'delta', 'epsilon'), [repo('alpha'), repo('beta'), repo('epsilon')], anchors);
  assert.deepEqual(round1, picked('delta'));
  // 第二次：epsilon 也被解除关联 → 不改再存带上 [alpha, epsilon] → 又 404 → 重取（列表里没有 delta、epsilon）。
  const list2 = [repo('alpha'), repo('beta')];
  const round2 = detachedAnchors(picked('alpha', 'epsilon'), list2, anchors);
  // 第一次移出的 delta 不回来（只看这一次提交的话，delta 靠打开那一刻的快照补回表里、保持勾选，再存又带上它——来回摆），
  // 原因把历次被移出的仓库都点名。
  assert.deepEqual(round2, picked('delta', 'epsilon'));
  assert.deepEqual(ids(anchorRows({ repos: list2, anchors, detached: round2 })), ['alpha', 'beta']);
  // 撞过一次 404 之后快照不再可信：快照里已不在列表里的锚点一律算解除关联——第一次 404 之前就被用户取消勾选（不在提交里）的也一样，
  // 不给一条已解除关联的仓库留着行。新建方向没有快照：仍只看提交。
  assert.deepEqual(detachedAnchors(picked('alpha'), list2, [anchor('alpha'), anchor('delta')]), picked('delta'));
  assert.deepEqual(detachedAnchors(picked('alpha', 'epsilon'), list2, null), picked('epsilon'));
});

test('an anchor whose repository is gone (repoId null) is neither a row nor named as unlinked by a later 404', () => {
  // 进行中版本的锚点恒有 repoId（§2.3）；并发解除关联的残留会以 repoId: null 输出。它没有仓库可对：不进编辑表，
  // 也不被 404 之后的原因点名——点名按 repoId 对上要移出的行，null 对不上任何行，算进去就是把「没有仓库」当成一个被解除关联的仓库。
  const dangling = { repoId: null, repoName: 'delta', repoUrl: 'https://git.example/delta.git', ref: 'refs/heads/main' };
  const anchors = [anchor('alpha'), dangling];
  const list = [repo('alpha'), repo('beta')];
  // alpha 还在列表里、delta 没有仓库可核对：没有要移出的行。
  assert.deepEqual(detachedAnchors(picked('alpha'), list, anchors), []);
  // 编辑表的行同样跳过它：列表到货后只有列表里的仓库，列表没到货时只有有仓库的锚点。
  assert.deepEqual(ids(anchorRows({ repos: list, anchors, detached: [] })), ['alpha', 'beta']);
  assert.deepEqual(ids(anchorRows({ repos: null, anchors, detached: [] })), ['alpha']);
});

/* ---------- 第四轮守护（WHTEST-553 / 554 / 555）---------- */

test('409 version_stale (the version was changed by someone else since the dialog opened) keeps the dialog open, refetches at once and offers reloading the latest content', () => {
  // 编辑保存带了打开那一刻的 rev，服务端发现库里已经不是它：后保存的一方不能静默覆盖先保存的。与「状态不允许」分开——
  // 弹窗按 kind 给「载入最新内容」与「保留我的修改」（覆盖只能是后者这个显式动作）；已填内容在用户点之前不动，也绝不自动再存。
  assert.deepEqual(planSaveFailure(httpError(409, 'version_stale')), { kind: 'stale', closeDialog: false, refetch: true, notice: 'dialog' });
  // 只认 409：同码的其它状态不是这个结论。
  assert.equal(planSaveFailure(httpError(400, 'version_stale')).kind, 'other');
});

test('a repository the refetched refs still carry but the refetched list does not is not a row either: rows come from the list only', () => {
  // 404 之后 load() 并行重取仓库列表与引用解析：列表已经没有 delta（已解除关联），而解析结果（另一次请求）还带着它——
  // 修前 anchorRows 会按解析结果把 delta 补回表里、按打开那一刻的快照保持勾选，再存又 404。行只认仓库列表这一个事实源。
  const anchors = [anchor('alpha'), anchor('delta')];
  const list = [repo('alpha'), repo('beta')];
  // 撞过 404（delta 在 detached 里）与还没撞过（只凭打开那一刻的快照）两种情形下，表都只按列表与快照出行（anchorRows 不收解析结果）。
  assert.deepEqual(ids(anchorRows({ repos: list, anchors, detached: picked('delta') })), ['alpha', 'beta']);
  assert.deepEqual(ids(anchorRows({ repos: list, anchors, detached: [] })), ['alpha', 'beta', 'delta']);
  // 新建方向没有快照：行只来自列表（打开期间新关联的仓库等列表重取到了再出现）。
  assert.deepEqual(ids(anchorRows({ repos: list, anchors: null, detached: [] })), ['alpha', 'beta']);
});

const tips = (rows: [string, string][]) => rows.map(([ref, sha]) => ({ ref, sha }));
const A = 'a'.repeat(40);
const B = 'b'.repeat(40);
const C = 'c'.repeat(40);

test('the current-commit column follows the selected ref: its SHA from the ref resolution, not the default branch one', () => {
  // WHTEST-555：解析结果的 sha 是默认分支的；改选别的分支 / 标签后，「当前提交」要跟着变成所选引用的 SHA。
  const row = { repoId: 'web', repoName: 'web', ref: 'refs/heads/main', sha: A, ok: true, error: null, defaultBranch: 'main', headSha: A, branches: ['develop', 'main'], tags: ['v1', 'v2'], truncated: false, commits: tips([['refs/heads/develop', B], ['refs/heads/main', A], ['refs/tags/v1', A], ['refs/tags/v2', C]]) };
  assert.equal(refSha(row, 'main'), A);
  assert.equal(refSha(row, 'develop'), B, '改选分支后跟着变');
  assert.equal(refSha(row, 'refs/heads/develop'), B, '完整分支名同样对得上');
  assert.equal(refSha(row, 'v2'), C, '标签按 commits 里的（剥离后的）提交');
  assert.equal(refSha(row, 'refs/tags/v2'), C);
  assert.equal(refSha(row, '  develop '), B, '两端空白不计');
  // 解析规则与服务端 _ref_input / Advertisement.resolve 一致：短名先分支后标签；refs/heads/x 与短名 x 同一规则（分支没有就看标签）；
  // 其它 refs/* 服务端判 invalid_ref，这里也不给值。
  const both = { ...row, commits: tips([['refs/heads/same', A], ['refs/tags/same', C]]) };
  assert.equal(refSha(both, 'same'), A, '同名分支与标签并存时取分支');
  assert.equal(refSha(both, 'refs/tags/same'), C);
  const tagOnly = { ...row, commits: tips([['refs/tags/only', B]]) };
  assert.equal(refSha(tagOnly, 'refs/heads/only'), B);
  assert.equal(refSha(row, 'refs/pull/1/head'), null);
  // 解析结果里没有的引用（手输的、不存在的、超出建议上限的）、结果没到货、空值：无值可填，不回退到默认分支的 SHA。
  assert.equal(refSha(row, 'feature'), null);
  assert.equal(refSha(row, ''), null);
  assert.equal(refSha(undefined, 'main'), null);
  assert.equal(refSha({ ...row, commits: [] }, 'main'), null);
  // 旧服务端的解析结果没有 commits 字段：同样不回退。
  const { commits: _omitted, ...legacy } = row;
  assert.equal(refSha(legacy, 'main'), null);
});

/* 弹窗里「引用框显示什么、提交什么」的两条一行规则（dialogs.tsx 的 defaultDraft / resolveRef；组件是闭包，node 里驱动不了，
   接线由 tests/test_project_layer_current_project_sync.py 锁 `refSha(row, resolveRef(repo))`）。 */
const refLabelOf = (ref: string) => ref.replace(/^refs\/(?:heads|tags)\//, '');
const refToSubmit = (shown: string, original: string) => (shown.trim() === refLabelOf(original) ? original : shown.trim());

test('the current-commit column shows the commit of the ref that will be saved: an existing tag anchor whose short name is also a branch', () => {
  // WHTEST-555 的残留（复核者确认）：远端同时有分支 v1 与标签 v1，版本已有锚点 refs/tags/v1。打开编辑弹窗时引用框显示短名 v1（refLabel）；
  // 用户不改引用，提交的是原完整引用名 refs/tags/v1（resolveRef：「没改」不能变成「改了」），服务端按标签解析、落库的是标签的提交。
  // 列必须按提交时同一个引用名取值：修之前按引用框里的短名解析（短名先分支后标签），显示的是分支 v1 的提交，
  // 与保存后列表 chip / 实际锚定的提交对不上——用户会以为锚错了提交。
  const branch = 'y'.repeat(40);
  const tag = 'z'.repeat(40);
  const row = { repoId: 'web', repoName: 'web', ref: 'refs/heads/main', sha: A, ok: true, error: null, defaultBranch: 'main', headSha: A, branches: ['main', 'v1'], tags: ['v1'], truncated: false, commits: tips([['refs/heads/main', A], ['refs/heads/v1', branch], ['refs/tags/v1', tag]]) };
  const anchorRef = 'refs/tags/v1';
  const shown = refLabelOf(anchorRef);
  assert.equal(shown, 'v1', '引用框里是短名');
  assert.equal(refToSubmit(shown, anchorRef), anchorRef, '没改引用 → 提交原完整引用名');
  assert.equal(refSha(row, refToSubmit(shown, anchorRef)), tag, '列里的 SHA = 将要落库的提交（标签 v1）');
  assert.equal(refSha(row, shown), branch, '按短名解析是分支 v1 的提交——列不能按引用框里的值取');
  // 用户明确改选同名分支：输入框的值不再是打开时的短名 → 提交它（短名），服务端按分支解析，列跟着是分支的提交。
  const picked = 'refs/heads/v1';
  assert.equal(refToSubmit(picked, anchorRef), picked);
  assert.equal(refSha(row, refToSubmit(picked, anchorRef)), branch);
  // 已有锚点是分支 refs/heads/v1：没改时同样原样提交，列是分支的提交；手输完整标签名才换成标签的。
  assert.equal(refToSubmit(refLabelOf('refs/heads/v1'), 'refs/heads/v1'), 'refs/heads/v1');
  assert.equal(refSha(row, refToSubmit(refLabelOf('refs/heads/v1'), 'refs/heads/v1')), branch);
  assert.equal(refSha(row, refToSubmit('refs/tags/v1', 'refs/heads/v1')), tag);
  // 新建 / 没有已有锚点的行：输入什么提交什么（短名两处都按短名 → 分支，列与落库一致）。
  assert.equal(refToSubmit('v1', ''), 'v1');
  assert.equal(refSha(row, refToSubmit('v1', '')), branch);
});

const versionAt = (rev: number, overrides: Partial<Version> = {}): Version => ({
  createdBy: 'u',
  createdByName: 'u',
  createdAt: '2026-11-28T00:00:00+00:00',
  updatedAt: '2026-11-28T00:00:00+00:00',
  id: 'ver-1',
  name: 'v1',
  note: '',
  status: 'active',
  anchors: [anchor('alpha'), anchor('delta')],
  lockedAt: null,
  lockedByName: '',
  releasedAt: null,
  archivedAt: null,
  rev,
  ...overrides,
});
const withSha = (v: Version, repoId: string, sha: string): Version => ({
  ...v,
  anchors: v.anchors.map((a) => (a.repoId === repoId ? { ...a, sha } : a)),
});

/* ---------- 第四轮收口：悄悄换基线的唯一情形、请求体只带改过的字段 ---------- */

test('the baseline is switched silently in exactly one case: the refetched version is the open-time snapshot minus the unlinked anchors', () => {
  // 服务端每写一次版本行 rev 就 + 1。「锚点仓库被解除关联 → 404 → 行移出 → 不改再存」这条流程会带着过期的 rev，而内容没被别人改过：
  // 最新版本恰好等于「打开那一刻去掉已解除关联的锚点」——只有这一种不出提示地换基线，其余任何差异都交给 409 version_stale 的提示。
  const opened = versionAt(0);
  // 恰好相等 → 换：只少了 detached 里的锚点；SHA 随同步前移、顺序不同、repoId 为 null 的残留锚点都不算差异。
  assert.equal(baselineIntact(versionAt(1, { anchors: [anchor('alpha')] }), opened, picked('delta')), true, '只少了已解除关联的 delta');
  assert.equal(baselineIntact(versionAt(1), opened, []), true, '一字不差');
  assert.equal(baselineIntact(withSha(versionAt(1), 'alpha', 'f'.repeat(40)), opened, []), true, '锚点 SHA 随同步前移');
  assert.equal(baselineIntact(versionAt(1, { anchors: [anchor('delta'), anchor('alpha')] }), opened, []), true, '顺序不影响');
  const dangling = { repoId: null, repoName: 'x', repoUrl: '', ref: 'refs/heads/main', sha: '' };
  assert.equal(baselineIntact(versionAt(1, { anchors: [anchor('alpha'), anchor('delta'), dangling] }), opened, []), true, 'repoId 为 null 的锚点两边都不计');
  assert.equal(baselineIntact(versionAt(1, { anchors: [anchor('alpha')] }), { ...opened, anchors: [...opened.anchors, dangling] }, picked('delta')), true);
  // detached 里点名了却仍在最新版本里的锚点：两边都有，照样相同。
  assert.equal(baselineIntact(versionAt(1), opened, picked('gamma')), true);
  // 名称 / 备注 / 状态不同 → 不换（带不带这次保存都会撞一次 409，由用户决定）。
  assert.equal(baselineIntact(versionAt(1, { note: 'theirs' }), opened, picked('delta')), false, '别人改了备注');
  assert.equal(baselineIntact(versionAt(1, { name: 'v2' }), opened, picked('delta')), false, '别人改了版本号');
  assert.equal(baselineIntact(versionAt(1, { status: 'locked' }), opened, picked('delta')), false, '被锁定');
  // 锚点多了别的 → 不换。
  assert.equal(baselineIntact(versionAt(1, { anchors: [anchor('alpha'), anchor('delta'), anchor('gamma')] }), opened, []), false, '别人加了锚点');
  assert.equal(baselineIntact(versionAt(1, { anchors: [anchor('alpha'), anchor('lambda')] }), opened, picked('delta')), false, '少了 delta 之外还多了 lambda');
  // detached 之外的差异 → 不换：别人删了锚点（我没看到过 404）、改了锚点的引用。
  assert.equal(baselineIntact(versionAt(1, { anchors: [anchor('alpha')] }), opened, []), false, '少了 delta 但不是已解除关联的');
  assert.equal(baselineIntact(versionAt(1, { anchors: [anchor('alpha'), { ...anchor('delta'), ref: 'refs/heads/develop' }] }), opened, []), false, '别人改了锚点的引用');
  assert.equal(baselineIntact(versionAt(1, { anchors: [] }), opened, picked('delta')), false, '连 alpha 也没了');
});

test('the rev an edit saves with: the baseline, or the refetched one only when it is the open-time snapshot minus the unlinked anchors', () => {
  const opened = versionAt(5);
  const detached = picked('delta');
  // 基线 = 打开那一刻的 rev；最新版本恰好等于「打开那一刻去掉已解除关联的」→ 带它的。
  assert.equal(saveRev(undefined, opened, 5, detached), 5);
  assert.equal(saveRev(null, opened, 5, detached), 5);
  assert.equal(saveRev(versionAt(7, { anchors: [anchor('alpha')] }), opened, 5, detached), 7, '不改再存直接成功');
  // 别人改过锚点（列表先到、仓库列表后到的交错：A 新勾 gamma，B 加了 epsilon）→ 仍带基线，撞 409 version_stale 由用户决定。
  assert.equal(saveRev(versionAt(7, { anchors: [anchor('alpha'), anchor('epsilon')] }), opened, 5, detached), 5);
  assert.equal(saveRev(versionAt(7, { anchors: [anchor('alpha'), anchor('epsilon')] }), opened, 5, []), 5, '仓库列表在途、detached 还没有');
  // 基线 = 用户点过「保留我的修改」换成的最新修订号（7）：别人改过内容的那一份不满足 baselineIntact，仍带 7。
  assert.equal(saveRev(versionAt(7, { note: 'theirs' }), opened, 7, []), 7);
  assert.equal(saveRev(versionAt(9, { note: 'theirs again' }), opened, 7, []), 7, '又被别人改了一次：不悄悄换，撞 409 再交给用户');
  // 到货的修订号不比打开那一刻的大：不作数。
  assert.equal(saveRev(versionAt(4), opened, 5, []), 5);
});

test('the edit request body carries only the fields this save really writes, plus the rev', () => {
  // 服务端是部分合并：名称 / 备注没改就不发。「改没改」只认用户打开时看到的那份（opened），不认换过的基线——
  // 别人改了备注、我只改锚点时，备注不随这次保存写回去，不会把别人的改动当成我动的。
  const opened = versionAt(3, { name: 'v1', note: 'opened note' });
  const same = { name: 'v1', note: 'opened note', anchors: [anchor('alpha'), anchor('delta')] };
  // 一字未改（不改再存）：只有 rev。
  assert.deepEqual(editPayload(opened, same, 3), { rev: 3 });
  assert.deepEqual(Object.keys(editPayload(opened, same, 3)), ['rev']);
  // 只改备注 / 只改版本号。
  assert.deepEqual(editPayload(opened, { ...same, note: 'mine' }, 3), { note: 'mine', rev: 3 });
  assert.deepEqual(editPayload(opened, { ...same, name: 'v2' }, 3), { name: 'v2', rev: 3 });
  // 只改锚点（404 之后移出的行不再提交；多勾 gamma）：名称 / 备注不发；锚点只上送 wire 上的 repoId + ref。
  const anchors = [anchor('alpha'), anchor('gamma')];
  const wire = [{ repoId: 'alpha', ref: 'refs/heads/main' }, { repoId: 'gamma', ref: 'refs/heads/main' }];
  assert.deepEqual(editPayload(opened, { ...same, anchors }, 9), { anchors: wire, rev: 9 });
  // 全改：键的顺序 name、note、anchors、rev。
  const all = editPayload(opened, { name: 'v2', note: 'mine', anchors }, 9);
  assert.deepEqual(all, { name: 'v2', note: 'mine', anchors: wire, rev: 9 });
  assert.deepEqual(Object.keys(all), ['name', 'note', 'anchors', 'rev']);
  assert.deepEqual(Object.keys(editPayload(opened, { ...same, name: 'v2' }, 9)), ['name', 'rev']);
  // 锚点按 repoId + ref 比较、不看顺序：顺序不同 / 没有显式选提交时库里 SHA 前移都算没改（表单行不带 sha 就不参与 sha 比较）。
  assert.deepEqual(editPayload(opened, { ...same, anchors: [anchor('delta'), anchor('alpha')] }, 3), { rev: 3 });
  assert.deepEqual(editPayload(opened, { ...same, anchors: [{ repoId: 'alpha', ref: 'refs/heads/main' }, anchor('delta')] }, 3), { rev: 3 });
  assert.deepEqual(editPayload(opened, { ...same, anchors: [{ ...anchor('alpha'), ref: 'refs/heads/develop' }, anchor('delta')] }, 3), { anchors: [{ repoId: 'alpha', ref: 'refs/heads/develop' }, { repoId: 'delta', ref: 'refs/heads/main' }], rev: 3 });
  // 打开那一刻 repoId 为 null 的残留锚点没有仓库可对：两边都不计。
  const dangling = { repoId: null, repoName: 'x', repoUrl: '', ref: 'refs/heads/main', sha: '' };
  assert.deepEqual(editPayload({ ...opened, anchors: [...opened.anchors, dangling] }, same, 3), { rev: 3 });
  // 名称 / 备注先 trim 再与打开那一刻比、上送的也是 trim 后的值：两端空白的输入不算改，改了的内容不带空白。
  assert.deepEqual(editPayload(opened, { ...same, note: '  opened note \n' }, 3), { rev: 3 });
  assert.deepEqual(editPayload(opened, { ...same, note: ' mine ' }, 3), { note: 'mine', rev: 3 });
  // rev 原样带（换过的基线也只体现在这里）。
  assert.deepEqual(editPayload(opened, { ...same, note: 'mine' }, 9), { note: 'mine', rev: 9 });
});

/* ---------- 锚点显式指定提交（下拉里选的 sha）---------- */

test('sameAnchors: a form item with an explicitly picked commit counts as changed only when the stored one differs', () => {
  // (repoId, ref) 多重集相同之外，每个带 sha 的表单项都要能在 opened 里找到同仓库同引用同提交的那一项：
  // 显式选了与库里不同的提交算改动；选了与库里相同的提交不算；没带 sha 的表单项不参与这条（只看多重集）。
  const stored = 'a'.repeat(40);
  const other = 'b'.repeat(40);
  const withSha = (repoId: string, sha: string) => ({ ...anchor(repoId), sha });
  const opened = [withSha('alpha', stored), anchor('delta')];
  const form = (alpha: { repoId: string; ref: string; sha?: string }) => [alpha, { repoId: 'delta', ref: 'refs/heads/main' }];
  assert.equal(sameAnchors(opened, form({ repoId: 'alpha', ref: 'refs/heads/main' })), true);
  assert.equal(sameAnchors(opened, form({ repoId: 'alpha', ref: 'refs/heads/main', sha: stored })), true, '选了与库里相同的提交：不算改动');
  assert.equal(sameAnchors(opened, form({ repoId: 'alpha', ref: 'refs/heads/main', sha: other })), false, '显式选了另一个提交：算改动');
  // 多重集不同仍然算改动（勾选 / 引用变了），带不带 sha 都一样。
  assert.equal(sameAnchors(opened, [{ repoId: 'alpha', ref: 'refs/heads/main', sha: stored }]), false, '少勾一行');
  assert.equal(sameAnchors(opened, [{ repoId: 'alpha', ref: 'refs/heads/develop' }, { repoId: 'delta', ref: 'refs/heads/main' }]), false, '引用变了');
  // 库里存的是别的提交（同步前移过）：没带 sha 的表单项不看 sha，照旧算没改。
  assert.equal(sameAnchors([withSha('alpha', other), anchor('delta')], form({ repoId: 'alpha', ref: 'refs/heads/main' })), true);
  // 打开那一刻 repoId 为 null 的残留锚点没有仓库可对：两边都不计（与 baselineIntact 同一条规则）。
  const dangling = { repoId: null, repoName: 'x', repoUrl: '', ref: 'refs/heads/main', sha: '' };
  assert.equal(sameAnchors([anchor('alpha'), anchor('delta'), dangling], form({ repoId: 'alpha', ref: 'refs/heads/main' })), true);
});

test('editPayload: a form item with a picked commit sends it, one matching the stored anchor sends nothing, an empty pick sends only repoId + ref', () => {
  const stored = 'a'.repeat(40);
  const other = 'b'.repeat(40);
  // 打开那一刻 alpha 的锚点存的是 stored（库里那份）。
  const opened = withSha(versionAt(3, { name: 'v1', note: 'n' }), 'alpha', stored);
  const form = {
    name: 'v1',
    note: 'n',
    anchors: [{ repoId: 'alpha', ref: 'refs/heads/main', sha: other }, { repoId: 'delta', ref: 'refs/heads/main' }],
  };
  // 显式选了与库里不同的提交：锚点整组发出，选了的行带 sha（服务端按它确认远端后落库），没选的只带 repoId + ref。
  assert.deepEqual(editPayload(opened, form, 3), { anchors: [{ repoId: 'alpha', ref: 'refs/heads/main', sha: other }, { repoId: 'delta', ref: 'refs/heads/main' }], rev: 3 });
  // 显式选了与库里相同的提交：不算改动，请求体只有 rev（alpha 选 stored、delta 空着）。
  assert.deepEqual(
    editPayload(opened, { ...form, anchors: [{ repoId: 'alpha', ref: 'refs/heads/main', sha: stored }, { repoId: 'delta', ref: 'refs/heads/main' }] }, 3),
    { rev: 3 },
  );
  // 下拉空着（不带 sha）：只发 repoId + ref；锚点没别的差异时连 anchors 都不发。
  const plain = { repoId: 'alpha', ref: 'refs/heads/main' };
  assert.deepEqual(editPayload(opened, { ...form, anchors: [plain, { repoId: 'delta', ref: 'refs/heads/main' }] }, 3), { rev: 3 });
  // 锚点本来就不同（少勾一行）+ 空着：不带 sha 的 wire 形状。
  assert.deepEqual(editPayload(opened, { ...form, anchors: [plain] }, 3), { anchors: [plain], rev: 3 });
  // 引用变了且选了提交：两者一起发出。
  const moved = { name: 'v1', note: 'n', anchors: [{ repoId: 'alpha', ref: 'refs/heads/develop', sha: other }] };
  assert.deepEqual(editPayload(opened, moved, 3).anchors, [{ repoId: 'alpha', ref: 'refs/heads/develop', sha: other }]);
});

test('two anchors pinned at early commits: untouched rows go WITHOUT a sha (the server keeps their current commits), only an explicitly changed one carries one', () => {
  // WHTEST-1078：未动过的行（「保持当前锚点」= 空串）上送只带 repoId + ref，交给服务端沿用**此刻**库里的提交——
  // 编辑期间发生过同步（库里已前移）时，保存不会把没动的行回退到打开那一刻的旧提交。
  const opened = withSha(withSha(versionAt(3, { name: 'v1', note: 'n' }), 'alpha', 'a'.repeat(40)), 'delta', 'd'.repeat(40));
  const changed = 'b'.repeat(40);
  // 什么都没改（两行都是「保持当前锚点」= 空串）：sameAnchors 判等 → 请求体没有 anchors 键。
  const untouched = {
    name: 'v1',
    note: 'n',
    anchors: [{ repoId: 'alpha', ref: 'refs/heads/main' }, { repoId: 'delta', ref: 'refs/heads/main' }],
  };
  assert.deepEqual(editPayload(opened, untouched, 3), { rev: 3 });
  assert.equal(sameAnchors(opened.anchors, untouched.anchors), true);
  // 只显式改一个（delta 选了新提交）：它带 sha，未动的行不带——库里那条（哪怕编辑期间前移过）由服务端沿用。
  const oneChanged = {
    name: 'v1',
    note: 'n',
    anchors: [
      { repoId: 'alpha', ref: 'refs/heads/main' },
      { repoId: 'delta', ref: 'refs/heads/main', sha: changed },
    ],
  };
  assert.deepEqual(editPayload(opened, oneChanged, 3).anchors, [
    { repoId: 'alpha', ref: 'refs/heads/main' },
    { repoId: 'delta', ref: 'refs/heads/main', sha: changed },
  ]);
  assert.equal(sameAnchors(opened.anchors, oneChanged.anchors), false);
  // 引用改了的行（sha 空串 = 分支顶端）：同样不带 sha，服务端解析新引用的顶端。
  const refMoved = {
    name: 'v1',
    note: 'n',
    anchors: [{ repoId: 'alpha', ref: 'refs/heads/main' }, { repoId: 'delta', ref: 'refs/heads/develop' }],
  };
  assert.deepEqual(editPayload(opened, refMoved, 3).anchors, refMoved.anchors);
});

test('shaAfterRefInput (WHTEST-1079): a ref typed back to the stored one keeps the picked sha, a genuinely different ref clears it', () => {
  // 引用框 main → mai → main 的往返：改回库里那条锚点的引用时不清已选（「保持当前锚点」的空串 / 显选都还在），
  // 下拉永不空白；引用真的变了才清空（= 分支顶端）。
  const stored = withSha(versionAt(0), 'alpha', 'a'.repeat(40)).anchors[0];
  assert.equal(shaAfterRefInput(stored, 'refs/heads/main', ''), '', '回到原引用：保持「保持当前锚点」（空串）');
  assert.equal(shaAfterRefInput(stored, 'refs/heads/main', 'b'.repeat(40)), 'b'.repeat(40), '回到原引用：显选的提交还在');
  assert.equal(shaAfterRefInput(stored, 'refs/heads/develop', 'b'.repeat(40)), '', '引用真的变了：清空（= 分支顶端）');
  assert.equal(shaAfterRefInput(undefined, 'refs/heads/main', 'b'.repeat(40)), '', '没有库里的锚点（新建行）：引用变化即清空');
});

test('refOptions (WHTEST-1097): the arrow lists every branch and tag — the current input value does not filter them', () => {
  // 点箭头（query 空串）时列出全部：原生 datalist 会因为输入框里已有 main 而只列 main，这里由调用方传空串，全部可见。
  assert.deepEqual(refOptions(['main', 'develop', 'feat/x'], ['v1.0', 'v2.0'], ''), [
    { value: 'main', kind: 'branch' },
    { value: 'develop', kind: 'branch' },
    { value: 'feat/x', kind: 'branch' },
    { value: 'v1.0', kind: 'tag' },
    { value: 'v2.0', kind: 'tag' },
  ]);
  // 分支在前、标签在后，服务端通告顺序；同名只留第一次出现。
  assert.deepEqual(refOptions(['b', 'a', 'b'], ['a', 'c'], ''), [
    { value: 'b', kind: 'branch' },
    { value: 'a', kind: 'branch' },
    { value: 'c', kind: 'tag' },
  ]);
  // 空的引用解析（还没到货 / 整单失败）不猜任何建议。
  assert.deepEqual(refOptions([], [], ''), []);
});

test('refOptions (WHTEST-1097): typing filters by case-insensitive substring across branches and tags', () => {
  assert.deepEqual(refOptions(['main', 'develop', 'feat/Main'], ['v1.0', 'MAIN-tag'], 'MAI'), [
    { value: 'main', kind: 'branch' },
    { value: 'feat/Main', kind: 'branch' },
    { value: 'MAIN-tag', kind: 'tag' },
  ]);
  assert.deepEqual(refOptions(['main', 'develop'], ['v1.0'], '  v1 '), [{ value: 'v1.0', kind: 'tag' }]);
  assert.deepEqual(refOptions(['main'], ['v1.0'], 'zzz'), []);
  // 全空白等同于没在过滤（只可能是程序里传错，不该清空整张清单）。
  assert.equal(refOptions(['main'], ['v1.0'], '   ').length, 2);
});

test('showRefGroupHeads (WHTEST-1097): only when both kinds are listed; a single kind needs no heading', () => {
  assert.equal(showRefGroupHeads(refOptions(['main', 'develop'], [], '')), false);
  assert.equal(showRefGroupHeads(refOptions([], ['v1.0'], '')), false);
  assert.equal(showRefGroupHeads(refOptions(['main'], ['v1.0'], '')), true);
  // 过滤后只剩一种：标题跟着收起（否则会出现只有「标签」标题、没有分支的空组）。
  assert.equal(showRefGroupHeads(refOptions(['main'], ['v1.0'], 'v1')), false);
  assert.equal(showRefGroupHeads([]), false);
});

test('clampRefInput (WHTEST-1811): the 255-character client cap matches the server rule', () => {
  // 短名原样通过；antd Select 的搜索框没有 maxLength，截断收在 clampRefInput。
  assert.equal(clampRefInput('main'), 'main');
  assert.equal(clampRefInput('  spaced  '), '  spaced  ', '空白是输入的一部分，不替用户修');
  const long = 'refs/heads/'.concat('x'.repeat(300));
  const clamped = clampRefInput(long);
  assert.equal(clamped.length, REF_MAX_LENGTH);
  assert.equal(clamped, long.slice(0, REF_MAX_LENGTH));
});

const pickLabels: CommitPickLabels = {
  keep: (sha) => `keep ${sha}`,
  latest: 'latest',
  newest: (sha) => `newest ${sha}`,
  commit: (sha, summary, date) => `${sha} · ${summary} · ${date}`,
};
const pickInput = (overrides: Partial<Parameters<typeof commitPickOptions>[0]> = {}) => ({
  keepSha: null,
  newestSha: null,
  items: [],
  shortSha: (sha: string) => sha.slice(0, 7),
  clipSummary: (summary: string) => summary,
  formatDay: (epoch: number) => `d${epoch}`,
  labels: pickLabels,
  ...overrides,
});
const commitItem = (sha: string, summary: string, epoch: number) => ({ sha, summary, authorName: 'a', authorTime: epoch });

test('commitPickOptions (WHTEST-1110): create starts with "latest", then the commits newest-first with a short sha, summary and day', () => {
  assert.deepEqual(
    commitPickOptions(
      pickInput({ items: [commitItem('a'.repeat(40), 'fix one', 10), commitItem('b'.repeat(40), 'fix two', 9)] }),
    ),
    [
      { value: '', label: 'latest' },
      { value: 'a'.repeat(40), label: 'aaaaaaa · fix one · d10' },
      { value: 'b'.repeat(40), label: 'bbbbbbb · fix two · d9' },
    ],
  );
  // 没有取到任何提交（第一页还没到 / 空历史）：只剩第一项，不拼空气泡。
  assert.deepEqual(commitPickOptions(pickInput()), [{ value: '', label: 'latest' }]);
});

test('commitPickOptions (WHTEST-1110): editing an unchanged ref starts with "keep current anchor", then the newer tip when it differs', () => {
  const keepSha = 'c'.repeat(40);
  const item = commitItem('a'.repeat(40), 'older', 10);
  assert.deepEqual(commitPickOptions(pickInput({ keepSha, items: [item] })), [
    { value: '', label: 'keep ccccccc' },
    { value: 'a'.repeat(40), label: 'aaaaaaa · older · d10' },
  ]);
  // 实时解析的当前提交与锚点不同：紧跟第一项补「分支最新提交」；它与页里的一项重复时只留一次。
  assert.deepEqual(
    commitPickOptions(pickInput({ keepSha, newestSha: 'a'.repeat(40), items: [item] })),
    [
      { value: '', label: 'keep ccccccc' },
      { value: 'a'.repeat(40), label: 'newest aaaaaaa' },
    ],
  );
  // 同一个 SHA 在页里出现两次：只留第一次（选中与提交都按 value）。
  assert.deepEqual(
    commitPickOptions(pickInput({ items: [item, { ...item, summary: 'duplicate' }] })).map((option) => option.value),
    ['', 'a'.repeat(40)],
  );
});

test('menuWantsMore (WHTEST-1110): appends only near the bottom, once per page, and never while loading or after a failure', () => {
  const base = {
    nextOffset: 50,
    requestedOffset: null as number | null,
    loading: false,
    failed: false,
    scrollHeight: 1000,
    scrollTop: 500,
    clientHeight: 320,
  };
  // 距底部 180：还没到追加的时候。
  assert.equal(menuWantsMore(base), false);
  // 滚到距底部不足一档（含正好一档）才追加。
  assert.equal(menuWantsMore({ ...base, scrollTop: 680 - COMMIT_MENU_LOAD_MORE_GAP }), true);
  assert.equal(menuWantsMore({ ...base, scrollTop: 680 - COMMIT_MENU_LOAD_MORE_GAP - 1 }), false);
  // 没有下一页 / 追加在途 / 上一次失败：都不自动发。
  assert.equal(menuWantsMore({ ...base, scrollTop: 680, nextOffset: null }), false);
  assert.equal(menuWantsMore({ ...base, scrollTop: 680, loading: true }), false);
  assert.equal(menuWantsMore({ ...base, scrollTop: 680, failed: true }), false);
  // 这一页已经请求过（成功前 nextOffset 不变）：连续滚动事件不会重复发。
  assert.equal(menuWantsMore({ ...base, scrollTop: 680, requestedOffset: 50 }), false);
  // 下一页到货后 nextOffset 变了：又能继续追加。
  assert.equal(menuWantsMore({ ...base, scrollTop: 680, nextOffset: 100, requestedOffset: 50 }), true);
});

test('the commit picker drops its page cursor when the first page is reloaded (WHTEST-1110 guard finding)', () => {
  // 引用框输入后又改回原值只触发一次同引用的第一页重取（refName 不变）：旧的 requested（如 50）会与重取后
  // 又是 50 的 nextOffset 相等，懒加载被永久挡死。第一页在途（pending = loading 且一份提交都没有，只有 offset 0
  // 的取数会清空 items）就必须把游标作废。纯函数看不到这一拍，用读源码断言锁住。
  const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
  const picker = fs.readFileSync(path.join(webSrc, 'pages/project/versions/VersionsPage.commitPicker.tsx'), 'utf8');
  assert.match(picker, /const pending = loading && itemCount === 0;/);
  assert.match(picker, /if \(pending\) requested\.current = null;/);
});

