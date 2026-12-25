/**
 * 对话形象（账号设置弹窗 →「对话形象」分区，路由契约 settings.quickchat@1）。
 *
 * 入口位置（悬浮入口 / 顶栏）与入口形象（内置预设 + AI 对话定制的 2D/3D 形象）
 * 由 /api/v1/ai/quickchat-config 驱动（当前登录账号的个人配置）；写操作先二次确认，结果以提示条反馈。
 * 右侧是一行一项的设置列表（入口位置 / 对话形象 / 入口预览 / 默认模型与提示词），自己不带标题栏与卡片：
 * 「恢复默认 / 保存设置」经 actionsHost 渲染到弹窗底部；
 * 有未保存的改动时，站内跳转由离开守卫拦下，收起弹窗 / 切走分区则由宿主先经 leaveGuardRef 问一句。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { MutableRefObject } from 'react';
import { createPortal } from 'react-dom';
import { Slot, ToastHost, useComposition, useTheme, useToasts, type Language } from '../../../../host';
import {
  QUICK_CHAT_MODE_LABELS,
  describeQuickChatError,
  localizedAvatarName,
  notifyQuickChatDraft,
  quickChatApi,
  type QuickChatAvatar,
  type QuickChatAvatarMutationResult,
  type QuickChatMode,
} from './QuickChat.api';
import { useQuickChatConfig } from './QuickChat.hooks';
import { QuickChatAvatarOption } from './QuickChat.avatar';
import { QuickChatPreviewStage } from './QuickChat.preview';
import { QuickChatModelCard } from './QuickChat.model';
import { QuickChatConfirmDialog, QuickChatLeaveDialog, type QuickChatConfirmSpec, type QuickChatLeaveSpec } from './QuickChat.dialogs';
import { QuickChatAvatarEditorDialog } from './QuickChat.editor';
import { QuickChatEmptyAvatars, QuickChatLoadError, QuickChatSkeleton } from './QuickChat.states';
import { QuickChatGlyph } from './QuickChat.icons';
import { navigate, registerLeaveGuard } from '../../../../router';
import './QuickChatPane.css';
import { Button, Radio, Tag } from 'antd';
import { RotateCcw, Save } from 'lucide-react';
import { AppCheckMark } from '../../../../components';
import {
  ONBOARDING_QUICKCHAT_MODE_EVENT,
  ONBOARDING_QUICKCHAT_SAVE_REQUEST_EVENT,
  ONBOARDING_QUICKCHAT_SAVED_EVENT,
} from '../../../../host/onboarding/onboarding';

/** 通知新手指引：入口位置已选择（onChange / 点击当前已选项均派发）；不影响表单本身。 */
function notifyOnboardingQuickchatMode(): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(ONBOARDING_QUICKCHAT_MODE_EVENT));
}

/** 通知新手指引：快捷对话设置保存成功；仅派发自定义事件，不影响保存结果。 */
function notifyOnboardingQuickchatSaved(): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(ONBOARDING_QUICKCHAT_SAVED_EVENT));
}


interface ModeOption {
  mode: QuickChatMode;
  title: string;
  icon: string;
}

const MODE_OPTIONS: Record<Language, ModeOption[]> = {
  zh: [
    {
      mode: 'floating',
      title: '悬浮入口',
      icon: 'float',
    },
    {
      mode: 'topbar',
      title: '顶栏入口',
      icon: 'topbar',
    },
  ],
  en: [
    {
      mode: 'floating',
      title: 'Floating button',
      icon: 'float',
    },
    {
      mode: 'topbar',
      title: 'Top bar',
      icon: 'topbar',
    },
  ],
};

interface QuickChatPaneCopy {
  unsavedTag: string;
  resetBtn: string;
  saveBtn: string;
  savingBtn: string;
  closeNoticeAria: string;
  refreshFailed: (msg: string) => string;
  retry: string;
  positionTitle: string;
  positionGroupAria: string;
  avatarTitle: string;
  newAvatarBtn: string;
  editSelectedBtn: string;
  avatarGroupAria: string;
  previewTitle: string;
  noCapabilityHint: string;
  savedNotice: (modeLabel: string, avatarName: string) => string;
  createdNotice: (avatarName: string) => string;
  updatedNotice: (avatarName: string) => string;
  resetNotice: string;
  deletedNotice: (avatarName: string) => string;
  saveDialogTitle: string;
  saveDialogDesc: string;
  saveDialogConfirm: string;
  modeChangeDetail: (from: string, to: string) => string;
  avatarChangeDetail: (from: string, to: string) => string;
  resetDialogTitle: string;
  resetDialogDesc: string;
  resetDialogDetails: [string, string];
  resetDialogConfirm: string;
  deleteDialogTitle: (avatarName: string) => string;
  deleteDialogDesc: string;
  deleteDialogConfirm: string;
  unsavedLeaveTitle: string;
  unsavedLeaveDesc: string;
  unsavedLeaveConfirm: string;
}

