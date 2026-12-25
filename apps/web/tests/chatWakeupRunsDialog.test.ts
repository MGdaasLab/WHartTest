/**
 * WHTEST-1176 回归：唤醒「执行记录」弹窗里一条记录的正文要完整可读。
 *
 * - 正文（多行结果 / 错误信息）不裁：记录区域在弹窗给定的最大高度内滚动；
 * - 特别长的单行字段省略成一行，悬停 / 键盘聚焦时用宿主已有的提示方式（role=tooltip 的原生 Popover）看全文，
 *   不再只靠原生 title；是否截断以实测为准（不按字数猜），没被截断的字段不多出 tab 停靠；
 * - 截断判定在零依赖叶子 chatEllipsis.ts，直接驱动；组件按本目录惯例对源码与样式做守卫。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { isTextTruncated } from '../src/pages/chat/chatEllipsis.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (relPath: string): string => fs.readFileSync(path.join(webSrc, relPath), 'utf8');

/** 取出单条 CSS 规则的声明块（从选择器到第一个右花括号）。 */
function cssRule(source: string, selector: string): string {
  const start = source.indexOf(selector + ' {');
  assert.ok(start >= 0, 'css rule must exist: ' + selector);
  return source.slice(start, source.indexOf('}', start) + 1);
}

test('WHTEST-1176：文字是否被截断以实测为准（滚动宽度 vs 可见宽度），留 1px 给亚像素舍入', () => {
  assert.equal(isTextTruncated(120, 120), false);
  // 亚像素舍入误差不算截断。
  assert.equal(isTextTruncated(121, 120), false);
  assert.equal(isTextTruncated(122, 120), true);
  assert.equal(isTextTruncated(360, 120), true);
});

test('WHTEST-1176：执行记录正文不再做行数截断，记录区域在弹窗内滚动', () => {
  const css = read('pages/chat/ChatPage.context.css');
  const body = cssRule(css, '.chat-wk-run-body');
  // 上一版把正文夹成 4 行省略号，只能靠原生 title 看全文——这是缺陷现场，不得回归。
  assert.doesNotMatch(body, /-webkit-line-clamp/);
  assert.doesNotMatch(body, /overflow:\s*hidden/);
  assert.doesNotMatch(body, /text-overflow:\s*ellipsis/);
  assert.match(body, /white-space: pre-wrap;/);
  assert.match(body, /overflow-wrap: anywhere;/);

  const err = cssRule(css, '.chat-wk-run-err');
  assert.doesNotMatch(err, /-webkit-line-clamp|-webkit-box/);
  assert.match(err, /white-space: pre-wrap;/);
  assert.match(err, /overflow-wrap: anywhere;/);

  // 对话框给定最大高度：记录区域自己滚动，滚动到末尾不链式带动外层。
  const runs = cssRule(css, '.chat-wk-runs');
  assert.match(runs, /max-height: 58vh;/);
  assert.match(runs, /overflow: auto;/);
  assert.match(runs, /overscroll-behavior: contain;/);
});

test('WHTEST-1176：长单行字段用省略号 + role=tooltip 的悬浮卡看全文，不只剩原生 title', () => {
  const dialog = read('pages/chat/ChatPage.wakeupDialog.tsx');
  // 正文不再挂 title：全文就在弹窗里，滚动可读。
  assert.doesNotMatch(dialog, /title=\{run\.summary\}/);
  assert.match(dialog, /<div className="chat-wk-run-body">\{run\.summary\}<\/div>/);
  // 触发来源是单行字段：交给 ChatEllipsisText。
  assert.match(dialog, /import \{ ChatEllipsisText \} from '\.\/ChatPage\.ellipsisText';/);
  assert.match(
    dialog,
    /<ChatEllipsisText className="chat-wk-run-src" text=\{run\.triggerSource \|\| run\.triggerType\} \/>/,
  );
  assert.doesNotMatch(dialog, /<span className="chat-wk-run-src">/);

  const tip = read('pages/chat/ChatPage.ellipsisText.tsx');
  // 提示卡是 role=tooltip 的原生 Popover（与轮次导轨的悬停预览同一做法），键盘聚焦也能唤出。
  assert.match(tip, /role="tooltip"/);
  assert.match(tip, /popover: 'hint'/);
  assert.match(tip, /onFocus=\{show\}/);
  assert.match(tip, /onBlur=\{hide\}/);
  assert.match(tip, /aria-describedby=\{open \? tipId : undefined\}/);
  // 是否截断以实测为准（滚动宽度 vs 可见宽度），容器宽度变化时重测；不按字数猜。
  assert.match(tip, /setTruncated\(isTextTruncated\(anchor\.scrollWidth, anchor\.clientWidth\)\)/);
  assert.match(tip, /new ResizeObserver\(measure\)/);
  // 只有真的被截断的字段才进入 tab 顺序、才挂原生 title 兜底、才弹提示。
  assert.match(tip, /tabIndex=\{truncated \? 0 : undefined\}/);
  assert.match(tip, /title=\{truncated \? text : undefined\}/);
  assert.match(tip, /if \(!truncated\) return;/);
  // Esc 先收起提示卡、不连带关掉外层弹窗（hint 型 Popover 自己不响应 Esc）。
  assert.match(tip, /window\.addEventListener\('keydown', onKey, true\);/);
  assert.match(tip, /event\.preventDefault\(\);\s*event\.stopPropagation\(\);\s*hide\(\);/);
  assert.doesNotMatch(tip, /ELLIPSIS_SINGLE_LINE_MAX_CHARS|isOverlongSingleLine/);

  const css = read('pages/chat/ChatPage.context.css');
  const ellipsis = cssRule(css, '.chat-ellipsis');
  assert.match(ellipsis, /text-overflow: ellipsis;/);
  assert.match(ellipsis, /white-space: nowrap;/);
  const tipRule = cssRule(css, '.chat-ellipsis-tip');
  assert.match(tipRule, /white-space: pre-wrap;/);
  assert.doesNotMatch(tipRule + ellipsis, /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/, '省略与提示卡样式只用 Token');
  assert.doesNotMatch(tipRule, /--wt-|--brand-/, 'no design-package tokens');
});
