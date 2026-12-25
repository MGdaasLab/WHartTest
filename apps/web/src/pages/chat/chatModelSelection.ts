/**
 * 对话输入区「所选模型」的恢复链（WHTEST-707 单一事实源，零依赖叶子模块）。
 *
 * 口径：所选模型按会话保存与恢复——显式选择即写进会话（服务端持久化），显示永远从会话快照推导：
 *   会话持久化的模型（须在当前模型池）→ 新对话草稿模型（还没落库的新对话里显式选过的）→ 池默认。
 * 完整对话页、快捷对话抽屉、新建会话都走这一条链路；这里没有任何「已同步」标记位：
 * 刷新、切换会话、项目切换、另一处界面改了模型，都只是拿最新快照重新推导一遍。
 */

export interface ChatModelSelectionInput<T extends ChatModelOption> {
  /** 当前作用域下可用的模型（已按启用 / 对话类型筛过）。 */
  models: readonly T[];
  /** 模型池默认模型（名称或 id，服务端下发）。 */
  defaultChatModel: string;
  /**
   * 当前会话持久化的模型：
   * - undefined：这一会话的服务端快照还没到（不知道它选过什么）；
   * - null / ''：快照到了，会话没有持久化模型（旧会话，或还没落库的新对话）。
   */
  sessionModel: string | null | undefined;
  /** 当前作用域的模型池是否还在加载（切换项目作用域时，会话所选的模型可能要等新池到达）。 */
  modelsLoading: boolean;
  /** 还没落库的新对话里显式选过的模型（按账号 × 层 × 项目记）。 */
  draftModel: string | null;
  /** 上一次推导出的选择：快照未到 / 池未就位时沿用，不闪成别的模型。 */
  previous: string;
}

export interface ChatModelOption {
  id: string;
  name: string;
  isDefault?: boolean;
}

/**
 * 推导输入区此刻显示的模型；返回 null 表示还定不下来（模型池为空，或会话快照未到且没有可沿用的显示）。
 *
 * 会话所选模型不在当前池里时：池还在加载就沿用上一次的显示（不闪成默认），池已就位仍没有才回落默认——
 * 回落只影响显示，不写回会话：换回能用到它的层 / 项目，会话里记的还是用户选的那一个。
 */
export function resolveChatModelSelection<T extends ChatModelOption>(
  input: ChatModelSelectionInput<T>,
): T | null {
  const { models, defaultChatModel, sessionModel, modelsLoading, draftModel, previous } = input;
  if (models.length === 0) return null;
  if (sessionModel === undefined) {
    return previous ? (models.find((m) => m.id === previous) ?? null) : null;
  }
  if (sessionModel) {
    const persisted = models.find((m) => m.id === sessionModel);
    if (persisted) return persisted;
    if (modelsLoading) {
      return previous ? (models.find((m) => m.id === previous) ?? null) : null;
    }
  } else if (draftModel) {
    const draft = models.find((m) => m.id === draftModel);
    if (draft) return draft;
  }
  return (
    models.find((m) => m.isDefault) ??
    models.find((m) => m.name === defaultChatModel || m.id === defaultChatModel) ??
    models[0]
  );
}
