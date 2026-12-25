/**
 * `host.project.changeset` 的单提交改动模式（提交影响分析）回归：
 * 桥方法仍是精确白名单（host:read / host:write / project:read 不隐含）；宿主页在带 `commitSha`(+`repoId`)
 * 时改走「按单条提交取改动」接口并透传分页，不带 `commitSha` 的版本变更集行为一字不变（仓库惯例：静态守卫，
 * 同 pluginNavigate.test.ts；桥分发在宿主页面，服务端只管 allowlist 分类）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { isT2MethodAllowed } from '../../../packages/ui-plugin-sdk/src/iframe-bridge.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const iframeSource = fs.readFileSync(path.join(repoRoot, 'apps/web/src/host/PluginIframe.tsx'), 'utf8');
const sdkSource = fs.readFileSync(path.join(repoRoot, 'packages/ui-plugin-sdk/src/iframe-bridge.ts'), 'utf8');
const serverBridgeSource = fs.readFileSync(
  path.join(repoRoot, 'apps/server/src/wharttest_server/plugin_bridge_routes.py'),
  'utf8',
);

const CHANGESET_METHOD = 'host.project.changeset';

test('桥方法仍是精确白名单：作用域不隐含，commitSha 模式不改变授权入口', () => {
  const allowlist = [CHANGESET_METHOD];
  assert.equal(isT2MethodAllowed(CHANGESET_METHOD, allowlist), true);
  // host:read / host:write / project:read 一律不隐含（fail-closed）
  for (const scope of ['host:read', 'host:write', 'project:read']) {
    assert.equal(isT2MethodAllowed(CHANGESET_METHOD, [scope]), false);
  }
  assert.equal(isT2MethodAllowed(CHANGESET_METHOD, []), false);
  // 服务端 is_t2_bridge_method_allowed 与 SDK 同一份清单、同样精确匹配
  for (const marker of ['"host.project.changeset"', 'Exact-match only (fail-closed)']) {
    assert.ok(serverBridgeSource.includes(marker), marker);
  }
});

test('带 commitSha 走单提交改动接口：repoId 必填、分页与 refresh 透传', () => {
  assert.ok(iframeSource.includes('/repos/${encodeURIComponent(repoId)}/commits/${encodeURIComponent(commitSha)}/changes'));
  assert.ok(iframeSource.includes("throw new Error('repoId is required with commitSha')"));
  assert.ok(iframeSource.includes("qs.set('offset'"));
  assert.ok(iframeSource.includes("qs.set('limit'"));
  assert.ok(iframeSource.includes("if (params.refresh === true) qs.set('refresh', 'true')"));
});

test('不带 commitSha 行为不变：仍是版本变更集代理', () => {
  assert.ok(iframeSource.includes('/versions/${encodedVid}/changeset${suffix}'));
  assert.ok(iframeSource.includes("const base = typeof params.base === 'string' ? params.base.trim() : '';"));
});

test('插件 SDK 类型同步：ProjectChangesetParams 与单提交改动的应答类型', () => {
  for (const name of ['ProjectChangesetParams', 'ProjectCommitChangesFile', 'ProjectCommitChangesResult']) {
    assert.ok(sdkSource.includes(`export interface ${name}`), name);
  }
  // 入参注释钉住两种模式与裁决口径
  assert.ok(sdkSource.includes('commitSha'));
  assert.ok(sdkSource.includes("'A' | 'M' | 'D' | 'R'"));
  assert.ok(sdkSource.includes('truncationReason'));
});

test('契约文档同步：桥契约与 PROJECT-CONFIG §12 都写了单提交改动', () => {
  const contract = fs.readFileSync(path.join(repoRoot, 'docs/前端插件契约.md'), 'utf8');
  const projectConfig = fs.readFileSync(path.join(repoRoot, 'docs/项目配置规范.md'), 'utf8');
  assert.ok(contract.includes('commitSha'));
  assert.ok(contract.includes('/repos/{repoId}/commits/{sha}/changes'));
  assert.ok(projectConfig.includes('/repos/{repo_id}/commits/{sha}/changes'));
});
