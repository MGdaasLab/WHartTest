import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import { ReviewModal } from './ReviewModal';
import { getCopy } from '../../../i18n';
import type { TestCase } from '../../../types';

const mocks = vi.hoisted(() => ({
  read: vi.fn(),
  reviewCase: vi.fn(async () => undefined),
}));

vi.mock('../../../hooks/useHost', () => ({
  useHost: () => ({ lang: 'zh' }),
}));

vi.mock('../../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../api')>();
  return {
    ...actual,
    read: mocks.read,
  };
});

vi.mock('../hooks/useCases', () => ({
  reviewCase: mocks.reviewCase,
}));

// Stub the AI hook: the review drawer only has to swap its body / footer into review mode
// and apply the chosen suggestions back into the detail view.
const aiMock = vi.hoisted(() => ({
  options: null as null | {
    onApplied: (item: TestCase, statusBefore: string) => void;
    onExit: () => void;
  },
}));
vi.mock('../hooks/useAiImprove', () => ({
  useAiImprove: (options: {
    onApplied: (item: TestCase, statusBefore: string) => void;
    onExit: () => void;
  }) => {
    aiMock.options = options;
    return {
      phase: 'ready' as const,
      running: false,
      loading: false,
      applying: false,
      elapsed: 0,
      error: '',
      suggestions: [{ key: 'title:0', field: 'title', reason: '更清晰', value: 'AI 新标题' }],
      summary: '整体不错',
      warnings: [],
      picked: new Set(['title:0']),
      pickedCount: 1,
      toggle: vi.fn(),
      setAll: vi.fn(),
      regenerate: vi.fn(),
      reset: vi.fn(),
      apply: vi.fn(() => {
        aiMock.options?.onApplied({ ...storedCase, title: 'AI 新标题' }, 'pending');
        aiMock.options?.onExit();
      }),
    };
  },
}));

/** The brief list row the page hands to the dialog: no steps, preconditions, tags or requirements. */
const briefCase: TestCase = {
  id: 'c1',
  code: 'TC-0001',
  title: '登录成功',
  module: '登录模块',
  priority: 'P1',
  status: 'pending',
  updatedAt: '2026-12-15T10:00:00Z',
};

const storedCase: TestCase = {
  ...briefCase,
  preconditions: '有账号',
  steps: [{ no: 1, action: '打开登录页', expected: '显示登录表单' }],
  remark: '冒烟用例',
  tags: ['smoke', 'login'],
  requirements: [{
    id: 'r1', code: 'REQ-1', title: '登录成功',
    documentId: 'doc-1', documentName: '用户文档',
    moduleId: 'mod-1', moduleName: '登录模块',
  }],
};

function renderModal(overrides: Partial<Parameters<typeof ReviewModal>[0]> = {}) {
  const onClose = vi.fn();
  const onDone = vi.fn();
  const onCaseChanged = vi.fn();
  render(
    <ConfigProvider>
      <AntdApp>
        <ReviewModal
          open
          caseItem={briefCase}
          lang="zh"
          t={getCopy('zh')}
          canWrite
          onClose={onClose}
          onDone={onDone}
          onCaseChanged={onCaseChanged}
          {...overrides}
        />
      </AntdApp>
    </ConfigProvider>,
  );
  return { onClose, onDone, onCaseChanged };
}

describe('ReviewModal', () => {
  beforeEach(() => {
    mocks.read.mockReset();
    mocks.reviewCase.mockClear();
    mocks.read.mockImplementation(async (action: string) => {
      if (action === 'cases/get') return { item: storedCase };
      return {};
    });
  });

  it('renders the stored case detail and reviews it after loading', async () => {
    const { onClose, onDone } = renderModal();

    // The brief row shows immediately; the stored detail replaces it.
    expect(screen.getByText('登录成功')).toBeTruthy();
    await waitFor(() => expect(screen.getByText('打开登录页')).toBeTruthy());
    expect(screen.getByText('显示登录表单')).toBeTruthy();
    expect(screen.getByText('有账号')).toBeTruthy();
    expect(screen.getByText('冒烟用例')).toBeTruthy();
    expect(screen.getByText('smoke')).toBeTruthy();
    expect(screen.getByText('REQ-1 登录成功')).toBeTruthy();

    const approve = screen.getByRole('button', { name: /通\s*过/ }) as HTMLButtonElement;
    expect(approve.disabled).toBe(false);
    fireEvent.click(approve);

    await waitFor(() => expect(mocks.reviewCase).toHaveBeenCalledWith('c1', 'approve'));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    expect(onClose).toHaveBeenCalled();
  });

  it('keeps the review decisions disabled until the detail has loaded', async () => {
    let resolveGet: (value: unknown) => void = () => undefined;
    mocks.read.mockImplementation(
      () => new Promise((resolve) => { resolveGet = resolve; }),
    );
    renderModal();

    const approve = () => screen.getByRole('button', { name: /通\s*过/ }) as HTMLButtonElement;
    const reject = () => screen.getByRole('button', { name: /驳\s*回/ }) as HTMLButtonElement;
    const aiButton = () => screen.getByRole('button', { name: /AI 优化/ }) as HTMLButtonElement;
    expect(approve().disabled).toBe(true);
    expect(reject().disabled).toBe(true);
    expect(aiButton().disabled).toBe(true);

    resolveGet({ item: storedCase });
    await waitFor(() => expect(approve().disabled).toBe(false));
    expect(reject().disabled).toBe(false);
    expect(aiButton().disabled).toBe(false);
  });

  it('opens AI improve inside the review drawer and refreshes on apply', async () => {
    const { onCaseChanged } = renderModal();

    await waitFor(() => expect(screen.getByText('打开登录页')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: /AI 优化/ }));
    // The drawer body swaps to the comparison view instead of opening another dialog.
    expect(await screen.findByText('AI 新标题')).toBeTruthy();
    expect(screen.getAllByText('优化后').length).toBeGreaterThan(0);
    expect(screen.queryByText('打开登录页')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /采纳所选（1）/ }));
    await waitFor(() => expect(onCaseChanged).toHaveBeenCalled());
    // The applied suggestion is reflected in the still-open review drawer.
    await waitFor(() => expect(screen.getByText('AI 新标题')).toBeTruthy());
    expect(screen.getByText('打开登录页')).toBeTruthy();
  });

  it('offers a retry when the detail fails to load', async () => {
    mocks.read.mockRejectedValueOnce(new Error('request failed'));
    renderModal();

    await waitFor(() => expect(screen.getByText('request failed')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: /重\s*试/ }));
    await waitFor(() => expect(screen.getByText('打开登录页')).toBeTruthy());
  });
});
