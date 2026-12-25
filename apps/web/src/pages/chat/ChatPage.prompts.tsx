/**
 * 提示词管理抽屉：主会话专属提示词（查看 / 编辑 / 恢复默认）与专题会话提示词（切换 / 新建 / 编辑 / 复制 / 删除）。
 * 数据来自 GET /api/v1/chat/prompts；写操作分别走 POST / PUT / reset / duplicate / DELETE。
 * 模板的写入口按操作级能力位显隐（docs/PERMISSION-ACTIONS.md §2 chat.prompt.*：新建 / 复制 = create、编辑 = edit、
 * 删除 = delete），页面不判权；主会话专属提示词与「切换生效」是登录用户的自助能力，不设点。
 */
import React, { useEffect, useState } from 'react';
import type { ChatPrompt, PromptDraft, PromptType, PromptsResponse } from './ChatPage.types';
import { PROMPT_TYPE_LABELS } from './ChatPage.types';
import { describeError } from './ChatPage.api';
import { ChatXIcon } from './ChatPage.icons';
import { DrawerResizer, useDrawerResize, useEscapeKey } from '../../host';
import { useTheme } from '../../host/ThemeProvider';
import { localizeMainPromptName } from './chatMainPrompt';
import { ChatCallout } from './ChatPage.ui';
import { Button, Select } from 'antd';
import { Plus, RefreshCcw } from 'lucide-react';
import './ChatPage.prompts.css';

const PROMPT_TYPES: PromptType[] = ['case', 'review', 'defect', 'security', 'general'];
const MAIN_PROMPT_ID = 'p-main-session';

const PROMPT_TYPE_LABELS_EN: Record<PromptType, string> = {
  case: 'Test cases',
  review: 'Review',
  defect: 'Defects',
  security: 'Security',
  general: 'General',
};

export interface PromptDrawerProps {
  prompts: PromptsResponse | null;
  loading: boolean;
  error: string | null;
  busy: boolean;
  isMainSessionActive?: boolean;
  /**
   * 当前会话生效的专题提示词 id（WHTEST-1241）：用户专题会话用自己记住的那一个，其它对话不跟着切换；
   * 缺省（主会话 / 系统执行会话 / 未传的调用方）回落到服务端下发的全局生效项。
   */
  activePromptId?: string;
  /** chat.prompt.create：新建 / 复制模板（缺省 true，调用方按 composition.uiCapabilities 传入）。 */
  canCreate?: boolean;
  /** chat.prompt.edit：编辑模板。 */
  canEdit?: boolean;
  /** chat.prompt.delete：删除模板。 */
  canDelete?: boolean;
  onClose: () => void;
  onReload: () => void;
  onSelect: (prompt: ChatPrompt) => Promise<void>;
  onCreate: (draft: PromptDraft) => Promise<void>;
  onUpdate: (id: string, draft: PromptDraft) => Promise<void>;
  onResetMainPrompt?: () => Promise<void>;
  onDuplicate: (prompt: ChatPrompt) => Promise<void>;
  onDelete: (prompt: ChatPrompt) => Promise<void>;
}

interface EditorState {
  mode: 'create' | 'edit';
  promptId?: string;
  isMain?: boolean;
  draft: PromptDraft;
}

function draftOf(prompt: ChatPrompt): PromptDraft {
  return {
    name: prompt.name,
    type: prompt.type,
    desc: prompt.desc ?? '',
    content: prompt.content,
    isDefault: Boolean(prompt.isDefault),
  };
}

