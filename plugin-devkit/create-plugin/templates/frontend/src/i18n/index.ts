import type { Language } from '../types';

export type { Language };

/** Pages own their copy dictionaries; keep only a tiny helper here to avoid host coupling. */
export function pickCopy<T>(language: Language, copy: Record<Language, T>): T {
  return copy[language] ?? copy.zh;
}
