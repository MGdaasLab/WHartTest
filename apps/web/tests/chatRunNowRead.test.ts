import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { isMainSession } from '../src/pages/chat/chatMainSession.ts';

/**
 * WHTEST-958 回归：系统执行会话内点「立即运行」成功后，已读上报必须与 live 事件路径同口径分流——
 * 只有主会话才清主会话未读（main-session/read + 全局角标清零）；
 * 其它会话（系统执行等）只清本会话未读并走通用 sessions/{id}/read，不得误清主会话未读。
 * 原缺陷代码（runWakeupNow 内无条件清主会话未读）会让下面的接线断言失败。
 *
 * 「立即运行」的写操作在 ChatPage.actions 的 useWakeupActions 里，完整对话页与快捷抽屉的上下文面板共用一份；
 * 两个宿主都不得再各写一套。
 */
const actionsSrc = readFileSync(new URL('../src/pages/chat/ChatPage.actions.ts', import.meta.url), 'utf8');
const chatPageSrc = readFileSync(new URL('../src/pages/chat/ChatPage.tsx', import.meta.url), 'utf8');
const quickContextSrc = readFileSync(
  new URL('../src/host/quickchat/QuickChatWidget.context.tsx', import.meta.url),
  'utf8',
);

function runWakeupNowBody(): string {
  const start = actionsSrc.indexOf('const runWakeupNow = useCallback(');
  const end = actionsSrc.indexOf('const deleteWakeup = useCallback(');
  assert.ok(start !== -1 && end !== -1 && end > start, 'runWakeupNow callback must exist');
  return actionsSrc.slice(start, end);
}

test('WHTEST-958: run-now read reporting branches on session kind instead of unconditional markMainRead', () => {
  const body = runWakeupNowBody();

  // 只在运行成功且结果落在当前打开的会话时刷新详情并上报已读。
  assert.match(body, /res\.status === 'succeeded'/);
  assert.match(body, /res\.session && res\.session\.id === activeSessionId/);
  assert.match(body, /onActiveSessionDetail\(res\.session\);/);

  // 分流：主会话才清主会话未读；其它会话清本会话未读 + 通用已读接口。
  assert.match(body, /if \(isMainSession\(res\.session\)\) \{\s*onMainSessionRead\(\);\s*\} else \{/);
  assert.match(body, /chatLiveStore\.setSessionUnread\(res\.session\.id, 0\);/);
  assert.match(body, /chatApi\.markSessionRead\(res\.session\.id\)/);

  // 清主会话未读在该入口只允许出现一次，且必须在主会话分支内（原缺陷：无条件调用）。
  assert.equal(body.match(/onMainSessionRead\(\)/g)?.length, 1);
  const mainReadAt = body.indexOf('onMainSessionRead()');
  const guardAt = body.indexOf('if (isMainSession(res.session))');
  assert.ok(guardAt !== -1 && mainReadAt > guardAt, 'markMainRead must sit inside the main-session branch');

  // 完整页与快捷抽屉都走这一份：宿主自己不再写 runWakeupNow（否则分流口径会再次分叉）。
  for (const [name, src] of [
    ['ChatPage.tsx', chatPageSrc],
    ['QuickChatWidget.context.tsx', quickContextSrc],
  ] as const) {
    assert.match(src, /useWakeupActions\(\{/, name + ' 必须使用共用的唤醒写操作');
    assert.equal(src.includes('const runWakeupNow = useCallback('), false, name + ' 不得自带 runWakeupNow');
  }
  // 完整页把主会话未读清理接到 markMainRead，抽屉接到自己的主会话已读处理。
  assert.match(chatPageSrc, /onMainSessionRead: markMainRead,/);
  assert.match(quickContextSrc, /onMainSessionRead,/);
});

test('WHTEST-958: 分流谓词与 live 路径同口径——system / topic 会话都不是主会话', () => {
  // ChatPage 的 live 事件（activeIsMainSession）与打开会话 effect 都用 isMainSession 判定；
  // 「立即运行」入口复用同一谓词，系统执行会话（kind: 'system'）不得命中主会话已读接口。
  assert.equal(isMainSession({ id: 'main-1', kind: 'main', deletable: false }), true);
  assert.equal(isMainSession({ id: 'sys-1', kind: 'system', deletable: true, unreadCount: 2 }), false);
  assert.equal(isMainSession({ id: 'topic-1', kind: 'topic', deletable: true }), false);
  // 旧数据缺 kind：deletable === false 仍按主会话兜底，兼容口径不变。
  assert.equal(isMainSession({ id: 'legacy-main', deletable: false }), true);
  assert.equal(isMainSession({ id: 'legacy-topic' }), false);
  assert.equal(isMainSession(null), false);
});