const PANE_COPY: Record<Language, QuickChatPaneCopy> = {
  zh: {
    unsavedTag: '有未保存的更改',
    resetBtn: '恢复默认',
    saveBtn: '保存设置',
    savingBtn: '保存中…',
    closeNoticeAria: '关闭提示',
    refreshFailed: (msg) => `配置刷新失败：${msg}`,
    retry: '重试',
    positionTitle: '入口位置',
    positionGroupAria: '快捷对话入口位置',
    avatarTitle: '对话形象',
    newAvatarBtn: '新建形象',
    editSelectedBtn: '编辑',
    avatarGroupAria: '快捷对话形象',
    previewTitle: '入口预览',
    noCapabilityHint: '组合式配置里没有下发快捷对话入口，保存的形象仍会保留。',
    savedNotice: (modeLabel, avatarName) => `已保存：${modeLabel} · ${avatarName}`,
    createdNotice: (avatarName) => `已创建对话形象「${avatarName}」`,
    updatedNotice: (avatarName) => `已更新对话形象「${avatarName}」`,
    resetNotice: '已恢复默认入口位置与形象',
    deletedNotice: (avatarName) => `已删除定制形象「${avatarName}」`,
    saveDialogTitle: '保存对话形象设置',
    saveDialogDesc: '确认保存以下更改？',
    saveDialogConfirm: '保存',
    modeChangeDetail: (from, to) => `入口位置：${from} → ${to}`,
    avatarChangeDetail: (from, to) => `对话形象：${from} → ${to}`,
    resetDialogTitle: '恢复默认设置',
    resetDialogDesc: '入口位置与形象将恢复为系统默认，当前账号已选的对话形象会被替换。',
    resetDialogDetails: ['入口位置：悬浮入口（右下角）', '对话形象：内置默认形象'],
    resetDialogConfirm: '恢复默认',
    deleteDialogTitle: (avatarName) => `删除形象「${avatarName}」`,
    deleteDialogDesc: '删除后不可恢复；若当前正在使用该形象，将切回默认形象。',
    deleteDialogConfirm: '删除形象',
    unsavedLeaveTitle: '有未保存的更改',
    unsavedLeaveDesc: '离开当前页面将丢失尚未保存的更改，仍要离开吗？',
    unsavedLeaveConfirm: '离开',
  },
  en: {
    unsavedTag: 'Unsaved changes',
    resetBtn: 'Restore defaults',
    saveBtn: 'Save settings',
    savingBtn: 'Saving…',
    closeNoticeAria: 'Dismiss',
    refreshFailed: (msg) => `Failed to refresh settings: ${msg}`,
    retry: 'Retry',
    positionTitle: 'Entry position',
    positionGroupAria: 'Quick chat entry position',
    avatarTitle: 'Chat avatar',
    newAvatarBtn: 'New avatar',
    editSelectedBtn: 'Edit',
    avatarGroupAria: 'Quick chat avatar',
    previewTitle: 'Entry preview',
    noCapabilityHint: 'Quick chat is not enabled in UI composition; your saved avatar is kept.',
    savedNotice: (modeLabel, avatarName) => `Saved: ${modeLabel} · ${avatarName}`,
    createdNotice: (avatarName) => `Created avatar "${avatarName}"`,
    updatedNotice: (avatarName) => `Updated avatar "${avatarName}"`,
    resetNotice: 'Restored default entry position and avatar',
    deletedNotice: (avatarName) => `Deleted custom avatar "${avatarName}"`,
    saveDialogTitle: 'Save chat avatar settings',
    saveDialogDesc: 'Save the following changes?',
    saveDialogConfirm: 'Save',
    modeChangeDetail: (from, to) => `Position: ${from} → ${to}`,
    avatarChangeDetail: (from, to) => `Avatar: ${from} → ${to}`,
    resetDialogTitle: 'Restore defaults',
    resetDialogDesc: 'Entry position and avatar will revert to defaults, replacing your current avatar.',
    resetDialogDetails: ['Entry: Floating button (bottom-right)', 'Avatar: Built-in default'],
    resetDialogConfirm: 'Restore defaults',
    deleteDialogTitle: (avatarName) => `Delete "${avatarName}"`,
    deleteDialogDesc: 'This custom avatar will be permanently removed and replaced with default if active.',
    deleteDialogConfirm: 'Delete',
    unsavedLeaveTitle: 'Unsaved changes',
    unsavedLeaveDesc: 'Leaving this page will discard your unsaved changes. Leave anyway?',
    unsavedLeaveConfirm: 'Leave',
},
};

