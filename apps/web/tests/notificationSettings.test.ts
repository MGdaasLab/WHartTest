/**
 * 个人通知设置（host/notificationSettings.model.ts）的纯函数回归：
 * effectiveMode 的三级回退（显式项目 → 事件 default → 'own'）、setMode 在「平台」与具体项目下的
 * 写入 / 移除显式设置（不可变）、范围清单与默认范围（scopeList / defaultScope / eventsInRange）、
 * setChannels 的站内信恒在、isDirty / buildUpdate 的差异计算
 * （无差异返回 null；草稿里被删掉的事件按恢复默认提交 null）。
 * 契约类型正本在 notificationSettings.api.ts（依赖 lib/api → router，node 里不 import）；
 * model.ts 里按相同形状自带一份，夹具按 model 的形状构造。
 * 末尾一组覆盖 notificationSettings.copy.ts 的 describeSettingsError：
 * 400 notification_preference_invalid 按 data.reason → data.field 兜底 → code 级文案的次序，
 * 以及「5xx / 无状态信息不直出服务端 message、按阶段给通用文案，只有 4xx 才透传 message」的口径。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { describeSettingsError } from '../src/host/notificationSettings.copy.ts';
import {
  buildUpdate,
  defaultScope,
  draftFrom,
  effectiveMode,
  eventsInRange,
  isDirty,
  scopeList,
  setChannels,
  setMode,
  type NotificationPreferences,
  type PreferenceMode,
  type SettingsDraft,
} from '../src/host/notificationSettings.model.ts';

const prefsFixture = (): NotificationPreferences => ({
  channels: [
    { key: 'inapp', label: { zh: '站内信', en: 'In-app' }, selected: true, available: true, reason: '' },
    {
      key: 'email',
      label: { zh: '邮件', en: 'Email' },
      selected: false,
      available: true,
      reason: '',
    },
  ],
  events: [
    {
      key: 'e1',
      label: { zh: '执行结束', en: 'Run finished' },
      group: { key: 'plugin:com.example', label: { zh: '示例插件', en: 'Example Plugin' } },
      scope: 'project',
      default: 'own',
      projects: { p1: 'off' },
    },
    {
      key: 'e2',
      label: { zh: '工具待审批', en: 'Tool pending approval' },
      group: { key: 'approval', label: { zh: '审批', en: 'Approvals' } },
      scope: 'platform',
      default: 'off',
      projects: {},
    },
  ],
  projects: [
    { id: 'p1', name: '项目一' },
    { id: 'p2', name: '项目二' },
  ],
});

const draftOf = (
  channels: string[],
  events: Record<string, { default: PreferenceMode; projects?: Record<string, PreferenceMode> }>,
): SettingsDraft => ({
  channels,
  events: Object.fromEntries(
    Object.entries(events).map(([key, value]) => [key, { default: value.default, projects: value.projects ?? {} }]),
  ),
});

test('draftFrom 保留每个事件的 default 与显式项目，渠道只留勾选的 key', () => {
  const draft = draftFrom(prefsFixture());
  assert.deepEqual(draft.channels, ['inapp']);
  assert.deepEqual(draft.events.e1, { default: 'own', projects: { p1: 'off' } });
  assert.deepEqual(draft.events.e2, { default: 'off', projects: {} });
});

test('scopeList：平台在首位，其后按服务端顺序列项目', () => {
  const list = scopeList(prefsFixture(), '平台');
  assert.deepEqual(list.map((scope) => scope.id), ['', 'p1', 'p2']);
  assert.deepEqual(list.map((scope) => scope.name), ['平台', '项目一', '项目二']);
  // 没有项目时只有平台一项。
  const onlyPlatform = scopeList({ ...prefsFixture(), projects: [] }, '平台');
  assert.deepEqual(onlyPlatform, [{ id: '', name: '平台' }]);
});

test('defaultScope：项目层且项目可见 → 选中它；否则平台', () => {
  const prefs = prefsFixture();
  assert.equal(defaultScope(prefs, 'p2'), 'p2', '可见项目直接选中');
  assert.equal(defaultScope(prefs, 'pX'), '', '不可见的项目回落平台');
  assert.equal(defaultScope(prefs, null), '', '不在项目层选平台');
  assert.equal(defaultScope(prefs, ''), '');
});

test('eventsInRange：平台范围只列平台级事件；项目范围只列项目级事件', () => {
  const prefs = prefsFixture();
  assert.deepEqual(
    eventsInRange(prefs.events, '').map((event) => event.key),
    ['e2'],
    '平台范围只列平台级事件（e1 是项目级，不出现）',
  );
  assert.deepEqual(
    eventsInRange(prefs.events, 'p1').map((event) => event.key),
    ['e1'],
    '项目范围只列项目级事件（e2 是平台级，不出现）',
  );
  assert.deepEqual(eventsInRange([prefs.events[0]], ''), [], '平台范围只剩项目级事件时为空（走空态文案）');
  assert.deepEqual(eventsInRange([prefs.events[1]], 'p1'), [], '项目范围只剩平台级事件时为空（走空态文案）');
  assert.deepEqual(eventsInRange([], ''), []);
});

test('effectiveMode 三级回退：显式项目 → 事件 default → own', () => {
  const draft = draftFrom(prefsFixture());
  assert.equal(effectiveMode(draft, 'e1', 'p1'), 'off', '显式项目设置优先');
  assert.equal(effectiveMode(draft, 'e1', 'p2'), 'own', '没有显式设置回落到事件 default');
  assert.equal(effectiveMode(draft, 'e1', ''), 'own', '「平台」范围取 default，显式项目条目不影响');
  assert.equal(effectiveMode(draft, 'missing', 'p1'), 'own', '未知事件回落 own');
  assert.equal(effectiveMode(draft, 'e2', 'p1'), 'off', '没有显式设置回落到事件 default');
  assert.equal(effectiveMode(draft, 'e2', ''), 'off', '范围级只看 default（平台级事件在 default 上生效）');
});

test('setMode 在「平台」范围写 default，不动显式项目，且不可变', () => {
  const base = draftFrom(prefsFixture());
  const next = setMode(base, 'e1', '', 'off');
  assert.equal(next.events.e1.default, 'off');
  assert.deepEqual(next.events.e1.projects, { p1: 'off' }, '显式项目设置原样保留');
  assert.equal(base.events.e1.default, 'own', '原草稿不被修改');
  // 未知事件按 own 兜底 default 创建。
  const created = setMode(base, 'e-new', '', 'off');
  assert.deepEqual(created.events['e-new'], { default: 'off', projects: {} });
});

test('setMode 在具体项目：与 default 不同写入显式设置，与 default 相同移除', () => {
  const base = draftFrom(prefsFixture());
  // p2 没有显式设置，off ≠ default(own) → 写入。
  const written = setMode(base, 'e1', 'p2', 'off');
  assert.deepEqual(written.events.e1.projects, { p1: 'off', p2: 'off' });
  // 点回与 default 相同的 own → p2 的显式设置被移除，p1 不受影响。
  const removed = setMode(written, 'e1', 'p2', 'own');
  assert.deepEqual(removed.events.e1.projects, { p1: 'off' });
  // 移除一个不存在的显式设置：无变化，返回原引用。
  assert.equal(setMode(base, 'e1', 'p3', 'own'), base);
  // 移除已存在的显式设置（p1 是 off，own 是 default）→ 条目删除。
  const cleaned = setMode(base, 'e1', 'p1', 'own');
  assert.deepEqual(cleaned.events.e1.projects, {});
  // 未知事件 + 项目模式：按 own 兜底 default 创建条目并写入。
  const created = setMode(base, 'e-new', 'p1', 'off');
  assert.deepEqual(created.events['e-new'], { default: 'own', projects: { p1: 'off' } });
  // 反方向同样成立：e2 default 是 off，具体项目上设成 own 写入显式条目；设回与 default 相同的 off 移除。
  const turnedOn = setMode(base, 'e2', 'p1', 'own');
  assert.deepEqual(turnedOn.events.e2.projects, { p1: 'own' });
  const turnedOff = setMode(turnedOn, 'e2', 'p1', 'off');
  assert.deepEqual(turnedOff.events.e2.projects, {});
});

test('setChannels：站内信恒在、重复项去掉', () => {
  const base = draftFrom(prefsFixture());
  assert.deepEqual(setChannels(base, ['email']).channels, ['inapp', 'email']);
  assert.deepEqual(setChannels(base, ['inapp', 'email', 'inapp']).channels, ['inapp', 'email']);
  assert.deepEqual(setChannels(base, []).channels, ['inapp']);
});

test('isDirty：渠道按集合比较，事件按 default 与 projects 比较', () => {
  const base = draftFrom(prefsFixture());
  assert.equal(isDirty(base, base), false);
  assert.equal(
    isDirty(
      draftOf(['email', 'inapp'], { e1: { default: 'own', projects: { p1: 'off' } } }),
      draftOf(['inapp', 'email'], { e1: { default: 'own', projects: { p1: 'off' } } }),
    ),
    false,
    '渠道顺序无关',
  );
  assert.equal(isDirty(setChannels(base, ['email']), base), true);
  assert.equal(isDirty(setMode(base, 'e1', '', 'off'), base), true);
  assert.equal(isDirty(setMode(base, 'e1', 'p2', 'off'), base), true);
  assert.equal(isDirty(setMode(base, 'e1', 'p1', 'own'), base), true, '移除显式项目也是变化');
  assert.equal(isDirty(draftOf(['inapp'], {}), base), true, '草稿删掉事件条目算变化');
});

test('buildUpdate：无差异返回 null；渠道与事件只带变化的部分', () => {
  const base = draftFrom(prefsFixture());
  assert.equal(buildUpdate(base, base), null);

  const channelsOnly = buildUpdate(setChannels(base, ['email']), base);
  assert.deepEqual(channelsOnly, { channels: ['inapp', 'email'] });

  const projectOnly = buildUpdate(setMode(base, 'e1', 'p2', 'off'), base);
  assert.deepEqual(projectOnly, {
    events: { e1: { default: 'own', projects: { p1: 'off', p2: 'off' } } },
  });

  const defaultOnly = buildUpdate(setMode(base, 'e2', '', 'own'), base);
  assert.deepEqual(defaultOnly, {
    events: { e2: { default: 'own', projects: {} } },
  });

  const both = buildUpdate(setChannels(setMode(base, 'e1', '', 'off'), ['email']), base);
  assert.deepEqual(both, {
    channels: ['inapp', 'email'],
    events: { e1: { default: 'off', projects: { p1: 'off' } } },
  });

  // 草稿里删掉的事件按恢复默认提交 null。
  const restored = buildUpdate(draftOf(['inapp'], {}), base);
  assert.deepEqual(restored, { events: { e1: null, e2: null } });
});

/* ---------- describeSettingsError（400 的 reason → field → code 次序；5xx 不直出服务端 message） ---------- */

