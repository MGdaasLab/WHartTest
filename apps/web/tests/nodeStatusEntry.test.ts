import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { summarizeNodeStatus } from '../src/host/nodeStatus.model.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

test('summarizeNodeStatus: 空列表无在线，入口保持跳转行为', () => {
  const summary = summarizeNodeStatus([]);
  assert.equal(summary.online, false);
  assert.equal(summary.onlineCount, 0);
  assert.equal(summary.totalCount, 0);
  assert.deepEqual(summary.items, []);
});

test('summarizeNodeStatus: 混合状态按服务端顺序保留，多个在线也只算一个绿点口径', () => {
  const summary = summarizeNodeStatus([
    { nodeId: 'n1', name: 'Win 主力机', status: 'online' },
    { nodeId: 'n2', name: '', status: 'offline' },
    { nodeId: 'n3', name: 'Linux CI', status: 'online' },
  ]);
  assert.equal(summary.online, true);
  assert.equal(summary.onlineCount, 2);
  assert.equal(summary.totalCount, 3);
  assert.deepEqual(
    summary.items.map((item) => [item.nodeId, item.label, item.status]),
    [
      ['n1', 'Win 主力机', 'online'],
      // 名称优先展示（WHTEST-1052 同口径），无名称回落 nodeId。
      ['n2', 'n2', 'offline'],
      ['n3', 'Linux CI', 'online'],
    ],
  );
});

test('summarizeNodeStatus: 全离线不亮绿点；未知状态按离线收口', () => {
  const offlineOnly = summarizeNodeStatus([
    { nodeId: 'a', name: 'A', status: 'offline' },
    { nodeId: 'b', name: 'B', status: 'stale' },
  ]);
  assert.equal(offlineOnly.online, false);
  assert.equal(offlineOnly.onlineCount, 0);
});

