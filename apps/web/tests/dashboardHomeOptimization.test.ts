/**
 * 仪表盘首页优化（WHTEST-2480）：
 * - 活跃项目不再显示「当前」标签；
 * - 最近对话「查看全部」直接弹出壳层的快捷对话抽屉（与插件 AI 生成弹出的同一个面板：会话历史 + 输入框），
 *   不再自拼只列会话的抽屉；抽屉不可用时才进完整对话页；
 * - 面板内空态复用 EmptyData，但收紧视觉权重。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

test('活跃项目行不再渲染「当前」标签，已归档标签保留', () => {
  const sections = read('pages/dashboard/Dashboard.sections.tsx');
  assert.doesNotMatch(sections, /proj\.isCurrent/);
  assert.doesNotMatch(sections, /currentTag/);
  assert.match(sections, /proj\.status === "archived"[\s\S]*?copy\.archivedTag/);

  const copy = read('pages/dashboard/Dashboard.copy.ts');
  assert.doesNotMatch(copy, /currentTag/);
});

test('最近对话「查看全部」弹出平台对话抽屉（会话历史 + 输入框），抽屉不可用才进完整对话页', () => {
  const sections = read('pages/dashboard/Dashboard.sections.tsx');
  assert.match(sections, /onOpenChats: \(\) => void;/);
  assert.match(sections, /canChat \? \(\s*<Button[\s\S]*?onClick=\{onOpenChats\}[\s\S]*?copy\.viewAll/);

  const page = read('pages/dashboard/DashboardPage.tsx');
  assert.match(page, /const quickChatPanel = useQuickChatPanel\(\);/);
  assert.match(
    page,
    /openChatPanel\(quickChatPanel, \(\) => navigate\(ROUTE_BY_ID\['langgraph-chat'\]\.path\)\)/,
  );
  assert.match(page, /<DashboardRecentBento[\s\S]*?onOpenChats=\{openChats\}/);
  // 自拼的「全部对话」抽屉连同样式、文案一起下线：仪表盘不再有第二个会话抽屉。
  assert.doesNotMatch(page, /DashboardChatsDrawer|chatsDrawerOpen/);
  assert.equal(
    fs.existsSync(path.join(webSrc, 'pages/dashboard/Dashboard.chatsDrawer.tsx')),
    false,
  );
  const copy = read('pages/dashboard/Dashboard.copy.ts');
  assert.doesNotMatch(copy, /chatsDrawerTitle|chatsLoadError|retry/);
  const css = read('pages/dashboard/DashboardPage.css');
  assert.doesNotMatch(css, /ap-chats-drawer|ap-drawer-skeleton|ap-drawer-state/);
});

test('仪表盘内嵌空态走 EmptyData 页面级收紧样式，不另写空态组件', () => {
  const sections = read('pages/dashboard/Dashboard.sections.tsx');
  assert.match(sections, /import \{ EmptyData \} from "\.\.\/\.\.\/components\/empty";/);
  const css = read('pages/dashboard/DashboardPage.css');
  assert.match(css, /\.page-dashboard \.ap-panel \.empty-data--plain\s*\{[\s\S]*?align-items:\s*center;[\s\S]*?justify-content:\s*center;/);
  assert.match(css, /\.page-dashboard \.ap-panel \.empty-data__title\s*\{[\s\S]*?color:\s*var\(--text-4\);[\s\S]*?font-size:\s*var\(--fs-sm\);[\s\S]*?font-weight:\s*500;/);
});
