import { useEffect, useMemo } from 'react';
import { App as AntdApp, ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import enUS from 'antd/locale/en_US';
import type { ConfigProviderProps } from 'antd';
import { UiAppProvider } from './app/context';
import { UiAppShell } from './app/UiAppShell';
import { useHost } from './hooks/useHost';
import { buildAntdTheme } from './theme/antdTheme';

export default function App() {
  const host = useHost();
  const antdThemeConfig = useMemo(() => buildAntdTheme(host.dark), [host.dark]);
  const antdLocale: ConfigProviderProps['locale'] = host.lang === 'zh' ? zhCN : enUS;

  useEffect(() => {
    document.documentElement.lang = host.lang === 'en' ? 'en' : 'zh-CN';
  }, [host.lang]);

  return (
    <ConfigProvider theme={antdThemeConfig} locale={antdLocale}>
      <AntdApp>
        <UiAppProvider>
          <UiAppShell />
        </UiAppProvider>
      </AntdApp>
    </ConfigProvider>
  );
}
