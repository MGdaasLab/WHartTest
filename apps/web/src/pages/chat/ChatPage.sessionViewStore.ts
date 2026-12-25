/**
 * 会话视图偏好（分组 / 排序 / 触发方式筛选 / 项目筛选）的共享 store：完整对话页左栏与快捷对话抽屉读写的是同一份。
 *
 * - 持久化仍只走 ChatPage.sessionGroups 的 load / save 原语（按账号分键记在浏览器本地，WHTEST-973）；
 *   这里在原语之上做「同一标签页内的单一事实源」：任一处改 → 落盘 → 换快照 → 通知该账号的全部订阅者，
 *   另一处当帧跟上。抽屉是盖在页面上的浮层，关掉后页面列表必须已经是新筛选，不能等重新挂载或刷新。
 * - 快照按账号键（sessionViewPreferenceKey）分桶：换账号即换键——读的是新账号的偏好，写也只写新账号的键，
 *   上一个账号的偏好既读不到也不会被改写。快照引用稳定：值没变就不换对象（useSyncExternalStore 靠引用变化重渲染）。
 * - 订阅时对齐一次落盘值：别的标签页改过的值在消费者挂载时读到最新的（原先「页面挂载时读一次」的口径不变）；
 *   其它标签页的改动同时经 storage 事件对齐。
 * - 账号键上没有原文（从没存过、写失败、被清掉）时保留内存快照：storage 不可用时这次的改动要在本标签页内继续生效
 *   （原语的约定），不能因为重新订阅就退回默认。
 *
 * 零运行时依赖的叶子模块（只用到 localStorage 与 storage 事件），apps/web/tests 用 node:test 直接驱动；
 * React 接线（useSessionViewPreference）在 ChatPage.sessions.tsx。
 */
import {
  loadSessionViewPreference,
  normalizeSessionViewPreference,
  parseSessionViewPreference,
  saveSessionViewPreference,
  sessionViewPreferenceKey,
  type SessionViewPreference,
  type SessionViewStorage,
} from './ChatPage.sessionGroups';

export type SessionViewListener = () => void;

export interface SessionViewStore {
  /** 某个账号当前的偏好；第一次读经 load 原语落桶（含旧版浏览器级单键的一次性迁移）。 */
  getSnapshot(userId: string | null | undefined): SessionViewPreference;
  /** 订阅某个账号的偏好变化，返回退订函数；订阅时先把快照对齐到落盘值（换了快照会通知，含新订阅者）。 */
  subscribe(userId: string | null | undefined, listener: SessionViewListener): () => void;
  /** 改某个账号的偏好：落盘 → 换快照 → 通知该账号的全部订阅者；值没变时不换快照、不通知。 */
  setPreference(userId: string | null | undefined, next: SessionViewPreference): void;
  /**
   * 其它标签页改动 storage 之后对齐（storage 事件）：storageKey 是某个账号键时只对齐它，
   * 为 null（localStorage.clear()）时对齐全部已加载的账号；与这里的键无关的值不动。
   */
  syncStorageKey(storageKey: string | null): void;
}

function samePreference(a: SessionViewPreference, b: SessionViewPreference): boolean {
  return (
    a.groupBy === b.groupBy &&
    a.sortBy === b.sortBy &&
    a.filter === b.filter &&
    a.projectFilter === b.projectFilter
  );
}

export function createSessionViewStore(storage?: SessionViewStorage | null): SessionViewStore {
  /** 账号键 → 当前快照。 */
  const snapshots = new Map<string, SessionViewPreference>();
  /** 账号键 → 订阅者。 */
  const listeners = new Map<string, Set<SessionViewListener>>();

  const emit = (key: string) => {
    // 复制一份再遍历：订阅者可能在回调里退订。
    for (const listener of [...(listeners.get(key) ?? [])]) listener();
  };

  const getSnapshot = (userId: string | null | undefined): SessionViewPreference => {
    const key = sessionViewPreferenceKey(userId);
    let snapshot = snapshots.get(key);
    if (!snapshot) {
      snapshot = loadSessionViewPreference(userId, storage);
      snapshots.set(key, snapshot);
    }
    return snapshot;
  };

  /** 把快照对齐到账号键上的落盘原文，返回快照是否换了；还没读过、读不了 storage 或键上没有原文时不动。 */
  const align = (key: string): boolean => {
    const current = snapshots.get(key);
    if (!current) return false;
    let raw: string | null;
    try {
      const store = storage ?? (typeof localStorage === 'undefined' ? null : localStorage);
      raw = store?.getItem(key) ?? null;
    } catch {
      return false;
    }
    if (raw === null) return false;
    const persisted = parseSessionViewPreference(raw);
    if (samePreference(current, persisted)) return false;
    snapshots.set(key, persisted);
    return true;
  };

  return {
    getSnapshot,
    subscribe(userId, listener) {
      const key = sessionViewPreferenceKey(userId);
      const changed = align(key);
      const set = listeners.get(key) ?? new Set<SessionViewListener>();
      set.add(listener);
      listeners.set(key, set);
      if (changed) emit(key);
      return () => {
        set.delete(listener);
        if (set.size === 0 && listeners.get(key) === set) listeners.delete(key);
      };
    },
    setPreference(userId, next) {
      const key = sessionViewPreferenceKey(userId);
      const preference = normalizeSessionViewPreference(next);
      saveSessionViewPreference(preference, userId, storage);
      const current = snapshots.get(key);
      if (current && samePreference(current, preference)) return;
      snapshots.set(key, preference);
      emit(key);
    },
    syncStorageKey(storageKey) {
      for (const key of snapshots.keys()) {
        if (storageKey !== null && storageKey !== key) continue;
        if (align(key)) emit(key);
      }
    },
  };
}

/** 全应用唯一的一份：完整对话页与快捷对话抽屉都经它读写。 */
export const sessionViewStore = createSessionViewStore();

if (typeof window !== 'undefined') {
  // storage 事件只在其它标签页改动时触发（本标签页的写入走 setPreference）：把对应账号键对齐到最新原文。
  window.addEventListener('storage', (event) => sessionViewStore.syncStorageKey(event.key));
}
