/**
 * 对话消息列表的流式合并纯函数（零依赖叶子模块，apps/web/tests 用 node:test 直接驱动）。
 *
 * 进行中的 assistant 消息必须与已持久化消息同处一个按 id keyed 的列表：
 * 列表里已有同 id 消息就原位替换（审批续流 / 流式途中重拉详情），否则追加到末尾。
 * 流式结束（streamingMessage 置空）后，同一条消息以同一个 key 留在原位，React 原地复用行组件——
 * 插件草稿预览卡与其 T2 iframe 不会被卸载重建，避免开发完成那一刻预览整帧重载闪动（WHTEST-770）。
 * 若把流式消息渲染在列表之外的独立插槽，完成时它会从独立插槽卸载、再在列表里重新挂载，
 * 预览 iframe 随之销毁重建（高度回落 minHeight、签名 URL 重新加载），用户看到预览闪一下。
 */
export function mergeStreamingMessage<T extends { id: string }>(
  messages: readonly T[],
  streamingMessage: T | null | undefined,
): readonly T[] {
  if (!streamingMessage) return messages;
  const idx = messages.findIndex((msg) => msg.id === streamingMessage.id);
  if (idx >= 0) {
    return messages.map((msg, i) => (i === idx ? streamingMessage : msg));
  }
  return [...messages, streamingMessage];
}

/** 判断流式消息是否已有输出所需的最小字段（正文 / 思考 / 工具卡 / 停止状态）。 */
export type StreamOutputLike = {
  content?: string | null;
  thinking?: string | null;
  toolCalls?: readonly unknown[];
  status?: string;
};

/** 本回合是否已收到输出：正文、思考过程或工具卡任一到达。 */
export function hasStreamOutput(message: StreamOutputLike | null | undefined): boolean {
  return Boolean(
    message &&
      (message.content ||
        message.thinking ||
        (message.toolCalls && message.toolCalls.length > 0)),
  );
}

/**
 * 流式消息是否并入消息列表：已有输出，或已被停止。
 *
 * 首个输出之前被停止的回合（WHTEST-1225 / 1226）没有任何输出，但这条 status=stopped 的消息必须画出来，
 * 「对话已暂停」提示才有处可挂——否则用户只看到自己的提问，分不清是已停止还是丢答。
 */
export function shouldMergeStreamingMessage<T extends StreamOutputLike>(
  streamingMessage: T | null | undefined,
): boolean {
  return hasStreamOutput(streamingMessage) || streamingMessage?.status === 'stopped';
}

/**
 * 一条合并进列表的消息是否仍按「流式中」渲染（WHTEST-2645 口径收口）：
 * 必须是当前流式消息本人且尚未停止——用户点停止后本地立即置 status=stopped，等服务端落盘
 * 对齐期间不能再按流式渲染（扫光实时计时 / 工具行进行中），否则与「对话已暂停」同屏。
 * 完整对话页与快捷对话抽屉共用，调用方自配 hasStreamOutput / streamHasOutput 门槛。
 */
export function isMessageStreaming(
  streamingMessage: (StreamOutputLike & { id: string }) | null | undefined,
  messageId: string,
): boolean {
  return Boolean(
    streamingMessage && streamingMessage.id === messageId && streamingMessage.status !== 'stopped',
  );
}

/**
 * 消息列表在某一次提交里该画的会话详情（WHTEST-787）。
 *
 * mergeStreamingMessage 的同 key 原位复用有个前提：完成消息已在渲染数据源里。但 store 在 onDone 的
 * 同一次提交里原子置空 streamingMessage 并落下 completedSession，页面把 completedSession 写进 detail
 * 却要等被动 effect——中间这一次提交若仍画旧 detail（审批续流时就是审批暂停时的持久化副本，工具卡输出是
 * 「等待人工审批…」不含 draftPreview），extractDraftPreviews 为空，预览卡与 iframe 先卸载、effect 落
 * detail 后再重建，整帧重载闪动。
 *
 * 所以「已到达、尚未应用到 detail」的 completedSession 直接作为该次提交的消息源：判定与应用 completedSession
 * 的 effect 一致——同一会话且 completedSeq 尚未消费。effect 落定后 detail 与 completedSession 同源，
 * 列表 key 与槽位不变。切换会话那一次提交 ref 仍记着上一个会话（effect 稍后才重置），不算「尚未消费」，
 * 仍按原逻辑画 detail，不会把 completedSession 闪现一帧又撤回。
 */
export function resolveSessionDetail<T extends { id: string }>({
  activeId,
  detail,
  completedSession,
  applied,
  completedSeq,
}: {
  activeId: string | null;
  detail: T | null;
  completedSession: T | null | undefined;
  /** 已应用到 detail 的完成序号镜像（与 effect 共用同一个 ref）。 */
  applied: { id: string | null; seq: number };
  completedSeq: number;
}): T | null {
  if (
    activeId &&
    completedSession &&
    completedSession.id === activeId &&
    applied.id === activeId &&
    completedSeq > applied.seq
  ) {
    return completedSession;
  }
  return detail && detail.id === activeId ? detail : null;
}
