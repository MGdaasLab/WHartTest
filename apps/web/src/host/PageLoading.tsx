import { Spin } from 'antd';
import { useTheme } from './ThemeProvider';
import { shellCopy } from './i18n';

/** 平台统一的路由 / 页面加载效果，插件加载遮罩复用同一组件与样式。 */
export function PageLoading({ className, label }: { className?: string; label?: string }) {
  const { language } = useTheme();
  const text = label ?? shellCopy(language).loading;
  return (
    <div
      className={['app-boot app-boot--inline', className].filter(Boolean).join(' ')}
      aria-busy="true"
    >
      <div className="app-boot-inner">
        <div className="app-boot-status">
          <Spin className="app-boot-spinner" size="small" aria-label={text} />
          <span>{text}</span>
        </div>
      </div>
    </div>
  );
}
