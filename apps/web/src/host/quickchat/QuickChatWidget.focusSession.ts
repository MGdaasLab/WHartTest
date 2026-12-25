/**
 * 快捷对话抽屉打开那一刻的「正在生成会话」自动定位判定（纯函数、零依赖，node --test 可直接加载）。
 *
 * 用户诉求：插件（如 UI 自动化 AI 生成用例）与系统执行发起的生成跑在独立会话里，生成进行中
 * 点开快捷对话抽屉默认落在主对话，用户看不到正在干活的会话。判定规则：
 * - 没有正在生成（sending / 流式中）的会话 → 返回 null，调用方不动（维持现状：默认 / 上次所在会话）；
 * - 有多个正在生成 → 取「最近开始生成」的那一个：优先按首次观察到进入生成态的时间（抽屉宿主
 *   常驻挂载、持续记录），没记录的（宿主挂载前已在生成）视为更老；多个都无记录时按会话列表
 *   顺序兜底（服务端按更新时间降序、主会话置顶，越靠前越近活跃）；
 * - 最近开始生成的就是主会话 → 返回 null（行为不变：主会话本来就是默认落点，不额外跳转）；
 * - 正在生成的会话尚未出现在会话列表（生成刚发起、列表刷新延迟）→ 照常返回该 id，调用方按 id
 *   走与点击会话行相同的激活链路（详情按 id 拉取，不依赖列表项），不会报错。
 */

/** 判定所需的最小会话结构（与 ChatSessionSummary 的 id / kind / deletable 同形）。 */
export interface AutoFocusSessionCandidate {
  id: string;
  /** main = 常驻主会话；system = 系统执行会话；topic / 缺省 = 普通专题会话。 */
  kind?: 'main' | 'topic' | 'system';
  /** 服务端声明是否允许删除（主会话恒为 false）。 */
  deletable?: boolean;
}

/** 与 chatMainSession.isMainSession 同一口径的最小判定。 */
function isMainCandidate(session: AutoFocusSessionCandidate): boolean {
  return session.kind === 'main' || session.deletable === false;
}

/**
 * 在 sendingIds 里挑「最近开始生成」的非主会话；没有可跳的返回 null。
 * startedAt 是「会话 id → 首次观察到进入生成态的时间（ms）」；缺记录按 -Infinity（更老）参与比较。
 */
export function pickLatestGeneratingSession(
  sendingIds: ReadonlySet<string>,
  sessions: readonly AutoFocusSessionCandidate[],
  startedAt: ReadonlyMap<string, number>,
): string | null {
  if (sendingIds.size === 0) return null;
  const listIndex = new Map<string, number>();
  sessions.forEach((session, index) => {
    if (!listIndex.has(session.id)) listIndex.set(session.id, index);
  });
  let best: { id: string; started: number; index: number } | null = null;
  for (const id of sendingIds) {
    const started = startedAt.get(id) ?? Number.NEGATIVE_INFINITY;
    const index = listIndex.get(id) ?? Number.NEGATIVE_INFINITY;
    if (!best || started > best.started || (started === best.started && index < best.index)) {
      best = { id, started, index };
    }
  }
  if (!best) return null;
  const winner = sessions.find((item) => item.id === best.id);
  // 正在生成的就是主会话：行为不变，不跳（也不回退去跳更老的生成会话）。
  if (winner && isMainCandidate(winner)) return null;
  return best.id;
}
