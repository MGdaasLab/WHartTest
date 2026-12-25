import type { Language } from '../../../types';

/**
 * Editor-only copy: strings that lived inline in the legacy ui/caseEditor.js and have no
 * counterpart in the shared plugin dictionary (src/i18n/index.ts). zh / en stay paired and
 * different (AGENTS §5); every key here is consumed only by the case editor slice.
 */
export interface EditorCopy {
  /** AI 目标在途时切用例 / 离开编辑页：过期响应整轮丢弃的全局提示（WHTEST-1534）。 */
  goalDiscardedToast: string;
  /** 正文（描述 / 前置条件 / 步骤）变化后，已存执行目标可能不再匹配的黄条文案（WHTEST-1536）。 */
  goalStaleChanged: string;
  /** cases/get 取不到用例（已删除 / 无权）时的提示。 */
  caseNotFound: string;
}

const COPY: Record<Language, EditorCopy> = {
  zh: {
    goalDiscardedToast: '已离开用例编辑页，上次 AI 生成的目标已丢弃',
    goalStaleChanged: '用例正文已修改，已存执行目标可能与内容不匹配，建议重新生成',
    caseNotFound: '用例不存在或已被删除',
  },
  en: {
    goalDiscardedToast: 'Left the case editor — the AI-generated goal was discarded',
    goalStaleChanged: 'Case content changed — the stored goal may no longer match. Regenerate it.',
    caseNotFound: 'Case not found or already deleted',
  },
};

export function editorCopy(lang: Language): EditorCopy {
  return COPY[lang] ?? COPY.zh;
}

