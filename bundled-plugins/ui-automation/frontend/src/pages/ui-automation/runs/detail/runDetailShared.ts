/**
 * 执行记录 / 执行详情切片的小工具（ RunsTab.tsx 的 isRunActive 同语义，独立成文件避免跨组件耦合）：
 * 活动 run（queued / running）才参与轮询、才可取消。
 */
export function isRunActive(status: unknown): boolean {
  return status === 'queued' || status === 'running';
}

/**
 * 轮询防闪（WHTEST-2152）：runs/get 每秒返回全新对象，无条件 setState 会让整块详情
 * 逐秒全量重渲（步骤区 / 内嵌截图 / antd 组件树全部走一遍 reconcile），长用例的静止
 * 窗口里表现为页面闪烁。前后两次载荷同源（同一 worker 序列化器，键序稳定），JSON 串
 * 相等即视为未变化——跳过 setState，静止秒零重渲；字段一变（状态 / 计数 / 步骤 /
 * 截图 / 耗时）立刻照常更新。null ↔ 对象视为变化。
 */
export function sameRunPayload(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return JSON.stringify(a) === JSON.stringify(b);
}

/**
 * runs/list 一页的防闪比较（WHTEST-2152）：行数组每秒重建，逐行 JSON 串拼接后再比较；
 * 与 total 一起构成整页签名，签名不变就不 setItems / setTotal（列表页静止秒零重渲）。
 */
export function sameRunRows(a: unknown[], b: unknown[]): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (JSON.stringify(a[i]) !== JSON.stringify(b[i])) return false;
  }
  return true;
}

/**
 * 截图归属的步骤下标（WHTEST-2238）：步骤行的 screenshotId 指向自己那一张截图，报告与详情的
 * 图注都按它把截图对回步骤（「步骤 N · 步骤描述」），不再显示 whart-ui-01-step-01.jpg 这类
 * 文件名。对不上任何步骤（whart-ui 任务级行 / 旧记录）回 -1，调用方沿用存储的展示名。
 */
export function shotStepIndex(shotId: string, steps: readonly { screenshotId?: string }[]): number {
  if (!shotId) return -1;
  return steps.findIndex((step) => String(step?.screenshotId || '') === shotId);
}
