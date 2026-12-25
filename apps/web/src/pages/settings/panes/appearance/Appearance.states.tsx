/** 外观与语言分区的加载骨架，拆出主文件以满足单文件行数约束。 */
import { useTheme, type Language } from '../../../../host';

const SKELETON_ARIA: Record<Language, string> = {
  zh: '外观设置加载中',
  en: 'Loading appearance settings',
};

export function AppearanceSkeleton() {
  const { language } = useTheme();
  return (
    <div className="ps-rows appr-skeleton" aria-busy="true" aria-label={SKELETON_ARIA[language]}>
      {[0, 1, 2, 3].map((row) => (
        <div className="ps-row" key={row}>
          <span className="skeleton appr-skel-title" />
          <span className="skeleton appr-skel-control" />
        </div>
      ))}
      <div className="ps-row">
        <span className="skeleton appr-skel-title" />
        <span className="skeleton appr-skel-preview ps-row-body" />
      </div>
    </div>
  );
}
