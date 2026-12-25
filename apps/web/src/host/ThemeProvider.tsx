import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { WHARTTEST_TOKENS } from '@wharttest/ui-kit';
import { PREFERENCES_CHANGED_EVENT, apiFetch } from '../lib/api';
import { useAuth } from './AuthProvider';
import { onAccountCleared } from './accountScope';
import { appearancePrefsApi } from './appearancePrefs.api';
import {
  APPEARANCE_CACHE_KEYS,
  APPEARANCE_PREF_PATH,
  accountCacheKey,
  cachedAppearanceFor,
  firstFrameAppearanceFor,
  type AppearanceDensity,
  type AppearancePrefs,
  type AppearanceTheme,
} from './appearancePrefs.model';
import type { Language } from './i18n';

export type ThemeMode = 'light' | 'dark';
export type ThemeChoice = AppearanceTheme;
export type MenuBarStyle = 'standard' | 'compact';
export type DensityMode = AppearanceDensity;
export type { Language } from './i18n';

interface PrefState {
  /** 三态主题偏好（跟随系统时由 prefers-color-scheme 解析）。 */
  choice: ThemeChoice;
  /** 实际作用到 <html data-theme> 的两态主题。 */
  mode: ThemeMode;
  /** 菜单栏样式（固定为 'compact' 58px 图标主菜单，保留字段兼容上下文契约）。 */
  menuBarStyle: MenuBarStyle;
  language: Language;
  density: DensityMode;
  dateFormat: string;
  /** 是否已完成一次服务端偏好读取（用于避免首屏误判）。 */
  ready: boolean;
}

interface ThemeContextValue {
  mode: ThemeMode;
  choice: ThemeChoice;
  menuBarStyle: MenuBarStyle;
  language: Language;
  density: DensityMode;
  /** 外观设置里的日期格式串（YYYY-MM-DD 等），列表/日志页按此渲染时间。 */
  dateFormat: string;
  ready: boolean;
  /** `persist=false` 只切换本次会话的主题，不写回服务端（登录页用；登录成功后这次选择作为该账号的个人偏好写回）。 */
  toggleTheme: (persist?: boolean) => void;
  /** `persist=false` 只切换本次会话的语言，不写回服务端（登录页用；登录成功后这次选择作为该账号的个人偏好写回）。 */
  toggleLanguage: (persist?: boolean) => void;
  setLanguage: (language: Language, persist?: boolean) => void;
  setTheme: (mode: ThemeMode) => void;
  setThemeChoice: (choice: ThemeChoice, persist?: boolean) => void;
  /**
   * 整份应用已保存的个人外观（账号设置里「保存配置」/「恢复默认」成功后调用，传入的就是刚写上服务端的值）；
   * 主题 / 语言 / 密度 / 日期格式一起生效，不必等偏好变更事件那一拍。
   */
  applyAppearancePrefs: (prefs: AppearancePrefs) => void;
  refreshPreferences: () => Promise<void>;
  token: (name: keyof typeof WHARTTEST_TOKENS.light) => string;
}

