/**
 * 新对话的草稿模型（零依赖叶子模块，WHTEST-707）。
 *
 * 还没落库的新对话（完整页的插件开发深链、快捷对话抽屉的「新对话」）没有会话可以存所选模型：
 * 这里按「账号 × 层 × 项目」把它记在 localStorage，刷新后仍是用户选的那一个；会话一经创建
 * （首条消息 / 新建请求带着 model），选择就进了会话，此后以会话为准。
 * 键里带账号 id：换账号不会读到别人的选择。存储不可用（隐私模式）时静默降级为不记忆。
 */

export const DRAFT_MODEL_STORAGE_KEY = 'wharttest.chat.draftModel.v1';

export interface DraftModelStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

function resolveStorage(storage?: DraftModelStorage | null): DraftModelStorage | null {
  if (storage) return storage;
  return typeof localStorage === 'undefined' ? null : localStorage;
}

/** 草稿模型的作用域键：账号 × 导航层 × 项目。 */
export function draftModelScopeKey(
  userId: string | null | undefined,
  layer: string,
  projectId: string | null | undefined,
): string {
  return [String(userId || ''), String(layer || 'platform'), String(projectId || '').trim()].join('|');
}

function readAll(store: DraftModelStorage | null): Record<string, string> {
  if (!store) return {};
  try {
    const raw = store.getItem(DRAFT_MODEL_STORAGE_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : {};
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const out: Record<string, string> = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof value === 'string' && value) out[key] = value;
    }
    return out;
  } catch {
    return {};
  }
}

/** 读取这一作用域下新对话的草稿模型；没有记录 / 存储不可用一律 null。 */
export function loadDraftModel(scopeKey: string, storage?: DraftModelStorage | null): string | null {
  return readAll(resolveStorage(storage))[scopeKey] ?? null;
}

/** 写入（modelId 为 null 时清除）这一作用域的草稿模型；写失败静默。 */
export function saveDraftModel(
  scopeKey: string,
  modelId: string | null,
  storage?: DraftModelStorage | null,
): void {
  const store = resolveStorage(storage);
  if (!store) return;
  try {
    const all = readAll(store);
    if (modelId) all[scopeKey] = modelId;
    else delete all[scopeKey];
    store.setItem(DRAFT_MODEL_STORAGE_KEY, JSON.stringify(all));
  } catch {
    /* 无痕或受限存储环境下不记忆 */
  }
}
