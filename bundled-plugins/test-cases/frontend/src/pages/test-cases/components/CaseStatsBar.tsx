import React from "react";
import { Button } from "antd";
import type { CaseStats } from "../../../types";
import type { Copy } from "../../../i18n";

interface Props {
  t: Copy;
  stats: CaseStats;
  approvedActive: boolean;
  rejectedActive: boolean;
  pendingActive: boolean;
  onToggleApproved: () => void;
  onToggleRejected: () => void;
  onTogglePending: () => void;
}

/** The page's stat chips: scope-wide review outcome counts. Each chip toggles the matching list
 * filter (statuses combine, so several chips can be on at once); colors reuse the host-pushed
 * semantic tokens (same mapping as the overview card: approved=success, rejected=danger,
 * pending=warning). */
export function CaseStatsBar({
  t,
  stats,
  approvedActive,
  rejectedActive,
  pendingActive,
  onToggleApproved,
  onToggleRejected,
  onTogglePending,
}: Props) {
  return (
    <div className="tc-stats" role="group" aria-label={t.statsBoardLabel}>
      <Button
        shape="round"
        className={`tc-stats-chip${approvedActive ? " tc-stats-chip--active" : ""}`}
        aria-pressed={approvedActive}
        title={t.statsApprovedTip}
        onClick={onToggleApproved}
      >
        <span className="tc-stats-num" style={{ color: "var(--success)" }}>
          {stats.approved}
        </span>
        <span className="tc-stats-label">{t.statsApproved}</span>
      </Button>
      <Button
        shape="round"
        className={`tc-stats-chip${rejectedActive ? " tc-stats-chip--active" : ""}`}
        aria-pressed={rejectedActive}
        title={t.statsRejectedTip}
        onClick={onToggleRejected}
      >
        <span className="tc-stats-num" style={{ color: "var(--danger)" }}>
          {stats.rejected}
        </span>
        <span className="tc-stats-label">{t.statsRejected}</span>
      </Button>
      <Button
        shape="round"
        className={`tc-stats-chip${pendingActive ? " tc-stats-chip--active" : ""}`}
        aria-pressed={pendingActive}
        title={t.statsPendingTip}
        onClick={onTogglePending}
      >
        <span className="tc-stats-num" style={{ color: "var(--warning)" }}>
          {stats.pending}
        </span>
        <span className="tc-stats-label">{t.statsPending}</span>
      </Button>
    </div>
  );
}
