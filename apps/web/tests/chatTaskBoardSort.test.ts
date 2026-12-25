import assert from 'node:assert/strict';
import test from 'node:test';
import { sortTasksByStage, stageNumberOfTask } from '../src/pages/chat/ChatTaskBoardBar.sort.ts';

const task = (id: string, subject: string, metadata?: Record<string, unknown>) => ({ id, subject, metadata });

test('任务看板按阶段编号排序，忽略批量创建的 id 顺序', () => {
  const tasks = [
    task('1', '阶段5: UI用例录制与回归套件编排'),
    task('2', '阶段2: 需求整理与需求点入库'),
    task('3', '阶段6: 分层执行与核验清理'),
    task('4', '阶段7: 全量测试汇总报告交付'),
    task('5', '阶段3: 功能用例生成与补录'),
    task('6', '阶段1: 浏览器登录与全站测绘（逐菜单盘点+抓包清单）'),
    task('7', '阶段4: 接口入库与接口/场景用例生成'),
  ];
  assert.deepEqual(sortTasksByStage(tasks).map((item) => item.id), ['6', '2', '5', '7', '1', '3', '4']);
});

test('阶段编号支持空格、英文 Phase 与中文数字，元数据优先', () => {
  assert.equal(stageNumberOfTask(task('a', '阶段 12：收尾')), 12);
  assert.equal(stageNumberOfTask(task('b', 'Phase 3: verify')), 3);
  assert.equal(stageNumberOfTask(task('c', '阶段二：准备')), 2);
  assert.equal(stageNumberOfTask(task('d', '第十阶段')), 10);
  assert.equal(stageNumberOfTask(task('e', '普通任务', { phase: '4' })), 4);
  assert.equal(stageNumberOfTask(task('f', '普通任务')), Number.POSITIVE_INFINITY);
});

test('没有阶段信息的任务按原顺序排在阶段任务之后', () => {
  const tasks = [
    task('x', '临时任务'),
    task('1', '阶段2：实现'),
    task('y', '另一个任务'),
    task('2', '阶段1：准备'),
  ];
  assert.deepEqual(sortTasksByStage(tasks).map((item) => item.id), ['2', '1', 'x', 'y']);
});
