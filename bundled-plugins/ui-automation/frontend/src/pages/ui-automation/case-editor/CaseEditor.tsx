import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Alert, App as AntdApp, Button, Form, Input, Select, TreeSelect } from 'antd';
import type { InputRef } from 'antd';
import { errorMessage, openChatSession, projectRead, read, write } from '../../../api';
import type { CaseEditorProps } from '../../../app/contracts';
import { useUiApp } from '../../../app/context';
import { AppDialog, AppForm, AppFormItem } from '../../../components';
import { PRIORITIES } from '../../../constants';
import { useHost } from '../../../hooks/useHost';
import { usePluginModalMask } from '../../../hooks/usePluginModalMask';
import type { ModuleItem, UiCase } from '../../../types';
import './caseEditor.css';
import { buildPrompt, sanitizeValue } from '../cases/aiHandoff';
import { buildDirectoryTree, directoryNodeMatches, type DirectorySelectNode } from '../cases/shared';
import {
  GOAL_SUGGEST_PAGE_RUN_KIND,
  LOCATOR_SUGGEST_PAGE_RUN_KIND,
  buildHandoff,
  goalSuggestRunKey,
  isHandoffBusy,
  locatorSuggestRunKey,
  pollHandoffResult,
  type GoalDraftContent,
} from '../chatHandoff';
import { GoalSection, type GoalStatus } from './GoalSection';
import { editorCopy } from './i18n';
import { SmartLocatorModal } from './SmartLocatorModal';
import { StepEditor } from './StepEditor';
import {
  MAX_GOAL_CHARS,
  bodyFingerprint,
  cleanGoalText,
  createInitialSteps,
  formFromCase,
  formPayload,
  normalizeStep,
  snapshotOf,
  type CaseFormState,
  type StepDraft,
} from './shared';

type CaseFormValues = CaseFormState;

/**
 * UI 用例新建 / 编辑弹框：AppDialog 承载标题与页脚，正文只保留一层编辑内容。
 * 行为事实源是旧 ui/caseEditor.js：
 * - 打开时焦点落名称；返回 / 取消 / Esc 三条同一出口；无改动直接关，有改动先确认；
 * - 保存走 cases/create | cases/update，失败提示并留在编辑页；成功 onSaved() 后 onClose()；
 * - whart-ui 执行目标：AI 生成在途带代次防串写（WHTEST-1534），正文变化使已存目标
 *   过期实时提示，保存按旧口径携带 whartUiGoalStale（WHTEST-1536）。
 */
