/**
 * 项目管理页「卡片 / 列表」视图切换：
 * - 偏好按账号存服务端（/api/v1/me/ui-prefs/projects-view-mode，零依赖叶子 ProjectsPage.viewPreference.ts，
 *   这里直接驱动纯函数与读写；localStorage 仅作首帧缓存与迁移源）；
 * - 服务端读回覆盖 / 无值首次迁移 / 失败回落本地缓存 / 代数与序号竞态都直接驱动（口径同 host/navOrderSync）；
 * - 工具条 Segmented 切换、默认卡片流、刷新后保持（页面接线读源码做文本守卫）；
 * - 列表视图与卡片共用同一组能力位与动作回调，不另起第二份权限判断。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { PROJECTS_COPY } from '../src/pages/projects/ProjectsPage.i18n.ts';
import {
  createProjectViewSync,
  parseProjectViewPreferences,
  projectViewKey,
  projectViewServerPlan,
  projectViewServerValueMayApply,
  readProjectViewMode,
  resolveProjectViewMode,
  withProjectViewMode,
  writeProjectViewMode,
  PROJECT_VIEW_MODES,
  PROJECT_VIEW_PREF_PATH,
  type ProjectViewPrefRequest,
  type ProjectViewMode,
} from '../src/pages/projects/ProjectsPage.viewPreference.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

/* ---------- 偏好叶子：解析与回落 ---------- */

test('视图偏好解析：JSON 损坏 / 形状不符 / 非法值都视为空，合法值原样保留', () => {
  assert.deepEqual(parseProjectViewPreferences(null), {});
  assert.deepEqual(parseProjectViewPreferences(''), {});
  assert.deepEqual(parseProjectViewPreferences('not json'), {});
  assert.deepEqual(parseProjectViewPreferences('["list"]'), {}, '数组不是合法形状');
  assert.deepEqual(parseProjectViewPreferences('"list"'), {}, '裸字符串不是合法形状');
  assert.deepEqual(parseProjectViewPreferences('{"u1":"grid","u2":"list"}'), { u2: 'list' }, '非法模式被丢弃');
  assert.deepEqual(parseProjectViewPreferences('{"u1":"list"}'), { u1: 'list' });
});

test('视图回落：没存过 / 非法模式都回「卡片」，合法模式原样生效', () => {
  assert.equal(resolveProjectViewMode({}, 'u1'), 'cards');
  assert.equal(resolveProjectViewMode({ u1: 'list' }, 'u1'), 'list');
  assert.equal(resolveProjectViewMode({ u1: 'grid' as ProjectViewMode }, 'u1'), 'cards', '不可能从解析层出来，防御性回落');
  for (const mode of PROJECT_VIEW_MODES) {
    assert.ok(mode === 'cards' || mode === 'list');
  }
});

test('偏好键按账号分：不同账号互不覆盖，没拿到账号时归空键', () => {
  assert.equal(projectViewKey('u1'), 'u1');
  assert.equal(projectViewKey(null), '');
  assert.equal(projectViewKey(undefined), '');
});

test('withProjectViewMode：只改一个键，别的账号刚写的项原样保留（后写者胜）', () => {
  const next = withProjectViewMode('{"u1":"list","u2":"cards"}', 'u1', 'cards');
  assert.deepEqual(next, { u1: 'cards', u2: 'cards' });
  const fromCorrupt = withProjectViewMode('broken{', 'u1', 'list');
  assert.deepEqual(fromCorrupt, { u1: 'list' }, '原文损坏按空表起算');
});

/* ---------- 偏好叶子：localStorage 读写（node 里 stub globalThis.localStorage）---------- */

/** 最小 localStorage 替身：可选地让读写抛错，模拟隐私模式 / 配额失败。 */
function stubStorage(options: { failGet?: boolean; failSet?: boolean } = {}): Record<string, string> {
  const bag: Record<string, string> = {};
  const fake = {
    getItem: (key: string) => {
      if (options.failGet) throw new Error('storage unavailable');
      return Object.prototype.hasOwnProperty.call(bag, key) ? bag[key] : null;
    },
    setItem: (key: string, value: string) => {
      if (options.failSet) throw new Error('storage unavailable');
      bag[key] = value;
    },
  };
  (globalThis as Record<string, unknown>).localStorage = fake;
  return bag;
}

