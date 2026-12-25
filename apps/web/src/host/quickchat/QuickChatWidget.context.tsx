import { useEffect, useState } from 'react';
import { useTheme, type Language } from '../ThemeProvider';
import type { ToastTone } from '../Toast';
import { chatApi, useChatContext, useMemories, useWakeups } from '../../pages/chat/ChatPage.api';
import { useChatDataActions, useWakeupActions } from '../../pages/chat/ChatPage.actions';
import { ChatContextPanel } from '../../pages/chat/ChatPage.context';
import { MemoryEditorDialog, MemoryMarkdownDialog } from '../../pages/chat/ChatPage.memoryDialog';
import { WakeupEditorDialog, WakeupRunsDialog } from '../../pages/chat/ChatPage.wakeupDialog';
import { ConfirmDialog, type ConfirmSpec } from '../../pages/chat/ChatPage.ui';
import type {
  AgentWakeup,
  CanonicalMemoryType,
  ChatLayer,
  ChatMemory,
  ChatPrompt,
  ChatSessionDetail,
  PromptsResponse,
} from '../../pages/chat/ChatPage.types';

const PANE_LABEL: Record<Language, string> = { zh: '上下文与记忆', en: 'Context and memory' };

export interface QuickChatContextPaneProps {
  onClose: () => void;
  sessionId: string | null;
  model: string;
  layer: ChatLayer;
  projectId: string | null;
  /** 消息发送 / 审批处理进行中：与面板自身的写操作一起并入 busy（同完整页）。 */
  busy: boolean;
  activePrompt?: ChatPrompt;
  applyPrompts: (prompts: PromptsResponse) => void;
  reloadPrompts: () => void;
  onOpenPrompts: () => void;
  push: (message: string, tone?: ToastTone) => void;
  /** 立即执行唤醒后会话列表可能多出新会话：交给抽屉刷新列表。 */
  onSessionsChanged: () => void;
  onActiveSessionDetail: (session: ChatSessionDetail) => void;
  onMainSessionRead: () => void;
}

/**
 * 快捷对话抽屉的「上下文面板」：复用完整对话页的 ChatContextPanel（上下文 / 长期记忆 / 主动唤醒三页签）
 * 与它的四个弹窗，数据 hook 和写操作也走页面同一份（useChatContext / useMemories / useWakeups /
 * useChatDataActions / useWakeupActions），只是抽屉宽度放不下第三栏，按会话列表窄屏的同一手法覆盖在对话列上。
 * 只在打开时挂载（关掉就卸载，不在后台拉上下文 / 记忆 / 唤醒）。
 */
