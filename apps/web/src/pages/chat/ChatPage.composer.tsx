/**
 * 中栏底部输入区：多行输入、发送中禁用、禁用原因提示。
 * 键盘行为：Enter 发送、Shift+Enter 换行。
 * 提示词胶囊按会话状态就近渲染：空会话在对话盒子（带边框输入容器）外上方一行（盒子边框之外、左对齐），
 * 发送过消息后移到会话头部标题旁（由 ChatPage 按同一状态渲染，两处互斥不闪烁）。
 * 底部单行工具栏：左侧工具（+ 添加菜单［图片 / 插件开发模式］ → 节点）→
 * 弹性省略的禁用原因 → 右侧模型胶囊 → 语音（插件 Slot）→ 发送键。
 */
import React, { useEffect, useRef, useState } from 'react';
import { useTheme, type Language } from '../../host/ThemeProvider';
import { ChatConfigPopover, type ChatConfigLabels } from './ChatConfigPopover';
import { ChatApprovalPolicyPicker } from './ChatApprovalPolicyPicker';
import { ChatComposerAddMenu } from './ChatComposerAddMenu';
import {
  CHAT_IMAGE_COPY,
  ChatComposerImageStrip,
  extractClipboardImages,
  extractDroppedImages,
} from './ChatImageAttachments';
import { ChatComposerDocumentStrip } from './ChatDocumentAttachments';
import {
  ChatComposerActionSlot,
  ChatComposerStatusTray,
  useComposerSlotNotices,
} from './ChatComposerPluginSlots';
import { useChatComposerVoice } from './ChatComposerVoiceAction';
import { ChatNodePicker } from './ChatNodePicker';
import { ChatTaskBoardBar } from './ChatTaskBoardBar';
import { ChatChevronIcon, ChatFolderIcon, ChatSparkIcon } from './ChatPage.icons';
import { ChatSendWithContextRing } from './ChatSendWithContextRing';
import type { ExecutionNode } from '../nodes/Nodes.types';
import {
  DEFAULT_THINKING_LEVELS,
  THINKING_LEVEL_LABELS,
  THINKING_LEVEL_LABELS_EN,
  type ChatContextWindow,
  type ChatDocumentAttachment,
  type ChatImageAttachment,
  type ChatLayer,
  type ChatModelOption,
  type ChatModelPolicy,
} from './ChatPage.types';
import { Button, Input } from 'antd';
type TextAreaRef = React.ComponentRef<typeof Input.TextArea>;


/* 提示词触发胶囊的共享文案：输入框上方与头部标题旁两处渲染共用（中英对称）。 */
export const CHAT_PROMPT_TRIGGER_COPY: Record<Language, { title: string; defaultLabel: string }> = {
  zh: { title: '切换系统提示词', defaultLabel: '系统提示词' },
  en: { title: 'Switch system prompt', defaultLabel: 'System prompt' },
};

/* 输入区双语文案：保持中英键位对称，简洁无冗余提示 */
const COMPOSER_COPY: Record<
  Language,
  {
    placeholder: string;
    builderPlaceholder: string;
    inputAria: string;
    promptTitle: string;
    promptDefault: string;
    builderLabel: string;
    builderTitle: string;
    toolbarAria: string;
    nodeSelectAria: string;
    nodeMenuTitle: string;
    nodeNone: string;
    nodeOffline: (id: string, name: string | null) => string;
    send: string;
    stop: string;
  }
> = {
  zh: {
    placeholder: '输入问题…',
    builderPlaceholder: '描述你想开发的插件页面、Slot 卡片或 AI 工具…',
    inputAria: '输入消息',
    promptTitle: CHAT_PROMPT_TRIGGER_COPY.zh.title,
    promptDefault: CHAT_PROMPT_TRIGGER_COPY.zh.defaultLabel,
    builderLabel: '插件开发模式',
    builderTitle: '插件开发模式',
    toolbarAria: '对话工具栏',
    nodeSelectAria: '选择执行节点',
    nodeMenuTitle: '执行节点',
    nodeNone: '智能选择',
    nodeOffline: (id, name) => (name ? `${name}（离线）` : `${id}（离线）`),
    send: '发送',
    stop: '停止生成',
  },
  en: {
    placeholder: 'Ask anything…',
    builderPlaceholder: 'Describe the plugin UI, slot widget, or AI tool you want to build…',
    inputAria: 'Message input',
    promptTitle: CHAT_PROMPT_TRIGGER_COPY.en.title,
    promptDefault: CHAT_PROMPT_TRIGGER_COPY.en.defaultLabel,
    builderLabel: 'Plugin Builder',
    builderTitle: 'Plugin Builder',
    toolbarAria: 'Chat composer tools',
    nodeSelectAria: 'Select execution node',
    nodeMenuTitle: 'Execution node',
    nodeNone: 'Smart select',
    nodeOffline: (id, name) => (name ? `${name} (Offline)` : `${id} (Offline)`),
    send: 'Send',
    stop: 'Stop generating',
  },
};

