/**
 * 执行记录弹窗里单行字段的省略规则（WHTEST-1176，零依赖叶子）：apps/web/tests 直接驱动。
 *
 * 正文（多行结果、错误信息）不裁：完整可读，由记录区域内部滚动。
 * 只有被省略号截断的单行字段才在悬停 / 键盘聚焦时用宿主已有的提示方式（role=tooltip 的原生 Popover
 * 悬浮卡）显示全文——原生 title 键盘聚焦不出来、也带不了样式，只留它做兜底。
 * 「是否截断」以实测为准（滚动宽度大于可见宽度），不按字数猜：中英文宽度差一倍，按字数会漏掉
 * 实际被截断的字段，也会让没被截断的字段多出一个 tab 停靠。
 */

/** 文字是否被省略号截断：滚动宽度大于可见宽度即视为被截断（留 1px 给亚像素舍入）。 */
export function isTextTruncated(scrollWidth: number, clientWidth: number): boolean {
  return scrollWidth > clientWidth + 1;
}
