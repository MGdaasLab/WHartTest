/**
 * 审批策略区域：只展示运行时真实生效的配置（全局默认策略 + 一条生效分布概览）。
 */
import { useState } from "react";
import { CircleHelp } from "lucide-react";
import { AppIcon } from "../../../../components/icon";
import { useTheme, type Language } from "../../../../host";
import type { ApprovalDraft } from "./ToolApproval.hooks";
import { FullAccessConfirmDialog } from "./ToolApproval.states";
import {
  DEFAULT_POLICY_OPTIONS,
  FULL_ACCESS_POLICY,
  formatDefaultPolicy,
  formatDefaultPolicyDescription,
  resolveEffectivePolicy,
  withCurrent,
  type ApprovalConfig,
  type ToolCatalogItem,
  type ToolPolicy,
} from "./ToolApproval.types";
import { Select, Tooltip } from "antd";

const COPY: Record<
  Language,
  {
    defaultAria: string;
    overviewTitle: string;
    toolCount: (count: number) => string;
    allow: string;
    ask: string;
    deny: string;
    inherited: string;
    overridden: string;
  }
> = {
  zh: {
    defaultAria: "默认审批策略",
    overviewTitle: "当前生效概览",
    toolCount: (count) => `${count} 个工具`,
    allow: "自动通过",
    ask: "需审批",
    deny: "禁止",
    inherited: "沿用默认",
    overridden: "单独覆盖",
  },
  en: {
    defaultAria: "Default approval policy",
    overviewTitle: "Effective Overview",
    toolCount: (count) => `${count} tools`,
    allow: "Allow",
    ask: "Ask",
    deny: "Deny",
    inherited: "Inherited",
    overridden: "Overridden",
  },
};

interface PolicyPanelProps {
  draft: ApprovalDraft;
  base: ApprovalConfig | null;
  catalog: ToolCatalogItem[];
  onPatch: (next: Partial<ApprovalDraft>) => void;
}

export function ToolApprovalPolicyPanel({
  draft,
  catalog,
  onPatch,
}: PolicyPanelProps) {
  const { language } = useTheme();
  const copy = COPY[language];
  const [fullAccessConfirmOpen, setFullAccessConfirmOpen] = useState(false);

  const counts: Record<ToolPolicy, number> = {
    自动通过: 0,
    需审批: 0,
    禁止: 0,
  };
  let inherited = 0;

  for (const item of catalog) {
    const own = draft.toolPolicies[item.key] ?? "";
    counts[resolveEffectivePolicy(item, own, draft.defaultPolicy)] += 1;
    // 没配工具行策略的工具才算「沿用默认」。
    if (!own) inherited += 1;
  }

  // 分布条只画非零段：自动通过 / 需审批 / 禁止按生效口径占比。
  const total = catalog.length;
  const segments = (
    [
      { key: "allow", count: counts["自动通过"] },
      { key: "ask", count: counts["需审批"] },
      { key: "deny", count: counts["禁止"] },
    ] as const
  )
    .filter((segment) => segment.count > 0)
    .map((segment) => ({
      ...segment,
      pct: total > 0 ? (segment.count / total) * 100 : 0,
    }));

  const handleDefaultPolicyChange = (value: string) => {
    if (value === FULL_ACCESS_POLICY) {
      setFullAccessConfirmOpen(true);
      return;
    }
    onPatch({ defaultPolicy: value });
  };

  const confirmFullAccess = () => {
    onPatch({ defaultPolicy: FULL_ACCESS_POLICY });
    setFullAccessConfirmOpen(false);
  };

  return (
    <div className="ta-policy-layout">
      <div className="ta-policy-bar" data-onboarding="approval-default-policy">
        <Select
          className="select ta-policy-select"
          aria-label={copy.defaultAria}
          value={draft.defaultPolicy}
          virtual={false}
          listHeight={420}
          optionRender={(option) => {
            const value = String(option.value ?? "");
            const description = formatDefaultPolicyDescription(value, language);
            return (
              <div className="ta-policy-option">
                <span className="ta-policy-option-label">
                  {formatDefaultPolicy(value, language)}
                </span>
                <Tooltip trigger={["hover", "focus"]} title={description}>
                  <span
                    className="ta-policy-option-help"
                    tabIndex={0}
                    aria-label={description}
                  >
                    <AppIcon icon={CircleHelp} size={12} />
                  </span>
                </Tooltip>
              </div>
            );
          }}
          onChange={(value) => handleDefaultPolicyChange(String(value ?? ""))}
        >
          {withCurrent(draft.defaultPolicy, DEFAULT_POLICY_OPTIONS).map(
            (option) => (
              <Select.Option key={option} value={option}>
                {formatDefaultPolicy(option, language)}
              </Select.Option>
            ),
          )}
        </Select>
        <div className="ta-policy-desc">
          {formatDefaultPolicyDescription(draft.defaultPolicy, language)}
        </div>
      </div>

    <section
      className="ta-overview"
      aria-label={copy.overviewTitle}
      data-onboarding="approval-overview"
    >
      <div className="ta-overview-head">
        <span className="ta-overview-total">{copy.toolCount(total)}</span>
        <span className="ta-overview-meta">
          {copy.inherited} {inherited} · {copy.overridden} {total - inherited}
        </span>
      </div>
      <div className="ta-overview-bar" aria-hidden="true">
        {segments.map((segment) => (
          <span
            key={segment.key}
            className={`ta-overview-seg ta-overview-seg--${segment.key}`}
            style={{ width: `${segment.pct}%` }}
          />
        ))}
      </div>
      <div className="ta-overview-legend">
        <span className="ta-overview-item">
          <span className="dot dot--success" aria-hidden="true" />
          {copy.allow}
          <b>{counts["自动通过"]}</b>
        </span>
        <span className="ta-overview-item">
          <span className="dot dot--warning" aria-hidden="true" />
          {copy.ask}
          <b>{counts["需审批"]}</b>
        </span>
        <span className="ta-overview-item">
          <span className="dot dot--danger" aria-hidden="true" />
          {copy.deny}
          <b>{counts["禁止"]}</b>
        </span>
      </div>
    </section>

      {fullAccessConfirmOpen ? (
        <FullAccessConfirmDialog
          onCancel={() => setFullAccessConfirmOpen(false)}
          onConfirm={confirmFullAccess}
        />
      ) : null}
    </div>
  );
}
