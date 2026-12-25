/**
 * 文本扫光（dsh TextShimmer 口径的移植）：active 时在原文本上方叠一层同文本的高亮副本，
 * 用斜向 mask 从左扫到右（steps(48) 带步进感）。运行中的行（思考行标题 / 工具行 / 过程稿摘要头）
 * 用它替代转圈 spinner 表达「还在跑」。
 * children 会被渲染两份（本体 + 扫光副本），只能传纯展示内容（文本与装饰 span），
 * 不能传按钮 / 输入框等可交互元素；行内装饰点用 data-shimmer-decoration 标记，
 * 扫光副本里它会跟随高亮色。减弱动效偏好下整层副本隐藏。
 */
import { memo, type ReactNode } from 'react';
import './ChatShimmer.css';

export interface ChatShimmerProps {
  /** 是否播放扫光；false 时只渲染本体文本（不挂副本，零开销）。 */
  active?: boolean;
  /** 挂在根 span 上的布局类（flex 子项的伸缩、收缩等都由调用方声明）。 */
  className?: string;
  children: ReactNode;
}

export const ChatShimmer = memo(function ChatShimmer({
  active = false,
  className,
  children,
}: ChatShimmerProps) {
  return (
    <span className={`chat-shimmer${active ? ' is-active' : ''}${className ? ` ${className}` : ''}`}>
      <span className="chat-shimmer-content">{children}</span>
      {active ? (
        <span className="chat-shimmer-decoration" aria-hidden="true">
          <span className="chat-shimmer-sweep">
            <span className="chat-shimmer-content chat-shimmer-highlight">{children}</span>
          </span>
        </span>
      ) : null}
    </span>
  );
});
