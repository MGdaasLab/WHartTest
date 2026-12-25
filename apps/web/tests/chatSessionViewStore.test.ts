/**
 * 会话视图偏好的共享 store（ChatPage.sessionViewStore）与快捷对话抽屉的接入守卫。
 * 偏好含分组 / 排序 / 触发方式筛选 / 项目筛选（projectFilter，空串 = 全部项目）四项。
 *
 * - 偏好按账号分键记在 localStorage，读写仍是 ChatPage.sessionGroups 的 load / save 原语；
 *   store 在原语之上做同一标签页内的单一事实源：完整对话页左栏与快捷对话抽屉任一处改，另一处当次收到。
 * - 抽屉接入做静态守卫（仓库惯例：组件 / 样式读源码）：入口是同一个 SessionViewPopover、
 *   读的是同一个 useSessionViewPreference、列表走同一个 buildChatSessionGroups。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

// 与 mcpErrorCopy.test.ts 同一先例：源码按 bundler 解析写无扩展名相对 import（'./ChatPage.sessionGroups' → './chatTime'），
// Node ESM 不补扩展名；静态 import 在钩子生效前就完成解析，所以被测模块必须在钩子注册后动态 import。
// 判定按「已知扩展名」而不是「带点」：ChatPage.sessionGroups 这类带点的模块名不能被当成已有扩展名。
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      !/\.(ts|tsx|js|jsx|mjs|cjs|css|json)$/.test(specifier) &&
      context.parentURL?.startsWith('file://')
    ) {
      const parentDir = path.dirname(fileURLToPath(context.parentURL));
      const candidateTs = path.resolve(parentDir, `${specifier}.ts`);
      if (fs.existsSync(candidateTs)) {
        return { url: pathToFileURL(candidateTs).href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

const {
  DEFAULT_SESSION_VIEW_PREFERENCE,
  SESSION_VIEW_PREFERENCE_KEY,
  loadSessionViewPreference,
  sessionViewPreferenceKey,
} = await import('../src/pages/chat/ChatPage.sessionGroups.ts');
const { createSessionViewStore, sessionViewStore } = await import('../src/pages/chat/ChatPage.sessionViewStore.ts');

type Preference = typeof DEFAULT_SESSION_VIEW_PREFERENCE;

const BY_ORIGIN: Preference = { groupBy: 'origin', sortBy: 'created', filter: 'system', projectFilter: '' };
const BY_PROJECT: Preference = { groupBy: 'project', sortBy: 'updated', filter: 'user', projectFilter: '' };
const ONLY_ALPHA: Preference = { ...DEFAULT_SESSION_VIEW_PREFERENCE, projectFilter: 'Alpha' };
const ONLY_BETA: Preference = { ...DEFAULT_SESSION_VIEW_PREFERENCE, projectFilter: 'Beta' };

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

/** 订阅某个账号并记下每次通知时的快照。 */
function tracker(store: ReturnType<typeof createSessionViewStore>, userId: string) {
  const calls: Preference[] = [];
  const unsubscribe = store.subscribe(userId, () => {
    calls.push(store.getSnapshot(userId));
  });
  return { calls, unsubscribe };
}

const read = (rel: string) => fs.readFileSync(new URL(rel, import.meta.url), 'utf8');

