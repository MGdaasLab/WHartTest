/**
 * 长用户消息默认折叠的判定（零依赖叶子）：完整对话页与快捷对话抽屉共用，apps/web/tests 直接驱动。
 *
 * 场景：插件发起 AI 生成（UI 自动化生成用例、需求拆解、测试用例生成等）时，发给模型的长提示词会作为
 * 一条很长的用户消息出现在对话里，占满整屏。这类消息默认收起，只露前几行，可一键展开 / 收起。
 *
 * 阈值的依据：
 * - 气泡在完整页最宽约 720px，13.5px 字号一行约 50 个汉字；12 行 ≈ 600 字，已经超过输入区可见高度的两倍，
 *   读起来需要滚动气泡本身。
 * - 人手写的消息（含分段、贴一小段日志）通常在 300 字、6 行以内；插件生成的提示词带页面结构 / 需求正文 /
 *   输出要求，实测都在 1000 字、几十行以上。12 行 / 600 字落在两者之间：普通长短的用户消息不会被误折叠，
 *   超过它的才收起，并且始终可以一键展开。
 * - 只看用户消息：助手回复是流式输出的，折叠会让正在生成的内容跳动，所以不参与。
 */

/** 超过这么多行就折叠（按换行符计，空消息不算）。 */
export const LONG_MESSAGE_LINE_THRESHOLD = 12;
/** 单行很长（没有换行）时按字数兜底：超过这么多字符就折叠。 */
export const LONG_MESSAGE_CHAR_THRESHOLD = 600;
/** 折叠时露出的行数（与样式里的 max-height 同步，见 chatMessageFoldPreviewHeightCss）。 */
export const LONG_MESSAGE_PREVIEW_LINES = 6;
/** 插件转交指令（带结构化参数围栏）折叠时只露前 2 行摘要，收起整段参数块。 */
export const HANDOFF_PREVIEW_LINES = 2;
export const HANDOFF_DATA_FENCE_BEGIN = '<<<REQ_HANDOFF_DATA';
export const HANDOFF_DATA_FENCE_END = 'REQ_HANDOFF_DATA>>>';

/** 判断文本是否为插件转交对话的结构化指令消息（含成对参数围栏）。 */
export function isPluginHandoffMessageText(text: string): boolean {
  if (!text) return false;
  const start = text.indexOf(HANDOFF_DATA_FENCE_BEGIN);
  if (start < 0) return false;
  return text.indexOf(HANDOFF_DATA_FENCE_END, start + HANDOFF_DATA_FENCE_BEGIN.length) >= 0;
}

/** 文本的行数（按 CRLF / CR / LF 计；空串为 0 行）。 */
export function countTextLines(text: string): number {
  if (!text) return 0;
  return text.split(/\r\n|\r|\n/).length;
}

/** 这段用户消息是否属于「默认折叠」的长消息（含任意长度的插件转交结构化指令）。 */
export function isLongUserMessageText(text: string): boolean {
  const value = (text || '').trim();
  if (!value) return false;
  if (isPluginHandoffMessageText(value)) return true;
  return (
    countTextLines(value) > LONG_MESSAGE_LINE_THRESHOLD || value.length > LONG_MESSAGE_CHAR_THRESHOLD
  );
}

/** 消息是否默认折叠：只折叠用户消息；流式输出中的消息（助手回复）不受影响。 */
export function shouldFoldMessage(
  message: { role?: string; content?: string },
  streaming?: boolean,
): boolean {
  if (message.role !== 'user') return false;
  if (streaming) return false;
  return isLongUserMessageText(message.content || '');
}
