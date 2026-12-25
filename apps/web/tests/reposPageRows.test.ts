/**
 * 代码仓库页的行状态（pages/project/repos/ReposPage.rows.ts，零依赖）：
 * - 「状态」列只读 syncStatus / syncError（repoStatus）：成功 → 正常、异常 → 带原因；仓库行不再有
 *   defaultBranch / headSha（后端已不下发，读了就是 undefined）。
 * - 仓库行不再有页面内的写回：Webhook 已挪到「版本 × 仓库」（版本详情弹窗的锚点表），原来的 withHook 一并删除。
 * 组件接线（弹窗自己持有状态、写成功后页面重拉）在仓外浏览器冒烟里验；这里跑的是它依据的纯函数。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { repoStatus } from '../src/pages/project/repos/ReposPage.rows.ts';
import type { Repo } from '../src/pages/project/shared/types.ts';

/** 一行仓库；只填状态会碰到的字段有意义，其余给能认出来源的值。 */
function repo(overrides: Partial<Repo> & Pick<Repo, 'id'>): Repo {
  return {
    createdBy: 'u1',
    createdByName: 'alice',
    createdAt: `2026-11-29T00:00:0${overrides.id.slice(-1)}Z`,
    updatedBy: 'u1',
    updatedByName: 'alice',
    updatedAt: '2026-11-29T00:00:00Z',
    url: `https://git.example.com/group/${overrides.id}.git`,
    name: overrides.id,
    description: '',
    credential: null,
    syncStatus: 'ok',
    syncError: null,
    syncedAt: null,
    anchoredBy: [],
    ...overrides,
  };
}

/* ---------- 「状态」列：只有正常 / 异常两档（syncStatus 没有第三档，保存即解析保证新建的仓库一定有结果） ---------- */

test('a repository whose last resolve succeeded shows "normal", with no reason even if an old error code is still on the row', () => {
  // 同步成功会清 syncError；这里锁的是展示口径：成功行不把残留的旧错误码带出来。
  const row = repo({ id: 'r1', syncStatus: 'ok', syncError: { code: 'remote_unreachable', message: 'boom' } });
  assert.deepEqual(repoStatus(row), { failed: false, error: null });
});

test('a failed resolve shows "failed" plus the server-written reason code, which the page maps to the current language', () => {
  const error = { code: 'remote_auth_failed', message: 'auth failed' };
  const row = repo({ id: 'r1', syncStatus: 'failed', syncError: error });
  assert.deepEqual(repoStatus(row), { failed: true, error });
});

test('a failed row without an error code still shows "failed", just without a reason line', () => {
  const row = repo({ id: 'r1', syncStatus: 'failed', syncError: null });
  assert.deepEqual(repoStatus(row), { failed: true, error: null });
});
