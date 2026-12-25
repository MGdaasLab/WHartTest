/**
 * 长用户消息默认折叠：完整对话页（ChatPage.messages）与快捷对话抽屉（QuickChatWidget.messages）共用。
 * 判定在零依赖叶子 chatMessageFold.ts；折叠状态按消息记在本页（每个消息各一份组件状态），
 * 刷新后仍默认收起。气泡本身沿用宿主已有的气泡类，这里只包一层并加「展开 / 收起」。
 * 复制按钮在气泡之外，复制的仍是完整内容；流式输出中的助手回复不走这里。
 */
import { useId, useState } from 'react';
import { useTheme, type Language } from '../../host/ThemeProvider';
import { isPluginHandoffMessageText, shouldFoldMessage } from './chatMessageFold';
import './ChatPage.foldableText.css';

const FOLD_TEXT: Record<Language, { expand: string; collapse: string }> = {
  zh: { expand: '展开', collapse: '收起' },
  en: { expand: 'Expand', collapse: 'Collapse' },
};

export function ChatFoldableUserText({
  text,
  bubbleClassName,
  wrapClassName = '',
}: {
  text: string;
  /** 宿主自己的用户气泡类（完整页 msg-bubble / 快捷对话 qc-msg-bubble）。 */
  bubbleClassName: string;
  /** 折叠容器上追加的宿主类（例如快捷对话限定气泡宽度）。 */
  wrapClassName?: string;
}) {
  const { language } = useTheme();
  const [expanded, setExpanded] = useState(false);
  const textId = useId();
  const foldable = shouldFoldMessage({ role: 'user', content: text });
  const handoff = foldable && isPluginHandoffMessageText(text);
  const t = FOLD_TEXT[language] ?? FOLD_TEXT.zh;
  // 可折叠才有状态类；不可折叠的普通消息只多一层容器，外观与原来完全一致。
  const wrapClass =
    'chat-fold' +
    (foldable ? (expanded ? ' is-expanded' : ' is-folded') + ' is-foldable' : '') +
    (handoff ? ' is-handoff' : '') +
    (wrapClassName ? ' ' + wrapClassName : '');

  return (
    <div className={wrapClass}>
      <div id={textId} className={bubbleClassName + ' chat-fold-text'}>
        {text}
      </div>
      {foldable ? (
        <button
          className="chat-fold-toggle"
          type="button"
          aria-expanded={expanded}
          aria-controls={textId}
          onClick={() => setExpanded((prev) => !prev)}
        >
          {expanded ? t.collapse : t.expand}
        </button>
      ) : null}
    </div>
  );
}
