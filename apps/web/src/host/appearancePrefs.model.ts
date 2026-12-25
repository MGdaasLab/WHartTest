/**
 * 个人外观与语言偏好的纯数据模型：零依赖，不 import 任何模块
 * （ThemeProvider、账号设置弹窗与 node:test 单测共用）。
 *
 * 外观（主题 / 语言 / 密度 / 日期格式）是账号级偏好，按用户存服务端
 * `/api/v1/me/ui-prefs/appearance`（值就是 AppearancePrefs），不再写全局 system config：
 * 一个人切换只影响自己，换浏览器 / 换设备登录仍然跟着账号走。
 *
 * localStorage 只做首帧缓存（服务端才是事实源），三个键各管一段：
 * - `wharttest.ui.preferences.<userId>`：该账号最近一次生效的偏好，登录后首帧用它，账号之间互不串；
 * - `wharttest.ui.lastUsed`：本机最近一次使用的偏好，未登录（登录页）时首帧用它；
 * - `wharttest.ui.preferences`：旧版（外观还是全局配置时）的缓存，只读不改——升级后还没有个人偏好的账号
 *   拿它当初始值，保证每个人升级后看到的仍是升级前本机显示的那一套外观。
 */

export type AppearanceTheme = 'light' | 'dark' | 'system';
export type AppearanceLanguage = 'zh' | 'en';
export type AppearanceDensity = 'comfortable' | 'compact';

export interface AppearancePrefs {
  theme: AppearanceTheme;
  language: AppearanceLanguage;
  density: AppearanceDensity;
  /** 日期时间格式串（YYYY-MM-DD 等），列表 / 日志页按它渲染时间。 */
  dateFormat: string;
}

/** 偏好键（服务端键名规则：小写字母开头，只含小写字母数字与 . _ -）。 */
export const APPEARANCE_PREF_KEY = 'appearance';
export const APPEARANCE_PREF_PATH = `/api/v1/me/ui-prefs/${APPEARANCE_PREF_KEY}`;

export const DEFAULT_DATE_FORMAT = 'YYYY-MM-DD';
export const DATE_FORMAT_VALUES = [
  'YYYY-MM-DD',
  'YYYY-MM-DD HH:mm',
  'YYYY/MM/DD HH:mm',
  'DD/MM/YYYY HH:mm',
  'MM/DD/YYYY hh:mm A',
] as const;

export const DEFAULT_APPEARANCE: Readonly<AppearancePrefs> = Object.freeze({
  theme: 'light',
  language: 'zh',
  density: 'comfortable',
  dateFormat: DEFAULT_DATE_FORMAT,
});

const ACCOUNT_CACHE_PREFIX = 'wharttest.ui.preferences.';
const LAST_USED_CACHE_KEY = 'wharttest.ui.lastUsed';
const LEGACY_CACHE_KEY = 'wharttest.ui.preferences';

export const APPEARANCE_CACHE_KEYS = {
  lastUsed: LAST_USED_CACHE_KEY,
  /** 旧版全局外观缓存：只读，作为升级后的初始值来源。 */
  legacy: LEGACY_CACHE_KEY,
} as const;

export function accountCacheKey(userId: string): string {
  return `${ACCOUNT_CACHE_PREFIX}${userId}`;
}

/**
 * 日期格式串只允许格式字母、数字、空格与分隔符，且至少含一个格式字母：它来自用户可写偏好，
 * 不能带进任何标记或控制字符（含换行），也不能是纯空白。
 */
const DATE_FORMAT_PATTERN = /^(?=.*[A-Za-z])[A-Za-z0-9 /.\-:]{1,32}$/;

function asRecord(raw: unknown): Record<string, unknown> | null {
  return raw && typeof raw === 'object' && !Array.isArray(raw) ? (raw as Record<string, unknown>) : null;
}

function normalizeTheme(raw: unknown): AppearanceTheme {
  return raw === 'dark' || raw === 'system' ? raw : 'light';
}

