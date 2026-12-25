/**
 * 主动唤醒规则的新建 / 编辑弹窗与最近执行记录查看弹窗。
 * 复用宿主 AppDialog（Ant Design Modal），遵循无障碍表单规范（fieldset/legend 单选组、
 * 标识符输入关闭拼写纠错、提交时校验并聚焦首个错误字段、滚动区阻止链式滚动）。
 */
import type React from 'react';
import { useEffect, useId, useRef, useState } from 'react';
import { AppDialog } from '../../host/AppDialog';
import { useTheme, type Language } from '../../host/ThemeProvider';
import { chatApi, describeError } from './ChatPage.api';
import { ChatEllipsisText } from './ChatPage.ellipsisText';
import type {
  AgentWakeup,
  AgentWakeupDraft,
  AgentWakeupRun,
  AgentWakeupTemplate,
  WakeupExecCapability,
  WakeupExecutionMode,
  WakeupTriggerType,
} from './ChatPage.types';
import { Button, Checkbox, DatePicker, Form, Input, Radio, Tag, type InputRef } from 'antd';
type TextAreaRef = React.ComponentRef<typeof Input.TextArea>;
import dayjs, { type Dayjs } from 'dayjs';


interface WakeupDialogCopy {
  createTitle: string;
  editTitle: string;
  templatesLabel: string;
  triggerLegend: string;
  triggerOnce: string;
  triggerCron: string;
  triggerRepoSync: string;
  triggerChangeset: string;
  nameLabel: string;
  namePlaceholder: string;
  runAtLabel: string;
  runAtHint: string;
  oncePresets: Array<{ label: string; minutes: number }>;
  cronLabel: string;
  cronPlaceholder: string;
  cronHint: string;
  cronPresets: Array<{ label: string; expr: string }>;
  timezoneLabel: string;
  promptLabel: string;
  promptPlaceholder: string;
  quietLabel: string;
  quietTo: string;
  quietHint: string;
  cooldownLabel: string;
  cooldownHint: string;
  bindCurrentProject: string;
  enabledLabel: string;
  execModeLegend: string;
  execModeReadonly: string;
  execModeAnalyze: string;
  execModeControlled: string;
  execModeHint: Record<WakeupExecutionMode, string>;
  execCapsLabel: string;
  execCapApiRun: string;
  execCapUiRun: string;
  execCapImpactAnalyze: string;
  targetEnvLabel: string;
  targetEnvPlaceholder: string;
  targetNodeLabel: string;
  targetNodePlaceholder: string;
  execProjectRequired: string;
  execCapsRequired: string;
  cancel: string;
  save: string;
  saving: string;
  nameRequired: string;
  runAtRequired: string;
  cronRequired: string;
  promptRequired: string;
  quietIncomplete: string;
  runsTitle: (name: string) => string;
  runsLoading: string;
  runsEmpty: string;
  close: string;
  retry: string;
  statusMap: Record<string, string>;
}