test('快照默认回落默认偏好且引用稳定；写入规范化后落在 load / save 原语的同一个账号键上', () => {
  const { store: disk, storage } = mapStorage();
  const store = createSessionViewStore(storage);

  // 没存过 / 原文损坏 / 形状不符：都按默认
  const first = store.getSnapshot('u1');
  assert.deepEqual(first, DEFAULT_SESSION_VIEW_PREFERENCE);
  assert.equal(store.getSnapshot('u1'), first, 'unchanged snapshot keeps the same reference');
  disk.set(sessionViewPreferenceKey('u2'), '{not json');
  assert.deepEqual(store.getSnapshot('u2'), DEFAULT_SESSION_VIEW_PREFERENCE);
  disk.set(sessionViewPreferenceKey('u3'), JSON.stringify({ sortBy: 'nope', filter: 'system' }));
  // 旧版本写下的偏好没有 projectFilter：回落空串（全部项目），不让已有用户一升级就被筛空
  assert.deepEqual(store.getSnapshot('u3'), { groupBy: 'project', sortBy: 'updated', filter: 'system', projectFilter: '' });

  // 抽屉里改：落在同一个账号键上——完整页读盘用的原语读到的就是它（两处读同一个键）
  store.setPreference('u1', BY_ORIGIN);
  assert.deepEqual(JSON.parse(disk.get(sessionViewPreferenceKey('u1')) ?? ''), BY_ORIGIN);
  assert.deepEqual(loadSessionViewPreference('u1', storage), BY_ORIGIN);
  assert.deepEqual(store.getSnapshot('u1'), BY_ORIGIN);
  assert.notEqual(store.getSnapshot('u1'), first);

  // 越界字段逐个回落默认后再落盘；项目筛选是文字字段：非字符串回落空串、首尾空白去掉
  store.setPreference('u1', { groupBy: 'bogus', sortBy: 'created', filter: 'nope', projectFilter: 42 });
  assert.deepEqual(store.getSnapshot('u1'), { groupBy: 'project', sortBy: 'created', filter: 'all', projectFilter: '' });
  store.setPreference('u1', { groupBy: 'time', sortBy: 'created', filter: 'all', projectFilter: '  Alpha  ' });
  assert.deepEqual(JSON.parse(disk.get(sessionViewPreferenceKey('u1')) ?? ''), {
    groupBy: 'time',
    sortBy: 'created',
    filter: 'all',
    projectFilter: 'Alpha',
  });
});

test('按账号分桶：A 的偏好 B 读不到，B 的改动不通知 A、也不写 A 的键', () => {
  const { store: disk, storage } = mapStorage();
  const store = createSessionViewStore(storage);
  store.getSnapshot('account-a');
  store.getSnapshot('account-b');
  const a = tracker(store, 'account-a');
  const b = tracker(store, 'account-b');

  store.setPreference('account-a', BY_PROJECT);
  assert.equal(b.calls.length, 0, 'account B is not notified by account A');
  assert.deepEqual(store.getSnapshot('account-b'), DEFAULT_SESSION_VIEW_PREFERENCE, 'B reads defaults, not A');

  store.setPreference('account-b', BY_ORIGIN);
  assert.equal(a.calls.length, 1, 'A is not notified by B');
  assert.deepEqual(store.getSnapshot('account-a'), BY_PROJECT, 'A keeps its own preference');
  assert.deepEqual(store.getSnapshot('account-b'), BY_ORIGIN);
  assert.deepEqual(
    [...disk.keys()].sort(),
    [sessionViewPreferenceKey('account-a'), sessionViewPreferenceKey('account-b')].sort(),
  );
  // 浏览器级单键不再被写
  assert.equal(disk.has(SESSION_VIEW_PREFERENCE_KEY), false);
  // 账号键的拼法与原语同一口径（空白归一），store 与原语落在同一个键上
  assert.equal(sessionViewPreferenceKey(' account-a '), sessionViewPreferenceKey('account-a'));
  assert.deepEqual(
    loadSessionViewPreference(' account-a ', storage),
    BY_PROJECT,
    'same key on both sides of the store',
  );
});

