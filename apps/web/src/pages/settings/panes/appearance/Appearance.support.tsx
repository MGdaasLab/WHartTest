/**
 * 外观与语言（账号设置 → 外观与语言分区，契约 settings.appearance@1）的接口封装与格式化工具。
 *
 * 主题 / 语言 / 密度 / 日期格式是当前登录账号的个人偏好，读写都走
 * `GET|PUT /api/v1/me/ui-prefs/appearance`（登录即可，不需要权限点）；恢复默认是把这四项写回默认值，
 * 只动自己的这一份，不再调用（会重置数据目录 / 备份 / 留痕策略的）系统配置重置接口。
 */
import type { Language } from '../../../../host';
import { appearancePrefsApi } from '../../../../host/appearancePrefs.api';
import {
  DATE_FORMAT_VALUES,
  DEFAULT_APPEARANCE,
  type AppearanceDensity,
  type AppearanceLanguage,
  type AppearancePrefs,
  type AppearanceTheme,
} from '../../../../host/appearancePrefs.model';
import { ApiError } from '../../../../lib/api';

export type ThemeChoice = AppearanceTheme;
export type DensityChoice = AppearanceDensity;
export type LanguageChoice = AppearanceLanguage;
export type { AppearancePrefs };

type DateFormatValue = (typeof DATE_FORMAT_VALUES)[number];

/** 选项与错误兜底文案；Record<Language, ...> 保证中英键完全对称。 */
const COPY: Record<
  Language,
  {
    theme: Record<AppearanceTheme, string>;
    density: Record<AppearanceDensity, string>;
    language: Record<AppearanceLanguage, string>;
    dateFormat: Record<DateFormatValue, string>;
    requestFailed: string;
  }
> = {
  zh: {
    theme: { light: '浅色', dark: '深色', system: '跟随系统' },
    density: { comfortable: '舒适', compact: '紧凑' },
    language: { zh: '简体中文', en: 'English' },
    dateFormat: {
      'YYYY-MM-DD': '2026-11-20',
      'YYYY-MM-DD HH:mm': '2026-11-20 21:42',
      'YYYY/MM/DD HH:mm': '2026/11/20 21:42',
      'DD/MM/YYYY HH:mm': '20/11/2026 21:42',
      'MM/DD/YYYY hh:mm A': '11/20/2026 09:42 PM',
    },
    requestFailed: '请求失败',
  },
  en: {
    theme: { light: 'Light', dark: 'Dark', system: 'System' },
    density: { comfortable: 'Comfortable', compact: 'Compact' },
    language: { zh: 'Chinese (Simplified)', en: 'English' },
    dateFormat: {
      'YYYY-MM-DD': '2026-11-20',
      'YYYY-MM-DD HH:mm': '2026-11-20 21:42',
      'YYYY/MM/DD HH:mm': '2026/11/20 21:42',
      'DD/MM/YYYY HH:mm': '20/11/2026 21:42',
      'MM/DD/YYYY hh:mm A': '11/20/2026 09:42 PM',
    },
    requestFailed: 'Request failed',
  },
};

export function themeLabel(language: Language, theme: ThemeChoice): string {
  return COPY[language].theme[theme];
}

export function themeOptions(language: Language): { value: ThemeChoice; label: string }[] {
  return (['light', 'dark', 'system'] as const).map((value) => ({
    value,
    label: COPY[language].theme[value],
  }));
}

export function densityOptions(language: Language): { value: DensityChoice; label: string }[] {
  return (['comfortable', 'compact'] as const).map((value) => ({
    value,
    label: COPY[language].density[value],
  }));
}

export function languageOptions(language: Language): { value: LanguageChoice; label: string }[] {
  return (['zh', 'en'] as const).map((value) => ({
    value,
    label: COPY[language].language[value],
  }));
}

export function dateFormatOptions(language: Language): { value: string; label: string }[] {
  return DATE_FORMAT_VALUES.map((value) => ({ value, label: COPY[language].dateFormat[value] }));
}

/** 按格式串渲染时间；支持 YYYY / MM / DD / HH / hh / mm / A。 */
export function formatDateTime(format: string, date: Date = new Date()): string {
  const pad = (value: number) => String(value).padStart(2, '0');
  const hours = date.getHours();
  const hours12 = hours % 12 === 0 ? 12 : hours % 12;
  return format
    .replace(/YYYY/g, String(date.getFullYear()))
    .replace(/MM/g, pad(date.getMonth() + 1))
    .replace(/DD/g, pad(date.getDate()))
    .replace(/HH/g, pad(hours))
    .replace(/hh/g, pad(hours12))
    .replace(/mm/g, pad(date.getMinutes()))
    .replace(/A/g, hours < 12 ? 'AM' : 'PM');
}

export function appearanceErrorMessage(err: unknown, language: Language): string {
  if (err instanceof ApiError) return err.message || `HTTP ${err.status}`;
  if (err instanceof Error) return err.message || COPY[language].requestFailed;
  return COPY[language].requestFailed;
}

export function systemPrefersDark(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
  return window.matchMedia('(prefers-color-scheme: dark)').matches;
}

/** 把三态主题收敛为 ThemeProvider 支持的两态。 */
export function resolveTheme(theme: ThemeChoice): 'light' | 'dark' {
  if (theme === 'system') return systemPrefersDark() ? 'dark' : 'light';
  return theme;
}

/** 当前账号的外观偏好；这个账号还没存过时按默认值展示。 */
export async function loadAppearance(): Promise<AppearancePrefs> {
  return (await appearancePrefsApi.get()) ?? { ...DEFAULT_APPEARANCE };
}

export function saveAppearance(prefs: AppearancePrefs): Promise<AppearancePrefs> {
  return appearancePrefsApi.save(prefs);
}

/** 恢复默认：只把当前账号的主题 / 语言 / 密度 / 日期格式写回默认值。 */
export function resetAppearance(): Promise<AppearancePrefs> {
  return appearancePrefsApi.save({ ...DEFAULT_APPEARANCE });
}
