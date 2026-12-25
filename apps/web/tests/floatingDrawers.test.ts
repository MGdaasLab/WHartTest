import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  clampDrawerWidthValue,
  computeDraggedDrawerWidth,
  computeDrawerMaxWidth,
  computeKeyboardDrawerWidth,
  DRAWER_MAX_VIEWPORT_RATIO,
} from '../src/host/drawerResizeMath.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const repoRoot = path.resolve(__dirname, '../../..');

function readText(absPath: string): string {
  return fs.readFileSync(absPath, 'utf8');
}

function extractAllBlocks(css: string, selectorStart: string): string[] {
  const blocks: string[] = [];
  let cursor = 0;
  while (cursor < css.length) {
    const start = css.indexOf(selectorStart, cursor);
    if (start === -1) break;
    const braceOpen = css.indexOf('{', start);
    assert.notEqual(braceOpen, -1, `Expected opening brace for "${selectorStart}"`);
    let depth = 0;
    let end = -1;
    for (let i = braceOpen; i < css.length; i += 1) {
      if (css[i] === '{') depth += 1;
      else if (css[i] === '}') {
        depth -= 1;
        if (depth === 0) {
          end = i + 1;
          break;
        }
      }
    }
    assert.notEqual(end, -1, `Unclosed CSS block for "${selectorStart}"`);
    blocks.push(css.slice(start, end));
    cursor = end;
  }
  return blocks;
}

function extractBlock(css: string, selectorStart: string): string {
  const blocks = extractAllBlocks(css, selectorStart);
  assert.ok(blocks.length > 0, `Expected to find selector "${selectorStart}"`);
  return blocks[0];
}

test('drawerResizeMath caps max width at 2/3 of viewport and handles drag & keyboard resize', () => {
  assert.equal(DRAWER_MAX_VIEWPORT_RATIO, 2 / 3);
  assert.equal(computeDrawerMaxWidth(1920, 400), 1280);
  assert.equal(computeDrawerMaxWidth(1440, 400), 960);
  assert.equal(computeDrawerMaxWidth(1180, 400), 786);
  assert.equal(computeDrawerMaxWidth(1024, 400), 682);
  // Narrow viewport where 2/3 < minWidth falls back to minWidth (CSS max-width clamps to viewport)
  assert.equal(computeDrawerMaxWidth(500, 400), 400);

  // Clamping lower/upper/non-finite bounds
  assert.equal(clampDrawerWidthValue(200, 400, 1920), 400);
  assert.equal(clampDrawerWidthValue(1800, 400, 1920), 1280);
  assert.equal(clampDrawerWidthValue(720.4, 400, 1920), 720);
  assert.equal(clampDrawerWidthValue(Number.NaN, 420, 1920), 420);

  // Dragging left widens, dragging right narrows, capped at 2/3 screen width
  assert.equal(computeDraggedDrawerWidth(620, 1300, 1100, 420, 1920), 820);
  assert.equal(computeDraggedDrawerWidth(620, 1300, 100, 420, 1920), 1280);
  assert.equal(computeDraggedDrawerWidth(620, 1300, 1700, 420, 1920), 420);

  // Keyboard adjustments
  assert.equal(computeKeyboardDrawerWidth('ArrowLeft', false, 620, 620, 400, 1920), 644);
  assert.equal(computeKeyboardDrawerWidth('ArrowLeft', true, 620, 620, 400, 1920), 684);
  assert.equal(computeKeyboardDrawerWidth('ArrowRight', false, 620, 620, 400, 1920), 596);
  assert.equal(computeKeyboardDrawerWidth('ArrowRight', true, 620, 620, 400, 1920), 556);
  assert.equal(computeKeyboardDrawerWidth('Home', false, 800, 620, 400, 1920), 400);
  assert.equal(computeKeyboardDrawerWidth('End', false, 620, 620, 400, 1920), 1280);
  assert.equal(computeKeyboardDrawerWidth('Enter', false, 900, 620, 400, 1920), 620);
  assert.equal(computeKeyboardDrawerWidth(' ', false, 900, 620, 400, 1920), 620);
  assert.equal(computeKeyboardDrawerWidth('Escape', false, 900, 620, 400, 1920), null);
});

