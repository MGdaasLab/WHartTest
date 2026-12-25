/**
 * 对话输入区与快捷对话抽屉共用的推理档位中英文标签表（零依赖叶子模块）。
 */

export const DEFAULT_THINKING_LEVELS = ['off', 'low', 'medium', 'high'];

export const THINKING_LEVEL_LABELS: Record<string, string> = {
  off: '关闭',
  minimal: '极简',
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '极高',
  max: '最高',
};

export const THINKING_LEVEL_LABELS_EN: Record<string, string> = {
  off: 'Off',
  minimal: 'Minimal',
  low: 'Low',
  medium: 'Medium',
  high: 'High',
  xhigh: 'X-High',
  max: 'Max',
};
