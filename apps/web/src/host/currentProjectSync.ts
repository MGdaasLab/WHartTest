import { ApiError, apiRequest } from '../lib/api';
import type { Project } from '../pages/projects/ProjectsPage.types';
import { onAccountCleared } from './accountScope';
import { getCachedProject } from './projectCache';
import { notifyProjectChanged } from './projectEvents';

/**
 * 服务端「当前项目」的唯一同步入口（叶子模块：不 import 页面 / 路由模块，页面与路由上的事实由调用方以回调交进来）。
 * 快捷对话、新会话、项目级模型 / MCP 策略在服务端都按「当前用户的项目指针」归属，所以要维持的不变量只有一条：
 * 人停在项目层看项目 X 时，服务端的当前项目就是 X；一次显式切换要么整个完成，要么等于没发生过。
 *
 * - 认知（knownId）= 本标签页最近一次从服务端得知、或自己写成的当前项目，是视图同步的去重依据。来源：select 成功 → 该项目；
 *   回到标签页的核对读（轻量读 GET /api/v1/projects/me/current）→ 读到的值；项目管理页拿到列表 → 列表里的 currentProjectId
 *   （noteServerCurrentProject）。网络错误 / 5xx → 未知（失败的请求可能已经到了服务端）；4xx 明确拒绝 → 不变。
 *   认知是关于服务端的：回平台层不清；账号变化（登出 / 会话失效 / /auth/me 换了账号）时经 accountScope 整体重置。
 * - 视图同步（门控在 GET 项目成功后触发）：认知等于目标就不发。显式切换进行中、且目标不是它 → 直接丢弃、不排队；
 *   队列里轮到自己时调用方的 stillShown() 已为假（切到别的项目 / 回平台层）→ 跳过。旧项目的后台重校验因此永远不会排在新选择后面。
 * - 回到标签页（visibilitychange → visible / window focus）核对一次：轻量读刷新认知（读到空指针而已有认知时保留认知），然后总是通知
 *   对齐订阅者（onProjectAlign，没有订阅者就是空操作）——要不要为正在显示的项目补发由门控决定。读在途时又回到标签页不吞：记一笔，
 *   这次读落定后紧接着再核对一次。
 * - 显式切换（switchProject，顶栏切换器与「进入」共用）：用户请求不跳过、不去重。成功且等待期间人没导航走（stayed()）才由调用方跳转；
 *   成功但人导航走了 → 不跳转并对齐：先通知对齐订阅者，一个订阅者都没有（已离开项目层，或门控还在加载 / 显示不可用页）才回滚到
 *   出发项目（调用方显式给的 origin，没给就取认知值）。
 * - 串行：同一时刻只有一个 select 在途，后发的排在前发的后面——快速从 A 切到 B 时服务端最终一定是 B。
 *   最近一次排队 / 在途的就是同一项目时共用那个请求（开发态 StrictMode 双调用、连点都只发一次）。
 * - 已归档项目不要调它（服务端返回 400 project_archived）。
 */

/** synced = 服务端当前项目就是它；skipped = 这次没发（显式切换进行中，或轮到自己时调用方已不显示该项目）；failed = 发了但失败。 */
export type CurrentProjectSyncResult =
  | { status: 'synced' }
  | { status: 'skipped' }
  | { status: 'failed'; error: unknown };

/**
 * done = 成功且等待期间人没导航走（已调用 go()）；abandoned = 成功但人导航走了：没有跳转，已对齐或回滚；
 * failed = 失败，错误交回调用方（moved：等待期间人已离开，不必提示）；busy = 已有一次显式切换在进行。
 */
export type ProjectSwitchResult =
  | { outcome: 'done' }
  | { outcome: 'abandoned' }
  | { outcome: 'failed'; moved: boolean; error: unknown }
  | { outcome: 'busy' };

export interface ProjectSwitchPlan {
  /** 成功后的落点（cacheProjects + navigate）：只在等待期间人没导航走（stayed() 仍为真）时调用。 */
  go: () => void;
  /** 等待期间人有没有导航走：调用方拿自己记下的路径与当前路径比较（模块不读路由）。 */
  stayed: () => boolean;
  /**
   * 出发项目（人导航走了、且已没有对齐订阅者时回滚到它）。顶栏切换器只在门控就绪且项目未归档时传当前项目——
   * 已归档 / 无权访问 / 不存在的页面上不传，免得回滚去 select 一个注定被拒绝的项目；没给就取本标签页的认知值（平台层「进入」）。
   */
  origin?: string;
}

