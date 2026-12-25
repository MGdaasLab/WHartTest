import type React from 'react';
import { useState } from 'react';
import type { Language } from '../ThemeProvider';
import {
  ChatConfigPopover,
  type ChatConfigLabels,
} from '../../pages/chat/ChatConfigPopover';
import {
  ChatComposerActionSlot,
  ChatComposerStatusTray,
  useComposerSlotNotices,
} from '../../pages/chat/ChatComposerPluginSlots';
import { useChatComposerVoice } from '../../pages/chat/ChatComposerVoiceAction';
import { ChatApprovalPolicyPicker } from '../../pages/chat/ChatApprovalPolicyPicker';
import { ChatComposerAddMenu } from '../../pages/chat/ChatComposerAddMenu';
import {
  ChatComposerImageStrip,
  extractClipboardImages,
  extractDroppedImages,
} from '../../pages/chat/ChatImageAttachments';
import { ChatComposerDocumentStrip } from '../../pages/chat/ChatDocumentAttachments';
import { ChatNodePicker } from '../../pages/chat/ChatNodePicker';
import { ChatTaskBoardBar } from '../../pages/chat/ChatTaskBoardBar';
import { ChatProjectPill, ChatPromptTrigger } from '../../pages/chat/ChatPage.composer';
import { ChatSendWithContextRing } from '../../pages/chat/ChatSendWithContextRing';
import type {
  ChatContextWindow,
  ChatDocumentAttachment,
  ChatImageAttachment,
  ChatModelOption,
} from '../../pages/chat/ChatPage.types';
import type { ExecutionNode } from '../../pages/nodes/Nodes.types';
import type { QuickChatCopy } from './QuickChatWidget.copy';
import { Input } from 'antd';
import { Astroid } from 'lucide-react';
type TextAreaRef = React.ComponentRef<typeof Input.TextArea>;


