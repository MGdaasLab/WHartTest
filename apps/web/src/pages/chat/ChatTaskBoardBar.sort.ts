/** 任务看板展示排序：按标题里的阶段编号排序（阶段1 / 阶段2 / Phase 3…），无阶段时保持创建顺序。 */
export interface TaskStageSortable {
  id: string;
  subject: string;
  metadata?: Record<string, unknown>;
}

const CN_DIGITS: Record<string, number> = {
  一: 1, 二: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9,
};

function parseStageNumber(raw: string): number {
  if (/^\d+$/.test(raw)) return Number(raw);
  if (raw === '十') return 10;
  if (raw.includes('十')) {
    const [tens, ones] = raw.split('十');
    return (tens ? CN_DIGITS[tens] ?? 0 : 1) * 10 + (ones ? CN_DIGITS[ones] ?? 0 : 0);
  }
  return CN_DIGITS[raw] ?? Number.POSITIVE_INFINITY;
}

export function stageNumberOfTask(task: TaskStageSortable): number {
  const meta = task.metadata;
  if (meta && typeof meta === 'object') {
    for (const key of ['stage', 'phase']) {
      const value = meta[key];
      if (typeof value === 'number' && Number.isFinite(value) && value > 0) return value;
      if (typeof value === 'string' && value.trim()) {
        const parsed = parseStageNumber(value.trim().replace(/^第/, '').replace(/阶段$/, ''));
        if (Number.isFinite(parsed)) return parsed;
      }
    }
  }
  const match = /(?:第\s*)?(?:阶段|phase)\s*([0-9]+|[一二三四五六七八九十]+)|第\s*([0-9]+|[一二三四五六七八九十]+)\s*阶段/i.exec(
    task.subject || '',
  );
  if (!match) return Number.POSITIVE_INFINITY;
  return parseStageNumber(match[1] || match[2]);
}

export function sortTasksByStage<T extends TaskStageSortable>(tasks: readonly T[]): T[] {
  return tasks
    .map((task, index) => ({ task, index, stage: stageNumberOfTask(task) }))
    .sort((a, b) => {
      if (a.stage === b.stage) return a.index - b.index;
      if (!Number.isFinite(a.stage)) return 1;
      if (!Number.isFinite(b.stage)) return -1;
      return a.stage - b.stage;
    })
    .map((entry) => entry.task);
}