test('视图偏好持久化：切换即写 localStorage，重读（模拟刷新后的新进程）保持一致', () => {
  const bag = stubStorage();
  assert.equal(readProjectViewMode('u1'), 'cards', '默认卡片视图');
  writeProjectViewMode('u1', 'list');
  assert.deepEqual(JSON.parse(bag['wharttest.projects.view.v1']!), { u1: 'list' });
  assert.equal(readProjectViewMode('u1'), 'list', '刷新后按本地偏好恢复列表视图');
});

test('视图偏好按账号隔离：u2 没选过仍是卡片，u1 的列表不影响别人', () => {
  stubStorage();
  writeProjectViewMode('u1', 'list');
  assert.equal(readProjectViewMode('u2'), 'cards');
  assert.equal(readProjectViewMode(null), 'cards');
});

test('storage 不可用（隐私模式 / 配额）：读回卡片、写不抛，页面会话内由 setState 兜住', () => {
  stubStorage({ failGet: true, failSet: true });
  assert.equal(readProjectViewMode('u1'), 'cards');
  assert.doesNotThrow(() => writeProjectViewMode('u1', 'list'));
});


/* ---------- 服务端同步：落地方案与回灌守卫（纯函数） ---------- */

test('projectViewServerPlan：白名单内 apply、缺值 migrate、白名单外 keep（保持本地缓存）', () => {
  assert.deepEqual(projectViewServerPlan('list'), { action: 'apply', mode: 'list' });
  assert.deepEqual(projectViewServerPlan('cards'), { action: 'apply', mode: 'cards' });
  assert.deepEqual(projectViewServerPlan(null), { action: 'migrate' });
  assert.deepEqual(projectViewServerPlan(undefined), { action: 'migrate' });
  assert.deepEqual(projectViewServerPlan('grid'), { action: 'keep' }, '白名单外的服务端值不迁移不覆盖');
  assert.deepEqual(projectViewServerPlan(42), { action: 'keep' });
});

test('回灌守卫：GET 发起后发生过本地写（序号变了），服务端值不允许覆盖本地缓存', () => {
  assert.ok(projectViewServerValueMayApply(3, 3));
  assert.ok(!projectViewServerValueMayApply(3, 4));
});

/* ---------- 服务端同步：bind / noteLocalWrite（node 里注入请求替身） ---------- */

/** 请求替身：记录调用并返回可控 Promise（resolve / reject 由测试显式触发）。 */
function stubRequest(): {
  request: ProjectViewPrefRequest;
  calls: { path: string; init: Record<string, unknown>; resolve: (value: unknown) => void; reject: (reason: unknown) => void }[];
} {
  const calls: { path: string; init: Record<string, unknown>; resolve: (value: unknown) => void; reject: (reason: unknown) => void }[] = [];
  const request: ProjectViewPrefRequest = (path, init) =>
    new Promise((resolve, reject) => {
      calls.push({ path, init: init as Record<string, unknown>, resolve, reject });
    });
  return { request, calls };
}

/** 冲掉同步链路的全部微任务（GET 的 then 链 / 迁移 PUT）。 */
const tick = () => new Promise<void>((resolve) => setImmediate(resolve));

test('绑定账号 GET：服务端有值 → 覆盖本地缓存并触发 onApply 让页面重读', async () => {
  const bag = stubStorage();
  const { request, calls } = stubRequest();
  const sync = createProjectViewSync(request);
  let applied = 0;
  const unbind = sync.bind('u1', () => { applied += 1; });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, PROJECT_VIEW_PREF_PATH);
  assert.equal(calls[0].init.method, undefined, 'GET 默认不带 method');
  assert.equal(calls[0].init.authRedirect, false);
  calls[0].resolve({ key: 'projects-view-mode', value: 'list' });
  await tick();
  assert.equal(applied, 1);
  assert.deepEqual(JSON.parse(bag['wharttest.projects.view.v1']!), { u1: 'list' }, '本地缓存被服务端值覆盖');
  unbind();
});

