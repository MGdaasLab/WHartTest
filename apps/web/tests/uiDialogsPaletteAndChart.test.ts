import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

test('WHTEST-499: CommandPalette aligns keyboard activeEntry with grouped visual order', () => {
  const sample = [
    { id: 'dashboard', section: '工作台', label: '概览' },
    { id: 'models', section: '系统设置', label: '模型配置' },
    { id: 'nodes', section: '工作台', label: '执行节点' },
    { id: 'roles', section: '系统设置', label: '角色权限' },
  ];
  const map = new Map<string, typeof sample>();
  for (const entry of sample) {
    const bucket = map.get(entry.section);
    if (bucket) bucket.push(entry);
    else map.set(entry.section, [entry]);
  }
  const grouped = Array.from(map.entries());
  const visible = grouped.flatMap(([, sectionEntries]) => sectionEntries);

  // Visually rendered index 1 is 'nodes' (under '工作台'), NOT 'models' from ungrouped filtered[1].
  assert.deepEqual(
    visible.map((e) => e.id),
    ['dashboard', 'nodes', 'models', 'roles'],
  );

  const paletteSource = fs.readFileSync(path.join(webSrc, 'host/CommandPalette.tsx'), 'utf8');
  assert.match(paletteSource, /visibleEntries\s*=\s*useMemo/);
  assert.match(paletteSource, /const activeEntry = clampedIndex >= 0 \? visibleEntries\[clampedIndex\] : null/);
});

