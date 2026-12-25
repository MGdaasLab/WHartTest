/**
 * 登录页画布共用的颜色工具（零依赖叶子）：从已解析的 CSS Token 取 RGB 分量，
 * 画布绘制不写任何色值字面量，明暗主题随 Token 自动切换。
 */

export interface RgbTuple {
  r: number;
  g: number;
  b: number;
}

/** 解析 `rgb()/rgba()`、`r, g, b` 三元组或 `#hex` 形式的已计算颜色，失败时回退。 */
export function parseCssRgb(raw: string, fallback: RgbTuple): RgbTuple {
  const value = raw.trim();
  if (!value) return fallback;
  const rgbMatch = /^rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)/i.exec(value);
  if (rgbMatch) {
    return {
      r: Math.round(Number(rgbMatch[1])),
      g: Math.round(Number(rgbMatch[2])),
      b: Math.round(Number(rgbMatch[3])),
    };
  }
  const tripleMatch = /^(\d+)\s*,\s*(\d+)\s*,\s*(\d+)$/.exec(value);
  if (tripleMatch) {
    return { r: Number(tripleMatch[1]), g: Number(tripleMatch[2]), b: Number(tripleMatch[3]) };
  }
  const hexMatch = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(value);
  if (hexMatch) {
    const hex = hexMatch[1];
    if (hex.length === 3) {
      return {
        r: parseInt(hex[0] + hex[0], 16),
        g: parseInt(hex[1] + hex[1], 16),
        b: parseInt(hex[2] + hex[2], 16),
      };
    }
    return {
      r: parseInt(hex.slice(0, 2), 16),
      g: parseInt(hex.slice(2, 4), 16),
      b: parseInt(hex.slice(4, 6), 16),
    };
  }
  return fallback;
}

export function rgba(c: RgbTuple, a: number): string {
  return `rgba(${c.r},${c.g},${c.b},${Math.max(0, Math.min(1, a)).toFixed(3)})`;
}
