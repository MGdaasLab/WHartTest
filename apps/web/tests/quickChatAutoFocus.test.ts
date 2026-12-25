/**
 * 快捷对话抽屉打开时自动定位到正在生成的会话（而不是主对话）。
 *
 * 用户诉求：插件（如 UI 自动化 AI 生成用例）与系统执行发起的生成跑在独立会话里，生成进行中
 * 点开快捷对话抽屉默认落在主对话，看不到正在干活的会话。守卫两块：
 * - 纯函数判定（QuickChatWidget.focusSession.ts，零依赖、node 直接加载）：
 *   「无正在生成 → 不跳（维持现状主会话）」「多个生成取最近开始」「正在生成的就是主会话 → 行为不变」
 *   「生成会话尚未进列表 → 照常选中（兜底不报错）」；
 * - 静态守卫（QuickChatWidget.tsx）：判定只在打开那一刻生效（依赖只有 panelOpen / visible，
 *   打开后手动切会话不被接管）、激活走与点击会话行相同的 selectSession 链路、
 *   开始时间持续记录、带提示词（openWithPrompt）/ 带草稿（openWithDraft，host.openChat
 *   autoSend=false）打开都不抢定位。
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';

import { pickLatestGeneratingSession } from '../src/host/quickchat/QuickChatWidget.focusSession.ts';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const widget = readFileSync(path.join(HERE, '../src/host/quickchat/QuickChatWidget.tsx'), 'utf8');

const sessions = (...items: Array<{ id: string; kind?: string; deletable?: boolean }>) => items;

test('无正在生成的会话 → 返回 null，抽屉维持现状（默认主会话）', () => {
  const list = sessions({ id: 'main', kind: 'main', deletable: false }, { id: 't1', kind: 'topic' });
  assert.equal(pickLatestGeneratingSession(new Set(), list, new Map()), null);
});

test('生成结束（发送集合清空）后再打开 → 返回 null，回落默认落点', () => {
  const list = sessions({ id: 'main', kind: 'main', deletable: false }, { id: 't1', kind: 'topic' });
  assert.equal(pickLatestGeneratingSession(new Set(['t1']), list, new Map()), 't1');
  assert.equal(pickLatestGeneratingSession(new Set(), list, new Map([['t1', 1]])), null);
});

test('打开时正在生成 → 选中该会话（含系统执行会话）', () => {
  const list = sessions({ id: 'main', kind: 'main', deletable: false }, { id: 'sys', kind: 'system' });
  assert.equal(pickLatestGeneratingSession(new Set(['sys']), list, new Map([['sys', 100]])), 'sys');
});

test('多个正在生成 → 取最近开始的那一个（与集合迭代顺序无关）', () => {
  const list = sessions({ id: 'a', kind: 'topic' }, { id: 'b', kind: 'system' });
  const started = new Map([
    ['a', 1000],
    ['b', 2000],
  ]);
  assert.equal(pickLatestGeneratingSession(new Set(['a', 'b']), list, started), 'b');
  assert.equal(pickLatestGeneratingSession(new Set(['b', 'a']), list, started), 'b');
});

test('没有开始时间记录的（宿主挂载前已在生成）视为更老', () => {
  const list = sessions({ id: 'legacy', kind: 'system' }, { id: 'fresh', kind: 'topic' });
  assert.equal(
    pickLatestGeneratingSession(new Set(['legacy', 'fresh']), list, new Map([['fresh', 42]])),
    'fresh',
  );
});

test('全部没有记录 → 按会话列表顺序兜底（服务端按更新时间降序，越靠前越近活跃）', () => {
  const list = sessions({ id: 'main', kind: 'main' }, { id: 'early', kind: 'system' }, { id: 'late', kind: 'topic' });
  assert.equal(pickLatestGeneratingSession(new Set(['late', 'early']), list, new Map()), 'early');
});

test('最近开始生成的就是主会话 → 行为不变（不跳，也不回退跳更老的生成会话）', () => {
  const byKind = sessions({ id: 'main', kind: 'main' }, { id: 'sys', kind: 'system' });
  assert.equal(pickLatestGeneratingSession(new Set(['main']), byKind, new Map([['main', 999]])), null);
  const byDeletable = sessions({ id: 'main', deletable: false }, { id: 'sys', kind: 'system' });
  assert.equal(pickLatestGeneratingSession(new Set(['main']), byDeletable, new Map([['main', 999]])), null);
  assert.equal(
    pickLatestGeneratingSession(
      new Set(['main', 'sys']),
      byKind,
      new Map([
        ['main', 900],
        ['sys', 100],
      ]),
    ),
    null,
  );
});

test('主会话也在生成但更新的系统会话开始生成 → 选中系统会话', () => {
  const list = sessions({ id: 'main', kind: 'main', deletable: false }, { id: 'sys', kind: 'system' });
  assert.equal(
    pickLatestGeneratingSession(
      new Set(['main', 'sys']),
      list,
      new Map([
        ['main', 100],
        ['sys', 200],
      ]),
    ),
    'sys',
  );
});

test('正在生成的会话尚未出现在会话列表（生成刚发起、列表刷新延迟）→ 照常返回该 id，兜底不报错', () => {
  const list = sessions({ id: 'main', kind: 'main', deletable: false });
  assert.equal(pickLatestGeneratingSession(new Set(['brand-new']), list, new Map([['brand-new', 7]])), 'brand-new');
  assert.equal(pickLatestGeneratingSession(new Set(['brand-new']), [], new Map()), 'brand-new');
});

test('判定模块保持零依赖（node --test 直接加载的前提）', () => {
  const source = readFileSync(
    path.join(HERE, '../src/host/quickchat/QuickChatWidget.focusSession.ts'),
    'utf8',
  );
  assert.doesNotMatch(source, /^import /m);
  assert.doesNotMatch(source, /require\(/);
});

test('抽屉打开那一刻的自动定位：走 pickLatestGeneratingSession + 与会话行相同的 selectSession 链路', () => {
  assert.match(widget, /import \{ pickLatestGeneratingSession \} from '\.\/QuickChatWidget\.focusSession';/);
  assert.match(
    widget,
    /const target = pickLatestGeneratingSession\(\s*chatStreamStore\.getSendingSessionIds\(\),\s*sessionsRef\.current,\s*generatingSinceRef\.current,\s*\);/,
  );
  assert.match(widget, /selectSessionRef\.current = selectSession;/);
  assert.match(widget, /hasAutoSelectedRef\.current = true;\s*selectSessionRef\.current\(target\);/);
  assert.match(widget, /onSelectSession=\{selectSession\}/);
  assert.match(widget, /if \(targetSnapshot && isMainSession\(targetSnapshot\)\) return;/);
});

test('自动定位只在打开那一刻生效：打开后手动切会话不被接管', () => {
  assert.match(widget, /\}, \[ctrl\.panelOpen, ctrl\.visible\]\);\s*useEffect\(\(\) => \{\s*if \(!activeSessionId \|\| !stream\.completedSession/);
  assert.match(widget, /useEffect\(\(\) => \{\s*if \(!ctrl\.panelOpen \|\| !ctrl\.visible\) return;\s*if \(ctrl\.pendingPrompt\) return;\s*if \(ctrl\.pendingDraft\) return;\s*if \(ctrl\.pendingFocusSession\) return;\s*const target = pickLatestGeneratingSession/);
});

test('开始生成时间持续记录：关着抽屉也能观察到插件 / 系统执行发起的生成', () => {
  assert.match(
    widget,
    /const seen = generatingSinceRef\.current;\s*for \(const id of sendingSessionIds\) \{\s*if \(!seen\.has\(id\)\) seen\.set\(id, Date\.now\(\)\);\s*\}\s*for \(const id of \[\.\.\.seen\.keys\(\)\]\) \{\s*if \(!sendingSessionIds\.has\(id\)\) seen\.delete\(id\);\s*\}/,
  );
  assert.match(widget, /const sendingSessionIds = useSendingSessionIds\(\);/);
});