/* 配置胶囊的双语文案：中文档位标签沿用 THINKING_LEVEL_LABELS；流程参考相关文案由胶囊内置 */

const CONFIG_LABELS: Record<Language, ChatConfigLabels> = {
  zh: {
    trigger: '模型与推理等级',
    model: '模型',
    reasoningLevel: '推理等级',
    noModel: '未配置模型',
    selectModel: '选择模型',
    selectReasoningLevel: '选择推理等级',
    levelLabels: THINKING_LEVEL_LABELS,
  },
  en: {
    trigger: 'Model and reasoning effort',
    model: 'Model',
    reasoningLevel: 'Reasoning effort',
    noModel: 'No model',
    selectModel: 'Select model',
    selectReasoningLevel: 'Select reasoning effort',
    levelLabels: THINKING_LEVEL_LABELS_EN,
  },
};

interface ChatPromptTriggerProps {
  /** 已解析的展示名（调用方负责回落默认名）。 */
  label: string;
  title: string;
  /** 快捷对话抽屉沿用显式 aria-label；完整对话页仅以 title 作为可访问名（保持各自既有 aria 行为）。 */
  ariaLabel?: string;
  /** 图标可按调用方覆盖（快捷对话抽屉用 Astroid），默认 spark。 */
  icon?: React.ReactNode;
  onClick: () => void;
}

/** 提示词触发胶囊（图标 + 提示词名 + caret 的浅色小胶囊）：输入框上方与头部标题旁共用同一形态。 */
export function ChatPromptTrigger({ label, title, ariaLabel, icon, onClick }: ChatPromptTriggerProps) {
  return (
    <Button
      className="chat-toolbar-btn chat-prompt-trigger"
      htmlType="button"
      aria-label={ariaLabel}
      title={title}
      onClick={onClick}
    >
      <span className="chat-tool-icon" aria-hidden="true">
        {icon ?? <ChatSparkIcon />}
      </span>
      <span className="chat-prompt-name">{label}</span>
      <span className="chat-tool-caret" aria-hidden="true">
        <ChatChevronIcon />
      </span>
    </Button>
  );
}

/** 当前项目显示胶囊（文件夹图标 + 项目名）：纯展示、不可点击、无换项目交互，置于提示词胶囊之前，形态与其一致。 */
export function ChatProjectPill({ name }: { name: string }) {
  return (
    <span className="chat-project-pill" title={name}>
      <span className="chat-tool-icon" aria-hidden="true">
        <ChatFolderIcon />
      </span>
      <span className="chat-project-name">{name}</span>
    </span>
  );
}

export interface ChatComposerProps {
  sessionId?: string | null;
  sessionSwitchSeq?: number;
  creatingSession?: boolean;
  value: string;
  onChange: (value: string) => void;
  onSend: () => void;
  onAutoSend?: (text: string) => void | boolean | Promise<unknown>;
  /** 生成中点发送键即停止：中断本次流式请求并保留已生成内容。 */
  onStop: () => void;
  sending: boolean;
  models: ChatModelOption[];
  /** 当前项目的大模型策略（服务端下发，WHTEST-1235）：选模型浮层据此说明策略限制。 */
  modelPolicy?: ChatModelPolicy | null;
  /** 「去策略配置」入口：调用方按能力位决定是否提供，页面不判权。 */
  onOpenModelPolicy?: () => void;
  selectedModelId: string;
  onModelChange: (modelId: string) => void;
  thinkingLevel: string;
  onThinkingLevelChange: (level: string) => void;
  onlineNodes?: ExecutionNode[];
  selectedNodeId?: string;
  onNodeIdChange?: (nodeId: string) => void;
  nodeNames?: ReadonlyMap<string, string>;
  approvalPolicy?: string;
  defaultApprovalPolicy?: string;
  onApprovalPolicyChange?: (policy: string) => void;
  canPluginBuilder?: boolean;
  pluginBuilderMode?: boolean;
  onPluginBuilderModeChange?: (enabled: boolean) => void;
  layer?: ChatLayer;
  promptName?: string;
  /** 当前项目名（项目层由 useProjectLayer() 下发，回落会话绑定快照）：空会话态在提示词胶囊前渲染纯展示胶囊；为空不渲染。 */
  projectName?: string;
  /** 会话是否已有消息（含发送中）：true 时胶囊由头部标题旁承载，composer 不再渲染。 */
  sessionStarted?: boolean;
  onOpenPrompts: () => void;
  disabledReason?: string | null;
  images?: ChatImageAttachment[];
  onAddImages?: (files: File[]) => void;
  onRemoveImage?: (id: string) => void;
  imageNotice?: string | null;
  documents?: ChatDocumentAttachment[];
  onAddDocuments?: (files: File[]) => void;
  onRemoveDocument?: (id: string) => void;
  documentNotice?: string | null;
  documentsBusy?: boolean;
  onVisionDisabledPaste?: () => void;
  context?: ChatContextWindow | null;
}

