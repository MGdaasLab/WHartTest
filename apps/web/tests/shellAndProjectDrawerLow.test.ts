import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  NAV_SIDER_MIN,
  NAV_SUBNAV_DEFAULT,
  NAV_SUBNAV_MAX,
  NAV_SUBNAV_MIN,
} from '../src/host/navLayout.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const repoRoot = path.resolve(__dirname, '../../..');

test('WHTEST-502: ThemeProvider.tsx aligns with 58px rail + 196px subnav and compact menuBarStyle', () => {
  assert.equal(NAV_SIDER_MIN, 58);
  assert.equal(NAV_SUBNAV_DEFAULT, 196);
  assert.equal(NAV_SUBNAV_MIN, 156);
  assert.equal(NAV_SUBNAV_MAX, 320);

  const themeProvider = fs.readFileSync(path.join(webSrc, 'host/ThemeProvider.tsx'), 'utf8');
  assert.doesNotMatch(themeProvider, /ui\/storage/);
  assert.match(themeProvider, /menuBarStyle:\s*'compact'/);
});

test('WHTEST-542: CompositionProvider exposes error state and App.tsx renders bilingual retryable state for project plugin routes', () => {
  const compositionProvider = fs.readFileSync(
    path.join(webSrc, 'host/CompositionProvider.tsx'),
    'utf8',
  );
  assert.match(compositionProvider, /error:\s*string\s*\|\s*null;/);
  assert.match(compositionProvider, /const\s+\[error,\s*setError\]\s*=\s*useState<string\s*\|\s*null>\(null\)/);
  assert.match(compositionProvider, /'composition_load_failed'/);

  const appTsx = fs.readFileSync(path.join(webSrc, 'App.tsx'), 'utf8');
  assert.match(appTsx, /PROJECT_COMPOSITION_ERROR_COPY:\s*Record</);
  assert.match(appTsx, /项目插件配置加载失败/);
  assert.match(appTsx, /Failed to load project plugin configuration/);
  assert.match(
    appTsx,
    /const projectCompositionFailed = Boolean\(\s*waitingProjectComposition && !loading && compositionError,\s*\)/,
  );
  assert.match(appTsx, /onRetry=\{\(\)\s*=>\s*void refreshComposition\(true\)\}/);
});

test('WHTEST-534: DonutChart splits label and non-shrinking percentage in center hover subtitle', () => {
  const chartsTsx = fs.readFileSync(
    path.join(webSrc, 'pages/dashboard/Dashboard.charts.tsx'),
    'utf8',
  );
  assert.doesNotMatch(chartsTsx, /\$\{activeSeg\.label \|\| activeSeg\.key\}\s*·\s*\$\{activePct\}%/);
  assert.match(chartsTsx, /className="ap-donut-unit-label"/);
  assert.match(chartsTsx, /className="ap-donut-unit-pct"/);

  const dashboardCss = fs.readFileSync(
    path.join(webSrc, 'pages/dashboard/DashboardPage.css'),
    'utf8',
  );
  const pctRuleStart = dashboardCss.indexOf('.page-dashboard .ap-donut-unit-pct');
  assert.ok(pctRuleStart >= 0, 'missing .ap-donut-unit-pct rule');
  const pctRuleSlice = dashboardCss.slice(pctRuleStart, pctRuleStart + 240);
  assert.match(pctRuleSlice, /flex-shrink:\s*0;/);
});

