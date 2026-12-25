/**
 * 会话列表「按项目筛选」与「项目标识」的静态守卫（仓库惯例：组件 / 样式读源码；纯逻辑见 chatSessionGroups.test.ts，
 * 偏好读写与跨标签页同步见 chatSessionViewStore.test.ts）。
 *
 * - 完整对话页左栏（ChatPage.sessions.tsx 的 ChatSidebar）与快捷对话抽屉（QuickChatWidget.sidebar.tsx）共用同一个
 *   工具条左侧「项目」选择器（SessionProjectSelect）；会话视图浮层只保留分组 / 排序 / 筛选，不再重复项目筛选；
 * - 两处会话行的副标题行首都有项目标识，显示与否由同一个 resolveSessionProjectTag 决定（按项目分组时不重复）；
 * - 主会话置顶卡不受筛选影响，也不挂项目标识；
 * - 新增样式只用语义 Token。
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const read = (rel: string) => readFileSync(new URL(rel, import.meta.url), 'utf8');
const sessionsSrc = read('../src/pages/chat/ChatPage.sessions.tsx');
const sidebarSrc = read('../src/host/quickchat/QuickChatWidget.sidebar.tsx');
const chatCss = read('../src/pages/chat/ChatPage.css');
const quickChatCss = read('../src/host/quickchat/QuickChatWidget.css');

/** 只看代码、不看注释。 */
const codeOf = (src: string) => src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');

function popoverSrc(): string {
  const start = sessionsSrc.indexOf('export function SessionViewPopover(');
  const end = sessionsSrc.indexOf('export function RenameSessionDialog(');
  assert.ok(start > 0 && end > start, 'SessionViewPopover must exist');
  return sessionsSrc.slice(start, end);
}

