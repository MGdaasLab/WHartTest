/**
 * 对话文档附件纯函数校验与文案（无 DOM/CSS 依赖，完整对话页与快捷对话共用）。
 */
import type { Language } from '../../host/ThemeProvider';

export const CHAT_DOCUMENT_ACCEPT = '.docx,.md,.markdown';
export const CHAT_DOCUMENT_MAX_BYTES = 8 * 1024 * 1024;
export const CHAT_DOCUMENT_LIMIT = 3;

export type ChatDocumentKind = 'docx' | 'markdown';

export function inferChatDocumentKind(file: Pick<File, 'name' | 'type'>): ChatDocumentKind | null {
  const name = String(file.name || '').trim().toLowerCase();
  if (name.endsWith('.docx')) return 'docx';
  if (name.endsWith('.md') || name.endsWith('.markdown')) return 'markdown';
  return null;
}

export const CHAT_DOCUMENT_COPY: Record<
  Language,
  {
    label: string;
    desc: string;
    uploadTitle: string;
    uploadAria: string;
    removeAria: string;
    unsupportedType: string;
    fileTooLarge: string;
    tooManyDocuments: string;
    uploadFailed: string;
    chars: (count: number) => string;
    truncated: string;
  }
> = {
  zh: {
    label: '文件',
    desc: 'Word / Markdown',
    uploadTitle: '上传 Word 或 Markdown 文档',
    uploadAria: '上传文档',
    removeAria: '移除文档',
    unsupportedType: '仅支持 Word（.docx）与 Markdown（.md / .markdown）文档',
    fileTooLarge: '单个文档不能超过 8 MB',
    tooManyDocuments: `单条消息最多附带 ${CHAT_DOCUMENT_LIMIT} 个文档`,
    uploadFailed: '文档上传失败，请重试',
    chars: (count) => `已解析 ${count} 字`,
    truncated: '内容过长已截断',
  },
  en: {
    label: 'File',
    desc: 'Word / Markdown',
    uploadTitle: 'Upload a Word or Markdown document',
    uploadAria: 'Upload document',
    removeAria: 'Remove document',
    unsupportedType: 'Only Word (.docx) and Markdown (.md / .markdown) documents are supported',
    fileTooLarge: 'Each document must be 8 MB or smaller',
    tooManyDocuments: `Up to ${CHAT_DOCUMENT_LIMIT} documents per message`,
    uploadFailed: 'Failed to upload document — please try again',
    chars: (count) => `${count} chars parsed`,
    truncated: 'content truncated',
  },
};
