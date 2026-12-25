/**
 * 长期记忆的新建/编辑弹窗与 MEMORY.md 实时预览弹窗。
 * 复用宿主 AppDialog（Ant Design Modal），遵循无障碍表单规范（fieldset/legend 单选组、明确 label 绑定与提交校验）。
 */
import type React from 'react';
import { useEffect, useId, useRef, useState } from 'react';
import { AppDialog } from '../../host/AppDialog';
import { useTheme, type Language } from '../../host/ThemeProvider';
import { describeError } from './ChatPage.api';
import type { CanonicalMemoryType, ChatMemory, MemoryDraft } from './ChatPage.types';
import { Button, Checkbox, Form, Input, Radio, type InputRef } from 'antd';
type TextAreaRef = React.ComponentRef<typeof Input.TextArea>;


interface MemoryDialogCopy {
  createTitle: string;
  editTitle: string;
  typeLegend: string;
  typeUser: string;
  typeFeedback: string;
  typeProject: string;
  typeReference: string;
  titleLabel: string;
  titlePlaceholder: string;
  descLabel: string;
  descPlaceholder: string;
  descHint: string;
  contentLabel: string;
  contentPlaceholder: string;
  filenameLabel: string;
  filenamePlaceholder: string;
  filenameHint: string;
  pinnedLabel: string;
  cancel: string;
  save: string;
  saving: string;
  titleRequired: string;
  contentRequired: string;
  previewTitle: string;
  previewEmpty: string;
  previewCount: (n: number) => string;
  close: string;
  loading: string;
  retry: string;
}

const COPY: Record<Language, MemoryDialogCopy> = {
  zh: {
    createTitle: '新建长期记忆',
    editTitle: '编辑长期记忆',
    typeLegend: '记忆类型',
    typeUser: '个人偏好',
    typeFeedback: '工作习惯 / 反馈',
    typeProject: '项目约定',
    typeReference: '参考线索',
    titleLabel: '标题',
    titlePlaceholder: '例如：回复结构偏好',
    descLabel: '召回触发说明',
    descPlaceholder: '一句话描述何时需要读取这条记忆',
    descHint: '写入 MEMORY.md 索引，供智能体判断是否加载全文。',
    contentLabel: '记忆正文（支持 Markdown）',
    contentPlaceholder: '写下希望跨会话记住的习惯、规范或长期目标（勿填写密码或令牌）…',
    filenameLabel: '文件名（可选）',
    filenamePlaceholder: '例如：user_reply_style.md',
    filenameHint: '仅字母、数字、点、下划线和短横线；留空自动生成。',
    pinnedLabel: '固定到核心记忆（始终注入系统上下文）',
    cancel: '取消',
    save: '保存记忆',
    saving: '保存中…',
    titleRequired: '请填写记忆标题',
    contentRequired: '请填写记忆正文',
    previewTitle: 'MEMORY.md 实时索引预览',
    previewEmpty: '当前暂无长期记忆。对话中让助手记住习惯，或点击「新建」添加第一条记忆。',
    previewCount: (n) => `共 ${n} 条生效记忆（固定条目内联展示，其余按需召回）`,
    close: '关闭',
    loading: '正在加载 MEMORY.md…',
    retry: '重试',
  },
  en: {
    createTitle: 'New long-term memory',
    editTitle: 'Edit long-term memory',
    typeLegend: 'Memory type',
    typeUser: 'Profile / Pref',
    typeFeedback: 'Habit / Feedback',
    typeProject: 'Project',
    typeReference: 'Reference',
    titleLabel: 'Title',
    titlePlaceholder: 'e.g. Response format preference',
    descLabel: 'Recall trigger',
    descPlaceholder: 'One line describing when the agent should read this memory',
    descHint: 'Shown in MEMORY.md so the agent knows when to load the full note.',
    contentLabel: 'Content (Markdown)',
    contentPlaceholder: 'Write durable habits, preferences, or project conventions (never store secrets)…',
    filenameLabel: 'Filename (optional)',
    filenamePlaceholder: 'e.g. user_reply_style.md',
    filenameHint: 'ASCII letters, digits, dots, underscores, or hyphens; auto-generated if blank.',
    pinnedLabel: 'Pin to core memory (always injected into system context)',
    cancel: 'Cancel',
    save: 'Save memory',
    saving: 'Saving…',
    titleRequired: 'Please enter a memory title.',
    contentRequired: 'Please enter memory content.',
    previewTitle: 'MEMORY.md Live Index',
    previewEmpty: 'No long-term memories yet. Ask the assistant to remember a habit or click Add.',
    previewCount: (n) => `${n} active memories (pinned items are inlined; others load on demand)`,
    close: 'Close',
    loading: 'Loading MEMORY.md…',
    retry: 'Retry',
  },
};