/** 伪装 ApiError（鸭子类型：copy.ts 只看 code / message / status / payload，不 import lib/api）。 */
const apiErrorLike = (code: string, data: unknown, message = 'server says', status?: number) =>
  Object.assign(new Error(message), {
    name: 'ApiError',
    code,
    payload: { code, message, data },
    status,
  });

test('describeSettingsError：400 优先按 data.reason 给出具体双语文案', () => {
  const error = apiErrorLike(
    'notification_preference_invalid',
    { field: 'events', reason: 'unknown_project' },
    'server says',
    400,
  );
  assert.equal(describeSettingsError(error, 'zh', 'save'), '部分项目不存在或已无权访问，请刷新页面后再调整订阅。');
  assert.equal(
    describeSettingsError(error, 'en', 'save'),
    'Some projects no longer exist or you no longer have access. Reload the page and adjust subscriptions again.',
  );
});

test('describeSettingsError：not_project_scoped 给出不接受按项目设置的文案', () => {
  const error = apiErrorLike(
    'notification_preference_invalid',
    { field: 'events', reason: 'not_project_scoped' },
    'server says',
    400,
  );
  assert.equal(describeSettingsError(error, 'zh', 'save'), '该事件不接受按项目设置，请刷新页面后重试。');
  assert.equal(
    describeSettingsError(error, 'en', 'save'),
    'This event does not take per-project settings. Reload the page and try again.',
  );
});

