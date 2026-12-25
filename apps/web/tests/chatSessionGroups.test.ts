import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { register } from 'node:module';
import test from 'node:test';
import type { AgentWakeupRun, ChatSessionSummary } from '../src/pages/chat/ChatPage.types.ts';
import { partitionMainSession } from '../src/pages/chat/chatMainSession.ts';
import { isWakeupRunDelivered, resolveLiveEventSessionId } from '../src/pages/chat/chatLiveEvents.ts';

// 源码按 bundler 解析写相对导入（'./chatTime'），Node ESM 不补扩展名：
// 注册一个只给相对导入补 .ts 的 resolve hook，让 node:test 直接驱动被测模块。
register(
  `data:text/javascript,${encodeURIComponent(
    `export async function resolve(specifier, context, nextResolve) {
      if (specifier.startsWith('.') && !/\\.[a-z]+$/i.test(specifier)) {
        try {
          return await nextResolve(specifier + '.ts', context);
        } catch {
          /* 不是 .ts 文件：按原样解析 */
        }
      }
      return nextResolve(specifier, context);
    }`,
  )}`,
  import.meta.url,
);

const {
  DEFAULT_SESSION_VIEW_PREFERENCE,
  SESSION_VIEW_PREFERENCE_KEY,
  buildChatSessionGroups,
  clearSearchSessionGroupCollapse,
  collectSessionProjectOptions,
  createSessionGroupCollapseState,
  filterChatSessions,
  filterChatSessionsByProject,
  formatWakeupTriggerLabel,
  hasSessionProject,
  groupChatSessionsBy,
  isSessionGroupOpen,
  isSystemSession,
  loadSessionViewPreference,
  mergeChatProjectFilterOptions,
  normalizeSessionViewPreference,
  parseSessionViewPreference,
  resolveSessionOrigin,
  resolveSessionProjectLabel,
  resolveSessionProjectTag,
  saveSessionViewPreference,
  sessionViewPreferenceKey,
  setSessionGroupOpen,
  sortChatSessions,
} = await import('../src/pages/chat/ChatPage.sessionGroups.ts');

type Fixture = Pick<ChatSessionSummary, 'id' | 'title'> & Partial<ChatSessionSummary>;

function session(fixture: Fixture): ChatSessionSummary {
  return fixture;
}

// 固定「现在」：2026-12-03 16:00（本地），时间分档与排序都相对它推导。
const NOW = new Date(2026, 11, 3, 16, 0, 0).getTime();

const MAIN = session({ id: 'main', title: '主会话', kind: 'main', deletable: false, group: '今天', updatedAt: '刚刚' });
const A = session({
  id: 'a',
  title: 'A 需求梳理',
  group: '今天',
  updatedAt: '刚刚',
  projectId: 'p1',
  projectName: 'Alpha',
  createdAt: new Date(NOW - 10 * 60_000).toISOString(),
});
const B = session({ id: 'b', title: 'B 周报', group: '昨天', updatedAt: '昨天 09:30', projectId: 'p2', projectName: 'Beta' });
const C = session({
  id: 'c',
  title: '晨报',
  group: '近 7 天',
  updatedAt: '3 天前',
  origin: 'system',
  kind: 'system',
  wakeupId: 'w1',
  wakeupName: '晨报',
  triggerType: 'cron',
  unreadCount: 2,
});
const D = session({ id: 'd', title: 'D', group: '近 30 天', updatedAt: '12-01 08:00', projectId: 'p2' });
const E = session({
  id: 'e',
  title: 'E',
  group: '一个月前',
  updatedAt: '2026-11-20 10:00',
  createdAt: '2026-11-01T09:00:00.000Z',
});
const F = session({ id: 'f', title: 'F 同步', group: '近 7 天', updatedAt: '5 天前', origin: 'system', triggerType: 'repo_sync', wakeupId: 'w2' });
const G = session({ id: 'g', title: 'G', group: '今天', updatedAt: '刚刚', kind: 'system', triggerType: 'once' });

/** 输入顺序故意不是任何一种排序：排序必须由被测函数完成。 */
const TOPICS: ChatSessionSummary[] = [C, A, F, B, E, D, G];
const ids = (items: ReadonlyArray<{ id: string }>) => items.map((item) => item.id);
const keysOf = (groups: ReadonlyArray<{ key: string }>) => groups.map((group) => group.key);

test('origin 缺省按用户对话，kind: system 兼容识别为系统执行；主会话既不是系统会话也不进分组输入', () => {
  assert.equal(resolveSessionOrigin({}), 'user');
  assert.equal(resolveSessionOrigin({ origin: 'user', kind: 'system' }), 'user');
  assert.equal(resolveSessionOrigin({ kind: 'system' }), 'system');
  assert.equal(resolveSessionOrigin({ origin: ' system ' }), 'system');
  assert.equal(isSystemSession(E), false);
  assert.equal(isSystemSession(G), true);
  assert.equal(isSystemSession(MAIN), false);
  assert.equal(isSystemSession(null), false);
});

test('筛选：all 原样复制、user 只留 origin≠system、system 只留 origin=system', () => {
  assert.deepEqual(ids(filterChatSessions(TOPICS, 'all')), ['c', 'a', 'f', 'b', 'e', 'd', 'g']);
  assert.deepEqual(ids(filterChatSessions(TOPICS, 'user')), ['a', 'b', 'e', 'd']);
  assert.deepEqual(ids(filterChatSessions(TOPICS, 'system')), ['c', 'f', 'g']);
  assert.deepEqual(filterChatSessions([], 'system'), []);
  assert.notEqual(filterChatSessions(TOPICS, 'all'), TOPICS);
});

test('排序：最近更新保持服务端顺序；最近创建按 createdAt 倒序，缺 createdAt 回落 updatedAt 文案', () => {
  assert.deepEqual(ids(sortChatSessions(TOPICS, 'updated', NOW)), ['c', 'a', 'f', 'b', 'e', 'd', 'g']);
  // g（刚刚）→ a（10 分钟前）→ b（昨天 09:30）→ d（12-01 08:00）→ c（3 天前）→ f（5 天前）→ e（createdAt 11-01）
  assert.deepEqual(ids(sortChatSessions(TOPICS, 'created', NOW)), ['g', 'a', 'b', 'd', 'c', 'f', 'e']);
  // 解析不出任何时间的会话排在末尾并保持相对顺序
  const unknownA = session({ id: 'x1', title: 'x1' });
  const unknownB = session({ id: 'x2', title: 'x2', updatedAt: '稍后' });
  assert.deepEqual(
    ids(sortChatSessions([unknownA, B, unknownB], 'created', NOW)),
    ['b', 'x1', 'x2'],
  );
});