export function CaseEditor({ caseId, onClose, onSaved }: CaseEditorProps) {
  const host = useHost();
  const app = useUiApp();
  const copy = host.t;
  const local = useMemo(() => editorCopy(host.lang), [host.lang]);
  usePluginModalMask(true); // 编辑弹窗 / 未保存确认 / 智能定位弹窗的蒙版与最大化延伸到宿主。
  const { message } = AntdApp.useApp();

  const [caseData, setCaseData] = useState<UiCase | null>(null);
  const [ready, setReady] = useState(false);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [caseForm] = Form.useForm<CaseFormValues>();
  // Form 保存权威值；这里同步一份用于渲染派生状态。onValuesChange 保证输入事件与脏判断同拍。
  const [form, setFormState] = useState<CaseFormState>(() => formFromCase(null));
  // 事件回调可能先于 Form.useWatch 下一拍，读实例值保证草稿 / 脏判断拿到刚输入的内容。
  const readForm = useCallback(
    (): CaseFormState => ({ ...formFromCase(null), ...(caseForm.getFieldsValue(true) || {}) }),
    [caseForm],
  );
  const [steps, setSteps] = useState<StepDraft[]>(createInitialSteps);
  const [goal, setGoal] = useState('');
  const [loadedGoal, setLoadedGoal] = useState('');
  const [initialStale, setInitialStale] = useState(false);
  const [goalBusy, setGoalBusy] = useState(false);
  const [goalStatus, setGoalStatus] = useState<GoalStatus | null>(null);
  const [saving, setSaving] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [locatorFor, setLocatorFor] = useState<number | null>(null);
  // 嵌套确认 / 智能定位是外层 AppDialog 的子 Portal；AntD 的全局 Esc 栈按子先父后入栈，
  // 外层反而会被判定为 top。外层已禁 Esc，这里在捕获段统一让「最上层嵌套弹窗」先收起。
  const nestedDialogOpen = confirmOpen || locatorFor !== null;
  const [appliedLocator, setAppliedLocator] = useState<{ idx: number; nonce: number } | null>(null);
  // 所属目录下拉的数据（modules/list）：与用例页左侧目录树同一批目录。这里只选不建——
  // 目录的新增 / 删除都在左侧树上；加载完成前下拉为空。
  const [modules, setModules] = useState<ModuleItem[]>([]);
  const [modulesLoaded, setModulesLoaded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    void read<{ items?: ModuleItem[] }>('modules/list')
      .then((res) => {
        if (cancelled) return;
        const items = Array.isArray(res?.items) ? res.items : [];
        setModules(items.filter((m) => m && typeof m.name === 'string'));
      })
      .catch(() => undefined)
      .finally(() => {
        if (!cancelled) setModulesLoaded(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  /** 编辑会话代次：挂载 / 切换用例 / 卸载都自增；代次对不上的 AI 响应整轮丢弃（WHTEST-1534）。 */
  const sessionRef = useRef(0);
  const openerRef = useRef<HTMLElement | null>(null);
  const sectionRef = useRef<HTMLDivElement | null>(null);
  const nameRef = useRef<InputRef | null>(null);
  const snapshotBaselineRef = useRef('');
  const bodyBaselineRef = useRef('');
  const appliedNonceRef = useRef(0);

  const applySession = useCallback((item: UiCase | null) => {
    const nextSteps = item && Array.isArray(item.steps)
      ? item.steps.map(normalizeStep)
      : createInitialSteps();
    const nextForm = formFromCase(item);
    const nextGoal = item ? String(item.whartUiGoal || '') : '';
    setCaseData(item);
    caseForm.setFieldsValue(nextForm);
    setFormState(nextForm);
    setSteps(nextSteps);
    setGoal(nextGoal);
    setLoadedGoal(nextGoal);
    setInitialStale(Boolean(item && item.whartUiGoalStale && nextGoal));
    setGoalBusy(false);
    setGoalStatus(null);
    setConfirmOpen(false);
    bodyBaselineRef.current = bodyFingerprint(nextForm.description, nextForm.preconditions, nextSteps);
    snapshotBaselineRef.current = snapshotOf(formPayload({ form: nextForm, steps: nextSteps, goal: nextGoal }));
  }, []);

  /* ---------- 打开 / 切换用例：caseId 变化即新会话 ---------- */

  useEffect(() => {
    const gen = ++sessionRef.current;
    setReady(false);
    setLoadError(null);
    if (!caseId) {
      applySession(null);
      setReady(true);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const res = await projectRead<{ item?: UiCase | null }>('cases/get', { id: caseId });
        if (cancelled || gen !== sessionRef.current) return;
        const item = res?.item || null;
        if (!item) {
          applySession(null);
          setLoadError(new Error(local.caseNotFound));
          setReady(true);
          return;
        }
        applySession(item);
        setReady(true);
      } catch (err) {
        if (cancelled || gen !== sessionRef.current) return;
        applySession(null);
        setLoadError(err);
        setReady(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [caseId, applySession, local.caseNotFound]);

  // 已加载值是在 Form.Item 挂载前 set 的；就绪后按注册字段补一次，保证 watch / 脏判断可见。
  useEffect(() => {
    if (!ready || loadError) return;
    const nextForm = formFromCase(caseData);
    caseForm.setFieldsValue(nextForm);
    setFormState(nextForm);
  }, [ready, loadError, caseData, caseForm]);

  // 离开编辑会话：在途的生成响应整轮作废（WHTEST-1534）。
  useEffect(() => () => {
    sessionRef.current += 1;
  }, []);

  /* ---------- 焦点回归 ---------- */

  // 打开编辑页的时刻，把焦点外的元素记为「打开者」；关闭后把焦点接回去。
  useEffect(() => {
    openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const onFocusIn = () => {
      const el = document.activeElement;
      if (el instanceof HTMLElement && !sectionRef.current?.contains(el)) openerRef.current = el;
    };
    document.addEventListener('focusin', onFocusIn);
    return () => document.removeEventListener('focusin', onFocusIn);
  }, []);

  // 打开时焦点落在名称字段（旧 $('cfName').focus() 口径）。
  useEffect(() => {
    if (ready && !loadError) nameRef.current?.focus();
  }, [ready, loadError, caseId]);

  const exitEditor = useCallback(() => {
    const opener = openerRef.current;
    onClose();
    window.setTimeout(() => {
      if (opener && opener.isConnected && typeof opener.focus === 'function') opener.focus();
    }, 0);
  }, [onClose]);

  /* ---------- 未保存判断与离开（三出口同一门） ---------- */

  const dirty = useMemo(() => {
    if (!ready) return false;
    return snapshotOf(formPayload({ form: readForm(), steps, goal })) !== snapshotBaselineRef.current;
  }, [ready, form, steps, goal, readForm]);

  const requestClose = useCallback(() => {
    if (saving) return;
    if (!dirty) {
      exitEditor();
      return;
    }
    setConfirmOpen(true);
  }, [saving, dirty, exitEditor]);

  const discardAndClose = useCallback(() => {
    setConfirmOpen(false);
    exitEditor();
  }, [exitEditor]);

  useEffect(() => {
    if (!nestedDialogOpen) return undefined;
    const onWindowKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (confirmOpen) setConfirmOpen(false);
      else setLocatorFor(null);
    };
    window.addEventListener('keydown', onWindowKeyDown, true);
    return () => window.removeEventListener('keydown', onWindowKeyDown, true);
  }, [nestedDialogOpen, confirmOpen]);

  // Esc = 返回。antd 下拉 / 弹层开着时，Esc 只是收起它，不当成离开（旧 select 口径的等价守卫）。
  const onKeyDown = (event: React.KeyboardEvent) => {
    const native = event.nativeEvent as KeyboardEvent;
    if (nestedDialogOpen) return;
    if (event.key !== 'Escape' || event.defaultPrevented || native.isComposing) return;
    const target = event.target as HTMLElement | null;
    if (target && typeof target.closest === 'function' && target.closest('.ant-select, .ant-select-dropdown')) return;
    event.preventDefault();
    requestClose();
  };

  /* ---------- whart-ui 执行目标（t-970） ---------- */

  const bodyChanged = useMemo(() => {
    if (!ready) return false;
    const currentForm = readForm();
    return bodyFingerprint(currentForm.description, currentForm.preconditions, steps) !== bodyBaselineRef.current;
  }, [ready, form.description, form.preconditions, steps, readForm]);

  const goalTouched = goal !== loadedGoal;
  // 正文改了 / 打开时已带过期标记，而目标还是打开时那一份 → 黄条；改目标本身视为刷新。
  const staleVisible = Boolean(ready && goal && !goalTouched && (initialStale || bodyChanged));
  const staleText = bodyChanged ? local.goalStaleChanged : copy.goalStaleNotice;

  /** 编辑器当前内容 → 占位草稿（t-1209 转交载荷：工具认领后按它组装提示词，不落库）。 */
  const goalDraft = useCallback((): GoalDraftContent => {
    const currentForm = readForm();
    return {
    name: currentForm.name,
    description: currentForm.description,
    preconditions: currentForm.preconditions,
    steps: steps.map((s) => ({
      name: s.name || '',
      action: s.action || '',
      value: s.value || '',
      expected: s.expected || '',
      disabled: Boolean(s.disabled),
    })),
    };
  }, [readForm, steps]);

  const openGoalSession = useCallback((handoffId: string) => {
    openChatSession(handoffId).catch((err: unknown) => {
      message.error(errorMessage(err, host.lang));
    });
  }, [host.lang, message]);

  /**
   * 「AI 生成目标」转交对话执行（t-1209）：构建提示词 → 统一转交（原子占位 + openChat）→
   * 轮询占位结果 → 本地写回目标文本区（不动服务端，避免覆盖用户未保存的编辑）。
   * 生成在途切用例 / 离开编辑页的代次防串写口径（WHTEST-1534）不变。
   */
  const generateGoal = useCallback(async () => {
    if (goalBusy) return;
    const gen = sessionRef.current;
    setGoalBusy(true);
    setGoalStatus({ kind: 'running', text: copy.goalHandedOff });
    try {
      const draft = goalDraft();
      const currentForm = readForm();
      const runKey = goalSuggestRunKey(caseId || '', draft);
      // 数据段：工具入参收进围栏（草稿本体随占位 progress 携带，不进指令正文）。
      const pairs: Array<[string, string]> = [
        ['tool', 'wharttest__ui_goal_suggest'],
        ['runKey', runKey],
        ['language', host.lang],
      ];
      if (caseId) pairs.push(['caseId', caseId]);
      if (caseData?.code) pairs.push(['caseCode', String(caseData.code)]);
      if (currentForm.name.trim()) pairs.push(['caseName', sanitizeValue(currentForm.name, 200)]);
      if (!caseId) pairs.push(['draft', 'true']);
      const prompt = buildPrompt('ui_goal_suggest', pairs, [], copy.goalHandoffPrompt);
      const handed = await buildHandoff({
        kind: GOAL_SUGGEST_PAGE_RUN_KIND,
        runKey,
        prompt,
        title: copy.goalAiBtn,
        tools: ['wharttest__ui_goal_suggest'],
        progress: {
          ...(caseId ? { caseId, caseCode: String(caseData?.code || '') } : {}),
          draft,
        },
      });
      // 转交落定时用户可能已切换用例 / 离开编辑页：代次对不上整轮丢弃，不写任何状态。
      if (gen !== sessionRef.current) {
        message.info(local.goalDiscardedToast);
        return;
      }
      setGoalStatus({ kind: 'running', text: copy.goalHandedOff, handoffId: handed.handoffId || undefined });
      const outcome = await pollHandoffResult({
        kind: GOAL_SUGGEST_PAGE_RUN_KIND,
        runKey,
        cancelled: () => gen !== sessionRef.current,
        pick: (progress) => {
          const result = progress.result;
          if (!result || typeof result !== 'object') return null;
          const goal = (result as { goal?: unknown }).goal;
          return typeof goal === 'string' ? cleanGoalText(goal) : null;
        },
      });
      if (gen !== sessionRef.current) {
        message.info(local.goalDiscardedToast);
        return;
      }
      if (outcome.state === 'done') {
        const next = outcome.result;
        if (!next) throw new Error(copy.goalAiEmpty);
        if (next.length > MAX_GOAL_CHARS) throw new Error(copy.goalTooLong(String(MAX_GOAL_CHARS)));
        setGoal(next);
        setGoalStatus({ kind: 'done', text: copy.goalAiDone });
      } else if (outcome.state === 'error') {
        setGoalStatus({ kind: 'error', text: outcome.message || copy.goalHandoffFailed });
      } else if (outcome.state === 'gone') {
        setGoalStatus({ kind: 'error', text: copy.goalHandoffGone });
      } else if (outcome.state === 'timeout') {
        setGoalStatus({ kind: 'error', text: copy.goalHandoffTimeout });
      }
    } catch (err) {
      if (gen !== sessionRef.current) return; // 过期轮次的失败同样不得写进当前编辑器
      setGoalStatus({ kind: 'error', text: isHandoffBusy(err) ? copy.goalHandoffBusy : errorMessage(err, host.lang) });
    } finally {
      if (gen === sessionRef.current) setGoalBusy(false);
    }
  }, [goalBusy, copy, local, readForm, steps, caseId, caseData, host.lang, message, goalDraft]);

  /* ---------- 保存 ---------- */

  const save = useCallback(async (values: CaseFormValues) => {
    if (saving || !ready || loadError) return;
    setSaving(true);
    try {
      const payload = formPayload({ form: values, steps, goal });
      // WHTEST-1536：正文改了、目标还是打开时那一份——保存即把已存目标置为过期。
      // 目标本身被改过（重新生成 / 手改）时不带：目标内容变化服务端会自动清过期。
      if (caseId && goal && !goalTouched && bodyChanged) payload.whartUiGoalStale = true;
      if (caseId) {
        await write('cases/update', { id: caseId, ...payload });
      } else {
        await write('cases/create', payload);
      }
      message.success(copy.saved);
      onSaved();
      onClose();
    } catch (err) {
      // 服务端校验失败提示并留在编辑页（改动不丢）。
      message.error(errorMessage(err, host.lang));
    } finally {
      setSaving(false);
    }
  }, [saving, ready, loadError, steps, goal, caseId, goalTouched, bodyChanged, message, copy.saved, onSaved, onClose, host.lang]);

  const priorityOptions = useMemo(() => PRIORITIES.map((p) => ({ value: p, label: p })), []);
  // 所属目录下拉：与用例页左侧目录树同一批目录、同一层级（选中后输入框显示完整路径）。
  // 这里只选不建——目录的新增 / 删除都在左侧树上。目录清单没到 / 用例的归属目录已不在
  // 清单里时，先用用例自带的目录名凑一个节点，输入框不会闪一下目录 id。
  const moduleTree = useMemo<DirectorySelectNode[]>(() => {
    const tree = buildDirectoryTree(modules);
    const currentId = String(caseData?.moduleId || '');
    if (currentId && !modules.some((m) => String(m.id) === currentId)) {
      const currentName = String(caseData?.module || currentId);
      tree.push({ value: currentId, title: currentName, path: currentName });
    }
    return tree;
  }, [modules, caseData]);

  const title = caseId ? copy.caseEditTitle : copy.caseCreateTitle;
  const code = caseData?.code ? ` · ${caseData.code}` : '';

  const dialogTitle = (
    <span data-testid="case-editor-title">
      {title}
      {code ? <span className="ua-ced-code" data-testid="case-editor-code">{code}</span> : null}
    </span>
  );

  return (
    <AppDialog
      open
      onClose={requestClose}
      title={dialogTitle}
      size="lg"
      keyboard={false}
      busy={saving}
      className="ua-ced-dialog"
      footer={(
        <>
          <Button onClick={requestClose} data-testid="case-editor-cancel">{copy.cancel}</Button>
          <Button
            type="primary"
            loading={saving}
            disabled={saving || !ready || Boolean(loadError) || !host.canWrite}
            onClick={() => caseForm.submit()}
            data-testid="case-editor-save"
          >
            {copy.save}
          </Button>
        </>
      )}
    >
      <AppForm
        form={caseForm}
        layout="vertical"
        initialValues={formFromCase(null)}
        onFinish={(values) => void save(values)}
        onValuesChange={(_, values: Partial<CaseFormState>) => setFormState({ ...formFromCase(null), ...values })}
      >
      <div
        ref={sectionRef}
        className="ua-view-body"
        aria-label={title}
        data-testid="case-editor"
        data-editor-for={caseId ?? ''}
        onKeyDown={onKeyDown}
      >
        {!ready ? (
          <div className="ua-view-state" role="status">{copy.loading}</div>
        ) : loadError ? (
          <Alert type="error" showIcon title={errorMessage(loadError, host.lang)} />
        ) : (
          <div className="ua-ced-inner">
            <div className="ua-ced-grid">
              <AppFormItem
                name="name"
                label={copy.fieldName}
                className="ua-ced-field"
                required
                rules={[{ required: true, whitespace: true, message: copy.caseNameRequired }]}
              >
                <Input id="ua-ced-name" ref={nameRef} data-testid="case-name" />
              </AppFormItem>
              <AppFormItem
                name="moduleId"
                label={copy.fieldDirectory}
                className="ua-ced-field"
                // 表单里未分组存空串；下拉把空串当「有值但无标签」，要转成未选才显示占位。
                getValueProps={(value: unknown) => ({ value: value ? String(value) : undefined })}
              >
                {/* 目录下拉（树形）：数据与左侧目录树同源；清空 = 未分组。 */}
                <TreeSelect
                  id="ua-ced-module"
                  treeData={moduleTree}
                  treeNodeLabelProp="path"
                  allowClear
                  loading={!modulesLoaded}
                  placeholder={copy.moduleUngrouped}
                  showSearch
                  filterTreeNode={(query, node) => directoryNodeMatches(node as unknown as DirectorySelectNode, query)}
                  popupMatchSelectWidth={false}
                  style={{ width: '100%' }}
                  data-testid="case-module"
                  aria-label={copy.fieldDirectory}
                />
              </AppFormItem>
              <AppFormItem name="priority" label={copy.fieldPriority} className="ua-ced-field">
                <Select
                  virtual={false}
                  id="ua-ced-priority"
                  options={priorityOptions}
                  data-testid="case-priority"
                  aria-label={copy.fieldPriority}
                />
              </AppFormItem>
              <AppFormItem name="tags" label={copy.fieldTags} className="ua-ced-field">
                <Input id="ua-ced-tags" placeholder="smoke, login" data-testid="case-tags" />
              </AppFormItem>
              <AppFormItem name="preconditions" label={copy.fieldPreconditions} className="ua-ced-field ua-ced-field--span">
                <Input.TextArea id="ua-ced-pre" rows={2} data-testid="case-preconditions" />
              </AppFormItem>
              <AppFormItem name="description" label={copy.fieldDescription} className="ua-ced-field ua-ced-field--span">
                <Input.TextArea id="ua-ced-desc" rows={2} data-testid="case-description" />
              </AppFormItem>
            </div>
            <StepEditor
              steps={steps}
              onChange={setSteps}
              copy={copy}
              local={local}
              lang={host.lang}
              onOpenSmartLocator={setLocatorFor}
              appliedLocator={appliedLocator}
            />
            <GoalSection
              goal={goal}
              onGoalChange={setGoal}
              staleVisible={staleVisible}
              staleText={staleText}
              busy={goalBusy}
              status={goalStatus}
              onGenerate={() => void generateGoal()}
              onOpenSession={openGoalSession}
              copy={copy}
            />
          </div>
        )}
      </div>
      </AppForm>
      {confirmOpen ? (
        <AppDialog
          open={confirmOpen}
          title={copy.unsavedTitle}
          size="sm"
          onClose={() => setConfirmOpen(false)}
          footer={(
            <>
              <Button type="primary" autoFocus onClick={() => setConfirmOpen(false)} data-testid="unsaved-keep">
                {copy.keepEditing}
              </Button>
              <Button danger onClick={discardAndClose} data-testid="unsaved-discard">
                {copy.discardChanges}
              </Button>
            </>
          )}
        >
          <p>{copy.unsavedMessage}</p>
        </AppDialog>
      ) : null}
      <SmartLocatorModal
        open={locatorFor !== null}
        stepName={locatorFor !== null ? (steps[locatorFor]?.name || '') : ''}
        onClose={() => setLocatorFor(null)}
        onApply={(locator) => {
          const idx = locatorFor;
          setLocatorFor(null);
          if (idx === null) return;
          // 回填推荐定位器；焦点回到该步骤的 AI 推荐按钮（旧口径）。
          setSteps((prev) => prev.map((s, i) => (i === idx ? { ...s, locator } : s)));
          appliedNonceRef.current += 1;
          setAppliedLocator({ idx, nonce: appliedNonceRef.current });
        }}
        copy={copy}
        lang={host.lang}
      />
    </AppDialog>
  );
}