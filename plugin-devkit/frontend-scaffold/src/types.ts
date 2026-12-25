export type Language = 'zh' | 'en';

export interface ScaffoldTask {
  id: string;
  title: string;
  owner: string;
  status: 'todo' | 'doing' | 'done';
  updatedAt: string;
}

export interface TaskListResult {
  items: ScaffoldTask[];
  total: number;
  source: 'plugin' | 'demo';
}
