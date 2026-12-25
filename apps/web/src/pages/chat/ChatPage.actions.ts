/**
 * LLM 对话页的数据写操作：上下文片段 / 自动裁剪 / 历史压缩、记忆固定与遗忘、
 * 系统提示词的切换与增删改。全部调用真实接口，异常统一翻译成中文提示。
 */
import { useCallback, useState } from 'react';
import type { ToastTone } from '../../host';
import type { Language } from '../../host/ThemeProvider';
import { chatApi, describeError } from './ChatPage.api';
import { isMainSession } from './chatMainSession';
import { applyPromptSelection } from './chatSessionPrompt';
import { chatLiveStore } from './chatEventStream';
import type {
  AgentWakeup,
  AgentWakeupDraft,
  ChatContextWindow,
  ChatMemory,
  ChatPrompt,
  ChatSessionDetail,
  ChatSessionSummary,
  ContextFragment,
  MemoryDraft,
  PromptDraft,
  PromptsResponse,
} from './ChatPage.types';
import type { ConfirmSpec } from './ChatPage.ui';

export interface ChatDataActionDeps {
  sessionId?: string | null;
  /** 当前会话（WHTEST-1241：用户专题会话把所选提示词记在自己身上；缺省沿用全局口径）。 */
  session?: ChatSessionSummary | null;
  /** 把所选提示词写到当前会话上；不提供时只改全局生效项。 */
  pinSessionPrompt?: (promptId: string) => Promise<void>;
  model?: string | null;
  /** 界面语言：提示条与确认框按它出文案（完整页与快捷抽屉各自传当前语言）。 */
  language: Language;
  push: (message: string, tone?: ToastTone) => void;
  setBusy: (busy: boolean) => void;
  setConfirm: (spec: ConfirmSpec | null) => void;
  applyContext: (context: ChatContextWindow) => void;
  reloadContext: () => void;
  reloadMemories: () => void;
  applyPrompts: (prompts: PromptsResponse) => void;
  reloadPrompts: () => void;
}

/** 数据写操作的提示条与确认框文案双语（WHTEST-2580；带对象名的走模板函数）。 */
const DATA_ACTION_COPY: Record<Language, {
  autoTrimOn: string;
  autoTrimOff: string;
  compressedReleased: (tokensK: number) => string;
  compressed: string;
  memoryUpdated: (name: string) => string;
  memorySaved: (name: string) => string;
  memoryExtracted: (count: number, name: string) => string;
  memoryPinned: string;
  memoryUnpinned: string;
  forgetTitle: string;
  forgetDesc: (name: string) => string;
  forgetConfirm: string;
  forgotten: string;
  autoMemoryOn: string;
  autoMemoryOff: string;
  promptSwitched: (name: string) => string;
  promptCreated: (name: string) => string;
  promptSaved: (name: string) => string;
  promptReset: (name: string) => string;
  promptDuplicated: (name: string) => string;
  promptDeleted: (name: string) => string;
}> = {
  zh: {
    autoTrimOn: '已开启自动压缩',
    autoTrimOff: '已关闭自动压缩',
    compressedReleased: (tokensK) => `已压缩历史消息，释放 ${tokensK}K`,
    compressed: '已压缩历史消息',
    memoryUpdated: (name) => `已更新记忆「${name}」`,
    memorySaved: (name) => `已保存记忆「${name}」`,
    memoryExtracted: (count, name) => `已抽取 ${count} 条记忆：${name}`,
    memoryPinned: '已固定该记忆',
    memoryUnpinned: '已取消固定',
    forgetTitle: '遗忘这条记忆',
    forgetDesc: (name) => `「${name}」遗忘后不再参与召回，且无法恢复。`,
    forgetConfirm: '遗忘记忆',
    forgotten: '已遗忘该记忆',
    autoMemoryOn: '已开启自动记忆',
    autoMemoryOff: '已关闭自动记忆',
    promptSwitched: (name) => `已切换为「${name}」`,
    promptCreated: (name) => `已新建提示词「${name}」`,
    promptSaved: (name) => `已保存「${name}」`,
    promptReset: (name) => `已恢复「${name}」为系统默认`,
    promptDuplicated: (name) => `已复制为「${name}」`,
    promptDeleted: (name) => `已删除提示词「${name}」`,
  },
  en: {
    autoTrimOn: 'Auto compaction enabled',
    autoTrimOff: 'Auto compaction disabled',
    compressedReleased: (tokensK) => `History compacted; released ${tokensK}K`,
    compressed: 'History compacted',
    memoryUpdated: (name) => `Memory "${name}" updated`,
    memorySaved: (name) => `Memory "${name}" saved`,
    memoryExtracted: (count, name) => `Extracted ${count} ${count === 1 ? 'memory' : 'memories'}: ${name}`,
    memoryPinned: 'Memory pinned',
    memoryUnpinned: 'Pin removed',
    forgetTitle: 'Forget this memory?',
    forgetDesc: (name) => `After forgetting, "${name}" no longer participates in recall and cannot be recovered.`,
    forgetConfirm: 'Forget memory',
    forgotten: 'Memory forgotten',
    autoMemoryOn: 'Auto memory enabled',
    autoMemoryOff: 'Auto memory disabled',
    promptSwitched: (name) => `Switched to "${name}"`,
    promptCreated: (name) => `Prompt "${name}" created`,
    promptSaved: (name) => `"${name}" saved`,
    promptReset: (name) => `"${name}" restored to the system default`,
    promptDuplicated: (name) => `Duplicated as "${name}"`,
    promptDeleted: (name) => `Prompt "${name}" deleted`,
  },
};