test('会话视图浮层不再重复项目筛选：项目已移到工具条左侧选择器', () => {
  const popover = popoverSrc();
  assert.doesNotMatch(popover, /projectOptions|projectChoices|ALL_PROJECTS_OPTION|copy\.project/);
  assert.doesNotMatch(sessionsSrc, /ALL_PROJECTS_OPTION/);
  assert.doesNotMatch(sessionsSrc, /projectFilterTitle|clearProjectFilter/);
  // 三段：分组 / 排序 / 筛选
  assert.match(popover, /section\(copy\.groupBy/);
  assert.match(popover, /section\(copy\.sortBy/);
  assert.match(popover, /section\(copy\.filter/);
});

test('两处都把同一来源的项目选项传给同一个左侧项目选择器；浮层不再接收项目选项', () => {
  for (const [label, src] of [
    ['ChatSidebar', sessionsSrc],
    ['QuickChatSessionSidebar', sidebarSrc],
  ] as const) {
    assert.match(src, /collectSessionProjectOptions\(topicSessions, language, sessionView\.projectFilter\)/, label);
    assert.match(
      src,
      /<SessionProjectSelect\s+preference=\{sessionView\}\s+onChange=\{onSessionViewChange\}\s+projectOptions=\{projectOptions\}\s+onOpenProjectOptions=\{refreshProjectNames\}\s*\/>/,
      label,
    );
    assert.match(src, /<SessionViewPopover\s+preference=\{sessionView\}\s+onChange=\{onSessionViewChange\}\s*\/>/, label);
    // 不为筛选去拉项目列表
    assert.doesNotMatch(codeOf(src), /\/api\/v1\/projects/, label);
  }
  // 抽屉不另写一套：项目选择器的文案与结构只在 ChatPage.sessions.tsx
  const sidebarCode = codeOf(sidebarSrc);
  for (const ownCopy of ['全部项目', 'All projects', 'chat-view-menu', 'chat-view-section', 'chat-view-filter-chip']) {
    assert.equal(sidebarCode.includes(ownCopy), false, 'drawer must not re-implement the project filter: ' + ownCopy);
  }
});

test('旧的工具条项目筛选胶囊已移除（由左侧项目选择器统一显示当前项目并可切回全部）', () => {
  const popover = popoverSrc();
  assert.doesNotMatch(popover, /chat-view-filter-chip/);
  assert.doesNotMatch(sessionsSrc, /chat-view-filter-chip/);
  assert.doesNotMatch(chatCss, /chat-view-filter-chip/);
  // 项目选择器选项以「全部」回到全部项目，与旧胶囊同一语义
  assert.match(sessionsSrc, /\{ value: '', label: copy\.all \}/);
});

test('筛完没有匹配走现有的「没有匹配的会话」态：两处的视图收窄判定都算上项目筛选，判定规则逐字一致', () => {
  const narrowed = /const viewNarrowed = (\w+) \|\| (\w+)\.filter !== 'all' \|\| \2\.projectFilter !== '';/;
  assert.match(sessionsSrc, narrowed);
  assert.match(sidebarSrc, narrowed);
  for (const src of [sessionsSrc, sidebarSrc]) {
    const start = src.indexOf('const viewNarrowed');
    const end = src.indexOf('const showViewbar');
    assert.ok(start > 0 && end > start);
    const rules = codeOf(src.slice(start, end));
    assert.match(rules, /groups\.length === 0 && viewNarrowed/);
    assert.match(rules, /&& !viewNarrowed;/);
  }
});

test('两处会话行都有项目标识：副标题行首的小胶囊，显示与否由同一个 resolveSessionProjectTag 按分组方式决定', () => {
  const rows = [
    { label: 'ChatSidebar', src: sessionsSrc, sub: 'session-sub', tag: 'chat-session-project' },
    { label: 'QuickChatSessionSidebar', src: sidebarSrc, sub: 'qc-session-sub', tag: 'qc-session-project' },
  ];
  for (const { label, src, sub, tag } of rows) {
    assert.match(src, /const projectTag = resolveSessionProjectTag\(session, sessionView\.groupBy\);/, label);
    // 副标题：有标识时挂修饰类；标识排在时间 / 条数之前，且只在 projectTag 非空时渲染
    const subLiteral = 'className={`' + sub + "${projectTag ? ' " + sub + "--project' : ''}`}";
    const subAt = src.indexOf(subLiteral);
    const tagAt = src.indexOf('{projectTag ? (', subAt);
    const tagOpenAt = src.indexOf('<span className="' + tag + '" title={projectTag}>', tagAt);
    const textAt = src.indexOf('<span className="' + sub + '-text">', tagOpenAt);
    assert.ok(subAt > 0 && tagAt > subAt && tagOpenAt > tagAt && textAt > tagOpenAt, label + ': tag at the head of the subtitle');
    assert.match(
      src.slice(tagAt, textAt),
      /\{projectTag \? \(\s*<span className="[a-z-]+" title=\{projectTag\}>\s*\{projectTag\}\s*<\/span>\s*\) : null\}/,
    );
  }
});

test('主会话置顶卡不受筛选影响：渲染条件不看视图收窄，也不挂项目标识', () => {
  assert.match(sessionsSrc, /\{!error && mainSession \? \(\(\) => \{/);
  assert.match(sidebarSrc, /\{!sessionsError && mainSession \? \(\(\) => \{/);
  const slots: ReadonlyArray<[string, string, string]> = [
    ['chat-main-session-slot', 'chat-side-viewbar', sessionsSrc],
    ['qc-main-session-slot', 'qc-sidebar-viewbar', sidebarSrc],
  ];
  for (const [slot, viewbar, src] of slots) {
    const slotAt = src.indexOf('className="' + slot + '"');
    const viewbarAt = src.indexOf('className="' + viewbar + '"');
    assert.ok(slotAt > 0 && viewbarAt > slotAt, slot);
    assert.equal(src.slice(slotAt, viewbarAt).includes('projectTag'), false, 'main card carries no project tag');
  }
});

test('样式：项目标识是副标题行首的弱化文字（与抽屉同规格），行宽不够时先于时间让位；筛选生效的胶囊走品牌浅底；只用语义 Token', () => {
  // 完整页
  assert.match(chatCss, /\.page-chat \.session-item \.session-sub--project \{[^}]*display: flex;[^}]*align-items: center;[^}]*gap: 4px;/);
  assert.match(
    chatCss,
    /\.page-chat \.chat-session-project \{[^}]*max-width: 60%;[^}]*height: 16px;[^}]*color: var\(--text-4\);[^}]*font-size: var\(--fs-sm\);[^}]*text-overflow: ellipsis;/,
  );
  assert.match(chatCss, /\.page-chat \.session-sub--project \.chat-session-project \{\s*flex-shrink: 999;\s*\}/);
  // 抽屉（同完整页）
  assert.match(quickChatCss, /\.qc-session-sub--project \{[^}]*display: flex;[^}]*align-items: center;[^}]*gap: 4px;/);
  assert.match(
    quickChatCss,
    /\.qc-session-project \{[^}]*max-width: 60%;[^}]*height: 16px;[^}]*color: var\(--text-4\);[^}]*font-size: var\(--fs-sm\);[^}]*text-overflow: ellipsis;/,
  );
  assert.match(quickChatCss, /\.qc-session-sub--project \.qc-session-project \{\s*flex-shrink: 999;\s*\}/);
  assert.doesNotMatch(chatCss, /chat-view-filter-chip/);

  // 浮层保留分组 / 排序 / 筛选三段，最大高度沿用 640px 上限；内容更多时整份浮层内滚动。
  assert.match(chatCss, /\.chat-view-menu \{[^}]*max-height: min\(640px, calc\(100vh - 32px\)\);/);

  // 新增规则不写字面色值，也不用设计包的 --wt-* / --brand-* 字面名
  const added =
    chatCss.slice(chatCss.indexOf('/* 带项目标识的副标题：'), chatCss.indexOf('.page-chat .session-actions {')) +
    quickChatCss.slice(quickChatCss.indexOf('/* 带项目标识的副标题'), quickChatCss.indexOf('/* 抽屉较窄时'));
  assert.ok(added.length > 500, 'new rules must exist');
  assert.doesNotMatch(added, /#[0-9a-fA-F]{3,8}\b|rgba?\(|--wt-|--brand-/);
});

