/**
 * `host.navigate`（插件页之间的深链跳转）的回归。
 *
 * 需求管理里点「关联用例」的名字要跳到测试用例插件并打开这条用例的详情：参数清洗与路由拼装在零依赖叶子
 * `apps/web/src/host/pluginNavigate.ts`，这里直接执行它，同时钉住 `PluginIframe` 的接线（只认 composition
 * 已下发的项目层页面、参数经 `host.context` 的 `navigation` 交给目标页，不拼进插件资产 URL）与契约文档。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  PLUGIN_NAV_QUERY_MAX_KEYS,
  PLUGIN_NAV_QUERY_VALUE_MAX_CHARS,
  buildPluginNavTarget,
  pluginNavigationKey,
  readPluginNavigation,
  sanitizePluginNavigation,
} from '../src/host/pluginNavigate.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const webSrc = path.resolve(__dirname, '../src');

const entries = [
  { pluginId: 'com.wharttest.requirements', path: '/projects/p1/p/requirements' },
  { pluginId: 'com.wharttest.test-cases', path: '/projects/p1/p/test-cases' },
];

test('深链参数只收标量：键名限安全字符、值 trim 后 1–200 字符、最多 8 个', () => {
  assert.deepEqual(sanitizePluginNavigation({ caseId: 'tc-1' }), { caseId: 'tc-1' });
  // 数字当字符串收（插件按 id 取值），两侧空白去掉。
  assert.deepEqual(sanitizePluginNavigation({ caseId: 42, round: ' r-1 ' }), { caseId: '42', round: 'r-1' });

  // 不用 JSON 字符串拼进路由 / 不看值的语义：对象、数组、布尔、空串、超长一律丢掉。
  assert.deepEqual(
    sanitizePluginNavigation({
      ok: true,
      nested: { id: 'x' },
      list: ['a'],
      nullable: null,
      blank: '   ',
      long: 'x'.repeat(PLUGIN_NAV_QUERY_VALUE_MAX_CHARS + 1),
      exact: 'x'.repeat(PLUGIN_NAV_QUERY_VALUE_MAX_CHARS),
    }),
    { exact: 'x'.repeat(PLUGIN_NAV_QUERY_VALUE_MAX_CHARS) },
  );

  // 键名不能带 `..`、路径分隔符、空格或其它会被路由 / 桥误读的字符。
  for (const key of ['', ' has space', 'a/b', '..', 'case[Id]', 'caseId=1', 'x'.repeat(41)]) {
    assert.deepEqual(sanitizePluginNavigation({ [key]: 'v' }), {}, key);
  }

  // 多余参数直接丢掉（不是截断值，也不是改键名）。
  const many = Object.fromEntries(Array.from({ length: 12 }, (_, i) => [`k${i}`, `v${i}`]));
  const kept = sanitizePluginNavigation(many);
  assert.equal(Object.keys(kept).length, PLUGIN_NAV_QUERY_MAX_KEYS);
  assert.deepEqual(Object.keys(kept), Array.from({ length: PLUGIN_NAV_QUERY_MAX_KEYS }, (_, i) => `k${i}`));

  // 不是对象就是空（插件传 null / 字符串都不报错）。
  for (const raw of [null, undefined, 'caseId=tc-1', 42, ['tc-1']]) {
    assert.deepEqual(sanitizePluginNavigation(raw), {});
  }
});

test('宿主地址里的查询串按同一套规则读回：/app 前缀与会话里的其它参数不影响取值', () => {
  assert.deepEqual(readPluginNavigation('/app/projects/p1/p/test-cases?caseId=tc-1'), { caseId: 'tc-1' });
  assert.deepEqual(
    readPluginNavigation('/projects/p1/p/test-cases?case=TC-0001&caseId=tc-1'),
    { case: 'TC-0001', caseId: 'tc-1' },
  );
  assert.deepEqual(readPluginNavigation('/projects/p1/p/test-cases'), {});
  // 编码过的值按 URLSearchParams 解码后再回落同一套清洗。
  assert.deepEqual(readPluginNavigation('/x?caseId=tc%2D1&blank=%20%20'), { caseId: 'tc-1' });
});

test('深链参数的稳定键：同一份参数键相同（对象 / 键序无关），参数变了键才变', () => {
  // 路由每次重算都会给出新对象，甚至键序不同：不能让宿主因此多推一次上下文。
  const first = pluginNavigationKey({ runId: 'run-1', tab: 'runs' });
  assert.equal(first, pluginNavigationKey({ tab: 'runs', runId: 'run-1' }));
  // 换了定位对象、多了 / 少了参数：键要变，宿主据此补推。
  assert.notEqual(first, pluginNavigationKey({ runId: 'run-2', tab: 'runs' }));
  assert.notEqual(first, pluginNavigationKey({ runId: 'run-1' }));
  assert.notEqual(pluginNavigationKey({ runId: 'run-1' }), pluginNavigationKey({}));
  // 没有参数（null / undefined）恒为空串。
  assert.equal(pluginNavigationKey(null), '');
  assert.equal(pluginNavigationKey(undefined), '');
});

test('按 pluginId 解析目标页：只认 composition 已下发的页面，找不到就 fail-closed', () => {
  const hit = buildPluginNavTarget(entries, 'com.wharttest.test-cases', { caseId: 'tc-1' });
  assert.deepEqual(hit, {
    href: '/projects/p1/p/test-cases?caseId=tc-1',
    navigation: { caseId: 'tc-1' },
    pluginId: 'com.wharttest.test-cases',
  });

  // 没有参数就是干净的页面地址（不拖一个 `?`）。
  assert.equal(buildPluginNavTarget(entries, 'com.wharttest.requirements', undefined)?.href, '/projects/p1/p/requirements');
  // 参数全被清洗掉：同样不留 `?`，navigation 为空。
  assert.deepEqual(buildPluginNavTarget(entries, 'com.wharttest.requirements', { 'bad key': 'v' }), {
    href: '/projects/p1/p/requirements',
    navigation: {},
    pluginId: 'com.wharttest.requirements',
  });

  // 不认识的 pluginId / 空值 / 大小写不同 / 带空白的 id 一律不跳。
  for (const pluginId of ['', '   ', 'com.acme.other', 'COM.WHARTTEST.TEST-CASES', undefined, 42]) {
    assert.equal(buildPluginNavTarget(entries, pluginId, { caseId: 'tc-1' }), null, String(pluginId));
  }
  // 目标是插件归属 ID（不是页面 id / slug），只按归匹配。
  assert.equal(buildPluginNavTarget([{ pluginId: 'com.acme.x', path: '' }], 'com.acme.x', {}), null);
});

test('PluginIframe 的 host.navigate 分支：只走宿主路由、目标来自 composition、参数经 host.context 下发', () => {
  const iframeSrc = fs.readFileSync(path.join(webSrc, 'host/PluginIframe.tsx'), 'utf8');
  const branch = /if \(method === 'host\.navigate'\) \{([\s\S]*?)\r?\n {10}\}/.exec(iframeSrc);
  assert.ok(branch, 'PluginIframe 缺少 host.navigate 分支');
  const body = branch[1];

  // 目标页只从当前项目的 composition 解析（未装 / 未授权 → 没有条目 → 拒绝）。
  assert.match(body, /buildProjectPluginNavEntries\(compositionRef\.current, pid\)/);
  assert.match(body, /buildPluginNavTarget\(/);
  assert.match(body, /if \(!target\) \{\s*throw new Error\('Plugin page is not available'\);\s*\}/);
  // 没有项目上下文（平台层 / 卡片以外的地方）同样拒绝。
  assert.match(body, /throw new Error\('Project context is required'\)/);
  // 草稿预览禁用（草稿没有已安装身份）。
  assert.match(body, /isDraftBridgeBasePath\(bridgeRoot\)/);
  // 纯宿主页面内的跳转：不发任何请求，宿主用 navigate 切路由。
  assert.doesNotMatch(body, /requestWithBridgeAuth|api\.request|fetch\(/);
  assert.match(body, /window\.setTimeout\(\(\) => navigate\(target\.href, params\.replace === true\), 0\)/);

  // 参数不进插件资产 URL：PluginIframe 拿 navigation 拼进 host.context。
  assert.match(iframeSrc, /navigation\?: Readonly<Record<string, string>> \| null;/);
  assert.match(iframeSrc, /\.\.\.\(navigationRef\.current \? \{ navigation: \{ \.\.\.navigationRef\.current \} \} : \{\}\),/);
  // 页面已经开着时参数变了（点通知、跳到本页的 host.navigate：路由只换查询串、页面不重挂）：
  // 宿主按稳定键判断「真的变了」，向 iframe 补推一次 host.context.changed，否则页面收不到新的定位参数。
  assert.match(iframeSrc, /const navigationDigest = pluginNavigationKey\(navigation\);/);
  assert.match(
    iframeSrc,
    /topic: 'host\.context\.changed',\s*payload: buildHostContextSnapshot\(\),\s*\}\);\s*\}, \[[\s\S]*?\bnavigationDigest,\s*buildHostContextSnapshot,\s*\]\);/,
  );
  const pageSrc = fs.readFileSync(path.join(webSrc, 'host/PluginPage.tsx'), 'utf8');
  assert.match(pageSrc, /readPluginNavigation\(locationPath\)/);
  assert.match(pageSrc, /navigation=\{navigation\}/);
  // 插件静态资源 URL 的两种形态由服务端决定，宿主编排层不往前拼查询串。
  assert.doesNotMatch(pageSrc, /\$\{iframeUrl\}\?/);
});

test('契约文档写明 host.navigate 的声明方式与参数通道', () => {
  const contractDoc = fs.readFileSync(path.join(repoRoot, 'docs/前端插件契约.md'), 'utf8');
  const start = contractDoc.indexOf('`host.navigate`');
  assert.ok(start >= 0, 'FRONTEND-PLUGIN-CONTRACT.md §5 没有 host.navigate');
  const section = contractDoc.slice(start, start + 2000);
  for (const token of ['client.apiAllowlist', 'pluginId', 'query', 'host.context', 'navigation']) {
    assert.ok(section.includes(token), `contract is missing ${token}`);
  }
});
