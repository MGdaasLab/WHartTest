/**
 * 侧栏菜单顺序的按账号服务端同步（偏好键 nav-order，走 /api/v1/me/ui-prefs）。
 *
 * localStorage.wharttest.navOrder 仍是首帧同步读的缓存（见 navLayout.ts）；服务端是该账号的事实源：
 * - 账号绑定（AppShell 挂载 / 账号变化）时 GET 一次：服务端有值 → 覆盖本地缓存并回调让壳层重读；
 *   服务端没值 → 把本地现有顺序（含旧版只记在本机 localStorage 的数据）作为首次迁移 PUT 上去；
 * - 本地任何一次顺序写（拖拽 / 键盘换序，经 navLayout 写监听）立即 PUT 全量顺序；
 *   keepalive 保证拖完立刻关页的最后一笔也发得出去；失败静默（本地缓存不受影响，下次改动重试）。
 *
 * 同一浏览器多账号共用一个缓存键：绑定新账号后以服务端读回为准覆盖缓存（读回落地前可能
 * 短暂显示上一账号的顺序）。同步完全不打扰交互：不弹错、不阻塞渲染。
 */

import { apiRequest } from "../lib/api";
import { onAccountCleared } from "./accountScope";
import {
  navOrderServerValueMayApply,
  navOrderWriteSeqSnapshot,
  noteLocalNavOrderWrite,
} from "./navOrderGuard";
import {
  importNavOrderStore,
  readRawNavOrderStore,
  setNavOrderWriteListener,
} from "./navLayout";

const PREF_PATH = "/api/v1/me/ui-prefs/nav-order";

let boundUserId: string | null = null;
/** 代数：绑定 / 解绑 / 账号清理都自增，用于丢弃过期请求的落地。 */
let generation = 0;
let applyCallback: (() => void) | null = null;
let listenerAttached = false;

function pushToServer(): void {
  if (!boundUserId) return;
  const raw = readRawNavOrderStore();
  if (raw === null) return;
  apiRequest(PREF_PATH, {
    method: "PUT",
    json: { value: raw },
    keepalive: true,
    authRedirect: false,
    // 纯个人偏好写，不该让通知中心等全局监听者白刷一轮。
    readOnly: true,
  }).catch(() => {
    /* 离线 / 服务端不可用：保持本地缓存，下次改动或下次绑定再同步 */
  });
}

function attachListener(): void {
  if (listenerAttached) return;
  listenerAttached = true;
  setNavOrderWriteListener(() => {
    noteLocalNavOrderWrite();
    pushToServer();
  });
}

/**
 * 绑定当前账号并启动同步；返回解绑函数（AppShell 的 effect cleanup）。
 * `onApply` 在服务端值落地覆盖本地缓存后被调用，壳层应在其中按当前层重读顺序 state。
 */
export function bindNavOrderSync(
  userId: string | null,
  onApply: () => void,
): () => void {
  generation += 1;
  const gen = generation;
  boundUserId = userId;
  applyCallback = onApply;
  if (!userId) return () => {};
  attachListener();
  const seqAtGetStart = navOrderWriteSeqSnapshot();
  apiRequest<{ value?: unknown }>(PREF_PATH, { authRedirect: false })
    .then((payload) => {
      // 绑定已被切换（账号变化 / 解绑 / 新一轮绑定）时丢弃过期结果。
      if (gen !== generation || boundUserId !== userId) return;
      const value = payload?.value;
      if (value !== null && value !== undefined) {
        // 服务端已有该账号的顺序：覆盖本地缓存。发起 GET 之后又发生过的本地改动不落地，避免盖掉它
        // （序号守卫，同毫秒内的拖拽也挡得住——WHTEST-1624）。
        if (!navOrderServerValueMayApply(seqAtGetStart)) return;
        if (importNavOrderStore(value)) applyCallback?.();
        return;
      }
      // 服务端还没有该账号的顺序：把本地现有顺序（可能是旧版散装数据）作为首次迁移推上去。
      pushToServer();
    })
    .catch(() => {
      /* 服务端读不到：保持本地缓存静默使用 */
    });
  return () => {
    if (gen === generation) {
      generation += 1;
      boundUserId = null;
      applyCallback = null;
    }
  };
}

/** 账号变化（登出 / 换账号）：作废在途请求与绑定状态，等壳层用新账号重新绑定。 */
onAccountCleared(() => {
  generation += 1;
  boundUserId = null;
  applyCallback = null;
});