function truncate(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

export function useChatDataActions(deps: ChatDataActionDeps) {
  const {
    sessionId,
    session,
    pinSessionPrompt,
    model,
    language,
    push,
    setBusy,
    setConfirm,
    applyContext,
    reloadContext,
    reloadMemories,
    applyPrompts,
    reloadPrompts,
  } = deps;
  const copy = DATA_ACTION_COPY[language];
  const notifyError = (err: unknown) => push(describeError(err), 'error');

  const toggleFragment = async (fragment: ContextFragment) => {
    setBusy(true);
    try {
      applyContext(await chatApi.toggleFragment(fragment.id, sessionId, model));
    } catch (err) {
      notifyError(err);
    } finally {
      setBusy(false);
    }
  };

  const toggleAutoTrim = async (enabled: boolean) => {
    setBusy(true);
    try {
      applyContext(await chatApi.setAutoTrim(enabled, sessionId, model));
      push(enabled ? copy.autoTrimOn : copy.autoTrimOff, 'success');
    } catch (err) {
      notifyError(err);
    } finally {
      setBusy(false);
    }
  };

  // 压缩动作自己的进行中状态（WHTEST-856 / WHTEST-849）：右栏「压缩」按钮只看它，不复用全局 busy——
  // 片段开关 / 自动裁剪 / 记忆抽取等共用 busy 的动作进行时，不得误显示「压缩中」或禁用压缩。
  const [compressing, setCompressing] = useState(false);

  const compressHistory = async () => {
    setBusy(true);
    setCompressing(true);
    try {
      const next = await chatApi.compressHistory(sessionId, model);
      applyContext(next);
      push(
        typeof next.releasedTokensK === 'number'
          ? copy.compressedReleased(next.releasedTokensK)
          : copy.compressed,
        'success',
      );
    } catch (err) {
      notifyError(err);
    } finally {
      setCompressing(false);
      setBusy(false);
    }
  };

  const saveMemory = async (draft: MemoryDraft, editId?: string) => {
    setBusy(true);
    try {
      const saved = editId
        ? await chatApi.updateMemory(editId, draft)
        : await chatApi.createMemory(draft);
      reloadMemories();
      reloadContext();
      push(
        editId
          ? copy.memoryUpdated(truncate(saved.title || saved.text, 24))
          : copy.memorySaved(truncate(saved.title || saved.text, 24)),
        'success',
      );
    } finally {
      setBusy(false);
    }
  };

  const extractMemory = async () => {
    setBusy(true);
    try {
      const result = await chatApi.extractMemory(sessionId);
      reloadMemories();
      reloadContext();
      const count = result.extractedItems?.length || 1;
      push(copy.memoryExtracted(count, truncate(result.extracted.title || result.extracted.text, 24)), 'success');
    } catch (err) {
      notifyError(err);
    } finally {
      setBusy(false);
    }
  };

  const togglePin = async (memory: ChatMemory) => {
    setBusy(true);
    try {
      const updated = await chatApi.pinMemory(memory.id);
      reloadMemories();
      reloadContext();
      push(updated.pinned ? copy.memoryPinned : copy.memoryUnpinned, 'success');
    } catch (err) {
      notifyError(err);
    } finally {
      setBusy(false);
    }
  };

  const forgetMemory = (memory: ChatMemory) =>
    setConfirm({
      title: copy.forgetTitle,
      description: copy.forgetDesc(truncate(memory.title || memory.text, 42)),
      confirmLabel: copy.forgetConfirm,
      danger: true,
      run: async () => {
        await chatApi.forgetMemory(memory.id);
        reloadMemories();
        reloadContext();
        push(copy.forgotten, 'warning');
      },
    });

  const toggleAutoMemory = async (enabled: boolean) => {
    setBusy(true);
    try {
      await chatApi.setAutoMemory(enabled);
      reloadMemories();
      push(enabled ? copy.autoMemoryOn : copy.autoMemoryOff, 'success');
    } catch (err) {
      notifyError(err);
    } finally {
      setBusy(false);
    }
  };

  const selectPrompt = async (prompt: ChatPrompt) => {
    // WHTEST-1241：用户专题会话只把所选记在自己身上——服务端的回合与上下文面板都按会话取提示词，
    // 这里不再动全局生效项；主会话 / 系统执行会话沿用全局口径（判定与落地都在 applyPromptSelection）。
    await applyPromptSelection(prompt.id, {
      sessionId,
      session,
      pinSessionPrompt,
      selectGlobalPrompt: async (promptId) => applyPrompts(await chatApi.selectPrompt(promptId)),
    });
    reloadContext();
    push(copy.promptSwitched(prompt.name), 'success');
  };

  const createPrompt = async (promptDraft: PromptDraft) => {
    const created = await chatApi.createPrompt(promptDraft);
    reloadPrompts();
    reloadContext();
    push(copy.promptCreated(created.name), 'success');
  };

  const updatePrompt = async (id: string, promptDraft: PromptDraft) => {
    const updated = await chatApi.updatePrompt(id, promptDraft);
    reloadPrompts();
    reloadContext();
    push(copy.promptSaved(updated.name), 'success');
  };

  const resetMainPrompt = async () => {
    const restored = await chatApi.resetMainPrompt();
    reloadPrompts();
    reloadContext();
    push(copy.promptReset(restored.name), 'success');
  };

  const duplicatePrompt = async (prompt: ChatPrompt) => {
    const copyName = await chatApi.duplicatePrompt(prompt.id);
    reloadPrompts();
    push(copy.promptDuplicated(copyName.name), 'success');
  };

  const deletePrompt = async (prompt: ChatPrompt) => {
    await chatApi.deletePrompt(prompt.id);
    reloadPrompts();
    reloadContext();
    push(copy.promptDeleted(prompt.name), 'warning');
  };

  return {
    toggleFragment,
    toggleAutoTrim,
    compressHistory,
    compressing,
    saveMemory,
    extractMemory,
    togglePin,
    forgetMemory,
    toggleAutoMemory,
    selectPrompt,
    createPrompt,
    updatePrompt,
    resetMainPrompt,
    duplicatePrompt,
    deletePrompt,
  };
}

export interface WakeupActionDeps {
  language: Language;
  push: (message: string, tone?: ToastTone) => void;
  setBusy: (busy: boolean) => void;
  setConfirm: (spec: ConfirmSpec | null) => void;
  reloadWakeups: () => void;
  reloadSessions: () => void;
  activeSessionId: string | null;
  /** 立即执行的唤醒落在当前会话时，把返回的会话详情交给宿主（完整页 / 快捷抽屉各自更新自己的详情态）。 */
  onActiveSessionDetail: (session: ChatSessionDetail) => void;
  /** 目标为主会话时清全局未读；非主会话由本 hook 只清该会话未读并走通用已读接口（WHTEST-958 / 957）。 */
  onMainSessionRead: () => void;
}

/**
 * 主动唤醒规则的写操作（新建 / 编辑 / 启停 / 立即执行 / 删除）。
 * 完整对话页与快捷抽屉的上下文面板共用：调用点只提供反馈与刷新回调，规则本身只有这一份。
 */
export function useWakeupActions(deps: WakeupActionDeps) {
  const {
    language,
    push,
    setBusy,
    setConfirm,
    reloadWakeups,
    reloadSessions,
    activeSessionId,
    onActiveSessionDetail,
    onMainSessionRead,
  } = deps;
  const [runningWakeupId, setRunningWakeupId] = useState<string | null>(null);

  const saveWakeup = useCallback(
    async (draft: AgentWakeupDraft, editId?: string) => {
      if (editId) {
        await chatApi.updateWakeup(editId, draft);
        push(language === 'en' ? 'Wakeup rule updated' : '已更新主动唤醒规则', 'success');
      } else {
        await chatApi.createWakeup(draft);
        push(language === 'en' ? 'Wakeup rule created' : '已创建主动唤醒规则', 'success');
      }
      reloadWakeups();
    },
    [language, push, reloadWakeups],
  );

  const toggleWakeup = useCallback(
    async (wk: AgentWakeup, enabled: boolean) => {
      setBusy(true);
      try {
        await chatApi.updateWakeup(wk.id, { enabled });
        reloadWakeups();
      } catch (err) {
        push(describeError(err), 'error');
      } finally {
        setBusy(false);
      }
    },
    [push, reloadWakeups, setBusy],
  );

  // 「立即运行」不置全局 busy：运行态只由 runningWakeupId 表达（与主干完整页一致，长任务不锁整页）。
  const runWakeupNow = useCallback(
    async (wk: AgentWakeup) => {
      setRunningWakeupId(wk.id);
      try {
        const res = await chatApi.runWakeupNow(wk.id);
        reloadWakeups();
        reloadSessions();
        if (res.status === 'succeeded') {
          if (res.session && res.session.id === activeSessionId) {
            onActiveSessionDetail(res.session);
            // 与 live 事件路径同口径（WHTEST-958 / 957）：目标为主会话才清全局未读；系统执行等
            // 非主会话只清该会话未读并走通用已读接口，不能误清主会话角标。
            if (isMainSession(res.session)) {
              onMainSessionRead();
            } else {
              chatLiveStore.setSessionUnread(res.session.id, 0);
              chatApi.markSessionRead(res.session.id).catch(() => {
                /* 标记已读失败时不打断当前浏览 */
              });
            }
          }
          push(
            language === 'en' ? `Ran "${wk.name}"` : `已执行「${wk.name}」`,
            'success',
          );
        } else {
          push(
            res.run?.errorMessage ||
              (language === 'en' ? `Wakeup finished with status: ${res.status}` : `规则执行状态：${res.status}`),
            res.status === 'failed' ? 'error' : 'info',
          );
        }
      } catch (err) {
        push(describeError(err), 'error');
      } finally {
        setRunningWakeupId((prev) => (prev === wk.id ? null : prev));
      }
    },
    [
      activeSessionId,
      language,
      onActiveSessionDetail,
      onMainSessionRead,
      push,
      reloadSessions,
      reloadWakeups,
    ],
  );

  const deleteWakeup = useCallback(
    (wk: AgentWakeup) => {
      setConfirm({
        title: language === 'en' ? 'Delete wakeup rule?' : '删除主动唤醒规则？',
        description:
          language === 'en'
            ? `Delete "${wk.name}" and its execution history?`
            : `确定删除「${wk.name}」及其执行历史？`,
        confirmLabel: language === 'en' ? 'Delete' : '删除',
        danger: true,
        run: async () => {
          await chatApi.deleteWakeup(wk.id);
          reloadWakeups();
          push(language === 'en' ? 'Wakeup rule deleted' : '已删除主动唤醒规则', 'success');
        },
      });
    },
    [language, push, reloadWakeups, setConfirm],
  );

  return { saveWakeup, toggleWakeup, runWakeupNow, deleteWakeup, runningWakeupId };
}