test('按时间分组复用 chatTime 分档与文案：空档不输出，组内保持排序后的顺序', () => {
  const zh = groupChatSessionsBy(TOPICS, 'time', 'zh', NOW);
  assert.deepEqual(zh.map((group) => [group.key, group.label, ids(group.items)]), [
    ['today', '今天', ['a', 'g']],
    ['yesterday', '昨天', ['b']],
    ['last7days', '近 7 天', ['c', 'f']],
    ['last30days', '近 30 天', ['d']],
    ['overMonth', '一个月前', ['e']],
  ]);
  assert.equal(zh[4].defaultCollapsed, true);
  assert.equal(zh[0].defaultCollapsed, false);
  assert.equal(zh.every((group) => group.implicit === false), true);

  const en = groupChatSessionsBy(TOPICS, 'time', 'en', NOW);
  assert.deepEqual(
    en.map((group) => group.label),
    ['Today', 'Yesterday', 'Last 7 days', 'Last 30 days', 'Over a month ago'],
  );

  // 排序先于分组：「今天」里最近创建把 g（刚刚）排到 a 前面
  const sortedToday = buildChatSessionGroups(
    TOPICS,
    { groupBy: 'time', sortBy: 'created', filter: 'all', projectFilter: '' },
    'zh',
    NOW,
  );
  assert.deepEqual(ids(sortedToday[0].items), ['g', 'a']);
  // 没有任何会话 → 没有分组
  assert.deepEqual(groupChatSessionsBy([], 'time', 'zh', NOW), []);
});

test('按项目分组：projectName 缺省回落 projectId、无项目归「平台层 / Platform」，组按名排序', () => {
  assert.equal(resolveSessionProjectLabel(A, 'zh'), 'Alpha');
  assert.equal(resolveSessionProjectLabel(D, 'zh'), 'p2');
  assert.equal(resolveSessionProjectLabel({ projectName: '   ' }, 'en'), 'Platform');
  assert.equal(resolveSessionProjectLabel({}, 'zh'), '平台层');

  // zh 排序走 ICU 拼音校对：汉字组排在拉丁名之前，再各自按名排序
  const zh = groupChatSessionsBy(TOPICS, 'project', 'zh', NOW);
  assert.deepEqual(keysOf(zh), ['平台层', 'Alpha', 'Beta', 'p2']);
  assert.deepEqual(zh.map((group) => [group.label, ids(group.items)]), [
    ['平台层', ['c', 'f', 'e', 'g']],
    ['Alpha', ['a']],
    ['Beta', ['b']],
    ['p2', ['d']],
  ]);
  const en = groupChatSessionsBy(TOPICS, 'project', 'en', NOW);
  assert.deepEqual(en.map((group) => group.label), ['Alpha', 'Beta', 'p2', 'Platform']);
  assert.equal(en[3].implicit, false);
  assert.equal(en[3].defaultCollapsed, false);
});

test('按触发方式分组：固定「用户对话 / 系统执行」两组，空组不输出', () => {
  const zh = groupChatSessionsBy(TOPICS, 'origin', 'zh', NOW);
  assert.deepEqual(zh.map((group) => [group.key, group.label, ids(group.items)]), [
    ['user', '用户对话', ['a', 'b', 'e', 'd']],
    ['system', '系统执行', ['c', 'f', 'g']],
  ]);
  const en = groupChatSessionsBy(TOPICS, 'origin', 'en', NOW);
  assert.deepEqual(en.map((group) => group.label), ['User chats', 'System runs']);
  // 先筛选再分组：只剩系统会话时「用户对话」组不输出
  const onlySystem = buildChatSessionGroups(
    TOPICS,
    { groupBy: 'origin', sortBy: 'updated', filter: 'system', projectFilter: '' },
    'zh',
    NOW,
  );
  assert.deepEqual(keysOf(onlySystem), ['system']);
  assert.deepEqual(ids(onlySystem[0].items), ['c', 'f', 'g']);
});

test('不分组：单个隐式组（无标签、不可折叠），空输入不输出', () => {
  const groups = groupChatSessionsBy(TOPICS, 'none', 'zh', NOW);
  assert.equal(groups.length, 1);
  assert.deepEqual(
    { key: groups[0].key, label: groups[0].label, implicit: groups[0].implicit, defaultCollapsed: groups[0].defaultCollapsed },
    { key: 'all', label: '', implicit: true, defaultCollapsed: false },
  );
  assert.deepEqual(ids(groups[0].items), ['c', 'a', 'f', 'b', 'e', 'd', 'g']);
  assert.deepEqual(groupChatSessionsBy([], 'none', 'zh', NOW), []);
});

