import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function read(relPath: string): string {
  return fs.readFileSync(path.join(webSrc, relPath), 'utf8');
}

// W6 批量修复回归守卫：样式分层与键盘可达性（t-1191）。

test('notification center keeps a visible keyboard ring on filter pills and in forced-colors mode', () => {
  const css = read('host/NotificationCenter.css');
  const pillFocus = css.match(/\.ncn-filter-pill:focus-visible\s*\{[^}]*\}/);
  assert.ok(pillFocus, '筛选胶囊必须有 :focus-visible 规则块');
  assert.match(pillFocus[0], /box-shadow:\s*inset 0 0 0 2px var\(--ring\);/, 'Tab 聚焦筛选胶囊必须有可见焦点环');
  assert.doesNotMatch(pillFocus[0], /\/\*\s*box-shadow/, '焦点环声明不得被注释下线');

  const forcedStart = css.indexOf('@media (forced-colors: active)');
  const forced = forcedStart === -1 ? null : css.slice(forcedStart);
  assert.ok(forced, 'forced-colors 块必须存在');
  for (const selector of ['.ncn-trigger', '.ncn-filter-pill', '.ncn-read-all', '.ncn-item', '.ncn-foot-btn']) {
    assert.match(
      forced,
      new RegExp(`${selector.replace(/-/g, '\\-')}:focus-visible`),
      `高对比模式必须保留 ${selector} 的焦点描边`,
    );
  }
  assert.match(forced, /outline:\s*2px solid CanvasText;/);
});

test('topbar project and version switcher dropdown options stay real buttons for keyboard users', () => {
  for (const file of ['host/ProjectSwitcher.tsx', 'host/VersionSwitcher.tsx']) {
    const source = read(file);
    const optionsBlock = source.match(/className="project-options"[\s\S]*?<div className="dropdown-note">/);
    assert.ok(optionsBlock, `${file} 必须保留下拉选项区`);
    assert.doesNotMatch(
      optionsBlock[0],
      /<(?!Button)(?:div|span)\b[^>]*className=`project-option/,
      `${file} 的下拉选项不得退化为 div（键盘用户无法聚焦与选择）`,
    );
    assert.match(optionsBlock[0], /<Button\s+key=/, `${file} 选项行必须是 antd Button`);
  }
  const project = read('host/ProjectSwitcher.tsx');
  const optionRow = project.match(/<Button\n\s+key=\{item\.id\}\n\s+htmlType="button"\n\s+className=\{`project-option/);
  assert.ok(optionRow, '项目切换器选项必须是带 htmlType=button 的 Button');
});

test('app dialog keeps the drag handle button and arrow-key handling on a focusable element', () => {
  const source = read('host/AppDialog.tsx');
  const titleBar = source.match(/className="app-dialog-title-bar"[\s\S]*?>/);
  assert.ok(titleBar, '标题栏节点必须存在');
  assert.doesNotMatch(titleBar[0], /onKeyDown=/, '标题栏 div 不可聚焦，onKeyDown 挂在它上面收不到键盘事件');

  const handle = source.match(/<Button\n\s+className="modal-drag-btn"[\s\S]*?<\/Button>/);
  assert.ok(handle, '拖动把手按钮必须存在（注释下线会让键盘用户无法移动弹窗）');
  assert.match(handle[0], /aria-label=\{t\.dragDialogAria\}/);
  assert.match(handle[0], /onKeyDown=\{onHandleKeyDown\}/, '方向键处理必须挂在把手按钮上');
});

test('empty data renders its decorative dot live and the pinned css stays alive', () => {
  const source = read('components/empty/EmptyData.tsx');
  assert.match(source, /^\s*<span className="empty-data__dot" \/>$/m, '装饰圆点必须是活标记，不得注释下线');
  const css = read('components/empty/EmptyData.css');
  assert.match(css, /\.empty-data__dot\s*\{[^}]*background:\s*var\(--accent-soft\);/);
});

test('notifications pane drops the stale header overflow override that broke scroll.y alignment', () => {
  const css = read('pages/notifications/NotificationsPane.css');
  assert.doesNotMatch(
    css,
    /\.ant-table \s*\.ant-table-header\s*\{[^}]*overflow:\s*visible/,
    'antd 固定表头依赖 overflow:hidden 裁补偿列，强制 visible 会造成表头错位',
  );
  // 空态选择器与真实 DOM 对齐：.empty 只会是 .ntf-panel 直接子级（ChannelsTab 加载失败态）。
  assert.match(css, /\.ntf-panel > \.empty\s*\{/);
  assert.doesNotMatch(css, /\.ntf-panel > \.table-wrap > \.empty/);
});

test('approval pane responsive breakpoints keep no dead grid rules', () => {
  const css = read('pages/settings/panes/approvals/ToolApprovalPane.css');
  assert.doesNotMatch(css, /ta-overview-stats|ta-policy-grid/, '无消费者的断点规则必须删除');
});

test('theme table layering: canvas table body, selected-row contract stays live', () => {
  const themeCss = read('styles/_theme.scss');
  const darkRoot = themeCss.match(/:root\[data-theme="dark"\]\s*\{[\s\S]*?\n\}\n/);
  assert.ok(darkRoot);
  const darkTable = darkRoot[0].match(/\.ant-table-wrapper \.ant-table\s*\{[^}]*\}/);
  assert.ok(darkTable, '深色主题必须保留表体底色覆盖');
  assert.match(darkTable[0], /background-color:\s*var\(--bg\)\s*!important;/, '深色表体必须是画布色，不能与表头同色');

  const antCss = read('styles/_ant.scss');
  const container = antCss.match(/\.ant-table-wrapper \.ant-table\s*\{[^}]*\}/);
  assert.ok(container);
  assert.match(container[0], /background-color:\s*var\(--bg\)\s*!important;/);

  assert.match(themeCss, /^\.table tbody tr\.is-selected \{/m, '选中行品牌浅底是 data-table 契约，必须保持活规则');
});
