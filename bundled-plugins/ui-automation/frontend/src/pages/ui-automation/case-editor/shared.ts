/**
 * Case editor domain helpers ported from the legacy ui/caseEditor.js: form payload, dirty
 * snapshot, goal-stale fingerprint, client-side goal prompt / cleaning and the step-row layout
 * derivation. Pure functions so the editing semantics stay unit-testable in isolation.
 */
import {
  ACTIONS_NEED_LOCATOR,
  ACTIONS_NEED_VALUE,
  ASSERT_NO_LOCATOR,
} from '../../../constants';
import type { Locator, UiCase, UiStep } from '../../../types';

/** 与插件 worker / store 的 whartUiGoal 上限同口径。 */
export const MAX_GOAL_CHARS = 2000;

/**
 * 编辑中的步骤草稿：已保存用例带完整 UiStep 字段，新加步骤只带旧 addStep 的默认字段，
 * 载荷原样上送（服务端 normalize_steps 兜底）。
 */
export type StepDraft = Omit<Partial<UiStep>, 'locator'> & { locator: Locator };

/** 已存步骤归一：locator 缺失 / 缺值时补 css + 空串（旧 open() 口径）。 */
export function normalizeStep(step: Partial<UiStep>): StepDraft {
  return { ...step, locator: { strategy: step.locator?.strategy || 'css', value: step.locator?.value || '' } };
}

/** 新加步骤的默认值（旧 addStep 口径）。 */
export function defaultStep(): StepDraft {
  return { action: 'click', name: '', locator: { strategy: 'role', value: '' }, value: '', screenshot: false };
}

/** 新建用例的默认步骤（旧 open() 口径：一步 goto）。 */
export function createInitialSteps(): StepDraft[] {
  return [{ action: 'goto', name: 'Open page', locator: { strategy: 'css', value: '' }, value: '/', screenshot: false }];
}

export interface CaseFormState {
  name: string;
  /** 所属目录 id（目录树下拉的选择，与左侧目录树同一批目录）；空串 / 未选 = 未分组。 */
  moduleId: string;
  priority: string;
  tags: string;
  preconditions: string;
  description: string;
}

/** 打开时的表单初值：编辑取用例详情，新建全空（优先级默认 P1）。 */
export function formFromCase(item: UiCase | null): CaseFormState {
  return {
    name: item?.name || '',
    moduleId: item?.moduleId || '',
    priority: item?.priority || 'P1',
    tags: (item?.tags || []).join(', '),
    preconditions: item?.preconditions || '',
    description: item?.description || '',
  };
}

/**
 * 保存载荷与校验口径沿用旧 formPayload：名称 trim、标签原样（逗号分隔字符串）、步骤数组、目标。
 * 目录按 id 归属（服务端按目录 id 校验存在性）；下拉清空后字段是 undefined，归一成空串 = 未分组。
 */
export function formPayload(state: { form: CaseFormState; steps: StepDraft[]; goal: string }): Record<string, unknown> {
  return {
    name: state.form.name.trim(),
    moduleId: String(state.form.moduleId ?? '').trim(),
    priority: state.form.priority,
    tags: state.form.tags,
    preconditions: state.form.preconditions,
    description: state.form.description,
    steps: state.steps,
    whartUiGoal: state.goal,
  };
}

/** 快照里键排序、略过空串 / false / null：勾上又取消、改回原值都不算改动（旧 snapshot 口径）。 */
export function compactSnapshot(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(compactSnapshot);
  if (value && typeof value === 'object') {
    const source = value as Record<string, unknown>;
    const out: Record<string, unknown> = {};
    for (const key of Object.keys(source).sort()) {
      const item = compactSnapshot(source[key]);
      if (item === '' || item === false || item === null || item === undefined) continue;
      out[key] = item;
    }
    return out;
  }
  return value;
}

export function snapshotOf(payload: Record<string, unknown>): string {
  return JSON.stringify(compactSnapshot(payload));
}

/**
 * 正文（描述 / 前置条件 / 步骤）指纹：与打开时比对，判断已存 whart-ui 目标是否可能不再匹配
 * （WHTEST-1536）。字段顺序与旧实现一致（描述在前、前置条件在后）。
 */
export function bodyFingerprint(description: string, preconditions: string, steps: StepDraft[]): string {
  return JSON.stringify([
    description,
    preconditions,
    steps.map((s) => JSON.stringify({ ...s, locator: { strategy: s.locator?.strategy || 'css', value: s.locator?.value || '' } })),
  ]);
}

/** 剥掉模型常见的 markdown 围栏 / 引号包装，返回干净的目标文本（旧 cleanGoalText 口径）。 */
export function cleanGoalText(raw: unknown): string {
  let text = String(raw || '').trim();
  const fence = '```';
  if (text.startsWith(fence)) {
    const closing = text.indexOf(fence, fence.length);
    text = (closing > 0 ? text.slice(fence.length, closing) : text.slice(fence.length)).trim();
    // 去掉紧跟开栏的语言标记行（如 text / json）
    const nl = text.indexOf('\n');
    if (nl > 0) {
      const first = text.slice(0, nl).trim();
      if (first && !first.includes(' ')) text = text.slice(nl + 1).trim();
    }
  }
  if (text.length >= 2 && ((text[0] === '"' && text[text.length - 1] === '"') ||
      (text[0] === '「' && text[text.length - 1] === '」'))) {
    text = text.slice(1, -1).trim();
  }
  return text;
}

export interface StepLayout {
  needLoc: boolean;
  valueOnly: boolean;
  valueInTop: boolean;
  valueInLocRow: boolean;
  rowValue: boolean;
}

/**
 * 步骤行的字段摆放（旧 renderStepRows 口径）：
 * - goto 无需定位器、只有取值 → 取值并入首行，整步单行（无定位行、无第二行）；
 * - wait / press / scroll → 定位器 + 取值并入定位行末尾；
 * - fill / type / select / ai_hint → 定位行 + 取值行两行；
 * - assert / extract 按类型显隐属性名 / 预期值 / 提取变量字段。
 */
export function stepLayout(step: StepDraft): StepLayout {
  const act = step.action || 'click';
  const atype = step.assertType || 'visible';
  const esrc = step.extractSource || 'text';
  const needLoc = ACTIONS_NEED_LOCATOR.has(act)
    || (act === 'assert' && !ASSERT_NO_LOCATOR.has(atype))
    || (act === 'extract' && !['url', 'title'].includes(esrc))
    || act === 'wait' || act === 'press' || act === 'scroll';
  const valueOnly = ACTIONS_NEED_VALUE.has(act) && act !== 'assert' && act !== 'extract';
  const valueInTop = !needLoc && valueOnly;
  const valueInLocRow = needLoc && valueOnly && (act === 'wait' || act === 'press' || act === 'scroll');
  const rowValue = valueOnly && !valueInTop && !valueInLocRow;
  return { needLoc, valueOnly, valueInTop, valueInLocRow, rowValue };
}