test('项目筛选（projectFilter）：只改它也落盘、换快照并通知同一账号的两处；去空白后同值不通知；清除后回到默认', () => {
  const { store: disk, storage } = mapStorage();
  const store = createSessionViewStore(storage);
  store.getSnapshot('u1');
  const page = tracker(store, 'u1');
  const drawer = tracker(store, 'u1');

  // 抽屉里选了项目 Alpha：完整页当次收到，落盘与 load 原语读到的都是它
  store.setPreference('u1', ONLY_ALPHA);
  assert.equal(page.calls.length, 1);
  assert.equal(drawer.calls.length, 1);
  assert.deepEqual(page.calls[0], ONLY_ALPHA);
  assert.deepEqual(JSON.parse(disk.get(sessionViewPreferenceKey('u1')) ?? ''), ONLY_ALPHA);
  assert.deepEqual(loadSessionViewPreference('u1', storage), ONLY_ALPHA);
  const snapshot = store.getSnapshot('u1');

  // 同值（只差首尾空白）：落盘照常，但不换快照、不通知
  store.setPreference('u1', { ...ONLY_ALPHA, projectFilter: ' Alpha ' });
  assert.equal(page.calls.length, 1);
  assert.equal(store.getSnapshot('u1'), snapshot);

  // 换一个项目：换快照、通知
  store.setPreference('u1', ONLY_BETA);
  assert.equal(page.calls.length, 2);
  assert.deepEqual(drawer.calls[1], ONLY_BETA);

  // 清除项目筛选：回到默认偏好，同样通知两处
  store.setPreference('u1', DEFAULT_SESSION_VIEW_PREFERENCE);
  assert.equal(page.calls.length, 3);
  assert.equal(drawer.calls.length, 3);
  assert.deepEqual(store.getSnapshot('u1'), DEFAULT_SESSION_VIEW_PREFERENCE);
});

test('项目筛选按账号分桶：A 的项目筛选 B 读不到，也不随 B 的改动变化', () => {
  const { storage } = mapStorage();
  const store = createSessionViewStore(storage);
  store.getSnapshot('account-a');
  store.getSnapshot('account-b');
  const a = tracker(store, 'account-a');
  const b = tracker(store, 'account-b');

  store.setPreference('account-a', ONLY_ALPHA);
  assert.equal(b.calls.length, 0);
  assert.equal(store.getSnapshot('account-b').projectFilter, '');

  store.setPreference('account-b', ONLY_BETA);
  assert.equal(a.calls.length, 1);
  assert.equal(store.getSnapshot('account-a').projectFilter, 'Alpha');
  assert.equal(store.getSnapshot('account-b').projectFilter, 'Beta');
});

test('项目筛选跨标签页同步：别的标签页改了项目（或清掉）→ storage 事件对齐到最新；旧格式（没有 projectFilter）对齐为空串', () => {
  const { store: disk, storage } = mapStorage();
  const store = createSessionViewStore(storage);
  const before = store.getSnapshot('u1');
  const page = tracker(store, 'u1');

  // 另一个标签页选了项目 Beta：本标签页没有通知，快照仍是旧的
  disk.set(sessionViewPreferenceKey('u1'), JSON.stringify(ONLY_BETA));
  assert.equal(page.calls.length, 0);
  assert.equal(store.getSnapshot('u1'), before);

  // storage 事件到达：对齐到 Beta
  store.syncStorageKey(sessionViewPreferenceKey('u1'));
  assert.equal(page.calls.length, 1);
  assert.deepEqual(page.calls[0], ONLY_BETA);
  assert.deepEqual(store.getSnapshot('u1'), ONLY_BETA);

  // 别的标签页清掉项目筛选（或跑的还是旧版本、写出的偏好没有 projectFilter）：对齐为空串
  disk.set(sessionViewPreferenceKey('u1'), JSON.stringify({ groupBy: 'project', sortBy: 'updated', filter: 'all' }));
  store.syncStorageKey(sessionViewPreferenceKey('u1'));
  assert.equal(page.calls.length, 2);
  assert.deepEqual(store.getSnapshot('u1'), DEFAULT_SESSION_VIEW_PREFERENCE);

  // localStorage.clear()：键上没有原文，保留内存快照（可能是本标签页没写进 storage 的改动）
  store.setPreference('u1', ONLY_ALPHA);
  disk.delete(sessionViewPreferenceKey('u1'));
  store.syncStorageKey(null);
  assert.deepEqual(store.getSnapshot('u1'), ONLY_ALPHA, 'nothing persisted: in-memory snapshot is kept');

  // 新挂载的一处（比如刚打开的抽屉）订阅时同样对齐到别的标签页写入的项目筛选
  disk.set(sessionViewPreferenceKey('u1'), JSON.stringify(ONLY_BETA));
  const drawer = tracker(store, 'u1');
  assert.deepEqual(drawer.calls, [ONLY_BETA]);
});