test('四种分组 × 两种排序 × 三种筛选：筛选先于分组，排序先于分组，输入不被修改', () => {
  const groupBys = ['time', 'project', 'origin', 'none'] as const;
  const sortBys = ['updated', 'created'] as const;
  const filters = ['all', 'user', 'system'] as const;
  const expectedVisible = {
    all: new Set(['a', 'b', 'c', 'd', 'e', 'f', 'g']),
    user: new Set(['a', 'b', 'd', 'e']),
    system: new Set(['c', 'f', 'g']),
  };
  const expectedOrder = {
    updated: ['c', 'a', 'f', 'b', 'e', 'd', 'g'],
    created: ['g', 'a', 'b', 'd', 'c', 'f', 'e'],
  };
  const snapshot = JSON.stringify(TOPICS);
  let combinations = 0;
  for (const groupBy of groupBys) {
    for (const sortBy of sortBys) {
      for (const filter of filters) {
        combinations += 1;
        const groups = buildChatSessionGroups(TOPICS, { groupBy, sortBy, filter, projectFilter: '' }, 'zh', NOW);
        const visible = groups.flatMap((group) => ids(group.items));
        // 每个会话最多出现一次、且只出现筛选集合里的会话
        assert.equal(new Set(visible).size, visible.length, `${groupBy}/${sortBy}/${filter}: duplicated session`);
        assert.deepEqual([...visible].sort(), [...expectedVisible[filter]].sort(), `${groupBy}/${sortBy}/${filter}`);
        // 组内顺序是全局排序结果的子序列
        const rank = expectedOrder[sortBy];
        for (const group of groups) {
          const positions = ids(group.items).map((id) => rank.indexOf(id));
          assert.deepEqual(positions, [...positions].sort((x, y) => x - y), `${groupBy}/${sortBy}/${filter}: order`);
        }
        // 分组头的键互不重复，且没有空组
        assert.equal(new Set(keysOf(groups)).size, groups.length);
        assert.equal(groups.every((group) => group.items.length > 0), true);
        // 项目分组下同一组的项目标签一致
        if (groupBy === 'project') {
          for (const group of groups) {
            for (const item of group.items) {
              assert.equal(resolveSessionProjectLabel(item, 'zh'), group.label);
            }
          }
        }
        if (groupBy === 'origin') {
          for (const group of groups) {
            assert.equal(group.items.every((item) => isSystemSession(item) === (group.key === 'system')), true);
          }
        }
      }
    }
  }
  assert.equal(combinations, 24);
  assert.equal(JSON.stringify(TOPICS), snapshot);
});

test('主会话不在分组输入内：partition 后主会话不会出现在任何分组里', () => {
  const { mainSession, topicSessions } = partitionMainSession([MAIN, ...TOPICS]);
  assert.equal(mainSession?.id, 'main');
  assert.equal(topicSessions.some((item) => item.id === 'main'), false);
  for (const groupBy of ['time', 'project', 'origin', 'none'] as const) {
    const groups = buildChatSessionGroups(
      topicSessions,
      { groupBy, sortBy: 'updated', filter: 'all', projectFilter: '' },
      'zh',
      NOW,
    );
    assert.equal(groups.some((group) => ids(group.items).includes('main')), false, groupBy);
  }
});

/* ---------------- 按项目筛选 ---------------- */

/** 两个项目下各有用户对话与系统执行会话，另有一笔没有项目归属的会话；输入顺序故意打乱。 */
const ALPHA_USER = session({ id: 'pa-u', title: 'Alpha 需求', group: '今天', updatedAt: '刚刚', projectId: 'p1', projectName: 'Alpha' });
const ALPHA_SYS = session({
  id: 'pa-s',
  title: '晨报',
  group: '近 7 天',
  updatedAt: '3 天前',
  origin: 'system',
  kind: 'system',
  wakeupId: 'w1',
  triggerType: 'cron',
  projectId: 'p1',
  projectName: 'Alpha',
});
const BETA_USER = session({ id: 'pb-u', title: 'Beta 周报', group: '昨天', updatedAt: '昨天 09:30', projectId: 'p2', projectName: 'Beta' });
const BETA_SYS = session({
  id: 'pb-s',
  title: '同步',
  group: '近 7 天',
  updatedAt: '5 天前',
  origin: 'system',
  triggerType: 'repo_sync',
  projectId: 'p2',
  projectName: 'Beta',
});
const NO_PROJECT = session({ id: 'pn', title: '平台层会话', group: '今天', updatedAt: '刚刚' });
const PROJECTS: ChatSessionSummary[] = [BETA_SYS, ALPHA_USER, NO_PROJECT, BETA_USER, ALPHA_SYS];

const view = (
  projectFilter: string,
  filter: 'all' | 'user' | 'system' = 'all',
  groupBy: 'time' | 'project' | 'origin' | 'none' = 'time',
) => ({ groupBy, sortBy: 'updated' as const, filter, projectFilter });
const visibleIds = (groups: ReadonlyArray<{ items: ReadonlyArray<{ id: string }> }>) =>
  groups.flatMap((group) => ids(group.items));

test('按项目筛选：只留项目名快照命中的会话；空串为全部项目；没有项目归属的会话只在全部项目下出现', () => {
  assert.deepEqual(ids(filterChatSessionsByProject(PROJECTS, 'Alpha', 'zh')), ['pa-u', 'pa-s']);
  assert.deepEqual(ids(filterChatSessionsByProject(PROJECTS, 'Beta', 'zh')), ['pb-s', 'pb-u']);
  assert.deepEqual(ids(filterChatSessionsByProject(PROJECTS, '', 'zh')), ids(PROJECTS));
  assert.deepEqual(ids(filterChatSessionsByProject(PROJECTS, '   ', 'zh')), ids(PROJECTS));
  assert.deepEqual(filterChatSessionsByProject(PROJECTS, undefined, 'zh'), PROJECTS);
  // 不存在的项目 / 「平台层」都不是可筛的项目：没有项目归属的会话没有项目名快照
  assert.deepEqual(ids(filterChatSessionsByProject(PROJECTS, 'Gamma', 'zh')), []);
  assert.deepEqual(ids(filterChatSessionsByProject(PROJECTS, '平台层', 'zh')), []);
  assert.deepEqual(filterChatSessionsByProject([], 'Alpha', 'zh'), []);
  // 缺名回落 projectId（与「按项目」分组的组键同一口径）；首尾空白不算筛选条件的一部分
  assert.deepEqual(ids(filterChatSessionsByProject([D], 'p2', 'zh')), ['d']);
  assert.deepEqual(ids(filterChatSessionsByProject([D], ' p2 ', 'zh')), ['d']);
  assert.equal(hasSessionProject(D), true);
  assert.equal(hasSessionProject(ALPHA_USER), true);
  assert.equal(hasSessionProject(NO_PROJECT), false);
  assert.equal(hasSessionProject({ projectId: '  ', projectName: ' ' }), false);
  assert.equal(hasSessionProject(null), false);
  // 返回的是新数组，输入不被修改
  assert.notEqual(filterChatSessionsByProject(PROJECTS, 'Alpha', 'zh'), PROJECTS);
  assert.equal(PROJECTS.length, 5);
});