function systemMode(): ThemeMode {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return 'light';
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function resolveMode(choice: ThemeChoice): ThemeMode {
  return choice === 'system' ? systemMode() : choice;
}

function prefsOf(state: PrefState): AppearancePrefs {
  return {
    theme: state.choice,
    language: state.language,
    density: state.density,
    dateFormat: state.dateFormat,
  };
}

function stateOf(prefs: AppearancePrefs, ready = false): PrefState {
  return {
    choice: prefs.theme,
    mode: resolveMode(prefs.theme),
    menuBarStyle: 'compact',
    language: prefs.language,
    density: prefs.density,
    dateFormat: prefs.dateFormat,
    ready,
  };
}

function readCache(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeCache(key: string, prefs: AppearancePrefs): void {
  try {
    window.localStorage.setItem(key, JSON.stringify(prefs));
  } catch {
    /* storage 不可用时只影响首帧，不影响功能 */
  }
}

/**
 * 把偏好作用到 <html>：主题（三态收敛为 data-theme）、菜单栏样式、密度、语言（data-language + lang），
 * 并写回首帧缓存（本机最近一次使用 + 当前账号那一份）。
 */
function applyDocumentPreferences(state: PrefState, userId: string): void {
  if (typeof document !== 'undefined') {
    const root = document.documentElement;
    root.dataset.theme = state.mode;
    root.dataset.menuBar = state.menuBarStyle;
    root.dataset.density = state.density;
    root.dataset.language = state.language;
    root.lang = state.language === 'en' ? 'en' : 'zh-CN';
  }
  if (typeof window === 'undefined') return;
  const prefs = prefsOf(state);
  writeCache(APPEARANCE_CACHE_KEYS.lastUsed, prefs);
  if (userId) writeCache(accountCacheKey(userId), prefs);
}

/**
 * 把个人外观整份写回服务端（`PUT /api/v1/me/ui-prefs/appearance`，登录即可，不需要权限点）。
 * 这里是 ThemeProvider 自己写的：状态已经改好，不必再触发一次偏好变更事件重读，所以直接走 apiFetch；
 * 失败不阻塞界面（本地照常生效），下一次改动会再写。
 */
function persistAppearance(prefs: AppearancePrefs): void {
  void apiFetch(APPEARANCE_PREF_PATH, {
    method: 'PUT',
    json: { value: prefs },
    authRedirect: false,
    keepalive: true,
  }).catch(() => {
    /* 偏好写回失败不阻塞界面 */
  });
}

const ThemeContext = createContext<ThemeContextValue>({
  mode: 'light',
  choice: 'light',
  menuBarStyle: 'compact',
  language: 'zh',
  density: 'comfortable',
  dateFormat: 'YYYY-MM-DD',
  ready: false,
  toggleTheme: () => {},
  toggleLanguage: () => {},
  setLanguage: () => {},
  setTheme: () => {},
  setThemeChoice: () => {},
  applyAppearancePrefs: () => {},
  refreshPreferences: async () => {},
  token: (name) => WHARTTEST_TOKENS.light[name],
});

/**
 * 宿主外观/语言偏好 Provider（全站唯一事实来源）。
 *
 * 外观是账号级偏好，按当前登录账号存取（`/api/v1/me/ui-prefs/appearance`），登录即可读写、不需要权限点：
 * 一个人切换主题 / 语言只影响自己，不再是全平台一起变。
 *
 * - 首帧：同步读 localStorage 缓存（当前账号那一份 → 升级前的全局外观缓存 → 默认值），绘制前作用到 <html>；
 * - 读取：账号绑定（登录 / 换账号）后 GET 一次服务端值覆盖本地；服务端还没有这个账号的偏好时，
 *   把本机现成的外观作为它的个人偏好写上去（升级后的首次迁移），下次换浏览器 / 设备也跟着账号走；
 * - 写入：账户菜单与命令面板的快捷切换、登录页以外的任何改动都写回当前账号；
 * - 登录页：登录页（未登录）主动切换的主题 / 语言只改本次会话，登录成功后按这次的选择叠到该账号的
 *   服务端值上再整份写回，作为该账号的个人偏好（WHTEST-2561）；没有登录页改动的账号不受影响，
 *   不同用户不互相继承（WHTEST-2562）；
 * - 对齐：账号设置里保存 / 恢复默认后由 lib/api 派发偏好变更事件，重新读取并生效；
 * - 换账号：状态按账号 id 归属，账号一变当帧换成新账号的缓存，绝不把上一个账号的语言与主题显示给下一个账号。
 */
export function ThemeProvider({ children }: { children: React.ReactNode }) {
  const { isAuthenticated, user } = useAuth();
  const userId = user?.id ?? '';

  /**
   * 登录页（未登录）期间用户主动切换过的偏好（WHTEST-2561）：登录成功后叠到该账号的服务端值上
   * 整份写回，作为该账号的个人偏好。只在账号为空时记录、登录成功即消费清空，
   * 不会带给之后登录的别的账号（WHTEST-2562：不同用户不互相继承）。
   */
  const preLoginRef = useRef<Partial<AppearancePrefs> | null>(null);

  const [box, setBox] = useState(() => ({
    owner: userId,
    value: stateOf(firstFrameAppearanceFor(userId, preLoginRef.current, readCache)),
  }));
  if (box.owner !== userId) {
    // 账号变了（登出 / 会话失效 / 换账号）：当帧换成该账号的首帧外观，不让上一个账号的偏好多渲染一帧。
    // 从登录页登录成功时，首帧带上登录页主动切换的那几项（preLoginRef，登录后随服务端读取写回）。
    setBox({ owner: userId, value: stateOf(firstFrameAppearanceFor(userId, preLoginRef.current, readCache)) });
  }
  const state = box.value;
  const stateRef = useRef(state);
  stateRef.current = state;
  const userIdRef = useRef(userId);
  userIdRef.current = userId;

  const patch = useCallback((update: (prev: PrefState) => PrefState) => {
    setBox((prev) => ({ ...prev, value: update(prev.value) }));
  }, []);

  useLayoutEffect(() => {
    applyDocumentPreferences(state, userId);
  }, [state.choice, state.mode, state.menuBarStyle, state.language, state.density, state.dateFormat, userId]);

  /** 服务端读取的代数：换账号 / 账号清理 / 重新读取都会让上一次在途的结果作废。 */
  const loadSeq = useRef(0);
  const [reloadTick, setReloadTick] = useState(0);

  useEffect(
    () =>
      onAccountCleared(() => {
        loadSeq.current += 1;
      }),
    [],
  );

  /**
   * 读取在途期间的本地改动。首帧用的是缓存，服务端的值可能更新（在别的设备上改过）：
   * 读回来后以服务端值为底、把这些改动叠上去再整份写回——用户刚切的那几项算数，没碰的项取服务端的值，
   * 不会因为本机缓存旧就把别处改过的主题 / 语言冲掉。
   */
  const pendingCommitsRef = useRef<Partial<AppearancePrefs>[]>([]);
  const loadingRef = useRef(false);

  useEffect(() => {
    const seq = (loadSeq.current += 1);
    loadingRef.current = false;
    pendingCommitsRef.current = [];
    if (!isAuthenticated || !userId) {
      patch((prev) => (prev.ready ? prev : { ...prev, ready: true }));
      return undefined;
    }
    // 登录页（未登录）期间主动切换过的外观（WHTEST-2561）：登录成功后按这次的选择
    // 叠到该账号的服务端值上再整份写回；随即消费清空，不带给之后登录的别的账号（WHTEST-2562）。
    const carried = preLoginRef.current;
    preLoginRef.current = null;
    if (carried) pendingCommitsRef.current = [carried];
    loadingRef.current = true;
    let alive = true;
    /** 这次读取是否还属于发起它的那个账号（没被换账号 / 重新读取 / 卸载作废）。 */
    const isOwner = () => alive && seq === loadSeq.current && userIdRef.current === userId;
    const markReady = () => patch((prev) => (prev.ready ? prev : { ...prev, ready: true }));
    const settle = () => {
      loadingRef.current = false;
      pendingCommitsRef.current = [];
    };
    void (async () => {
      try {
        const stored = await appearancePrefsApi.get();
        if (!isOwner()) return;
        const pending = pendingCommitsRef.current;
        settle();
        const base = stored ?? cachedAppearanceFor(userId, readCache);
        const next = pending.length > 0 ? { ...base, ...Object.assign({}, ...pending) } : base;
        patch(() => stateOf(next, true));
        // 服务端还没有这个账号的外观偏好（升级后第一次登录 / 新账号）：把本机现成的那一套
        // （升级前显示的全局外观）写上去作为它的个人偏好；读取期间又有本地改动、或登录页带来的
        // 主动选择（carried 也在 pending 里）：叠好的结果再写一次。
        // 写失败都不阻塞界面，下一次改动或下次进入再写。
        if (!stored || pending.length > 0) persistAppearance(next);
      } catch {
        // 读不到（离线 / 存储暂不可用）：保持本地状态静默使用（读取期间的改动已按当时的值写回）。
        if (isOwner()) {
          settle();
          markReady();
        }
      }
    })();
    return () => {
      alive = false;
    };
  }, [isAuthenticated, userId, patch, reloadTick]);

  /** 账号设置保存 / 恢复默认后由 lib/api 派发，宿主重新读一次服务端值对齐。 */
  useEffect(() => {
    let timer: number | undefined;
    const onChange = () => {
      if (timer !== undefined) window.clearTimeout(timer);
      timer = window.setTimeout(() => setReloadTick((value) => value + 1), 120);
    };
    window.addEventListener(PREFERENCES_CHANGED_EVENT, onChange);
    return () => {
      if (timer !== undefined) window.clearTimeout(timer);
      window.removeEventListener(PREFERENCES_CHANGED_EVENT, onChange);
    };
  }, []);

  /** 跟随系统：只在 choice === 'system' 时监听并实时切换。 */
  useEffect(() => {
    if (state.choice !== 'system') return;
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const media = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => {
      patch((prev) =>
        prev.choice === 'system' ? { ...prev, mode: media.matches ? 'dark' : 'light' } : prev,
      );
    };
    media.addEventListener('change', onChange);
    return () => media.removeEventListener('change', onChange);
  }, [state.choice, patch]);

  /**
   * 外观设置里用来即时预览（三态已由页面收敛为两态）：
   * 只改当前生效主题，不改持久化的三态 choice —— 没保存就离开时刷新即恢复。
   */
  const setTheme = useCallback(
    (next: ThemeMode) => {
      patch((prev) => (prev.mode === next ? prev : { ...prev, mode: next }));
    },
    [patch],
  );

  /**
   * 改一项或几项偏好并立即生效，返回整份新偏好。主题没动时保留正在预览的 mode。
   * 服务端的值还在读（首帧用的是缓存）时记下这次改动：读回来后叠到服务端值上再整份写回。
   */
  const commit = useCallback(
    (next: Partial<AppearancePrefs>): AppearancePrefs => {
      const prefs = { ...prefsOf(stateRef.current), ...next };
      if (loadingRef.current) pendingCommitsRef.current.push(next);
      // 登录页（未登录）的主动选择先记下（WHTEST-2561）：登录成功后叠到该账号的服务端值上整份写回。
      if (!userIdRef.current) preLoginRef.current = { ...(preLoginRef.current ?? {}), ...next };
      patch((prev) => ({
        ...prev,
        choice: prefs.theme,
        language: prefs.language,
        density: prefs.density,
        dateFormat: prefs.dateFormat,
        mode: next.theme === undefined ? prev.mode : resolveMode(prefs.theme),
      }));
      return prefs;
    },
    [patch],
  );

  /** 账户菜单 / 命令面板切换明暗：立即生效并写回当前账号（刷新、换设备都保持）。 */
  const setThemeChoice = useCallback(
    (next: ThemeChoice, persist = true) => {
      const prefs = commit({ theme: next });
      if (persist && userIdRef.current) persistAppearance(prefs);
    },
    [commit],
  );

  const toggleTheme = useCallback(
    (persist = true) => {
      setThemeChoice(stateRef.current.mode === 'dark' ? 'light' : 'dark', persist);
    },
    [setThemeChoice],
  );

  const setLanguage = useCallback(
    (nextLanguage: Language, persist = true) => {
      if (stateRef.current.language === nextLanguage) return;
      const prefs = commit({ language: nextLanguage });
      if (persist && userIdRef.current) persistAppearance(prefs);
    },
    [commit],
  );

  const toggleLanguage = useCallback(
    (persist = true) => {
      setLanguage(stateRef.current.language === 'zh' ? 'en' : 'zh', persist);
    },
    [setLanguage],
  );

  const applyAppearancePrefs = useCallback(
    (prefs: AppearancePrefs) => {
      patch((prev) => ({ ...stateOf(prefs, prev.ready) }));
    },
    [patch],
  );

  const token = useCallback(
    (name: keyof typeof WHARTTEST_TOKENS.light) => WHARTTEST_TOKENS[state.mode][name],
    [state.mode],
  );

  const value = useMemo<ThemeContextValue>(
    () => ({
      mode: state.mode,
      choice: state.choice,
      menuBarStyle: state.menuBarStyle,
      language: state.language,
      density: state.density,
      dateFormat: state.dateFormat,
      ready: state.ready,
      toggleTheme,
      toggleLanguage,
      setLanguage,
      setTheme,
      setThemeChoice,
      applyAppearancePrefs,
      refreshPreferences: async () => setReloadTick((tick) => tick + 1),
      token,
    }),
    [
      state.mode,
      state.choice,
      state.menuBarStyle,
      state.language,
      state.density,
      state.dateFormat,
      state.ready,
      toggleTheme,
      toggleLanguage,
      setLanguage,
      setTheme,
      setThemeChoice,
      applyAppearancePrefs,
      token,
    ],
  );

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
}

export function useTheme() {
  return useContext(ThemeContext);
}
