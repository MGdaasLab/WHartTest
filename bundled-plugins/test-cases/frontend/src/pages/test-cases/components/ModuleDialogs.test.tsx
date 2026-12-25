import React from 'react';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { ModuleDirectoryDialog } from './ModuleDialogs';
import { getCopy } from '../../../i18n';

const mocks = vi.hoisted(() => ({
  createModule: vi.fn(async () => undefined),
  renameModule: vi.fn(async () => undefined),
}));

vi.mock('../../../hooks/useHost', () => ({
  useHost: () => ({ lang: 'zh' }),
}));
vi.mock('../hooks/useCases', () => mocks);

const t = getCopy('zh');

function renderDialog(props: Partial<React.ComponentProps<typeof ModuleDirectoryDialog>> = {}) {
  const all = {
    request: null,
    paths: ['项目', '项目 / 子', '其他'],
    lang: 'zh' as const,
    t,
    onClose: vi.fn(),
    onDone: vi.fn(),
    ...props,
  };
  return { props: all, ...render(<AntdApp><ModuleDirectoryDialog {...all} /></AntdApp>) };
}

describe('ModuleDirectoryDialog', () => {
  beforeEach(() => {
    mocks.createModule.mockClear();
    mocks.renameModule.mockClear();
  });

  it('creates a new submodule under the selected parent', async () => {
    const { props } = renderDialog({ request: { kind: 'create', parent: '项目' } });
    const input = await waitFor(() => {
      const el = document.getElementById('tc-module-name') as HTMLInputElement | null;
      expect(el).toBeTruthy();
      return el as HTMLInputElement;
    });
    fireEvent.change(input, { target: { value: '订单' } });
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }));
    await waitFor(() => expect(mocks.createModule).toHaveBeenCalledWith('项目 / 订单'));
    expect(props.onDone).toHaveBeenCalledWith({ kind: 'create', path: '项目 / 订单' });
    expect(props.onClose).toHaveBeenCalled();
  });

  it('does not submit an unchanged rename', async () => {
    const { props } = renderDialog({
      request: { kind: 'rename', target: '项目 / 子', parent: '项目', leaf: '子' },
    });
    fireEvent.click(await screen.findByRole('button', { name: /保\s*存/ }));
    expect(mocks.renameModule).not.toHaveBeenCalled();
    await waitFor(() => expect(props.onClose).toHaveBeenCalled());
  });

  it('renames a module and reports the new path', async () => {
    const { props } = renderDialog({
      request: { kind: 'rename', target: '项目 / 子', parent: '项目', leaf: '子' },
    });
    const input = await waitFor(() => {
      const el = document.getElementById('tc-module-name') as HTMLInputElement | null;
      expect(el).toBeTruthy();
      return el as HTMLInputElement;
    });
    fireEvent.change(input, { target: { value: '孙' } });
    fireEvent.click(await screen.findByRole('button', { name: /保\s*存/ }));
    await waitFor(() =>
      expect(mocks.renameModule).toHaveBeenCalledWith('项目 / 子', '项目 / 孙'),
    );
    expect(props.onDone).toHaveBeenCalledWith({
      kind: 'rename',
      from: '项目 / 子',
      path: '项目 / 孙',
    });
    expect(props.onClose).toHaveBeenCalled();
  });

  it('rejects an empty name without calling the worker', async () => {
    renderDialog({ request: { kind: 'create', parent: '' } });
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }));
    await waitFor(() => expect(mocks.createModule).not.toHaveBeenCalled());
    expect(document.querySelector('.ant-message')).toBeTruthy();
  });
});
