import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { getCopy } from '../../../i18n';
import { editorCopy } from './i18n';
import { StepEditor } from './StepEditor';
import { defaultStep, normalizeStep, type StepDraft } from './shared';

const copy = getCopy('zh');
const local = editorCopy('zh');

const mk = (over: Partial<StepDraft>): StepDraft => ({ ...defaultStep(), ...over });

function Harness({
  initial,
  onOpenSmartLocator,
  appliedLocator = null,
}: {
  initial: StepDraft[];
  onOpenSmartLocator?: (idx: number) => void;
  appliedLocator?: { idx: number; nonce: number } | null;
}) {
  const [steps, setSteps] = useState(initial);
  return (
    <AntdApp>
      <StepEditor
        steps={steps}
        onChange={setSteps}
        copy={copy}
        local={local}
        lang="zh"
        onOpenSmartLocator={onOpenSmartLocator ?? (() => {})}
        appliedLocator={appliedLocator}
      />
    </AntdApp>
  );
}

const card = (i: number): HTMLElement => screen.getByTestId(`step-card-${i}`);
const rowCount = (el: HTMLElement, row: string): number => el.querySelectorAll(`[data-row="${row}"]`).length;

/** 打开 antd Select 并按 label 点选选项（title 属性即 label）。 */
const pickOption = (testId: string, label: string) => {
  const select = screen.getByTestId(testId);
  fireEvent.mouseDown(select.querySelector('.ant-select-selector, .ant-selector') || select);
  const option = [...document.querySelectorAll('.ant-select-item-option')].find(
    (el) => el.getAttribute('title') === label || el.textContent === label,
  );
  expect(option).not.toBeNull();
  fireEvent.click(option as HTMLElement);
};

afterEach(() => cleanup());