test('项目筛选与触发方式筛选、搜索叠加：都先于分组和排序，筛完没有匹配就没有分组', () => {
  // 项目 × 触发方式
  assert.deepEqual(visibleIds(buildChatSessionGroups(PROJECTS, view('Alpha', 'system'), 'zh', NOW)), ['pa-s']);
  assert.deepEqual(visibleIds(buildChatSessionGroups(PROJECTS, view('Alpha', 'user'), 'zh', NOW)), ['pa-u']);
  // 没有项目归属的会话不归任何项目：按项目筛选时它不出现
  assert.deepEqual(buildChatSessionGroups([NO_PROJECT], view('Alpha'), 'zh', NOW), []);
  assert.deepEqual(visibleIds(buildChatSessionGroups(PROJECTS, view('Beta', 'user'), 'zh', NOW)), ['pb-u']);
  // 只剩系统会话的项目叠加「用户对话」：没有匹配，也就没有分组（界面落「没有匹配的会话」）
  assert.deepEqual(buildChatSessionGroups([BETA_SYS], view('Beta', 'user'), 'zh', NOW), []);
  // 搜索叠加：入参的会话已按关键字收窄（服务端 / 抽屉宿主过滤），项目筛选在其上再收窄
  const searched = PROJECTS.filter((item) => item.id !== 'pa-u');
  assert.deepEqual(visibleIds(buildChatSessionGroups(searched, view('Alpha'), 'zh', NOW)), ['pa-s']);
  assert.deepEqual(buildChatSessionGroups(searched.filter((item) => item.id !== 'pa-s'), view('Alpha'), 'zh', NOW), []);
  // 按项目分组 + 项目筛选：只剩该项目那一组（组头即项目名）；不分组时是单个隐式组
  const [betaGroup] = buildChatSessionGroups(PROJECTS, view('Beta', 'all', 'project'), 'zh', NOW);
  assert.deepEqual([betaGroup.label, ids(betaGroup.items)], ['Beta', ['pb-s', 'pb-u']]);
  const implicit = buildChatSessionGroups(PROJECTS, view('Beta', 'all', 'none'), 'zh', NOW);
  assert.equal(implicit.length, 1);
  assert.equal(implicit[0].implicit, true);
  assert.deepEqual(ids(implicit[0].items), ['pb-s', 'pb-u']);
  // 排序照常先于分组：最近创建把 Alpha 的用户对话（刚创建）排到系统会话前
  const alphaCreated = session({ ...ALPHA_USER, createdAt: new Date(NOW - 60_000).toISOString() });
  const alphaSysOld = session({ ...ALPHA_SYS, createdAt: '2026-11-01T09:00:00.000Z' });
  assert.deepEqual(
    ids(
      buildChatSessionGroups([alphaSysOld, alphaCreated], { ...view('Alpha', 'all', 'none'), sortBy: 'created' }, 'zh', NOW)[0]
        .items,
    ),
    ['pa-u', 'pa-s'],
  );
});

test('主会话置顶不受筛选影响：主会话不进分组输入，按别的项目筛选时置顶卡照常在', () => {
  const mainOfAlpha = session({
    id: 'main',
    title: '主会话',
    kind: 'main',
    deletable: false,
    projectId: 'p1',
    projectName: 'Alpha',
  });
  const { mainSession, topicSessions } = partitionMainSession([mainOfAlpha, ...PROJECTS]);
  assert.equal(mainSession?.id, 'main');
  // 筛 Beta：分组里只有 Beta 的会话（按时间分档，昨天的那笔在前），主会话（属于 Alpha）既不被筛掉也不混进分组
  assert.deepEqual(visibleIds(buildChatSessionGroups(topicSessions, view('Beta'), 'zh', NOW)), ['pb-u', 'pb-s']);
  assert.deepEqual(visibleIds(buildChatSessionGroups(topicSessions, view('Alpha', 'system'), 'zh', NOW)), ['pa-s']);
});

test('项目选项：取自已加载会话的项目名快照，去重并按名称排序（顺序同按项目分组）；无项目会话不产生选项；正在筛选的项目没有匹配时仍留在选项里', () => {
  assert.deepEqual(collectSessionProjectOptions(PROJECTS, 'zh'), ['Alpha', 'Beta']);
  assert.deepEqual(collectSessionProjectOptions(PROJECTS, 'en'), ['Alpha', 'Beta']);
  assert.deepEqual(collectSessionProjectOptions([], 'zh'), []);
  assert.deepEqual(collectSessionProjectOptions([NO_PROJECT], 'zh'), []);
  assert.deepEqual(collectSessionProjectOptions([NO_PROJECT, NO_PROJECT], 'en'), []);
  // 缺名回落 projectId
  assert.deepEqual(collectSessionProjectOptions(TOPICS, 'zh'), ['Alpha', 'Beta', 'p2']);
  // 中文名：zh 校对排在拉丁名之前、en 校对排在之后，与按项目分组的组顺序一致
  const cjk = session({ id: 'pz', title: '智测', group: '今天', updatedAt: '刚刚', projectId: 'p9', projectName: '智慧测试平台' });
  const named = [...PROJECTS, cjk];
  assert.deepEqual(collectSessionProjectOptions(named, 'zh'), ['智慧测试平台', 'Alpha', 'Beta']);
  assert.deepEqual(collectSessionProjectOptions(named, 'en'), ['Alpha', 'Beta', '智慧测试平台']);
  assert.deepEqual(
    keysOf(groupChatSessionsBy(named, 'project', 'zh', NOW)).filter((key) => key !== '平台层'),
    collectSessionProjectOptions(named, 'zh'),
  );
  // 正在筛选的项目被搜索词收窄掉了（已加载会话里没有匹配）：仍留在选项里，才看得出正在按它筛选
  assert.deepEqual(collectSessionProjectOptions([BETA_USER], 'zh', 'Alpha'), ['Alpha', 'Beta']);
  assert.deepEqual(collectSessionProjectOptions([], 'zh', 'Alpha'), ['Alpha']);
  // 没有正在筛选的项目（空串 / 空白）时不凭空产生选项
  assert.deepEqual(collectSessionProjectOptions([BETA_USER], 'zh', ''), ['Beta']);
  assert.deepEqual(collectSessionProjectOptions([BETA_USER], 'zh', '  '), ['Beta']);
  assert.deepEqual(collectSessionProjectOptions([BETA_USER], 'zh'), ['Beta']);
});

