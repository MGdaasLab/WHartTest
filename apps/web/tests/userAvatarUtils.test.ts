import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  AVATAR_TONES,
  formatAvatarMonogram,
  resolveAvatarSeed,
  resolveAvatarTone,
} from '../src/host/userAvatarUtils.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

test('formatAvatarMonogram takes the last two CJK chars and ASCII initials (WHTEST-738)', () => {
  assert.deepEqual(formatAvatarMonogram('Admin'), { text: 'A', isWide: false });
  assert.deepEqual(formatAvatarMonogram('zhangsan'), { text: 'Z', isWide: false });

  assert.deepEqual(formatAvatarMonogram('Alice Chen'), { text: 'AC', isWide: true });
  assert.deepEqual(formatAvatarMonogram('john.doe'), { text: 'JD', isWide: true });
  assert.deepEqual(formatAvatarMonogram('qa_lead'), { text: 'QL', isWide: true });
  assert.deepEqual(formatAvatarMonogram('alice-van-chen'), { text: 'AC', isWide: true });

  // 中文名取后两位；单字名取一位。
  assert.deepEqual(formatAvatarMonogram('段香纯'), { text: '香纯', isWide: true });
  assert.deepEqual(formatAvatarMonogram('系统管理员'), { text: '理员', isWide: true });
  assert.deepEqual(formatAvatarMonogram('张三'), { text: '张三', isWide: true });
  assert.deepEqual(formatAvatarMonogram('张'), { text: '张', isWide: false });
  assert.deepEqual(formatAvatarMonogram('たなか'), { text: 'なか', isWide: true });
  assert.deepEqual(formatAvatarMonogram('김철수'), { text: '철수', isWide: true });

  // 混合名取名字里最后两个 CJK 字符（不足两个取全部）。
  assert.deepEqual(formatAvatarMonogram('Alice 张'), { text: '张', isWide: false });
  assert.deepEqual(formatAvatarMonogram('QA_测试'), { text: '测试', isWide: true });
  assert.deepEqual(formatAvatarMonogram('张 Alice'), { text: '张', isWide: false });
  assert.deepEqual(formatAvatarMonogram('élodie'), { text: 'É', isWide: false });

  assert.deepEqual(formatAvatarMonogram('   ', 'john.doe@example.com'), {
    text: 'JD',
    isWide: true,
  });
  assert.deepEqual(formatAvatarMonogram('', 'admin@example.com'), {
    text: 'A',
    isWide: false,
  });
  assert.deepEqual(formatAvatarMonogram('', ''), { text: 'U', isWide: false });
  assert.deepEqual(formatAvatarMonogram('   ', '   '), { text: 'U', isWide: false });
});

test('resolveAvatarTone deterministically maps normalized seeds to palette tones', () => {
  assert.equal(resolveAvatarTone(''), 'blue');
  assert.equal(resolveAvatarTone('   '), 'blue');

  const first = resolveAvatarTone('  Alice@Example.com ');
  const second = resolveAvatarTone('alice@example.com');
  assert.equal(first, second);
  assert.ok(AVATAR_TONES.includes(first));

  const seen = new Set(
    Array.from({ length: 48 }, (_, index) => resolveAvatarTone(`user-${index}@wharttest.local`)),
  );
  assert.ok(seen.size >= 4);
  for (const tone of seen) {
    assert.ok(AVATAR_TONES.includes(tone));
  }
});

test('resolveAvatarSeed prioritizes explicit seed, then userId, email, displayName, and fallback', () => {
  assert.equal(
    resolveAvatarSeed({ avatarSeed: 'seed-1', userId: 'u-1', email: 'a@b.com', displayName: 'Alice' }),
    'seed-1',
  );
  assert.equal(
    resolveAvatarSeed({ avatarSeed: '   ', userId: 'u-1', email: 'a@b.com', displayName: 'Alice' }),
    'u-1',
  );
  assert.equal(resolveAvatarSeed({ email: 'a@b.com', displayName: 'Alice' }), 'a@b.com');
  assert.equal(resolveAvatarSeed({ displayName: '段先生' }), '段先生');
  assert.equal(resolveAvatarSeed({}), 'user');
});

