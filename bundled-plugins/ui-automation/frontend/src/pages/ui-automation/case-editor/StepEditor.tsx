import { useEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Button, Checkbox, Input, Select } from 'antd';
import { ArrowDown, ArrowUp, FileText, Plus, Sparkles, Trash2, Upload } from 'lucide-react';
import { AppIcon, AppUpload } from '../../../components';
import { errorMessage, uploadPluginFile } from '../../../api';
import {
  ASSERT_TYPES,
  EXTRACT_SOURCES,
  LOCATOR_STRATEGIES,
  STEP_ACTIONS,
  ASSERT_NO_EXPECTED,
} from '../../../constants';
import type { Copy } from '../../../i18n';
import type { Language, Locator } from '../../../types';
import type { EditorCopy } from './i18n';
import { defaultStep, stepLayout, type StepDraft } from './shared';

interface StepEditorProps {
  steps: StepDraft[];
  onChange: (next: StepDraft[]) => void;
  copy: Copy;
  local: EditorCopy;
  lang: Language;
  /** 打开 AI 推荐定位器弹窗（弹窗由 CaseEditor 持有）。 */
  onOpenSmartLocator: (stepIndex: number) => void;
  /** 弹窗回填一条定位器后，把焦点接回该步骤的「AI 推荐定位器」按钮（nonce 变化触发）。 */
  appliedLocator: { idx: number; nonce: number } | null;
}

interface OptionItem { value: string; label: string; }

const toOptions = (values: readonly string[], labels: Record<string, string>): OptionItem[] =>
  values.map((v) => ({ value: v, label: labels[v] || v }));

/**
 * 步骤编辑器：对齐旧 renderStepRows / onStepInput / onStepChange / addStep /
 * openSmartLocatorModal 的读写与焦点语义，用受控组件实现（输入焦点随组件自然保留，
 * 结构性变化后按旧 data-sf 选择器口径把焦点接回对应控件）。
 */
