import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { CaseTable } from './CaseTable';
import { getCopy } from '../../../i18n';
import type { TestCase } from '../../../types';

const baseCase: TestCase = {
  id: 'c1',
  code: 'TC-0001',
  title: 'Login works',
  module: 'Login',
  priority: 'P1',
  status: 'pending',
  preconditions: '',
  steps: [],
  remark: '',
  tags: [],
  createdBy: 'Tester',
  updatedAt: '2026-12-16T10:00:00',
  versionId: 'pv-1',
};

const props = {
  items: [baseCase],
  loading: false,
  total: 1,
  page: 1,
  pageSize: 20,
  lang: 'zh' as const,
  t: getCopy('zh'),
  selectedIds: new Set<string>(),
  canWrite: true,
  showVersion: false,
  sortBy: 'code' as const,
  sortDir: 'asc' as const,
  onSortChange: vi.fn(),
  onToggleSelect: vi.fn(),
  onSelectAll: vi.fn(),
  onEdit: vi.fn(),
  onReview: vi.fn(),
  onDelete: vi.fn(),
  onPageChange: vi.fn(),
  onPageSizeChange: vi.fn(),
};

describe('CaseTable', () => {
  it('keeps three row actions inline without a more button', () => {
    render(<CaseTable {...props} />);

    // 未通过用例有 3 个动作：按本地样式继续平铺，不收进三个点菜单。
    expect(screen.queryByLabelText('操作: Login works')).toBeNull();
    const edit = screen.getByRole('button', { name: /编辑$/ });
    const review = screen.getByRole('button', { name: /评审$/ });
    const remove = screen.getByRole('button', { name: /删除$/ });
    expect((edit as HTMLButtonElement).disabled).toBe(false);
    expect((review as HTMLButtonElement).disabled).toBe(false);
    expect((remove as HTMLButtonElement).disabled).toBe(false);
    // 用例执行已并入 UI 自动化插件：行内不再有执行入口。
    expect(screen.queryByRole('button', { name: /执行$/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /执行历史$/ })).toBeNull();

    fireEvent.click(review);
    expect(props.onReview).toHaveBeenCalledWith(baseCase);
  });

  it('keeps edit + delete inline but no review entry on approved cases', () => {
    render(<CaseTable {...props} items={[{ ...baseCase, status: 'approved' }]} />);

    expect(screen.queryByLabelText('操作: Login works')).toBeNull();
    expect(screen.getByRole('button', { name: /编辑$/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /删除$/ })).toBeTruthy();
    // 已评审用例没有评审入口（评审只给未评审的行）。
    expect(screen.queryByRole('button', { name: /评审$/ })).toBeNull();
  });

  it('disables the inline edit action for read-only users on every status (UI permission gate)', () => {
    // 只读用户的「编辑」是写入口：任何状态都禁用（旧实现只禁了 approved 行，属回归）。
    const readOnly = render(<CaseTable {...props} canWrite={false} />);
    expect(screen.queryByLabelText('操作: Login works')).toBeNull();
    const edit = screen.getByRole('button', { name: /编辑$/ }) as HTMLButtonElement;
    expect(edit.disabled).toBe(true);
    fireEvent.click(edit);
    expect(props.onEdit).not.toHaveBeenCalled();
    readOnly.unmount();

    // 可写用户在非 approved 行的「编辑」保持可用。
    render(<CaseTable {...props} />);
    expect(screen.queryByLabelText('操作: Login works')).toBeNull();
    const editable = screen.getByRole('button', { name: /编辑$/ }) as HTMLButtonElement;
    expect(editable.disabled).toBe(false);
    fireEvent.click(editable);
    expect(props.onEdit).toHaveBeenCalledWith(baseCase);
  });

  it('renders the case title as plain text for read-only users and keeps the link for writers', () => {
    // 标题也是编辑入口：只读用户不再得到可点击的链接（与「编辑」菜单项同一门控）。
    const readOnly = render(<CaseTable {...props} canWrite={false} />);
    const readOnlyTitle = screen.getByText('Login works');
    expect(readOnlyTitle.closest('a')).toBeNull();
    fireEvent.click(readOnlyTitle);
    expect(props.onEdit).not.toHaveBeenCalled();
    readOnly.unmount();

    render(<CaseTable {...props} />);
    const linkTitle = screen.getByText('Login works').closest('a');
    expect(linkTitle).toBeTruthy();
    fireEvent.click(screen.getByText('Login works'));
    expect(props.onEdit).toHaveBeenCalledWith(baseCase);
  });

  it('renders the controlled server sort order and reports column sort changes', () => {
    const onSortChange = vi.fn();
    render(<CaseTable {...props} sortBy="title" sortDir="desc" onSortChange={onSortChange} />);
    const titleHeader = screen.getAllByText('标题')[0].closest('th') as HTMLElement;
    expect(titleHeader.className).toContain('ant-table-column-sort');
    fireEvent.click(screen.getAllByText('优先级')[0]);
    expect(onSortChange).toHaveBeenCalledWith('priority', 'asc');
  });

  it('lists cases without a module column', () => {
    // 模块不单列：关联需求 / 目录在弹窗的树形下拉里选，按目录筛走左侧树。
    render(<CaseTable {...props} />);
    expect(screen.queryByText('模块')).toBeNull();
    expect(screen.queryByText(baseCase.module)).toBeNull();
  });
});
