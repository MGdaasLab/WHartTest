import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const repoRoot = path.resolve(__dirname, '../../..');

function readWebCss(relPath: string): string {
  return fs.readFileSync(path.join(webSrc, relPath), 'utf8');
}

function extractBlock(css: string, selectorStart: string): string {
  const start = css.indexOf(selectorStart);
  assert.notEqual(start, -1, `Expected to find selector "${selectorStart}"`);
  const braceOpen = css.indexOf('{', start);
  assert.notEqual(braceOpen, -1, `Expected opening brace for "${selectorStart}"`);
  let depth = 0;
  for (let i = braceOpen; i < css.length; i += 1) {
    if (css[i] === '{') depth += 1;
    else if (css[i] === '}') {
      depth -= 1;
      if (depth === 0) return css.slice(start, i + 1);
    }
  }
  throw new Error(`Unclosed CSS block for "${selectorStart}"`);
}

test('_theme.scss defines opaque solid --table-head tokens for both light and dark themes', () => {
  const themeCss = readWebCss('styles/_theme.scss');
  const lightRoot = extractBlock(themeCss, ':root {');
  const darkRoot = extractBlock(themeCss, '&[data-theme="dark"] {');

  const lightMatch = lightRoot.match(/--table-head:\s*([^;]+);/);
  const darkMatch = darkRoot.match(/--table-head:\s*([^;]+);/);

  assert.ok(lightMatch, 'light :root must define --table-head');
  assert.ok(darkMatch, 'dark :root must define --table-head');

  assert.match(lightMatch[1].trim(), /^#[0-9a-fA-F]{6}$/);
  assert.match(darkMatch[1].trim(), /^#[0-9a-fA-F]{6}$/);
});

test('_theme.scss table system uses separate borders, var(--table-head), scroll-padding-top, and panel corner inheritance', () => {
  const themeCss = readWebCss('styles/_theme.scss');
  const appleTableSection = themeCss.slice(themeCss.indexOf('/* ---------- 8. 表格体系'));

  assert.doesNotMatch(appleTableSection, /border-collapse:\s*collapse;/);
  assert.doesNotMatch(appleTableSection, /:root\[data-theme="dark"\]\s+\.table\s+:where\(thead\)\s+th/);

  const baseTableWrap = extractBlock(themeCss, '.table-wrap {');
  assert.match(baseTableWrap, /scroll-padding-top:\s*\d+px;/);

  const appleTableWrap = extractBlock(appleTableSection, '.table-wrap {');
  assert.match(appleTableWrap, /scroll-padding-top:\s*\d+px;/);
  const panelCorners = extractBlock(appleTableSection, '.panel > .table-wrap {');
  assert.match(panelCorners, /&:first-child\s*\{[^}]*border-top-left-radius:\s*inherit;/);
  assert.match(panelCorners, /&:last-child\s*\{[^}]*border-bottom-left-radius:\s*inherit;/);

  const appleTable = extractBlock(appleTableSection, '.table {');
  assert.match(appleTable, /border-collapse:\s*separate;/);
  assert.match(appleTable, /border-spacing:\s*0;/);

  const appleTheadTh = extractBlock(appleTableSection, '.table :where(thead) th {');
  assert.match(appleTheadTh, /background:\s*var\(--table-head\);/);
  assert.match(appleTheadTh, /border-bottom:\s*1px solid var\(--border\);/);
  assert.doesNotMatch(appleTheadTh, /rgba\(/);
});

test('all component tables unify headers on var(--table-head) and configure bounded antd table scrolling', () => {
  const sharedCss = readWebCss('pages/project/shared/shared.css');
  // 弹窗经 portal 渲染在 .project-config-page 之外：锚点表的共用样式两个作用域都写（页面 + .versions-dialog 面板）。
  const anchorTable = extractBlock(sharedCss, '.versions-dialog .pc-anchor-table {');
  assert.match(anchorTable, /border-collapse:\s*separate;/);
  assert.match(anchorTable, /border-spacing:\s*0;/);
  const anchorTh = extractBlock(sharedCss, '.versions-dialog .pc-anchor-table th {');
  assert.match(anchorTh, /background:\s*var\(--table-head\);/);

  const versionsCss = readWebCss('pages/project/versions/VersionsPage.css');
  const changesWrap = extractBlock(versionsCss, '.versions-dialog .versions-changes-wrap {');
  assert.match(changesWrap, /scroll-padding-top:\s*\d+px;/);
  const changesTh = extractBlock(versionsCss, '.versions-dialog .versions-changes-table th {');
  assert.match(changesTh, /inset-block-start:\s*0;/);
  assert.match(changesTh, /z-index:\s*2;/);

  const nodesCss = readWebCss('pages/nodes/NodesPane.css');
  const nodesTsx = fs.readFileSync(path.join(webSrc, 'pages/nodes/NodesPane.tsx'), 'utf8');
  const nodesWrap = extractBlock(nodesCss, '.nodes-table-wrap {');
  assert.match(nodesWrap, /overflow:\s*hidden;/);
  assert.match(nodesWrap, /min-height:\s*0;/);
  // 6725e3e0 之后 NodesPane.tsx 经 prettier 重排：滚动属性的字面量可能被改写为双引号，两种引号都接受。
  // 新增「环境异常」列后最小横向宽度 760 → 880。
  assert.match(nodesTsx, /scroll=\{\{ x: 880, y: (['"])100%\1 \}\}/);
  const nodesBody = extractBlock(nodesCss, '.nodes-table-wrap .nodes-table .ant-table-body {');
  assert.match(nodesBody, /overflow:\s*auto;/);
  const nodesThead = extractBlock(nodesCss, '.nodes-table thead {');
  assert.match(nodesThead, /background:\s*var\(--table-head\);/);
  const nodesFirstTh = extractBlock(nodesCss, '.nodes-table thead th:first-child {');
  assert.match(nodesFirstTh, /inset-inline-start:\s*0;/);
  assert.match(nodesFirstTh, /z-index:\s*3;/);

  const usersCss = readWebCss('pages/settings/panes/users/userManagement.css');
  const usersTsx = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/users/UserManagementPane.tsx'), 'utf8');
  const usersTableTsx = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/users/UserTable.tsx'), 'utf8');
  assert.match(usersTsx, /panel page-panel ump-panel/);
  assert.match(usersTableTsx, /scroll=\{\{ x: 1180, y: '100%' \}\}/);
  const usersScroll = extractBlock(usersCss, '.ump-panel .ump-table-scroll {');
  assert.match(usersScroll, /flex:\s*1 1 auto;/);
  assert.match(usersScroll, /min-height:\s*0;/);
  assert.match(usersScroll, /overflow:\s*hidden;/);
  const usersBody = extractBlock(usersCss, '.ump-table-scroll .ump-table .ant-table-body {');
  assert.match(usersBody, /flex:\s*1 1 auto;/);
  assert.match(usersBody, /min-height:\s*0;/);
  assert.match(usersBody, /overflow:\s*auto;/);
  const orgsCss = readWebCss('pages/settings/panes/orgs/org-management.css');
  const orgsTsx = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/orgs/OrgTree.tsx'),
    'utf8',
  );
  const orgsPageTsx = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/orgs/OrgManagementPane.tsx'),
    'utf8',
  );
  const themeCss = readWebCss('styles/_theme.scss');
  assert.match(orgsPageTsx, /page page--fixed org-page/);
  assert.match(extractBlock(themeCss, '.page--fixed {'), /display:\s*flex;/);
  assert.match(extractBlock(themeCss, '.page--fixed {'), /flex-direction:\s*column;/);
  // 组织树改用固定高度 Flex 链：不按内容反算高度，表体始终拿剩余空间并自己滚动。
  assert.doesNotMatch(orgsTsx, /useStableTableBodyHeight/);
  assert.doesNotMatch(orgsTsx, /new ResizeObserver\(/);
  assert.match(orgsTsx, /scroll=\{\{ x: 780, y: '100%' \}\}/);
  const orgsLayout = extractBlock(orgsCss, '.org-layout {');
  assert.match(orgsLayout, /flex:\s*1 1 0;/);
  assert.match(orgsLayout, /min-height:\s*0;/);
  assert.match(orgsLayout, /overflow:\s*hidden;/);
  const orgsSection = extractBlock(orgsCss, '.org-layout > section {');
  assert.match(orgsSection, /flex:\s*1 1 auto;/);
  assert.match(orgsSection, /min-height:\s*0;/);
  assert.match(orgsSection, /overflow:\s*hidden;/);
  const orgsWrap = extractBlock(orgsCss, '.org-layout > section > .table-wrap {');
  assert.match(orgsWrap, /flex:\s*1 1 auto;/);
  assert.match(orgsWrap, /min-height:\s*0;/);
  assert.match(orgsWrap, /overflow:\s*hidden;/);
  const orgsBody = extractBlock(
    orgsCss,
    '.org-layout > section > .table-wrap > .org-table .ant-table-body {',
  );
  assert.match(orgsBody, /flex:\s*1 1 auto;/);
  assert.match(orgsBody, /min-height:\s*0;/);
  assert.match(orgsBody, /overflow:\s*auto;/);

  const notificationsCss = readWebCss('pages/notifications/NotificationsPane.css');
  const pickerList = extractBlock(notificationsCss, '.ntf-picker-list {');
  assert.match(pickerList, /scroll-padding-top:\s*\d+px;/);
  const pickerHead = extractBlock(notificationsCss, '.ntf-picker-head {');
  assert.match(pickerHead, /background:\s*var\(--table-head\);/);
  assert.match(pickerHead, /border-bottom:\s*1px solid var\(--border-soft\);/);

  const chatMessagesCss = readWebCss('pages/chat/ChatPage.messages.css');
  const chatMdTh = extractBlock(chatMessagesCss, '.page-chat .chat-md-table th {');
  assert.match(chatMdTh, /background:\s*var\(--table-head\);/);

  const quickChatCss = readWebCss('host/quickchat/QuickChatWidget.css');
  const qcMdTh = extractBlock(quickChatCss, '.qc-popover .chat-md-table th {');
  assert.match(qcMdTh, /background:\s*var\(--table-head\);/);
});

test('RuntimeEnv.css removes undefined tokens and keeps opaque sticky headers and row heads', () => {
  const runtimeCss = readWebCss('pages/settings/panes/runtime/RuntimeEnv.css');
  assert.doesNotMatch(runtimeCss, /--bg-subtle|--bg-surface|--radius-md|--shadow-xs/);

  const region = extractBlock(runtimeCss, '.rtenv-table-region {');
  assert.match(region, /scroll-padding-top:\s*\d+px;/);
  assert.match(region, /background:\s*var\(--surface\);/);

  const thead = extractBlock(runtimeCss, '.rtenv-table thead {');
  assert.match(thead, /background:\s*var\(--table-head\);/);

  const theadTh = extractBlock(runtimeCss, '.rtenv-table thead th {');
  assert.match(theadTh, /position:\s*sticky;/);
  assert.match(theadTh, /inset-block-start:\s*0;/);
  assert.match(theadTh, /z-index:\s*2;/);
  assert.match(theadTh, /background:\s*var\(--table-head\);/);

  const theadFirstTh = extractBlock(runtimeCss, '.rtenv-table thead th:first-child {');
  assert.match(theadFirstTh, /inset-inline-start:\s*0;/);
  assert.match(theadFirstTh, /z-index:\s*3;/);

  const tbodyTh = extractBlock(runtimeCss, '.rtenv-table tbody th {');
  assert.match(tbodyTh, /background:\s*var\(--surface\);/);
});

test('ToolApproval removes shadowed th background override and sets scroll-padding-top on scrollport', () => {
  const panelsCss = readWebCss('pages/settings/panes/approvals/ToolApproval.Panels.css');
  assert.doesNotMatch(panelsCss, /\.ta-table\s+th\s*\{[^}]*background:/);

  const paneCss = readWebCss('pages/settings/panes/approvals/ToolApprovalPane.css');
  const taBody = extractBlock(paneCss, '.ta-body {');
  assert.match(taBody, /scroll-padding-top:\s*\d+px;/);
});

test('requirements doc-review issue table balances title and location widths via table-layout: fixed and cqi', () => {
  // 前端已 React 化（legacy app.js 已删除）：清单表格结构守卫改读 DocReviewView.tsx，
  // 列宽 / 截断样式断言读迁移后的 styles/requirements.css（legacy style.css 原样迁入）。
  const docReviewTsx = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/requirements/frontend/src/pages/requirements/components/DocReviewView.tsx'),
    'utf8',
  );
  const reqCss = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/requirements/frontend/src/styles/requirements.css'),
    'utf8',
  );

  // 「发现问题清单」由 DocReviewView 渲染：标题用 docReviewIssueSectionTitle，清单是 antd Table 的 issueColumns
  assert.match(docReviewTsx, /\{copy\.docReviewIssueSectionTitle\}/);
  assert.match(docReviewTsx, /const issueColumns: ColumnsType<IssueRow> = \[/);
  assert.match(docReviewTsx, /title: copy\.lblLocation/);
  // 位置列不允许回到修复前的 136px 内联定宽（WHTEST-1198 前的旧缺陷形态）
  assert.doesNotMatch(docReviewTsx, /width:\s*136/);

  const issueTable = extractBlock(reqCss, '.doc-review-issue-table {');
  assert.match(issueTable, /table-layout:\s*fixed;/);
  assert.match(issueTable, /width:\s*100%;/);

  // 固定列 = 编号 142 + 维度下限 152 + 严重度 84 = 378px（WHTEST-1198 去掉状态列后由 474px 收窄），
  // 余量仍按 46 : 54 分给「位置」与「跨需求问题」，两列比例不变
  const locCol = extractBlock(reqCss, '.doc-review-issue-table th.col-issue-location {');
  assert.match(locCol, /width:\s*clamp\(200px,\s*calc\(\(100cqi - 378px\) \* 0\.46\),\s*600px\);/);
  // 表头与单元格成对去掉状态列：5 列（React 由 issueColumns 的 5 个 copy.* 列定义守卫，
  // legacy colspan=5 空行静态标记已随 markup 删除），空态文案由 antd emptyText 承载
  const colsStart = docReviewTsx.indexOf('const issueColumns');
  const issueCols = docReviewTsx.slice(colsStart, docReviewTsx.indexOf('];', colsStart));
  assert.equal((issueCols.match(/title: copy\./g) || []).length, 5);
  assert.doesNotMatch(docReviewTsx, /col-issue-state/);
  assert.doesNotMatch(reqCss, /doc-review-issue-table[^{]*col-issue-state/);
  assert.match(docReviewTsx, /emptyText: issueRows\.length > 0 \? copy\.lblNoMatchingIssues : copy\.lblNoBlockingIssues/);

  const titleCol = extractBlock(reqCss, '.doc-review-issue-table th.col-issue-title {');
  assert.match(titleCol, /width:\s*auto;/);

  const clampBlock = extractBlock(reqCss, '.doc-review-issue-title,');
  assert.match(clampBlock, /-webkit-line-clamp:\s*2;/);
  assert.match(clampBlock, /overflow:\s*hidden;/);
  assert.match(clampBlock, /overflow-wrap:\s*anywhere;/);
});

test('requirements plugin selects align with host topbar dropdown via fallback chevron and @supports (appearance: base-select)', () => {
  // legacy style.css 已迁到 React 前端的 styles/requirements.css（select 兜底外观与 dim 行对齐原样保留）
  const reqCss = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/requirements/frontend/src/styles/requirements.css'),
    'utf8',
  );

  const selectBase = extractBlock(reqCss, '\n.select {');
  assert.match(selectBase, /appearance:\s*none;/);
  assert.match(selectBase, /border:\s*1px solid var\(--border\);/);
  assert.match(selectBase, /box-shadow:\s*var\(--shadow-sm\);/);
  assert.match(selectBase, /font-weight:\s*500;/);

  const docSelect = extractBlock(reqCss, '#docReviewDocSelect {');
  assert.match(docSelect, /min-width:\s*192px;/);

  const baseSelectSupport = extractBlock(reqCss, '@supports (appearance: base-select) {');
  assert.match(baseSelectSupport, /appearance:\s*base-select;/);
  assert.match(baseSelectSupport, /\.select::picker-icon\s*\{/);
  assert.match(baseSelectSupport, /\.select:open::picker-icon\s*\{[\s\S]*?rotate\(225deg\)/);
  assert.match(baseSelectSupport, /\.select::picker\(select\)\s*\{[\s\S]*?box-shadow:\s*var\(--shadow-lg\);/);
  assert.match(baseSelectSupport, /\.select option:checked\s*\{[\s\S]*?background:\s*var\(--accent-soft\);/);
  assert.match(baseSelectSupport, /\.select option::checkmark\s*\{[\s\S]*?border-radius:\s*50%;/);
  assert.match(reqCss, /@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{[\s\S]*?\.select::picker-icon/);

  // Review dimension checkbox rows stay vertically centered
  const dimMgrRow = extractBlock(reqCss, '.dim-mgr-row {');
  const dimMgrMain = extractBlock(reqCss, '.dim-mgr-main {');
  const dimMgrCheckbox = extractBlock(reqCss, '.dim-mgr-main input[type="checkbox"] {');
  const dimPreviewCard = extractBlock(reqCss, '.dim-preview-card {');
  const dimPreviewCheckbox = extractBlock(reqCss, '.dim-preview-card input[type="checkbox"] {');
  assert.match(dimMgrRow, /align-items:\s*center;/);
  assert.match(dimMgrMain, /align-items:\s*center;/);
  assert.match(dimMgrCheckbox, /margin:\s*0;/);
  assert.match(dimPreviewCard, /align-items:\s*center;/);
  assert.match(dimPreviewCheckbox, /margin:\s*0;/);

  // Requirement detail view matches list/doc-review full workspace width
  const detailInner = extractBlock(reqCss, '.detail-inner {');
  assert.match(detailInner, /width:\s*100%;/);
  assert.doesNotMatch(detailInner, /max-width:/);
});

test('API keys pane renders a dialog-width token list instead of a fixed 1000px table (WHTEST-2621)', () => {
  // 行卡列表替代 8 列表格：表格与列宽规则不再存在，行卡与撤销按钮的规则要在。
  const apikeysCss = readWebCss('pages/settings/panes/apikeys/ApiKeyManagementPane.css');
  assert.match(apikeysCss, /\.apikeys-page \.apikeys-item \{/);
  assert.match(apikeysCss, /\.apikeys-page \.apikeys-item \+ \.apikeys-item \{/);
  assert.match(apikeysCss, /\.apikeys-page \.apikeys-item-ops \{/);
  assert.doesNotMatch(apikeysCss, /\.apikeys-table/);

  const parts = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/apikeys/ApiKeyManagement.parts.tsx'),
    'utf8',
  );
  assert.match(parts, /<ul className="apikeys-list">/);
  assert.doesNotMatch(parts, /<Table<ApikeyRecord>/, '令牌列表不再用固定最小宽的表格（WHTEST-2621）');
  assert.doesNotMatch(parts, /scroll=\{\{ x:/);
});

test('AntD table container uses the global canvas color and stays separate from the table header', () => {
  const antCss = readWebCss('styles/_ant.scss');
  const container = extractBlock(antCss, '.ant-table-wrapper .ant-table {');
  assert.match(container, /background-color:\s*var\(--bg\)\s*!important;/);

  const themeCss = readWebCss('styles/_theme.scss');
  const lightRoot = extractBlock(themeCss, ':root {');
  const darkRoot = extractBlock(themeCss, '&[data-theme="dark"] {');

  const readToken = (block: string, name: string) => {
    const match = block.match(new RegExp(`--${name}:\\s*([^;]+);`));
    assert.ok(match, `block must define --${name}`);
    assert.match(match[1].trim(), /^#[0-9a-fA-F]{6}$/);
    return match[1].toLowerCase();
  };

  const lightBg = readToken(lightRoot, 'bg');
  const lightHead = readToken(lightRoot, 'table-head');
  const darkBg = readToken(darkRoot, 'bg');
  const darkHead = readToken(darkRoot, 'table-head');

  assert.notEqual(lightBg, lightHead);
  assert.notEqual(darkBg, darkHead);
});
