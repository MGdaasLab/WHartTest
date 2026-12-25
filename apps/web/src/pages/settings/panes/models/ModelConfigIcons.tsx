import React from 'react';

/** 模型配置页图标集：沿用静态基线的 16px 线性图标风格（.ic）。 */
function base(paths: React.ReactNode) {
  return (
    <svg className="ic" viewBox="0 0 16 16" aria-hidden="true">
      {paths}
    </svg>
  );
}

export function ModelConfigPlusIcon() {
  return base(<path d="M8 3v10M3 8h10" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />);
}

export function ModelConfigPlayIcon() {
  return base(<path d="M5.5 3.6v8.8L12.5 8z" fill="currentColor" />);
}

export function ModelConfigEditIcon() {
  return base(
    <>
      <path d="M10.6 2.9 13 5.3 6 12.3 3 13l.7-3z" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
      <path d="M9.4 4.1 11.8 6.5" stroke="currentColor" strokeWidth="1.4" />
    </>,
  );
}

export function ModelConfigCpuIcon() {
  return base(
    <>
      <rect x="3.6" y="3.6" width="8.8" height="8.8" rx="1.6" fill="none" stroke="currentColor" strokeWidth="1.4" />
      <path d="M6.6 1.8v1.8M9.4 1.8v1.8M6.6 12.4v1.8M9.4 12.4v1.8M1.8 6.6h1.8M1.8 9.4h1.8M12.4 6.6h1.8M12.4 9.4h1.8" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" />
    </>,
  );
}

export function ModelConfigTrashIcon() {
  return base(
    <>
      <path d="M3.2 4.6h9.6" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      <path d="M6.4 4.6V3.2h3.2v1.4" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
      <path d="M4.4 4.6l.7 8.2h5.8l.7-8.2" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
      <path d="M6.7 6.8v3.6M9.3 6.8v3.6" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" />
    </>,
  );
}

export function ModelConfigSparkIcon() {
  return base(
    <path
      d="M8 1.8l1.5 4.1 4.2 1.5-4.2 1.5L8 13l-1.5-4.1L2.3 7.4l4.2-1.5z"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinejoin="round"
    />,
  );
}

export function ModelConfigRefreshIcon() {
  return base(
    <>
      <path d="M13 8a5 5 0 1 1-1.7-3.8" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
      <path d="M13.2 2.4v3h-3" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
    </>,
  );
}

export function ModelConfigEyeIcon({ open }: { open: boolean }) {
  return base(
    open ? (
      <>
        <path
          d="M1.8 8s2.4-4 6.2-4 6.2 4 6.2 4-2.4 4-6.2 4-6.2-4-6.2-4Z"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.35"
          strokeLinejoin="round"
        />
        <circle cx="8" cy="8" r="1.9" fill="none" stroke="currentColor" strokeWidth="1.35" />
      </>
    ) : (
      <>
        <path
          d="M2.2 2.2 13.8 13.8M6.5 4.3A6.5 6.5 0 0 1 8 4c3.8 0 6.2 4 6.2 4a11.3 11.3 0 0 1-2.1 2.5M9.5 11.7A6.5 6.5 0 0 1 8 12c-3.8 0-6.2-4-6.2-4a11.5 11.5 0 0 1 2.4-2.8"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.35"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </>
    ),
  );
}
