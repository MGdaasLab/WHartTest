/**
 * 项目管理页「卡片 / 列表」视图偏好：按账号存服务端（/api/v1/me/ui-prefs/projects-view-mode，登录即可、不需要权限点），
 * localStorage 仍是首帧同步读的缓存。服务端是该账号的事实源：
 * - 账号绑定（页面挂载 / 账号变化）时 GET 一次：服务端有值 → 覆盖本地缓存并回调让页面重读；
 *   服务端没值 → 把本地现有值作为首次迁移 PUT 上去；值在白名单外 → 保持本地缓存静默使用（读取时仍回落 cards）；
 * - 本地每次切换即写缓存并立即 PUT（keepalive 保证切完立刻关页的最后一笔也发得出去；失败静默不弹错）。
 *
 * GET 发起之后又发生过的本地改动不让服务端值落地（序号守卫，口径同 host/navOrderGuard）；
 * 服务端读不到（未登录 / 离线 / 5xx）一律静默回落本地缓存，不阻塞渲染。
 * 解析 / 回落 / 迁移语义是纯函数，apps/web/tests 用 node:test 直接驱动；React 接线在 ProjectsPage.tsx。
 * 零运行时依赖的叶子模块：只用到 localStorage 与调用方注入的请求函数（页面传 apiRequest）；不做订阅与镜像。
 */

/** 项目管理页的视图：'cards' = 卡片流（默认，既有行为），'list' = 表格列表。 */
export type ProjectViewMode = 'cards' | 'list';

/** localStorage 键：JSON 对象 `{ "<userId>": "cards" | "list" }`。 */
export const PROJECT_VIEW_PREFERENCE_KEY = 'wharttest.projects.view.v1';

/** 合法模式清单：解析与回落都以它为准。 */
export const PROJECT_VIEW_MODES: readonly ProjectViewMode[] = ['cards', 'list'];

/** localStorage 的键由账号 id 拼成：同一浏览器多个账号互不覆盖（还没拿到账号时归到空键）。 */
export function projectViewKey(userId: string | null | undefined): string {
  return userId ?? '';
}

/** 解析本地偏好原文：JSON 损坏或形状不符（不是对象、值不是合法模式）→ 视为空。 */
export function parseProjectViewPreferences(raw: string | null): Record<string, ProjectViewMode> {
  if (!raw) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) return {};
    const result: Record<string, ProjectViewMode> = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (value === 'cards' || value === 'list') result[key] = value;
    }
    return result;
  } catch {
    return {};
  }
}

/** 生效视图：没存过 / 存的不是合法模式 → 'cards'（默认卡片流，卡片视图是既有行为）。这里白名单复核一次，不信任调用方给的表。 */
export function resolveProjectViewMode(
  prefs: Record<string, ProjectViewMode>,
  key: string,
): ProjectViewMode {
  const stored = prefs[key];
  return stored === 'cards' || stored === 'list' ? stored : 'cards';
}

/**
 * 「读最新 → 改一键」的纯部分：在最新整表上只改这一个键——别的标签页刚写的项原样保留，同一个键后写者胜。
 * 原文损坏或形状不符按空表起算（parseProjectViewPreferences）。
 */
export function withProjectViewMode(
  raw: string | null,
  key: string,
  mode: ProjectViewMode,
): Record<string, ProjectViewMode> {
  return { ...parseProjectViewPreferences(raw), [key]: mode };
}

/** 读当前账号的视图偏好。读取失败（禁用站点数据 / 隐私模式 / 没有 localStorage）→ 'cards'。 */
export function readProjectViewMode(userId: string | null | undefined): ProjectViewMode {
  try {
    return resolveProjectViewMode(
      parseProjectViewPreferences(localStorage.getItem(PROJECT_VIEW_PREFERENCE_KEY)),
      projectViewKey(userId),
    );
  } catch {
    return 'cards';
  }
}

/**
 * 用户切换视图：同一个同步块里「重读 localStorage 的最新整表 → 只改这一个键 → 写回」，
 * 不以内存缓存为写入基准——别的标签页刚写的项不能被盖掉。写失败（配额 / 隐私模式 / 没有 localStorage）
 * 不抛：调用方的 setState 已让本次会话内生效。
 */
export function writeProjectViewMode(userId: string | null | undefined, mode: ProjectViewMode): void {
  try {
    const next = withProjectViewMode(
      localStorage.getItem(PROJECT_VIEW_PREFERENCE_KEY),
      projectViewKey(userId),
      mode,
    );
    localStorage.setItem(PROJECT_VIEW_PREFERENCE_KEY, JSON.stringify(next));
  } catch {
    // storage 不可用：仅本次会话内生效
  }
}

/* ---------- 按账号服务端同步（口径同 host/navOrderSync：服务端是事实源，localStorage 只是首帧缓存） ---------- */