test('项目选项实时化（t-913）：两处宿主共用一个取数 hook 与同一个合并纯函数，名单与切换器同源同口径', () => {
  const hookSrc = read('../src/pages/chat/chatProjectFilterOptions.ts');
  const groupsSrc = read('../src/pages/chat/ChatPage.sessionGroups.ts');
  const popover = popoverSrc();

  // 取数 hook：与顶栏项目切换器完全同一次调用（active + 空 keyword），成功写共享项目缓存，
  // 订阅 wh:projectchange 实时刷新；失败静默回落（保留旧快照），不在 hook 里吞掉业务语义。
  assert.match(hookSrc, /projectsApi\s*\n\s*\.list\(\{ status: 'active', keyword: '' \}\)/);
  assert.match(hookSrc, /cacheProjects\(items\);/);
  assert.match(hookSrc, /subscribeProjectChanged\(load\)/);
  assert.match(hookSrc, /\.catch\(\(\) => \{[\s\S]*?\}\);/, 'silent fallback on failure');
  assert.match(hookSrc, /export function useActiveProjectFilterNames/);
  assert.match(hookSrc, /refreshProjectNames: load/);
  // 合并逻辑是共享纯函数（chatSessionGroups.ts，node:test 可直接驱动）
  assert.match(groupsSrc, /export function mergeChatProjectFilterOptions\(/);

  // 两处宿主都走同一个 hook + 同一个合并函数（单一实现，不允许任何一处自己拉项目列表）
  for (const [label, src] of [
    ['ChatSidebar', sessionsSrc],
    ['QuickChatSessionSidebar', sidebarSrc],
  ] as const) {
    assert.match(src, /useActiveProjectFilterNames\(\)/, label);
    assert.match(
      src,
      /mergeChatProjectFilterOptions\(\s*collectSessionProjectOptions\(topicSessions, language, sessionView\.projectFilter\),\s*activeProjectNames,\s*language,\s*\)/,
      label,
    );
    assert.match(src, /onOpenProjectOptions=\{refreshProjectNames\}/, label);
    // 宿主仍不直接调项目接口（原守卫保持）；换账号清理由 useSessionViewPreference / accountScope 的既有链路负责
    assert.doesNotMatch(codeOf(src), /projectsApi|subscribeProjectChanged/, label);
  }

  // 打开项目选择器即刷新（SessionProjectSelect 的 onOpenChange）；会话视图浮层不再承担项目选项刷新
  const selectStart = sessionsSrc.indexOf('export function SessionProjectSelect(');
  const selectEnd = sessionsSrc.indexOf('export function SessionViewPopover(');
  assert.ok(selectStart > 0 && selectEnd > selectStart, 'SessionProjectSelect must exist before SessionViewPopover');
  const selectSrc = sessionsSrc.slice(selectStart, selectEnd);
  assert.match(selectSrc, /onOpenProjectOptions\?: \(\) => void;/);
  assert.match(selectSrc, /if \(open\) onOpenProjectOptions\?\.\(\);/);
  assert.doesNotMatch(popover, /onOpenProjectOptions/);
});

test('主会话卡下方工具条左侧有显式的「项目」选择器：两处共用同一个组件，选项含全部 + 项目名单', () => {
  assert.match(sessionsSrc, /export function SessionProjectSelect\(/);
  assert.match(sessionsSrc, /label: '项目', all: '全部项目'/);
  assert.match(sessionsSrc, /label: 'Project', all: 'All projects'/);
  // 选择器前不再重复显示「项目」标题，项目语义由 aria-label 承担
  assert.doesNotMatch(sessionsSrc, /chat-project-filter-label/);
  assert.doesNotMatch(chatCss, /chat-project-filter-label/);
  assert.doesNotMatch(quickChatCss, /chat-project-filter-label/);
  assert.match(sessionsSrc, /aria-label=\{copy\.label\}/);
  assert.match(sessionsSrc, /onChange=\{\(value\) => onChange\(\{ \.\.\.preference, projectFilter: value \}\)\}/);
  // 选中项样式参考模型选择器：品牌浅底 + 右侧对号
  assert.match(sessionsSrc, /classNames=\{\{ popup: \{ root: 'chat-project-dropdown' \} \}\}/);
  assert.match(sessionsSrc, /<AppCheckMark className="chat-project-option-check" \/>/);
  for (const css of [chatCss, quickChatCss]) {
    assert.match(css, /\.chat-project-dropdown \.ant-select-item-option-selected \{[^}]*background: var\(--accent-soft\) !important;[^}]*color: var\(--accent\) !important;/);
    assert.match(css, /\.chat-project-option-check \{[^}]*color: var\(--accent\);/);
  }
  for (const [label, src] of [
    ['ChatSidebar', sessionsSrc],
    ['QuickChatSessionSidebar', sidebarSrc],
  ] as const) {
    assert.match(
      src,
      /<SessionProjectSelect\s+preference=\{sessionView\}\s+onChange=\{onSessionViewChange\}\s+projectOptions=\{projectOptions\}\s+onOpenProjectOptions=\{refreshProjectNames\}\s*\/>/,
      label,
    );
  }
});

test('项目选择器的下拉箭头只在鼠标悬停时显示（离开即隐藏，不随焦点 / 展开常驻；完整页与抽屉同款）', () => {
  for (const [label, css, base] of [
    ['ChatPage', chatCss, /\.page-chat \.chat-project-filter-select \.ant-select-suffix \{[^}]*display: none;/],
    ['QuickChat', quickChatCss, /\.qc-sidebar \.chat-project-filter-select \.ant-select-suffix \{[^}]*display: none;/],
  ] as const) {
    assert.match(css, base, label);
    assert.match(css, /chat-project-filter:hover \.chat-project-filter-select \.ant-select-suffix \{[^}]*display: inline-flex;/, label);
    assert.match(css, /chat-project-filter-select \.ant-select-content \{[^}]*margin-inline-end: 0 !important;/, label);
    assert.doesNotMatch(css, /chat-project-filter:focus-within \.chat-project-filter-select \.ant-select-suffix/, label);
    assert.doesNotMatch(css, /chat-project-filter-select\.ant-select-open \.ant-select-suffix/, label);
    // 悬停 / 聚焦 / 展开：模型选择器同款浅灰底，不要蓝色边框 / 焦点框
    assert.match(css, /chat-project-filter-select:hover,[^}]*\{[^}]*background: var\(--surface-soft\) !important;[^}]*outline: none !important;/, label);
    assert.match(css, /chat-project-filter-select:has\(input:focus-visible\) \{\s*outline: none !important;/, label);
    assert.doesNotMatch(css, /chat-project-filter-select \.ant-select-selector/);
  }
});
