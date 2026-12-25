/**
 * 快捷对话自定义形象的安全渲染原语：
 * - SVG：经 DOMParser 解析，按严格白名单重建 SVG DOM 节点后用 replaceChildren 挂载，避免 innerHTML mXSS；
 * - HTML/3D：去除外部 CSP 覆盖并以严格隔离策略注入 srcdoc，配合外层 <iframe sandbox="allow-scripts">；
 * - 图片：仅放行 http/https 或 base64 位图/SVG Data URI。
 */

const ALLOWED_SVG_TAGS = new Map<string, string>(
  [
    'svg',
    'g',
    'defs',
    'linearGradient',
    'radialGradient',
    'stop',
    'clipPath',
    'mask',
    'pattern',
    'filter',
    'feGaussianBlur',
    'feDropShadow',
    'feColorMatrix',
    'feMerge',
    'feMergeNode',
    'feOffset',
    'feBlend',
    'feComposite',
    'feFlood',
    'feTurbulence',
    'feDisplacementMap',
    'path',
    'circle',
    'ellipse',
    'rect',
    'polygon',
    'polyline',
    'line',
    'text',
    'tspan',
    'use',
    'symbol',
    'style',
    'animate',
    'animateTransform',
    'animateMotion',
    'mpath',
    'set',
    'title',
    'desc',
  ].map((tag) => [tag.toLowerCase(), tag]),
);

const ALLOWED_SVG_ATTRS = new Set<string>([
  'id',
  'class',
  'style',
  'viewbox',
  'width',
  'height',
  'preserveaspectratio',
  'xmlns',
  'fill',
  'fill-opacity',
  'fill-rule',
  'stroke',
  'stroke-width',
  'stroke-linecap',
  'stroke-linejoin',
  'stroke-dasharray',
  'stroke-dashoffset',
  'stroke-opacity',
  'opacity',
  'transform',
  'transform-origin',
  'd',
  'cx',
  'cy',
  'r',
  'rx',
  'ry',
  'x',
  'y',
  'x1',
  'y1',
  'x2',
  'y2',
  'dx',
  'dy',
  'points',
  'pathlength',
  'offset',
  'stop-color',
  'stop-opacity',
  'gradientunits',
  'gradienttransform',
  'spreadmethod',
  'clip-path',
  'clip-rule',
  'clippathunits',
  'mask',
  'maskunits',
  'patternunits',
  'patterntransform',
  'filter',
  'filterunits',
  'stddeviation',
  'in',
  'in2',
  'result',
  'mode',
  'operator',
  'k1',
  'k2',
  'k3',
  'k4',
  'values',
  'type',
  'flood-color',
  'flood-opacity',
  'basefrequency',
  'numoctaves',
  'seed',
  'scale',
  'font-family',
  'font-size',
  'font-weight',
  'text-anchor',
  'dominant-baseline',
  'letter-spacing',
  'attributename',
  'attributetype',
  'from',
  'to',
  'by',
  'begin',
  'dur',
  'end',
  'min',
  'max',
  'restart',
  'repeatcount',
  'repeatdur',
  'keytimes',
  'keysplines',
  'calcmode',
  'additive',
  'accumulate',
  'path',
  'rotate',
  'href',
  'xlink:href',
]);

const SVG_NS = 'http://www.w3.org/2000/svg';
const XLINK_NS = 'http://www.w3.org/1999/xlink';