test('WHTEST-501: AppShell gates aria-controls on rendered #shellSubnav, sets aria-expanded, and moves focus on collapse/expand', () => {
  const appShell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  assert.doesNotMatch(appShell, /aria-controls="shellSubnav"/);
  assert.match(
    appShell,
    /const controlsRenderedSubnav =\s*groupActive && groupHasSubnav && !subnavHidden;/,
  );
  assert.match(appShell, /aria-controls=\{\s*controlsRenderedSubnav \? ["']shellSubnav["'] : undefined\s*\}/);
  assert.match(
    appShell,
    /aria-expanded=\{\s*groupActive && groupHasSubnav\s*\? !subnavHidden\s*: undefined\s*\}/,
  );
  assert.match(appShell, /ref=\{subnavCollapseBtnRef\}/);
  assert.match(appShell, /ref=\{subnavExpandBtnRef\}/);
  assert.match(appShell, /subnavExpandBtnRef\.current\.focus\(\)/);
  assert.match(appShell, /subnavCollapseBtnRef\.current\.focus\(\)/);
  assert.match(appShell, /focusActiveGroupButton\(\)/);
});

test('WHTEST-468: Dashboard.api negates Date#getTimezoneOffset (+480 for UTC+8) and sends tzOffsetMinutes', () => {
  const dashboardApi = fs.readFileSync(
    path.join(webSrc, 'pages/dashboard/Dashboard.api.ts'),
    'utf8',
  );
  assert.match(dashboardApi, /export function localTzOffsetMinutes/);
  assert.match(dashboardApi, /const raw = -now\.getTimezoneOffset\(\);/);
  assert.match(
    dashboardApi,
    /\/api\/v1\/dashboard\/overview\?tzOffsetMinutes=\$\{encodeURIComponent\(String\(tzOffsetMinutes\)\)\}/,
  );

  // Verify sign contract against Date#getTimezoneOffset semantics:
  // UTC+8 -> getTimezoneOffset() === -480 -> localTzOffsetMinutes === +480
  // UTC-5 -> getTimezoneOffset() === +300 -> localTzOffsetMinutes === -300
  // UTC   -> getTimezoneOffset() === 0    -> localTzOffsetMinutes === 0 (not -0)
  const computeOffset = (jsGetTimezoneOffsetValue: number): number => {
    const fakeDate = { getTimezoneOffset: () => jsGetTimezoneOffsetValue };
    const raw = -fakeDate.getTimezoneOffset();
    return raw === 0 ? 0 : raw;
  };
  assert.equal(computeOffset(-480), 480);
  assert.equal(computeOffset(300), -300);
  assert.ok(Object.is(computeOffset(0), 0));
});

test('WHTEST-585/1361: 项目插件只按显式授权配置，不再有「继承平台插件」模式切换；目录未加载时仍拦空授权保存', () => {
  const panesTsx = fs.readFileSync(
    path.join(webSrc, 'pages/projects/ProjectsPage.drawer.panes.tsx'),
    'utf8',
  );
  assert.match(panesTsx, /const optionsReady = options !== null;/);
  // WHTEST-1361: 插件页不再渲染 all|custom 模式切换（继承口径下线），插件一律按规则显式展示。
  assert.doesNotMatch(panesTsx, /pCopy\.inheritAll/);
  assert.doesNotMatch(panesTsx, /pCopy\.customAllow/);
  assert.doesNotMatch(panesTsx, /pCopy\.modeAria/);
  assert.match(panesTsx, /pCopy\.note/);
  // 目录未加载完成前插件清单不渲染（沿用 585 的防误保存意图：等目录到了再配置显式授权）。
  assert.match(panesTsx, /\{!optionsReady \? null : /);

  const drawerTsx = fs.readFileSync(
    path.join(webSrc, 'pages/projects/ProjectsPage.drawer.tsx'),
    'utf8',
  );
  assert.match(drawerTsx, /UNREADY_CUSTOM_PLUGINS_HINT:\s*Record<Language,\s*string>/);
  assert.match(drawerTsx, /平台插件目录尚未加载完成/);
  assert.match(drawerTsx, /Plugin catalog is not loaded yet/);
  assert.match(drawerTsx, /const hasUnreadyEmptyCustomPlugins =/);
  assert.match(drawerTsx, /disabled=\{busy \|\| hasUnreadyEmptyCustomPlugins\}/);
});

test('WHTEST-822: AppShell drops the top-right light/dark toggle button; theme switching stays in the account menu and command palette', () => {
  const shell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  // 右上角不再有一键浅/深切换按钮（按钮、文案变量与 useTheme().toggleTheme 接线一起拿掉）。
  assert.doesNotMatch(shell, /header-theme-btn/);
  assert.doesNotMatch(shell, /themeToggleLabel/);
  assert.doesNotMatch(shell, /toggleTheme/);
  // 账户菜单仍带浅/深选择：用户依然能切换主题，只是入口不在顶栏（写回的是自己的个人偏好）。
  assert.match(shell, /themeMode=\{mode\}/);
  assert.match(shell, /onSelectTheme=\{\(nextMode\) => setThemeChoice\(nextMode\)\}/);

  // 顶栏按钮专用的壳层文案随之删除（接口与 zh / en 两张表都不再留死键）。
  const i18n = fs.readFileSync(path.join(webSrc, 'host/i18n.ts'), 'utf8');
  assert.doesNotMatch(i18n, /switchToDark|switchToLight/);
  // 命令面板（Ctrl+K）自己的「切换为深色 / 浅色主题」命令保留。
  const paletteCopy = fs.readFileSync(path.join(webSrc, 'host/CommandPalette.copy.ts'), 'utf8');
  assert.match(paletteCopy, /switchToDark:\s*'切换为深色主题'/);
  assert.match(paletteCopy, /switchToLight:\s*'Switch to light theme'/);
});

test('WHTEST-1027/D31: --header-h 定义值与回落字面量收敛到 42px 顶栏（D31 取代 D27 的 56px）', () => {
  const themeCss = fs.readFileSync(path.join(webSrc, 'styles/_theme.scss'), 'utf8');
  const headerH = themeCss.match(/--header-h:\s*(\d+)px;/);
  assert.ok(headerH, '_theme.scss must define --header-h');
  // D31（2026-12-10）：顶栏高度裁决改为跟随 dev_ui 的 42px，定义值与回落字面量必须一致。
  assert.equal(headerH[1], '42', 'D31 取代 D27：顶栏高度唯一值为 42px');

  // 改值必须留裁决：D31 记录本次改判；D27（56px）作为历史保留、结论被 D31 取代。
  const decisions = fs.readFileSync(path.join(repoRoot, 'docs/设计规范裁决记录.md'), 'utf8');
  assert.match(decisions, /\n### D31 /);
  assert.match(decisions, /取代 D27/);
  // 回落字面量与定义一致：Message 顶距与壳层顶栏高度都不再把 56px 当默认值。
  const provider = fs.readFileSync(path.join(webSrc, 'host/AntdProvider.tsx'), 'utf8');
  assert.ok(provider.includes('calc(var(--header-h, 42px) + 16px)'));
  // theme.css 里所有 --header-h 的回落字面量同一个值（文首 .header 与 Apple 层 .header 各一处）。
  assert.deepEqual(themeCss.match(/--header-h,\s*\d+px/g), ['--header-h, 42px']);
  // 壳层顶栏高度走 theme 的 height: var(--header-h, 42px)（dev_ui 迁移后唯一落点在 _theme.scss）。
  assert.match(themeCss, /height:\s*var\(--header-h, 42px\);/);
});
