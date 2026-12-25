/**
 * 账号设置（头像菜单 →「账号设置」弹窗）与按账号存的外观偏好回归：
 * - 外观偏好模型：坏数据回落默认值、旧缓存形态兼容、首帧缓存的读取顺序（账号 → 升级前的全局外观 → 默认值）、
 *   登录页主动切换登录后写回该账号（WHTEST-2561，不带给别的账号 WHTEST-2562）；
 * - 打开 / 收起请求通道与「此刻停在哪个分区」的状态；
 * - 源码契约：外观只走 /api/v1/me/ui-prefs/appearance（不再写全局 system config）、铃铛没有设置类入口、
 *   七个分区住在居中的 AppDialog 里（外观与语言 / 对话形象 / 通知设置 / 修改密码 / API 密钥 / MCP 服务器 /
 *   工具默认权限，七区全部登录即可、不设能力位）、未保存改动的离开确认、旧地址作为深链落点。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  APPEARANCE_CACHE_KEYS,
  APPEARANCE_PREF_PATH,
  DEFAULT_APPEARANCE,
  accountCacheKey,
  cachedAppearanceFor,
  firstFrameAppearanceFor,
  normalizeAppearancePrefs,
  readAppearanceCache,
  themeToRestore,
} from '../src/host/appearancePrefs.model.ts';
import {
  PERSONAL_SETTINGS_SECTIONS,
  notifyPersonalSettingsClosed,
  notifyPersonalSettingsOpened,
  openedPersonalSettingsSection,
  personalSettingsSectionOfRoute,
  requestPersonalSettings,
  requestPersonalSettingsClose,
  subscribePersonalSettings,
  subscribePersonalSettingsOpened,
  type PersonalSettingsRequest,
} from '../src/host/personalSettings.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webRoot = path.resolve(__dirname, '..');
const webSrc = path.join(webRoot, 'src');
const read = (rel: string): string => fs.readFileSync(path.join(webRoot, rel), 'utf8');

function fakeStorage(initial: Record<string, string> = {}): {
  get: (key: string) => string | null;
  put: (key: string, value: string) => void;
} {
  const map = new Map(Object.entries(initial));
  return {
    get: (key) => map.get(key) ?? null,
    put: (key, value) => {
      map.set(key, value);
    },
  };
}

test('外观偏好：坏数据逐字段回落默认值，不是对象回 null', () => {
  const full = { theme: 'dark', language: 'en', density: 'compact', dateFormat: 'YYYY/MM/DD HH:mm' };
  assert.deepEqual(normalizeAppearancePrefs(full), full);
  assert.equal(normalizeAppearancePrefs(null), null);
  assert.equal(normalizeAppearancePrefs('dark'), null);
  assert.equal(normalizeAppearancePrefs([full]), null);
  assert.deepEqual(normalizeAppearancePrefs({}), DEFAULT_APPEARANCE);
  assert.deepEqual(
    normalizeAppearancePrefs({ theme: 'neon', language: 'fr', density: 'cozy', dateFormat: 42 }),
    DEFAULT_APPEARANCE,
    'theme 只认 light / dark / system，language 只认 zh / en，density 只认 comfortable / compact',
  );
  // 跟随系统是合法的三态之一。
  assert.equal(normalizeAppearancePrefs({ theme: 'system' })?.theme, 'system');
});

test('外观分区卸载时的还原基准（WHTEST-2573）：分区没读到已保存主题就用宿主持久化的，绝不回落成本地初值', () => {
  // 分区自己的读取还没回来（null）或读失败（undefined）：按宿主持久化的主题还原，深色账号不会被置回浅色。
  assert.equal(themeToRestore(null, 'dark'), 'dark');
  assert.equal(themeToRestore(undefined, 'dark'), 'dark');
  assert.equal(themeToRestore(null, 'system'), 'system');
  // 分区读到了：以它为准（可能比宿主启动时读到的更新）。
  assert.equal(themeToRestore('light', 'dark'), 'light');
  assert.equal(themeToRestore('system', 'dark'), 'system');
  // 两边都没有合法值才回落默认值；坏值当没有。
  assert.equal(themeToRestore(null, undefined), DEFAULT_APPEARANCE.theme);
  assert.equal(themeToRestore('neon', 'dark'), 'dark');
  assert.equal(themeToRestore('neon', 'neon'), DEFAULT_APPEARANCE.theme);
});

test('外观偏好：读得懂旧首帧缓存与旧全局配置的取值（choice / mode、English、紧凑）', () => {
  assert.deepEqual(
    normalizeAppearancePrefs({
      choice: 'dark',
      mode: 'dark',
      language: 'en',
      density: 'compact',
      dateFormat: 'YYYY-MM-DD',
    }),
    { theme: 'dark', language: 'en', density: 'compact', dateFormat: 'YYYY-MM-DD' },
  );
  assert.deepEqual(
    normalizeAppearancePrefs({ theme: 'dark', language: 'English', density: '紧凑', dateFormat: 'YYYY-MM-DD' }),
    { theme: 'dark', language: 'en', density: 'compact', dateFormat: 'YYYY-MM-DD' },
  );
  // 两种写法都有时以新字段为准。
  assert.equal(normalizeAppearancePrefs({ theme: 'light', choice: 'dark' })?.theme, 'light');
});

test('外观偏好：日期格式串只放行格式字母 / 数字 / 分隔符，带不进标记或控制字符', () => {
  for (const bad of ['', '   ', '<script>', 'YYYY<script>', 'YYYY\nMM', 'x'.repeat(33), 2026, null]) {
    assert.equal(normalizeAppearancePrefs({ dateFormat: bad })?.dateFormat, DEFAULT_APPEARANCE.dateFormat, String(bad));
  }
  for (const ok of ['YYYY-MM-DD', 'YYYY-MM-DD HH:mm', 'MM/DD/YYYY hh:mm A', 'DD/MM/YYYY HH:mm']) {
    assert.equal(normalizeAppearancePrefs({ dateFormat: ok })?.dateFormat, ok);
  }
});

test('外观偏好：首帧缓存按「本账号 → 升级前的全局外观 → 默认值」取，未登录不看账号缓存', () => {
  const dark: Record<string, string> = { theme: 'dark', language: 'en', density: 'compact', dateFormat: 'YYYY-MM-DD HH:mm' };
  const legacy: Record<string, string> = { choice: 'system', mode: 'light', language: 'zh', density: 'comfortable', dateFormat: 'YYYY-MM-DD' };
  const lastUsed: Record<string, string> = { theme: 'light', language: 'en', density: 'comfortable', dateFormat: 'YYYY-MM-DD' };

  // 已登录：账号缓存优先，其次旧版全局外观，最后默认值。
  const storage = fakeStorage({
    [accountCacheKey('u-a')]: JSON.stringify(dark),
    [APPEARANCE_CACHE_KEYS.legacy]: JSON.stringify(legacy),
    [APPEARANCE_CACHE_KEYS.lastUsed]: JSON.stringify(lastUsed),
  });
  assert.deepEqual(cachedAppearanceFor('u-a', storage.get), dark);
  assert.deepEqual(cachedAppearanceFor('u-b', storage.get), {
    theme: 'system',
    language: 'zh',
    density: 'comfortable',
    dateFormat: 'YYYY-MM-DD',
  }, '升级后还没有个人偏好的账号，拿升级前本机显示的那一套当初始值');
  assert.equal(accountCacheKey('u-b'), 'wharttest.ui.preferences.u-b');

  // 未登录（登录页）：本机最近一次使用的 → 旧版全局外观 → 默认值；不看任何账号的缓存。
  assert.deepEqual(cachedAppearanceFor('', storage.get), lastUsed);
  assert.deepEqual(cachedAppearanceFor('', fakeStorage({ [accountCacheKey('u-a')]: JSON.stringify(dark) }).get), DEFAULT_APPEARANCE);
  assert.deepEqual(cachedAppearanceFor('u-b', fakeStorage().get), DEFAULT_APPEARANCE);
  assert.equal(DEFAULT_APPEARANCE.theme, 'light');
});

test('登录页选择随登录进入该账号（WHTEST-2561）：首帧缓存上叠登录页主动切换的项', () => {
  const storage = fakeStorage({
    [accountCacheKey('u-a')]: JSON.stringify({
      theme: 'dark',
      language: 'zh',
      density: 'compact',
      dateFormat: 'YYYY-MM-DD',
    }),
    [APPEARANCE_CACHE_KEYS.lastUsed]: JSON.stringify({
      theme: 'light',
      language: 'en',
      density: 'comfortable',
      dateFormat: 'YYYY-MM-DD',
    }),
  });
  // 登录页选了 EN：登录成功那一帧就是账号缓存 + EN（机器的 lastUsed 不参与账号首帧）。
  assert.deepEqual(firstFrameAppearanceFor('u-a', { language: 'en' }, storage.get), {
    theme: 'dark',
    language: 'en',
    density: 'compact',
    dateFormat: 'YYYY-MM-DD',
  });
  // 没在登录页切过（carried=null）：与按账号取缓存完全一致——别的账号在登录页切过的选择不跟过来（WHTEST-2562）。
  assert.deepEqual(firstFrameAppearanceFor('u-b', null, storage.get), cachedAppearanceFor('u-b', storage.get));
  assert.deepEqual(firstFrameAppearanceFor('u-b', null, storage.get), DEFAULT_APPEARANCE);
  // carried 可以只带一部分（比如只切了主题），其余项仍取账号缓存。
  assert.deepEqual(firstFrameAppearanceFor('u-a', { theme: 'system' }, storage.get), {
    theme: 'system',
    language: 'zh',
    density: 'compact',
    dateFormat: 'YYYY-MM-DD',
  });
});

test('外观偏好：缓存读不到 / JSON 坏了 / 存储抛错都回 null，不影响启动', () => {
  assert.equal(readAppearanceCache(() => null, 'k'), null);
  assert.equal(readAppearanceCache(() => '', 'k'), null);
  assert.equal(readAppearanceCache(() => '{not json', 'k'), null);
  assert.equal(readAppearanceCache(() => '[1,2]', 'k'), null);
  assert.equal(
    readAppearanceCache(() => {
      throw new Error('storage disabled');
    }, 'k'),
    null,
  );
  assert.equal(APPEARANCE_PREF_PATH, '/api/v1/me/ui-prefs/appearance');
});

test('账号设置分区清单：七块全部登录即可（不设能力位），深链落点覆盖五个旧地址', () => {
  assert.deepEqual(PERSONAL_SETTINGS_SECTIONS, [
    'appearance',
    'quickchat',
    'notifications',
    'password',
    'apikeys',
    'mcpserver',
    'approvals',
  ]);
  // 2026-12-23 起资源三分区（API 密钥 / MCP 服务器 / 工具默认权限）不再按能力位显隐：
  // 分区 → 能力位映射已删除，弹窗也不再按能力位过滤分区（叶子注释里 ai.mcp.view / ai.mcp.edit
  // 是 MCP 分区内部全局开关的显隐口径，不属于分区门控）。
  const leaf = read('src/host/personalSettings.ts');
  assert.doesNotMatch(leaf, /PERSONAL_SETTINGS_SECTION_CAPABILITIES|apikey\.view|ai\.approval\.view/);
  for (const [routeId, section] of Object.entries({
    'settings-appearance': 'appearance',
    'settings-quickchat': 'quickchat',
    'settings-apikeys': 'apikeys',
    'settings-mcp-server': 'mcpserver',
    'settings-approvals': 'approvals',
  })) {
    assert.equal(personalSettingsSectionOfRoute(routeId), section, routeId);
  }
  for (const other of ['notifications', 'settings-users', 'dashboard', '', 'settings']) {
    assert.equal(personalSettingsSectionOfRoute(other), null, other);
  }
});

test('账号设置请求通道：打开（带分区）/ 收起都送到订阅方，退订后不再收到', () => {
  const seen: PersonalSettingsRequest[] = [];
  const unsubscribe = subscribePersonalSettings((request) => seen.push(request));
  requestPersonalSettings('quickchat');
  requestPersonalSettings();
  requestPersonalSettingsClose();
  unsubscribe();
  requestPersonalSettings('notifications');
  assert.deepEqual(seen, [
    { type: 'open', section: 'quickchat' },
    { type: 'open', section: 'appearance' },
    { type: 'close' },
  ]);
});

test('个人配置打开状态：能同步读到「此刻停在哪个分区」，收起后为空', () => {
  const seen: string[] = [];
  const unsubscribe = subscribePersonalSettingsOpened((section) => seen.push(section));
  try {
    notifyPersonalSettingsOpened('quickchat');
    assert.equal(openedPersonalSettingsSection(), 'quickchat');
    notifyPersonalSettingsOpened('notifications');
    assert.equal(openedPersonalSettingsSection(), 'notifications');
    notifyPersonalSettingsClosed();
    assert.equal(openedPersonalSettingsSection(), null);
    assert.deepEqual(seen, ['quickchat', 'notifications']);
  } finally {
    unsubscribe();
    notifyPersonalSettingsClosed();
  }
});

test('外观只走按账号存的个人偏好：ThemeProvider 与账号设置都不再读写全局 system config', () => {
  const api = read('src/lib/api.ts');
  assert.match(api, /const PREFERENCE_WRITE_PATHS = \['\/api\/v1\/me\/ui-prefs\/appearance'\];/);
  assert.doesNotMatch(api, /system\/config/);

  const themeProvider = read('src/host/ThemeProvider.tsx');
  assert.match(themeProvider, /APPEARANCE_PREF_PATH, \{\s*method: "PUT"|APPEARANCE_PREF_PATH, \{\s*method: 'PUT'/);
  assert.doesNotMatch(themeProvider, /system\/config/);
  // 服务端还没有这个账号的偏好时，把本机现成的外观写上去（升级后的首次迁移）；
  // 读取在途期间用户又切过主题 / 语言：记下来，读回来后叠到服务端值上再整份写回（不以旧缓存冲掉别处改过的项）。
  assert.match(
    themeProvider,
    /const base = stored \?\? cachedAppearanceFor\(userId, readCache\);[\s\S]*?if \(!stored \|\| pending\.length > 0\) persistAppearance\(next\);/,
  );
  assert.match(themeProvider, /if \(loadingRef\.current\) pendingCommitsRef\.current\.push\(next\);/);
  // 状态按账号归属：账号一变当帧换成新账号的首帧外观，在途的读取作废。
  assert.match(themeProvider, /if \(box\.owner !== userId\) \{/);
  assert.match(themeProvider, /onAccountCleared\(\(\) => \{\s*loadSeq\.current \+= 1;/);
  assert.match(themeProvider, /if \(!isAuthenticated \|\| !userId\) \{/);

  const support = read('src/pages/settings/panes/appearance/Appearance.support.tsx');
  assert.doesNotMatch(support, /system\/config/);
  assert.match(support, /return appearancePrefsApi\.save\(\{ \.\.\.DEFAULT_APPEARANCE \}\);/, '恢复默认只把四项写回默认值');
});

test('登录页切换登录后写回该账号（WHTEST-2561）：ThemeProvider 记录未登录期间的主动选择并在登录后消费', () => {
  const themeProvider = read('src/host/ThemeProvider.tsx');
  // 未登录（账号为空）的主动选择记进 preLoginRef；登录成功转成 pending 供「服务端值 + 这次选择」
  // 整份写回该账号，随即清空——不带给之后登录的别的账号（WHTEST-2562）。
  assert.match(
    themeProvider,
    /if \(!userIdRef\.current\) preLoginRef\.current = \{ \.\.\.\(preLoginRef\.current \?\? \{\}\), \.\.\.next \};/,
  );
  assert.match(
    themeProvider,
    /const carried = preLoginRef\.current;\s*preLoginRef\.current = null;\s*if \(carried\) pendingCommitsRef\.current = \[carried\];/,
  );
  // 首帧（登录成功那一帧）就带上登录页的选择，不等服务端读取，语言不闪回旧值。
  assert.match(themeProvider, /stateOf\(firstFrameAppearanceFor\(userId, preLoginRef\.current, readCache\)\)/);
});

test('首帧引导脚本按账号读外观缓存，不再读旧的全局键 whart-theme', () => {
  const html = read('app.html');
  const script = html.slice(html.indexOf('/* 首帧主题与语言引导'), html.indexOf('</script>'));
  assert.match(script, /parse\(read\("wharttest\.ui\.preferences\." \+ userId\)\)/);
  assert.match(script, /if \(!prefs && !userId\) prefs = parse\(read\("wharttest\.ui\.lastUsed"\)\);/);
  assert.match(script, /if \(!prefs\) prefs = parse\(read\("wharttest\.ui\.preferences"\)\);/);
  assert.doesNotMatch(html, /whart-theme/);
  assert.match(script, /var theme = typeof prefs\.theme === "string" \? prefs\.theme : prefs\.choice;/);
});

test('账号设置弹窗：七个分区住在居中弹窗里，动作渲染到底部，收起 / 切分区前先问对话形象', () => {
  const dialog = read('src/host/PersonalSettingsDialog.tsx');
  // 七个分区按需加载；管理三分区（API 密钥 / MCP 服务器 / 工具默认权限）体积大，不进空闲预取。
  for (const pane of ['AppearancePane', 'QuickChatPane', 'NotificationSettingsPanel', 'PasswordPane', 'ApiKeyManagementPane', 'McpServerPane', 'ToolApprovalPane']) {
    assert.match(dialog, new RegExp(`const ${pane} = lazy\\(`), `${pane} 分区按需加载`);
  }
  assert.match(dialog, /export function preloadPersonalSettingsSections\(\)/);
  const preload = dialog.slice(dialog.indexOf('export function preloadPersonalSettingsSections'), dialog.indexOf('}', dialog.indexOf('export function preloadPersonalSettingsSections')));
  for (const preloaded of ['AppearancePane', 'QuickChatPane', 'NotificationSettingsPanel', 'PasswordPane']) {
    assert.match(preload, new RegExp(preloaded), `个人偏好四区 ${preloaded} 空闲预取`);
  }
  for (const notPreloaded of ['ApiKeyManagementPane', 'McpServerPane', 'ToolApprovalPane']) {
    assert.doesNotMatch(preload, new RegExp(notPreloaded), `管理三分区 ${notPreloaded} 首次点开才拉`);
  }
  // 居中弹窗基座是 AppDialog；弹窗标题是「账号设置」。
  assert.match(dialog, /<AppDialog\s+open=\{open\}/);
  assert.match(dialog, /title: '账号设置',/);
  assert.match(dialog, /title: 'Account settings',/);
  assert.match(dialog, /footer=\{<div className="ps-actions" ref=\{setActionsHost\} \/>\}/, '分区动作渲染到弹窗底部动作位');
  // 收起与切换分区都经 leaveGuardRef：对话形象有未保存改动时先弹「离开」确认。
  assert.match(dialog, /const close = useCallback\(\(\) => \{[\s\S]*?if \(leaveGuardRef\.current\) leaveGuardRef\.current\(proceed\);/);
  assert.match(dialog, /const selectSection = useCallback\(\s*\(next: PersonalSettingsSection\) => \{[\s\S]*?if \(leaveGuardRef\.current\) leaveGuardRef\.current\(proceed\);/);
  // 页面切走弹窗跟着收起（离开前的未保存确认由路由离开守卫负责，这里不问第二遍）。
  assert.match(dialog, /if \(openedPathRef\.current !== path\) setOpen\(false\);/);
  // 没打开时收到「收起」什么也不做；七个分区登录即可，请求通道不再按能力位拦分区。
  assert.match(dialog, /if \(request\.type === 'close'\) \{\s*if \(openRef\.current\) handlersRef\.current\.close\(\);/);
  assert.doesNotMatch(dialog, /sectionAllowed|useComposition|can\(/, '分区不再按能力位过滤（2026-12-23 起登录即可）');
  // 分区外面套一层错误边界——发版后旧页面要的分区文件可能已不在，只坏这一格，不拖垮壳层。
  assert.match(dialog, /class PersonalSettingsSectionBoundary extends Component</);
  assert.match(dialog, /<PersonalSettingsSectionBoundary\s+key=\{section\}\s+fallback=\{[\s\S]*?window\.location\.reload\(\)/);
  // 左列分区菜单列出全部分区，条目带 data-ps-section 供新手指引 / 测试定位。
  assert.match(dialog, /SECTION_ORDER\.map/);
  assert.match(dialog, /data-ps-section=\{key\}/);
  // 深链落点不是页面：壳层按「进来前那一页」算当前地址。
  assert.match(dialog, /export function useShellPath\(\): string \{/);

  const dialogCss = read('src/host/PersonalSettingsDialog.css');
  const cssNoComments = dialogCss.replace(/\/\*[\s\S]*?\*\//g, '');
  assert.doesNotMatch(cssNoComments, /#[0-9a-fA-F]{3,8}\b/, '不得硬编码颜色');
  assert.doesNotMatch(cssNoComments, /\brgba?\s*\(/i, '不得硬编码 rgb/rgba');
  assert.match(dialogCss, /@media \(forced-colors: active\)/);
});

test('账号设置收容账户资源三分区与修改密码：分区只带动作位、不再自带页面骨架与弹窗', () => {
  // 路由上的三个旧页面都换成深链落点组件（命中即打开弹窗对应分区），pane 本体只在弹窗里渲染。
  const routesSrc = read('src/routes.ts');
  for (const entry of ['ApiKeyEntry', 'McpServerEntry', 'ApprovalsEntry']) {
    assert.match(routesSrc, new RegExp(`component: ${entry},`), `${entry} 是深链落点组件`);
  }
  assert.doesNotMatch(routesSrc, /ApiKeyManagementPane|McpServerPane\b|ToolApprovalPane/, '三个管理 pane 不再由路由静态引用（弹窗按需加载）');

  const apikeys = read('src/pages/settings/panes/apikeys/ApiKeyManagementPane.tsx');
  assert.match(apikeys, /actionsHost\?: HTMLElement \| null;/);
  assert.match(apikeys, /createPortal\(/, '「新建 API 密钥」渲染到弹窗底部动作位');
  assert.doesNotMatch(apikeys, /page-head|page-title/, '分区不再带页面标题栏');

  const mcp = read('src/pages/settings/panes/mcp/McpServerPane.tsx');
  assert.match(mcp, /actionsHost\?: HTMLElement \| null;/);
  assert.match(mcp, /createPortal\(/, '「刷新」渲染到弹窗底部动作位');
  assert.doesNotMatch(mcp, /page-head|page-title/, '分区不再带页面标题栏');

  const approvals = read('src/pages/settings/panes/approvals/ToolApprovalPane.tsx');
  assert.match(approvals, /actionsHost\?: HTMLElement \| null;/);
  assert.match(approvals, /createPortal\(/);
  // 「保存策略」按钮带新手指引标记，跟着动作位一起到弹窗底部。
  assert.match(approvals, /data-onboarding="approval-save-policy"/);
  assert.doesNotMatch(approvals, /page-head|page-title/, '分区不再带页面标题栏');

  const password = read('src/pages/personal-settings/PasswordPane.tsx');
  assert.match(password, /actionsHost\?: HTMLElement \| null;/);
  assert.match(password, /apiRequest\('\/api\/v1\/auth\/change-password'/);
  assert.match(password, /createPortal\(/, '「保存」渲染到弹窗底部动作位');
  assert.doesNotMatch(password, /AppDialog/, '修改密码是账号设置里的分区，不再自带弹窗');
});

test('分区接线：对话形象的保存按钮与离开守卫、外观的保存 / 还原、通知设置的取消都跟着弹窗走', () => {
  const quickchat = read('src/pages/settings/panes/quickchat/QuickChatPane.tsx');
  assert.match(quickchat, /export interface QuickChatPaneProps \{[\s\S]*?actionsHost\?: HTMLElement \| null;[\s\S]*?leaveGuardRef\?: MutableRefObject<QuickChatLeaveGuard \| null>;/);
  // 「恢复默认 / 保存设置」经 portal 渲染到弹层标题栏，保存按钮仍带新手指引标记。
  const actionsStart = quickchat.indexOf('{actionsHost');
  const actionsEnd = quickchat.indexOf('actionsHost,', actionsStart);
  const actions = quickchat.slice(actionsStart, actionsEnd);
  assert.ok(actionsStart >= 0 && actions.includes('data-onboarding="quickchat-save-button"'), '保存按钮应在标题栏动作位里');
  assert.doesNotMatch(quickchat, /page-head|page-title/, '分区不再带页面标题栏');
  // 路由离开守卫与宿主守卫走同一个「先问一句」，保存的是此刻的草稿（不是注册时的旧闭包）。
  assert.match(quickchat, /return registerLeaveGuard\(\(next\) => \{[\s\S]*?requestLeaveRef\.current\(/);
  assert.match(quickchat, /leaveGuardRef\.current = \(proceed\) => requestLeaveRef\.current\(proceed\);/);
  assert.match(quickchat, /await saveDraftRef\.current\(\);/);

  const appearance = read('src/pages/settings/panes/appearance/AppearancePane.tsx');
  assert.match(appearance, /createPortal\(/);
  assert.match(appearance, /applyRef\.current\(saved\);/, '保存后立即生效，不必等偏好变更事件');
  assert.match(appearance, /applyRef\.current\(reset\);/);
  assert.doesNotMatch(appearance, /AppDialog|AppearanceConfirm/, '恢复默认只动自己的四项偏好，不再二次确认');
  // 没保存就离开分区：预览的主题按已保存的那一份还原；换账号导致的卸载不还原。
  assert.match(appearance, /if \(ownerRef\.current !== mountedOwnerRef\.current\) return;\s*setThemeRef\.current\(resolveTheme\(savedThemeRef\.current\)\);/);
  // 还原基准取「分区读到的已保存主题，读不到就用宿主持久化的主题（ThemeProvider 的 choice）」。
  // 分区里不得另写初值、也不得在读取 / 保存 / 重置的回调里手工维护那份记录：
  // 读取还没回来或读失败就关闭弹层时，那样的记录不是账号的真实主题，会把整页误置回浅色（WHTEST-2573）。
  assert.match(appearance, /const \{ language, choice, setTheme, applyAppearancePrefs \} = useTheme\(\);/);
  assert.match(
    appearance,
    /const savedThemeRef = useRef<ThemeChoice>\(choice\);\s*savedThemeRef\.current = themeToRestore\(snapshot\?\.theme, choice\);/,
    '每次渲染按「分区读到的 → 宿主持久化的」重算还原基准',
  );
  assert.doesNotMatch(appearance, /savedThemeRef\.current = (next|saved|reset)\.theme/, '不在回调里手工维护还原基准');
  for (const other of [
    'src/pages/settings/panes/appearance/Appearance.support.tsx',
    'src/host/PersonalSettingsDialog.tsx',
  ]) {
    assert.doesNotMatch(read(other), /setTheme\([^)]*'light'\)|resolveTheme\('light'\)/, `${other} 不得把主题写死成浅色`);
  }

  const notifications = read('src/host/NotificationSettingsPanel.tsx');
  assert.match(notifications, /actionsHost\?: HTMLElement \| null;/);
  assert.match(notifications, /onClose: \(\) => void;/);
  assert.doesNotMatch(notifications, /AppDialog/, '通知设置住在账号设置弹窗里，不再自带弹窗');
  assert.equal(fs.existsSync(path.join(webSrc, 'host/NotificationSettingsDialog.tsx')), false);
});

test('旧地址是深链落点：停在进来前那一页并打开账号设置；铃铛里没有设置类入口', () => {
  const entry = read('src/pages/personal-settings/PersonalSettingsEntry.tsx');
  const navigateAt = entry.indexOf('navigate(getChatReturnPath(), true);');
  const openAt = entry.indexOf('requestPersonalSettings(section);');
  assert.ok(navigateAt >= 0 && navigateAt < openAt, '先把地址换回原来那一页，再打开弹层');

  const shell = read('src/host/AppShell.tsx');
  assert.equal(shell.split('const path = useShellPath();').length - 1, 2, '壳层两处都按「进来前那一页」解析地址');
  assert.match(shell, /preloadPersonalSettingsSections, 2500/);

  const center = read('src/host/NotificationCenter.tsx');
  assert.doesNotMatch(center, /footerSettings|footerManage|ncsCopy|setSettingsOpen|ROUTE_BY_ID/, '铃铛页脚不再有「通知设置」「通知管理」入口');
  assert.match(center, /items\.length < total \? \(\s*<div className="ncn-foot">/, '页脚只在还有下一页时占位（列表高度不跳）');
});