test('旧版浏览器级单键经 load 原语一次性迁移：首个账号继承（没有 projectFilter 时补成全部项目），之后的账号从默认开始', () => {
  const { store: disk, storage } = mapStorage();
  // 旧版本写出的偏好没有 projectFilter
  const { projectFilter: _omitted, ...legacy } = BY_ORIGIN;
  disk.set(SESSION_VIEW_PREFERENCE_KEY, JSON.stringify(legacy));
  const store = createSessionViewStore(storage);

  assert.deepEqual(store.getSnapshot('first'), BY_ORIGIN);
  assert.equal(disk.has(SESSION_VIEW_PREFERENCE_KEY), false);
  assert.deepEqual(JSON.parse(disk.get(sessionViewPreferenceKey('first')) ?? ''), BY_ORIGIN);
  assert.deepEqual(store.getSnapshot('second'), DEFAULT_SESSION_VIEW_PREFERENCE);
});

test('订阅通知：同一账号的两处（完整页 / 抽屉）一处改、另一处当次收到；值没变不通知、不换快照', () => {
  const { storage } = mapStorage();
  const store = createSessionViewStore(storage);
  store.getSnapshot('u1');
  const page = tracker(store, 'u1');
  const drawer = tracker(store, 'u1');

  // 抽屉里改：完整页当次收到，收到时读到的已是新值
  store.setPreference('u1', BY_ORIGIN);
  assert.equal(page.calls.length, 1);
  assert.equal(drawer.calls.length, 1);
  assert.deepEqual(page.calls[0], BY_ORIGIN);
  const snapshot = store.getSnapshot('u1');

  // 同值再写：落盘照常，但不换快照、不通知（useSyncExternalStore 靠引用变化重渲染）
  store.setPreference('u1', { ...BY_ORIGIN });
  assert.equal(page.calls.length, 1);
  assert.equal(store.getSnapshot('u1'), snapshot);

  // 退订后不再收到；重复退订无副作用
  page.unsubscribe();
  page.unsubscribe();
  store.setPreference('u1', DEFAULT_SESSION_VIEW_PREFERENCE);
  assert.equal(page.calls.length, 1);
  assert.equal(drawer.calls.length, 2);
  assert.deepEqual(drawer.calls[1], DEFAULT_SESSION_VIEW_PREFERENCE);
});

test('订阅者在回调里退订是安全的，其余订阅者照常收到', () => {
  const { storage } = mapStorage();
  const store = createSessionViewStore(storage);
  store.getSnapshot('u1');
  let once = 0;
  const unsubscribeOnce = store.subscribe('u1', () => {
    once += 1;
    unsubscribeOnce();
  });
  const other = tracker(store, 'u1');
  store.setPreference('u1', BY_ORIGIN);
  store.setPreference('u1', BY_PROJECT);
  assert.equal(once, 1);
  assert.equal(other.calls.length, 2);
});

