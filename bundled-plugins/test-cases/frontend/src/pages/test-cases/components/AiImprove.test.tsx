import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import {
  AiImproveFooter,
  AiImprovePanel,
  AiImproveTitle,
  AiImproveTrigger,
} from './AiImprove';
import type { AiImproveController } from '../hooks/useAiImprove';
import { getCopy } from '../../../i18n';
import type { TestCase } from '../../../types';

vi.mock('../../../hooks/useHost', () => ({
  useHost: () => ({ lang: 'zh' }),
}));

const t = getCopy('zh');

const caseItem: TestCase = {
  id: 'c1',
  code: 'TC-0001',
  title: '旧标题',
  module: '登录模块',
  priority: 'P1',
  status: 'pending',
  preconditions: '有账号',
  steps: [{ no: 1, action: '打开', expected: '看到' }],
  remark: '',
  tags: [],
  updatedAt: '2026-12-15T10:00:00Z',
};

const suggestions = [
  {
    key: 'steps:0',
    field: 'steps',
    reason: '补充预期',
    value: [{ action: '打开', expected: '看到页面' }],
  },
  {
    key: 'title:1',
    field: 'title',
    reason: '更清晰',
    value: '新标题',
  },
];

function controller(overrides: Partial<AiImproveController> = {}): AiImproveController {
  return {
    phase: 'ready',
    running: false,
    loading: false,
    applying: false,
    elapsed: 0,
    error: '',
    suggestions,
    summary: '整体不错',
    warnings: [],
    picked: new Set(['steps:0', 'title:1']),
    pickedCount: 2,
    toggle: vi.fn(),
    setAll: vi.fn(),
    regenerate: vi.fn(),
    apply: vi.fn(),
    reset: vi.fn(),
    ...overrides,
  };
}

describe('AiImprovePanel', () => {
  it('shows each suggestion as a current / suggested comparison with word highlights', () => {
    const ai = controller();
    const { container } = render(
      <ConfigProvider>
        <AiImprovePanel ai={ai} caseItem={caseItem} t={t} />
      </ConfigProvider>,
    );

    expect(screen.getByText('整体不错')).toBeTruthy();
    expect(screen.getAllByText('当前').length).toBe(2);
    expect(screen.getAllByText('优化后').length).toBe(2);
    expect(screen.getByText('补充预期')).toBeTruthy();
    expect(Array.from(container.querySelectorAll('.tc-ai-field')).map((el) => el.textContent))
      .toEqual(['步骤', '标题']);

    const beforeStep = container.querySelector('.tc-ai-steps-cell--before');
    const afterStep = container.querySelector('.tc-ai-steps-cell--after');
    expect(beforeStep?.textContent).toContain('打开 → 看到');
    expect(afterStep?.textContent).toContain('打开 → 看到页面');
    expect(afterStep?.querySelector('.tc-ai-seg-ins')?.textContent).toBe('页面');

    const delTokens = Array.from(container.querySelectorAll('.tc-ai-seg-del')).map((el) => el.textContent);
    const insTokens = Array.from(container.querySelectorAll('.tc-ai-seg-ins')).map((el) => el.textContent);
    expect(delTokens).toContain('旧');
    expect(insTokens).toContain('新');
  });

  it('wires per-suggestion checkboxes and the select-all checkbox', () => {
    const ai = controller();
    render(
      <ConfigProvider>
        <AiImprovePanel ai={ai} caseItem={caseItem} t={t} />
      </ConfigProvider>,
    );

    fireEvent.click(screen.getByRole('checkbox', { name: '采纳「标题」的建议' }));
    expect(ai.toggle).toHaveBeenCalledWith('title:1', false);

    fireEvent.click(screen.getByRole('checkbox', { name: '全选' }));
    expect(ai.setAll).toHaveBeenCalledWith(false);
  });

  it('shows the waiting state with the elapsed time and leave hint', () => {
    const ai = controller({
      phase: 'running',
      running: true,
      elapsed: 5,
      suggestions: [],
      picked: new Set(),
      pickedCount: 0,
      summary: '',
    });
    render(
      <ConfigProvider>
        <AiImprovePanel ai={ai} caseItem={caseItem} t={t} />
      </ConfigProvider>,
    );
    expect(screen.getByText('AI 正在分析这张用例…')).toBeTruthy();
    expect(screen.getByText('已等待 5 秒')).toBeTruthy();
    expect(screen.getByText('可以返回编辑，生成完成后建议会保留。')).toBeTruthy();
  });

  it('shows the empty state with the no-suggestions message', () => {
    const ai = controller({ phase: 'empty', suggestions: [], picked: new Set(), pickedCount: 0 });
    render(
      <ConfigProvider>
        <AiImprovePanel ai={ai} caseItem={caseItem} t={t} />
      </ConfigProvider>,
    );
    expect(screen.getByText('AI 没有给出优化建议')).toBeTruthy();
  });

  it('localizes parser warnings instead of showing raw codes', () => {
    const ai = controller({ warnings: ['suggestions_dropped:2', 'ai_output_truncated'] });
    render(
      <ConfigProvider>
        <AiImprovePanel ai={ai} caseItem={caseItem} t={t} />
      </ConfigProvider>,
    );
    expect(screen.getByText(/已忽略 2 条无效建议/)).toBeTruthy();
    expect(screen.getByText(/AI 输出被截断/)).toBeTruthy();
  });
});

