import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ChatLayer, ChatModelOption } from './ChatPage.types';
import { chatApi } from './ChatPage.api';
import { chatStreamStore } from './ChatStreamStore';
import { draftModelScopeKey, loadDraftModel, saveDraftModel } from './chatDraftModel';
import { resolveChatModelSelection } from './chatModelSelection';

/**
 * 「所选模型按会话保存与恢复」的唯一入口（WHTEST-707）：完整对话页与快捷对话抽屉共用。
 *
 * - 显示：从当前会话的服务端快照推导（见 chatModelSelection），不另存一份选择状态；
 * - 选择：会话已落库 → 立刻改本地快照并经 PATCH /sessions/{id} 写进会话（服务端持久化）；
 *   任何选择都同时记为该作用域「最近一次显式选择」（草稿模型），之后开的新对话从它开始，会话创建时随请求写进会话；
 *   发送消息时服务端仍会按实际使用的模型再写一次，三处永远是同一个值。
 */
export function useChatModelSelection<T extends ChatModelOption>({
  models,
  defaultChatModel,
  modelsLoading,
  sessionId,
  sessionModel,
  layer,
  projectId,
  userId,
}: {
  models: readonly T[];
  defaultChatModel: string;
  modelsLoading: boolean;
  sessionId: string | null;
  sessionModel: string | null | undefined;
  layer: ChatLayer;
  projectId: string | null;
  userId: string | null;
}): {
  selectedModel: T | null;
  selectedModelId: string;
  /** 显式选择模型（输入区选模型器）。 */
  selectModel: (modelId: string) => void;
} {
  const scopeKey = draftModelScopeKey(userId, layer, projectId);
  // 这一作用域下最近一次显式选择的模型（内存镜像 + localStorage）：还没落库的新对话以它为准，
  // 没选过才是池默认。刷新、换标签页后仍从存储读回同一个值。
  const [draftOverride, setDraftOverride] = useState<string | null>(null);
  useEffect(() => {
    // 换了作用域（切层 / 切项目 / 换账号）：内存里的不再沿用，读该作用域自己记的那一个。
    setDraftOverride(null);
  }, [scopeKey]);
  const draftModel = draftOverride ?? loadDraftModel(scopeKey);
  const previousRef = useRef('');
  const selectedModel = useMemo(
    () =>
      resolveChatModelSelection({
        models,
        defaultChatModel,
        sessionModel,
        modelsLoading,
        draftModel,
        previous: previousRef.current,
      }),
    [models, defaultChatModel, sessionModel, modelsLoading, draftModel],
  );
  useEffect(() => {
    if (selectedModel) previousRef.current = selectedModel.id;
  }, [selectedModel]);

  const latestRef = useRef({ sessionId, scopeKey, selectedModelId: '' });
  latestRef.current = { sessionId, scopeKey, selectedModelId: selectedModel?.id ?? '' };

  const selectModel = useCallback((modelId: string) => {
    const { sessionId: activeId, scopeKey: key } = latestRef.current;
    if (!modelId) return;
    // 记为该作用域最近一次显式选择：之后开的每一段新对话都从它开始，而不是回到默认。
    setDraftOverride(modelId);
    saveDraftModel(key, modelId);
    if (activeId) {
      // 已落库的会话：先改本地快照（选择立即生效），再写回会话；写失败时发送消息还会按所选模型再写一次。
      chatStreamStore.emitModelPatch(activeId, modelId);
      void chatApi
        .updateSessionModel(activeId, modelId)
        .then(() => chatStreamStore.notifySessionListChanged())
        .catch(() => {
          /* 选择落库失败不影响本地选择，发送消息时服务端仍会按所选模型持久化一次 */
        });
    }
  }, []);

  return { selectedModel, selectedModelId: selectedModel?.id ?? '', selectModel };
}