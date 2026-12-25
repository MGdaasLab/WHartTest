import type { Language } from '../../../../host';
import type { DensityChoice, LanguageChoice, ThemeChoice } from './Appearance.support';
import { formatDateTime, themeLabel } from './Appearance.support';
import './Appearance.preview.css';

interface AppearancePreviewProps {
  theme: ThemeChoice;
  density: DensityChoice;
  language: LanguageChoice;
  dateFormat: string;
}

interface PreviewCopy {
  aria: string;
  window: string;
  title: string;
  tag: string;
  updated: string;
  nav: string[];
  rows: string[];
}

/** 预览本身演示「所选语言」的效果，因此按草稿语言取词（非当前界面语言）。 */
const COPY: Record<Language, PreviewCopy> = {
  zh: {
    aria: '外观与语言实时预览',
    window: 'WHartTest · 平台层',
    title: '平台门户',
    tag: '本周',
    updated: '更新时间',
    nav: ['平台门户', '项目管理', '插件市场'],
    rows: ['支付网关回归', '用户中心 2.0', '电商平台自动化'],
  },
  en: {
    aria: 'Appearance and language live preview',
    window: 'WHartTest · Platform',
    title: 'Platform portal',
    tag: 'This week',
    updated: 'Updated',
    nav: ['Platform', 'Projects', 'Marketplace'],
    rows: ['Payment gateway regression', 'User center 2.0', 'E-commerce automation'],
  },
};

const SAMPLES = [
  new Date(2026, 10, 20, 21, 42),
  new Date(2026, 10, 18, 9, 5),
  new Date(2026, 10, 15, 14, 30),
  new Date(2026, 10, 12, 8, 0),
];

/**
 * 左侧实时预览：密度、语言与日期格式只影响预览本身（保存前先看效果）；
 * 主题由 ThemeProvider 立即作用到整页，预览随页面一起切换。
 */
export function AppearancePreview({
  theme,
  density,
  language,
  dateFormat,
}: AppearancePreviewProps) {
  const previewLanguage: Language = language;
  const copy = COPY[previewLanguage];

  return (
    <div
      className={`appr-pv is-menu-compact${density === 'compact' ? ' is-compact' : ''}`}
      data-preview-theme={theme}
      role="img"
      aria-label={copy.aria}
    >
      <div className="appr-pv-chrome">
        <span className="appr-pv-dot appr-pv-dot--red" />
        <span className="appr-pv-dot appr-pv-dot--yellow" />
        <span className="appr-pv-dot appr-pv-dot--green" />
        <span className="appr-pv-window">{copy.window}</span>
        <span className="appr-pv-chip">{themeLabel(previewLanguage, theme)}</span>
      </div>

      <div className="appr-pv-body">
        <nav className="appr-pv-nav" aria-hidden="true">
          <span className="appr-pv-brand">WH</span>
          {copy.nav.map((label, index) => (
            <span
              key={label}
              className={index === 0 ? 'appr-pv-nav-item is-active' : 'appr-pv-nav-item'}
            >
              <span className="appr-pv-nav-ico" />
            </span>
          ))}
        </nav>

        <div className="appr-pv-main">
          <div className="appr-pv-head">
            <span className="appr-pv-title">{copy.title}</span>
            <span className="appr-pv-tag">{copy.tag}</span>
          </div>
          <div className="appr-pv-sub">
            {copy.updated} {formatDateTime(dateFormat, SAMPLES[0])}
          </div>
          <div className="appr-pv-rows">
            {copy.rows.map((row, index) => (
              <div className="appr-pv-row" key={row}>
                <span className="appr-pv-avatar" />
                <span className="appr-pv-rowcopy">
                  <span className="appr-pv-rowname">{row}</span>
                  <span className="appr-pv-rowmeta">
                    {formatDateTime(dateFormat, SAMPLES[index + 1])}
                  </span>
                </span>
                <span className={index === 0 ? 'appr-pv-status is-ok' : 'appr-pv-status'} />
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