type ProjectRef = Pick<Project, 'id' | 'name'>;
/** 发出去的 select 的结局（没有 skipped：那是没发的那一种）。 */
type SettledResult = { status: 'synced' } | { status: 'failed'; error: unknown };
/** view = 门控触发的视图同步（可丢弃、可跳过）；user = 显式切换与回滚（不跳过）。 */
type SyncJobKind = 'view' | 'user';

interface SyncJob {
  project: ProjectRef;
  kind: SyncJobKind;
  /** 轮到自己时调用方是否仍显示那个项目（视图请求的跳过依据；用户请求恒为真）。 */
  stillShown: () => boolean;
  /** 入队时的壳层代号：壳层卸载 / 账号变化后代号前进，之前入队的请求落定时不再写认知。 */
  epoch: number;
  done: Promise<CurrentProjectSyncResult>;
  settle: (result: CurrentProjectSyncResult) => void;
}

const ALWAYS: () => boolean = () => true;
/** 回到标签页的核对读：只回该用户的服务端指针 { projectId | null }，不拉项目列表。 */
const CURRENT_PROJECT_PATH = '/api/v1/projects/me/current';

/** 本标签页认知的服务端当前项目；null = 未知（还没同步过、上次失败可能已到服务端、账号变化 / 壳层卸载后）。 */
let knownId: string | null = null;
/** 正在进行的显式切换的目标。 */
let switching: { target: string } | null = null;
let epoch = 0;
/** 每次 select 落定（成功 / 失败）加一：回到标签页的核对读用它判断期间有没有写落定。 */
let settledSeq = 0;
/** FIFO：后发的排在前发的后面，同一时刻只有 inFlight 这一个在途。 */
const queue: SyncJob[] = [];
let inFlight: SyncJob | null = null;
/** 「当前项目需要对齐」的订阅者：门控在项目就绪且未归档期间订阅。 */
const alignListeners = new Set<() => void>();
let recheckTimer: number | null = null;
let rechecking = false;
/** 核对读在途时又回到了标签页：这次读落定后紧接着再核对一次（在途的那次可能早于别处的切换被服务端处理）。 */
let recheckAgain = false;
/** 回到标签页后隔多久核对一次：visibilitychange 与 focus 通常接连触发，合并成一次读。 */
const RECHECK_DELAY_MS = 200;

/**
 * 把刚从服务端得知的当前项目记入认知（项目管理页每次拿到列表时调用，传列表里的 currentProjectId；空串忽略）：
 * 显式切换从平台层发起时，回滚的出发项目就是认知值。只在页面仍挂着时调它——卸载后晚到的响应不再代表本标签页看到的事实。
 */
export function noteServerCurrentProject(id: string): void {
  if (id) knownId = id;
}

/** 服务端明确拒绝（4xx）：请求没被接受，服务端的当前项目没变。网络错误 / 5xx 不知道生效没有。 */
const isRejection = (error: unknown): boolean =>
  error instanceof ApiError && error.status >= 400 && error.status < 500;

const selectProject = (id: string): Promise<unknown> =>
  apiRequest(`/api/v1/projects/${encodeURIComponent(id)}/select`, { method: 'POST' });

const notifyAlign = (): void => {
  for (const listener of [...alignListeners]) listener();
};

/**
 * 订阅「当前项目需要对齐」：显式切换以放弃 / 失败结局结束后、回到标签页核对之后调用，返回取消订阅函数。
 * 门控在项目就绪且未归档期间订阅，回调里为当前项目做一次视图同步——只有服务端确认可用的项目才会被同步。
 */
export function onProjectAlign(listener: () => void): () => void {
  alignListeners.add(listener);
  return () => {
    alignListeners.delete(listener);
  };
}

/**
 * 门控的视图同步：让服务端的当前项目等于给定项目；轮到自己时 stillShown() 为假（人已不显示那个项目）就跳过；永不 reject。
 */