export function ChatComposer({
  sessionId = null,
  sessionSwitchSeq,
  creatingSession = false,
  value,
  onChange,
  onSend,
  onAutoSend,
  onStop,
  sending,
  models,
  modelPolicy = null,
  onOpenModelPolicy,
  selectedModelId,
  onModelChange,
  thinkingLevel,
  onThinkingLevelChange,
  onlineNodes = [],
  selectedNodeId = '',
  onNodeIdChange,
  nodeNames,
  approvalPolicy = '',
  defaultApprovalPolicy = '写操作需审批',
  onApprovalPolicyChange,
  canPluginBuilder = false,
  pluginBuilderMode = false,
  onPluginBuilderModeChange,
  promptName,
  projectName,
  sessionStarted = false,
  onOpenPrompts,
  disabledReason,
  images = [],
  onAddImages,
  onRemoveImage,
  imageNotice,
  documents = [],
  onAddDocuments,
  onRemoveDocument,
  documentNotice,
  documentsBusy = false,
  onVisionDisabledPaste,
  context = null,
}: ChatComposerProps) {
  const { language } = useTheme();
  const copy = COMPOSER_COPY[language] ?? COMPOSER_COPY.zh;
  const imgCopy = CHAT_IMAGE_COPY[language] ?? CHAT_IMAGE_COPY.zh;
  const configLabels = CONFIG_LABELS[language] ?? CONFIG_LABELS.zh;
  const textareaRef = useRef<TextAreaRef>(null);
  const [dragOver, setDragOver] = useState(false);

  const activeModel = models.find((m) => m.id === selectedModelId);
  const visionEnabled = Boolean(activeModel?.supportsVision);
  const visionMismatch = images.length > 0 && !visionEnabled;
  const busySending = Boolean(sending || creatingSession);
  const canAutoSend = !busySending && !disabledReason && !visionMismatch;
  const voice = useChatComposerVoice({
    surface: 'chat',
    sessionId,
    sessionSwitchSeq,
    textareaRef,
    value,
    onChange,
    canAutoSend,
    onAutoSend,
    sending,
    creatingSession,
    disabled: busySending,
    language,
  });
  const slotNotices = useComposerSlotNotices();

  useEffect(() => {
    const el = textareaRef.current?.resizableTextArea?.textArea;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(140, el.scrollHeight)}px`;
  }, [value]);

  const effectiveImageNotice = visionMismatch ? imgCopy.visionSwitchedNotice : imageNotice;
  const canSend =
    !busySending &&
    !disabledReason &&
    !visionMismatch &&
    (value.trim().length > 0 || images.length > 0 || documents.length > 0);
  const thinkingOptions = activeModel?.reasoningLevels?.length
    ? activeModel.reasoningLevels
    : DEFAULT_THINKING_LEVELS;
  const showNodePicker = onlineNodes.length > 0 || Boolean(selectedNodeId);

  const handleKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== 'Enter' || event.shiftKey) return;
    if (event.nativeEvent.isComposing) return;
    event.preventDefault();
    if (canSend) onSend();
  };

  const handlePaste = (event: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const files = extractClipboardImages(event);
    if (files.length === 0) return;
    event.preventDefault();
    if (sending) return;
    if (!visionEnabled) {
      onVisionDisabledPaste?.();
      return;
    }
    onAddImages?.(files);
  };

  const hasDraggedFiles = (event: React.DragEvent) =>
    Array.from(event.dataTransfer?.types ?? []).includes('Files');

  const handleDragOver = (event: React.DragEvent<HTMLDivElement>) => {
    if (!hasDraggedFiles(event)) return;
    event.preventDefault();
    if (visionEnabled && !sending) setDragOver(true);
  };

  const handleDragLeave = (event: React.DragEvent<HTMLDivElement>) => {
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
      setDragOver(false);
    }
  };

  const handleDrop = (event: React.DragEvent<HTMLDivElement>) => {
    if (!hasDraggedFiles(event)) return;
    event.preventDefault();
    setDragOver(false);
    if (sending) return;
    const files = extractDroppedImages(event);
    if (files.length === 0) return;
    if (!visionEnabled) {
      onVisionDisabledPaste?.();
      return;
    }
    onAddImages?.(files);
  };

  const builderActive = Boolean(canPluginBuilder && pluginBuilderMode);

  return (
    <div className="composer">
      <ChatComposerStatusTray
        surface="chat"
        voice={voice}
        notices={slotNotices.items}
        onDismissNotice={slotNotices.remove}
        language={language}
      />
      {/* 当前项目显示胶囊（纯展示）在前、提示词触发胶囊在后：空会话态同置于对话盒子
          （带边框输入容器）外上方一行（盒子边框之外、左对齐），对话态移到头部标题旁。 */}
      {!builderActive && !sessionStarted ? (
        <div className="composer-top">
          {projectName ? <ChatProjectPill name={projectName} /> : null}
          <ChatPromptTrigger
            label={promptName || copy.promptDefault}
            title={copy.promptTitle}
            onClick={onOpenPrompts}
          />
        </div>
      ) : null}
      <ChatTaskBoardBar
        sessionId={sessionId}
        sending={busySending}
        language={language}
        variant="chat"
      />
      <div
        className={`composer-box${builderActive ? ' composer-box--builder' : ''}${dragOver ? ' is-dragover' : ''}`}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
      >
        {onRemoveImage ? (
          <ChatComposerImageStrip
            images={images}
            disabled={sending}
            language={language}
            onRemove={onRemoveImage}
          />
        ) : null}
        {onRemoveDocument ? (
          <ChatComposerDocumentStrip
            documents={documents}
            disabled={sending || documentsBusy}
            language={language}
            onRemove={onRemoveDocument}
          />
        ) : null}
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
          ref={textareaRef}
          className="composer-input"
          rows={2}
          value={value}
          placeholder={builderActive ? copy.builderPlaceholder : copy.placeholder}
          aria-label={copy.inputAria}
          onChange={(event) => onChange(event.target.value)}
          onKeyDown={handleKeyDown}
          onPaste={handlePaste}
        />
        <div className="composer-bar">
          <div className="toolbar-flow" role="toolbar" aria-label={copy.toolbarAria}>
            <ChatComposerAddMenu
              disabled={sending}
              language={language}
              onPickFiles={onAddImages}
              onPickDocuments={onAddDocuments}
              onBlockedPick={visionEnabled ? undefined : onVisionDisabledPaste}
              canPluginBuilder={canPluginBuilder}
              builderActive={builderActive}
              builderLabel={copy.builderLabel}
              onToggleBuilder={(checked) => onPluginBuilderModeChange?.(checked)}
              builderToggleAttr="page"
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
                ariaLabel={copy.nodeSelectAria}
                noneLabel={copy.nodeNone}
                offlineLabel={copy.nodeOffline}
                menuTitle={copy.nodeMenuTitle}
                nodeNames={nodeNames}
              />
            ) : null}
          </div>
          {disabledReason ? (
            <span className="composer-disabled-reason" title={disabledReason}>
              {disabledReason}
            </span>
          ) : null}
          <div className="composer-actions">
            <ChatConfigPopover
              models={models}
              selectedModelId={selectedModelId}
              onModelChange={onModelChange}
              thinkingOptions={thinkingOptions}
              thinkingLevel={thinkingLevel}
              onThinkingLevelChange={onThinkingLevelChange}
              labels={configLabels}
              disabled={sending}
              maxWidth="min(320px, 100%)"
              language={language}
              policy={modelPolicy}
              onOpenPolicy={onOpenModelPolicy}
            />
            <ChatComposerActionSlot
              surface="chat"
              voice={voice}
              disabled={sending}
              language={language}
              textareaRef={textareaRef}
              value={value}
              onChange={onChange}
              onNotice={slotNotices.upsert}
              onClearNotice={slotNotices.remove}
            />
            <ChatSendWithContextRing
              compact
              sending={sending}
              canSend={canSend}
              sendLabel={copy.send}
              stopLabel={copy.stop}
              onSend={onSend}
              onStop={onStop}
              context={context}
              language={language}
            />
          </div>
        </div>
      </div>
    </div>
  );
}