test('UserMenu and UserAvatar styles and markup preserve tokenized colors, security, and popover contracts', () => {
  for (const relPath of ['host/UserMenu.css', 'host/UserAvatar.css']) {
    const cssRaw = fs.readFileSync(path.join(webSrc, relPath), 'utf8');
    const cssNoComments = cssRaw.replace(/\/\*[\s\S]*?\*\//g, '');

    assert.doesNotMatch(cssNoComments, /#[0-9a-fA-F]{3,8}\b/, `${relPath} must not hardcode hex colors`);
    assert.doesNotMatch(cssNoComments, /\brgba?\s*\(/i, `${relPath} must not hardcode rgb/rgba`);
    assert.doesNotMatch(cssNoComments, /\bin\s+oklch\b/i, `${relPath} must use oklab instead of oklch`);
    assert.match(cssNoComments, /color-mix\(\s*in\s+oklab,/);
    assert.match(cssNoComments, /@media\s*\(forced-colors:\s*active\)/);
    assert.match(cssNoComments, /@media\s*\(prefers-reduced-motion:\s*reduce\)/);
  }

  const menuCss = fs.readFileSync(path.join(webSrc, 'host/UserMenu.css'), 'utf8');
  assert.doesNotMatch(menuCss, /\.um-name\b/);
  assert.doesNotMatch(menuCss, /\.um-chevron\b/);
  assert.match(menuCss, /\.um-online-dot\b/);
  assert.match(menuCss, /\.um-role-badge\b/);
  assert.match(menuCss, /\.um-prefs\b/);
  assert.match(menuCss, /\.um-toggle\.ant-segmented\s*\{/);
  assert.match(menuCss, /\.um-item-hint\b/);

  const menuTsx = fs.readFileSync(path.join(webSrc, 'host/UserMenu.tsx'), 'utf8');
  assert.match(menuTsx, /popover:\s*'auto'/);
  assert.match(menuTsx, /commandfor:\s*menuId/);
  assert.match(menuTsx, /focusgroup:\s*'menu nomemory'/);
  assert.match(menuTsx, /<UserAvatar\b/);
  assert.doesNotMatch(menuTsx, /um-name|um-chevron|ChevronIcon/);
  assert.match(menuTsx, /um-profile-name/);
  assert.match(menuTsx, /um-online-dot/);
  assert.match(menuTsx, /um-role-badge/);
  assert.match(menuTsx, /um-prefs/);
  assert.match(menuTsx, /<Segmented<ThemeMode>[\s\S]*?value=\{themeMode\}[\s\S]*?options=\{\[/);
  assert.match(menuTsx, /<Segmented<Language>[\s\S]*?value=\{language\}[\s\S]*?options=\{\[/);
  assert.match(menuTsx, /button, a\[href\]/);
  assert.match(menuTsx, /aria-label=/);
  assert.match(menuTsx, /title=/);
  // 快捷偏好行（主题/语言）必须位于 focusgroup="menu nomemory" 容器之前，避免混入菜单方向键循环。
  assert.ok(
    menuTsx.indexOf('className="um-prefs"') < menuTsx.indexOf('className="um-menu"'),
    'inline theme/language toggles must sit outside the focusgroup menu container',
  );

  const shellTsx = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  // 主题 / 语言是当前账号的个人偏好：切换即写回自己的偏好，没有按全局配置写权限的闸门。
  assert.match(shellTsx, /onSelectTheme=\{\(nextMode\) => setThemeChoice\(nextMode\)\}/);
  assert.match(shellTsx, /onSelectLanguage=\{\(nextLang\) => setLanguage\(nextLang\)\}/);
  // 账户菜单只留「账号设置」一个入口；「关于」弹窗仍在壳层（个人资料弹窗已收编下线）。
  assert.match(shellTsx, /onOpenAccountSettings=/);
  assert.match(shellTsx, /onOpenAbout=/);
  assert.doesNotMatch(shellTsx, /onOpenProfile|profileOpen/);

  // 账户菜单的账户类条目只剩「账号设置」（API 密钥 / MCP 服务器 / 工具默认权限都收进账号设置弹窗）。
  assert.match(menuTsx, /copy\.accountSettings/);
  assert.doesNotMatch(menuTsx, /copy\.mcpServer/);
  const externalMcpTsx = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/mcp/McpServersPane.tsx'),
    'utf8',
  );
  assert.doesNotMatch(externalMcpTsx, /PlatformMcpPanel|mcp-mode-switch|平台 MCP Server/);
  const mcpServerTsx = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/mcp/McpServerPane.tsx'),
    'utf8',
  );
  assert.match(mcpServerTsx, /data-page="settings-mcp-server"/);
  assert.match(mcpServerTsx, /MCP 服务器/);
  assert.match(mcpServerTsx, /<PlatformMcpPanel\b/);
  const platformPanelTsx = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/mcp/McpServers.PlatformPanel.tsx'),
    'utf8',
  );
  assert.match(platformPanelTsx, /title:\s*['"]MCP 服务器['"]/);
  assert.match(platformPanelTsx, /title:\s*['"]MCP Server['"]/);
  assert.doesNotMatch(platformPanelTsx, /平台 MCP Server|Platform MCP Server/);

  const avatarTsx = fs.readFileSync(path.join(webSrc, 'host/UserAvatar.tsx'), 'utf8');
  assert.doesNotMatch(avatarTsx, /dangerouslySetInnerHTML|innerHTML/);
  assert.match(avatarTsx, /<img\b/);
  assert.match(avatarTsx, /onError=/);
  // WHTEST-738：未上传头像时回落名字文字头像，不再本地生成随机卡通脸。
  assert.match(avatarTsx, /formatAvatarMonogram/);
  assert.match(avatarTsx, /uav-text/);
  assert.match(avatarTsx, /data-avatar-kind=\{showUploaded \? 'uploaded' : 'monogram'\}/);
  assert.doesNotMatch(avatarTsx, /dicebear|notionists/i);

  const avatarCss = fs.readFileSync(path.join(webSrc, 'host/UserAvatar.css'), 'utf8');
  assert.match(avatarCss, /\.uav\[data-avatar-kind='monogram'\]/);
  assert.match(avatarCss, /\.uav-text--wide/);
  // 角色头像实心白字走 --on-accent（全主题统一白色），不得回退 hex（2026-12-08 D26，WHTEST-1024）。
  assert.match(avatarCss, /\.uav\[data-avatar-solid='true'\] \.uav-text\s*\{[^}]*color:\s*var\(--on-accent\)/);
});

test('EditUserDialog no longer offers avatar upload or modification (WHTEST-739; shuffle removed in WHTEST-738)', () => {
  const dialogTsx = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/users/EditUserDialog.tsx'),
    'utf8',
  );
  assert.doesNotMatch(dialogTsx, /shuffleAvatarBtn|handleShuffleAvatar|createRandomAvatarSeed/);
  // 上传 / 更换 / 恢复默认入口全部移除，头像仅只读展示（已有自定义头像照常显示）。
  assert.doesNotMatch(dialogTsx, /uploadUserAvatar|deleteUserAvatar|handleAvatarFileChange|handleRemoveAvatar/);
  assert.doesNotMatch(dialogTsx, /uploadAvatarBtn|changeAvatarBtn|removeAvatarBtn|ump-avatar-actions/);
  assert.match(dialogTsx, /<UserAvatar/);
});

test('WHTEST-1026: 角色头像管理员色收敛品牌主色，_theme.scss 与 UserAvatar 清除作废品牌蓝', () => {
  const themeCss = fs.readFileSync(path.join(webSrc, 'styles/_theme.scss'), 'utf8');
  const avatarTsx = fs.readFileSync(path.join(webSrc, 'host/UserAvatar.tsx'), 'utf8');
  // 颜色一律按用户稳定种子映射身份色调（D28，取代 D23 的角色名散列口径）：同一用户全站同色。
  assert.match(avatarTsx, /resolveAvatarTone\(/);
  assert.match(avatarTsx, /const avatarStyle = toneStyle;/);
  assert.doesNotMatch(
    avatarTsx,
    /resolveRoleAvatarColor|ROLE_COLOR_POOL|ROLE_ADMIN_COLOR|readColorToken/,
  );
  // role 只保留实心 + 白字 + 首字形态，不再参与取色。
  assert.match(avatarTsx, /data-avatar-solid=/);
  // --role-color-* 属 D23 裁决的合法身份色板保留（管理员已收敛品牌主色 #00AAF7，1–5 不含禁用值），
  // 红线改钉「不含作废品牌蓝」（见下方循环断言），不再断言该色板不存在。
  assert.match(themeCss, /--role-color-admin:\s*#00aaf7;/);
  // AGENTS §4.0 / UI-SPEC §0.5 全项目禁用：作废品牌蓝不得出现在生产代码路径（含注释）。
  for (const [name, src] of [['_theme.scss', themeCss], ['UserAvatar.tsx', avatarTsx]] as const) {
    assert.doesNotMatch(src, /#00ADFC|#33C2FF|#00afff/i, `${name} 不得含作废品牌蓝`);
  }
});

test('WHTEST-1184/D29: 深色主题实心头像专用色池白字对比 ≥3:1，浅色档维持身份色调不变', () => {
  // theme.css 已更名 _theme.scss（dev_ui 合并后的事实源），读取路径同步（1355）。
  const themeCss = fs.readFileSync(path.join(webSrc, 'styles/_theme.scss'), 'utf8');
  const avatarTsx = fs.readFileSync(path.join(webSrc, 'host/UserAvatar.tsx'), 'utf8');
  const avatarCss = fs.readFileSync(path.join(webSrc, 'host/UserAvatar.css'), 'utf8');
  const tones = ['blue', 'indigo', 'purple', 'teal', 'emerald', 'rose'] as const;

  // 组件注入实心专用变量；实心底色消费它（名字浅底头像仍走 --uav-tone，不受影响）。
  assert.match(avatarTsx, /'--uav-solid-tone':\s*SOLID_TONE_VARS\[tone\]/);
  assert.match(
    avatarCss,
    /\.uav\[data-avatar-solid='true'\]\[data-avatar-kind='monogram'\]\s*\{[^}]*background:\s*var\(--uav-solid-tone/,
  );

  // 浅色档 = 身份色调 var 引用（浅色外观零变化）。
  for (const tone of tones) {
    assert.match(themeCss, new RegExp(`--avatar-solid-${tone}:\\s*var\\(--[a-z-]+\\);`));
  }

  // 深色档必须给出固定 hex 覆盖值（不得继续跟随被调浅的身份色调），并按 WCAG 相对亮度核对白字对比 ≥3:1。
  const darkStart = themeCss.indexOf(':root[data-theme="dark"]');
  assert.ok(darkStart >= 0, 'theme.css must keep a dark theme block');
  let depth = 0;
  let darkEnd = -1;
  for (let i = themeCss.indexOf('{', darkStart); i < themeCss.length; i += 1) {
    if (themeCss[i] === '{') depth += 1;
    if (themeCss[i] === '}') {
      depth -= 1;
      if (depth === 0) {
        darkEnd = i;
        break;
      }
    }
  }
  assert.ok(darkEnd > darkStart, 'dark theme block must be brace-balanced');
  const darkBlock = themeCss.slice(darkStart, darkEnd);

  const srgbChannel = (value: number) =>
    value <= 0.03928 ? value / 12.92 : Math.pow((value + 0.055) / 1.055, 2.4);
  const contrastOnWhite = (hex: string) => {
    const raw = hex.replace('#', '');
    const [r, g, b] = [0, 2, 4].map((i) => srgbChannel(parseInt(raw.slice(i, i + 2), 16) / 255));
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05);
  };

  for (const tone of tones) {
    const match = darkBlock.match(new RegExp(`--avatar-solid-${tone}:\\s*(#[0-9a-fA-F]{6});`));
    assert.ok(match, `dark theme must pin --avatar-solid-${tone} to a fixed hex value`);
    const ratio = contrastOnWhite(match[1]);
    assert.ok(
      ratio >= 3,
      `dark --avatar-solid-${tone} (${match[1]}) vs white is ${ratio.toFixed(2)}:1, must be >= 3:1`,
    );
  }
});