export function syncCurrentProject(
  project: ProjectRef,
  stillShown: () => boolean,
): Promise<CurrentProjectSyncResult> {
  // 显式切换进行中、且目标不是它：直接丢弃，不排队——旧项目的后台重校验不能排在新选择后面。
  if (switching && switching.target !== project.id) return Promise.resolve({ status: 'skipped' });
  if (!inFlight && queue.length === 0 && knownId === project.id) return Promise.resolve({ status: 'synced' });
  return enqueue(project, 'view', stillShown);
}

function enqueue(
  project: ProjectRef,
  kind: SyncJobKind,
  stillShown: () => boolean,
): Promise<CurrentProjectSyncResult> {
  const latest = queue[queue.length - 1] ?? inFlight;
  if (latest && latest.project.id === project.id) {
    // 最近一次排队 / 在途的就是它：共用同一个请求。排队中的那一个换成最新调用方的判定（更早的那次重校验已作废）；
    // 显式切换接管排队中的视图请求（视图请求轮到自己时可能被跳过）。
    if (latest !== inFlight) {
      latest.stillShown = stillShown;
      if (kind === 'user') latest.kind = 'user';
    }
    return latest.done;
  }
  let settle!: SyncJob['settle'];
  const done = new Promise<CurrentProjectSyncResult>((resolve) => {
    settle = resolve;
  });
  queue.push({ project, kind, stillShown, epoch, done, settle });
  void drain();
  return done;
}

async function drain(): Promise<void> {
  if (inFlight) return;
  const job = queue.shift();
  if (!job) return;
  // 视图请求轮到自己时调用方已不显示那个项目（切到别的项目 / 回平台层），或显式切换的目标已是别的项目：跳过，
  // FIFO 里残留的旧项目请求不会短暂覆盖。用户请求（显式切换、回滚）不跳过。
  if (job.kind === 'view' && (!job.stillShown() || (switching && switching.target !== job.project.id))) {
    job.settle({ status: 'skipped' });
    void drain();
    return;
  }
  inFlight = job;
  const result: SettledResult = await selectProject(job.project.id).then(
    (): SettledResult => ({ status: 'synced' }),
    (error: unknown): SettledResult => ({ status: 'failed', error }),
  );
  inFlight = null;
  settledSeq += 1;
  if (job.epoch !== epoch) {
    // 壳层已卸载 / 账号已变化：上一个账号晚到的落定结果不写认知、不广播。
    job.settle(result);
    void drain();
    return;
  }
  // 成功 → 认知 = 该项目；失败：4xx 明确拒绝 → 服务端没变、认知不变，其余 → 未知。
  if (result.status === 'synced') knownId = job.project.id;
  else if (!isRejection(result.error)) knownId = null;
  if (result.status === 'synced') notifyProjectChanged(job.project);
  job.settle(result);
  void drain();
}

/**
 * 显式切换（顶栏切换器与「进入」共用）：发 select(target)——用户请求不跳过、不去重。
 * 落定后等待期间账号变化了（或壳层卸载）→ 不跳转、不对齐、不回滚，按失败（人已离开）交回调用方；
 * 其余：成功且等待期间人没导航走（plan.stayed()）才调用 plan.go()；成功但人导航走了 → 不跳转并对齐：先通知对齐订阅者
 * （门控在项目就绪且未归档期间订阅，回调里为正在显示的项目补一次视图同步），一个订阅者都没有才回滚到出发项目
 * （plan.origin，没给取认知值；出发项目未知或就是目标时无从 / 不必回滚）。失败：认知已由 drain 按规则处理，同样先通知
 * 对齐订阅者；错误交回调用方提示。
 */