export function PromptDrawer({
  prompts,
  loading,
  error,
  busy,
  isMainSessionActive = false,
  activePromptId: activePromptIdOverride,
  canCreate = true,
  canEdit = true,
  canDelete = true,
  onClose,
  onReload,
  onSelect,
  onCreate,
  onUpdate,
  onResetMainPrompt,
  onDuplicate,
  onDelete,
}: PromptDrawerProps) {
  const { language } = useTheme();
  const isEn = language === 'en';
  const [editor, setEditor] = useState<EditorState | null>(null);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [confirmId, setConfirmId] = useState<string | null>(null);
  const [confirmResetMain, setConfirmResetMain] = useState(false);
  useEscapeKey(onClose, !saving);
  const drawerResize = useDrawerResize({
    defaultWidth: 520,
    minWidth: 380,
    storageKey: 'wharttest.drawerWidth.chatPrompts.v1',
  });

  const items = prompts?.items ?? [];
  // 「使用中」按会话算：传了当前会话生效项就用它（WHTEST-1241），否则是服务端的全局生效项。
  const activeId = activePromptIdOverride ?? prompts?.activePromptId ?? '';

  useEffect(() => {
    setEditor(null);
    setFormError(null);
    setActionError(null);
    setConfirmId(null);
    setConfirmResetMain(false);
  }, [activeId]);

  const startCreate = () => {
    setFormError(null);
    setConfirmResetMain(false);
    setEditor({
      mode: 'create',
      draft: { name: '', type: 'general', desc: '', content: '' },
    });
  };

  const startEdit = (prompt: ChatPrompt) => {
    setFormError(null);
    setConfirmResetMain(false);
    setEditor({
      mode: 'edit',
      promptId: prompt.id,
      isMain: Boolean(prompt.isMain || prompt.id === MAIN_PROMPT_ID),
      draft: draftOf(prompt),
    });
  };

  const updateDraft = (patch: Partial<PromptDraft>) => {
    setEditor((prev) => (prev ? { ...prev, draft: { ...prev.draft, ...patch } } : prev));
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!editor) return;
    const name = editor.draft.name.trim();
    const content = editor.draft.content.trim();
    if (!name) {
      setFormError(isEn ? 'Please enter a prompt name' : '请填写提示词名称');
      return;
    }
    if (!content) {
      setFormError(isEn ? 'Please enter prompt content' : '请填写提示词内容');
      return;
    }
    setSaving(true);
    setFormError(null);
    try {
      const draft: PromptDraft = { ...editor.draft, name, content };
      if (editor.mode === 'edit' && editor.promptId) await onUpdate(editor.promptId, draft);
      else await onCreate(draft);
      setEditor(null);
    } catch (err) {
      setFormError(describeError(err));
    } finally {
      setSaving(false);
    }
  };

  const runAction = async (action: () => Promise<void>) => {
    setActionError(null);
    try {
      await action();
    } catch (err) {
      setActionError(describeError(err));
    }
  };

  const mainPrompt = prompts?.mainPrompt ?? null;
  const typeLabels = isEn ? PROMPT_TYPE_LABELS_EN : PROMPT_TYPE_LABELS;

  return (
    <div
      className="drawer-backdrop open"
      role="presentation"
      onClick={(event) => {
        if (
          event.target === event.currentTarget &&
          !saving &&
          !drawerResize.shouldIgnoreBackdropClick()
        ) {
          onClose();
        }
      }}
    >
      <aside
        className={drawerResize.resizing ? 'drawer chat-prompt-drawer is-resizing' : 'drawer chat-prompt-drawer'}
        style={drawerResize.drawerStyle}
        role="dialog"
        aria-modal="true"
        aria-label={isEn ? 'System prompts' : '系统提示词'}
      >
        <header className="chat-drawer-head">
          <div className="chat-drawer-title">{isEn ? 'System prompts' : '系统提示词'}</div>
          <button
            className="modal-close"
            type="button"
            onClick={() => (editor ? setEditor(null) : onClose())}
            disabled={saving}
            aria-label={
              editor
                ? isEn
                  ? 'Back to prompt list'
                  : '返回提示词列表'
                : isEn
                  ? 'Close'
                  : '关闭'
            }
            title={
              editor
                ? isEn
                  ? 'Back to prompt list'
                  : '返回提示词列表'
                : isEn
                  ? 'Close'
                  : '关闭'
            }
          >
            <ChatXIcon />
          </button>
        </header>

        {editor ? null : (
          <div className="chat-drawer-toolbar">
            <Button htmlType="button" onClick={startCreate} disabled={saving} type="primary">
              <Plus size={15} /> {isEn ? 'New prompt' : '新建提示词'}
            </Button>
            <Button htmlType="button" onClick={onReload} disabled={loading || saving}>
              <RefreshCcw size={15} /> {loading ? (isEn ? 'Refreshing…' : '刷新中…') : isEn ? 'Refresh' : '刷新'}
            </Button>
          </div>
        )}

        <div className="chat-drawer-body">
          {error ? (
            <ChatCallout
              title={isEn ? 'Failed to load prompts' : '提示词加载失败'}
              detail={error}
              actionLabel={isEn ? 'Retry' : '重试'}
              onAction={onReload}
            />
          ) : null}
          {actionError ? <ChatCallout title={isEn ? 'Action failed' : '操作失败'} detail={actionError} /> : null}

          {editor ? (
            <form className="chat-prompt-editor" onSubmit={submit}>
              <div className="chat-prompt-editor-head">
                <div className="chat-prompt-editor-title">
                  {editor.mode === 'create'
                    ? isEn
                      ? 'New prompt'
                      : '新建提示词'
                    : editor.isMain
                      ? isEn
                        ? 'Edit Main Session prompt'
                        : '编辑主会话提示词'
                      : isEn
                        ? 'Edit prompt'
                        : '编辑提示词'}
                </div>
                <div className="chat-prompt-editor-actions">
                  <button className="btn btn-sm" type="button" onClick={() => setEditor(null)} disabled={saving}>
                    {isEn ? 'Cancel' : '取消'}
                  </button>
                  <button className="btn btn-primary btn-sm" type="submit" disabled={saving || busy}>
                    {saving ? (isEn ? 'Saving…' : '保存中…') : isEn ? 'Save' : '保存'}
                  </button>
                </div>
              </div>
              <div className="field">
                <label className="field-label" htmlFor="chat-prompt-name">
                  {isEn ? 'Name' : '名称'}
                </label>
                <input
                  className="input"
                  id="chat-prompt-name"
                  type="text"
                  maxLength={40}
                  value={editor.draft.name}
                  onChange={(event) => updateDraft({ name: event.target.value })}
                />
              </div>
              {editor.isMain ? null : (
                <div className="field">
                  <label className="field-label" htmlFor="chat-prompt-type">
                    {isEn ? 'Type' : '类型'}
                  </label>
                  {/* 提示词类型：antd Select（dev_ui D31，不退回原生 select）。 */}
                  <Select
                    className="select"
                    style={{ width: '100%' }}
                    id="chat-prompt-type"
                    value={editor.draft.type}
                    onChange={(value) => updateDraft({ type: value as PromptType })}
                    options={PROMPT_TYPES.map((type) => ({ value: type, label: typeLabels[type] }))}
                  />
                </div>
              )}
              <div className="field">
                <label className="field-label" htmlFor="chat-prompt-desc">
                  {isEn ? 'Description' : '说明'}
                </label>
                <input
                  className="input"
                  id="chat-prompt-desc"
                  type="text"
                  maxLength={120}
                  value={editor.draft.desc ?? ''}
                  onChange={(event) => updateDraft({ desc: event.target.value })}
                />
              </div>
              <div className="field">
                <label className="field-label" htmlFor="chat-prompt-content">
                  {isEn ? 'Prompt content' : '提示词内容'}
                </label>
                <textarea
                  className="input chat-prompt-content"
                  id="chat-prompt-content"
                  rows={editor.isMain ? 14 : 12}
                  value={editor.draft.content}
                  onChange={(event) => updateDraft({ content: event.target.value })}
                />
              </div>
              {formError ? <div className="callout callout--danger chat-confirm-error">{formError}</div> : null}
            </form>
          ) : null}

          {!editor && loading && items.length === 0 && !mainPrompt ? (
            <div className="ctx-loading" aria-busy="true">
              <span className="skeleton ctx-loading-line" />
              <span className="skeleton ctx-loading-line" />
              <span className="skeleton ctx-loading-line is-short" />
            </div>
          ) : null}

          {!editor && mainPrompt ? (
            <section className="chat-prompt-section" aria-label={isEn ? 'Main Session prompt' : '主会话提示词'}>
              <div className="chat-prompt-section-label">
                {isEn ? 'Main Session prompt' : '主会话提示词'}
              </div>
              <div
                className={`chat-prompt-row chat-prompt-row--main${isMainSessionActive ? ' is-active' : ''}`}
              >
                <div className="chat-prompt-main-wrap">
                  <div className="chat-prompt-main-top">
                    <div className="chat-prompt-main-copy">
                      <span className="chat-prompt-row-head">
                        <strong>{localizeMainPromptName(mainPrompt.name, language)}</strong>
                        <span className="tag tag--accent">{isEn ? 'Main' : '主会话专属'}</span>
                        <span className="tag tag--outline">
                          {mainPrompt.customized
                            ? isEn
                              ? 'Customized'
                              : '已自定义'
                            : isEn
                              ? 'Built-in'
                              : '系统默认'}
                        </span>
                        {isMainSessionActive ? (
                          <span className="chat-prompt-current">{isEn ? 'Active' : '当前生效'}</span>
                        ) : null}
                      </span>
                      {mainPrompt.desc ? <span className="chat-prompt-row-desc">{mainPrompt.desc}</span> : null}
                      <span className="chat-prompt-row-meta">
                        {mainPrompt.customized
                          ? isEn
                            ? 'Customized'
                            : '已自定义'
                          : isEn
                            ? 'Built-in'
                            : '系统内置'}
                        {typeof mainPrompt.tokens === 'number' ? ` · ${mainPrompt.tokens}K` : ''}
                      </span>
                    </div>

                    <div className="chat-prompt-row-actions">
                      {confirmResetMain ? (
                        <span className="chat-inline-confirm">
                          <span>{isEn ? 'Reset?' : '恢复默认？'}</span>
                          <button
                            className="btn btn-sm btn-danger"
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              void runAction(async () => {
                                if (onResetMainPrompt) await onResetMainPrompt();
                                setConfirmResetMain(false);
                              })
                            }
                          >
                            {isEn ? 'Reset' : '恢复'}
                          </button>
                          <button
                            className="btn btn-sm btn-ghost"
                            type="button"
                            onClick={() => setConfirmResetMain(false)}
                          >
                            {isEn ? 'Cancel' : '取消'}
                          </button>
                        </span>
                      ) : (
                        <>
                          <button
                            className="btn btn-sm btn-ghost"
                            type="button"
                            disabled={busy}
                            onClick={() => startEdit(mainPrompt)}
                          >
                            {isEn ? 'Edit' : '编辑'}
                          </button>
                          {mainPrompt.customized && onResetMainPrompt ? (
                            <button
                              className="btn btn-sm btn-ghost"
                              type="button"
                              disabled={busy}
                              title={isEn ? 'Restore built-in default' : '恢复系统内置默认'}
                              onClick={() => setConfirmResetMain(true)}
                            >
                              {isEn ? 'Reset' : '恢复默认'}
                            </button>
                          ) : null}
                        </>
                      )}
                    </div>
                  </div>
                  <pre className="chat-prompt-preview">{mainPrompt.content}</pre>
                </div>
              </div>
            </section>
          ) : null}

          {!editor && items.length > 0 ? (
            <div className="chat-prompt-section-label">
              {isEn ? 'Topic session prompts' : '专题会话提示词'}
            </div>
          ) : null}

          {editor
            ? null
            : items.map((prompt) => {
                const isActive = prompt.id === activeId;
                return (
                  <div
                    className={`chat-prompt-row${isActive && !isMainSessionActive ? ' is-active' : ''}`}
                    key={prompt.id}
                  >
                    <button
                      className="chat-prompt-main"
                      type="button"
                      disabled={busy || isActive || !prompt.enabled}
                      title={
                        isActive
                          ? isEn
                            ? 'Active in this conversation'
                            : '本会话正在使用'
                          : prompt.enabled
                            ? isEn
                              ? `Switch to "${prompt.name}"`
                              : `切换为「${prompt.name}」`
                            : isEn
                              ? 'Prompt disabled'
                              : '该提示词已停用'
                      }
                      onClick={() => void runAction(() => onSelect(prompt))}
                    >
                      <span className="chat-prompt-row-head">
                        <strong>{prompt.name}</strong>
                        {prompt.isDefault ? (
                          <span className="tag tag--accent">{isEn ? 'Default' : '默认'}</span>
                        ) : null}
                        <span className="tag tag--outline">{typeLabels[prompt.type] || prompt.type}</span>
                        {isActive ? (
                          <span className="chat-prompt-current">
                            {isMainSessionActive
                              ? isEn
                                ? 'Topic active'
                                : '专题生效'
                              : isEn
                                ? 'Active'
                                : '使用中'}
                          </span>
                        ) : null}
                      </span>
                      {prompt.desc ? <span className="chat-prompt-row-desc">{prompt.desc}</span> : null}
                      <span className="chat-prompt-row-meta">
                        {prompt.updated || ''}
                        {typeof prompt.tokens === 'number' ? ` · ${prompt.tokens}K` : ''}
                      </span>
                    </button>

                    {canEdit || canCreate || canDelete ? (
                      <div className="chat-prompt-row-actions">
                        {confirmId === prompt.id ? (
                          <span className="chat-inline-confirm">
                            <span>{isEn ? 'Delete?' : '删除？'}</span>
                            <button
                              className="btn btn-sm btn-danger"
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                void runAction(async () => {
                                  await onDelete(prompt);
                                  setConfirmId(null);
                                })
                              }
                            >
                              {isEn ? 'Delete' : '删除'}
                            </button>
                            <button className="btn btn-sm btn-ghost" type="button" onClick={() => setConfirmId(null)}>
                              {isEn ? 'Cancel' : '取消'}
                            </button>
                          </span>
                        ) : (
                          <>
                            {canEdit ? (
                              <button
                                className="btn btn-sm btn-ghost"
                                type="button"
                                disabled={busy}
                                onClick={() => startEdit(prompt)}
                              >
                                {isEn ? 'Edit' : '编辑'}
                              </button>
                            ) : null}
                            {canCreate ? (
                              <button
                                className="btn btn-sm btn-ghost"
                                type="button"
                                disabled={busy}
                                onClick={() => void runAction(() => onDuplicate(prompt))}
                              >
                                {isEn ? 'Copy' : '复制'}
                              </button>
                            ) : null}
                            {canDelete ? (
                              <button
                                className="btn btn-sm btn-ghost chat-danger-icon"
                                type="button"
                                disabled={busy || items.length <= 1}
                                title={isEn ? 'Delete prompt' : '删除提示词'}
                                onClick={() => setConfirmId(prompt.id)}
                              >
                                {isEn ? 'Delete' : '删除'}
                              </button>
                            ) : null}
                          </>
                        )}
                      </div>
                    ) : null}
                  </div>
                );
              })}
        </div>
        <DrawerResizer resize={drawerResize} />
      </aside>
    </div>
  );
}