function normalizeLanguage(raw: unknown): AppearanceLanguage {
  // 'English' / '简体中文' 是旧全局配置的取值：读旧缓存时一并认。
  return raw === 'en' || raw === 'English' ? 'en' : 'zh';
}

function normalizeDensity(raw: unknown): AppearanceDensity {
  return raw === 'compact' || raw === '紧凑' ? 'compact' : 'comfortable';
}

export function normalizeDateFormat(raw: unknown): string {
  return typeof raw === 'string' && DATE_FORMAT_PATTERN.test(raw) ? raw : DEFAULT_DATE_FORMAT;
}

/**
 * 把任意来源（服务端偏好、首帧缓存）的值收敛成合法偏好：不是对象回 null；
 * 是对象则逐字段回落默认值，坏数据不会把界面打崩。
 */
export function normalizeAppearancePrefs(raw: unknown): AppearancePrefs | null {
  const body = asRecord(raw);
  if (!body) return null;
  return {
    theme: normalizeTheme(body.theme ?? body.choice),
    language: normalizeLanguage(body.language),
    density: normalizeDensity(body.density),
    dateFormat: normalizeDateFormat(body.dateFormat),
  };
}

function isTheme(value: unknown): value is AppearanceTheme {
  return value === 'light' || value === 'dark' || value === 'system';
}

/**
 * 外观分区卸载时该把主题还原成哪一个：丢掉的只是没保存的预览，基准恒是「已保存的主题」——
 * 分区自己读到的优先；读取未完成或读失败时用宿主持久化的那一份（ThemeProvider 的 choice）。
 * 两边都没有才回落默认值，绝不能用分区里的本地初值顶替
 * （WHTEST-2573：读取还没回来就关闭弹窗，整页被误置回浅色）。
 */
export function themeToRestore(saved: unknown, persisted: unknown): AppearanceTheme {
  if (isTheme(saved)) return saved;
  if (isTheme(persisted)) return persisted;
  return DEFAULT_APPEARANCE.theme;
}

type CacheReader = (key: string) => string | null;

/** 读一份首帧缓存：读不到、JSON 坏了、不是对象都回 null（缓存只是优化，任何异常都不该影响启动）。 */
export function readAppearanceCache(get: CacheReader, key: string): AppearancePrefs | null {
  let raw: string | null = null;
  try {
    raw = get(key);
  } catch {
    return null;
  }
  if (!raw) return null;
  try {
    return normalizeAppearancePrefs(JSON.parse(raw));
  } catch {
    return null;
  }
}

/**
 * 某一时刻首帧该显示的外观。
 * 已登录：本账号的缓存 → 升级前的全局外观缓存 → 默认值（服务端还没有该账号的偏好时，同一串也是写上去的初始值）；
 * 未登录（userId 为空）：本机最近一次使用的 → 升级前的全局外观缓存 → 默认值。
 */
export function cachedAppearanceFor(userId: string, get: CacheReader): AppearancePrefs {
  if (userId) {
    return (
      readAppearanceCache(get, accountCacheKey(userId)) ??
      readAppearanceCache(get, LEGACY_CACHE_KEY) ??
      DEFAULT_APPEARANCE
    );
  }
  return (
    readAppearanceCache(get, LAST_USED_CACHE_KEY) ??
    readAppearanceCache(get, LEGACY_CACHE_KEY) ??
    DEFAULT_APPEARANCE
  );
}

/**
 * 登录成功那一帧该显示的外观：该账号的首帧缓存上叠「登录页（未登录）主动切换」的那几项
 * （WHTEST-2561：登录页选的语言登录后不再被退回）。carried 由 ThemeProvider 只在这一次
 * 「登录页 → 登录成功」的转场传入并随即清空，不会带给之后登录的别的账号（WHTEST-2562：不同用户不互相继承）。
 */
export function firstFrameAppearanceFor(
  userId: string,
  carried: Partial<AppearancePrefs> | null,
  get: CacheReader,
): AppearancePrefs {
  const base = cachedAppearanceFor(userId, get);
  return carried ? { ...base, ...carried } : base;
}