test('行内项目标识：有项目归属才显示（名称快照，缺名回落 projectId）；按项目分组时组头已有项目名，行内不重复', () => {
  assert.equal(resolveSessionProjectTag(ALPHA_USER, 'time'), 'Alpha');
  assert.equal(resolveSessionProjectTag(ALPHA_USER, 'origin'), 'Alpha');
  assert.equal(resolveSessionProjectTag(ALPHA_USER, 'none'), 'Alpha');
  assert.equal(resolveSessionProjectTag(ALPHA_USER, 'project'), '');
  assert.equal(resolveSessionProjectTag(NO_PROJECT, 'time'), '');
  assert.equal(resolveSessionProjectTag(NO_PROJECT, 'project'), '');
  assert.equal(resolveSessionProjectTag(D, 'time'), 'p2');
  assert.equal(resolveSessionProjectTag({ projectId: '  ', projectName: ' ' }, 'time'), '');
  assert.equal(resolveSessionProjectTag(null, 'time'), '');
  assert.equal(resolveSessionProjectTag(undefined, 'time'), '');
  // 按项目分组时：每个组头就是组内会话的项目标签，行内不再重复
  for (const group of groupChatSessionsBy(PROJECTS, 'project', 'zh', NOW)) {
    for (const item of group.items) {
      assert.equal(resolveSessionProjectTag(item, 'project'), '');
      assert.equal(group.label, resolveSessionProjectLabel(item, 'zh'));
    }
  }
  // 其它分组方式下，标识文案与按项目分组时的组标签逐条一致
  for (const item of [ALPHA_USER, BETA_SYS]) {
    assert.equal(resolveSessionProjectTag(item, 'time'), resolveSessionProjectLabel(item, 'en'));
  }
});

test('触发类型文案：一次性 / 周期 → 定时，仓库同步、版本变更，未知归「事件」，空类型不显示', () => {
  assert.equal(formatWakeupTriggerLabel('once', 'zh'), '定时');
  assert.equal(formatWakeupTriggerLabel('cron', 'en'), 'Scheduled');
  assert.equal(formatWakeupTriggerLabel('repo_sync', 'zh'), '仓库同步');
  assert.equal(formatWakeupTriggerLabel('repo_sync', 'en'), 'Repo sync');
  assert.equal(formatWakeupTriggerLabel('version_changeset', 'zh'), '版本变更');
  assert.equal(formatWakeupTriggerLabel('version_changeset', 'en'), 'Version changeset');
  assert.equal(formatWakeupTriggerLabel('webhook', 'zh'), '事件');
  assert.equal(formatWakeupTriggerLabel('webhook', 'en'), 'Event');
  assert.equal(formatWakeupTriggerLabel('', 'zh'), '');
  assert.equal(formatWakeupTriggerLabel(undefined, 'en'), '');
});

test('视图偏好解析：空 / 损坏 / 越界逐字段回落默认，正常值保留', () => {
  assert.equal(DEFAULT_SESSION_VIEW_PREFERENCE.groupBy, 'project');
  assert.deepEqual(parseSessionViewPreference(null), DEFAULT_SESSION_VIEW_PREFERENCE);
  assert.deepEqual(parseSessionViewPreference(''), DEFAULT_SESSION_VIEW_PREFERENCE);
  assert.deepEqual(parseSessionViewPreference('{not json'), DEFAULT_SESSION_VIEW_PREFERENCE);
  assert.deepEqual(parseSessionViewPreference('[1,2]'), DEFAULT_SESSION_VIEW_PREFERENCE);
  assert.deepEqual(parseSessionViewPreference('{"groupBy":"project"}'), {
    groupBy: 'project',
    sortBy: 'updated',
    filter: 'all',
    projectFilter: '',
  });
  assert.deepEqual(
    normalizeSessionViewPreference({ groupBy: 'nope', sortBy: 'created', filter: 'system', extra: 1 }),
    { groupBy: 'project', sortBy: 'created', filter: 'system', projectFilter: '' },
  );
});

test('项目筛选偏好 projectFilter：旧偏好缺字段 / 类型越界回落空串（全部项目，升级后不会被筛空），正常值去空白后保留并可往返', () => {
  assert.equal(DEFAULT_SESSION_VIEW_PREFERENCE.projectFilter, '');
  assert.equal(parseSessionViewPreference('{"groupBy":"project","filter":"user"}').projectFilter, '');
  assert.equal(normalizeSessionViewPreference({ projectFilter: 42 }).projectFilter, '');
  assert.equal(normalizeSessionViewPreference({ projectFilter: null }).projectFilter, '');
  assert.equal(normalizeSessionViewPreference('Alpha').projectFilter, '');
  assert.equal(normalizeSessionViewPreference({ projectFilter: '   ' }).projectFilter, '');
  assert.equal(normalizeSessionViewPreference({ projectFilter: '  Alpha  ' }).projectFilter, 'Alpha');

  const { store, storage } = mapStorage();
  const filtered = { groupBy: 'time', sortBy: 'updated', filter: 'all', projectFilter: 'Alpha' } as const;
  saveSessionViewPreference(filtered, 'u9', storage);
  assert.deepEqual(JSON.parse(store.get(sessionViewPreferenceKey('u9')) ?? ''), filtered);
  assert.deepEqual(loadSessionViewPreference('u9', storage), filtered);
});

/** Map 背书的 storage：getItem / setItem / removeItem 与 localStorage 同形。 */
function mapStorage() {
  const store = new Map<string, string>();
  return {
    store,
    storage: {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => {
        store.set(key, value);
      },
      removeItem: (key: string) => {
        store.delete(key);
      },
    },
  };
}

test('视图偏好读写：按账号分键存 JSON、可回读；storage 抛错时不抛', () => {
  const { store, storage } = mapStorage();
  const next = { groupBy: 'origin', sortBy: 'created', filter: 'system', projectFilter: 'Alpha' } as const;
  saveSessionViewPreference(next, 'u1', storage);
  assert.deepEqual(JSON.parse(store.get(sessionViewPreferenceKey('u1')) ?? ''), {
    groupBy: 'origin',
    sortBy: 'created',
    filter: 'system',
    projectFilter: 'Alpha',
  });
  assert.deepEqual(loadSessionViewPreference('u1', storage), next);
  assert.deepEqual(loadSessionViewPreference('u1', { getItem: () => null, setItem: () => {} }), DEFAULT_SESSION_VIEW_PREFERENCE);
  assert.deepEqual(
    loadSessionViewPreference('u1', {
      getItem: () => {
        throw new Error('denied');
      },
      setItem: () => {},
    }),
    DEFAULT_SESSION_VIEW_PREFERENCE,
  );
  assert.doesNotThrow(() =>
    saveSessionViewPreference(next, 'u1', {
      getItem: () => null,
      setItem: () => {
        throw new Error('quota');
      },
    }),
  );
});

