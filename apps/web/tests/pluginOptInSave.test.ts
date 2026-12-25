/**
 * WHTEST-752：批量 opt-in 弹窗保存逻辑回归（零依赖叶子 PluginMarket.optinSave.ts）。
 *
 * 锁住四件事：差量集合只含 opt-in 状态与勾选目标不一致的项目；逐项目只提交增量
 * 插件规则（接口契约里根本没有整份策略写入口）；中途失败重拉最新列表对账——重试
 * 按现值算差量，已写入的项目不再重复提交；成功计数以实际写入数为准，重拉失败也
 * 不掩盖原始保存错误。
 *
 * WHTEST-777：applied 是写入总数（开启+关闭），成功提示「已为 N 个项目启用」的 N
 * 只能数差量里真正开启（被勾选）的项目——纯取消勾选时为 0，落到通用「已更新…启用范围」
 * 文案。这里锁住该计数与弹窗成功分支的接线（源码断言），防止把写入总数当启用数。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  diffOptInProjects,
  saveOptInChanges,
  type OptInSaveApi,
} from '../src/pages/plugin-market/PluginMarket.optinSave.ts';
import { defaultProjectPolicy, type Project } from '../src/pages/projects/ProjectsPage.types.ts';

const PLUGIN = 'com.acme.optin-probe';

function project(id: string, enabled?: boolean): Project {
  const policy = defaultProjectPolicy();
  if (enabled !== undefined) policy.plugins.pluginRules[PLUGIN] = { enabled, access: 'full' };
  return {
    id,
    name: id,
    description: '',
    status: 'active',
    modulesCount: 0,
    casesCount: 0,
    membersCount: 1,
    updatedAt: '12-01 10:00',
    template: '空白项目',
    owner: '段先生',
    policy,
  };
}

/** 记录增量调用的假接口；failAt 指定第几个项目（0 基）写入失败。 */
function fakeApi(opts: {
  failAt?: number;
  refreshed?: Project[];
  refreshFails?: boolean;
}): OptInSaveApi & { calls: Array<{ id: string; pluginId: string; enabled: boolean }> } {
  const calls: Array<{ id: string; pluginId: string; enabled: boolean }> = [];
  return {
    calls,
    async updatePluginRule(id, pluginId, enabled) {
      if (opts.failAt !== undefined && calls.length === opts.failAt) {
        throw new Error(`write failed for ${id}`);
      }
      calls.push({ id, pluginId, enabled });
      return project(id, enabled);
    },
    async listActiveProjects() {
      if (opts.refreshFails) throw new Error('refresh failed');
      return opts.refreshed ?? [];
    },
  };
}

test('diffOptInProjects only lists projects whose opt-in differs from the selection', () => {
  const projects = [project('a', false), project('b', true), project('c')];
  // 勾选 a、b：a 要开启，b 已开启不动，c 无规则视为未开启且未勾选也不动。
  assert.deepEqual(
    diffOptInProjects(projects, PLUGIN, new Set(['a', 'b'])).map((p) => p.id),
    ['a'],
  );
  // 清空勾选：只有已开启的 b 需要关闭。
  assert.deepEqual(
    diffOptInProjects(projects, PLUGIN, new Set()).map((p) => p.id),
    ['b'],
  );
  // 全选：a、c 开启，b 不动。
  assert.deepEqual(
    diffOptInProjects(projects, PLUGIN, new Set(['a', 'b', 'c'])).map((p) => p.id),
    ['a', 'c'],
  );
});

test('full success submits incremental rule per changed project and counts actual writes', async () => {
  const changed = [project('a', false), project('b', true)];
  const api = fakeApi({});
  const result = await saveOptInChanges(changed, PLUGIN, new Set(['a']), api);
  assert.equal(result.failed, false);
  assert.equal(result.applied, 2);
  assert.equal(result.refreshed, null);
  assert.equal(result.error, null);
  // 只提交增量开关：a 开启、b 关闭，不携带任何整份策略。
  assert.deepEqual(api.calls, [
    { id: 'a', pluginId: PLUGIN, enabled: true },
    { id: 'b', pluginId: PLUGIN, enabled: false },
  ]);
});

test('mid-loop failure reconciles with a fresh list so retry skips already-written projects', async () => {
  const changed = [project('a', false), project('b', false), project('c', false)];
  // 服务端现值：a 已写入开启（乙的并发修改也体现在最新列表里），b、c 仍未开启。
  const freshA = project('a', true);
  freshA.policy.models.defaultModelId = 'm-b';
  const refreshed = [freshA, project('b', false), project('c', false)];
  const api = fakeApi({ failAt: 1, refreshed });
  const selected = new Set(['a', 'b', 'c']);
  const result = await saveOptInChanges(changed, PLUGIN, selected, api);
  assert.equal(result.failed, true);
  assert.equal(result.applied, 1);
  assert.ok(result.error instanceof Error);
  assert.equal(result.refreshed, refreshed);
  // 对账后重试：差量按最新列表重算，只剩 b、c——已写入的 a 不再重复提交。
  const retryDiff = diffOptInProjects(result.refreshed ?? [], PLUGIN, selected);
  assert.deepEqual(retryDiff.map((p) => p.id), ['b', 'c']);
  const retryApi = fakeApi({});
  const retry = await saveOptInChanges(retryDiff, PLUGIN, selected, retryApi);
  assert.equal(retry.failed, false);
  assert.equal(retry.applied, 2);
  assert.deepEqual(retryApi.calls.map((c) => c.id), ['b', 'c']);
});

