import type { Language } from '../types';
import { zh } from './zh';
import { en } from './en';
import type { Copy } from './copy';

export type { Copy };

export function getCopy(language: Language): Copy {
  return language === 'en' ? en : zh;
}

export function pickCopy<T>(language: Language, copy: Record<Language, T>): T {
  return copy[language] ?? copy.zh;
}

export { dialogCopy } from './dialog';
export type { DialogCopy } from './dialog';