test('WHTEST-973: 偏好按账号分键——同浏览器账号 A 的分组/筛选不被账号 B 读到或覆盖', () => {
  const { store, storage } = mapStorage();
  // 键里并入账号 id，不再是浏览器级单键
  assert.equal(sessionViewPreferenceKey('account-a'), `${SESSION_VIEW_PREFERENCE_KEY}:account-a`);
  assert.notEqual(sessionViewPreferenceKey('account-a'), sessionViewPreferenceKey('account-b'));

  const prefA = { groupBy: 'project', sortBy: 'created', filter: 'system', projectFilter: 'Alpha' } as const;
  saveSessionViewPreference(prefA, 'account-a', storage);
  // 账号 B 登录：读到的是自己的默认偏好，不是 A 的（项目筛选也各记各的）
  assert.deepEqual(loadSessionViewPreference('account-b', storage), DEFAULT_SESSION_VIEW_PREFERENCE);
  const prefB = { groupBy: 'origin', sortBy: 'updated', filter: 'user', projectFilter: 'Beta' } as const;
  saveSessionViewPreference(prefB, 'account-b', storage);
  // B 的写入不覆盖 A；A 回来仍读到自己的；浏览器级单键不再被写
  assert.deepEqual(loadSessionViewPreference('account-a', storage), prefA);
  assert.deepEqual(loadSessionViewPreference('account-b', storage), prefB);
  assert.equal(store.has(SESSION_VIEW_PREFERENCE_KEY), false);
});

test('WHTEST-973: 旧版浏览器级单键登录后一次性迁移——首个账号继承旧偏好，之后的账号从默认开始', () => {
  const { store, storage } = mapStorage();
  // 旧版本写下的偏好没有 projectFilter：迁移后补成空串（全部项目），其余字段原样继承
  const legacy = { groupBy: 'origin', sortBy: 'created', filter: 'system' };
  const migrated = { ...legacy, projectFilter: '' };
  store.set(SESSION_VIEW_PREFERENCE_KEY, JSON.stringify(legacy));
  // 首个登录账号继承旧偏好，旧键删掉、偏好落进账号键：迁移只发生一次
  assert.deepEqual(loadSessionViewPreference('first', storage), migrated);
  assert.equal(store.has(SESSION_VIEW_PREFERENCE_KEY), false);
  assert.deepEqual(JSON.parse(store.get(sessionViewPreferenceKey('first')) ?? ''), migrated);
  // 之后登录的账号不再继承（旧键已不在），从默认开始
  assert.deepEqual(loadSessionViewPreference('second', storage), DEFAULT_SESSION_VIEW_PREFERENCE);
  // 账号键已有值时不再碰旧键（即使旧键被外部重新写入）
  store.set(SESSION_VIEW_PREFERENCE_KEY, JSON.stringify({ groupBy: 'project' }));
  assert.deepEqual(loadSessionViewPreference('first', storage), migrated);
  assert.equal(store.has(SESSION_VIEW_PREFERENCE_KEY), true);
});

test('WHTEST-973: 迁移兼容最小 storage（无 removeItem）；旧键损坏按默认迁移不抛', () => {
  const store = new Map<string, string>();
  const minimal = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => {
      store.set(key, value);
    },
  };
  store.set(SESSION_VIEW_PREFERENCE_KEY, JSON.stringify({ groupBy: 'project' }));
  const expected = { groupBy: 'project', sortBy: 'updated', filter: 'all', projectFilter: '' } as const;
  assert.deepEqual(loadSessionViewPreference('u1', minimal), expected);
  // 旧键删不掉也不影响按账号读写（账号键已有值，直接命中）
  assert.deepEqual(loadSessionViewPreference('u1', minimal), expected);
  // 旧键原文损坏：按默认迁移，不抛
  const { store: store2, storage: storage2 } = mapStorage();
  store2.set(SESSION_VIEW_PREFERENCE_KEY, '{not json');
  assert.deepEqual(loadSessionViewPreference('u2', storage2), DEFAULT_SESSION_VIEW_PREFERENCE);
});

test('分组折叠：默认态按分组，搜索态单独记忆并在换搜索词时重置', () => {
  let state = createSessionGroupCollapseState();
  assert.equal(isSessionGroupOpen('time:today', state, false, false), true);
  assert.equal(isSessionGroupOpen('time:overMonth', state, false, true), false);
  assert.equal(isSessionGroupOpen('project:平台层', state, false), true);
  state = setSessionGroupOpen(state, 'time:today', false, false, false);
  assert.equal(isSessionGroupOpen('time:today', state, false, false), false);
  // 搜索态不受非搜索态覆写影响
  assert.equal(isSessionGroupOpen('time:today', state, true, false), true);
  state = setSessionGroupOpen(state, 'time:today', false, true, false);
  assert.equal(isSessionGroupOpen('time:today', state, true, false), false);
  assert.equal(isSessionGroupOpen('time:today', state, false, false), false);
  state = clearSearchSessionGroupCollapse(state);
  assert.equal(isSessionGroupOpen('time:today', state, true, false), true);
  // 没有搜索态记录时清理返回原状态；设置为已是的状态也返回原状态
  assert.equal(clearSearchSessionGroupCollapse(state), state);
  assert.equal(setSessionGroupOpen(state, 'time:today', false, false, false), state);
});