test('storage 不可用：读按默认、写不抛，改动留在本标签页的内存里且重新订阅不丢', () => {
  // node 下没有 localStorage：不传 storage 就是「没有 storage」
  const bare = createSessionViewStore();
  assert.deepEqual(bare.getSnapshot('u1'), DEFAULT_SESSION_VIEW_PREFERENCE);
  assert.doesNotThrow(() => bare.setPreference('u1', BY_ORIGIN));
  assert.deepEqual(bare.getSnapshot('u1'), BY_ORIGIN, 'still effective in this tab');
  let notified = 0;
  const unsubscribe = bare.subscribe('u1', () => {
    notified += 1;
  });
  assert.equal(notified, 0);
  assert.deepEqual(bare.getSnapshot('u1'), BY_ORIGIN, 're-subscribing must not fall back to defaults');
  unsubscribe();

  // 写入抛错（配额 / 隐私模式）：原语的约定是本次会话内仍然生效，store 不能在重新订阅时把它冲掉
  const { store: disk } = mapStorage();
  const quota = createSessionViewStore({
    getItem: (key: string) => disk.get(key) ?? null,
    setItem: () => {
      throw new Error('quota');
    },
  });
  quota.setPreference('u1', BY_ORIGIN);
  assert.equal(disk.has(sessionViewPreferenceKey('u1')), false);
  assert.deepEqual(quota.getSnapshot('u1'), BY_ORIGIN);
  const unsubscribeQuota = quota.subscribe('u1', () => {
    assert.fail('an unpersisted in-tab change must not be reset on re-subscribe');
  });
  assert.deepEqual(quota.getSnapshot('u1'), BY_ORIGIN);
  unsubscribeQuota();
});

test('订阅时对齐落盘值：别的标签页改过后，新挂载的一处读到最新，已挂载的另一处同时跟上', () => {
  const { store: disk, storage } = mapStorage();
  const store = createSessionViewStore(storage);
  const before = store.getSnapshot('u1');
  const page = tracker(store, 'u1');

  // 另一个标签页（同一浏览器）改了：本标签页没有通知，快照仍是旧的
  disk.set(sessionViewPreferenceKey('u1'), JSON.stringify(BY_PROJECT));
  assert.equal(page.calls.length, 0);
  assert.equal(store.getSnapshot('u1'), before);

  // 抽屉挂载：订阅即对齐——新订阅者与已挂载的页面都收到
  const drawer = tracker(store, 'u1');
  assert.equal(page.calls.length, 1);
  assert.deepEqual(page.calls[0], BY_PROJECT);
  assert.equal(drawer.calls.length, 1);
  assert.deepEqual(drawer.calls[0], BY_PROJECT);
  assert.deepEqual(store.getSnapshot('u1'), BY_PROJECT);

  // 之后本标签页的改动照常通知两处
  store.setPreference('u1', BY_ORIGIN);
  assert.equal(page.calls.length, 2);
  assert.equal(drawer.calls.length, 2);
});

test('storage 事件对齐：只动对应账号键，clear（key 为 null）对齐全部已加载账号；键上没有原文时保留内存快照', () => {
  const { store: disk, storage } = mapStorage();
  const store = createSessionViewStore(storage);
  store.getSnapshot('a');
  store.getSnapshot('b');
  const a = tracker(store, 'a');
  const b = tracker(store, 'b');

  disk.set(sessionViewPreferenceKey('a'), JSON.stringify(BY_ORIGIN));
  store.syncStorageKey(sessionViewPreferenceKey('a'));
  assert.equal(a.calls.length, 1);
  assert.deepEqual(a.calls[0], BY_ORIGIN);
  assert.equal(b.calls.length, 0, 'another account is untouched');

  // 与这里的账号键无关的值：不动
  disk.set(sessionViewPreferenceKey('b'), JSON.stringify(BY_PROJECT));
  store.syncStorageKey('wharttest.something.else.v1:x');
  store.syncStorageKey(SESSION_VIEW_PREFERENCE_KEY);
  assert.equal(b.calls.length, 0);

  // localStorage.clear()：全部已加载账号对齐
  disk.delete(sessionViewPreferenceKey('b'));
  store.syncStorageKey(null);
  assert.equal(b.calls.length, 0, 'B had nothing persisted: in-memory snapshot is kept');

  disk.set(sessionViewPreferenceKey('b'), JSON.stringify(BY_PROJECT));
  store.syncStorageKey(null);
  assert.equal(b.calls.length, 1);
  assert.deepEqual(b.calls[0], BY_PROJECT);

  // 别的标签页把账号键删了：键上没有原文，保留内存快照（可能是本标签页没写进 storage 的改动）
  disk.delete(sessionViewPreferenceKey('a'));
  store.syncStorageKey(sessionViewPreferenceKey('a'));
  store.syncStorageKey(null);
  assert.deepEqual(store.getSnapshot('a'), BY_ORIGIN);
  assert.equal(a.calls.length, 1);
});