test('failure on the first project still refetches and reports zero applied', async () => {
  const api = fakeApi({ failAt: 0, refreshed: [project('a', false)] });
  const result = await saveOptInChanges([project('a', false)], PLUGIN, new Set(['a']), api);
  assert.equal(result.failed, true);
  assert.equal(result.applied, 0);
  assert.equal(api.calls.length, 0);
  assert.deepEqual(result.refreshed, [project('a', false)]);
});

test('refresh failure keeps the original save error and a null refreshed list', async () => {
  const api = fakeApi({ failAt: 1, refreshFails: true });
  const changed = [project('a', false), project('b', false)];
  const result = await saveOptInChanges(changed, PLUGIN, new Set(['a', 'b']), api);
  assert.equal(result.failed, true);
  assert.equal(result.applied, 1);
  assert.equal(result.refreshed, null);
  assert.match(String(result.error), /write failed for b/);
});

test('empty change set writes nothing and succeeds with zero applied', async () => {
  const api = fakeApi({});
  const result = await saveOptInChanges([], PLUGIN, new Set(), api);
  assert.deepEqual(result, { applied: 0, failed: false, refreshed: null, error: null });
  assert.equal(api.calls.length, 0);
});

/* ---------- WHTEST-777：成功提示的「启用数」只数真正开启的项目，不是写入总数 ---------- */

test('pure uncheck writes enabled:false for every project and the toast enabled count is zero', async () => {
  // 复现：a/b/c 已开启 → 清空全部勾选 → 应用。三次写入都是关闭，applied 是写入总数 3。
  const projects = [project('a', true), project('b', true), project('c', true)];
  const selected = new Set<string>();
  const changed = diffOptInProjects(projects, PLUGIN, selected);
  const api = fakeApi({});
  const result = await saveOptInChanges(changed, PLUGIN, selected, api);
  assert.equal(result.failed, false);
  assert.equal(result.applied, 3);
  assert.deepEqual(api.calls.map((call) => call.enabled), [false, false, false]);
  // 成功提示的启用数 = 差量里被勾选（开启）的项目数：纯取消为 0 → 通用「已更新…启用范围」文案。
  assert.equal(changed.filter((p) => selected.has(p.id)).length, 0);
});

test('mixed changes count only the enabled subset for the toast, not the total writes', async () => {
  // 2 开启（a、b）+ 1 关闭（c）：applied=3，但「已为 N 个项目启用」的 N 只能是 2。
  const projects = [project('a', false), project('b', false), project('c', true)];
  const selected = new Set(['a', 'b']);
  const changed = diffOptInProjects(projects, PLUGIN, selected);
  const api = fakeApi({});
  const result = await saveOptInChanges(changed, PLUGIN, selected, api);
  assert.equal(result.failed, false);
  assert.equal(result.applied, 3);
  assert.equal(changed.filter((p) => selected.has(p.id)).length, 2);
});

test('the success toast is wired to the enabled subset and the copy falls back to the generic update line at zero', () => {
  const src = fs.readFileSync(
    path.resolve(
      path.dirname(fileURLToPath(import.meta.url)),
      '../src/pages/plugin-market/PluginMarket.project-optin.tsx',
    ),
    'utf8',
  );
  // 成功分支传的是差量里被勾选（开启）的项目数，不是 result.applied（写入总数，开启+关闭）。
  assert.match(
    src,
    /onApplied\(c\.savedToast\(pluginName, changedProjects\.filter\(\(p\) => selected\.has\(p\.id\)\)\.length\)\);/,
  );
  assert.doesNotMatch(src, /savedToast\(pluginName, result\.applied\)/);
  // 文案：enabledCount>0 才断言「已启用」，为 0 落到通用「已更新…启用范围」（zh / en 对称）。
  assert.match(src, /enabledCount > 0\s*\?\s*`已为 \$\{enabledCount\} 个项目启用/);
  assert.match(src, /:\s*`已更新「\$\{pluginName\}」的项目启用范围`/);
  assert.match(src, /enabledCount > 0\s*\?\s*`Enabled "\$\{pluginName\}" for \$\{enabledCount\} project\(s\)`/);
  assert.match(src, /:\s*`Updated project opt-in for "\$\{pluginName\}"`/);
});
