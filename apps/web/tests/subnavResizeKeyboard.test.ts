import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

test('subnav resizer: pointer drag, double-click reset and keyboard fine-tune are wired', () => {
  const appShell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');

  assert.match(appShell, /<div\s+className="nav-resizer nav-resizer--subnav"/);
  assert.match(appShell, /role="separator"/);
  assert.match(appShell, /aria-orientation="vertical"/);
  assert.match(appShell, /onPointerDown=\{beginSubnavDrag\}/);
  assert.match(appShell, /onDoubleClick=\{resetSubnavWidth\}/);
  assert.match(appShell, /onKeyDown=\{onSubnavResizerKeyDown\}/);

  // 键盘微调：←/→ 方向、Shift 大步进、与指针拖拽共用 156–320 clamp
  assert.match(appShell, /const onSubnavResizerKeyDown = \(event: React\.KeyboardEvent<HTMLElement>\)/);
  assert.match(appShell, /event\.key !== "ArrowLeft" && event\.key !== "ArrowRight"/);
  assert.match(appShell, /event\.shiftKey \? 32 : 8/);
  assert.match(
    appShell,
    /clampWidth\(\s*widths\.subnav \+ \(event\.key === "ArrowLeft" \? -step : step\),\s*NAV_SUBNAV_MIN,\s*NAV_SUBNAV_MAX,\s*\)/,
  );

  // 连按期间开过渡、停手撤过渡并落盘；卸载时不泄漏定时器与过渡类
  assert.match(appShell, /document\.body\.classList\.add\("nav-key-resizing"\)/);
  assert.match(appShell, /document\.body\.classList\.remove\("nav-key-resizing"\)/);
  assert.match(appShell, /window\.clearTimeout\(subnavKeyResizeTimer\.current\)/);
});

test('subnav resizer renders as a full-height separator, not an antd button', () => {
  const themeScss = fs.readFileSync(path.join(webSrc, 'styles/_theme.scss'), 'utf8');
  assert.match(themeScss, /\.nav-resizer \{[\s\S]*?position: absolute;[\s\S]*?top: 0;[\s\S]*?bottom: 0;/);
  assert.match(themeScss, /\.nav-resizer \{[\s\S]*?&::before \{\s*content: "";\s*position: absolute;\s*top: 0;\s*bottom: 0;/);

  const appShell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  const resizer = appShell.match(/<div\s+className="nav-resizer nav-resizer--subnav"[\s\S]*?\/>/);
  assert.ok(resizer);
  assert.doesNotMatch(resizer[0], /<Button/);
  assert.match(resizer[0], /role="separator"/);
});

test('subnav resizer: keyboard fine-tune transitions workspace grid and respects reduced motion', () => {
  const appScss = fs.readFileSync(path.join(webSrc, 'styles/app.scss'), 'utf8');
  assert.match(
    appScss,
    /body\.nav-key-resizing \.app-shell \.workspace-surface \{\s*transition: grid-template-columns 0\.14s ease;\s*\}/,
  );
  assert.match(
    appScss,
    /@media \(prefers-reduced-motion: reduce\) \{\s*body\.nav-key-resizing \.app-shell \.workspace-surface \{\s*transition: none;\s*\}\s*\}/,
  );
});


// WHTEST-1431：键盘微调的 200ms 落盘定时器不得覆写随后的指针拖拽——beginSubnavDrag 入口
// 必须先撤销未落盘的定时器并摘掉列宽过渡类，再接管 pointermove。
test('subnav resizer: pointer drag cancels the pending keyboard settle timer (WHTEST-1431)', () => {
  const appShell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  const start = appShell.indexOf('const beginSubnavDrag =');
  const end = appShell.indexOf('window.addEventListener("pointermove", onMove);', start);
  assert.ok(start > 0 && end > start, 'beginSubnavDrag body must be present');
  const dragBody = appShell.slice(start, end);
  assert.match(dragBody, /window\.clearTimeout\(subnavKeyResizeTimer\.current\)/);
  assert.match(dragBody, /document\.body\.classList\.remove\("nav-key-resizing"\)/);
});
test('subnav resizer: bilingual resize copy mentions keyboard and reset affordances', () => {
  const i18n = fs.readFileSync(path.join(webSrc, 'host/i18n.ts'), 'utf8');
  assert.match(i18n, /resizeSubnav: '拖动调整子菜单宽度，←\/→ 微调，双击复位'/);
  assert.match(i18n, /resizeSubnav: 'Drag to resize submenu, ←\/→ to fine-tune, double-click to reset'/);
});