test('AppShell 底部节点入口：有在线节点弹浮层不跳页，无在线节点保持既有跳转', () => {
  const shell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  // 取数口径：仅项目层且入口可见时启用（不新增高频轮询）。
  assert.match(shell, /useNodeStatusSummary\(layer === "project" && canViewNodes\)/);
  assert.match(shell, /canViewNodes && nodeStatus\.online \? \(/);
  assert.match(shell, /\/\* 无在线节点：保持既有直接跳转行为不变。 \*\/[\s\S]*?navigate\(ROUTE_BY_ID\.nodes\.path\);/);
  // 绿点是纯状态指示；在线数量在触发器 aria-label 里。
  assert.match(shell, /className="nodes-online-dot" aria-hidden="true"/);
  assert.match(shell, /aria-label=\{t\.nodesStatusAria\(nodeStatus\.onlineCount\)\}/);
  // 在线分支的触发器点击只 preventDefault（不跳页）；跳转只发生在浮层的 onManage 里。
  const onlineBranch = shell.slice(shell.indexOf('canViewNodes && nodeStatus.online'), shell.indexOf('canViewNodes ? ('));
  assert.match(onlineBranch, /onClick=\{\(ev\) => \{\s*ev\.preventDefault\(\);\s*\}\}/);
  assert.match(onlineBranch, /onManage=\{\(\) => \{\s*setNodesStatusOpen\(false\);\s*navigate\(ROUTE_BY_ID\.nodes\.path\);/);
  // 全离线时收回浮层状态，避免重新在线后残留「已打开」。
  assert.match(shell, /if \(!nodeStatus\.online\) setNodesStatusOpen\(false\);/);
});

test('NodeStatusPopover：Esc 可关、点浮层与触发器之外的区域可关、管理入口跳节点页，状态标签走全局 .status', () => {
  const popover = fs.readFileSync(path.join(webSrc, 'host/NodeStatusPopover.tsx'), 'utf8');
  assert.match(popover, /event\.key !== 'Escape'/);
  assert.match(popover, /window\.addEventListener\('keydown', onKeyDown, true\)/);
  // 外点关闭（antd Popover 原自带，改自定义后自行实现）：浮层与触发器内部的指针按下不收起，其余一律关闭。
  assert.match(popover, /document\.addEventListener\('pointerdown', onPointerDown, true\)/);
  assert.match(popover, /panelRef\.current\?\.contains\(target\) \|\| triggerRef\.current\?\.contains\(target\)/);
  // 打开时才挂监听，关闭即清理（不残留全局监听）。
  assert.match(popover, /document\.removeEventListener\('pointerdown', onPointerDown, true\)/);
  // 面板经 portal 挂 body（.sider 带 backdrop-filter，不能当 fixed 的包含块）。
  assert.match(popover, /createPortal\(/);
  assert.match(popover, /document\.body,/);
  // 不再使用 antd Popover（其方位反推正是「贴底 / 贴左」的根因）。
  assert.doesNotMatch(popover, /<Popover\b/);
  assert.match(popover, /className="status status--success"/);
  assert.match(popover, /className="status status--default"/);
});

test('NodeStatusPopover 固定定位锚定：fixed 锚在视口左下（bottom 锚定向上生长），左缘偏移清开侧栏', () => {
  const css = fs.readFileSync(path.join(webSrc, 'host/NodeStatusPopover.css'), 'utf8');
  const cssNoComments = css.replace(/\/\*[\s\S]*?\*\//g, "");
  const panelRule = cssNoComments.match(/\.nodes-status-panel\s*\{[\s\S]*?\}/);
  assert.ok(panelRule, '缺少 .nodes-status-panel 规则');
  assert.match(panelRule[0], /position:\s*fixed/);
  // 底边锚定：内容变高向上生长，任何高度 / 视口尺寸都不会贴住屏幕底缘。
  assert.match(panelRule[0], /inset-block-end:\s*48px/);
  // 左缘偏移清开侧栏宽度，不贴屏幕左缘。
  assert.match(panelRule[0], /inset-inline-start:\s*88px/);
  assert.match(panelRule[0], /inline-size:\s*240px/);
  // 试验性 min-block-size 撑高已移除（由内容决定高度）。
  assert.doesNotMatch(cssNoComments, /min-block-size/);
  // 固定定位无需指向：不画箭头。
  assert.doesNotMatch(cssNoComments, /arrow|::before|::after/);
});

test('nodeStatus 取数复用管理页接口与订阅口径，不新增轮询', () => {
  const hook = fs.readFileSync(path.join(webSrc, 'host/nodeStatus.ts'), 'utf8');
  assert.match(hook, /nodesApi\s*\.list\(\)/);
  assert.match(hook, /subscribeNodesChanged\(load\)/);
  assert.match(hook, /subscribeProjectChanged\(load\)/);
  assert.doesNotMatch(hook, /setInterval/);
});

test('i18n：节点状态入口文案 zh / en 成对', () => {
  const i18n = fs.readFileSync(path.join(webSrc, 'host/i18n.ts'), 'utf8');
  for (const key of [
    'nodesOnlineTitle',
    'nodesStatusAria',
    'nodesStatusSummary',
    'nodesStatusOnline',
    'nodesStatusOffline',
    'manageNodes',
  ]) {
    const occurrences = i18n.split(key + ":").length - 1;
    // 接口声明 1 处 + zh / en 两表各 1 处 = 3。
    assert.equal(occurrences, 3, key + ": 应为接口声明 + zh + en 共 3 处");
  }
});

test('绿点包含块：触发器 a 钉回 30px 方形且 position:relative 生效其上，绿点为图标锚点直接子级', () => {
  const css = fs.readFileSync(path.join(webSrc, 'host/NodeStatusPopover.css'), 'utf8');
  const cssNoComments = css.replace(/\/\*[\s\S]*?\*\//g, "");
  // app.scss 里 .layer-back（width:100%）与 --icon 修饰类（width:30px）同优先级且更晚出现，
  // 30px 必须靠更高优先级（.app-shell 前缀 + a 标签选择器）钉住，否则触发器是整行宽、绿点飘走。
  const triggerRule = cssNoComments.match(/\.app-shell \.sider-footer a\.layer-back--icon\s*\{[\s\S]*?\}/);
  assert.ok(triggerRule, '缺少抬高优先级钉住触发器盒子的规则');
  assert.match(triggerRule[0], /position:\s*relative/);
  assert.match(triggerRule[0], /inline-size:\s*30px/);
  assert.match(triggerRule[0], /block-size:\s*30px/);
  // 绿点是图标锚点（a.layer-back--icon）的直接子级：内层不得再包元素（否则包含块又会漂走）。
  const shell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  const anchorStart = shell.indexOf('className="layer-back layer-back--icon"');
  const anchorEnd = shell.indexOf('</a>', anchorStart);
  const anchorBlock = shell.slice(anchorStart, anchorEnd);
  const innerTags = Array.from(anchorBlock.matchAll(/<\/?([a-zA-Z][\w-]*)/g), (m) => m[1]);
  assert.deepEqual(innerTags, ['NavIcon', 'span']);
  assert.match(anchorBlock, /<NavIcon id="project-nodes" \/>/);
  assert.match(anchorBlock, /<span className="nodes-online-dot" aria-hidden="true" \/>/);
});

test('绿点与浮层样式：6-8px 小圆点、语义 Token，无硬编码色值', () => {
  const css = fs.readFileSync(path.join(webSrc, 'host/NodeStatusPopover.css'), 'utf8');
  const cssNoComments = css.replace(/\/\*[\s\S]*?\*\//g, "");
  assert.match(cssNoComments, /inline-size:\s*7px/);
  assert.match(cssNoComments, /background:\s*var\(--success\)/);
  assert.doesNotMatch(cssNoComments, /#[0-9a-fA-F]{3,8}\b/);
});
