import { useMemo } from 'react';
import { ConfigProvider, App as AntdApp } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import enUS from 'antd/locale/en_US';
import type { ConfigProviderProps } from 'antd';
import { useHost } from './hooks/useHost';
import { EnvsProvider } from './hooks/useEnvs';
import { buildAntdTheme } from './theme/antdTheme';
import { ApiTestingPage } from './pages/api-testing/ApiTestingPage';

export default function App() {
  const host = useHost();
  const antdThemeConfig = useMemo(() => buildAntdTheme(host.dark), [host.dark]);
  const antdLocale: ConfigProviderProps['locale'] = host.lang === 'zh' ? zhCN : enUS;

  return (
    <ConfigProvider theme={antdThemeConfig} locale={antdLocale}>
      <AntdApp>
        <EnvsProvider>
          <ApiTestingPage />
        </EnvsProvider>
      </AntdApp>
    </ConfigProvider>
  );
}
