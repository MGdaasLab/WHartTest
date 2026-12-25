/**
 * HTML 执行报告的截图嵌入（WHTEST-2238）。
 *
 * worker 的 `exports/run` 只回报告骨架：它受 T1 单帧预算约束，截图一律以
 * `src="wht-shot:<artifactId>:<sizeBytes>"` 占位。旧实现把图片字节塞在骨架里、整份报告的全部截图
 * 共用 340 KB 预算，超出即丢，所以导出的报告「部分执行无截图」。这里把每一张都填上：
 * - 原图合计装得下宿主 host.download 的 20 MiB 上限 → 直接嵌原图；
 * - 装不下 → 先用几张样本选定一档缩略图参数（统一清晰度），再逐张编码；中途预算吃紧就换更小
 *   的一档接着编（宁可后段清晰度低，也不丢图）；
 * - 取不到 / 编不出 / 最小一档也放不下的那一张用占位图顶上：不留断图，也不静默消失。
 *
 * 本文件零 DOM 依赖（取图与编码经 deps 注入，便于单测），DOM 实现在 reportExportDom.ts。
 */
import { HOST_DOWNLOAD_MAX_BYTES } from './trace';

/** 缩略图档位：从大到小；报告里截图最高显示 220px，960px 宽已够 2 倍屏。 */
export interface ThumbPreset {
  width: number;
  quality: number;
}

export const THUMB_PRESETS: readonly ThumbPreset[] = [
  { width: 960, quality: 0.78 },
  { width: 720, quality: 0.7 },
  { width: 480, quality: 0.62 },
  { width: 320, quality: 0.55 },
];

export interface ReportShotRef {
  artifactId: string;
  sizeBytes: number;
}

export interface ReportShotDeps {
  /** 取一张截图的原图 data URL；取不到回 null（不抛）。 */
  load(artifactId: string): Promise<string | null>;
  /** 把原图缩成 JPEG 缩略图的 data URL；编不出抛错。 */
  thumb(sourceDataUrl: string, preset: ThumbPreset): Promise<string>;
  /** 文本的 UTF-8 字节数（下载上限按字节计）。 */
  byteLength(text: string): number;
  /** 取不到 / 嵌不进时顶上的占位图 data URL（文案已按语言给好）。 */
  placeholder: string;
}

export interface ComposeReportResult {
  html: string;
  /** 原图 / 缩略图 / 没有截图。 */
  mode: 'original' | 'thumb' | 'none';
  /** 成功嵌入的张数。 */
  embedded: number;
  /** 取不到或编不出、被占位图顶替的张数。 */
  unavailable: number;
  /** 预算用尽、被占位图顶替的张数。 */
  omitted: number;
}

/** 预算留量：data URL 是 ASCII、骨架按 UTF-8 精确计字节，留一点只为不贴着宿主上限。 */
const REPORT_SAFETY_BYTES = 16 * 1024;
/** 原图 data URL 前缀的上界（`data:image/jpeg;base64,`）。 */
const DATA_URL_PREFIX_MAX = 23;
/** 选档样本数（首 / 中 / 尾）与样本外推的安全系数。 */
const SAMPLE_COUNT = 3;
const SAMPLE_SAFETY = 1.25;
/** 取图并发：T1 侧同一插件串行，这里只是把桥往返叠起来。 */
const LOAD_AHEAD = 4;

/** 与 worker `script_export.shot_placeholder` 同一形状：`src="wht-shot:<artifactId>:<sizeBytes>"`。 */
const SHOT_SRC_PATTERN = /src="wht-shot:([^":]+):(\d+)"/g;

/** 标准带填充 base64 的字符数（截图产物恒 ≤ 550 KB，artifacts/get 一次回全量）。 */
export function base64Length(sizeBytes: number): number {
  return 4 * Math.ceil(Math.max(0, sizeBytes) / 3);
}

/** 骨架里引用到的截图（去重、按出现顺序）。 */
export function collectShotRefs(skeleton: string): ReportShotRef[] {
  const refs: ReportShotRef[] = [];
  const seen = new Set<string>();
  for (const match of skeleton.matchAll(SHOT_SRC_PATTERN)) {
    const artifactId = match[1];
    if (seen.has(artifactId)) continue;
    seen.add(artifactId);
    refs.push({ artifactId, sizeBytes: Number(match[2]) || 0 });
  }
  return refs;
}

