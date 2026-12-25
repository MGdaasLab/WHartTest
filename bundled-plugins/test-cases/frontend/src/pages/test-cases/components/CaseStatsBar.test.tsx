import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { CaseStatsBar } from './CaseStatsBar';
import { getCopy } from '../../../i18n';
import type { CaseStats } from '../../../types';

const t = getCopy('zh');

const stats: CaseStats = { total: 9, pending: 3, approved: 5, rejected: 1 };

const base = {
  t,
  stats,
  approvedActive: false,
  rejectedActive: false,
  pendingActive: false,
  onToggleApproved: vi.fn(),
  onToggleRejected: vi.fn(),
  onTogglePending: vi.fn(),
};

describe('CaseStatsBar', () => {
  it('renders the three chips with the two review outcomes counted separately', () => {
    render(<CaseStatsBar {...base} />);
    expect(screen.getByRole('group', { name: t.statsBoardLabel })).toBeTruthy();
    expect(screen.getByText('5')).toBeTruthy(); // approved
    expect(screen.getByText(t.statsApproved)).toBeTruthy();
    expect(screen.getByText('1')).toBeTruthy(); // rejected
    expect(screen.getByText(t.statsRejected)).toBeTruthy();
    expect(screen.getByText('3')).toBeTruthy();
    expect(screen.getByText(t.statsPending)).toBeTruthy();
  });

  it('marks the active chip and toggles the matching filter on click', () => {
    const { rerender } = render(<CaseStatsBar {...base} approvedActive />);
    const buttons = screen.getAllByRole('button');
    expect((buttons[0] as HTMLButtonElement).getAttribute('aria-pressed')).toBe('true');
    expect((buttons[1] as HTMLButtonElement).getAttribute('aria-pressed')).toBe('false');

    rerender(<CaseStatsBar {...base} rejectedActive />);
    fireEvent.click(screen.getByText(t.statsRejected));
    expect(base.onToggleRejected).toHaveBeenCalledTimes(1);
    expect(base.onToggleApproved).not.toHaveBeenCalled();

    rerender(<CaseStatsBar {...base} pendingActive />);
    fireEvent.click(screen.getByText(t.statsPending));
    expect(base.onTogglePending).toHaveBeenCalledTimes(1);
  });
});