export function QuickChatComposer({
  sessionId = null,
  sessionSwitchSeq,
  creatingSession = false,
  inputRef,
  language,
  t,
  drawerWidth,
  draft,
  onDraftChange,
  pendingImages,
  pendingDocuments = [],
  effectiveImageNotice,
  documentNotice,
  documentsBusy = false,
  visionEnabled,
  sending,
  canSendMessage,
  canPluginBuilder,
  builderActive,
  onToggleBuilder,
  onlineNodes = [],
  selectedNodeId = '',
  onNodeIdChange,
  approvalPolicy = '',
  defaultApprovalPolicy = '写操作需审批',
  onApprovalPolicyChange,
  promptName,
  projectName,
  sessionStarted = false,
  onOpenPrompts,
  models,
  selectedModelId,
  onModelChange,
  thinkingOptions,
  activeThinkingLevel,
  onThinkingLevelChange,
  configLabels,
  onAddImages,
  onRemoveImage,
  onAddDocuments,
  onRemoveDocument,
  onVisionDisabledPaste,
  onSend,
  onAutoSend,
  onStop,
  context = null,
}: {
  sessionId?: string | null;
  sessionSwitchSeq?: number;
  creatingSession?: boolean;
  inputRef: React.RefObject<TextAreaRef>;
  language: Language;
  t: QuickChatCopy;
  drawerWidth: number;
  draft: string;
  onDraftChange: (next: string) => void;
  pendingImages: ChatImageAttachment[];
  pendingDocuments?: ChatDocumentAttachment[];
  effectiveImageNotice: string | null;
  documentNotice?: string | null;
  documentsBusy?: boolean;
  visionEnabled: boolean;
  sending: boolean;
  canSendMessage: boolean;
  canPluginBuilder: boolean;
  builderActive: boolean;
  onToggleBuilder: (next: boolean) => void;
  onlineNodes?: ExecutionNode[];
  selectedNodeId?: string;
  onNodeIdChange?: (nodeId: string) => void;
  approvalPolicy?: string;
  defaultApprovalPolicy?: string;
  onApprovalPolicyChange?: (policy: string) => void;
  promptName?: string;
  /** 当前项目名（项目层由 useProjectLayer() 下发，回落会话绑定快照）：空会话态在提示词胶囊前渲染纯展示胶囊；为空不渲染。 */
  projectName?: string;
  /** 会话是否已有消息（含发送中）：true 时胶囊由抽屉头部标题旁承载，composer 不再渲染。 */
  sessionStarted?: boolean;
  onOpenPrompts?: () => void;
  models: ChatModelOption[];
  selectedModelId: string;
  onModelChange: (modelId: string) => void;
  thinkingOptions: string[];
  activeThinkingLevel: string;
  onThinkingLevelChange: (level: string) => void;
  configLabels: ChatConfigLabels;
  onAddImages: (files: File[]) => void;
  onRemoveImage: (id: string) => void;
  onAddDocuments?: (files: File[]) => void;
  onRemoveDocument?: (id: string) => void;
  onVisionDisabledPaste: () => void;
  onSend: () => void;
  onAutoSend?: (text: string) => void | boolean | Promise<unknown>;
  onStop: () => void;
  context?: ChatContextWindow | null;
}) {
  const [dragOver, setDragOver] = useState(false);
  const slotNotices = useComposerSlotNotices();
  const busySending = Boolean(sending || creatingSession);
  const canAutoSend =
    !busySending &&
    !(pendingImages.length > 0 && !visionEnabled) &&
    (draft.trim().length > 0 || pendingImages.length > 0 || pendingDocuments.length > 0);
  const showNodePicker = onlineNodes.length > 0 || Boolean(selectedNodeId);
  const voice = useChatComposerVoice({
    surface: 'quickchat',
    sessionId,
    sessionSwitchSeq,
    textareaRef: inputRef,
    value: draft,
    onChange: onDraftChange,
    canAutoSend,
    onAutoSend,
    sending,
    creatingSession,
    disabled: busySending,
    language,
  });

  const promptTriggerLabel = promptName || t.promptDefault;

  const hasDraggedFiles = (event: React.DragEvent) =>
    Array.from(event.dataTransfer?.types ?? []).includes('Files');

  const handleComposerPaste = (event: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const files = extractClipboardImages(event);
    if (files.length === 0) return;
    event.preventDefault();
    if (sending) return;
    if (!visionEnabled) {
      onVisionDisabledPaste();
      return;
    }
    onAddImages(files);
  };

  const handleComposerDragOver = (event: React.DragEvent<HTMLDivElement>) => {
    if (!hasDraggedFiles(event)) return;
    event.preventDefault();
    if (visionEnabled && !sending) setDragOver(true);
  };

  const handleComposerDragLeave = (event: React.DragEvent<HTMLDivElement>) => {
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
      setDragOver(false);
    }
  };

  const handleComposerDrop = (event: React.DragEvent<HTMLDivElement>) => {
    if (!hasDraggedFiles(event)) return;
    event.preventDefault();
    setDragOver(false);
    if (sending) return;
    const files = extractDroppedImages(event);
    if (files.length === 0) return;
    if (!visionEnabled) {
      onVisionDisabledPaste();
      return;
    }
    onAddImages(files);
  };

  return (
    <footer className="qc-popover-foot">
      <ChatComposerStatusTray
        surface="quickchat"
        voice={voice}
        notices={slotNotices.items}
        onDismissNotice={slotNotices.remove}
        language={language}
      />
      {/* 当前项目显示胶囊（纯展示）在前、提示词触发胶囊在后：空会话态同置于对话盒子
          （带边框输入容器）外上方一行（盒子边框之外、左对齐），对话态移到抽屉头部标题旁。 */}
      {!builderActive && onOpenPrompts && !sessionStarted ? (
        <div className="qc-composer-top">
          {projectName ? <ChatProjectPill name={projectName} /> : null}
          <ChatPromptTrigger
            label={promptTriggerLabel}
            title={promptTriggerLabel}
            ariaLabel={promptTriggerLabel}
            icon={<Astroid />}
            onClick={onOpenPrompts}
          />
        </div>
      ) : null}
      <ChatTaskBoardBar
        sessionId={sessionId}
        sending={sending}
        language={language}
        variant="quickchat"
      />
      <div
        className={`qc-composer-box${builderActive ? ' qc-composer-box--builder' : ''}${dragOver ? ' is-dragover' : ''}`}
        data-onboarding="quickchat-composer"
        onDragOver={handleComposerDragOver}
        onDragLeave={handleComposerDragLeave}
        onDrop={handleComposerDrop}
      >
        {onRemoveDocument ? (
          <ChatComposerDocumentStrip
            documents={pendingDocuments}
            disabled={sending || documentsBusy}
            language={language}
            onRemove={onRemoveDocument}
          />
        ) : null}
        <ChatComposerImageStrip
          images={pendingImages}
          disabled={sending}
          language={language}
          onRemove={onRemoveImage}
        />
        {effectiveImageNotice ? (
          <div className="chat-img-notice" role="status">
            {effectiveImageNotice}
          </div>
        ) : null}
        {documentNotice ? (
          <div className="chat-img-notice" role="status">
            {documentNotice}
          </div>
        ) : null}
        <Input.TextArea
          className="qc-popover-input"
          rows={2}
          ref={inputRef}
          value={draft}
          placeholder={builderActive ? t.builderPlaceholder : t.inputPlaceholder}
          aria-label={t.inputAria}
          onChange={(event) => onDraftChange(event.target.value)}
          onPaste={handleComposerPaste}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault();
              if (canSendMessage) onSend();
            }
          }}
        />
        <div className="qc-composer-bar">
          <div className="toolbar-flow" role="toolbar" aria-label={t.toolbarAria}>
            <ChatComposerAddMenu
              disabled={sending}
              language={language}
              onPickFiles={onAddImages}
              onPickDocuments={onAddDocuments}
              onBlockedPick={visionEnabled ? undefined : onVisionDisabledPaste}
              canPluginBuilder={canPluginBuilder}
              builderActive={builderActive}
              builderLabel={t.builderLabel}
              onToggleBuilder={onToggleBuilder}
              builderToggleAttr="quickchat"
            />
            {onApprovalPolicyChange ? (
              <ChatApprovalPolicyPicker
                value={approvalPolicy}
                defaultPolicy={defaultApprovalPolicy}
                disabled={sending}
                language={language}
                onChange={onApprovalPolicyChange}
              />
            ) : null}
            {showNodePicker ? (
              <ChatNodePicker
                onlineNodes={onlineNodes}
                selectedNodeId={selectedNodeId}
                onChange={(nodeId) => onNodeIdChange?.(nodeId)}
                disabled={sending}
                ariaLabel={t.nodeSelectAria}
                noneLabel={t.nodeNone}
                offlineLabel={t.nodeOffline}
                menuTitle={t.nodeMenuTitle}
              />
            ) : null}
          </div>
          <div className="qc-composer-actions">
            <ChatConfigPopover
              models={models}
              selectedModelId={selectedModelId}
              onModelChange={onModelChange}
              thinkingOptions={thinkingOptions}
              thinkingLevel={activeThinkingLevel}
              onThinkingLevelChange={onThinkingLevelChange}
              labels={configLabels}
              disabled={sending}
              language={language}
              maxWidth={`min(220px, calc(${drawerWidth}px - 88px))`}
              panelMaxWidth={`calc(${drawerWidth}px - 78px)`}
            />
            <ChatComposerActionSlot
              surface="quickchat"
              voice={voice}
              disabled={sending}
              language={language}
              textareaRef={inputRef}
              value={draft}
              onChange={onDraftChange}
              onNotice={slotNotices.upsert}
              onClearNotice={slotNotices.remove}
            />
            <ChatSendWithContextRing
              compact
              sending={sending}
              canSend={canSendMessage}
              sendLabel={t.send}
              stopLabel={t.stop}
              onSend={onSend}
              onStop={onStop}
              context={context}
              language={language}
            />
          </div>
        </div>
      </div>
    </footer>
  );
}