/** 把骨架里的占位符换成各自的 data URL；没有对应结果的用占位图。 */
export function fillShotPlaceholders(
  skeleton: string,
  srcById: ReadonlyMap<string, string>,
  placeholder: string,
): string {
  // 整个 `src="…"` 属性值都在匹配里，替换时要连引号一起补回；用函数替换，data URL 不会被当成 $ 模式。
  return skeleton.replace(
    SHOT_SRC_PATTERN,
    (_match, artifactId: string) => `src="${srcById.get(artifactId) || placeholder}"`,
  );
}

function sampleIndices(count: number): number[] {
  if (count <= SAMPLE_COUNT) return Array.from({ length: count }, (_unused, index) => index);
  const step = (count - 1) / (SAMPLE_COUNT - 1);
  return Array.from({ length: SAMPLE_COUNT }, (_unused, index) => Math.round(index * step));
}

/** 用样本实测各档体积，取「最坏样本 × 张数 × 安全系数」装得下的最大一档。 */
async function pickStartTier(refs: ReportShotRef[], budget: number, deps: ReportShotDeps): Promise<number> {
  const last = THUMB_PRESETS.length - 1;
  for (let tier = 0; tier < last; tier += 1) {
    let worst = 0;
    for (const index of sampleIndices(refs.length)) {
      const shot = await deps.load(refs[index].artifactId);
      if (!shot) continue;
      try {
        worst = Math.max(worst, (await deps.thumb(shot, THUMB_PRESETS[tier])).length);
      } catch {
        // 编不出的样本不计体积：正式逐张时它同样会落到占位图。
      }
    }
    if (worst * refs.length * SAMPLE_SAFETY <= budget) return tier;
  }
  return last;
}

export async function composeRunReport(skeleton: string, deps: ReportShotDeps): Promise<ComposeReportResult> {
  const refs = collectShotRefs(skeleton);
  if (refs.length === 0) return { html: skeleton, mode: 'none', embedded: 0, unavailable: 0, omitted: 0 };

  const budget = HOST_DOWNLOAD_MAX_BYTES - deps.byteLength(skeleton) - REPORT_SAFETY_BYTES;
  const originalsTotal = refs.reduce(
    (sum, ref) => sum + base64Length(ref.sizeBytes) + DATA_URL_PREFIX_MAX,
    0,
  );
  // tier：-1 = 嵌原图；≥ 0 = THUMB_PRESETS 下标。只会往下走，所以同一份报告里的缩略图尺寸一致。
  let tier = originalsTotal <= budget ? -1 : await pickStartTier(refs, budget, deps);

  const srcById = new Map<string, string>();
  let used = 0;
  let embedded = 0;
  let unavailable = 0;
  let omitted = 0;
  let thumbUsed = false;
  const window: Promise<string | null>[] = [];
  let next = 0;
  for (const ref of refs) {
    while (window.length < LOAD_AHEAD && next < refs.length) {
      window.push(deps.load(refs[next].artifactId));
      next += 1;
    }
    const pending = window.shift();
    const shot = pending ? await pending : null;
    let src = '';
    let tooLarge = false;
    if (shot) {
      for (;;) {
        try {
          src = tier < 0 ? shot : await deps.thumb(shot, THUMB_PRESETS[tier]);
        } catch {
          src = '';
          break;
        }
        if (used + src.length <= budget) break;
        src = '';
        if (tier >= THUMB_PRESETS.length - 1) {
          tooLarge = true;
          break;
        }
        tier += 1;
      }
    }
    if (!src) {
      srcById.set(ref.artifactId, deps.placeholder);
      if (tooLarge) omitted += 1;
      else unavailable += 1;
      continue;
    }
    used += src.length;
    embedded += 1;
    if (tier >= 0) thumbUsed = true;
    srcById.set(ref.artifactId, src);
  }
  return {
    html: fillShotPlaceholders(skeleton, srcById, deps.placeholder),
    mode: embedded === 0 ? 'none' : thumbUsed ? 'thumb' : 'original',
    embedded,
    unavailable,
    omitted,
  };
}