test('实时事件按 sessionId 定位；只有成功的唤醒运行算落了一条消息', () => {
  const run = (status: string): AgentWakeupRun => ({
    id: 'r1',
    wakeupId: 'w1',
    userId: 'u1',
    projectId: '',
    triggerType: 'cron',
    triggerSource: 'cron',
    status,
    messageId: '',
    summary: '',
    errorMessage: '',
    startedAt: '',
    finishedAt: null,
  });
  assert.equal(resolveLiveEventSessionId({ sessionId: 's1' }), 's1');
  assert.equal(resolveLiveEventSessionId({ sessionId: '  s1  ' }), 's1');
  assert.equal(resolveLiveEventSessionId({ sessionId: '' }), null);
  assert.equal(resolveLiveEventSessionId({ sessionId: '   ' }), null);
  assert.equal(resolveLiveEventSessionId({}), null);
  assert.equal(isWakeupRunDelivered({ type: 'wakeup_run_updated', run: run('succeeded') }), true);
  assert.equal(isWakeupRunDelivered({ type: 'wakeup_run_updated', run: run('running') }), false);
  assert.equal(isWakeupRunDelivered({ type: 'wakeup_run_updated' }), false);
  assert.equal(isWakeupRunDelivered({ type: 'proactive_message', run: run('succeeded') }), false);
});

test('侧栏 / 页面 / 事件通道按契约接线：视图偏好持久化并传入侧栏，系统行有徽标，唤醒弹窗不再提交 deliverToMain', () => {
  const here = new URL('.', import.meta.url);
  const read = (rel: string) => readFileSync(new URL(rel, here), 'utf8');
  const sessionsSrc = read('../src/pages/chat/ChatPage.sessions.tsx');
  const chatPageSrc = read('../src/pages/chat/ChatPage.tsx');
  const eventStreamSrc = read('../src/pages/chat/chatEventStream.ts');
  const wakeupDialogSrc = read('../src/pages/chat/ChatPage.wakeupDialog.tsx');
  const apiSrc = read('../src/pages/chat/ChatPage.api.ts');

  // 已读：主会话沿用 main-session/read；其它会话走通用 sessions/{id}/read（片 A 契约）
  assert.match(apiSrc, /\/api\/v1\/chat\/sessions\/\$\{encodeURIComponent\(sessionId\)\}\/read/);
  assert.match(chatPageSrc, /chatApi\.markSessionRead\(headSession\.id\)/);
  assert.match(chatPageSrc, /chatApi\.markSessionRead\(targetId\)/);
  assert.doesNotMatch(apiSrc + read('../src/pages/chat/ChatPage.types.ts'), /deliverToMain/);

  // WHTEST-973: 偏好按当前登录账号读写；/auth/me 换账号时就地切到新账号偏好（平台层页面不随账号重挂）。
  // 读写下沉到共享 store（ChatPage.sessionViewStore，与快捷对话抽屉同一份；按账号分键 / 换键的行为见 chatSessionViewStore.test.ts），
  // 页面只经 useSessionViewPreference 取「当前账号的偏好 + 修改入口」，不再自己 load / save。
  assert.match(chatPageSrc, /const sessionViewUserId = user\?\.id \?\? null/);
  assert.match(chatPageSrc, /const \[sessionView, changeSessionView\] = useSessionViewPreference\(sessionViewUserId\);/);
  assert.doesNotMatch(chatPageSrc, /loadSessionViewPreference|saveSessionViewPreference/);
  assert.match(chatPageSrc, /sessionView=\{sessionView\}/);
  assert.match(chatPageSrc, /onSessionViewChange=\{changeSessionView\}/);
  assert.match(chatPageSrc, /resolveLiveEventSessionId\(evt\)/);
  assert.match(chatPageSrc, /chatLiveStore\.bumpSessionUnread\(targetId\)/);

  assert.match(sessionsSrc, /buildChatSessionGroups\(topicSessions, sessionView, language, nowMs\)/);
  assert.match(sessionsSrc, /useChatSessionUnreads\(\)/);
  assert.match(sessionsSrc, /aria-haspopup="dialog"/);
  assert.match(sessionsSrc, /chat-system-badge/);
  assert.match(sessionsSrc, /formatWakeupTriggerLabel\(session\.triggerType, language\)/);
  assert.match(sessionsSrc, /createPortal\(/);
  // 浮层打开时 Esc 由浮层优先消费（捕获阶段且不再传播）：只收起浮层并回焦触发器，不冒泡给外层——
  // 同一个浮层盖在快捷对话抽屉里时，抽屉自己的 Esc 关闭不能被连带触发（与 ChatConfigPopover 同一做法）。
  assert.match(sessionsSrc, /window\.addEventListener\('keydown', onKeyDown, true\)/);
  assert.match(sessionsSrc, /event\.stopImmediatePropagation\(\);/);
  assert.match(sessionsSrc, /'pointerdown'/);

  assert.match(eventStreamSrc, /subscribeSessionUnreads\(/);
  assert.match(eventStreamSrc, /resolveLiveEventSessionId\(evt\)/);

  assert.doesNotMatch(wakeupDialogSrc, /deliverToMain/);
  assert.doesNotMatch(wakeupDialogSrc, /主会话/);
});

test('会话视图入口在主会话卡下方、分组列表上方的薄工具条里（不在标题行）；搜索 / 不分组时照常显示', () => {
  const sessionsSrc = readFileSync(new URL('../src/pages/chat/ChatPage.sessions.tsx', import.meta.url), 'utf8');
  const chatCss = readFileSync(new URL('../src/pages/chat/ChatPage.css', import.meta.url), 'utf8');

  // 标题行只剩「返回（或标题）+ 新对话」：视图触发器不再挂在标题行
  assert.doesNotMatch(sessionsSrc, /chat-side-head-actions/);
  assert.doesNotMatch(chatCss, /chat-side-head-actions/);
  const headStart = sessionsSrc.indexOf('className="chat-side-head"');
  const headEnd = sessionsSrc.indexOf('className="chat-search"');
  assert.ok(headStart > 0 && headEnd > headStart);
  assert.doesNotMatch(sessionsSrc.slice(headStart, headEnd), /SessionViewPopover/);

  // 工具条紧跟主会话卡之后、分组列表之前，只承载视图触发器
  const slotAt = sessionsSrc.indexOf('className="chat-main-session-slot"');
  const viewbarAt = sessionsSrc.indexOf('className="chat-side-viewbar"');
  const groupsAt = sessionsSrc.indexOf('groups.map((group) => {');
  assert.ok(slotAt > 0 && viewbarAt > slotAt && groupsAt > viewbarAt, 'viewbar must sit between main slot and groups');
  assert.match(
    sessionsSrc,
    /className="chat-side-viewbar">\s*<SessionProjectSelect\s+preference=\{sessionView\}\s+onChange=\{onSessionViewChange\}\s+projectOptions=\{projectOptions\}\s+onOpenProjectOptions=\{refreshProjectNames\}\s*\/>\s*<span className="chat-side-viewbar-actions">\s*<SessionViewPopover\s+preference=\{sessionView\}\s+onChange=\{onSessionViewChange\}\s*\/>\s*<\/span>\s*<\/div>/,
  );
  // 显示条件只看骨架 / 报错 / 真空列表，不看搜索词与分组结果（筛选无结果时还得靠它改回来）
  assert.match(sessionsSrc, /const showViewbar = !error && !showSkeleton && !empty;/);

  // 触发器是幽灵图标按钮，zh / en 的 aria 与 title 文案不变
  assert.match(sessionsSrc, /className="btn btn-icon btn-sm btn-ghost chat-side-viewbar-btn"/);
  assert.match(sessionsSrc, /aria-haspopup="dialog"/);
  assert.match(sessionsSrc, /aria-label=\{copy\.trigger\}/);
  assert.match(sessionsSrc, /title=\{copy\.trigger\}/);
  assert.match(sessionsSrc, /trigger: '会话视图设置', menuLabel: '会话视图'/);
  assert.match(sessionsSrc, /trigger: 'Conversation view', menuLabel: 'Conversation view'/);

  // 样式：工具条靠右、高约 32px；按钮只用既有 token 做弱化色 / 悬停淡底 + 强调色
  assert.match(chatCss, /\.page-chat \.chat-side-viewbar \{[^}]*justify-content: space-between;[^}]*height: 32px;/);
  assert.match(chatCss, /\.page-chat \.chat-side-viewbar \.btn\.chat-side-viewbar-btn \{[^}]*color: var\(--text-4\);/);
  assert.match(chatCss, /\.page-chat \.chat-side-viewbar \.btn\.chat-side-viewbar-btn:hover \{[^}]*background: var\(--surface-hover\);[^}]*color: var\(--accent-ink\);/);
});