test('_theme.scss defines --drawer-inset, floating .drawer, shared .drawer-resizer, and mobile fallback', () => {
  const themeCss = readText(path.join(webSrc, 'styles/_theme.scss'));
  const rootBlock = extractBlock(themeCss, ':root {');
  // DS drawer.json 合同 inset 8px（2026-12-08 D24 裁决，取代旧 10px 守卫值；EXTENSION §2「抽屉 inset 回退 8px」）。
  assert.match(rootBlock, /--drawer-inset:\s*8px;/);

  const drawerBlocks = extractAllBlocks(themeCss, '\n.drawer {');
  assert.ok(drawerBlocks.length >= 2, 'Expected base and theme-override .drawer blocks');

  const baseDrawer = drawerBlocks[0];
  assert.match(baseDrawer, /top:\s*var\(--drawer-inset,\s*8px\);/);
  assert.match(baseDrawer, /right:\s*var\(--drawer-inset,\s*8px\);/);
  assert.match(baseDrawer, /bottom:\s*var\(--drawer-inset,\s*8px\);/);
  assert.match(baseDrawer, /width:\s*min\(\s*var\(--drawer-width,\s*440px\),\s*calc\(\s*100vw\s*-\s*var\(--drawer-inset,\s*8px\)\s*\*\s*2\s*\)\s*\);/);
  assert.match(baseDrawer, /overflow:\s*hidden;/);
  assert.match(baseDrawer, /border:\s*1px solid var\(--border\);/);
  assert.match(baseDrawer, /border-radius:\s*var\(--radius,\s*12px\);/);
  assert.match(baseDrawer, /overscroll-behavior:\s*contain;/);

  for (const block of drawerBlocks) {
    assert.doesNotMatch(block, /border-radius:[^;]*\b0\s+0\b/, '.drawer must keep all four corners rounded');
  }

  const resizerBlock = extractBlock(themeCss, '.drawer-resizer {');
  assert.match(resizerBlock, /cursor:\s*col-resize;/);
  assert.match(resizerBlock, /touch-action:\s*none;/);

  assert.match(themeCss, /@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{[\s\S]*?\.drawer\s*\{[\s\S]*?animation:\s*none;/);
  assert.match(themeCss, /@media\s*\(max-width:\s*640px\)\s*\{[\s\S]*?\.drawer\s*\{[\s\S]*?inset:\s*0;[\s\S]*?width:\s*100vw;[\s\S]*?border-radius:\s*0;[\s\S]*?\.drawer-resizer\s*\{[\s\S]*?display:\s*none;/);
});

test('PluginMarket and ChatPrompt drawers customize width via --drawer-width and wire DrawerResizer', () => {
  const pmkCss = readText(path.join(webSrc, 'pages/plugin-market/PluginMarket.drawer.css'));
  const pmkBlock = extractBlock(pmkCss, '.drawer.pmk-drawer {');
  assert.match(pmkBlock, /--drawer-width:\s*560px;/);
  assert.doesNotMatch(pmkBlock, /(^|[\s{;])width:/);

  const pmkTsx = readText(path.join(webSrc, 'pages/plugin-market/PluginMarket.drawer.tsx'));
  assert.match(pmkTsx, /useDrawerResize\(/);
  assert.match(pmkTsx, /<DrawerResizer\s+resize=\{drawerResize\}\s*\/>/);
  assert.match(pmkTsx, /drawerResize\.shouldIgnoreBackdropClick\(\)/);

  const promptCss = readText(path.join(webSrc, 'pages/chat/ChatPage.prompts.css'));
  const promptBlock = extractBlock(promptCss, '.chat-prompt-drawer {');
  assert.match(promptBlock, /--drawer-width:\s*520px;/);
  assert.doesNotMatch(promptBlock, /(^|[\s{;])width:/);

  const promptTsx = readText(path.join(webSrc, 'pages/chat/ChatPage.prompts.tsx'));
  assert.match(promptTsx, /useDrawerResize\(/);
  assert.match(promptTsx, /<DrawerResizer\s+resize=\{drawerResize\}\s*\/>/);
  assert.match(promptTsx, /drawerResize\.shouldIgnoreBackdropClick\(\)/);
});

test('Ant Design drawer (Skills) shares floating layout, scroll containment, and DrawerResizer', () => {
  const targets = [
    {
      cssRel: 'pages/settings/panes/skills/SkillsPane.css',
      tsxRel: 'pages/settings/panes/skills/SkillsDetailDrawer.tsx',
      root: 'skl-drawer-root',
      section: 'skl-drawer',
    },
  ];

  const antOverrides = extractBlock(readText(path.join(webSrc, 'styles/_ant.scss')), '.ant-drawer {');
  assert.match(antOverrides, /\.ant-drawer-section\s*\{[\s\S]*?overflow:\s*hidden;/);
  assert.match(antOverrides, /\.ant-drawer-header,\s*\.ant-drawer-footer\s*\{[\s\S]*?flex:\s*0 0 auto;/);
  assert.match(antOverrides, /\.ant-drawer-body\s*\{[\s\S]*?flex:\s*1 1 auto;[\s\S]*?min-height:\s*0;[\s\S]*?overflow:\s*auto;/);

  for (const { cssRel, tsxRel, root, section } of targets) {
    const css = readText(path.join(webSrc, cssRel));
    const mask = extractBlock(css, `.${root} .ant-drawer-mask {`);
    assert.match(mask, /background:\s*var\(--drawer-scrim\);/);
    assert.match(mask, /backdrop-filter:\s*none;/);

    const wrapper = extractBlock(css, `.${root} .ant-drawer-content-wrapper {`);
    assert.match(wrapper, /margin-block:\s*var\(--drawer-inset,\s*8px\);/);
    assert.match(wrapper, /margin-inline-end:\s*var\(--drawer-inset,\s*8px\);/);
    assert.match(wrapper, /max-inline-size:\s*calc\(100vw - var\(--drawer-inset,\s*8px\) \* 2\);/);

    const panel = extractBlock(css, `.ant-drawer-section.${section} {`);
    assert.match(panel, /overflow:\s*hidden;/);
    assert.match(panel, /border:\s*1px solid var\(--border\);/);
    assert.match(panel, /border-radius:\s*var\(--radius\);/);
    assert.match(panel, /overscroll-behavior:\s*contain;/);

    assert.match(css, new RegExp(`@media\\s*\\(prefers-reduced-motion:\\s*reduce\\)[\\s\\S]*?\\.${root} \\.ant-drawer-mask,[\\s\\S]*?animation:\\s*none;[\\s\\S]*?transition:\\s*none;`));
    assert.match(css, new RegExp(`@media\\s*\\(max-width:\\s*640px\\)[\\s\\S]*?\\.${root} \\.ant-drawer-content-wrapper\\s*\\{[\\s\\S]*?margin:\\s*0;[\\s\\S]*?max-inline-size:\\s*100vw;[\\s\\S]*?\\.ant-drawer-section\\.${section}\\s*\\{[\\s\\S]*?border:\\s*0;[\\s\\S]*?border-radius:\\s*0;`));

    const tsx = readText(path.join(webSrc, tsxRel));
    assert.match(tsx, /<Drawer[\s\S]*?placement="right"/);
    assert.match(tsx, /useDrawerResize\(/);
    assert.match(tsx, /size=\{drawerResize\.width\}/);
    assert.match(tsx, /style=\{drawerResize\.drawerStyle\}/);
    assert.match(tsx, /<DrawerResizer\s+resize=\{drawerResize\}\s*\/>/);
    assert.match(tsx, /drawerResize\.shouldIgnoreBackdropClick\(\)/);
    assert.match(tsx, /destroyOnHidden/);
    assert.match(tsx, /title=\{\s*<header className="skl-drawer-head">/);
    assert.match(tsx, /footer=\{\s*<footer className="skl-drawer-foot">/);
    assert.match(tsx, /header: 'skl-drawer-header'/);
    assert.match(tsx, /footer: 'skl-drawer-footer'/);
  }
});

test('QuickChat drawer (.qc-popover) uses floating layout, 2/3 viewport max width, keyboard resize, and mobile fallback', () => {
  const qcCss = readText(path.join(webSrc, 'host/quickchat/QuickChatWidget.css'));
  const qcTsx = readText(path.join(webSrc, 'host/quickchat/QuickChatWidget.tsx'));
  const qcLayout = readText(path.join(webSrc, 'host/quickchat/QuickChatWidget.layout.ts'));

  const popover = extractBlock(qcCss, '.qc-popover {');
  // QuickChatWidget.css 回落字面量已按 D24 收敛为 8px，与 _theme.scss --drawer-inset 唯一值一致。
  assert.match(popover, /top:\s*var\(--drawer-inset,\s*8px\);/);
  assert.match(popover, /right:\s*var\(--drawer-inset,\s*8px\);/);
  assert.match(popover, /bottom:\s*var\(--drawer-inset,\s*8px\);/);
  assert.match(popover, /width:\s*min\(\s*var\(--qc-drawer-w,\s*620px\),\s*calc\(100vw - var\(--drawer-inset,\s*8px\) \* 2\)\s*\);/);
  assert.match(popover, /border:\s*1px solid var\(--border\);/);
  assert.match(popover, /border-radius:\s*var\(--radius\);/);
  assert.match(popover, /overflow:\s*hidden;/);
  assert.match(popover, /overscroll-behavior:\s*contain;/);

  assert.match(qcCss, /@keyframes\s+qc-drawer-in\s*\{/);
  assert.match(qcCss, /@media\s*\(max-width:\s*640px\)\s*\{[\s\S]*?\.qc-popover\s*\{[\s\S]*?inset:\s*0;[\s\S]*?width:\s*100vw;[\s\S]*?border-radius:\s*0;[\s\S]*?\.qc-drawer-resizer\s*\{[\s\S]*?display:\s*none;/);
  assert.match(qcTsx, /'--qc-drawer-w':\s*`\$\{drawerWidth\}px`/);
  assert.match(qcTsx, /onKeyDown=\{layout\.onResizeKeyDown\}/);
  assert.match(qcLayout, /computeDrawerMaxWidth\(viewport,\s*DRAWER_MIN_WIDTH\)/);
  assert.doesNotMatch(qcLayout, /DRAWER_MAX_WIDTH\s*=\s*960/);
});

test('bundled requirements plugin drawer (dialog.dlg-drawer) keeps floating sheet styles; issue detail opens as a right-side AppDrawer', () => {
  // 前端已 React 化（legacy markup.html / app.js 已删除）：样式断言读迁移后的 styles/requirements.css
  // （legacy style.css 原样迁入）；问题详情抽屉守卫改读 IssueDetailDrawer.tsx
  // （legacy <dialog id="issueDetailDialog" class="dlg dlg-drawer"> → 共享 AppDrawer）。
  const reqCss = readText(path.join(repoRoot, 'bundled-plugins/requirements/frontend/src/styles/requirements.css'));
  const issueDrawerTsx = readText(path.join(repoRoot, 'bundled-plugins/requirements/frontend/src/pages/requirements/components/review/IssueDetailDrawer.tsx'));
  const reqI18n = readText(path.join(repoRoot, 'bundled-plugins/requirements/frontend/src/i18n/copies.js'));

  const drawer = extractBlock(reqCss, 'dialog.dlg-drawer {');
  assert.match(drawer, /position:\s*fixed;/);
  assert.match(drawer, /inset:\s*10px 10px 10px auto;/);
  assert.match(drawer, /width:\s*min\(var\(--drawer-width,\s*480px\),\s*calc\(100vw - 20px\)\);/);
  assert.match(drawer, /height:\s*calc\(100dvh - 20px\);/);
  assert.match(drawer, /overflow:\s*hidden;/);
  assert.match(drawer, /border-radius:\s*var\(--radius-lg\);/);
  assert.doesNotMatch(drawer, /\bdisplay:/);
  assert.match(reqCss, /\.drawer-resizer\s*\{[\s\S]*?cursor:\s*col-resize;/);
  assert.match(reqCss, /@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{[\s\S]*?dialog\.dlg-drawer\[open\]/);
  assert.match(reqCss, /@media\s*\(max-width:\s*640px\)\s*\{[\s\S]*?dialog\.dlg-drawer\s*\{[\s\S]*?inset:\s*0;[\s\S]*?border-radius:\s*0;[\s\S]*?\.drawer-resizer\s*\{[\s\S]*?display:\s*none;/);

  // Review issue detail must open as a right-side floating drawer (shared AppDrawer，与迁移后的
  // #issueDetailDialog.dlg-drawer --drawer-width: 560px 同宽), not a centered modal dialog（dlg-md）
  assert.match(issueDrawerTsx, /<AppDrawer\s/);
  assert.match(issueDrawerTsx, /width=\{560\}/);
  assert.match(issueDrawerTsx, /title=\{copy\.issueDetail\}/);
  assert.doesNotMatch(issueDrawerTsx, /<Modal|dlg-md/);
  // legacy 的 data-drawer-resizer / setupDrawerResizers / MAX_RATIO=2/3 拖拽调宽随 DOM 控制器删除：
  // 插件内抽屉改用 antd Drawer 固定宽度，宿主层抽屉的拖宽由 apps/web 的 useDrawerResize 体系承担
  // （见上方 PluginMarket / Skills / QuickChat 用例），插件内不再自绘 resizer。
  assert.match(reqCss, /dialog\.dlg-drawer::backdrop\s*\{[\s\S]*?background:\s*transparent;/);
  assert.match(reqCss, /dialog\.dlg-drawer::backdrop\s*\{[\s\S]*?backdrop-filter:\s*none;/);
  assert.match(reqCss, /transition-property:\s*opacity,\s*transform,\s*display,\s*overlay;/);
  assert.match(reqCss, /transition-behavior:\s*allow-discrete;/);
  assert.match(reqCss, /@starting-style\s*\{[\s\S]*?dialog\.dlg-drawer\[open\]:not\(\[data-closing\]\)/);
  assert.match(reqI18n, /resizeDrawer:\s*'拖拽调整抽屉宽度（双击恢复默认宽度）'/);
  assert.match(reqI18n, /resizeDrawer:\s*'Drag to resize drawer width \(double-click to reset\)'/);
});

test('bundled requirements plugin hides visual scrollbars while keeping preview and compare scrollbars', () => {
  // legacy style.css 已迁到 React 前端的 styles/requirements.css（选择器组与限高口径原样保留）
  const reqCss = readText(path.join(repoRoot, 'bundled-plugins/requirements/frontend/src/styles/requirements.css'));
  assert.match(reqCss, /\*\s*\{\s*scrollbar-width:\s*none;\s*\}/);
  assert.match(
    reqCss,
    /@supports\s+not\s*\(scrollbar-width:\s*none\)\s*\{[\s\S]*?\*::-webkit-scrollbar\s*\{[\s\S]*?display:\s*none;/,
  );
  // 章节 chips（.diff-sections-list）相对限高 + 内部滚动（WHTEST-1053），所以重新加入细滚动条选择器组。
  assert.match(
    reqCss,
    /#docViewerBody,\s*\n\.compare-diff-view,\s*\n\.code-list-scroll,\s*\n\.align-card-body,\s*\n\.viewer-history-list,\s*\n\.diff-sections-list\s*\{[\s\S]*?scrollbar-width:\s*thin;/,
  );
  assert.match(
    reqCss,
    /#docViewerBody::-webkit-scrollbar,\s*\n\s*\.compare-diff-view::-webkit-scrollbar,\s*\n\s*\.code-list-scroll::-webkit-scrollbar,\s*\n\s*\.align-card-body::-webkit-scrollbar,\s*\n\s*\.viewer-history-list::-webkit-scrollbar,\s*\n\s*\.diff-sections-list::-webkit-scrollbar\s*\{[\s\S]*?display:\s*block;/,
  );
  // 匹配主布局规则（display:flex 开头），而非细滚动条选择器组里同名结尾的那条。
  const sectionsListRule = /\.diff-sections-list\s*\{\s*display:\s*flex;[^}]*\}/.exec(reqCss)?.[0];
  assert.ok(sectionsListRule);
  // 必须有相对限高（min(40vh, 320px)）且内部可滚动，避免变更章节较多时挤垮差异视图并裁切 chips。
  assert.match(sectionsListRule, /max-height:\s*min\(\s*40vh\s*,\s*320px\s*\)/);
  assert.match(sectionsListRule, /overflow-y:\s*auto/);
});

test('bundled requirements plugin keeps document-only review and compare workbench (issues workbench tab removed)', () => {
  // 前端已 React 化（legacy markup.html / app.js / renderers.js 已删除）：守卫改读 React 页面壳
  // RequirementsApp.tsx 与各组件源码标记；样式读迁移后的 styles/requirements.css；i18n 读 copies.js。
  const pluginFrontend = path.join(repoRoot, 'bundled-plugins/requirements/frontend/src');
  const reqApp = readText(path.join(pluginFrontend, 'pages/requirements/RequirementsApp.tsx'));
  const docsView = readText(path.join(pluginFrontend, 'pages/requirements/components/DocsView.tsx'));
  const workbench = readText(path.join(pluginFrontend, 'pages/requirements/components/RequirementsWorkbench.tsx'));
  const viewer = readText(path.join(pluginFrontend, 'pages/requirements/components/DocViewerDrawer.tsx'));
  const editor = readText(path.join(pluginFrontend, 'pages/requirements/components/requirements/ReqEditorDialog.tsx'));
  const compare = readText(path.join(pluginFrontend, 'pages/requirements/components/CompareWorkbench.tsx'));
  const alignPanel = readText(path.join(pluginFrontend, 'pages/requirements/components/compare/AlignPanel.tsx'));
  const diffView = readText(path.join(pluginFrontend, 'pages/requirements/components/compare/DiffView.tsx'));
  const diffPanel = readText(path.join(pluginFrontend, 'pages/requirements/components/compare/DocDiffPanel.tsx'));
  const codePanel = readText(path.join(pluginFrontend, 'pages/requirements/components/compare/CodePanel.tsx'));
  const splitDialog = readText(path.join(pluginFrontend, 'pages/requirements/components/SplitHandoffDialog.tsx'));
  const pickDialog = readText(path.join(pluginFrontend, 'pages/requirements/components/review/DimensionPickDialog.tsx'));
  const runStore = readText(path.join(pluginFrontend, 'pages/requirements/components/review/runStore.ts'));
  const checks = readText(path.join(pluginFrontend, 'pages/requirements/components/review/checks.ts'));
  const docReview = readText(path.join(pluginFrontend, 'pages/requirements/components/DocReviewView.tsx'));
  const reqApi = readText(path.join(pluginFrontend, 'pages/requirements/api.ts'));
  const reqI18n = readText(path.join(pluginFrontend, 'i18n/copies.js'));
  const reqCss = readText(path.join(pluginFrontend, 'styles/requirements.css'));
  const reqUi = [reqApp, docsView, workbench, viewer, editor, compare, alignPanel, diffView, diffPanel, codePanel, splitDialog, pickDialog, runStore, checks, docReview].join('\n');

  // 3-tab view switch（问题报告页签已整体移除）& 头部评审入口（React 页面壳 RequirementsApp）
  assert.match(reqApp, /type MainView = 'docs' \| 'reqs' \| 'compare';/);
  assert.match(reqApp, /\(\['docs', 'reqs', 'compare'\] as const\)\.map/);
  assert.match(reqApp, /view === 'docs' \? copy\.mainTabDocs : view === 'reqs' \? copy\.mainTabReqs : copy\.mainTabCompare/);
  assert.doesNotMatch(reqApp, /'issues'/);
  assert.doesNotMatch(reqApp, /data-main-view="issues"|tabMainIssues|mainIssuesBadge/);
  assert.match(reqApp, /copy\.docReview\b/);
  assert.match(reqApp, /mainView === 'reqs' \? \(/);

  // 下线入口随 legacy DOM 一起移除：这些 id / 交互标记不允许在任何 React 组件里复活
  for (const gone of ['docManageDialog', 'btnHeaderBatchReview', 'batchReviewDialog', 'reqReviewDialog', 'btnBatchReview', 'btnBatchApprove', 'issueScopeFilter', 'btnIssuesApproveReady', 'btnIssueApplyOpen', 'dtab-review', 'mainIssuesPane', 'unifiedIssuesTable', 'issuesPager', 'docVersionsDialog', 'docDiffDialog', 'docViewerTablist', 'vtab-structure', 'vpanel-structure', 'vtab-versions', 'vpanel-versions', 'splitModeSwitch']) {
    assert.ok(!reqUi.includes(gone), gone + ' 应已随 legacy markup 移除');
  }

  // 文档列表：默认全宽工作台（React DocsView + antd 表格）与行内动作
  //（legacy data-doc-view / data-doc-update / data-split-doc 行标记 → DocsView 行内按钮回调）
  assert.match(docsView, /className="req-table-wrap"/);
  assert.match(docsView, /<Table<RequirementDocument>/);
  assert.match(docsView, /onOpenViewer\(d\.id/);
  assert.match(docsView, /onUpdateVersion\(d\.id\)[\s\S]{0,40}copy\.actionUpdateVersion/);
  assert.match(docsView, /onSplit\(d\.id\)[\s\S]{0,20}copy\.actionSplit/);
  assert.ok(!reqUi.includes('data-doc-split'));

  // 文档预览抽屉（legacy docViewerDialog → 共享 AppDrawer）：原文 / 历史版本两个页签，结构页签不再存在
  assert.match(viewer, /type ViewerTab = 'text' \| 'history';/);
  assert.match(viewer, /viewer-history-list/);

  // 需求列表：文档版本 / 变更类型筛选、文档版本列与编辑抽屉的版本字段（legacy 静态标记 → React 列定义 / 表单）
  assert.match(workbench, /aria-label=\{copy\.ariaDocVerFilter\}/);
  assert.match(workbench, /aria-label=\{copy\.ariaChangeTagFilter\}/);
  assert.match(workbench, /title: copy\.colDocVer/);
  assert.match(workbench, /docVersionId: docVersionId \|\| undefined/);
  assert.match(workbench, /changeTag: changeTag \|\| undefined/);
  assert.match(editor, /name="docVersionId"/);

  // 变更对照工作台：局部页签（需求变更 / 代码变更 / 需码对照）、只看变更 scope、
  // 文档 / 修订 / 项目版本 选择与三个面板（React CompareWorkbench）
  assert.match(compare, /const subViewOptions[\s\S]*?cmpTabDoc[\s\S]*?cmpTabCode[\s\S]*?cmpTabAlign/);
  assert.match(compare, /\{ label: copy\.diffChangesOnly, value: 'changes' \}/);
  assert.match(compare, /\{ label: copy\.cmpModeFull, value: 'full' as AlignMode \}/);
  assert.match(compare, /id="cmp-doc-select"[\s\S]*?id="cmp-doc-from"[\s\S]*?id="cmp-doc-to"/);
  assert.match(compare, /id="cmp-base-pv"[\s\S]*?id="cmp-target-pv"/);
  assert.match(compare, /<DocDiffPanel[\s\S]*?<CodePanel[\s\S]*?<AlignPanel/);

  // legacy render* 函数的 React 落点：AI 差异说明、对齐报告加载、章节定位与差异行标记
  assert.match(compare, /const runDocDiffAi = /);
  assert.match(compare, /mode: full \? 'full' : 'incremental'/);
  assert.match(compare, /changesOnly: true/);
  assert.match(compare, /api\.getCompareAlign\(/);
  // WHTEST-1524 全量转交：AI 差异分析不再由页面自收结果——占位（AH.runKey + acquire）后
  // openChat 转交对话，由对话侧工具分析与落库。
  assert.match(compare, /AH\.runKey\('doc_diff', /);
  assert.match(compare, /AH\.buildPrompt\(/);
  assert.match(compare, /await openChat\(prompt, true, \{/);
  assert.match(compare, /impactedRequirements/);
  assert.match(compare, /addedByCode/);
  assert.match(compare, /removedByCode/);
  assert.match(diffPanel, /const jumpToDiffSection/);
  assert.match(diffPanel, /diff-sections-list/);
  assert.match(diffView, /data-diff-row/);
  assert.match(diffView, /changesOnly/);
  // 「补录为需求」行内采纳入口已下线：AlignPanel 只保留打开需求回调；legacy data 标记仍不许复活
  assert.doesNotMatch(alignPanel, /onAdopt|cmpAdoptReqBtn/);
  assert.match(alignPanel, /onOpenReq/);
  assert.ok(!reqUi.includes('data-cmp-adopt-req') && !reqUi.includes('data-cmp-open-req'));

  // 拆解转交对话执行：修订版本随文档拉取（loadSplitDocVersions → api.documentVersions），
  // 拆分模式切换已移除；疑似删减需求不再走勾选归档，指令文本指明调用需求生成工具直接入库
  assert.match(splitDialog, /api\.documentVersions\(/);
  assert.match(splitDialog, /SH\.buildPrompt\(range, copy\.splitHandoffPrompt\)/);
  assert.ok(!reqUi.includes('removedReqIds'));

  // 问题工作台取数随页签下线：页面组件不再直接调 reviews/issues/list（api.ts 保留端点封装做兼容）
  assert.ok(!/reviews\/issues\/list|listIssues\(/.test(reqUi));
  // WHTEST-1198: 页面不再改问题状态；「转需求」前端入口也已下线（服务端保留兼容，前端不再调用；
  // 完整守卫见 requirementsReviewFlow.test.ts）
  assert.ok(!/reviews\/issues\/update|documents\/review\/issue-update|documents\/review\/issue-to-req/.test(reqUi + reqApi));

  // Bilingual copy symmetry for 3-tab layout & compare workbench
  assert.match(reqI18n, /mainTabDocs:\s*'文档管理'/);
  assert.match(reqI18n, /mainTabDocs:\s*'Document Management'/);
  assert.match(reqI18n, /mainTabReqs:\s*'需求列表'/);
  assert.match(reqI18n, /mainTabReqs:\s*'Requirements'/);
  assert.doesNotMatch(reqI18n, /mainTabIssues:/);
  // 静态回落文案（legacy data-i18n）已随 markup 删除：页签名只从 i18n 词典读取（见上方 copy.mainTabDocs 判定）
  assert.match(reqI18n, /mainTabCompare:\s*'变更对照'/);
  assert.match(reqI18n, /mainTabCompare:\s*'Change Compare'/);
  assert.match(reqI18n, /actionView:\s*'预览'/);
  assert.match(reqI18n, /actionView:\s*'Preview'/);
  assert.match(reqI18n, /actionUpdateVersion:\s*'更新文档'/);
  assert.match(reqI18n, /actionSplit:\s*'拆分需求点'/);
  assert.match(reqI18n, /actionSplit:\s*'Split Requirements'/);
  assert.match(reqI18n, /actionUpdateVersion:\s*'Update'/);
  assert.match(reqI18n, /cmpTabAlign:\s*'需码对照'/);
  assert.match(reqI18n, /cmpTabAlign:\s*'PRD vs Code'/);
  assert.match(reqI18n, /cmpModeFull:\s*'全量对照'/);
  assert.match(reqI18n, /cmpModeFull:\s*'Full'/);
  assert.match(reqI18n, /cmpAiDocDiff:\s*'AI 差异分析'/);
  assert.match(reqI18n, /cmpAiDocDiff:\s*'AI Diff Analysis'/);
  // 拆解转交对话执行：拆分模式键已随模式切换移除；转交文案中英成对
  assert.match(reqI18n, /splitHandoffBtn:\s*'转交对话执行'/);
  assert.match(reqI18n, /splitHandoffBtn:\s*'Hand off to chat'/);
  assert.match(reqI18n, /viewerHistory:\s*'历史版本'/);
  assert.match(reqI18n, /viewerHistory:\s*'History'/);
  assert.match(reqI18n, /diffChangesOnly:\s*'只看变更'/);
  assert.match(reqI18n, /diffChangesOnly:\s*'Changes Only'/);
  assert.match(reqI18n, /diffShowAll:\s*'全部内容'/);
  assert.match(reqI18n, /diffShowAll:\s*'Full Text'/);
  assert.match(reqI18n, /diffSectionsLabel:\s*'变更章节'/);
  assert.match(reqI18n, /diffSectionsLabel:\s*'Changed Sections'/);
  assert.match(reqI18n, /docReview:\s*'文档评审'/);
  assert.match(reqI18n, /docReview:\s*'Doc Review'/);
  assert.match(reqI18n, /reviewCompletion:\s*'文档评审完成率'/);
  assert.match(reqI18n, /reviewCompletion:\s*'Doc Review Progress'/);
  assert.doesNotMatch(reqI18n, /issueColTarget:/);
  // 「补录为需求 / 转为需求」转换链路的文案键随入口一并删除（中英成对）
  assert.doesNotMatch(reqI18n, /cmpAdoptReqBtn:|cmpAdoptSyncFailedToast:|convertToReq:|issueConvertedOk:/);

  // Dimension picker & incremental failed-dimension retry (no blind full re-run)
  assert.match(pickDialog, /export function DimensionPickDialog/);
  assert.match(pickDialog, /onStart: \(dimensionIds: string\[\], mergeExisting: boolean\) => void;/);
  // openDocReviewDialog(doc.id, autoRun) 的自动起跑签名已随 legacy 控制器删除：React 只能经
  // 头部按钮 / DimensionPickDialog 的 onStart 起跑（不自动起跑）
  assert.match(checks, /export function getFailedReviewDimensions/);
  assert.match(docReview, /copy\.retryFailedDimsBtn\(/);
  assert.match(docReview, /copy\.retrySingleDimBtn/);
  assert.match(docReview, /copy\.docReviewStopBtn/);
  // WHTEST-1524 全量转交：mergeExisting 不再进指令（合并语义由对话侧工具整份落库取代），
  // 但占位/运行条目仍计算并携带它——失败维度重跑的「仅重跑失败」口径不变。
  assert.match(runStore, /const mergeExisting = Boolean\(options\.mergeExisting && hasExistingReview\);/);
  assert.match(runStore, /mergeExisting,/);
  assert.match(reqI18n, /docReviewPickTitle:\s*'选择本次评审维度'/);
  assert.match(reqI18n, /docReviewPickTitle:\s*'Select Dimensions to Review'/);
  assert.match(reqI18n, /retryFailedDimsBtn:/);

  // 问题工作台分页控件随页签一并下线
  assert.ok(!/issuesPager|issuesPageSizeSelect|issuesPagerPages/.test(reqUi));
  assert.ok(!/page:\s*iv\.page|pageSize:\s*iv\.pageSize/.test(reqUi));
  // ariaPageSize 仍由需求列表的分页下拉使用（文档列表分页走 antd Pagination）
  assert.match(reqI18n, /ariaPageSize:\s*'每页显示条数'/);
  assert.match(reqI18n, /ariaPageSize:\s*'Items per page'/);
  assert.match(workbench, /aria-label=\{copy\.ariaPageSize\}/);
  // 工作台汇总键随页签成对删除
  assert.doesNotMatch(reqI18n, /issueHighSevNote:|issuePagerOpenNote:|issueSummaryBar:/);

  // Workbench-only styling is removed with the pane；diff 行 / 章节样式保留
  assert.doesNotMatch(reqCss, /\.issue-target-cell|\.issue-req-link|\.unified-issues-table|#mainIssuesPane/);
  assert.match(reqCss, /\.diff-gap-row td/);
  assert.match(reqCss, /\.diff-sections-summary/);
});
