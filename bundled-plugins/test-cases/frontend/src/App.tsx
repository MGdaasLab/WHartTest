import { useMemo } from "react";
import { ConfigProvider, App as AntdApp } from "antd";
import zhCN from "antd/locale/zh_CN";
import enUS from "antd/locale/en_US";
import { useHost } from "./hooks/useHost";
import { buildAntdTheme } from "./theme/antdTheme";
import { TestCasesPage } from "./pages/test-cases/TestCasesPage";
import type { ConfigProviderProps } from "antd";

export default function App() {
  const host = useHost();
  const antdThemeConfig = useMemo(() => buildAntdTheme(host.dark), [host.dark]);
  const antdLocale: ConfigProviderProps["locale"] =
    host.lang === "zh" ? zhCN : enUS;

  return (
    <ConfigProvider theme={antdThemeConfig} locale={antdLocale}>
      <AntdApp>
        <TestCasesPage host={host} />
      </AntdApp>
    </ConfigProvider>
  );
}