test('插件会话（带 sourcePlugin）即使缺 origin 或误标 user 也归入系统执行，用户对话筛选不混入插件会话', () => {
  const pluginMissingOrigin = session({
    id: 'p1',
    title: '文档评审 · 登录规范',
    group: '今天',
    updatedAt: '刚刚',
    sourcePlugin: 'requirements',
  });
  const pluginStaleUser = session({
    id: 'p2',
    title: '需求拆解 · 用户注册',
    group: '今天',
    updatedAt: '刚刚',
    origin: 'user',
    sourcePlugin: 'requirements',
  });
  const blankPluginUser = session({
    id: 'u1',
    title: '新对话',
    group: '今天',
    updatedAt: '刚刚',
    origin: 'user',
    sourcePlugin: '   ',
  });
  const mainWithPluginHint = session({
    id: 'main',
    title: '主会话',
    kind: 'main',
    origin: 'user',
    sourcePlugin: 'requirements',
  });

  assert.equal(resolveSessionOrigin(pluginMissingOrigin), 'system');
  assert.equal(resolveSessionOrigin(pluginStaleUser), 'system');
  assert.equal(isSystemSession(pluginMissingOrigin), true);
  assert.equal(isSystemSession(pluginStaleUser), true);
  assert.equal(resolveSessionOrigin(blankPluginUser), 'user');
  assert.equal(isSystemSession(blankPluginUser), false);
  assert.equal(resolveSessionOrigin(mainWithPluginHint), 'user');
  assert.equal(isSystemSession(mainWithPluginHint), false);

  const mixed = [pluginMissingOrigin, pluginStaleUser, blankPluginUser, C];
  assert.deepEqual(ids(filterChatSessions(mixed, 'user')), ['u1']);
  assert.deepEqual(ids(filterChatSessions(mixed, 'system')), ['p1', 'p2', 'c']);

  const byOrigin = groupChatSessionsBy(mixed, 'origin', 'zh', NOW);
  assert.deepEqual(byOrigin.map((group) => [group.key, ids(group.items)]), [
    ['user', ['u1']],
    ['system', ['p1', 'p2', 'c']],
  ]);
});

test('mergeChatProjectFilterOptions 合并会话派生项与真实项目名单：去重、同 collator 排序、不丢 active 项', () => {
  // 真实项目（顶栏切换器同源）里有两个会话里没出现的新项目：必须进选项（t-913 主目标）
  const merged = mergeChatProjectFilterOptions(
    collectSessionProjectOptions(
      [
        session({ id: 'a', title: 'a', updatedAt: '刚刚', projectId: 'p1', projectName: 'Alpha' }),
        session({ id: 'b', title: 'b', updatedAt: '刚刚', projectId: 'p2', projectName: 'Beta' }),
      ],
      'zh',
      'Alpha',
    ),
    ['新项目甲', 'Alpha', '新项目乙', ' 新项目甲 '],
    'zh',
  );
  // 会话派生的 Alpha / Beta 原样保留；真实名单并入 新项目甲 / 新项目乙；名称去空白去重
    // zh collator 的实际序：汉字按拼音序在拉丁字母前（新项目甲 < 新项目乙 < Alpha < Beta）
  assert.deepEqual(merged, ['新项目甲', '新项目乙', 'Alpha', 'Beta']);
  // 名单与选项都是空：返回空数组（一个项目都没有时浮层不出现「项目」段的口径不变）
  assert.deepEqual(mergeChatProjectFilterOptions([], [], 'zh'), []);
  // 只有真实名单也能单独成选项
  assert.deepEqual(mergeChatProjectFilterOptions([], ['Solo'], 'zh'), ['Solo']);
  // 会话派生项里的 projectId 回落标签（会话有 id 没名字）原样保留——语义不动
  const withFallback = mergeChatProjectFilterOptions(
    collectSessionProjectOptions(
      [session({ id: 'c', title: 'c', updatedAt: '刚刚', projectId: 'p9' })],
      'zh',
      null,
    ),
    [],
    'zh',
  );
  assert.deepEqual(withFallback, ['p9']);
});