export async function switchProject(target: ProjectRef, plan: ProjectSwitchPlan): Promise<ProjectSwitchResult> {
  if (switching) return { outcome: 'busy' };
  const startedEpoch = epoch;
  const origin = plan.origin ?? knownId;
  switching = { target: target.id };
  let outcome: ProjectSwitchResult['outcome'] = 'busy';
  try {
    const result = await enqueue(target, 'user', ALWAYS);
    // 等待期间账号变化（或壳层卸载）：select 是按上一个账号的会话处理成功的，不能当作本账号的切换结果——不跳转（不调用 go()，
    // 也就不把旧账号视角的项目快照写回刚清空的缓存），按「失败且人已离开」交回调用方（不提示）。判定与 finally 里的是同一个。
    if (startedEpoch !== epoch) {
      outcome = 'failed';
      return { outcome, moved: true, error: undefined };
    }
    if (result.status !== 'synced') {
      outcome = 'failed';
      const moved = !plan.stayed();
      return { outcome, moved, error: result.status === 'failed' ? result.error : undefined };
    }
    if (plan.stayed()) {
      outcome = 'done';
      plan.go();
      return { outcome };
    }
    outcome = 'abandoned';
    return { outcome };
  } finally {
    // 先清「切换进行中」再对齐：否则补发的视图同步又会被丢弃。
    switching = null;
    // 等待期间壳层卸载或账号变化了：不再对齐或回滚，免得拿不到会话还发一条写。
    const unmounted = startedEpoch !== epoch;
    if (!unmounted && (outcome === 'abandoned' || outcome === 'failed')) notifyAlign();
    if (!unmounted && outcome === 'abandoned' && alignListeners.size === 0 && origin !== null && origin !== target.id) {
      void enqueue({ id: origin, name: getCachedProject(origin)?.name ?? origin }, 'user', ALWAYS);
    }
  }
}

/**
 * 回到标签页（visibilitychange → visible / window focus）时调用：隔 RECHECK_DELAY_MS 核对一次；已排期就不重复；
 * 读在途就记一笔，由 recheck 落定后再排一次。
 */
export function scheduleCurrentProjectRecheck(): void {
  if (recheckTimer !== null) return;
  if (rechecking) {
    recheckAgain = true;
    return;
  }
  recheckTimer = window.setTimeout(() => {
    recheckTimer = null;
    void recheck();
  }, RECHECK_DELAY_MS);
}

/**
 * 读一次服务端当前项目（轻量读 GET /api/v1/projects/me/current）刷新认知，再通知对齐订阅者（由门控按需同步正在显示的项目）。
 * 读失败就不动；期间壳层重置过或有 select 落定，这次读已经过时，丢弃——不让旧读覆盖新写。
 */
async function recheck(): Promise<void> {
  rechecking = true;
  const startedEpoch = epoch;
  const startedSettled = settledSeq;
  let serverId: string | null = null;
  try {
    const payload = await apiRequest<{ projectId?: string | null } | null>(CURRENT_PROJECT_PATH);
    serverId = payload?.projectId || null;
  } catch {
    return;
  } finally {
    rechecking = false;
    // 读在途时又回到过标签页：在途的这次可能早于别处的切换被服务端处理，紧接着再核对一次；壳层已卸载就不再排。
    if (recheckAgain && startedEpoch === epoch) {
      recheckAgain = false;
      scheduleCurrentProjectRecheck();
    }
  }
  if (startedEpoch !== epoch || startedSettled !== settledSeq) return;
  // 原始指针为空而认知非空时不冲掉：这时认知只可能来自列表的回落值（列表接口的 currentProjectId 在指针为空时回落到第一个可见项目，
  // 轻量读不回落）或更早的同步，作为「进入」等待期间导航走时回滚的出发项目仍然成立——冲掉的话出发项目就丢了，服务端指针停在
  // 进入的那个项目上。视图同步的去重不受影响：页面显示的不是这个项目时照样会发 select。
  if (serverId !== null || knownId === null) knownId = serverId;
  // 核对之后总是通知对齐订阅者（没有订阅者就是空操作）：模块不读路由，是否需要补发由门控决定。
  notifyAlign();
}

/** 账号变化或壳层卸载时调用：认知、切换与排队中的请求整体重置；在途的那一个落定后不再写认知。回平台层不调它。 */
export function resetCurrentProjectSync(): void {
  knownId = null;
  switching = null;
  recheckAgain = false;
  epoch += 1;
  if (recheckTimer !== null) {
    window.clearTimeout(recheckTimer);
    recheckTimer = null;
  }
  for (const job of queue.splice(0)) job.settle({ status: 'skipped' });
}

// 账号变化（登出 / 会话失效 / /auth/me 换了账号）时由 AuthProvider 经 accountScope 调用：模块加载时登记一次。
onAccountCleared(resetCurrentProjectSync);