describe('AiImproveFooter', () => {
  it('runs the review actions and respects the selection', () => {
    const ai = controller();
    const onBack = vi.fn();
    render(
      <ConfigProvider>
        <AiImproveFooter ai={ai} t={t} backLabel={t.aiBackToEdit} onBack={onBack} />
      </ConfigProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: /返回编辑/ }));
    expect(onBack).toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /重新生成/ }));
    expect(ai.regenerate).toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /全部采纳/ }));
    expect(ai.apply).toHaveBeenCalledWith(true);
    const adoptSelected = screen.getByRole('button', { name: /采纳所选（2）/ }) as HTMLButtonElement;
    expect(adoptSelected.disabled).toBe(false);
    fireEvent.click(adoptSelected);
    expect(ai.apply).toHaveBeenCalledWith(false);
  });

  it('disables adopt-selected when nothing is picked and hides actions while running', () => {
    const nonePicked = controller({ picked: new Set(), pickedCount: 0 });
    const { rerender } = render(
      <ConfigProvider>
        <AiImproveFooter ai={nonePicked} t={t} backLabel={t.aiBackToEdit} onBack={vi.fn()} />
      </ConfigProvider>,
    );
    const adoptSelected = screen.getByRole('button', { name: /采纳所选（0）/ }) as HTMLButtonElement;
    expect(adoptSelected.disabled).toBe(true);

    const running = controller({
      phase: 'running',
      running: true,
      suggestions: [],
      picked: new Set(),
      pickedCount: 0,
    });
    rerender(
      <ConfigProvider>
        <AiImproveFooter ai={running} t={t} backLabel={t.aiBackToEdit} onBack={vi.fn()} />
      </ConfigProvider>,
    );
    expect(screen.getByRole('button', { name: /返回编辑/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /重新生成/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /全部采纳/ })).toBeNull();
  });
});

describe('AiImproveTrigger and title', () => {
  it('shows the ready suggestion count and running state on the trigger', () => {
    const onClick = vi.fn();
    const { rerender } = render(
      <ConfigProvider>
        <AiImproveTrigger t={t} running={false} readyCount={3} onClick={onClick} />
      </ConfigProvider>,
    );
    const button = screen.getByRole('button', { name: /AI 优化/ });
    expect(button.textContent).toContain('3');
    fireEvent.click(button);
    expect(onClick).toHaveBeenCalled();

    rerender(
      <ConfigProvider>
        <AiImproveTrigger t={t} running readyCount={3} onClick={onClick} />
      </ConfigProvider>,
    );
    expect(screen.getByRole('button', { name: /AI 优化/ }).textContent).not.toContain('3');
  });

  it('shows the suggestion count in the review title only when results exist', () => {
    const { rerender } = render(
      <ConfigProvider>
        <AiImproveTitle ai={controller()} t={t} />
      </ConfigProvider>,
    );
    expect(screen.getByText('2 条建议')).toBeTruthy();

    rerender(
      <ConfigProvider>
        <AiImproveTitle ai={controller({ phase: 'running', running: true, suggestions: [] })} t={t} />
      </ConfigProvider>,
    );
    expect(screen.queryByText(/条建议/)).toBeNull();
  });
});
