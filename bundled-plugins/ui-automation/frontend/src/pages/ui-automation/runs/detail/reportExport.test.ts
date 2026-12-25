import { describe, expect, it } from 'vitest';
import type { ReportShotDeps, ThumbPreset } from './reportExport';
import {
  base64Length,
  collectShotRefs,
  composeRunReport,
  fillShotPlaceholders,
  THUMB_PRESETS,
} from './reportExport';
import { HOST_DOWNLOAD_MAX_BYTES } from './trace';

/**
 * HTML 报告截图嵌入的纯逻辑（WHTEST-2238）：每张占位符都要被填上，总体不超宿主 20 MiB 下载上限。
 * 取图 / 编码全部用桩：桩图的体积（字符数）由用例指定，断言的是预算、选档与降级。
 */

const PLACEHOLDER = 'data:image/svg+xml;charset=utf-8,PLACEHOLDER';
const PREFIX = 'data:image/jpeg;base64,';

function shot(id: string, size: number): string {
  return `<figure class="shot"><img src="wht-shot:${id}:${size}" alt="${id}"><figcaption>${id}</figcaption></figure>`;
}

/** 产物 id 形如 art-<序号>。 */
const seqOf = (id: string) => Number(id.split('-')[1]) || 0;
const idOf = (seq: number) => `art-${seq}`;

interface FakeDeps extends ReportShotDeps {
  /** 取过的产物 id（按调用顺序）。 */
  loads: string[];
  /** 每次缩略图编码：[产物 id, 档位宽度]（按调用顺序）。 */
  thumbs: Array<[string, number]>;
}

/**
 * 桩图 data URL：`PREFIX` +（序号 + 1）个 `R` + 体积对应的 `Q`。同体积的原图也各不相同，
 * 缩略图桩凭开头的 `R` 个数反解出是哪个产物。
 */
const stubSource = (seq: number, chars: number) => PREFIX + 'R'.repeat(seq + 1) + 'Q'.repeat(chars);
const stubSeq = (source: string) => (/^R+/.exec(source.slice(PREFIX.length)) || [''])[0].length - 1;

/**
 * 桩：原图 = 骨架占位符里声明的 sizeBytes 对应长度的 base64；缩略图体积默认随档位宽度线性
 * （width × 100 字符），可按产物 / 档位覆盖。
 */
function fakeDeps(
  skeleton: string,
  options: {
    missing?: string[];
    thumbSize?: (id: string, preset: ThumbPreset) => number;
    thumbErrorIds?: string[];
  } = {},
): FakeDeps {
  const declared = new Map(collectShotRefs(skeleton).map((ref) => [ref.artifactId, ref.sizeBytes]));
  const missing = new Set(options.missing || []);
  const errorIds = new Set(options.thumbErrorIds || []);
  const deps: FakeDeps = {
    loads: [],
    thumbs: [],
    async load(artifactId) {
      deps.loads.push(artifactId);
      if (missing.has(artifactId)) return null;
      return stubSource(seqOf(artifactId), base64Length(declared.get(artifactId) || 0));
    },
    async thumb(source, preset) {
      const id = idOf(stubSeq(source));
      deps.thumbs.push([id, preset.width]);
      if (errorIds.has(id)) throw new Error('encode failed');
      const size = options.thumbSize ? options.thumbSize(id, preset) : preset.width * 100;
      return PREFIX + 'T'.repeat(size);
    },
    byteLength: (text) => text.length,
    placeholder: PLACEHOLDER,
  };
  return deps;
}

const originalOf = (seq: number, sizeBytes: number) => stubSource(seq, base64Length(sizeBytes));
const thumbsFor = (deps: FakeDeps, index: number) =>
  deps.thumbs.filter(([id]) => id === idOf(index)).map(([, width]) => width);