const COPY: Record<Language, WakeupDialogCopy> = {
  zh: {
    createTitle: '新建主动唤醒规则',
    editTitle: '编辑主动唤醒规则',
    templatesLabel: '快捷模板',
    triggerLegend: '触发方式',
    triggerOnce: '一次性定时',
    triggerCron: '周期 Cron',
    triggerRepoSync: '仓库同步后',
    triggerChangeset: '版本变更集更新',
    nameLabel: '规则名称',
    namePlaceholder: '例如：工作日晨间巡检简报',
    runAtLabel: '触发时间（执行一次后自动停用）',
    runAtHint: '到点执行一次，引擎会自动停用规则，不会重复打扰。',
    oncePresets: [
      { label: '1 分钟后', minutes: 1 },
      { label: '5 分钟后', minutes: 5 },
      { label: '30 分钟后', minutes: 30 },
      { label: '1 小时后', minutes: 60 },
    ],
    cronLabel: 'Cron 表达式（5 段：分 时 日 月 周）',
    cronPlaceholder: '0 9 * * 1-5',
    cronHint: '按所选时区触发，例如 0 9 * * 1-5 表示工作日 09:00。',
    cronPresets: [
      { label: '工作日 09:00', expr: '0 9 * * 1-5' },
      { label: '每天 09:00', expr: '0 9 * * *' },
      { label: '每天 18:00', expr: '0 18 * * *' },
      { label: '每周一 09:30', expr: '30 9 * * 1' },
    ],
    timezoneLabel: '时区（IANA）',
    promptLabel: '唤醒任务指令',
    promptPlaceholder: '写明唤醒时希望助手结合长期记忆完成什么分析，以及如何输出结果…',
    quietLabel: '静默时段（可选，不打扰）',
    quietTo: '至',
    quietHint: '24 小时制 HH:MM，支持跨午夜（如 23:00 至 08:00）；留空表示全天允许。',
    cooldownLabel: '防抖冷却（秒）',
    cooldownHint: '事件触发的最小间隔，避免短时间内重复推送。',
    bindCurrentProject: '仅监听当前项目（取消则跟随工作区任意可见项目）',
    enabledLabel: '保存后立即启用',
    execModeLegend: '执行档位',
    execModeReadonly: '仅读记忆（默认）',
    execModeAnalyze: '只读分析变更与追溯',
    execModeControlled: '受控回归执行',
    execModeHint: {
      readonly: '只读取个人长期记忆并输出提醒或简报，不调用项目工具。',
      analyze: '允许只读查询版本变更集、提交 diff、需求与四层追溯矩阵，输出影响范围与建议回归清单，不执行写入。',
      controlled_exec: '须绑定具体项目；仅放开下方勾选的回归能力并按当前账号权限实时校验。',
    },
    execCapsLabel: '允许执行的受控能力',
    execCapApiRun: '执行接口/场景回归（run_cases）',
    execCapUiRun: '执行 UI 自动化回归（ui_run_start）',
    execCapImpactAnalyze: '生成并落库需码对照/提交影响分析',
    targetEnvLabel: '固定环境 ID（可选）',
    targetEnvPlaceholder: '如 env-xxxx，留空则使用默认环境',
    targetNodeLabel: '固定节点 ID（可选）',
    targetNodePlaceholder: '如 node-xxxx，留空则由服务端执行',
    execProjectRequired: '受控回归执行模式必须绑定具体项目，请先进入项目并勾选「仅监听当前项目」。',
    execCapsRequired: '受控回归执行模式请至少勾选一项允许执行的能力。',
    cancel: '取消',
    save: '保存规则',
    saving: '保存中…',
    nameRequired: '请填写规则名称',
    runAtRequired: '请选择晚于当前时间的触发时间',
    cronRequired: '定时唤醒需填写 5 段 Cron 表达式',
    promptRequired: '请填写唤醒任务指令',
    quietIncomplete: '静默开始与结束时间须同时填写或同时留空',
    runsTitle: (name) => `执行记录 · ${name}`,
    runsLoading: '正在加载执行记录…',
    runsEmpty: '尚无执行记录。可点击「立即试跑」验证规则效果。',
    close: '关闭',
    retry: '重试',
    statusMap: {
      succeeded: '已完成',
      failed: '失败',
      skipped: '已跳过',
      running: '运行中',
    },
  },
  en: {
    createTitle: 'New proactive wakeup',
    editTitle: 'Edit proactive wakeup',
    templatesLabel: 'Quick templates',
    triggerLegend: 'Trigger',
    triggerOnce: 'One-time',
    triggerCron: 'Cron schedule',
    triggerRepoSync: 'On repo sync',
    triggerChangeset: 'On version changeset',
    nameLabel: 'Rule name',
    namePlaceholder: 'e.g. Weekday Morning Briefing',
    runAtLabel: 'Trigger time (auto-disables after running once)',
    runAtHint: 'Runs once at the scheduled time, then automatically disables itself.',
    oncePresets: [
      { label: 'In 1 min', minutes: 1 },
      { label: 'In 5 min', minutes: 5 },
      { label: 'In 30 min', minutes: 30 },
      { label: 'In 1 hr', minutes: 60 },
    ],
    cronLabel: 'Cron expression (5 fields: min hour dom mon dow)',
    cronPlaceholder: '0 9 * * 1-5',
    cronHint: 'Evaluated in the selected timezone, e.g. 0 9 * * 1-5 for weekdays at 09:00.',
    cronPresets: [
      { label: 'Weekdays 09:00', expr: '0 9 * * 1-5' },
      { label: 'Daily 09:00', expr: '0 9 * * *' },
      { label: 'Daily 18:00', expr: '0 18 * * *' },
      { label: 'Mon 09:30', expr: '30 9 * * 1' },
    ],
    timezoneLabel: 'Timezone (IANA)',
    promptLabel: 'Wakeup instruction',
    promptPlaceholder: 'Describe what the agent should review using long-term memory and how to present the result…',
    quietLabel: 'Quiet hours (optional)',
    quietTo: 'to',
    quietHint: '24h HH:MM format, overnight ranges supported (e.g. 23:00 to 08:00).',
    cooldownLabel: 'Cooldown (seconds)',
    cooldownHint: 'Minimum interval between event triggers to avoid alert storms.',
    bindCurrentProject: 'Scope to current project only',
    enabledLabel: 'Enable immediately',
    execModeLegend: 'Execution mode',
    execModeReadonly: 'Memory only (default)',
    execModeAnalyze: 'Read-only impact analysis',
    execModeControlled: 'Controlled regression',
    execModeHint: {
      readonly: 'Reads personal memory only to produce reminders or briefings; no project tools.',
      analyze: 'Allows read-only changeset, commit diff, requirement, and traceability tools; no writes.',
      controlled_exec: 'Requires a bound project; unlocks only the checked capabilities under your RBAC.',
    },
    execCapsLabel: 'Allowed execution capabilities',
    execCapApiRun: 'Run API/scenario cases (run_cases)',
    execCapUiRun: 'Run UI automation cases (ui_run_start)',
    execCapImpactAnalyze: 'Persist code-compare / commit-impact reports',
    targetEnvLabel: 'Fixed environment ID (optional)',
    targetEnvPlaceholder: 'e.g. env-xxxx (default if blank)',
    targetNodeLabel: 'Fixed node ID (optional)',
    targetNodePlaceholder: 'e.g. node-xxxx (server-side if blank)',
    execProjectRequired: 'Controlled regression requires a bound project.',
    execCapsRequired: 'Select at least one allowed execution capability.',
    cancel: 'Cancel',
    save: 'Save rule',
    saving: 'Saving…',
    nameRequired: 'Please enter a rule name.',
    runAtRequired: 'Please pick a trigger time in the future.',
    cronRequired: 'Cron schedule requires a 5-field cron expression.',
    promptRequired: 'Please enter a wakeup instruction.',
    quietIncomplete: 'Provide both quiet start and end times, or leave both blank.',
    runsTitle: (name) => `Run history · ${name}`,
    runsLoading: 'Loading run history…',
    runsEmpty: 'No runs yet. Click Run now to test this rule immediately.',
    close: 'Close',
    retry: 'Retry',
    statusMap: {
      succeeded: 'Done',
      failed: 'Failed',
      skipped: 'Skipped',
      running: 'Running',
    },
  },
};

