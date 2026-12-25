import type { Language } from '../../host/ThemeProvider';

const DEFAULT_MAIN_PROMPT_NAMES = new Set(['主会话助手', 'Main Assistant']);

/** 主会话助手默认名称按界面语言展示；用户自定义名称保持原样。 */
export function localizeMainPromptName(
  rawName: string | null | undefined,
  language: Language,
): string {
  const raw = (rawName || '').trim();
  if (!raw || DEFAULT_MAIN_PROMPT_NAMES.has(raw)) {
    return language === 'en' ? 'Main Assistant' : '主会话助手';
  }
  return raw;
}
