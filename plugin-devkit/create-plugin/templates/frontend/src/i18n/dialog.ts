import type { Language } from '../types';

export interface DialogCopy {
  close: string;
  maximizeDialog: string;
  restoreDialog: string;
  dragDialogTitle: string;
  dragDialogAria: string;
  dialogMoved: string;
}

const COPY: Record<Language, DialogCopy> = {
  zh: {
    close: '关闭',
    maximizeDialog: '最大化全屏',
    restoreDialog: '还原窗口大小',
    dragDialogTitle: '按住拖动位置（方向键可微调）',
    dragDialogAria: '移动弹窗手柄，聚焦后可使用方向键移动位置',
    dialogMoved: '弹窗位置已移动',
  },
  en: {
    close: 'Close',
    maximizeDialog: 'Maximize to fullscreen',
    restoreDialog: 'Restore window size',
    dragDialogTitle: 'Drag to move (or use arrow keys)',
    dragDialogAria: 'Dialog move handle. Use arrow keys to move.',
    dialogMoved: 'Dialog moved',
  },
};

export function dialogCopy(language: Language): DialogCopy {
  return COPY[language] ?? COPY.zh;
}