interface Feedback {
  tone: 'success' | 'danger';
  text: string;
}

/**
 * 宿主在收起账号设置弹窗 / 切走分区之前调用：有未保存的改动时先弹「离开」确认，
 * 用户选「离开」或「保存」后才执行 proceed；没有未保存的改动时宿主不会拿到这个句柄，直接放行。
 */
export type QuickChatLeaveGuard = (proceed: () => void) => void;

export interface QuickChatPaneProps {
  /** 账号设置弹窗底部的动作位：「恢复默认 / 保存设置」渲染到这里。 */
  actionsHost?: HTMLElement | null;
  /** 把「未保存时先问一句」的句柄交给宿主；没有未保存改动时置回 null。 */
  leaveGuardRef?: MutableRefObject<QuickChatLeaveGuard | null>;
}

export function QuickChatPane({ actionsHost, leaveGuardRef }: QuickChatPaneProps = {}) {
  const { language } = useTheme();
  const t = PANE_COPY[language] ?? PANE_COPY.zh;
  const modeOptions = MODE_OPTIONS[language] ?? MODE_OPTIONS.zh;
  const modeLabels = QUICK_CHAT_MODE_LABELS[language] ?? QUICK_CHAT_MODE_LABELS.zh;

  const { config, loading, error, reload, applyConfig } = useQuickChatConfig(language);
  const { can, composition } = useComposition();

  const [draft, setDraft] = useState<{ mode: QuickChatMode; avatarId: string } | null>(null);
  const [saving, setSaving] = useState(false);
  const [confirm, setConfirm] = useState<QuickChatConfirmSpec | null>(null);
  const [leaveSpec, setLeaveSpec] = useState<QuickChatLeaveSpec | null>(null);
  const [editorState, setEditorState] = useState<
    | { open: false }
    | { open: true; mode: 'create' }
    | { open: true; mode: 'edit'; avatar: QuickChatAvatar }
  >({ open: false });
  const { items: toasts, push: pushToast, dismiss: dismissToast } = useToasts();
  const lastSyncedRef = useRef<{ mode: QuickChatMode; avatarId: string } | null>(null);
  const openSaveConfirmRef = useRef<() => void>(() => {});
  /** 最新的一份「保存」：离开确认里的「保存」存的是此刻的草稿，不能是注册守卫那一刻的旧闭包。 */
  const saveDraftRef = useRef<() => Promise<void>>(async () => {});
  const allowLeaveRef = useRef(false);

  const notify = useCallback(
    (tone: Feedback['tone'], text: string) => {
      pushToast(text, tone);
    },
    [pushToast],
  );

  /* 新手指引在无未保存更改（保存按钮禁用）时请求打开保存确认弹窗。 */
  useEffect(() => {
    const handleSaveRequest = () => openSaveConfirmRef.current();
    window.addEventListener(ONBOARDING_QUICKCHAT_SAVE_REQUEST_EVENT, handleSaveRequest);
    return () =>
      window.removeEventListener(ONBOARDING_QUICKCHAT_SAVE_REQUEST_EVENT, handleSaveRequest);
  }, []);

  useEffect(() => {
    if (!config) return;
    const prev = lastSyncedRef.current;
    lastSyncedRef.current = { mode: config.mode, avatarId: config.selectedAvatarId };
    setDraft((current) => {
      if (!current) return { mode: config.mode, avatarId: config.selectedAvatarId };
      if (prev && current.mode === prev.mode && current.avatarId === prev.avatarId) {
        return { mode: config.mode, avatarId: config.selectedAvatarId };
      }
      return current;
    });
  }, [config]);

  const avatars = useMemo(
    () => (config ? [...config.builtinAvatars, ...config.customAvatars] : []),
    [config],
  );
  const selectedAvatar = useMemo(
    () => avatars.find((avatar) => avatar.id === draft?.avatarId) ?? config?.selectedAvatar ?? avatars[0],
    [avatars, draft, config],
  );
  const dirty = Boolean(
    config && draft && (draft.mode !== config.mode || draft.avatarId !== config.selectedAvatarId),
  );
  /** 组合式配置尚未返回时不提前提示「入口未下发」。 */
  const canChat = !composition || can('ai.chat');

  // 未保存草稿实时同步给全局快捷入口，作为悬浮/顶栏形象的即时预览。
  useEffect(() => {
    if (!draft || !selectedAvatar) return;
    notifyQuickChatDraft({ mode: draft.mode, avatar: selectedAvatar });
  }, [draft, selectedAvatar]);

  useEffect(() => () => notifyQuickChatDraft(null), []);

  useEffect(() => {
    if (!dirty) return;
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => window.removeEventListener('beforeunload', onBeforeUnload);
  }, [dirty]);

  /* 有未保存改动时先确认再离开：用户选「离开」（丢弃）或「保存」之后才执行 proceed
     （跳到目标页 / 收起账号设置弹窗 / 切走分区）。每次渲染都换上最新的那份，拿到的草稿与文案不会是旧的。 */
  const requestLeaveRef = useRef<(proceed: () => void) => void>(() => {});
  requestLeaveRef.current = (proceed) => {
    setLeaveSpec({
      title: t.unsavedLeaveTitle,
      description: t.unsavedLeaveDesc,
      leaveLabel: t.unsavedLeaveConfirm,
      saveLabel: t.saveDialogConfirm,
      onLeave: async () => {
        setLeaveSpec(null);
        proceed();
      },
      onSave: async () => {
        await saveDraftRef.current();
        setLeaveSpec(null);
        proceed();
      },
    });
  };

  useEffect(() => {
    if (!dirty) return undefined;
    return registerLeaveGuard((next) => {
      if (allowLeaveRef.current) return true;
      requestLeaveRef.current(() => {
        allowLeaveRef.current = true;
        try {
          navigate(next);
        } finally {
          allowLeaveRef.current = false;
        }
      });
      return false;
    });
  }, [dirty]);

  // 宿主（账号设置弹窗）收起弹窗 / 切走分区前先经这个句柄问一句；没有未保存改动时句柄置回 null，宿主直接放行。
  useEffect(() => {
    if (!leaveGuardRef) return undefined;
    if (!dirty) {
      leaveGuardRef.current = null;
      return undefined;
    }
    leaveGuardRef.current = (proceed) => requestLeaveRef.current(proceed);
    return () => {
      leaveGuardRef.current = null;
    };
  }, [dirty, leaveGuardRef]);

  const saveDraft = async () => {
    if (!config || !draft) return;
    setSaving(true);
    try {
      const next = await quickChatApi.save({ mode: draft.mode, avatarId: draft.avatarId });
      applyConfig(next);
      lastSyncedRef.current = { mode: next.mode, avatarId: next.selectedAvatarId };
      setDraft({ mode: next.mode, avatarId: next.selectedAvatarId });
      notify('success', t.savedNotice(modeLabels[next.mode], localizedAvatarName(next.selectedAvatar, language)));
      notifyOnboardingQuickchatSaved();
    } finally {
      setSaving(false);
    }
  };
  saveDraftRef.current = saveDraft;

  const resetConfig = async () => {
    setSaving(true);
    try {
      const next = await quickChatApi.reset();
      applyConfig(next);
      lastSyncedRef.current = { mode: next.mode, avatarId: next.selectedAvatarId };
      setDraft({ mode: next.mode, avatarId: next.selectedAvatarId });
      notify('success', t.resetNotice);
    } finally {
      setSaving(false);
    }
  };

  const deleteAvatar = async (avatar: QuickChatAvatar) => {
    setSaving(true);
    try {
      const next = await quickChatApi.deleteAvatar(avatar.id);
      applyConfig(next);
      lastSyncedRef.current = { mode: next.mode, avatarId: next.selectedAvatarId };
      setDraft((current) => {
        if (!current || current.avatarId === avatar.id) {
          return { mode: next.mode, avatarId: next.selectedAvatarId };
        }
        return current;
      });
      notify('success', t.deletedNotice(localizedAvatarName(avatar, language)));
    } catch (err) {
      notify('danger', describeQuickChatError(err, language));
      throw err;
    } finally {
      setSaving(false);
    }
  };

  const handleAvatarSaved = (result: QuickChatAvatarMutationResult, mode: 'create' | 'edit') => {
    const next = result.config;
    applyConfig(next);
    lastSyncedRef.current = { mode: next.mode, avatarId: next.selectedAvatarId };
    setDraft((current) => {
      const nextMode = current?.mode ?? next.mode;
      if (next.selectedAvatarId === result.avatar.id) {
        return { mode: nextMode, avatarId: result.avatar.id };
      }
      return current ?? { mode: next.mode, avatarId: next.selectedAvatarId };
    });
    setEditorState({ open: false });
    notify(
      'success',
      mode === 'create' ? t.createdNotice(result.avatar.name) : t.updatedNotice(result.avatar.name),
    );
  };

  const openSaveConfirm = () => {
    if (!config || !draft || !selectedAvatar) return;
    const detail: string[] = [];
    if (draft.mode !== config.mode) {
      detail.push(t.modeChangeDetail(modeLabels[config.mode], modeLabels[draft.mode]));
    }
    if (draft.avatarId !== config.selectedAvatarId) {
      detail.push(t.avatarChangeDetail(config.selectedAvatar.name, selectedAvatar.name));
    }
    setConfirm({
      title: t.saveDialogTitle,
      description: t.saveDialogDesc,
      detail,
      confirmLabel: t.saveDialogConfirm,
      onConfirm: async () => {
        await saveDraft();
        setConfirm(null);
      },
    });
  };
  openSaveConfirmRef.current = openSaveConfirm;

  const openResetConfirm = () => {
    setConfirm({
      title: t.resetDialogTitle,
      description: t.resetDialogDesc,
      detail: [...t.resetDialogDetails],
      confirmLabel: t.resetDialogConfirm,
      danger: true,
      onConfirm: async () => {
        await resetConfig();
        setConfirm(null);
      },
    });
  };

  const openDeleteConfirm = (avatar: QuickChatAvatar) => {
    setConfirm({
      title: t.deleteDialogTitle(avatar.name),
      description: t.deleteDialogDesc,
      confirmLabel: t.deleteDialogConfirm,
      danger: true,
      onConfirm: async () => {
        await deleteAvatar(avatar);
        setConfirm(null);
      },
    });
  };

  return (
    <div className="qc" data-page="settings-quickchat">
      {actionsHost
        ? createPortal(
            <div className="qc-actions">
              {dirty ? <Tag color="warning" className="tag tag--warning">{t.unsavedTag}</Tag> : null}
              <Button
                htmlType="button"
                onClick={openResetConfirm}
                disabled={!config || saving}
                danger>
                <RotateCcw size={15} />
                {t.resetBtn}
              </Button>
              <Button
                htmlType="button"
                data-onboarding="quickchat-save-button"
                onClick={openSaveConfirm}
                disabled={!dirty || saving}
                type="primary">
                <Save size={15} />
                {saving ? t.savingBtn : t.saveBtn}
              </Button>
            </div>,
            actionsHost,
          )
        : null}

      <div className="qc-body">
        {loading ? <QuickChatSkeleton /> : null}

        {!loading && !config && error ? (
          <QuickChatLoadError message={error} onRetry={reload} />
        ) : null}

        {!loading && config && error ? (
          <div className="callout callout--danger inline-feedback qc-feedback" role="alert">
            <span>{t.refreshFailed(error)}</span>
            <Button htmlType="button" className="btn btn-sm btn-ghost" onClick={reload} type="text" size="small">
              {t.retry}
            </Button>
          </div>
        ) : null}

        {config && draft ? (
          <div className="ps-rows">
            <div className="ps-row">
              <span className="ps-row-label">{t.positionTitle}</span>
              {/* 两张入口选项卡整宽并排：标签占第一行，卡片另起一行 */}
              <div className="ps-row-body">
                <Radio.Group
                  className="qc-mode-grid"
                  data-onboarding="quickchat-entry-position"
                  value={draft.mode}
                  disabled={saving}
                  aria-label={t.positionGroupAria}
                  onChange={(event) => {
                    setDraft({ ...draft, mode: event.target.value as QuickChatMode });
                    notifyOnboardingQuickchatMode();
                  }}
                >
                  {modeOptions.map((option) => {
                    const active = draft.mode === option.mode;
                    return (
                      <Radio
                        key={option.mode}
                        value={option.mode}
                        className={active ? 'qc-mode is-active' : 'qc-mode'}
                        onClick={() => notifyOnboardingQuickchatMode()}
                      >
                        <span className="qc-mode-icon">
                          <QuickChatGlyph name={option.icon} />
                        </span>
                        <span className="qc-mode-copy">
                          <strong>{option.title}</strong>
                        </span>
                        <AppCheckMark size={16} className="qc-mode-check" />
                      </Radio>
                    );
                  })}
                </Radio.Group>
              </div>
            </div>

            <div className="ps-row">
              <span className="ps-row-label">{t.avatarTitle}</span>
              <div className="ps-row-control">
                <Button
                  htmlType="button"
                  disabled={saving}
                  onClick={() => setEditorState({ open: true, mode: 'create' })}
                >
                  <QuickChatGlyph name="plus" />
                  {t.newAvatarBtn}
                </Button>
              </div>
              <div className="ps-row-body">
                {avatars.length === 0 ? (
                  <QuickChatEmptyAvatars onRetry={reload} />
                ) : (
                  <Radio.Group
                    className="qc-avatar-grid"
                    value={draft.avatarId}
                    disabled={saving}
                    aria-label={t.avatarGroupAria}
                    onChange={(event) => setDraft({ ...draft, avatarId: event.target.value })}
                  >
                    {avatars.map((avatar) => (
                      <QuickChatAvatarOption
                        key={avatar.id}
                        avatar={avatar}
                        active={avatar.id === draft.avatarId}
                        disabled={saving}
                        onEdit={
                          !avatar.builtin
                            ? () => setEditorState({ open: true, mode: 'edit', avatar })
                            : undefined
                        }
                        onDelete={!avatar.builtin ? () => openDeleteConfirm(avatar) : undefined}
                      />
                    ))}
                  </Radio.Group>
                )}
              </div>
            </div>

            <div className="ps-row">
              <span className="ps-row-label">{t.previewTitle}</span>
              <div className="ps-row-body">
                {selectedAvatar ? (
                  <QuickChatPreviewStage avatar={selectedAvatar} mode={draft.mode} canChat={canChat} />
                ) : null}
                {selectedAvatar && !selectedAvatar.builtin ? (
                  <div className="qc-preview-bar">
                    <Button
                      htmlType="button"
                      variant="text"
                      color="default"
                      disabled={saving}
                      onClick={() =>
                        setEditorState({ open: true, mode: 'edit', avatar: selectedAvatar })
                      }
                    >
                      <QuickChatGlyph name="edit" />
                      {t.editSelectedBtn}
                    </Button>
                  </div>
                ) : null}
                {canChat ? null : <p className="qc-hint">{t.noCapabilityHint}</p>}
              </div>
            </div>

            <QuickChatModelCard />
          </div>
        ) : null}
      </div>

      <Slot id="settings.section" contextData={{ scope: 'quickchat' }} />

      <QuickChatConfirmDialog
        spec={confirm}
        onCancel={() => setConfirm(null)}
      />
      <QuickChatLeaveDialog
        spec={leaveSpec}
        onCancel={() => setLeaveSpec(null)}
      />

      <QuickChatAvatarEditorDialog
        open={editorState.open}
        mode={editorState.open ? editorState.mode : 'create'}
        avatar={editorState.open && editorState.mode === 'edit' ? editorState.avatar : null}
        isCurrentlyActive={Boolean(
          editorState.open &&
            editorState.mode === 'edit' &&
            config &&
            editorState.avatar.id === config.selectedAvatarId,
        )}
        onClose={() => setEditorState({ open: false })}
        onSaved={handleAvatarSaved}
      />

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
