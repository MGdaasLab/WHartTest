import { useEffect, useMemo, useRef } from 'react';
import { renderSafeMarkdown } from '../utils/markdown';
import { loadMediaUrl } from '../../../api';

/**
 * Renders sanitized markdown produced by the legacy whitelist renderer and hydrates
 * embedded plugin-media images through the host bridge (sha256 → object URL).
 */
export function SafeMarkdown({ text }: { text: unknown }) {
  const ref = useRef<HTMLDivElement>(null);
  const html = useMemo(() => renderSafeMarkdown(text), [text]);

  useEffect(() => {
    const root = ref.current;
    if (!root) return;
    let cancelled = false;
    const images = Array.from(root.querySelectorAll<HTMLImageElement>('img[data-media-sha]'));
    for (const img of images) {
      const sha = img.dataset.mediaSha || '';
      if (!sha || img.src) continue;
      void loadMediaUrl(sha)
        .then((url) => {
          if (!cancelled) img.src = url;
        })
        .catch(() => {
          img.alt = img.alt || 'image';
        });
    }
    return () => {
      cancelled = true;
    };
  }, [html]);

  return <div ref={ref} dangerouslySetInnerHTML={{ __html: html }} />;
}