describe('StepEditor row layout (legacy renderStepRows parity)', () => {
  it('goto 单行（取值并入首行、无定位行 / 第二行）、click 只留定位行、wait 取值并入定位行末尾、fill 两行、screenshot 无行', () => {
    render(<Harness initial={[
      mk({ action: 'goto', name: '打开登录页', value: '/login' }),
      mk({ action: 'click', name: '点击登录', locator: { strategy: 'role', value: 'button:登录' } }),
      mk({ action: 'wait', name: '等元素出现', locator: { strategy: 'text', value: '工作台' }, value: '3000' }),
      mk({ action: 'fill', name: '填账号', locator: { strategy: 'testid', value: 'username' }, value: 'demo' }),
      mk({ action: 'screenshot', name: '整页截图' }),
    ]} />);

    const gotoCard = card(0);
    expect(rowCount(gotoCard, 'locator')).toBe(0);
    expect(rowCount(gotoCard, 'extra')).toBe(0);
    // 取值在首行：位于名称输入之后、勾选项之前
    const gotoValue = gotoCard.querySelector('[data-sf="value"]') as HTMLInputElement | null;
    expect(gotoValue).not.toBeNull();
    expect(gotoValue?.value).toBe('/login');
    expect(gotoValue?.getAttribute('placeholder')).toBe(copy.stepValuePh);
    expect(gotoCard.querySelector('[data-sf="name"]')!.compareDocumentPosition(gotoValue as Node) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(gotoValue!.compareDocumentPosition(gotoCard.querySelector('[data-sf="screenshot"]') as Node) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(gotoCard.querySelectorAll('[data-sf="value"]').length).toBe(1);

    const clickCard = card(1);
    expect(rowCount(clickCard, 'locator')).toBe(1);
    expect(rowCount(clickCard, 'extra')).toBe(0);
    expect(clickCard.querySelector('[data-testid="step-1-locvalue"]')).not.toBeNull();
    expect(clickCard.querySelector('[data-sf="value"]')).toBeNull();
    expect(clickCard.querySelector('[data-sai-loc]')).not.toBeNull();

    const waitCard = card(2);
    expect(rowCount(waitCard, 'locator')).toBe(1);
    expect(rowCount(waitCard, 'extra')).toBe(0);
    const waitValue = waitCard.querySelector('[data-testid="step-2-value"]') as HTMLElement | null;
    expect(waitValue).not.toBeNull();
    // 取值并入定位行末尾：在 AI 推荐按钮之后、同一行内
    expect(waitCard.querySelector('[data-sai-loc]')!.compareDocumentPosition(waitValue as Node) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(waitValue!.closest('[data-row="locator"]')).toBe(waitCard.querySelector('[data-row="locator"]'));
    expect((waitCard.querySelector('[data-testid="step-2-locvalue"]') as HTMLInputElement).value).toBe('工作台');

    const fillCard = card(3);
    expect(rowCount(fillCard, 'locator')).toBe(1);
    expect(rowCount(fillCard, 'extra')).toBe(1);
    const fillValue = fillCard.querySelector('[data-testid="step-3-value"]') as HTMLInputElement | null;
    expect(fillValue).not.toBeNull();
    expect(fillValue!.closest('[data-row="extra"]')).not.toBeNull();

    const shotCard = card(4);
    expect(rowCount(shotCard, 'locator')).toBe(0);
    expect(rowCount(shotCard, 'extra')).toBe(0);
  });
});

describe('StepEditor operations (legacy addStep / remove / move / AI entry parity)', () => {
  const two = [
    mk({ action: 'goto', name: '第一步', value: '/login' }),
    mk({ action: 'click', name: '第二步', locator: { strategy: 'role', value: 'btn' } }),
  ];

  it('添加步骤：默认 click 追加到末尾（旧 addStep 口径）', () => {
    render(<Harness initial={two} />);
    fireEvent.click(screen.getByTestId('add-step'));
    expect(screen.getByTestId('step-card-2')).not.toBeNull();
    expect((screen.getByTestId('step-2-name') as HTMLInputElement).value).toBe('');
    // 新步骤的动作默认 click
    expect(screen.getByTestId('step-2-action').textContent).toContain('点击');
  });

  it('删除步骤：列表重排', () => {
    render(<Harness initial={two} />);
    fireEvent.click(screen.getByTestId('step-0-remove'));
    expect(screen.queryByTestId('step-card-1')).toBeNull();
    expect((screen.getByTestId('step-0-name') as HTMLInputElement).value).toBe('第二步');
  });

  it('上移 / 下移：交换顺序，端点按钮禁用', () => {
    render(<Harness initial={two} />);
    expect(screen.getByTestId('step-0-up')).toHaveProperty('disabled', true);
    expect(screen.getByTestId('step-1-down')).toHaveProperty('disabled', true);
    fireEvent.click(screen.getByTestId('step-0-down'));
    expect((screen.getByTestId('step-0-name') as HTMLInputElement).value).toBe('第二步');
    expect((screen.getByTestId('step-1-name') as HTMLInputElement).value).toBe('第一步');
  });

  it('删除 / 挪动后焦点接回对应控件（旧 data-srm / data-smove 口径）', async () => {
    render(<Harness initial={[...two, mk({ action: 'fill', name: '第三步' })]} />);
    fireEvent.click(screen.getByTestId('step-0-remove'));
    await waitFor(() => expect(document.activeElement?.getAttribute('data-testid')).toBe('step-0-remove'));
    fireEvent.click(screen.getByTestId('step-0-down'));
    await waitFor(() => expect(document.activeElement?.getAttribute('data-testid')).toBe('step-1-up'));
  });

  it('切换动作到 assert / extract 自动补默认类型（旧 onStepChange 口径）', () => {
    render(<Harness initial={[mk({ action: 'goto' })]} />);
    // 通过受控 Select 的键盘替换交互成本高：直接断言 DOM 上的结构变化由 changeAction 触发——
    // 这里用 changeAction 的行为等价入口：点击动作下拉并选择「断言」。
    pickOption('step-0-action', '断言 (assert)');
    expect(screen.getByTestId('step-0-asserttype')).not.toBeNull();
    expect(screen.getByTestId('step-0-asserttype').textContent).toContain('元素可见');
  });

  it('AI 推荐定位器入口与回填后的焦点回归', async () => {
    const onOpenSmartLocator = vi.fn();
    const view = render(<Harness initial={[mk({ action: 'click', name: '点击登录' })]} onOpenSmartLocator={onOpenSmartLocator} />);
    fireEvent.click(screen.getByTestId('step-0-ailoc'));
    expect(onOpenSmartLocator).toHaveBeenCalledWith(0);
    view.rerender(
      <AntdApp>
        <StepEditor
          steps={[mk({ action: 'click', name: '点击登录' })]}
          onChange={() => {}}
          copy={copy}
          local={local}
          lang="zh"
          onOpenSmartLocator={onOpenSmartLocator}
          appliedLocator={{ idx: 0, nonce: 1 }}
        />
      </AntdApp>,
    );
    await waitFor(() => expect(document.activeElement?.getAttribute('data-testid')).toBe('step-0-ailoc'));
  });

  it('定位行只保留手填定位器与 AI 推荐入口（POM 元素选择器已下线）', () => {
    render(<Harness initial={[mk({ action: 'click' })]} />);
    expect(screen.getByTestId('step-0-strategy')).not.toBeNull();
    expect(screen.getByTestId('step-0-locvalue')).not.toBeNull();
    expect(screen.getByTestId('step-0-ailoc')).not.toBeNull();
    expect(screen.queryByTestId('step-0-targetmode')).toBeNull();
    expect(screen.queryByTestId('step-0-pomref')).toBeNull();
  });

  it('行内取值输入受控读写：输入即反映在值上（旧 data-sf 读写语义）', () => {
    render(<Harness initial={[mk({ action: 'goto', value: '/login' })]} />);
    const input = screen.getByTestId('step-0-value') as HTMLInputElement;
    fireEvent.change(input, { target: { value: '/login?next=1' } });
    expect((screen.getByTestId('step-0-value') as HTMLInputElement).value).toBe('/login?next=1');
  });
});