test('服务端没值：把本地现有偏好作为首次迁移 PUT 上去（keepalive / authRedirect:false / readOnly:true）', async () => {
  const bag = stubStorage();
  writeProjectViewMode('u1', 'list');
  const { request, calls } = stubRequest();
  const sync = createProjectViewSync(request);
  let applied = 0;
  const unbind = sync.bind('u1', () => { applied += 1; });
  calls[0].resolve({ key: 'projects-view-mode', value: null });
  await tick();
  assert.equal(applied, 0, '迁移不触发 onApply');
  assert.equal(calls.length, 2);
  assert.equal(calls[1].path, PROJECT_VIEW_PREF_PATH);
  assert.equal(calls[1].init.method, 'PUT');
  assert.deepEqual(calls[1].init.json, { value: 'list' });
  assert.equal(calls[1].init.keepalive, true);
  assert.equal(calls[1].init.authRedirect, false);
  assert.equal(calls[1].init.readOnly, true);
  assert.equal(readProjectViewMode('u1'), 'list');
  unbind();
});

test('GET 失败（未登录 / 离线 / 5xx）：静默回落本地缓存，不迁移、不回调、不弹错', async () => {
  const bag = stubStorage();
  writeProjectViewMode('u1', 'list');
  const { request, calls } = stubRequest();
  const sync = createProjectViewSync(request);
  let applied = 0;
  const unbind = sync.bind('u1', () => { applied += 1; });
  calls[0].reject(new Error('network down'));
  await tick();
  assert.equal(calls.length, 1, '失败后不再补发写请求');
  assert.equal(applied, 0);
  assert.equal(readProjectViewMode('u1'), 'list', '本地缓存原样保留');
  unbind();
});

test('服务端值白名单外：保持本地缓存静默使用，不覆盖也不迁移', async () => {
  const bag = stubStorage();
  writeProjectViewMode('u1', 'list');
  const { request, calls } = stubRequest();
  const sync = createProjectViewSync(request);
  let applied = 0;
  const unbind = sync.bind('u1', () => { applied += 1; });
  calls[0].resolve({ value: 'grid' });
  await tick();
  assert.equal(calls.length, 1, '不做首次迁移');
  assert.equal(applied, 0);
  assert.equal(readProjectViewMode('u1'), 'list', '本地缓存原样保留');
  unbind();
});

test('序号竞态：GET 在途时本地又写了 → 服务端旧值不落地，不盖掉更新的本地选择', async () => {
  const bag = stubStorage();
  writeProjectViewMode('u1', 'list');
  const { request, calls } = stubRequest();
  const sync = createProjectViewSync(request);
  let applied = 0;
  const unbind = sync.bind('u1', () => { applied += 1; });
  sync.noteLocalWrite('u1');
  assert.equal(calls.length, 2, 'GET 之外还有一笔本地写触发的 PUT');
  calls[0].resolve({ value: 'cards' });
  await tick();
  assert.equal(applied, 0, '旧服务端值被序号守卫丢弃');
  assert.equal(readProjectViewMode('u1'), 'list', '本地缓存保持更新后的选择');
  unbind();
});

test('代数竞态：解绑 / 换账号后晚到的 GET 落地被丢弃', async () => {
  const bag = stubStorage();
  const { request, calls } = stubRequest();
  const sync = createProjectViewSync(request);
  let applied = 0;
  const unbind = sync.bind('u1', () => { applied += 1; });
  unbind();
  calls[0].resolve({ value: 'list' });
  await tick();
  assert.equal(applied, 0);
  assert.equal(bag['wharttest.projects.view.v1'], undefined, '解绑后旧账号的读回不写缓存');

  const unbind2 = sync.bind('u2', () => { applied += 1; });
  assert.equal(calls.length, 2, '换账号重新 GET');
  calls[0].resolve({ value: 'cards' });
  await tick();
  assert.equal(applied, 0, '旧一轮绑定的 GET 结果被代数丢弃');
  calls[1].resolve({ value: 'list' });
  await tick();
  assert.equal(applied, 1, '新一轮绑定的 GET 正常落地');
  assert.equal(readProjectViewMode('u2'), 'list');
  unbind2();
});

test('切换即推服务端：本地写 + 立即 PUT（keepalive），PUT 失败静默不影响本地', async () => {
  const bag = stubStorage();
  writeProjectViewMode('u1', 'list');
  const { request, calls } = stubRequest();
  const sync = createProjectViewSync(request);
  sync.noteLocalWrite('u1');
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].init.json, { value: 'list' }, 'PUT 载荷取自本地缓存');
  assert.equal(calls[0].init.keepalive, true);
  assert.equal(calls[0].init.authRedirect, false);
  assert.equal(calls[0].init.readOnly, true);
  calls[0].reject(new Error('offline'));
  await tick();
  assert.equal(readProjectViewMode('u1'), 'list', 'PUT 失败本地缓存不受影响');

  sync.noteLocalWrite(null);
  assert.equal(calls.length, 1, '没拿到账号时不推服务端');
});