const UNSAFE_CSS_RE = /@import\b|expression\s*\(|(?:javascript|vbscript)\s*:|data\s*:\s*text\/html|url\(\s*["']?\s*(?:https?:|\/\/|data:)/i;
const UNSAFE_ATTR_VAL_RE = /(?:javascript|vbscript)\s*:|data\s*:\s*text\/html|expression\s*\(|url\(\s*["']?\s*(?:https?:|\/\/|data:)/i;
const SAFE_IMAGE_DATA_URL_RE = /^data:image\/(?:png|jpeg|jpg|gif|webp|avif|svg\+xml);base64,[A-Za-z0-9+/=]+$/i;
const HTML_CSP_META_RE = /<\s*meta\b[^>]*http-equiv\s*=\s*["']?content-security-policy["']?[^>]*>/gi;

const SANDBOX_CSP_HEAD = [
  '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; img-src data: blob:; font-src data:; connect-src \'none\';">',
  '<style data-wharttest-sandbox="1">html,body{margin:0;padding:0;width:100%;height:100%;overflow:hidden;color-scheme:light;background:transparent!important;display:flex;align-items:center;justify-content:center;}</style>',
].join('');

function sanitizeSvgElement(source: Element, doc: Document): SVGElement | null {
  const canonical = ALLOWED_SVG_TAGS.get(source.localName.toLowerCase());
  if (!canonical) return null;

  const clean = doc.createElementNS(SVG_NS, canonical);

  if (canonical === 'style') {
    const cssText = source.textContent ?? '';
    if (!cssText.trim() || UNSAFE_CSS_RE.test(cssText)) return null;
    clean.textContent = cssText;
    return clean;
  }

  for (const attr of Array.from(source.attributes)) {
    const lower = attr.name.toLowerCase();
    if (lower.startsWith('on') || !ALLOWED_SVG_ATTRS.has(lower)) continue;
    const val = attr.value;
    if (UNSAFE_ATTR_VAL_RE.test(val)) continue;
    if (lower === 'href' || lower === 'xlink:href') {
      if (!val.trim().startsWith('#')) continue;
      if (lower === 'xlink:href') clean.setAttributeNS(XLINK_NS, 'xlink:href', val.trim());
      else clean.setAttribute('href', val.trim());
      continue;
    }
    clean.setAttribute(attr.name, val);
  }

  for (const child of Array.from(source.childNodes)) {
    if (child.nodeType === Node.TEXT_NODE) {
      if (canonical === 'text' || canonical === 'tspan' || canonical === 'title' || canonical === 'desc') {
        clean.appendChild(doc.createTextNode(child.textContent ?? ''));
      }
      continue;
    }
    if (child.nodeType === Node.ELEMENT_NODE) {
      const cleanedChild = sanitizeSvgElement(child as Element, doc);
      if (cleanedChild) clean.appendChild(cleanedChild);
    }
  }

  return clean;
}

export function sanitizeSvgToNode(raw: string): SVGSVGElement | null {
  const text = (raw || '').trim();
  if (!text || typeof DOMParser === 'undefined' || typeof document === 'undefined') return null;

  try {
    const parsed = new DOMParser().parseFromString(text, 'image/svg+xml');
    if (parsed.querySelector('parsererror')) return null;
    const root = parsed.documentElement;
    if (!root || root.localName.toLowerCase() !== 'svg') return null;

    const clean = sanitizeSvgElement(root, document);
    if (!(clean instanceof SVGSVGElement)) return null;

    if (!clean.getAttribute('viewBox')) {
      const rawW = Number.parseFloat(clean.getAttribute('width') || '');
      const rawH = Number.parseFloat(clean.getAttribute('height') || '');
      const vbW = Number.isFinite(rawW) && rawW > 0 ? rawW : 100;
      const vbH = Number.isFinite(rawH) && rawH > 0 ? rawH : 100;
      clean.setAttribute('viewBox', `0 0 ${vbW} ${vbH}`);
    }
    clean.setAttribute('width', '100%');
    clean.setAttribute('height', '100%');
    if (!clean.getAttribute('preserveAspectRatio')) {
      clean.setAttribute('preserveAspectRatio', 'xMidYMid meet');
    }
    return clean;
  } catch {
    return null;
  }
}

export function buildAvatarSandboxHtml(raw: string): string {
  const stripped = (raw || '').replace(HTML_CSP_META_RE, '').trim();
  if (!stripped) return '';

  if (/<head[\s>]/i.test(stripped)) {
    return stripped.replace(/<head([^>]*)>/i, `<head$1>${SANDBOX_CSP_HEAD}`);
  }
  if (/<html[\s>]/i.test(stripped)) {
    return stripped.replace(/<html([^>]*)>/i, `<html$1><head>${SANDBOX_CSP_HEAD}</head>`);
  }
  return `<!doctype html><html><head><meta charset="utf-8">${SANDBOX_CSP_HEAD}</head><body>${stripped}</body></html>`;
}

export function isSafeAvatarImageUrl(url: string): boolean {
  const trimmed = (url || '').trim();
  if (!trimmed) return false;
  if (SAFE_IMAGE_DATA_URL_RE.test(trimmed)) return true;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:';
  } catch {
    return false;
  }
}
