/** 组织管理面板用到的极简线性图标；尺寸与描边由 theme.css 的 .ic 统一控制。 */
export function SearchIcon() {
  return (
    <svg className="ic" viewBox="0 0 16 16" aria-hidden="true">
      <circle cx="7" cy="7" r="4.2" />
      <path d="M10.3 10.3 13.6 13.6" />
    </svg>
  );
}

export function DownloadIcon() {
  return (
    <svg className="ic" viewBox="0 0 16 16" aria-hidden="true">
      <path d="M8 2.6v7.2" />
      <path d="M5 7.1 8 10.1l3-3" />
      <path d="M3 12.4h10" />
    </svg>
  );
}

export function PlusIcon() {
  return (
    <svg className="ic" viewBox="0 0 16 16" aria-hidden="true">
      <path d="M8 3.4v9.2" />
      <path d="M3.4 8h9.2" />
    </svg>
  );
}

export function RefreshIcon() {
  return (
    <svg className="ic" viewBox="0 0 16 16" aria-hidden="true">
      <path d="M12.8 8a4.8 4.8 0 1 1-1.6-3.6" />
      <path d="M13 3v2.5h-2.5" />
    </svg>
  );
}

export function ChevronIcon() {
  return (
    <svg className="ic" viewBox="0 0 16 16" aria-hidden="true">
      <path d="M9.2 4.6 12.6 8l-3.4 3.4" />
    </svg>
  );
}

export function AlertIcon() {
  return (
    <svg className="ic" viewBox="0 0 16 16" aria-hidden="true">
      <path d="M8 2.8 14 13H2Z" />
      <path d="M8 6.6v3.2" />
      <path d="M8 11.6h.01" />
    </svg>
  );
}