function toLocalRunAt(iso?: string | null, fallbackMinutes = 10): Dayjs {
  const parsed = iso ? dayjs(iso) : null;
  return parsed?.isValid() ? parsed : dayjs().add(fallbackMinutes, 'minute');
}

export function WakeupEditorDialog({
  wakeup,
  templates,
  projectId,
  onClose,
  onSubmit,
}: {
  wakeup: AgentWakeup | null;
  templates: AgentWakeupTemplate[];
  projectId?: string | null;
  onClose: () => void;
  onSubmit: (draft: AgentWakeupDraft, editId?: string) => Promise<void>;
}) {
  const { language } = useTheme();
  const t = COPY[language] ?? COPY.zh;
  const uid = useId();
  const isEdit = Boolean(wakeup);

  const [triggerType, setTriggerType] = useState<WakeupTriggerType>(wakeup?.triggerType ?? 'cron');
  const [name, setName] = useState(wakeup?.name ?? '');
  const [runAtLocal, setRunAtLocal] = useState<Dayjs | null>(() =>
    toLocalRunAt(wakeup?.triggerType === 'once' ? (wakeup.runAt ?? wakeup.nextRunAt) : null, 10),
  );
  const [cronExpr, setCronExpr] = useState(wakeup?.cronExpr || '0 9 * * 1-5');
  const [timezone, setTimezone] = useState(wakeup?.timezone || 'Asia/Shanghai');
  const [prompt, setPrompt] = useState(wakeup?.prompt ?? '');
  const [quietStart, setQuietStart] = useState(wakeup?.quietStart ?? '');
  const [quietEnd, setQuietEnd] = useState(wakeup?.quietEnd ?? '');
  const [cooldownSeconds, setCooldownSeconds] = useState(String(wakeup?.cooldownSeconds ?? 300));
  const [bindProject, setBindProject] = useState(Boolean(wakeup ? wakeup.projectId : projectId));
  const [executionMode, setExecutionMode] = useState<WakeupExecutionMode>(
    wakeup?.executionMode ?? 'readonly',
  );
  const [allowedExecTools, setAllowedExecTools] = useState<WakeupExecCapability[]>(
    wakeup?.allowedExecTools ?? [],
  );
  const [targetEnvironmentId, setTargetEnvironmentId] = useState(wakeup?.targetEnvironmentId ?? '');
  const [targetNodeId, setTargetNodeId] = useState(wakeup?.targetNodeId ?? '');
  const [enabled, setEnabled] = useState(wakeup ? wakeup.enabled : true);
  const [busy, setBusy] = useState(false);
  const [fieldError, setFieldError] = useState<{
    field: 'name' | 'runAt' | 'cron' | 'prompt' | 'quiet' | 'form';
    message: string;
  } | null>(null);

  const nameRef = useRef<InputRef>(null);
  const runAtRef = useRef<React.ComponentRef<typeof DatePicker> | null>(null);
  const cronRef = useRef<InputRef>(null);
  const promptRef = useRef<TextAreaRef>(null);
  const quietStartRef = useRef<InputRef>(null);

  const formId = `chat-wk-form-${uid}`;
  const nameId = `chat-wk-name-${uid}`;
  const runAtId = `chat-wk-runat-${uid}`;
  const runAtHintId = `chat-wk-runat-hint-${uid}`;
  const cronId = `chat-wk-cron-${uid}`;
  const cronHintId = `chat-wk-cron-hint-${uid}`;
  const tzId = `chat-wk-tz-${uid}`;
  const promptId = `chat-wk-prompt-${uid}`;
  const quietStartId = `chat-wk-qstart-${uid}`;
  const quietEndId = `chat-wk-qend-${uid}`;
  const quietHintId = `chat-wk-qhint-${uid}`;
  const cdId = `chat-wk-cd-${uid}`;
  const targetEnvId = `chat-wk-env-${uid}`;
  const targetNodeInputId = `chat-wk-node-${uid}`;
  const errorId = `chat-wk-err-${uid}`;

  const applyTemplate = (tpl: AgentWakeupTemplate) => {
    setTriggerType(tpl.triggerType);
    setName(language === 'en' ? tpl.nameEn : tpl.nameZh);
    if (tpl.cronExpr) setCronExpr(tpl.cronExpr);
    if (tpl.triggerType === 'once') {
      setRunAtLocal(toLocalRunAt(null, tpl.delayMinutes || 10));
    }
    setTimezone(tpl.timezone || 'Asia/Shanghai');
    setPrompt(language === 'en' ? tpl.promptEn : tpl.promptZh);
    setCooldownSeconds(String(tpl.cooldownSeconds));
    setQuietStart(tpl.quietStart || '');
    setQuietEnd(tpl.quietEnd || '');
    setExecutionMode(tpl.executionMode ?? 'readonly');
    setAllowedExecTools(tpl.allowedExecTools ?? []);
    setTargetEnvironmentId('');
    setTargetNodeId('');
    setFieldError(null);
  };

  const toggleExecCap = (cap: WakeupExecCapability, checked: boolean) => {
    setAllowedExecTools((prev) =>
      checked ? (prev.includes(cap) ? prev : [...prev, cap]) : prev.filter((item) => item !== cap),
    );
    if (fieldError?.field === 'form') setFieldError(null);
  };

  const submit = async () => {
        const cleanName = name.trim();
    const cleanCron = cronExpr.trim();
    const cleanPrompt = prompt.trim();
    const cleanQStart = quietStart.trim();
    const cleanQEnd = quietEnd.trim();

    if (!cleanName) {
      setFieldError({ field: 'name', message: t.nameRequired });
      nameRef.current?.focus();
      return;
    }
    let resolvedRunAtIso: string | undefined;
    if (triggerType === 'once') {
      const parsed = runAtLocal;
      if (!parsed?.isValid()) {
        setFieldError({ field: 'runAt', message: t.runAtRequired });
        runAtRef.current?.focus();
        return;
      }
      resolvedRunAtIso = parsed.toISOString();
    }
    if (triggerType === 'cron' && !cleanCron) {
      setFieldError({ field: 'cron', message: t.cronRequired });
      cronRef.current?.focus();
      return;
    }
    if (!cleanPrompt) {
      setFieldError({ field: 'prompt', message: t.promptRequired });
      promptRef.current?.focus();
      return;
    }
    if (Boolean(cleanQStart) !== Boolean(cleanQEnd)) {
      setFieldError({ field: 'quiet', message: t.quietIncomplete });
      quietStartRef.current?.focus();
      return;
    }
    const resolvedProjectId = bindProject ? (wakeup?.projectId || projectId || '') : '';
    if (executionMode === 'controlled_exec') {
      if (!resolvedProjectId) {
        setFieldError({ field: 'form', message: t.execProjectRequired });
        return;
      }
      if (allowedExecTools.length === 0) {
        setFieldError({ field: 'form', message: t.execCapsRequired });
        return;
      }
    }

    setBusy(true);
    setFieldError(null);
    try {
      const cdNum = Math.max(0, Math.min(86400, Number.parseInt(cooldownSeconds, 10) || 0));
      await onSubmit(
        {
          name: cleanName,
          triggerType,
          prompt: cleanPrompt,
          cronExpr: triggerType === 'cron' ? cleanCron : '',
          ...(triggerType === 'once' && resolvedRunAtIso ? { runAt: resolvedRunAtIso } : {}),
          timezone: timezone.trim() || 'Asia/Shanghai',
          projectId: resolvedProjectId,
          enabled,
          cooldownSeconds: cdNum,
          quietStart: cleanQStart,
          quietEnd: cleanQEnd,
          executionMode,
          allowedExecTools: executionMode === 'controlled_exec' ? allowedExecTools : [],
          targetEnvironmentId: executionMode === 'controlled_exec' ? targetEnvironmentId.trim() : '',
          targetNodeId: executionMode === 'controlled_exec' ? targetNodeId.trim() : '',
        },
        wakeup?.id,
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
        {!isEdit && templates.length > 0 ? (
          <div className="chat-wk-templates">
            <span className="chat-mem-label">{t.templatesLabel}</span>
            <div className="chat-wk-tpl-row">
              {templates.map((tpl) => (
                <Button
                  key={tpl.id}
                  htmlType="button"
                  className="btn btn-sm"
                  onClick={() => applyTemplate(tpl)}
                  disabled={busy}
                 size="small">
                  {language === 'en' ? tpl.nameEn : tpl.nameZh}
                </Button>
              ))}
            </div>
          </div>
        ) : null}

        <fieldset className="chat-mem-fieldset">
          <legend className="chat-mem-legend">{t.triggerLegend}</legend>
          <div className="chat-mem-radios">
            {(
              [
                ['once', t.triggerOnce],
                ['cron', t.triggerCron],
                ['repo_sync', t.triggerRepoSync],
                ['version_changeset', t.triggerChangeset],
              ] as const
            ).map(([val, label]) => (
              <label key={val} className="chat-mem-radio">
                <Radio
                  name="triggerType"
                  value={val}
                  checked={triggerType === val}
                  onChange={() => {
                    setTriggerType(val);
                    if (val === 'once' && !runAtLocal) {
                      setRunAtLocal(toLocalRunAt(null, 10));
                    }
                    setFieldError(null);
                  }}
                />
                <span>{label}</span>
              </label>
            ))}
          </div>
        </fieldset>

        <div className="chat-mem-field">
          <label className="chat-mem-label" htmlFor={nameId}>
            {t.nameLabel}
          </label>
          <Input
            ref={nameRef}
            id={nameId}
            name="name"
            className="input"
            type="text"
            data-autofocus
            maxLength={64}
            required
            value={name}
            placeholder={t.namePlaceholder}
            aria-invalid={fieldError?.field === 'name' || undefined}
            aria-describedby={fieldError?.field === 'name' ? errorId : undefined}
            onChange={(e) => {
              setName(e.target.value);
              if (fieldError?.field === 'name') setFieldError(null);
            }}
          />
        </div>

        {triggerType === 'once' ? (
          <div className="chat-mem-field">
            <label className="chat-mem-label" htmlFor={runAtId}>
              {t.runAtLabel}
            </label>
            <DatePicker
              ref={runAtRef}
              id={runAtId}
              name="runAt"
              className="input"

              value={runAtLocal}
              aria-invalid={fieldError?.field === 'runAt' || undefined}
              aria-describedby={fieldError?.field === 'runAt' ? `${runAtHintId} ${errorId}` : runAtHintId}
              showTime
              onChange={(date) => {
                setRunAtLocal(date);
                if (fieldError?.field === 'runAt') setFieldError(null);
              }}
            />
            <div className="chat-wk-presets">
              {t.oncePresets.map((preset) => (
                <Button
                  key={preset.minutes}
                  htmlType="button"
                  className="chat-wk-preset"
                  onClick={() => {
                    setRunAtLocal(toLocalRunAt(null, preset.minutes));
                    if (fieldError?.field === 'runAt') setFieldError(null);
                  }}
                >
                  {preset.label}
                </Button>
              ))}
            </div>
            <span id={runAtHintId} className="chat-mem-hint">
              {t.runAtHint}
            </span>
          </div>
        ) : null}

        {triggerType === 'cron' ? (
          <div className="chat-mem-field">
            <label className="chat-mem-label" htmlFor={cronId}>
              {t.cronLabel}
            </label>
            <Input
              ref={cronRef}
              id={cronId}
              name="cronExpr"
              className="input"
              type="text"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              value={cronExpr}
              placeholder={t.cronPlaceholder}
              aria-invalid={fieldError?.field === 'cron' || undefined}
              aria-describedby={fieldError?.field === 'cron' ? `${cronHintId} ${errorId}` : cronHintId}
              onChange={(e) => {
                setCronExpr(e.target.value);
                if (fieldError?.field === 'cron') setFieldError(null);
              }}
            />
            <div className="chat-wk-presets">
              {t.cronPresets.map((preset) => (
                <Button
                  key={preset.expr}
                  htmlType="button"
                  className={`chat-wk-preset${cronExpr.trim() === preset.expr ? ' is-active' : ''}`}
                  onClick={() => setCronExpr(preset.expr)}
                >
                  {preset.label}
                </Button>
              ))}
            </div>
            <span id={cronHintId} className="chat-mem-hint">
              {t.cronHint}
            </span>
          </div>
        ) : null}

        <div className="chat-mem-field">
          <label className="chat-mem-label" htmlFor={promptId}>
            {t.promptLabel}
          </label>
          <Input.TextArea
            ref={promptRef}
            id={promptId}
            name="prompt"
            className="input chat-mem-textarea"
            rows={4}
            required
            maxLength={4000}
            value={prompt}
            placeholder={t.promptPlaceholder}
            aria-invalid={fieldError?.field === 'prompt' || undefined}
            aria-describedby={fieldError?.field === 'prompt' ? errorId : undefined}
            onChange={(e) => {
              setPrompt(e.target.value);
              if (fieldError?.field === 'prompt') setFieldError(null);
            }}
          />
        </div>

        <div className="chat-wk-grid">
          <div className="chat-mem-field">
            <label className="chat-mem-label" htmlFor={tzId}>
              {t.timezoneLabel}
            </label>
            <Input
              id={tzId}
              name="timezone"
              className="input"
              type="text"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              value={timezone}
              onChange={(e) => setTimezone(e.target.value)}
            />
          </div>
          {triggerType !== 'cron' && triggerType !== 'once' ? (
            <div className="chat-mem-field">
              <label className="chat-mem-label" htmlFor={cdId}>
                {t.cooldownLabel}
              </label>
              <Input
                id={cdId}
                name="cooldownSeconds"
                className="input"
                type="number"
                min={0}
                max={86400}
                value={cooldownSeconds}
                onChange={(e) => setCooldownSeconds(e.target.value)}
              />
            </div>
          ) : null}
        </div>

        <div className="chat-mem-field">
          <span className="chat-mem-label">{t.quietLabel}</span>
          <div className="chat-wk-quiet">
            <Input
              ref={quietStartRef}
              id={quietStartId}
              name="quietStart"
              className="input"
              type="text"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              placeholder="23:00"
              aria-label={`${t.quietLabel} start`}
              aria-invalid={fieldError?.field === 'quiet' || undefined}
              aria-describedby={quietHintId}
              value={quietStart}
              onChange={(e) => {
                setQuietStart(e.target.value);
                if (fieldError?.field === 'quiet') setFieldError(null);
              }}
            />
            <span className="chat-mem-hint">{t.quietTo}</span>
            <Input
              id={quietEndId}
              name="quietEnd"
              className="input"
              type="text"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              placeholder="08:00"
              aria-label={`${t.quietLabel} end`}
              aria-invalid={fieldError?.field === 'quiet' || undefined}
              aria-describedby={quietHintId}
              value={quietEnd}
              onChange={(e) => {
                setQuietEnd(e.target.value);
                if (fieldError?.field === 'quiet') setFieldError(null);
              }}
            />
          </div>
          <span id={quietHintId} className="chat-mem-hint">
            {t.quietHint}
          </span>
        </div>

        <fieldset className="chat-mem-fieldset">
          <legend className="chat-mem-legend">{t.execModeLegend}</legend>
          <div className="chat-mem-radios">
            {(
              [
                ['readonly', t.execModeReadonly],
                ['analyze', t.execModeAnalyze],
                ['controlled_exec', t.execModeControlled],
              ] as const
            ).map(([val, label]) => (
              <label key={val} className="chat-mem-radio">
                <Radio
                  name="executionMode"
                  value={val}
                  checked={executionMode === val}
                  onChange={() => {
                    setExecutionMode(val);
                    if (val === 'controlled_exec') {
                      if (projectId || wakeup?.projectId) setBindProject(true);
                      if (allowedExecTools.length === 0) setAllowedExecTools(['api_run']);
                    }
                    if (fieldError?.field === 'form') setFieldError(null);
                  }}
                />
                <span>{label}</span>
              </label>
            ))}
          </div>
          <span className="chat-mem-hint">{t.execModeHint[executionMode]}</span>
        </fieldset>

        {executionMode === 'controlled_exec' ? (
          <div className="chat-mem-field">
            <span className="chat-mem-label">{t.execCapsLabel}</span>
            <div className="chat-mem-radios">
              {(
                [
                  ['api_run', t.execCapApiRun],
                  ['ui_run', t.execCapUiRun],
                  ['impact_analyze', t.execCapImpactAnalyze],
                ] as const
              ).map(([cap, label]) => (
                <label key={cap} className="chat-mem-check">
                  <Checkbox
                    name={`execCap-${cap}`}
                    checked={allowedExecTools.includes(cap)}
                    onChange={(e) => toggleExecCap(cap, e.target.checked)}
                  />
                  <span>{label}</span>
                </label>
              ))}
            </div>
            <div className="chat-wk-grid">
              <div className="chat-mem-field">
                <label className="chat-mem-label" htmlFor={targetEnvId}>
                  {t.targetEnvLabel}
                </label>
                <Input
                  id={targetEnvId}
                  name="targetEnvironmentId"
                  className="input"
                  type="text"
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                  maxLength={80}
                  value={targetEnvironmentId}
                  placeholder={t.targetEnvPlaceholder}
                  onChange={(e) => setTargetEnvironmentId(e.target.value)}
                />
              </div>
              <div className="chat-mem-field">
                <label className="chat-mem-label" htmlFor={targetNodeInputId}>
                  {t.targetNodeLabel}
                </label>
                <Input
                  id={targetNodeInputId}
                  name="targetNodeId"
                  className="input"
                  type="text"
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                  maxLength={80}
                  value={targetNodeId}
                  placeholder={t.targetNodePlaceholder}
                  onChange={(e) => setTargetNodeId(e.target.value)}
                />
              </div>
            </div>
          </div>
        ) : null}

        {projectId || wakeup?.projectId ? (
          <label className="chat-mem-check">
            <Checkbox

              name="bindProject"
              checked={bindProject}
              disabled={executionMode === 'controlled_exec'}
              onChange={(e) => setBindProject(e.target.checked)}
            />
            <span>{t.bindCurrentProject}</span>
          </label>
        ) : null}

        <label className="chat-mem-check">
          <Checkbox

            name="enabled"
            checked={enabled}
            onChange={(e) => setEnabled(e.target.checked)}
          />
          <span>{t.enabledLabel}</span>
        </label>

        {fieldError ? (
          <div id={errorId} className="dialog-error" role="alert" aria-live="polite">
            {fieldError.message}
          </div>
        ) : null}
      </Form>
    </AppDialog>
  );
}

const RUN_STATUS_COLOR: Record<string, 'success' | 'error' | 'processing' | 'default'> = {
  succeeded: 'success',
  failed: 'error',
  running: 'processing',
  skipped: 'default',
};

export function WakeupRunsDialog({
  wakeup,
  onClose,
}: {
  wakeup: AgentWakeup;
  onClose: () => void;
}) {
  const { language } = useTheme();
  const t = COPY[language] ?? COPY.zh;
  const [runs, setRuns] = useState<AgentWakeupRun[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    chatApi
      .listWakeupRuns(wakeup.id, 30)
      .then((res) => {
        if (active) setRuns(res.items ?? []);
      })
      .catch((err) => {
        if (active) setError(describeError(err));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [wakeup.id, nonce]);

  return (
    <AppDialog
      className="chat-dialog-blur-off"
      open
      onClose={onClose}
      size="md"
      title={t.runsTitle(wakeup.name)}
      footer={
        <Button className="btn btn-primary" htmlType="button" onClick={onClose} type="primary">
          {t.close}
        </Button>
      }
    >
      <div className="chat-wk-runs">
        {loading ? (
          <div className="chat-mem-md-state">{t.runsLoading}</div>
        ) : error ? (
          <div className="chat-mem-md-state">
            <div className="dialog-error" role="alert">
              {error}
            </div>
            <Button className="btn btn-sm" htmlType="button" onClick={() => setNonce((n) => n + 1)} size="small">
              {t.retry}
            </Button>
          </div>
        ) : runs.length === 0 ? (
          <div className="chat-mem-md-state">{t.runsEmpty}</div>
        ) : (
          <ul className="plain-list chat-wk-run-list">
            {runs.map((run) => (
              <li key={run.id} className="chat-wk-run-row">
                <div className="chat-wk-run-head">
                  <Tag color={RUN_STATUS_COLOR[run.status] ?? 'default'} className={`tag chat-wk-status is-${run.status}`}>
                    {t.statusMap[run.status] ?? run.status}
                  </Tag>
                  {/* 触发来源是单行字段：特别长时省略，悬停 / 聚焦看全文（WHTEST-1176）。 */}
                  <ChatEllipsisText className="chat-wk-run-src" text={run.triggerSource || run.triggerType} />
                  <span className="chat-wk-run-time">
                    {run.startedAt ? new Date(run.startedAt).toLocaleString() : ''}
                  </span>
                </div>
                {run.summary ? (
                  // WHTEST-1176：执行记录正文完整展示、不截断；记录多 / 内容长时由 .chat-wk-runs 在弹窗内滚动。
                  <div className="chat-wk-run-body">{run.summary}</div>
                ) : null}
                {run.errorMessage ? (
                  <div className="chat-wk-run-err">{run.errorMessage}</div>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </div>
    </AppDialog>
  );
}