/** 服务端偏好路径：GET / PUT /api/v1/me/ui-prefs/projects-view-mode（登录即可、不需要权限点）。 */
export const PROJECT_VIEW_PREF_PATH = '/api/v1/me/ui-prefs/projects-view-mode';

/**
 * 服务端读回的落地方案（纯函数）：apply = 白名单内的合法值，覆盖本地缓存并让页面重读；
 * migrate = 服务端还没存过（null / undefined），把本地现有值作为首次迁移 PUT 上去；
 * keep = 服务端值在白名单外（损坏 / 手工数据），保持本地缓存静默使用、不覆盖也不迁移。
 */
export type ProjectViewServerPlan =
  | { action: "apply"; mode: ProjectViewMode }
  | { action: "migrate" }
  | { action: "keep" };

export function projectViewServerPlan(serverValue: unknown): ProjectViewServerPlan {
  if (serverValue === 'cards' || serverValue === 'list') return { action: 'apply', mode: serverValue };
  if (serverValue === null || serverValue === undefined) return { action: "migrate" };
  return { action: "keep" };
}

/** 回灌守卫：GET 发起后只要发生过本地写（序号变了），服务端值就不落地，避免盖掉更新的本地选择。 */
export function projectViewServerValueMayApply(seqAtGetStart: number, seqNow: number): boolean {
  return seqAtGetStart === seqNow;
}

/** 调用方注入的请求函数（页面传 apiRequest）：结构化最小面，模块保持零运行时依赖、node:test 可直接驱动。 */
export type ProjectViewPrefRequest = (
  path: string,
  init: {
    method?: string;
    json?: unknown;
    keepalive?: boolean;
    authRedirect?: boolean;
    readOnly?: boolean;
  },
) => Promise<unknown>;

export interface ProjectViewSync {
  /**
   * 绑定当前账号并启动服务端读回；返回解绑函数（页面 effect cleanup）。
   * onApply 在服务端值落地覆盖本地缓存后被调用，页面应在其中按当前账号重读视图 state。
   */
  bind(userId: string | null, onApply: () => void): () => void;
  /** 本地视图写落定后调用：登记写序号并立即把该账号的偏好推上服务端。 */
  noteLocalWrite(userId: string | null): void;
}

/** 按账号服务端同步的实例工厂；代数在绑定 / 解绑 / 换绑时自增，用于丢弃过期请求的落地。 */
export function createProjectViewSync(request: ProjectViewPrefRequest): ProjectViewSync {
  let boundUserId: string | null = null;
  /** 代数：绑定 / 解绑 / 账号清理都自增，用于丢弃过期请求的落地。 */
  let generation = 0;
  let applyCallback: (() => void) | null = null;
  let localWriteSeq = 0;

  function pushToServer(userId: string | null): void {
    if (!userId) return;
    // 以本地缓存为 PUT 载荷（缓存刚被切换写更新过）：服务端只存该账号的当前视图。
    const mode = readProjectViewMode(userId);
    request(PROJECT_VIEW_PREF_PATH, {
      method: 'PUT',
      json: { value: mode },
      keepalive: true,
      authRedirect: false,
      // 纯个人偏好写，不该让通知中心等全局监听者白刷一轮。
      readOnly: true,
    }).catch(() => {
      /* 离线 / 服务端不可用：保持本地缓存，下次改动或下次绑定再同步 */
    });
  }

  return {
    bind(userId, onApply) {
      generation += 1;
      const gen = generation;
      boundUserId = userId;
      applyCallback = onApply;
      if (!userId) return () => {};
      const seqAtGetStart = localWriteSeq;
      request(PROJECT_VIEW_PREF_PATH, { authRedirect: false })
        .then((payload) => {
          // 绑定已被切换（账号变化 / 解绑 / 新一轮绑定）时丢弃过期结果。
          if (gen !== generation || boundUserId !== userId) return;
          const serverValue = (payload as { value?: unknown } | undefined)?.value;
          const plan = projectViewServerPlan(serverValue);
          if (plan.action === 'apply') {
            // 发起 GET 之后又发生过的本地改动不落地，避免盖掉它（序号守卫，同毫秒内的切换也挡得住）。
            if (!projectViewServerValueMayApply(seqAtGetStart, localWriteSeq)) return;
            writeProjectViewMode(userId, plan.mode);
            applyCallback?.();
            return;
          }
          if (plan.action === 'migrate') {
            // 服务端还没有该账号的偏好：把本地现有值作为首次迁移推上去。
            pushToServer(userId);
          }
          // keep：服务端值白名单解析不过 → 保持本地缓存静默使用（读取时仍按回落规则取值）。
        })
        .catch(() => {
          /* 服务端读不到（未登录 / 离线 / 5xx）：保持本地缓存静默使用 */
        });
      return () => {
        if (gen === generation) {
          generation += 1;
          boundUserId = null;
          applyCallback = null;
        }
      };
    },
    noteLocalWrite(userId) {
      localWriteSeq += 1;
      pushToServer(userId);
    },
  };
}