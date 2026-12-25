import { describe, expect, it } from 'vitest';
import type { CaseFormState, StepDraft } from './shared';
import {
  bodyFingerprint,
  cleanGoalText,
  compactSnapshot,
  createInitialSteps,
  defaultStep,
  formFromCase,
  formPayload,
  normalizeStep,
  snapshotOf,
  stepLayout,
} from './shared';
import { CASE } from './testUtils';

const form: CaseFormState = {
  name: '  登录成功并进入工作台  ',
  moduleId: ' uim-login ',
  priority: 'P0',
  tags: 'smoke',
  preconditions: '已有账号',
  description: '主链路',
};

const steps: StepDraft[] = (CASE.steps || []).map(normalizeStep);

describe('case editor shared helpers', () => {
  it('formPayload：名称 / 目录 id trim、标签原样、步骤数组、目标字段', () => {
    expect(formPayload({ form, steps, goal: '目标' })).toEqual({
      name: '登录成功并进入工作台',
      moduleId: 'uim-login',
      priority: 'P0',
      tags: 'smoke',
      preconditions: '已有账号',
      description: '主链路',
      steps,
      whartUiGoal: '目标',
    });
  });

  it('目录下拉清空后字段是 undefined：载荷归一成空串（未分组），与从未选过同一快照', () => {
    const cleared = formPayload({ form: { ...form, moduleId: undefined as unknown as string }, steps, goal: '' });
    expect(cleared.moduleId).toBe('');
    expect(snapshotOf(cleared)).toBe(
      snapshotOf(formPayload({ form: { ...form, moduleId: '' }, steps, goal: '' })),
    );
  });

  it('compactSnapshot 略过空串 / false / null，键排序；改回原值不算改动（旧 snapshot 口径）', () => {
    const a = snapshotOf({ name: 'x', steps: [{ screenshot: false, value: '' }], goal: '', flags: null, a: 1, z: 2 });
    const b = snapshotOf({ z: 2, a: 1, goal: '', flags: null, name: 'x', steps: [{ value: '', screenshot: false }] });
    expect(a).toBe(b);
    expect(compactSnapshot({ nested: { b: false, a: '', c: 'v' } })).toEqual({ nested: { c: 'v' } });
  });

  it('bodyFingerprint 按描述 / 前置条件 / 步骤生成指纹，步骤 locator 归一参与比对', () => {
    const base = bodyFingerprint('描述', '前置', steps);
    expect(base).toBe(bodyFingerprint('描述', '前置', steps));
    expect(bodyFingerprint('改过', '前置', steps)).not.toBe(base);
    expect(bodyFingerprint('描述', '前置', [{ ...steps[0], locator: { strategy: 'css', value: '/login' } }])).not.toBe(base);
    // 等价 locator（缺省补 css）不影响指纹
    expect(bodyFingerprint('描述', '前置', steps.map((s, i) => (i === 0 ? { ...s, locator: { strategy: 'css', value: '' } } : s)))).toBe(base);
  });

  it('cleanGoalText 剥掉 markdown 围栏（含语言标记行）与成对引号', () => {
    expect(cleanGoalText('  目标文本  ')).toBe('目标文本');
    expect(cleanGoalText('\u0060\u0060\u0060json\n{"goal":1}\n\u0060\u0060\u0060')).toBe('{"goal":1}');
    expect(cleanGoalText('"引用包装"')).toBe('引用包装');
    expect(cleanGoalText('「中文引号包装」')).toBe('中文引号包装');
    expect(cleanGoalText('')).toBe('');
    expect(cleanGoalText(undefined)).toBe('');
  });

  it('stepLayout 对齐旧行布局：goto 单行、wait 取值进定位行末尾、fill 两行、screenshot 无行', () => {
    expect(stepLayout({ ...defaultStep(), action: 'goto' })).toMatchObject({ needLoc: false, valueInTop: true, rowValue: false });
    expect(stepLayout({ ...defaultStep(), action: 'wait' })).toMatchObject({ needLoc: true, valueInLocRow: true, rowValue: false });
    expect(stepLayout({ ...defaultStep(), action: 'press' })).toMatchObject({ valueInLocRow: true });
    expect(stepLayout({ ...defaultStep(), action: 'scroll' })).toMatchObject({ valueInLocRow: true });
    expect(stepLayout({ ...defaultStep(), action: 'fill' })).toMatchObject({ needLoc: true, rowValue: true, valueInTop: false, valueInLocRow: false });
    expect(stepLayout({ ...defaultStep(), action: 'click' })).toMatchObject({ needLoc: true, rowValue: false });
    expect(stepLayout({ ...defaultStep(), action: 'screenshot' })).toMatchObject({ needLoc: false, valueOnly: false, rowValue: false });
    expect(stepLayout({ ...defaultStep(), action: 'ai_hint' })).toMatchObject({ needLoc: true, rowValue: true });
    // assert 按类型显隐定位器：urlContains 无定位器；visible 有
    expect(stepLayout({ ...defaultStep(), action: 'assert', assertType: 'urlContains' }).needLoc).toBe(false);
    expect(stepLayout({ ...defaultStep(), action: 'assert', assertType: 'visible' }).needLoc).toBe(true);
    // extract 的 url / title 源不需要定位器，text 需要
    expect(stepLayout({ ...defaultStep(), action: 'extract', extractSource: 'url' }).needLoc).toBe(false);
    expect(stepLayout({ ...defaultStep(), action: 'extract', extractSource: 'text' }).needLoc).toBe(true);
  });

  it('normalizeStep / 默认步骤：locator 缺省补 css，新建默认一步 goto，新加步骤默认 click', () => {
    expect(normalizeStep({})).toMatchObject({ locator: { strategy: 'css', value: '' } });
    expect(normalizeStep({ locator: { strategy: 'role', value: 'btn' } }).locator).toEqual({ strategy: 'role', value: 'btn' });
    const initial = createInitialSteps();
    expect(initial).toHaveLength(1);
    expect(initial[0]).toMatchObject({ action: 'goto', name: 'Open page', value: '/', screenshot: false });
    expect(defaultStep()).toMatchObject({ action: 'click', locator: { strategy: 'role', value: '' }, screenshot: false });
  });

  it('formFromCase：编辑取详情（目录按 id）、标签以逗号+空格拼接，新建全空（优先级 P1）', () => {
    expect(formFromCase(CASE)).toMatchObject({ name: CASE.name, moduleId: 'm1', priority: 'P0', tags: 'smoke', preconditions: '已有账号', description: '主链路' });
    expect(formFromCase(null)).toEqual({ name: '', moduleId: '', priority: 'P1', tags: '', preconditions: '', description: '' });
    // 旧数据没有目录 id：归一成空串（未分组），不把目录名当 id 用。
    expect(formFromCase({ ...CASE, moduleId: undefined as unknown as string }).moduleId).toBe('');
  });
});
