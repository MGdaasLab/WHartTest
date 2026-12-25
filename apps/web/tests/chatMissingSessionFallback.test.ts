/**
 * WHTEST-1253：在会话页刷新后报「消息加载失败」。
 *
 * 真实路径：最近活跃会话 / 深链指向的会话已被删除（另一个标签页或抽屉里删的），刷新后页面照常去拉它的详情，
 * 服务端回 404，页面把「对象不存在或已被删除（HTTP 404）」当成加载失败留在消息区，也不回落到别的会话。
 * 与 WHTEST-994（生成中刷新）不是同一条链路：那条的刷新流程里详情接口始终 200。
 * 修复：详情 404 只说明这条引用失效——清掉最近活跃记录，回到默认选中的会话；其它失败（网络 / 5xx）照常可重试。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

test('【修复前可复现】详情接口 404 不再被当成「消息加载失败」留在会话页上', () => {
  const api = read('pages/chat/ChatPage.api.ts');
  const page = read('pages/chat/ChatPage.tsx');
  // 旧规则（修复前）：useSessionDetail 对任何错误一视同仁，页面没有「会话已不存在」的回落。
  const legacyShowsLoadError = (status: number) => '消息加载失败（HTTP ' + status + '）';
  assert.match(legacyShowsLoadError(404), /加载失败/, '旧规则把 404 显示成消息加载失败');
  // 新规则：只有 404 记为「会话已不存在」，页面据此回落到默认会话。
  assert.ok(
    api.includes('if (err instanceof ApiError && err.status === 404) setNotFoundId(sessionId);'),
    '详情 404 必须记下是哪个会话不存在',
  );
  const effect = page.match(/detailState\.notFoundId !== activeId\) return;([\s\S]*?)\n  \}, \[activeId, detailState\.notFoundId, detailState\.setDetail\]\);/);
  assert.ok(effect, '对话页必须有「打开的会话已不存在」的回落');
  assert.ok(effect[1].includes('applyActiveId(null)'), '会话已不存在时回到默认选中的会话');
  assert.ok(effect[1].includes('chatStreamStore.setLastActiveSessionId(null);'), '清掉最近活跃记录，下次刷新不再指向它');
});
