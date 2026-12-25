/**
 * LLM 对话页图标集：沿用宿主 16px 线性图标风格（.ic），只画本页用到的形状。
 */
import React from 'react';

function base(paths: React.ReactNode) {
  return (
    <svg className="ic" viewBox="0 0 16 16" aria-hidden="true">
      {paths}
    </svg>
  );
}

export function ChatPlusIcon() {
  return base(<path d="M8 3v10M3 8h10" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />);
}

export function ChatBackIcon() {
  return base(
    <path
      d="M10 3.5 5.5 8 10 12.5"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
    />,
  );
}

export function ChatSearchIcon() {
  return base(
    <>
      <circle cx="7" cy="7" r="4.1" fill="none" stroke="currentColor" strokeWidth="1.5" />
      <path d="m10.2 10.2 3.1 3.1" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    </>,
  );
}

/** 停止生成：圆角方块，尺寸与发送箭头一致（同为 16px .ic 画布）。 */
export function StopIcon() {
  return base(<rect x="3.2" y="3.2" width="9.6" height="9.6" rx="2.2" fill="currentColor" />);
}

export function ChatTrashIcon() {
  return base(
    <>
      <path d="M3.2 4.6h9.6M6.4 4.6V3h3.2v1.6" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      <path d="m4.6 4.6.7 8.1h5.4l.7-8.1" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
    </>,
  );
}

export function ChatPencilIcon() {
  return base(
    <>
      <path d="M10.4 2.9 13 5.5 6.2 12.3 3.2 13l.7-3z" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round" />
      <path d="m9.2 4.1 2.7 2.7" stroke="currentColor" strokeWidth="1.3" />
    </>,
  );
}

export function ChatPinIcon() {
  return base(
    <>
      <path d="M6.1 2.6h3.8l-.6 3.8 1.9 2.4H4.8l1.9-2.4z" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round" />
      <path d="M8 8.8v4.6" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
    </>,
  );
}

export function ChatLayersIcon() {
  return base(
    <>
      <path d="M8 2.4 13.8 5.8 8 9.2 2.2 5.8z" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round" />
      <path d="M2.6 9 8 12.2 13.4 9" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round" />
    </>,
  );
}

export function ChatXIcon() {
  return base(<path d="M4.2 4.2 11.8 11.8M11.8 4.2 4.2 11.8" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />);
}

export function ChatChevronIcon() {
  return base(<path d="M4.2 6.4 8 10.2 11.8 6.4" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />);
}

/** 会话视图设置：调节滑杆（三横线各带一个滑块，线段在滑块处断开，不依赖填充色）。 */
export function ChatSlidersIcon() {
  return base(
    <>
      <path
        d="M2.5 4.5h5.9M12 4.5h1.5M2.5 8h1.3M7.4 8h6.1M2.5 11.5h4.7M10.8 11.5h2.7"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinecap="round"
      />
      <circle cx="10.2" cy="4.5" r="1.6" fill="none" stroke="currentColor" strokeWidth="1.3" />
      <circle cx="5.6" cy="8" r="1.6" fill="none" stroke="currentColor" strokeWidth="1.3" />
      <circle cx="9" cy="11.5" r="1.6" fill="none" stroke="currentColor" strokeWidth="1.3" />
    </>,
  );
}

export function ChatRefreshIcon() {
  return base(
    <>
      <path d="M13 8a5 5 0 1 1-1.7-3.8" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      <path d="M13.2 2.6v3.1h-3" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
    </>,
  );
}

export function ChatSparkIcon() {
  return base(
    <path
      d="M8 2.4 9.3 6l3.6 1.3-3.6 1.3L8 12.2 6.7 8.6 3.1 7.3 6.7 6z"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.2"
      strokeLinejoin="round"
    />,
  );
}

/** 当前项目显示胶囊：文件夹图标（参考图 [📁 项目名] 语义），16px .ic 画布。 */
export function ChatFolderIcon() {
  return base(
    <path
      d="M2.1 4.2c0-.7.6-1.3 1.3-1.3h2.7l1.4 1.5h5.1c.7 0 1.3.6 1.3 1.3v6.1c0 .7-.6 1.3-1.3 1.3H3.4c-.7 0-1.3-.6-1.3-1.3z"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinejoin="round"
    />,
  );
}

/** 对话已暂停：双竖线暂停符（16px .ic 画布），完整对话页与快捷对话的消息行共用。 */
export function ChatPausedIcon() {
  return base(<path d="M5.5 3.5v9M10.5 3.5v9" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />);
}
