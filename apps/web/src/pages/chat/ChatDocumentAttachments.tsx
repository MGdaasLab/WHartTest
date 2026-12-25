/**
 * 对话文档附件展示组件（完整对话页 + 快捷对话抽屉共用）：
 * 输入框上方待发送文档条、消息气泡内已发送文档标签。
 */
import { Button } from 'antd';
import { FileText, X } from 'lucide-react';
import type { Language } from '../../host/ThemeProvider';
import type { ChatDocumentAttachment } from './ChatPage.types';
import { CHAT_DOCUMENT_COPY } from './ChatDocumentAttachments.validation';
import './ChatDocumentAttachments.css';

export function ChatComposerDocumentStrip({
  documents,
  disabled,
  language,
  onRemove,
}: {
  documents: ChatDocumentAttachment[];
  disabled?: boolean;
  language: Language;
  onRemove: (id: string) => void;
}) {
  const copy = CHAT_DOCUMENT_COPY[language] ?? CHAT_DOCUMENT_COPY.zh;
  if (documents.length === 0) return null;
  return (
    <div className="chat-doc-strip" role="list" aria-label={copy.uploadAria}>
      {documents.map((doc) => (
        <span className="chat-doc-chip" role="listitem" key={doc.id} title={doc.name}>
          <FileText size={14} strokeWidth={1.8} className="chat-doc-icon" aria-hidden="true" />
          <span className="chat-doc-name">{doc.name}</span>
          <span className="chat-doc-meta">
            {doc.chars ? copy.chars(doc.chars) : ''}
            {doc.truncated ? ` · ${copy.truncated}` : ''}
          </span>
          <Button
            htmlType="button"
            className="chat-doc-remove"
            aria-label={`${copy.removeAria} ${doc.name}`}
            title={copy.removeAria}
            disabled={disabled}
            onClick={() => onRemove(doc.id)}
          >
            <X size={12} strokeWidth={2} />
          </Button>
        </span>
      ))}
    </div>
  );
}

export function ChatMessageDocuments({
  documents,
  language,
  compact = false,
}: {
  documents?: ChatDocumentAttachment[];
  language: Language;
  compact?: boolean;
}) {
  const copy = CHAT_DOCUMENT_COPY[language] ?? CHAT_DOCUMENT_COPY.zh;
  if (!documents || documents.length === 0) return null;
  return (
    <div className={`chat-msg-docs${compact ? ' is-compact' : ''}`}>
      {documents.map((doc) => (
        <span className="chat-doc-chip" key={doc.id} title={doc.name}>
          <FileText size={14} strokeWidth={1.8} className="chat-doc-icon" aria-hidden="true" />
          <span className="chat-doc-name">{doc.name}</span>
          {doc.chars ? <span className="chat-doc-meta">{copy.chars(doc.chars)}</span> : null}
        </span>
      ))}
    </div>
  );
}
