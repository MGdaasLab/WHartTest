import type { Language } from '../types';
import COPIES from './copies.js';

export type Copy = (typeof COPIES)['zh'];

export function getCopy(lang: Language): Copy {
  return (lang === 'en' ? COPIES.en : COPIES.zh) as Copy;
}

export default getCopy;
