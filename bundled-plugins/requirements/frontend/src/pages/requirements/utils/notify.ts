import { pluginCall } from '../../../api';

/**
 * 把需求删除 / 修改（含所属文档更新）告诉测试用例插件：它给关联了这些需求的用例打上变更标记。
 * 弱依赖、尽力而为——提供方未安装 / 停用 / 项目未授权 / 限流时静默跳过。两个数组合计 200 条
 * 为一组（契约上限），分批发送。
 */
export async function notifyTestCaseRequirementChange({
  deleted = [],
  changed = [],
}: {
  deleted?: string[];
  changed?: Array<{ id: string; code?: string; title?: string; reason?: string }>;
} = {}): Promise<void> {
  const TEST_CASES_PLUGIN_ID = 'com.wharttest.test-cases';
  const REQUIREMENT_CHANGE_EXPORT = 'cases.notify_requirement_change@1';
  const deletedIds = [...new Set(
    (Array.isArray(deleted) ? deleted : [])
      .map((id) => String(id || '').trim())
      .filter(Boolean),
  )];
  const changedById = new Map<string, { id: string; code?: string; title?: string; reason?: string }>();
  for (const item of Array.isArray(changed) ? changed : []) {
    const id = String((item && item.id) || '').trim();
    if (!id) continue;
    const entry: { id: string; code?: string; title?: string; reason?: string } = { id };
    const code = String((item && item.code) || '').trim();
    const title = String((item && item.title) || '').trim();
    const reason = String((item && item.reason) || '').trim();
    if (code) entry.code = code.slice(0, 64);
    if (title) entry.title = title.slice(0, 300);
    if (reason) entry.reason = reason.slice(0, 300);
    changedById.set(id, entry);
  }
  const chunks: Array<{ deleted: string[]; changed: Array<{ id: string; code?: string; title?: string; reason?: string }> }> = [];
  let curDeleted: string[] = [];
  let curChanged: Array<{ id: string; code?: string; title?: string; reason?: string }> = [];
  let curTotal = 0;
  const flush = () => {
    if (!curTotal) return;
    chunks.push({ deleted: curDeleted, changed: curChanged });
    curDeleted = [];
    curChanged = [];
    curTotal = 0;
  };
  for (const id of deletedIds) {
    if (changedById.has(id)) continue; // 同一 ID 同时出现时按「变动」处理
    if (curTotal >= 200) flush();
    curDeleted.push(id);
    curTotal += 1;
  }
  for (const item of changedById.values()) {
    if (curTotal >= 200) flush();
    curChanged.push(item);
    curTotal += 1;
  }
  flush();
  if (!chunks.length) return;
  for (const chunk of chunks) {
    const payload: Record<string, unknown> = {};
    if (chunk.deleted.length) payload.deleted = chunk.deleted;
    if (chunk.changed.length) payload.changed = chunk.changed;
    try {
      await pluginCall(TEST_CASES_PLUGIN_ID, REQUIREMENT_CHANGE_EXPORT, payload);
    } catch {
      // 弱依赖：提供方不可用 / 未授权时静默跳过
    }
  }
}
