/**
 * 对话页最近活跃会话记录（零依赖叶子模块，WHTEST-994）：
 *
 * - 模块级 chatStreamStore 的最近活跃会话只存在于内存，整页刷新即丢失；
 *   生成过程中刷新后页面回落到主会话，刚才会话里已生成（断连时后端已落盘为「已停止」）
 *   的内容看起来像丢了；
 * - 这里把最近活跃会话 id 同步写入 localStorage，刷新 / 新标签页打开对话页时
 *   chatStreamStore 以它为首选会话恢复（会话已不存在时既有逻辑回落主会话 / 第一条）；
 * - 账号切换登出时 chatStreamStore.resetAll 会清空本记录，避免跨账号误恢复。
 */

/** localStorage 键：浏览器级记录，不按账号分键（账号切换经 resetAll 主动清空）。 */
export const LAST_ACTIVE_SESSION_STORAGE_KEY = 'wharttest.chat.lastActiveSession.v1';

export interface LastActiveSessionStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

function resolveStorage(storage?: LastActiveSessionStorage | null): LastActiveSessionStorage | null {
  if (storage) return storage;
  return typeof localStorage === 'undefined' ? null : localStorage;
}

/** 读取最近活跃会话 id；无记录 / 存储不可用（隐私模式抛错等）一律按无记录，不抛。 */
export function loadLastActiveSessionId(storage?: LastActiveSessionStorage | null): string | null {
  try {
    const store = resolveStorage(storage);
    const value = store ? store.getItem(LAST_ACTIVE_SESSION_STORAGE_KEY) : null;
    const trimmed = typeof value === 'string' ? value.trim() : '';
    return trimmed || null;
  } catch {
    return null;
  }
}

/** 写入最近活跃会话 id；null / 空串清除记录。写入失败（受限存储）静默，仅保留内存记录。 */
export function saveLastActiveSessionId(
  sessionId: string | null,
  storage?: LastActiveSessionStorage | null,
): void {
  const trimmed = typeof sessionId === 'string' ? sessionId.trim() : '';
  try {
    const store = resolveStorage(storage);
    if (!store) return;
    if (trimmed) store.setItem(LAST_ACTIVE_SESSION_STORAGE_KEY, trimmed);
    else store.removeItem(LAST_ACTIVE_SESSION_STORAGE_KEY);
  } catch {
    /* 无痕或受限存储环境下仅保留内存记录 */
  }
}