export function QuickChatContextPane({
  onClose,
  sessionId,
  model,
  layer,
  projectId,
  busy,
  activePrompt,
  applyPrompts,
  reloadPrompts,
  onOpenPrompts,
  push,
  onSessionsChanged,
  onActiveSessionDetail,
  onMainSessionRead,
}: QuickChatContextPaneProps) {
  const { language } = useTheme();
  const contextState = useChatContext(sessionId, model || undefined, layer, projectId);
  const [memoryType, setMemoryType] = useState<'all' | CanonicalMemoryType>('all');
  const memoriesState = useMemories(memoryType, '');
  const wakeupsState = useWakeups(true, projectId);
  const [paneBusy, setPaneBusy] = useState(false);
  const [confirm, setConfirm] = useState<ConfirmSpec | null>(null);
  const [memoryEditor, setMemoryEditor] = useState<{ open: true; target: ChatMemory | null } | null>(
    null,
  );
  const [memoryMdOpen, setMemoryMdOpen] = useState(false);
  const [wakeupEditor, setWakeupEditor] = useState<{ open: true; target: AgentWakeup | null } | null>(
    null,
  );
  const [wakeupRunsTarget, setWakeupRunsTarget] = useState<AgentWakeup | null>(null);
  const loadMemoryMarkdown = () => chatApi.getMemoryMarkdown();

  const {
    toggleFragment,
    toggleAutoTrim,
    compressHistory,
    compressing,
    saveMemory,
    extractMemory,
    togglePin,
    forgetMemory,
    toggleAutoMemory,
  } = useChatDataActions({
      sessionId,
      model,
      language,
      push,
      setBusy: setPaneBusy,
      setConfirm,
      applyContext: contextState.apply,
      reloadContext: contextState.reload,
      reloadMemories: memoriesState.reload,
      applyPrompts,
      reloadPrompts,
    });
  const { saveWakeup, toggleWakeup, runWakeupNow, deleteWakeup, runningWakeupId } = useWakeupActions({
    language,
    push,
    setBusy: setPaneBusy,
    setConfirm,
    reloadWakeups: wakeupsState.reload,
    reloadSessions: onSessionsChanged,
    activeSessionId: sessionId,
    onActiveSessionDetail,
    onMainSessionRead,
  });

  // Esc 先关面板（弹窗打开时让给弹窗）；抽屉自己的 Esc 处理在面板打开期间不关抽屉。
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !document.querySelector('dialog[open]')) {
        onClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [onClose]);

  return (
    <>
      <div className="qc-context-scrim" aria-hidden="true" onClick={onClose} />
      <aside className="qc-context-pane" id="qc-context-pane" aria-label={PANE_LABEL[language]}>
        <ChatContextPanel
          context={contextState.context}
          loading={contextState.loading}
          error={contextState.error}
          busy={busy || paneBusy}
          // WHTEST-856/849：压缩按钮只由压缩动作自己的状态驱动，不复用全局 busy（与完整页同口径）。
          compressing={compressing}
          memories={memoriesState.data}
          memoriesLoading={memoriesState.loading}
          memoriesError={memoriesState.error}
          memoryType={memoryType}
          activePrompt={activePrompt}
          onReload={contextState.reload}
          onReloadMemories={memoriesState.reload}
          onToggleFragment={(fragment) => void toggleFragment(fragment)}
          onToggleAutoTrim={(enabled) => void toggleAutoTrim(enabled)}
          onCompress={() => void compressHistory()}
          onMemoryTypeChange={setMemoryType}
          onCreateMemory={() => setMemoryEditor({ open: true, target: null })}
          onEditMemory={(memory) => setMemoryEditor({ open: true, target: memory })}
          onPreviewMemoryMd={() => setMemoryMdOpen(true)}
          onExtractMemory={() => void extractMemory()}
          onTogglePin={(memory) => void togglePin(memory)}
          onForgetMemory={forgetMemory}
          onToggleAutoMemory={(enabled) => void toggleAutoMemory(enabled)}
          wakeups={wakeupsState.data}
          wakeupsLoading={wakeupsState.loading}
          wakeupsError={wakeupsState.error}
          runningWakeupId={runningWakeupId}
          onReloadWakeups={wakeupsState.reload}
          onCreateWakeup={() => setWakeupEditor({ open: true, target: null })}
          onEditWakeup={(wakeup) => setWakeupEditor({ open: true, target: wakeup })}
          onToggleWakeup={(wakeup, enabled) => void toggleWakeup(wakeup, enabled)}
          onRunWakeup={(wakeup) => void runWakeupNow(wakeup)}
          onViewWakeupRuns={(wakeup) => setWakeupRunsTarget(wakeup)}
          onDeleteWakeup={deleteWakeup}
          onOpenPrompts={onOpenPrompts}
        />
      </aside>

      {wakeupEditor ? (
        <WakeupEditorDialog
          wakeup={wakeupEditor.target}
          templates={wakeupsState.data?.templates ?? []}
          projectId={projectId}
          onClose={() => setWakeupEditor(null)}
          onSubmit={saveWakeup}
        />
      ) : null}
      {wakeupRunsTarget ? (
        <WakeupRunsDialog wakeup={wakeupRunsTarget} onClose={() => setWakeupRunsTarget(null)} />
      ) : null}
      {memoryEditor ? (
        <MemoryEditorDialog
          memory={memoryEditor.target}
          onClose={() => setMemoryEditor(null)}
          onSubmit={saveMemory}
        />
      ) : null}
      {memoryMdOpen ? (
        <MemoryMarkdownDialog loadMarkdown={loadMemoryMarkdown} onClose={() => setMemoryMdOpen(false)} />
      ) : null}
      {confirm ? <ConfirmDialog spec={confirm} onClose={() => setConfirm(null)} /> : null}
    </>
  );
}
