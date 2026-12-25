import type { IconId } from './Dashboard.types';

export function BadgeIcon({ id }: { id: IconId }) {
  const props = {
    className: 'ap-badge-ic',
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: '1.85',
    strokeLinecap: 'round' as const,
    strokeLinejoin: 'round' as const,
    'aria-hidden': true,
  };
  switch (id) {
    case 'tokens':
      return (
        <svg {...props}>
          <ellipse cx="12" cy="6.5" rx="7" ry="3" />
          <path d="M5 6.5v5c0 1.66 3.13 3 7 3s7-1.34 7-3v-5" />
          <path d="M5 11.5v5c0 1.66 3.13 3 7 3s7-1.34 7-3v-5" />
        </svg>
      );
    case 'aiCalls':
      return (
        <svg {...props}>
          <path d="m12 3 2 5 5 2-5 2-2 5-2-5-5-2 5-2z" />
          <path d="M18.5 15.5 19.5 18l2.5 1-2.5 1-1 2.5-1-2.5-2.5-1 2.5-1z" />
        </svg>
      );
    case 'toolCalls':
      return (
        <svg {...props}>
          <path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.1-3.1a5 5 0 0 1-6.8 6.8l-6.9 6.9a2 2 0 1 1-2.8-2.8l6.9-6.9a5 5 0 0 1 6.8-6.8z" />
        </svg>
      );
    case 'workspace':
      return (
        <svg {...props}>
          <rect x="3.5" y="3.5" width="7" height="7" rx="1.8" />
          <rect x="13.5" y="3.5" width="7" height="7" rx="1.8" />
          <rect x="3.5" y="13.5" width="7" height="7" rx="1.8" />
          <rect x="13.5" y="13.5" width="7" height="7" rx="1.8" />
        </svg>
      );
    case 'mcp':
      return (
        <svg {...props}>
          <circle cx="12" cy="12" r="2.5" />
          <circle cx="5" cy="5" r="2" />
          <circle cx="19" cy="5" r="2" />
          <circle cx="5" cy="19" r="2" />
          <circle cx="19" cy="19" r="2" />
          <path d="m6.5 6.5 3.5 3.5M17.5 6.5 14 10M6.5 17.5 10 14M17.5 17.5 14 14" />
        </svg>
      );
    case 'skills':
      return (
        <svg {...props}>
          <path d="m12 3 2.1 5.1 5.4.5-4.1 3.6 1.2 5.3-4.6-2.8-4.6 2.8 1.2-5.3L4.5 8.6l5.4-.5z" />
        </svg>
      );
    case 'plugins':
      return (
        <svg {...props}>
          <path d="m12 3 8 4.5v9L12 21l-8-4.5v-9z" />
          <path d="m4 7.5 8 4.5 8-4.5M12 12v9" />
        </svg>
      );
    case 'nodes':
      return (
        <svg {...props}>
          <rect x="3" y="4" width="18" height="12" rx="2" />
          <path d="M8 20h8M12 16v4" />
          <path d="m8 9 2.5 2L8 13M13 13h3" />
        </svg>
      );
    case 'notifications':
      return (
        <svg {...props}>
          <path d="M6 9.5a6 6 0 0 1 12 0c0 4.6 1.8 5.9 1.8 5.9H4.2S6 14.1 6 9.5" />
          <path d="M10.3 19a1.9 1.9 0 0 0 3.4 0" />
        </svg>
      );
    case 'oplogs':
      return (
        <svg {...props}>
          <rect x="4" y="4" width="16" height="16" rx="2" />
          <path d="M8 9h8M8 12.5h8M8 16h5" />
        </svg>
      );
    case 'sops':
      return (
        <svg {...props}>
          <rect x="3.5" y="4" width="6" height="5" rx="1.2" />
          <rect x="14.5" y="4" width="6" height="5" rx="1.2" />
          <rect x="9" y="15" width="6" height="5" rx="1.2" />
          <path d="M9.5 6.5h5M6.5 9v3a2 2 0 0 0 2 2H12v1M17.5 9v3a2 2 0 0 1-2 2H12" />
        </svg>
      );
  }
}

