/**
 * 页面打开壳层快捷对话抽屉的通道（WHTEST-2480）：仪表盘「最近对话 · 查看全部」要与插件 AI 生成一样，
 * 直接弹出完整的平台对话抽屉（会话历史 + 输入框），而不是各页自拼的会话列表抽屉。
 *
 * 落点决策是零依赖纯函数，这里直接跑；React 侧接线（AppShell 的 Provider、控制器的取值）用源码断言钉住，
 * 与 pluginChatHandoffDrawer.test.ts 同一做法。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { createElement, type ReactElement } from 'react';
import { renderToString } from 'react-dom/server';
import {
  openChatPanel,
  openChatSessionPanel,
  useQuickChatPanel,
  type QuickChatPanelValue,
} from '../src/host/quickChatPanelContext.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

test('抽屉可用：弹抽屉，不走回退', () => {
  const calls: string[] = [];
  openChatPanel({ available: true, open: () => calls.push('open') }, () => calls.push('fallback'));
  assert.deepEqual(calls, ['open']);
});

test('抽屉不可用（快捷对话配置未就绪 / 加载失败）：只走回退', () => {
  const calls: string[] = [];
  openChatPanel(
    { available: false, open: () => calls.push('open') },
    () => calls.push('fallback'),
  );
  assert.deepEqual(calls, ['fallback']);
});

test('没有 Provider 时 useQuickChatPanel 回「抽屉不可用」，页面照常走回退', () => {
  // 钩子只能在渲染里调：服务端渲染一个只读取值的探针，不碰 React context 对象的内部字段。
  let seen: QuickChatPanelValue | null = null;
  const Probe = (): ReactElement => {
    seen = useQuickChatPanel();
    return createElement('i');
  };
  renderToString(createElement(Probe));
  assert.equal(seen?.available, false);
  assert.equal(typeof seen?.open, 'function');
  const calls: string[] = [];
  openChatPanel(seen ?? { available: true, open: () => calls.push('open') }, () => calls.push('fallback'));
  assert.deepEqual(calls, ['fallback']);
});

test('source: AppShell 用 QuickChatPanelProvider 包住页面子树，值取自壳层那一份快捷对话控制器', () => {
  const shell = read('host/AppShell.tsx');
  // Provider 的子节点只有页面门控：顶栏入口与抽屉宿主在它外面，不经上下文。
  assert.match(
    shell,
    /<QuickChatPanelProvider ctrl=\{quickChatCtrl\}>\s*<ProjectGate>\{children\}<\/ProjectGate>\s*<\/QuickChatPanelProvider>/,
  );
});

test('source: 上下文值只有「是否可用」与「打开」，且不随壳层重渲染换引用', () => {
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  const start = widget.indexOf('export function QuickChatPanelProvider');
  const end = widget.indexOf('export function QuickChatTopbarTrigger');
  assert.ok(start > 0 && end > start);
  const segment = widget.slice(start, end);
  assert.match(segment, /const \{ visible, setPanelOpen \} = ctrl;/);
  assert.match(segment, /available: visible, open: \(\) => setPanelOpen\(true\)/);
  // setPanelOpen 是 React 的稳定引用：依赖里只有它，上下文值就只在可用性翻转时才换。
  assert.match(segment, /\[visible, setPanelOpen\],\s*\);/);
  assert.match(segment, /<QuickChatPanelContext\.Provider value=\{value\}>/);
});

test('WHTEST-2576 抽屉可用：聚焦会话弹抽屉，不走跳页回退', () => {
  const calls: string[] = [];
  openChatSessionPanel(
    true,
    (id) => calls.push(`focus:${id}`),
    'sess-1',
    () => calls.push('fallback'),
  );
  assert.deepEqual(calls, ['focus:sess-1']);
});

test('WHTEST-2576 抽屉不可用（未启用 / 配置未就绪 / 已在完整对话页）：只走跳页回退', () => {
  const calls: string[] = [];
  openChatSessionPanel(
    false,
    (id) => calls.push(`focus:${id}`),
    'sess-1',
    () => calls.push('fallback'),
  );
  assert.deepEqual(calls, ['fallback']);
});

test('source: AppShell 命令面板 onOpenSession 经 openChatSessionPanel 落抽屉，回退保留跳页', () => {
  const shell = read('host/AppShell.tsx');
  assert.match(shell, /import \{ openChatSessionPanel \} from "\.\/quickChatPanelContext";/);
  const start = shell.indexOf('onOpenSession={');
  const end = shell.indexOf('onChangePassword=', start);
  assert.ok(start > 0 && end > start);
  const segment = shell.slice(start, end);
  assert.match(
    segment,
    /openChatSessionPanel\(\s*quickChatCtrl\.visible,\s*quickChatCtrl\.focusSession,\s*sessionId,\s*\(\) => \{/,
  );
  // 回退路径保持原跳页：先记录返回目标，再走会话深链进完整对话页。
  assert.match(segment, /rememberChatReturnPath\(currentPath\(\)\);\s*navigate\(/);
});

test('source: 页面只从叶子模块取通道，不 import 抽屉宿主与壳层', () => {
  const leaf = read('host/quickChatPanelContext.ts');
  assert.match(leaf, /import \{ createContext, useContext \} from 'react';/);
  const imports = leaf.match(/^import .*;$/gm) ?? [];
  assert.deepEqual(imports, ["import { createContext, useContext } from 'react';"]);

  const page = read('pages/dashboard/DashboardPage.tsx');
  assert.match(
    page,
    /import \{ openChatPanel, useQuickChatPanel \} from '\.\.\/\.\.\/host\/quickChatPanelContext';/,
  );
  assert.doesNotMatch(page, /quickchat\/QuickChatWidget|host\/AppShell/);
});