test('WHTEST-532 & WHTEST-533: Dashboard trend tooltip is non-hit-target and fills measured container size', () => {
  const css = fs.readFileSync(path.join(webSrc, 'pages/dashboard/DashboardPage.css'), 'utf8');
  const tooltipBlock = css.slice(css.indexOf('.page-dashboard .ap-chart-tooltip'));
  assert.match(tooltipBlock, /pointer-events:\s*none;/);

  const chartsTsx = fs.readFileSync(path.join(webSrc, 'pages/dashboard/Dashboard.charts.tsx'), 'utf8');
  assert.match(chartsTsx, /new ResizeObserver/);
  assert.match(chartsTsx, /const nextHeight = Math\.max\(186, Math\.round\(el\.clientHeight\)\);/);
  assert.match(chartsTsx, /const height = Math\.max\(186, wrapSize\.height\);/);
  assert.match(css, /\.page-dashboard \.ap-chart-wrap[\s\S]*?flex:\s*1 1 auto;/);
  assert.match(css, /\.page-dashboard \.ap-chart-wrap[\s\S]*?min-block-size:\s*186px;/);
  assert.match(css, /\.page-dashboard \.ap-chart-svg[\s\S]*?block-size:\s*100%;/);
  assert.match(chartsTsx, /insetInlineStart:\s*`\$\{Math\.round/);
  assert.match(chartsTsx, /insetInlineEnd:\s*`\$\{Math\.round/);
});

test('LLM trend canvas keeps its raised 260px height', () => {
  const chartsTsx = fs.readFileSync(path.join(webSrc, 'pages/security/LlmLogs.charts.tsx'), 'utf8');
  const css = fs.readFileSync(path.join(webSrc, 'pages/security/LlmLogsPane.css'), 'utf8');
  assert.match(chartsTsx, /const height = 260;/);
  assert.match(css, /\.llml-trend-stage\s*\{[\s\S]*?min-block-size:\s*260px;/);
});

test('WHTEST-767: long-range trend column hit zones tile without overlap so hover hits the day under the pointer', () => {
  const chartsTsx = fs.readFileSync(path.join(webSrc, 'pages/dashboard/Dashboard.charts.tsx'), 'utf8');

  // 从源码抽出真实的 colHitW 表达式求值，避免测试与实现各写一份常量而漂移。
  const hitExpr = /const colHitW = ([^\n]+);/.exec(chartsTsx);
  assert.ok(hitExpr, 'Dashboard.charts.tsx 里找不到 colHitW 定义');
  const colHitW = new Function('coords', 'stepX', 'plotW', `return ${hitExpr[1]};`) as (
    coords: { length: number },
    stepX: number,
    plotW: number,
  ) => number;

  // 热区 rect 以 pt.x 为中心、宽 colHitW、按 idx 升序绘制（与源码渲染一致）。
  assert.match(chartsTsx, /x=\{pt\.x - colHitW \/ 2\}/);
  assert.match(chartsTsx, /width=\{colHitW\}/);

  const padX = 28;
  // SVG 命中取最后一个覆盖指针的 rect：模拟后绘者覆盖前者的绘制顺序。
  const hitIdxAt = (n: number, width: number, pointerX: number): number | null => {
    const plotW = width - padX * 2;
    const stepX = n > 1 ? plotW / (n - 1) : 0;
    const hitW = colHitW({ length: n }, stepX, plotW);
    let hit: number | null = null;
    for (let idx = 0; idx < n; idx += 1) {
      const x = n > 1 ? padX + idx * stepX : padX + plotW / 2;
      if (pointerX >= x - hitW / 2 && pointerX <= x + hitW / 2) hit = idx;
    }
    return hit;
  };

  // 先证明模拟能复现旧缺陷：6px 最小宽在 366 天 / 宽 560 时命中第 i+2 天。
  const legacyStepX = (560 - padX * 2) / 365;
  const legacyHitW = Math.max(6, legacyStepX);
  let legacyHit = 0;
  for (let idx = 0; idx < 366; idx += 1) {
    const x = padX + idx * legacyStepX;
    if (padX + 100 * legacyStepX >= x - legacyHitW / 2 && padX + 100 * legacyStepX <= x + legacyHitW / 2) {
      legacyHit = idx;
    }
  }
  assert.equal(legacyHit, 102, '旧 6px 最小宽应复现 i+2 错位，证明命中模拟有效');

  // 90/180/366 天长区间（含最窄 360px 画布）：悬停第 i 天必须命中第 i 天。
  for (const width of [560, 360]) {
    for (const n of [366, 180, 90]) {
      const plotW = width - padX * 2;
      const stepX = plotW / (n - 1);
      assert.ok(colHitW({ length: n }, stepX, plotW) <= stepX, `n=${n} width=${width} 热区不得宽于步进而重叠`);
      for (let i = 0; i < n; i += 1) {
        assert.equal(hitIdxAt(n, width, padX + i * stepX), i, `width=${width} n=${n} 悬停第 ${i} 天应命中第 ${i} 天`);
      }
    }
  }

  // 短区间与单日行为不变：7 天热区仍为 stepX，单日仍取宽热区。
  const plotW560 = 560 - padX * 2;
  assert.equal(colHitW({ length: 7 }, plotW560 / 6, plotW560), plotW560 / 6);
  assert.equal(colHitW({ length: 1 }, 0, plotW560), Math.max(80, plotW560 * 0.45));
});

test('WHTEST-564 & WHTEST-565: User dialogs forward busy state and AppDialog avoids header button focus theft', () => {
  const userDialogs = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/users/UserDialogs.tsx'), 'utf8');
  const inviteDialog = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/users/InviteUserDialog.tsx'), 'utf8');
  const editDialog = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/users/EditUserDialog.tsx'), 'utf8');
  const appDialog = fs.readFileSync(path.join(webSrc, 'host/AppDialog.tsx'), 'utf8');

  assert.match(userDialogs, /<AppDialog[^>]*busy=\{busy\}/);
  assert.match(inviteDialog, /busy=\{submitting\}/);
  assert.match(editDialog, /busy=\{saving(?:\s*\|\|\s*avatarBusy !== null)?\}/);
  // Ant Design Modal 契约：提交中统一拦截 Esc、遮罩、右上角和 onCancel 路径。
  assert.match(appDialog, /if \(busyRef\.current\) return;/);
  assert.match(appDialog, /mask=\{\{ closable: !busy && closeOnBackdrop \}\}/);
  assert.match(appDialog, /keyboard=\{!busy\}/);
  assert.match(appDialog, /onCancel=\{requestClose\}/);
  assert.match(appDialog, /\.ant-modal-body input:not\(\[disabled\]\)/);

  for (const rel of [
    'pages/settings/panes/orgs/OrgForm.tsx',
    'pages/settings/panes/roles/RoleFormDialog.tsx',
    'pages/chat/ChatPage.sessions.tsx',
    'pages/settings/panes/mcp/McpServers.states.tsx',
  ]) {
    const content = fs.readFileSync(path.join(webSrc, rel), 'utf8');
    assert.doesNotMatch(content, /\bautoFocus\b/);
    assert.match(content, /data-autofocus/);
  }
});

test('WHTEST-740: Edit member dialog no longer offers the redundant account unlock button', () => {
  const editDialog = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/users/EditUserDialog.tsx'), 'utf8');
  const usersApi = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/users/usersApi.ts'), 'utf8');

  // 产品没有手动锁定入口，「解除锁定」按钮多余；登录失败自动锁定会到时自解，重置密码也会清除锁定。
  assert.doesNotMatch(editDialog, /unlockBtn|unlockedNotice|handleUnlock|unlockUser|解除锁定/);
  assert.doesNotMatch(usersApi, /unlockUser|auth\/unlock/);
  // 重置密码能力保留。
  assert.match(editDialog, /resetPasswordBtn: '重置密码'/);
  assert.match(editDialog, /resetPasswordBtn: 'Reset Password'/);
});