test('模块导出全应用唯一的一份默认 store，四个入口齐全', () => {
  for (const name of ['getSnapshot', 'subscribe', 'setPreference', 'syncStorageKey']) {
    assert.equal(typeof sessionViewStore[name], 'function', name);
  }
  // node 下没有 localStorage：默认 store 读默认、写不抛、同标签页内生效
  const unsubscribe = sessionViewStore.subscribe('t804-probe', () => {});
  assert.deepEqual(sessionViewStore.getSnapshot('t804-probe'), DEFAULT_SESSION_VIEW_PREFERENCE);
  assert.doesNotThrow(() => sessionViewStore.setPreference('t804-probe', BY_ORIGIN));
  assert.deepEqual(sessionViewStore.getSnapshot('t804-probe'), BY_ORIGIN);
  unsubscribe();
});

test('useSessionViewPreference 把共享 store 接到 React：订阅 / 快照 / 修改都走 sessionViewStore，按账号键', () => {
  const sessionsSrc = read('../src/pages/chat/ChatPage.sessions.tsx');
  const storeSrc = read('../src/pages/chat/ChatPage.sessionViewStore.ts');
  assert.match(sessionsSrc, /export function useSessionViewPreference\(/);
  assert.match(sessionsSrc, /useSyncExternalStore\(subscribe, getSnapshot\)/);
  assert.match(sessionsSrc, /sessionViewStore\.subscribe\(userId, listener\)/);
  assert.match(sessionsSrc, /sessionViewStore\.getSnapshot\(userId\)/);
  assert.match(sessionsSrc, /sessionViewStore\.setPreference\(userId, next\)/);

  // 零依赖叶子：只依赖持久化原语模块，不碰 React / 宿主；持久化只经 load / save 原语
  const imports = [...storeSrc.matchAll(/^import[\s\S]*?from '([^']+)';/gm)].map((match) => match[1]);
  assert.deepEqual(imports, ['./ChatPage.sessionGroups']);
  assert.match(storeSrc, /loadSessionViewPreference\(userId, storage\)/);
  assert.match(storeSrc, /saveSessionViewPreference\(preference, userId, storage\)/);
  assert.match(storeSrc, /sessionViewPreferenceKey\(userId\)/);
  // storage 事件只在其它标签页改动时触发：对齐同一个 store
  assert.match(storeSrc, /window\.addEventListener\('storage', \(event\) => sessionViewStore\.syncStorageKey\(event\.key\)\)/);
});

test('抽屉接入：入口是同一个会话视图设置浮层，读的是同一份偏好，列表走同一套分组推导', () => {
  const widget = read('../src/host/quickchat/QuickChatWidget.tsx');
  const sidebar = read('../src/host/quickchat/QuickChatWidget.sidebar.tsx');
  const sessionsSrc = read('../src/pages/chat/ChatPage.sessions.tsx');
  const chatPageSrc = read('../src/pages/chat/ChatPage.tsx');

  // 同一份偏好：两处用同一个 hook、同一个账号 id 口径（与持久化键的按人口径一致），再原样传给各自的会话列表
  for (const [label, src] of [
    ['ChatPage', chatPageSrc],
    ['QuickChatWidget', widget],
  ] as const) {
    assert.match(src, /const sessionViewUserId = user\?\.id \?\? null;/, label);
    assert.match(
      src,
      /const \[sessionView, changeSessionView\] = useSessionViewPreference\(sessionViewUserId\);/,
      label,
    );
    assert.match(src, /sessionView=\{sessionView\}/, label);
    assert.match(src, /onSessionViewChange=\{changeSessionView\}/, label);
    // 偏好只经共享 store 读写，页面 / 抽屉不各自 load / save
    assert.doesNotMatch(src, /loadSessionViewPreference|saveSessionViewPreference/, label);
  }
  assert.match(widget, /import \{ useSessionViewPreference \} from '\.\.\/\.\.\/pages\/chat\/ChatPage\.sessions';/);

  // 入口：复用完整页的同一个浮层（图标 / 无障碍名称 / 中英文案只有这一份），抽屉不另写一套
  assert.match(sessionsSrc, /export function SessionViewPopover\(/);
  assert.match(
    sidebar,
    /import \{ SessionProjectSelect, SessionViewPopover \} from '\.\.\/\.\.\/pages\/chat\/ChatPage\.sessions';/,
  );
  assert.match(
    sidebar,
    /<SessionProjectSelect\s+preference=\{sessionView\}\s+onChange=\{onSessionViewChange\}\s+projectOptions=\{projectOptions\}\s+onOpenProjectOptions=\{refreshProjectNames\}\s*\/>/,
  );
  assert.match(
    sidebar,
    /<SessionViewPopover\s+preference=\{sessionView\}\s+onChange=\{onSessionViewChange\}\s*\/>/,
  );
  // 只看代码、不看注释：选项文案 / 触发器无障碍名称 / 浮层结构都不在抽屉侧再写一份
  const sidebarCode = sidebar.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
  for (const ownCopy of ['按时间', '按项目', '最近更新', '会话视图设置', 'Conversation view', 'chat-view-menu', 'aria-haspopup']) {
    assert.equal(sidebarCode.includes(ownCopy), false, 'drawer must not re-implement the view menu: ' + ownCopy);
  }

  // 位置：对齐完整页——主会话卡下方、分组列表上方的薄工具条，不进搜索行
  const slotAt = sidebar.indexOf('className="qc-main-session-slot"');
  const viewbarAt = sidebar.indexOf('className="qc-sidebar-viewbar"');
  const groupsAt = sidebar.indexOf('groups.map((group) => {');
  assert.ok(slotAt > 0 && viewbarAt > slotAt && groupsAt > viewbarAt, 'viewbar must sit between main slot and groups');
  const searchAt = sidebar.indexOf('className="qc-sidebar-search"');
  const listAt = sidebar.indexOf('className="qc-sidebar-list"');
  assert.ok(searchAt > 0 && listAt > searchAt);
  assert.doesNotMatch(sidebar.slice(searchAt, listAt), /SessionViewPopover/);
  // 显示条件与完整页同一口径：骨架 / 报错 / 真空列表不出，搜索无结果与筛选收窄时照常显示
  assert.match(sidebar, /const showViewbar = !sessionsError && !showSkeleton && !empty;/);
  // 视图收窄的判定同上：搜索 / 触发方式筛选 / 项目筛选任一生效才算收窄（两处逐字相同，只差 props 名字）
  assert.match(sidebar, /sessionView\.projectFilter !== ''/);
  assert.match(sessionsSrc, /sessionView\.projectFilter !== ''/);

  // 同一套推导：搜索关键字在宿主收窄后交给列表，列表用与完整页同一个 buildChatSessionGroups
  assert.match(widget, /sessions=\{filteredSessions\}/);
  assert.match(sidebar, /buildChatSessionGroups\(topicSessions, sessionView, language, nowMs\)/);
  assert.match(sessionsSrc, /buildChatSessionGroups\(topicSessions, sessionView, language, nowMs\)/);
  assert.doesNotMatch(widget, /groupSessions|partitionMainSession/, 'drawer no longer groups sessions on its own');

  // 状态口径与完整页一致（真空 / 无匹配 / 骨架的判定逐条相同，只差 props 的名字）：视图收窄（搜索 / 筛选）
  // 才有「没有匹配的会话」，骨架只在首次加载且列表为空时出现；折叠状态按「分组方式:组键」记忆
  const stateRules = (src: string) =>
    src
      .slice(src.indexOf('const viewNarrowed'), src.indexOf('const showViewbar'))
      .replace(/\/\*[\s\S]*?\*\//g, '')
      .replace(/^\s*\/\/.*$/gm, '')
      .replace(/\s+/g, ' ')
      .split(';')
      .map((rule) => rule.trim())
      .filter(Boolean);
  const pageRules = stateRules(sessionsSrc);
  assert.ok(pageRules.length === 4, 'full page keeps its four list state rules');
  const drawerRules = stateRules(sidebar).map((rule) =>
    rule
      .replaceAll('sessionsLoading', 'loading')
      .replaceAll('sessionsError', 'error')
      .replaceAll('sessionsCount', 'sessions.length'),
  );
  assert.deepEqual(drawerRules, pageRules, 'drawer must share the list state rules of the full page');
  assert.match(sidebar, /const groupKey = `\$\{sessionView\.groupBy\}:\$\{group\.key\}`/);
  assert.match(sidebar, /isSessionGroupOpen\(groupKey, collapseState, isSearching, group\.defaultCollapsed\)/);
  assert.match(sidebar, /import \{ formatChatSessionTime \} from '\.\.\/\.\.\/pages\/chat\/chatTime';/);
  // 不分组的隐式组：没有分组头、不可折叠
  assert.match(sidebar, /className="[^"]*qc-session-group--implicit"/);
});

test('抽屉会话列表的样式只用现有 Token：薄工具条同完整页（靠右、32px、幽灵图标钮弱化色），骨架走全局 .skeleton', () => {
  const css = read('../src/host/quickchat/QuickChatWidget.css');
  const sidebar = read('../src/host/quickchat/QuickChatWidget.sidebar.tsx');

  assert.match(css, /\.qc-sidebar-viewbar \{[^}]*justify-content: space-between;[^}]*height: 32px;/);
  assert.match(css, /\.qc-sidebar \.qc-sidebar-viewbar \.btn\.chat-side-viewbar-btn \{[^}]*color: var\(--text-4\);/);
  assert.match(
    css,
    /\.qc-sidebar \.qc-sidebar-viewbar \.btn\.chat-side-viewbar-btn:hover \{[^}]*background: var\(--surface-hover\);[^}]*color: var\(--accent-ink\);/,
  );
  assert.match(css, /\.qc-system-badge \{[^}]*border-radius: var\(--radius-pill\);[^}]*background: var\(--surface-soft\);[^}]*color: var\(--text-2\);/);

  // 新增的抽屉侧规则不写字面色值（品牌色 / 灰阶一律语义 Token，深浅色随主题）
  const added = css.slice(css.indexOf('.qc-sidebar-viewbar {'), css.indexOf('.qc-session-row--main {'))
    + css.slice(css.indexOf('/* 加载骨架（首次加载且还没有会话时）'), css.indexOf('/* 抽屉较窄时，会话列表浮层叠加在消息区上方'));
  assert.ok(added.length > 400, 'drawer-side rules must exist');
  assert.doesNotMatch(added, /#[0-9a-fA-F]{3,8}\b|rgba?\(|--wt-|--brand-/);

  // 加载骨架：首次加载且列表为空时出现，条块用全局 .skeleton，文案留给读屏
  assert.match(sidebar, /const showSkeleton = sessionsLoading && sessionsCount === 0;/);
  assert.match(sidebar, /<div className="qc-sidebar-skeleton" aria-hidden="true">/);
  assert.equal((sidebar.match(/className="skeleton qc-sidebar-skeleton-(title|sub)" \/>/g) ?? []).length, 2);
  // 状态条常驻、文案随加载态写入（读屏只播报变化）；骨架本体 aria-hidden
  assert.match(sidebar, /<div className="qc-sr-only" role="status">\s*\{showSkeleton \? t\.loadingSessions : ''\}/);
});
