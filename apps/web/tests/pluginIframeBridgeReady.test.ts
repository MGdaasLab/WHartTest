/**
 * 连续快速刷新后插件页一直「加载中」的根因钉住（桥握手首拍 ready 不能丢）：
 * - 插件 bridge.js 在脚本求值末尾立刻 postMessage(ready) 且不重发；宿主的桥消息监听若在
 *   passive effect 里才挂上，就可能晚于新 iframe 里的插件脚本执行，首拍 ready 被丢、全部
 *   RPC 挂死在握手 promise 上。监听必须挂在 useLayoutEffect（与 DOM 插入同一任务）。
 * - 恢复预算（recoveryAttemptsRef）按帧重置：上一帧用掉的会话刷新不连坐到新帧，保证「丢一次
 *   ready → 看门狗换帧」的兜底可以无限次续命，而不是只有一次机会。
 * 源码断言（仓库惯例）：这两处是同一契约的两半，任何一处退回 passive effect / 不重置都会
 * 重新打开「连刷后永远加载中」的窗口。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const dir = path.dirname(fileURLToPath(import.meta.url));
const iframePath = path.resolve(dir, '../src/host/PluginIframe.tsx');

test('桥消息监听挂在 useLayoutEffect，先于插件脚本的首拍 ready', () => {
  const src = fs.readFileSync(iframePath, "utf8");
  assert.match(src, /useLayoutEffect\(\(\) => \{\s*const handleWindowMessage/, '监听必须是布局阶段 effect');
  assert.match(src, /window\.addEventListener\('message', handleWindowMessage\)/, '监听仍挂在 window.message 上');
  // passive 版本不许回来：同文件里 bridge 监听不允许再以 useEffect 开头（其余 useEffect 与此无关）
  assert.doesNotMatch(
    src,
    /useEffect\(\(\) => \{\s*const handleWindowMessage/,
    '监听不许退回 passive effect（首拍 ready 会丢）',
  );
});

test('transitionFrame 重置 recoveryAttemptsRef：每帧独立的握手恢复预算', () => {
  const src = fs.readFileSync(iframePath, "utf8");
  assert.match(
    src,
    /loadCountRef\.current = 0;\s*pendingReloadRef\.current = false;\s*\/\/ 新帧重置恢复预算[\s\S]*?recoveryAttemptsRef\.current = 0;/,
    '换帧时必须重置恢复预算（看门狗兜底不许只有一次机会）',
  );
});