describe('collectShotRefs / base64Length', () => {
  it('collectShotRefs：按出现顺序取出去重后的截图引用', () => {
    const skeleton = shot('art-a', 10) + shot('art-b', 20) + shot('art-a', 10);
    expect(collectShotRefs(skeleton)).toEqual([
      { artifactId: 'art-a', sizeBytes: 10 },
      { artifactId: 'art-b', sizeBytes: 20 },
    ]);
  });

  it('collectShotRefs：只认 src="wht-shot:…"，alt / 转义后的同名文本不算', () => {
    const skeleton =
      '<img alt="wht-shot:art-x:1">' +
      '<div title="wht-shot:art-y:2">src=&quot;wht-shot:art-z:3&quot;</div>' +
      shot('art-ok', 4);
    expect(collectShotRefs(skeleton)).toEqual([{ artifactId: 'art-ok', sizeBytes: 4 }]);
  });

  it('base64Length：标准带填充 base64 的字符数', () => {
    expect(base64Length(0)).toBe(0);
    expect(base64Length(1)).toBe(4);
    expect(base64Length(3)).toBe(4);
    expect(base64Length(4)).toBe(8);
    expect(base64Length(550 * 1024)).toBe(4 * Math.ceil((550 * 1024) / 3));
  });
});

describe('composeRunReport（WHTEST-2238：每张截图都进报告）', () => {
  it('没有截图占位符：骨架原样返回，不取任何产物', async () => {
    const skeleton = '<html><body>暂无执行结果。</body></html>';
    const deps = fakeDeps(skeleton);
    const result = await composeRunReport(skeleton, deps);
    expect(result.html).toBe(skeleton);
    expect(result).toMatchObject({ mode: 'none', embedded: 0, unavailable: 0, omitted: 0 });
    expect(deps.loads).toEqual([]);
  });

  it('原图合计装得下：每张占位符换成各自原图，不走缩略图，同一产物只取一次', async () => {
    const skeleton = `<html>${shot('art-1', 300)}${shot('art-2', 600)}${shot('art-1', 300)}</html>`;
    const deps = fakeDeps(skeleton);
    const result = await composeRunReport(skeleton, deps);
    expect(result.mode).toBe('original');
    expect(result.embedded).toBe(2);
    expect(result.html).toContain(`src="${originalOf(1, 300)}" alt="art-1"`);
    expect(result.html).toContain(`src="${originalOf(2, 600)}" alt="art-2"`);
    expect(result.html).not.toContain('wht-shot:');
    expect(result.html).not.toContain(PLACEHOLDER);
    // art-1 被引用两次：两处占位符都换了，但只取回一次。
    expect(deps.loads).toEqual(['art-1', 'art-2']);
    expect(deps.thumbs).toEqual([]);
  });

  it('原图装不下：用样本选定一档缩略图，全部截图都嵌入且总体不超上限', async () => {
    // 每张原图声明 300 KB（base64 40 万字符），100 张共 4000 万字符 > 20 MiB。
    const count = 100;
    const skeleton = Array.from({ length: count }, (_unused, i) => shot(`art-${i}`, 300_000)).join('');
    const deps = fakeDeps(skeleton);
    const result = await composeRunReport(skeleton, deps);
    expect(result.mode).toBe('thumb');
    expect(result.embedded).toBe(count);
    expect(result.unavailable).toBe(0);
    expect(result.omitted).toBe(0);
    expect(result.html).not.toContain('wht-shot:');
    expect(result.html).not.toContain(PLACEHOLDER);
    expect(result.html.length).toBeLessThan(HOST_DOWNLOAD_MAX_BYTES);
    // 960px 档：每张 96000 字符 × 100 × 1.25 = 1200 万，装得下 → 统一用最大一档。
    expect(new Set(deps.thumbs.map(([, width]) => width))).toEqual(new Set([960]));
    // 每张只编一次（选档时抽的那三张另算）。
    expect(thumbsFor(deps, 1)).toEqual([960]);
    expect(thumbsFor(deps, 0).length).toBeGreaterThan(1);
  });

  it('截图更多时自动选更小的一档', async () => {
    const count = 200;
    const skeleton = Array.from({ length: count }, (_unused, i) => shot(`art-${i}`, 300_000)).join('');
    const deps = fakeDeps(skeleton);
    const result = await composeRunReport(skeleton, deps);
    expect(result.embedded).toBe(count);
    // 960px 档：96000 × 200 × 1.25 = 2400 万 > 预算，选档时只拿三个样本试过这一档；
    // 720px 档：72000 × 200 × 1.25 = 1800 万，装得下 → 正式逐张都是 720px 档。
    const sampled = new Set([0, 100, 199]);
    // 960px 档只在选档时编过那三个样本；其余（含正式逐张）全是 720px 档。
    expect(deps.thumbs.filter(([, width]) => width === 960).every(([id]) => sampled.has(seqOf(id)))).toBe(true);
    expect(deps.thumbs.filter(([, width]) => width === 960)).toHaveLength(3);
    expect(new Set(deps.thumbs.filter(([id]) => !sampled.has(seqOf(id))).map(([, width]) => width))).toEqual(new Set([720]));
    expect(thumbsFor(deps, 1)).toEqual([720]);
    expect(result.html.length).toBeLessThan(HOST_DOWNLOAD_MAX_BYTES);
  });

  it('样本偏小、中途预算吃紧：换更小的一档接着编，仍然一张不丢', async () => {
    const count = 100;
    const skeleton = Array.from({ length: count }, (_unused, i) => shot(`art-${i}`, 300_000)).join('');
    // 样本（首 / 中 / 尾）在 960px 档很小，其余在 960px 档每张 50 万字符：编到第 42 张就超预算。
    const sampled = new Set([0, 50, 99]);
    const deps = fakeDeps(skeleton, {
      thumbSize: (id, preset) => {
        if (preset.width !== 960) return preset.width;
        return sampled.has(seqOf(id)) ? 10_000 : 500_000;
      },
    });
    const result = await composeRunReport(skeleton, deps);
    expect(result).toMatchObject({ mode: 'thumb', embedded: count, unavailable: 0, omitted: 0 });
    expect(result.html).not.toContain(PLACEHOLDER);
    expect(result.html.length).toBeLessThan(HOST_DOWNLOAD_MAX_BYTES);
    expect(thumbsFor(deps, 1)).toEqual([960]);
    expect(thumbsFor(deps, 41)).toEqual([960]);
    // 第 42 张在 960px 档放不下 → 当场换 720px 档重编这一张，之后的都沿用 720px 档。
    expect(thumbsFor(deps, 42)).toEqual([960, 720]);
    expect(thumbsFor(deps, 43)).toEqual([720]);
  });

  it('取不到的截图用占位图顶上并计入 unavailable，不影响其它截图', async () => {
    const skeleton = `${shot('art-1', 300)}${shot('art-2', 300)}${shot('art-3', 300)}`;
    const deps = fakeDeps(skeleton, { missing: ['art-2'] });
    const result = await composeRunReport(skeleton, deps);
    expect(result).toMatchObject({ mode: 'original', embedded: 2, unavailable: 1, omitted: 0 });
    expect(result.html).toContain(`src="${PLACEHOLDER}" alt="art-2"`);
    expect(result.html).toContain(`src="${originalOf(3, 300)}" alt="art-3"`);
  });

  it('全部取不到：每张都是占位图', async () => {
    const skeleton = `${shot('art-1', 300)}${shot('art-2', 300)}`;
    const deps = fakeDeps(skeleton, { missing: ['art-1', 'art-2'] });
    const result = await composeRunReport(skeleton, deps);
    expect(result).toMatchObject({ mode: 'none', embedded: 0, unavailable: 2, omitted: 0 });
    expect(result.html).not.toContain('wht-shot:');
  });

  it('缩略图编不出的那一张也用占位图顶上', async () => {
    const skeleton = `${shot('art-0', 30_000_000)}${shot('art-1', 30_000_000)}${shot('art-2', 30_000_000)}`;
    const deps = fakeDeps(skeleton, { thumbErrorIds: ['art-1'] });
    const result = await composeRunReport(skeleton, deps);
    expect(result).toMatchObject({ mode: 'thumb', embedded: 2, unavailable: 1, omitted: 0 });
    expect(result.html).not.toContain('wht-shot:');
    expect(result.html).toContain(`src="${PLACEHOLDER}" alt="art-1"`);
  });

  it('最小一档也放不下：放不下的用占位图顶上并计入 omitted，绝不超上限', async () => {
    // 每张缩略图（无论哪一档）都是 1200 万字符：第一张装得下，第二张在最小一档也放不下。
    const skeleton = `${shot('art-0', 300_000_000)}${shot('art-1', 300_000_000)}`;
    const deps = fakeDeps(skeleton, { thumbSize: () => 12_000_000 });
    const result = await composeRunReport(skeleton, deps);
    expect(result).toMatchObject({ mode: 'thumb', embedded: 1, unavailable: 0, omitted: 1 });
    expect(result.html).toContain(`src="${PREFIX}${'T'.repeat(12_000_000)}" alt="art-0"`);
    expect(result.html).toContain(`src="${PLACEHOLDER}" alt="art-1"`);
    expect(result.html.length).toBeLessThan(HOST_DOWNLOAD_MAX_BYTES);
  });

  it('骨架按 UTF-8 字节数计入预算（不是字符数）', async () => {
    // 骨架 600 万个汉字 = 1800 万字节，只剩约 290 万字节给截图：三张 270 KB 的原图（base64 共 1080 万）
    // 装不下 → 走缩略图。若按字符数误算，预算有 1497 万、原图就装得下了。
    const skeleton =
      `${'中'.repeat(6_000_000)}` +
      `${shot('art-1', 2_700_000)}${shot('art-2', 2_700_000)}${shot('art-3', 2_700_000)}`;
    const deps = fakeDeps(skeleton);
    deps.byteLength = (text) => new TextEncoder().encode(text).byteLength;
    const result = await composeRunReport(skeleton, deps);
    expect(result).toMatchObject({ mode: 'thumb', embedded: 3, unavailable: 0, omitted: 0 });
    expect(deps.byteLength(result.html)).toBeLessThan(HOST_DOWNLOAD_MAX_BYTES);
  });

  it('取图并发有上限（同一时刻最多预取 4 张），且按出现顺序逐张结算', async () => {
    let inFlight = 0;
    let peak = 0;
    const called: string[] = [];
    const count = 20;
    const skeleton = Array.from({ length: count }, (_unused, i) => shot(`art-${i}`, 1000 + i)).join('');
    const deps = fakeDeps(skeleton);
    const baseLoad = deps.load;
    deps.load = async (artifactId) => {
      called.push(artifactId);
      inFlight += 1;
      peak = Math.max(peak, inFlight);
      await new Promise((resolve) => setTimeout(resolve, seqOf(artifactId) % 3));
      inFlight -= 1;
      return baseLoad(artifactId);
    };
    const result = await composeRunReport(skeleton, deps);
    expect(peak).toBeGreaterThan(1);
    expect(peak).toBeLessThanOrEqual(4);
    expect(result.embedded).toBe(count);
    // 取图按出现顺序发起（完成先后不定），每张占位符换的是它自己那张原图。
    expect(called).toEqual(Array.from({ length: count }, (_unused, i) => `art-${i}`));
    expect(result.html).toContain(`src="${originalOf(6, 1006)}" alt="art-6"`);
    expect(result.html).toContain(`src="${originalOf(7, 1007)}" alt="art-7"`);
  });
});

describe('fillShotPlaceholders / THUMB_PRESETS', () => {
  it('按产物 id 替换并保住 src 属性的引号；没有对应结果的用占位图；替换串里的 $ 不被当成特殊模式', () => {
    const skeleton = shot('art-1', 5) + shot('art-2', 5);
    const out = fillShotPlaceholders(
      skeleton,
      new Map([['art-1', 'data:image/jpeg;base64,$&$1']]),
      PLACEHOLDER,
    );
    expect(out).toBe(
      `<figure class="shot"><img src="data:image/jpeg;base64,$&$1" alt="art-1"><figcaption>art-1</figcaption></figure>` +
        `<figure class="shot"><img src="${PLACEHOLDER}" alt="art-2"><figcaption>art-2</figcaption></figure>`,
    );
  });

  it('THUMB_PRESETS 从大到小排列', () => {
    const widths = THUMB_PRESETS.map((preset) => preset.width);
    expect(widths).toEqual([...widths].sort((a, b) => b - a));
  });
});
