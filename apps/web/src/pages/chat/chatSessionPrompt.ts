/**
 * 会话各自记住所选的专题提示词（WHTEST-1241）的纯规则，零依赖：apps/web/tests 的 node 用例直接驱动。
 *
 * 根因：所选提示词此前只有服务端一份全局生效项（所有会话、所有用户共用），一个会话切换，其余会话跟着变。
 * 现在用户专题会话各自保存所选（会话上的 promptId）；主会话用专属的主会话提示词，系统执行会话
 * （主动唤醒、插件 AI 调用）沿用全局缺省——这两类的既有口径不变。
 */

/** 判定「谁的提示词」用到的会话字段（ChatSessionSummary 的子集）。 */
export interface SessionPromptFields {
  kind?: string;
  deletable?: boolean;
  origin?: string;
  sourcePlugin?: string;
  promptId?: string;
}

/** 判定会话来源：与服务端 resolve_session_origin 同口径（存量系统执行会话可能只带 sourcePlugin）。 */
export function isSystemExecutionSession(session: SessionPromptFields | null | undefined): boolean {
  if (!session) return false;
  return (
    session.origin === 'system' ||
    session.kind === 'system' ||
    Boolean((session.sourcePlugin || '').trim())
  );
}

/** 该会话是否自己记住所选的专题提示词：只有用户专题会话。 */
export function sessionPinsOwnPrompt(session: SessionPromptFields | null | undefined): boolean {
  if (!session) return false;
  if (session.kind === 'main' || session.deletable === false) return false;
  return !isSystemExecutionSession(session);
}

/** 在提示词抽屉里点选一条提示词时，这次选择写到哪：会话自己的字段，还是全局生效项。 */
export function promptSelectionTarget(
  session: SessionPromptFields | null | undefined,
): 'session' | 'global' {
  return sessionPinsOwnPrompt(session) ? 'session' : 'global';
}

/**
 * 在提示词抽屉里点选一条提示词后，这次选择怎么落地：两个出口由调用方注入（完整对话页与快捷对话
 * 抽屉各接各的接口与本地状态），判定只有这一份。
 */
export interface PromptSelectionDeps {
  /** 抽屉当前所在的会话 id；没有会话时只改全局生效项。 */
  sessionId?: string | null;
  /** 抽屉当前所在的会话（判定「写会话还是写全局」用到的字段）。 */
  session?: SessionPromptFields | null;
  /** 把所选提示词记到当前会话上；不提供时只改全局生效项。 */
  pinSessionPrompt?: (promptId: string) => Promise<void>;
  /** 切换全局生效项（主会话 / 系统执行会话的既有口径）。 */
  selectGlobalPrompt: (promptId: string) => Promise<void>;
}

/**
 * 点选一条专题提示词并落地，返回这次写到了哪。
 *
 * 用户专题会话只把所选记在它自己身上——服务端的模型回合与上下文面板都按会话取提示词，所以这里
 * 不动全局生效项（动了会带走系统执行会话与没有自选的会话）。主会话 / 系统执行会话 / 还没有会话
 * 切全局生效项，与界面「使用中」的判定（resolveSessionPromptId）同一口径。
 */
export async function applyPromptSelection(
  promptId: string,
  deps: PromptSelectionDeps,
): Promise<'session' | 'global'> {
  if (deps.sessionId && deps.pinSessionPrompt && promptSelectionTarget(deps.session) === 'session') {
    await deps.pinSessionPrompt(promptId);
    return 'session';
  }
  await deps.selectGlobalPrompt(promptId);
  return 'global';
}

/**
 * 当前会话生效的专题提示词 id。
 *
 * - 自己记了所选的用户专题会话：用它自己的；所选提示词已被删除 / 停用（不在可用清单里）时回落到全局生效项。
 * - 主会话 / 系统执行会话 / 还没有会话：全局生效项（既有口径）。
 * - 调用方还没拿到可用清单时（promptIds 省略）：只要会话记了 id 就认它。
 */
export function resolveSessionPromptId(
  session: SessionPromptFields | null | undefined,
  activePromptId: string,
  promptIds?: readonly string[],
): string {
  const fallback = (activePromptId || '').trim();
  if (!session || !sessionPinsOwnPrompt(session)) return fallback;
  const pinned = (session.promptId || '').trim();
  if (!pinned) return fallback;
  if (promptIds && !promptIds.includes(pinned)) return fallback;
  return pinned;
}