test('describeSettingsError：未知 reason 落到按 field 的通用文案', () => {
  const error = apiErrorLike(
    'notification_preference_invalid',
    { field: 'channels', reason: 'something_new' },
    'server says',
    400,
  );
  assert.equal(describeSettingsError(error, 'zh', 'save'), '提醒方式保存失败');
  assert.equal(describeSettingsError(error, 'en', 'save'), 'Failed to save reminder channels');
});

test('describeSettingsError：reason 与 field 都未知时回退 code 级文案', () => {
  const unmappedField = apiErrorLike('notification_preference_invalid', { field: 'wat', reason: 'wat' }, 'server says', 400);
  assert.equal(describeSettingsError(unmappedField, 'zh', 'save'), '提交的设置不合法，请刷新后重试。');
});

test('describeSettingsError：5xx 与无状态信息不直出服务端 message，按阶段给通用文案', () => {
  const boom = apiErrorLike('internal_error', undefined, 'boom', 500);
  assert.equal(describeSettingsError(boom, 'zh', 'save'), '保存失败，请稍后重试');
  assert.equal(describeSettingsError(boom, 'en', 'save'), 'Could not save, please try again later');
  assert.equal(describeSettingsError(boom, 'zh', 'load'), '加载失败，请稍后重试');
  assert.equal(describeSettingsError(boom, 'en', 'load'), 'Could not load, please try again later');
  // 裸 Error（没有任何状态信息）同样走通用文案，不透传 message。
  const plain = Object.assign(new Error('boom'), { name: 'ApiError' });
  assert.equal(describeSettingsError(plain, 'zh', 'save'), '保存失败，请稍后重试');
});

test('describeSettingsError：4xx 且映射不到时才透传服务端 message', () => {
  const bad = apiErrorLike('internal_error', undefined, 'boom', 400);
  assert.equal(describeSettingsError(bad, 'zh', 'save'), 'boom');
  // message 为空白的 4xx 也走通用文案。
  const empty = apiErrorLike('internal_error', undefined, '  ', 403);
  assert.equal(describeSettingsError(empty, 'zh', 'load'), '加载失败，请稍后重试');
});

test('describeSettingsError：已知错误码与网络错误各有固定文案', () => {
  const unavailable = apiErrorLike('notification_backend_unavailable', undefined, 'boom', 503);
  assert.equal(describeSettingsError(unavailable, 'zh', 'load'), '通知数据库暂不可用，请稍后重试。');
  assert.equal(describeSettingsError(new TypeError('fetch failed'), 'zh', 'save'), '网络异常，请检查连接后重试。');
  assert.equal(
    describeSettingsError(new TypeError('fetch failed'), 'en', 'load'),
    'Network error. Check your connection and try again.',
  );
});
