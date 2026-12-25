/**
 * 对话「自动停止」原因（零依赖叶子模块）：把助手消息上的 stopReason / stopDetail 解释成
 * 给用户看的一句原因与下一步。
 *
 * 回合因步数到顶 / 模型中途出错 / 超时而没能完整结束时，服务端把这条回复标成 status=stopped，
 * 并带上 stopReason（max_iters | error | timeout）与短数据 stopDetail；用户主动停止与网络断流
 * 同样是「已停止」但不带 stopReason，界面维持原来的「对话已暂停」。
 *
 * stopReason / stopDetail 来自服务端响应，按不可信数据处理：文案只经由这里拼装，detail 先清洗再用。
 */

export type ChatStopReason = 'max_iters' | 'error' | 'timeout';

/** 各原因的文案函数：入参是已清洗的 detail（步数 / 秒数取不到时为空串）。 */
export interface StopReasonLabels {
  /** 步数到顶：detail 为生效的步数上限。 */
  max_iters: (steps: string) => string;
  /** 超时：detail 为回合预算秒数。 */
  timeout: (seconds: string) => string;
  /** 模型中途出错：detail 为错误摘要。 */
  error: (detail: string) => string;
}

/** stopDetail 的默认上限（字符数）；服务端已先压到 300 字符，界面再收紧一档。 */
export const STOP_DETAIL_MAX_CHARS = 200;

/** C0 / C1 控制字符、Bidi 控制与零宽字符：不出现在界面文案里（防控制符与方向欺骗）。 */
const CONTROL_CHARS_RE =
  /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]/g;

/**
 * 步数 / 秒数只认 1–6 位数字的 detail，其余一律按空串处理（不把任意字符串拼进文案）：
 * 步数上限已放大到 100000、回合时长兜底可配到 86400 秒，都在 6 位以内；7 位起超出合法上限，不带入。
 */
const COUNT_RE = /^\d{1,6}$/;

function isChatStopReason(value: unknown): value is ChatStopReason {
  return value === 'max_iters' || value === 'error' || value === 'timeout';
}

/** 只把原始值（字符串 / 数值 / 布尔）转成文本；对象等结构化值不做隐式转换（可能抛错或带出多余内容）。 */
function toDetailText(raw: unknown): string {
  if (typeof raw === 'string') return raw;
  if (typeof raw === 'number' || typeof raw === 'bigint' || typeof raw === 'boolean') return String(raw);
  return '';
}

/** 去控制字符、把连续空白（含换行）压成单个空格，并按字符数截断到 max（不切开代理对）。 */
export function sanitizeStopDetail(raw: unknown, max = STOP_DETAIL_MAX_CHARS): string {
  const text = toDetailText(raw)
    .replace(CONTROL_CHARS_RE, '')
    .split(/\s+/)
    .filter(Boolean)
    .join(' ');
  const limit = Number.isInteger(max) && max >= 0 ? max : STOP_DETAIL_MAX_CHARS;
  return Array.from(text).slice(0, limit).join('');
}

/**
 * 把停止原因解释成一句文案；不是可解释的自动停止（或 reason 为空）时返回 null，调用方回落到默认的暂停提示。
 * max_iters / timeout 的 detail 必须是 1–6 位数字才带入文案，否则按空串（文案省略括号）。
 */
export function resolveStopReasonText(
  reason: string | null | undefined,
  detail: string | null | undefined,
  labels: StopReasonLabels,
): string | null {
  if (!isChatStopReason(reason)) return null;
  const cleaned = sanitizeStopDetail(detail);
  if (reason === 'error') return labels.error(cleaned);
  const count = COUNT_RE.test(cleaned) ? cleaned : '';
  return reason === 'max_iters' ? labels.max_iters(count) : labels.timeout(count);
}
