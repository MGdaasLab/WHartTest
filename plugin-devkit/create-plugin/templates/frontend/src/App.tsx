import { useMemo } from 'react';
import { ConfigProvider, App as AntdApp } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import enUS from 'antd/locale/en_US';
import type { ConfigProviderProps } from 'antd';
import { useHost } from './hooks/useHost';
import { buildAntdTheme } from './theme/antdTheme';
import { ScaffoldExamplePage } from './pages/example/ScaffoldExamplePage';

export default function App() {
  const host = useHost();
  const antdThemeConfig = useMemo(() => buildAntdTheme(host.dark), [host.dark]);
  const antdLocale: ConfigProviderProps['locale'] = host.lang === 'zh' ? zhCN : enUS;

  return (
    <ConfigProvider theme={antdThemeConfig} locale={antdLocale}>
      <AntdApp>
        <ScaffoldExamplePage />
      </AntdApp>
    </ConfigProvider>
  );
}
