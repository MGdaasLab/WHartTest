import type { SlotItem } from '@wharttest/ui-plugin-sdk';

/**
 * 旧的 6 个调色板键，只为兼容既有插件而保留，不是宿主真正的主题（宿主的主题在 `apps/web/src/styles/_theme.scss`）。
 * 推给插件时这 6 个键名都还在，但值取的是对应设计变量的实时值（`--primary-6` 即 `--accent`、`--bg-workspace` 即 `--bg`、
 * `--text-1` 即 `--text`、`--text-2` 即 `--text-secondary`，`--surface` / `--border` 与设计变量同名；对照表在
 * `apps/web/src/host/PluginIframe.tsx` 的 `LEGACY_PLUGIN_THEME_KEYS`），只有读不到样式时才回落到这里的镜像值。
 * 回落表与 _theme.scss 现行值同步（2026-12-08 D19，WHTEST-1025）：改 _theme.scss 对应 Token 时必须同步本表。
 * 新代码请直接用 _theme.scss 的设计变量名。
 */
export const WHARTTEST_TOKENS = {
  light: {
    '--primary-6': '#00aaf7',
    '--bg-workspace': '#f5f7fa',
    '--surface': '#ffffff',
    '--border': '#e6e9ee',
    '--text-1': '#1d2129',
    '--text-2': '#4e5969',
  },
  dark: {
    '--primary-6': '#00aaf7',
    '--bg-workspace': '#0b0c0e',
    '--surface': '#111215',
    '--border': 'rgba(255, 255, 255, 0.09)',
    '--text-1': '#e9eaed',
    '--text-2': '#c2c6cd',
  },
} as const;

/**
 * 推给 T2 插件页面的 _theme.scss 设计变量（变量名清单）。
 *
 * 插件页面在沙箱 iframe 里，读不到宿主的样式表，所以宿主用 `collectPluginThemeTokens()` 从 `<html>` 上读出这些变量的实时值，
 * 经 `theme` 消息推过去；插件按原名引用，颜色就和宿主页面一致。只收 _theme.scss 里确实声明的名字。
 */
export const T2_PLUGIN_THEME_TOKENS = [
  // 底色
  '--bg',
  '--page-bg',
  '--surface',
  '--surface-soft',
  '--surface-muted',
  '--surface-hover',
  '--table-head',
  '--row-hover',
  '--kbd-bg',
  // 边框
  '--border',
  '--border-soft',
  '--border-strong',
  '--card-border',
  '--input-border',
  '--input-bg',
  // 文字（--text-1..5/--text-ph 为根目录《AntDesign.md》现行档位；旧别名保留兼容既有插件）
  '--text',
  '--text-secondary',
  '--text-tertiary',
  '--text-1',
  '--text-2',
  '--text-3',
  '--text-4',
  '--text-5',
  '--text-ph',
  '--text-inverse',
  '--icon-muted',
  // 强调
  '--accent',
  '--accent-hover',
  '--accent-ink',
  '--accent-soft',
  '--accent-rgb',
  '--ring',
  // 主按钮
  '--btn-primary-bg',
  '--btn-primary-hover',
  '--btn-primary-text',
  // 语义色
  '--success',
  '--success-ink',
  '--success-soft',
  '--warning',
  '--warning-ink',
  '--warning-soft',
  '--danger',
  '--danger-soft',
  '--purple',
  '--purple-soft',
  '--cyan',
  '--cyan-soft',
  // 阴影 / 遮罩
  '--shadow-card',
  '--shadow-card-hover',
  '--shadow-pop',
  '--overlay-scrim',
  '--drawer-scrim',
  // 圆角 / 字体
  '--radius',
  '--radius-sm',
  '--radius-xs',
  '--font-ui',
  '--font-mono',
  // 字号 / 行高阶梯（根目录《AntDesign.md》§2；docs/design-specs/TYPOGRAPHY-SPEC.md 是其落库细则附录）
  '--fs-xs',
  '--fs-sm',
  '--fs-md',
  '--fs-lg',
  '--fs-xl',
  '--lh-xs',
  '--lh-sm',
  '--lh-md',
  '--lh-lg',
  '--lh-xl',
  // JSON 语法色
  '--json-key',
  '--json-str',
  '--json-num',
  '--json-bool',
  '--json-null',
] as const;

/**
 * 读出 `T2_PLUGIN_THEME_TOKENS` 里每个变量在 `root`（默认 `<html>`）上的实时值。
 *
 * 读到的是引用替换之后的值（`--accent` 是颜色，不是 `var(--apple-blue)`），随当前主题变化；每次调用都现读，调用方不要缓存。
 * 空值不放进结果；没有 DOM（node 测试环境）或没有 `getComputedStyle` 时返回空对象，不抛错。
 */
export function collectPluginThemeTokens(root?: HTMLElement): Record<string, string> {
  if (typeof document === 'undefined' || typeof getComputedStyle !== 'function') return {};
  const style = getComputedStyle(root ?? document.documentElement);
  const tokens: Record<string, string> = {};
  for (const name of T2_PLUGIN_THEME_TOKENS) {
    const value = style.getPropertyValue(name).trim();
    if (value) tokens[name] = value;
  }
  return tokens;
}

/**
 * Deterministic slot sorting (PLUGIN-ARCHITECTURE §5.4):
 * order ascending -> id lexicographic tie-breaker.
 */
export function sortSlotItems(items: SlotItem[]): SlotItem[] {
  return [...items].sort((a, b) => {
    const orderDiff = (a.order ?? 100) - (b.order ?? 100);
    if (orderDiff !== 0) return orderDiff;
    return a.id.localeCompare(b.id);
  });
}

/**
 * Build safe sandbox attributes for Stage B T2 iframe plugins.
 * Never includes 'allow-same-origin' so the iframe remains an opaque origin with zero host cookies.
 */
export function getT2IframeSandboxAttr(): string {
  return 'allow-scripts';
}