function canonicalTypeOf(memory?: ChatMemory | null): CanonicalMemoryType {
  const raw = memory?.memType ?? memory?.type ?? 'user';
  if (raw === 'feedback' || raw === 'project' || raw === 'reference' || raw === 'user') return raw;
  if (raw === 'fact') return 'reference';
  return 'user';
}

export function MemoryEditorDialog({
  memory,
  onClose,
  onSubmit,
}: {
  memory: ChatMemory | null;
  onClose: () => void;
  onSubmit: (draft: MemoryDraft, editId?: string) => Promise<void>;
}) {
  const { language } = useTheme();
  const t = COPY[language] ?? COPY.zh;
  const uid = useId();
  const isEdit = Boolean(memory);

  const [memType, setMemType] = useState<CanonicalMemoryType>(() => canonicalTypeOf(memory));
  const [title, setTitle] = useState(memory?.title || '');
  const [description, setDescription] = useState(memory?.description || '');
  const [content, setContent] = useState(memory?.content || memory?.text || '');
  const [filename, setFilename] = useState(memory?.filename || '');
  const [pinned, setPinned] = useState(Boolean(memory?.pinned));
  const [busy, setBusy] = useState(false);
  const [fieldError, setFieldError] = useState<{ field: 'title' | 'content' | 'form'; message: string } | null>(null);

  const titleRef = useRef<InputRef>(null);
  const contentRef = useRef<TextAreaRef>(null);

  const formId = `chat-memory-form-${uid}`;
  const titleId = `chat-memory-title-${uid}`;
  const descId = `chat-memory-desc-${uid}`;
  const descHintId = `chat-memory-desc-hint-${uid}`;
  const contentId = `chat-memory-content-${uid}`;
  const filenameId = `chat-memory-file-${uid}`;
  const filenameHintId = `chat-memory-file-hint-${uid}`;
  const pinnedId = `chat-memory-pinned-${uid}`;
  const errorId = `chat-memory-err-${uid}`;

  const submit = async () => {
        const cleanTitle = title.trim();
    const cleanContent = content.trim();
    if (!cleanTitle) {
      setFieldError({ field: 'title', message: t.titleRequired });
      titleRef.current?.focus();
      return;
    }
    if (!cleanContent) {
      setFieldError({ field: 'content', message: t.contentRequired });
      contentRef.current?.focus();
      return;
    }
    setBusy(true);
    setFieldError(null);
    try {
      await onSubmit(
        {
          title: cleanTitle,
          content: cleanContent,
          description: description.trim() || undefined,
          memType,
          filename: filename.trim() || undefined,
          pinned,
        },
        memory?.id,
      );
      onClose();
    } catch (err) {
      setFieldError({ field: 'form', message: describeError(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <AppDialog
      className="chat-dialog-blur-off"
      open
      onClose={onClose}
      busy={busy}
      size="md"
      title={isEdit ? t.editTitle : t.createTitle}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          <Button className="btn btn-primary" htmlType="submit" form={formId} disabled={busy} type="primary">
            {busy ? t.saving : t.save}
          </Button>
        </>
      }
    >
      <Form id={formId} className="chat-mem-form" noValidate onFinish={() => void submit()}>
        <fieldset className="chat-mem-fieldset">
          <legend className="chat-mem-legend">{t.typeLegend}</legend>
          <div className="chat-mem-radios">
            {(
              [
                ['user', t.typeUser],
                ['feedback', t.typeFeedback],
                ['project', t.typeProject],
                ['reference', t.typeReference],
              ] as const
            ).map(([value, label]) => (
              <label className="chat-mem-radio" key={value}>
                <Radio
                  name="memType"
                  value={value}
                  checked={memType === value}
                  onChange={() => setMemType(value)}
                />
                <span>{label}</span>
              </label>
            ))}
          </div>
        </fieldset>

        <div className="field">
          <label className="field-label" htmlFor={titleId}>
            {t.titleLabel} <span aria-hidden="true">*</span>
          </label>
          <Input
            ref={titleRef}
            className="input"
            id={titleId}
            name="title"
            type="text"
            maxLength={120}
            required
            value={title}
            placeholder={t.titlePlaceholder}
            aria-invalid={fieldError?.field === 'title' ? 'true' : undefined}
            aria-describedby={fieldError?.field === 'title' ? errorId : undefined}
            data-autofocus=""
            onChange={(ev) => {
              setTitle(ev.target.value);
              if (fieldError?.field === 'title') setFieldError(null);
            }}
          />
        </div>

        <div className="field">
          <label className="field-label" htmlFor={descId}>
            {t.descLabel}
          </label>
          <Input
            className="input"
            id={descId}
            name="description"
            type="text"
            maxLength={240}
            value={description}
            placeholder={t.descPlaceholder}
            aria-describedby={descHintId}
            onChange={(ev) => setDescription(ev.target.value)}
          />
          <span className="chat-mem-hint" id={descHintId}>
            {t.descHint}
          </span>
        </div>

        <div className="field">
          <label className="field-label" htmlFor={contentId}>
            {t.contentLabel} <span aria-hidden="true">*</span>
          </label>
          <Input.TextArea
            ref={contentRef}
            className="input chat-mem-textarea"
            id={contentId}
            name="content"
            rows={5}
            maxLength={16000}
            required
            value={content}
            placeholder={t.contentPlaceholder}
            aria-invalid={fieldError?.field === 'content' ? 'true' : undefined}
            aria-describedby={fieldError?.field === 'content' ? errorId : undefined}
            onChange={(ev) => {
              setContent(ev.target.value);
              if (fieldError?.field === 'content') setFieldError(null);
            }}
          />
        </div>

        <div className="field">
          <label className="field-label" htmlFor={filenameId}>
            {t.filenameLabel}
          </label>
          <Input
            className="input"
            id={filenameId}
            name="filename"
            type="text"
            maxLength={80}
            value={filename}
            placeholder={t.filenamePlaceholder}
            autoCorrect="off"
            autoCapitalize="none"
            spellCheck={false}
            aria-describedby={filenameHintId}
            onChange={(ev) => setFilename(ev.target.value)}
          />
          <span className="chat-mem-hint" id={filenameHintId}>
            {t.filenameHint}
          </span>
        </div>

        <label className="chat-mem-check" htmlFor={pinnedId}>
          <Checkbox
            id={pinnedId}
            name="pinned"

            checked={pinned}
            onChange={(ev) => setPinned(ev.target.checked)}
          />
          <span>{t.pinnedLabel}</span>
        </label>

        {fieldError ? (
          <div className="callout callout--danger chat-confirm-error" id={errorId} role="status" aria-live="polite">
            {fieldError.message}
          </div>
        ) : null}
      </Form>
    </AppDialog>
  );
}

export function MemoryMarkdownDialog({
  loadMarkdown,
  onClose,
}: {
  loadMarkdown: () => Promise<{ markdown: string; total: number }>;
  onClose: () => void;
}) {
  const { language } = useTheme();
  const t = COPY[language] ?? COPY.zh;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [markdown, setMarkdown] = useState('');
  const [total, setTotal] = useState(0);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    setError(null);
    loadMarkdown()
      .then((res) => {
        if (!alive) return;
        setMarkdown(res.markdown || '');
        setTotal(res.total || 0);
      })
      .catch((err) => {
        if (alive) setError(describeError(err));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [loadMarkdown, tick]);

  return (
    <AppDialog
      className="chat-dialog-blur-off"
      open
      onClose={onClose}
      size="lg"
      title={t.previewTitle}
      footer={
        <Button className="btn" htmlType="button" onClick={onClose} data-autofocus="">
          {t.close}
        </Button>
      }
    >
      {loading ? (
        <div className="chat-mem-md-state">{t.loading}</div>
      ) : error ? (
        <div className="callout callout--danger">
          <div>{error}</div>
          <Button className="btn btn-sm" htmlType="button" onClick={() => setTick((v) => v + 1)} size="small">
            {t.retry}
          </Button>
        </div>
      ) : (
        <div className="chat-mem-md-wrap">
          <div className="chat-mem-md-meta">{t.previewCount(total)}</div>
          {markdown.trim() ? (
            <pre className="chat-mem-md-pre">
              <code>{markdown}</code>
            </pre>
          ) : (
            <div className="chat-mem-md-state">{t.previewEmpty}</div>
          )}
        </div>
      )}
    </AppDialog>
  );
}