test('绑定空账号（未登录）：不发 GET，只按本地缓存回落', () => {
  stubStorage();
  const { request, calls } = stubRequest();
  const sync = createProjectViewSync(request);
  const unbind = sync.bind(null, () => {});
  assert.equal(calls.length, 0);
  unbind();
});

/* ---------- i18n 双语对称 ---------- */

test('视图切换文案 zh / en 键对称：aria 与卡片 / 列表标签都成对维护', () => {
  for (const language of ['zh', 'en'] as const) {
    const copy = PROJECTS_COPY[language];
    assert.ok(copy.viewSwitchAria.length > 0);
    assert.ok(copy.viewLabels.cards.length > 0);
    assert.ok(copy.viewLabels.list.length > 0);
  }
  assert.deepEqual(Object.keys(PROJECTS_COPY.zh.viewLabels), Object.keys(PROJECTS_COPY.en.viewLabels));
});

/* ---------- 页面接线（读源码做文本守卫）---------- */

test('工具条视图切换：Segmented + 双语 aria，选项由常量顺序数组 map 生成，默认卡片流', () => {
  const parts = read('pages/projects/ProjectsPage.parts.tsx');
  assert.match(parts, /const VIEW_ORDER: ProjectViewMode\[\] = \["cards", "list"\];/);
  assert.match(
    parts,
    /<Segmented<ProjectViewMode>[\s\S]*?aria-label=\{copy\.viewSwitchAria\}[\s\S]*?value=\{view\}[\s\S]*?onChange=\{onViewChange\}/,
  );
  assert.match(parts, /options=\{VIEW_ORDER\.map\(\(value\) => \(\{/, '选项不允许在 JSX 里散写');
  const page = read('pages/projects/ProjectsPage.tsx');
  assert.match(page, /const \[view, setView\] = useState<ProjectViewMode>\(\(\) => readProjectViewMode\(user\?\.id\)\);/);
});

test('切换即按账号写本地偏好；账号 id 变化后按新账号重读', () => {
  const page = read('pages/projects/ProjectsPage.tsx');
  assert.match(
    page,
    /const changeView = useCallback\(\s*\(next: ProjectViewMode\) => \{\s*setView\(next\);\s*writeProjectViewMode\(user\?\.id, next\);/,
  );
  assert.match(page, /useEffect\(\(\) => \{\s*setView\(readProjectViewMode\(user\?\.id\)\);\s*\}, \[user\?\.id\]\);/);
});

test('视图偏好按账号走服务端：页面注入 apiRequest、user?.id 变化即重绑 GET 读回，本地写即推服务端', () => {
  const page = read('pages/projects/ProjectsPage.tsx');
  assert.match(page, /const projectViewSync = createProjectViewSync\(apiRequest\);/, '请求函数由页面注入（apiRequest，不裸调 fetch）');
  assert.match(
    page,
    /useEffect\(\s*\(\) => projectViewSync\.bind\(user\?\.id \?\? null, \(\) => setView\(readProjectViewMode\(user\?\.id\)\)\),\s*\[user\?\.id\],\s*\);/,
    '绑定随 user?.id 变化重挂：GET 读回按账号走 /api/v1/me/ui-prefs',
  );
  assert.match(page, /projectViewSync\.noteLocalWrite\(user\?\.id \?\? null\);/, '本地写落定即推服务端');
});

test('两种视图共用同一数据分支：卡片流 JSX 原样保留，列表只在 view 分支里出现；空态与筛选在分支外共享', () => {
  const page = read('pages/projects/ProjectsPage.tsx');
  const tableAt = page.indexOf('<ProjectsTable');
  const listAt = page.indexOf('<ProjectsList');
  assert.ok(tableAt > -1 && listAt > -1, '两个视图组件都在页面里');
  assert.match(page, /\{view === 'list' \? \(\s*<ProjectsList/, '列表走视图分支');
  // 卡片流本身没被重排：仍由 projects.map 驱动 ProjectCard。
  const parts = read('pages/projects/ProjectsPage.parts.tsx');
  assert.match(parts, /projects\.map\(\(project\) => \(\s*<ProjectCard/);
  // 空态（ProjectsEmpty）在视图分支外，两种视图同一个空态。
  const emptyAt = page.indexOf('<ProjectsEmpty');
  assert.ok(emptyAt > -1 && emptyAt < Math.min(tableAt, listAt));
  // 搜索 / 状态筛选是工具条状态（status / keyword），不属于任何一个视图分支；
  // 接的是页面的 changeStatus / changeKeyword（筛选变化同时把分页拨回第 1 页，ProjectsPage.listing）。
  assert.match(page, /<ProjectsToolbar[\s\S]*?onStatusChange=\{changeStatus\}[\s\S]*?onKeywordChange=\{changeKeyword\}/);
});

test('列表视图用 AppTable 封装并带行泛型，不直接用 antd Table', () => {
  const list = read('pages/projects/ProjectsPage.list.tsx');
  assert.match(list, /import \{ AppTable \} from "\.\.[\.\/]*components";/);
  assert.match(list, /<AppTable<Project>[\s\S]*?rowKey="id"/);
  assert.doesNotMatch(list, /import \{[^}]*\bTable\b[^}]*\} from ["']antd["']/);
});

test('列表行：项目名称链接点击进入项目、负责人 / 最近时间列与卡片同一来源', () => {
  const list = read('pages/projects/ProjectsPage.list.tsx');
  assert.match(list, /title: copy\.table\.project,[\s\S]*?onEnter\(project\);/);
  assert.match(list, /projectPath\(project\.id, "project-overview"\)/);
  assert.match(list, /APP_BASE\}/);
  assert.match(
    list,
    /resolveOwnerAvatarIdentity\(\s*project,\s*membersByProject\?\.\[project\.id\],\s*currentUser,\s*\)/,
    '负责人头像走卡片同一叶子',
  );
  // 最近时间与卡片完全同口径（fix-proj-time）：formatShortTimestamp 上屏、formatFullTimestamp 做 title，原始串不直接上屏。
  assert.ok(list.includes('formatShortTimestamp(project.updatedAt)'), '列表时间用卡片同一本地时区紧凑文案');
  assert.match(list, /title=\{formatFullTimestamp\(project\.updatedAt\)\}/, 'hover 提示用卡片同一完整文案');
  assert.doesNotMatch(list, /\{project\.updatedAt\}/, '不把后端原始时间串直接上屏');
  assert.match(list, /title: copy\.table\.updatedAt,/);
});

test('列表动作与卡片完全同一组能力位与回调：不做任何本地权限判断', () => {
  const list = read('pages/projects/ProjectsPage.list.tsx');
  assert.match(list, /if \(canEdit \|\| canManagePolicy\) \{/, '编辑与卡片同一入口（含只管策略的进抽屉）');
  assert.match(list, /if \(canManageMembers\) \{/);
  assert.match(list, /if \(canArchive\) \{\s*if \(archived\) \{/, '归档 / 恢复二选一与卡片一致');
  assert.match(list, /if \(canDelete\) \{[\s\S]*?danger: true/);
  assert.doesNotMatch(list, /useComposition|CAP\.|holds\(/, '不引入第二份能力位来源');
});

test('列表动作全部行内文本按钮展示（默认尺寸），不再收纳「三个点」更多', () => {
  const list = read('pages/projects/ProjectsPage.list.tsx');
  assert.match(list, /const actionItems: ProjectActionItem\[\] = \[\];/);
  assert.match(list, /\{actionItems\.map\(\(item\) => \(/);
  assert.doesNotMatch(list, /<Dropdown/);
  assert.match(list, /variant="text"\s*color="default"/);
  assert.doesNotMatch(list, /size="small"/, '行内按钮不写 small 档');
});

test('页面给列表传的是与卡片同一组能力位 prop（canEdit..canManagePolicy 一个不少）', () => {
  const page = read('pages/projects/ProjectsPage.tsx');
  const props = ['canEdit', 'canArchive', 'canDelete', 'canManageMembers', 'canManagePolicy'];
  for (const name of props) {
    assert.match(page, new RegExp('<ProjectsList[\\s\\S]*?' + name + '=\\{' + name + '\\}'), 'ProjectsList 缺 ' + name);
    assert.match(page, new RegExp('<ProjectsTable[\\s\\S]*?' + name + '=\\{' + name + '\\}'), 'ProjectsTable 缺 ' + name);
  }
});
