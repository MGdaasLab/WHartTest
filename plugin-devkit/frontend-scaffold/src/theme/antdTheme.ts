/**
 * Antd theme reads `theme.json`. The canonical file uses `light` / `dark` presets;
 * a flat `{ token, components }` file is also accepted and shared by both modes.
 */
import { theme as antdTheme, type ThemeConfig } from 'antd';
import importedTheme from './theme.json';

type ThemeConfigFile = Partial<Record<'light' | 'dark', ThemeConfig>> & {
  token?: ThemeConfig['token'];
  components?: ThemeConfig['components'];
};

const antdThemeConfig = importedTheme as ThemeConfigFile;

export function buildAntdTheme(dark: boolean): ThemeConfig {
  const fallback: ThemeConfig = {
    token: antdThemeConfig.token,
    components: antdThemeConfig.components,
  };
  const preset = dark
    ? antdThemeConfig.dark ?? fallback
    : antdThemeConfig.light ?? fallback;

  return {
    ...preset,
    algorithm: dark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
  };
}
