import { useMemo, type ReactNode } from 'react';
import { App as AntdApp, ConfigProvider, theme as antdTheme, type ThemeConfig } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import enUS from 'antd/locale/en_US';
import { useTheme } from './ThemeProvider';
import antdThemeConfig from '../theme/theme.json';

type ThemeConfigFile = Partial<Record<'light' | 'dark', ThemeConfig>> & {
  token?: ThemeConfig['token'];
  components?: ThemeConfig['components'];
};

const themeConfigFile = antdThemeConfig as unknown as ThemeConfigFile;

/**
 * Antd 全局上下文。theme.json 为 light / dark 双档完整配置（顶层 token / components
 * 仅作双档缺失时的兜底）；深色模式继续交给 darkAlgorithm 派生。
 */
export function AntdProvider({ children }: { children: ReactNode }) {
  const { mode, language } = useTheme();
  const locale = language === 'zh' ? zhCN : enUS;
  const theme = useMemo(() => {
    const fallback: ThemeConfig = {
      token: themeConfigFile.token,
      components: themeConfigFile.components,
    };
    const preset =
      mode === 'dark'
        ? themeConfigFile.dark ?? fallback
        : themeConfigFile.light ?? fallback;

    return {
      ...preset,
      algorithm: mode === 'dark' ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
    };
  }, [mode]);

  return (
    <ConfigProvider
      locale={locale}
      theme={theme}
      button={{ autoInsertSpace: false }}
      // 未显式配置 scroll 的表格按内容自然宽度横向滚动，窄容器不压缩列。
      table={{ scroll: { x: 'max-content' } }}
    >
      <AntdApp component={false} message={{ top: 'calc(var(--header-h, 42px) + 16px)' }}>
        {children}
      </AntdApp>
    </ConfigProvider>
  );
}
