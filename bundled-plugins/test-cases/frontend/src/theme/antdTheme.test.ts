import { describe, expect, it } from 'vitest';
import { theme as antdTheme } from 'antd';
import { buildAntdTheme } from './antdTheme';

/** 回归钉子（theme.json 双档）：dark 档被删/压平会让 darkAlgorithm 落到亮色种子上，
 *  深色模式下弹窗与 antd 组件白底深字。buildAntdTheme 必须按明暗取对应档。 */
describe('buildAntdTheme', () => {
  it('applies the dark preset tokens with the dark algorithm in dark mode', () => {
    const dark = buildAntdTheme(true);
    expect(dark.token?.colorTextBase).toBe('#e9eaed');
    expect(dark.algorithm).toBe(antdTheme.darkAlgorithm);
  });

  it('applies the light tokens with the default algorithm in light mode', () => {
    const light = buildAntdTheme(false);
    expect(light.token?.colorTextBase).toBe('#1d2129');
    expect(light.algorithm).toBe(antdTheme.defaultAlgorithm);
  });
});