export function StepEditor({
  steps,
  onChange,
  copy,
  local,
  lang,
  onOpenSmartLocator,
  appliedLocator,
}: StepEditorProps) {
  const listRef = useRef<HTMLDivElement | null>(null);
  const addRef = useRef<HTMLButtonElement | null>(null);
  const { message } = AntdApp.useApp();
  const [uploadingIdx, setUploadingIdx] = useState<number | null>(null);

  // 弹窗回填定位器后焦点回到该步骤的 AI 推荐按钮（旧 renderStepRows({ idx, sel: '[data-sai-loc]' })）。
  useEffect(() => {
    if (!appliedLocator) return;
    const { idx } = appliedLocator;
    const timer = window.setTimeout(() => {
      const target = listRef.current?.querySelector(
        `[data-sidx="${idx}"] [data-sai-loc]`,
      ) as HTMLElement | null;
      if (target) target.focus();
    }, 0);
    return () => window.clearTimeout(timer);
  }, [appliedLocator]);

  const patch = (idx: number, next: Partial<StepDraft>) => {
    onChange(steps.map((s, i) => (i === idx ? { ...s, ...next } : s)));
  };

  const patchLocator = (idx: number, next: Partial<Locator>) => {
    onChange(steps.map((s, i) => (i === idx
      ? { ...s, locator: { ...(s.locator || { strategy: 'css', value: '' }), ...next } }
      : s)));
  };

  const uploadStepFile = async (idx: number, file: File | null | undefined) => {
    if (!file) return;
    if (file.size > 8 * 1024 * 1024) {
      message.error(copy.stepUploadTooLarge);
      return;
    }
    setUploadingIdx(idx);
    try {
      const info = await uploadPluginFile(file);
      onChange(steps.map((s, i) => (i === idx
        ? { ...s, fileId: info.id, fileName: info.filename || file.name || 'file' }
        : s)));
    } catch (err) {
      message.error(copy.stepUploadFailed + (errorMessage(err, lang) ? `：${errorMessage(err, lang)}` : ''));
    } finally {
      setUploadingIdx((cur) => (cur === idx ? null : cur));
    }
  };

  /** 结构性变化后按选择器把焦点接回步骤区里的控件；禁用的控件不接（旧 focusStepControl 口径）。 */
  const focusInList = (selector: string) => {
    window.setTimeout(() => {
      const target = listRef.current?.querySelector(selector) as HTMLElement | null;
      const disabled = target && ((target as HTMLButtonElement).disabled || target.hasAttribute('disabled'));
      if (target && !disabled) target.focus();
    }, 0);
  };

  const addStep = () => {
    onChange([...steps, defaultStep()]);
    // 新步骤加在列表末尾：步骤多时滚进视野，焦点仍留在「添加步骤」上，连按可连续添加。
    window.setTimeout(() => {
      const last = listRef.current?.lastElementChild as HTMLElement | null;
      if (last && typeof last.scrollIntoView === 'function') last.scrollIntoView({ block: 'nearest' });
    }, 0);
  };

  const removeStep = (idx: number) => {
    const next = steps.filter((_, i) => i !== idx);
    onChange(next);
    if (next.length) {
      // 焦点落到顶上来的那一步的删除按钮；删光了回「添加步骤」。
      focusInList(`[data-sidx="${Math.min(idx, next.length - 1)}"] [data-srm]`);
    } else {
      window.setTimeout(() => addRef.current?.focus(), 0);
    }
  };

  const moveStep = (idx: number, dir: -1 | 1) => {
    const next = idx + dir;
    if (next < 0 || next >= steps.length) return;
    const arr = steps.slice();
    [arr[idx], arr[next]] = [arr[next], arr[idx]];
    onChange(arr);
    // 焦点跟着卡片走；挪到头 / 尾时同方向按钮已禁用，焦点落在反方向那个上（旧口径）。
    const stay = next === 0 ? 'down' : next === steps.length - 1 ? 'up' : dir === -1 ? 'up' : 'down';
    focusInList(`[data-sidx="${next}"] [data-smove="${stay}"]`);
  };

  const changeAction = (idx: number, action: string) => {
    const s = steps[idx];
    const next: Partial<StepDraft> = { action };
    // 切到 assert / extract 自动补默认类型；切走时清掉不属于当前动作的残留类型——否则
    // 「click→assert→click」在界面上已改回原样，草稿仍带着隐藏的 assertType/extractSource，
    // 目标过期黄条不收起、保存还把已存目标标成过期（J1dwnddMNRDyjPXv）。
    if (action === 'assert') {
      if (!s.assertType) next.assertType = 'visible';
    } else if (s.assertType) {
      next.assertType = '';
    }
    if (action === 'extract') {
      if (!s.extractSource) next.extractSource = 'text';
    } else if (s.extractSource) {
      next.extractSource = '';
    }
    patch(idx, next);
  };

  const actionOptions = useMemo(() => toOptions(STEP_ACTIONS, copy.actions), [copy.actions]);
  const strategyOptions = useMemo(() => toOptions(LOCATOR_STRATEGIES, copy.strategies), [copy.strategies]);
  const assertOptions = useMemo(() => toOptions(ASSERT_TYPES, copy.assertTypes), [copy.assertTypes]);
  const extractOptions = useMemo(() => toOptions(EXTRACT_SOURCES, copy.extractSources), [copy.extractSources]);

  return (
    <section className="ua-ced-section" data-testid="steps-section">
      <div className="ua-ced-section-head">
        <strong className="ua-ced-section-title">{copy.stepsHeading}</strong>
        <Button
          ref={addRef}
          onClick={addStep}
          data-testid="add-step"
        >
          <AppIcon icon={Plus} size={14} />
          <span>{copy.addStep}</span>
        </Button>
      </div>
      <div className="ua-ced-steps-list" ref={listRef} data-testid="steps-list">
        {steps.map((step, i) => {
          const act = step.action || 'click';
          const atype = step.assertType || 'visible';
          const esrc = step.extractSource || 'text';
          const layout = stepLayout(step);
          const valueInput = (extra: string) => (
            <Input
              className={extra}
              data-sf="value"
              data-testid={`step-${i}-value`}
              value={step.value || ''}
              placeholder={copy.stepValuePh}
              onChange={(event) => patch(i, { value: event.target.value })}
              aria-label={copy.stepValuePh}
            />
          );
          return (
            <div className="ua-ced-step-card" data-sidx={i} key={i} data-testid={`step-card-${i}`}>
              <div className="ua-ced-step-top">
                <span className="ua-ced-step-no" aria-hidden="true">{i + 1}</span>
                <Select
                  virtual={false}
                  className="ua-ced-sel--action"
                  value={act}
                  options={actionOptions}
                  onChange={(v) => changeAction(i, String(v))}
                  data-sf="action"
                  data-testid={`step-${i}-action`}
                  aria-label={`${i + 1} action`}
                />
                <Input
                  className="ua-ced-flex1"
                  data-sf="name"
                  data-testid={`step-${i}-name`}
                  value={step.name || ''}
                  placeholder={copy.stepNamePh}
                  onChange={(event) => patch(i, { name: event.target.value })}
                  aria-label={copy.stepNamePh}
                />
                {layout.valueInTop ? valueInput('ua-ced-flex1') : null}
                <Checkbox
                  className="ua-ced-check"
                  data-sf="screenshot"
                  data-testid={`step-${i}-screenshot`}
                  checked={Boolean(step.screenshot)}
                  onChange={(e) => patch(i, { screenshot: e.target.checked })}
                >
                  {copy.stepScreenshot}
                </Checkbox>
                <Checkbox
                  className="ua-ced-check"
                  data-sf="continueOnFail"
                  data-testid={`step-${i}-continue`}
                  checked={Boolean(step.continueOnFail)}
                  onChange={(e) => patch(i, { continueOnFail: e.target.checked })}
                >
                  {copy.stepContinueOnFail}
                </Checkbox>
                <Checkbox
                  className="ua-ced-check"
                  data-sf="disabled"
                  data-testid={`step-${i}-disabled`}
                  checked={Boolean(step.disabled)}
                  onChange={(e) => patch(i, { disabled: e.target.checked })}
                >
                  {copy.stepDisabled}
                </Checkbox>
                <Button
                  variant="text"
                  color="default"
                  data-smove="up"
                  data-testid={`step-${i}-up`}
                  disabled={i === 0}
                  title={copy.stepMoveUp}
                  aria-label={copy.stepMoveUp}
                  onClick={() => moveStep(i, -1)}
                >
                  <AppIcon icon={ArrowUp} size={14} />
                </Button>
                <Button
                  variant="text"
                  color="default"
                  data-smove="down"
                  data-testid={`step-${i}-down`}
                  disabled={i === steps.length - 1}
                  title={copy.stepMoveDown}
                  aria-label={copy.stepMoveDown}
                  onClick={() => moveStep(i, 1)}
                >
                  <AppIcon icon={ArrowDown} size={14} />
                </Button>
                <Button
                  variant="text"
                  color="default"
                  data-srm={i}
                  data-testid={`step-${i}-remove`}
                  title={copy.stepRemove}
                  aria-label={copy.stepRemove}
                  onClick={() => removeStep(i)}
                >
                  <AppIcon icon={Trash2} size={14} />
                </Button>
              </div>
              {layout.needLoc ? (
                <div className="ua-ced-step-row" data-row="locator">
                  <Select
                    virtual={false}
                    className="ua-ced-sel--strategy"
                    value={step.locator?.strategy || 'css'}
                    options={strategyOptions}
                    onChange={(v) => patchLocator(i, { strategy: String(v) })}
                    data-sf="locStrategy"
                    data-testid={`step-${i}-strategy`}
                    aria-label="locator strategy"
                  />
                  <Input
                    className="ua-ced-flex2 ua-ced-mono"
                    data-sf="locValue"
                    data-testid={`step-${i}-locvalue`}
                    value={step.locator?.value || ''}
                    placeholder={copy.stepLocatorPh}
                    onChange={(event) => patchLocator(i, { value: event.target.value })}
                    aria-label={copy.stepLocatorPh}
                  />
                  <Button
                    data-sai-loc={i}
                    data-testid={`step-${i}-ailoc`}
                    title={copy.aiSmartLocator}
                    onClick={() => onOpenSmartLocator(i)}
                  >
                    <AppIcon icon={Sparkles} size={14} />
                    <span>{copy.aiSmartLocator}</span>
                  </Button>
                  {layout.valueInLocRow ? valueInput('ua-ced-flex1') : null}
                </div>
              ) : null}
              {layout.rowValue || act === 'assert' || act === 'extract' || act === 'upload' ? (
                <div className="ua-ced-step-row" data-row="extra">
                  {layout.rowValue ? valueInput('ua-ced-flex2') : null}
                  {act === 'upload' ? (
                    <>
                      <span
                        className="ua-ced-upload-name ua-ced-flex1"
                        title={step.fileName || copy.stepUploadNone}
                        data-testid={`step-${i}-uploadname`}
                      >
                        <AppIcon icon={FileText} size={14} />
                        <span className="ua-ced-upload-text">{step.fileName || copy.stepUploadNone}</span>
                      </span>
                      <AppUpload
                        showUploadList={false}
                        multiple={false}
                        disabled={uploadingIdx === i}
                        beforeUpload={(chosen) => {
                          void uploadStepFile(i, chosen as unknown as File);
                          return false;
                        }}
                      >
                        <Button
                          variant="text"
                          color="default"
                          data-testid={`step-${i}-upload`}
                          disabled={uploadingIdx === i}
                        >
                          <AppIcon icon={Upload} size={14} />
                          <span>
                            {uploadingIdx === i
                              ? copy.stepUploading
                              : step.fileId
                                ? copy.stepUploadReplace
                                : copy.stepUploadChoose}
                          </span>
                        </Button>
                      </AppUpload>
                    </>
                  ) : null}
                  {act === 'assert' ? (
                    <>
                      <Select
                        virtual={false}
                        className="ua-ced-sel--assert"
                        value={atype}
                        options={assertOptions}
                        onChange={(v) => patch(i, { assertType: String(v) })}
                        data-sf="assertType"
                        data-testid={`step-${i}-asserttype`}
                        aria-label="assert type"
                      />
                      {atype === 'attrEquals' ? (
                        <Input
                          className="ua-ced-flex1"
                          data-sf="attrName"
                          data-testid={`step-${i}-attrname`}
                          value={step.attrName || ''}
                          placeholder={copy.stepAttrPh}
                          onChange={(event) => patch(i, { attrName: event.target.value })}
                          aria-label={copy.stepAttrPh}
                        />
                      ) : null}
                      {!ASSERT_NO_EXPECTED.has(atype) ? (
                        <Input
                          className="ua-ced-flex2"
                          data-sf="expected"
                          data-testid={`step-${i}-expected`}
                          value={step.expected || ''}
                          placeholder={copy.stepExpectedPh}
                          onChange={(event) => patch(i, { expected: event.target.value })}
                          aria-label={copy.stepExpectedPh}
                        />
                      ) : null}
                    </>
                  ) : null}
                  {act === 'extract' ? (
                    <>
                      <Select
                        virtual={false}
                        className="ua-ced-sel--extract"
                        value={esrc}
                        options={extractOptions}
                        onChange={(v) => patch(i, { extractSource: String(v) })}
                        data-sf="extractSource"
                        data-testid={`step-${i}-extractsource`}
                        aria-label="extract source"
                      />
                      {esrc === 'attr' ? (
                        <Input
                          className="ua-ced-flex1"
                          data-sf="attrName"
                          data-testid={`step-${i}-attrname`}
                          value={step.attrName || ''}
                          placeholder={copy.stepAttrPh}
                          onChange={(event) => patch(i, { attrName: event.target.value })}
                          aria-label={copy.stepAttrPh}
                        />
                      ) : null}
                      <Input
                        className="ua-ced-flex1 ua-ced-mono"
                        data-sf="extractVar"
                        data-testid={`step-${i}-extractvar`}
                        value={step.extractVar || ''}
                        placeholder={copy.stepVarPh}
                        onChange={(event) => patch(i, { extractVar: event.target.value })}
                        aria-label={copy.stepVarPh}
                      />
                    </>
                  ) : null}
                </div>
              ) : null}
            </div>
          );
        })}
      </div>
    </section>
  );
}
