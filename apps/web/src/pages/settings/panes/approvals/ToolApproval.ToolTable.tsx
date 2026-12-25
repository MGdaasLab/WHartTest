/**
 * 工具默认权限表：内置工具 + 远程 MCP + 平台 MCP + 已安装 Skill，逐项配置 allow / ask / deny。
 * 同名平台 MCP 工具已由 buildToolCatalog 并入内置行（只合并启用状态），目录中 key 唯一。
 */
import { Search } from "lucide-react";
import { useId, useMemo, useState, type HTMLAttributes, type Key } from "react";
import { useTheme, type Language } from "../../../../host";
import type { ApprovalDraft } from "./ToolApproval.hooks";
import { ToolApprovalEmpty } from "./ToolApproval.states";
import {
  TOOL_POLICY_OPTIONS,
  formatDefaultPolicy,
  formatLastCalled,
  formatToolPolicy,
  type ApprovalConfig,
  type ToolCatalogItem,
  type ToolPolicy,
  type ToolSource,
} from "./ToolApproval.types";
import { Button, Input, Segmented, Select, Tag, type TableProps } from "antd";
import { AppTable as Table, textSorter } from "../../../../components/table";
import { CaretDownFilled, CaretRightFilled } from "@ant-design/icons";

type SourceFilter = "all" | ToolSource;
type CallCountFilter =
  | "all"
  | "unused"
  | "called"
  | "gte5"
  | "gte20"
  | "gte100";

interface ToolGroup {
  key: string;
  source: ToolSource;
  name: string;
  items: ToolCatalogItem[];
}

type ToolApprovalRow =
  | {
      kind: "group";
      key: string;
      group: ToolGroup;
      isOpen: boolean;
      children: ToolApprovalRow[];
    }
  | { kind: "tool"; key: string; item: ToolCatalogItem };

const groupRowKey = (key: string) => `group:${key}`;

const CALL_COUNT_FILTERS: CallCountFilter[] = [
  "all",
  "unused",
  "called",
  "gte5",
  "gte20",
  "gte100",
];

function matchesCallCount(count: number, filter: CallCountFilter): boolean {
  switch (filter) {
    case "unused":
      return count === 0;
    case "called":
      return count >= 1;
    case "gte5":
      return count >= 5;
    case "gte20":
      return count >= 20;
    case "gte100":
      return count >= 100;
    default:
      return true;
  }
}

const COPY: Record<
  Language,
  {
    title: string;
    searchPlaceholder: string;
    searchAria: string;
    callCountAria: string;
    callCountLabels: Record<CallCountFilter, string>;
    sourceAria: string;
    sourceLabels: Record<SourceFilter, string>;
    emptyNoToolsTitle: string;
    emptyNoToolsDesc: string;
    emptyNoMatchTitle: string;
    emptyNoMatchDesc: string;
    clearFilters: string;
    colTool: string;
    colPolicy: string;
    callsMeta: (count: number) => string;
    disabledHint: string;
    categoryWrite: string;
    categoryRead: string;
    riskLabels: Record<string, string>;
    riskDefault: string;
    highRiskAutoPass: string;
    highRiskAutoPassTitle: string;
    alwaysAskOption: string;
    inheritOption: (defaultLabel: string) => string;
    policyAria: (name: string) => string;
    expandGroup: (label: string) => string;
    collapseGroup: (label: string) => string;
  }
> = {
  zh: {
    title: "工具权限清单",
    searchPlaceholder: "搜索工具名、服务或说明",
    searchAria: "搜索工具",
    callCountAria: "按工具调用次数筛选",
    callCountLabels: {
      all: "全部调用次数",
      unused: "未调用（0 次）",
      called: "已调用（≥ 1 次）",
      gte5: "≥ 5 次",
      gte20: "≥ 20 次",
      gte100: "≥ 100 次",
    },
    sourceAria: "工具来源筛选",
    sourceLabels: {
      all: "全部",
      builtin: "内置工具",
      external_mcp: "远程 MCP",
      platform_mcp: "平台 MCP",
      skill: "Skill",
      custom: "自定义规则",
    },
    emptyNoToolsTitle: "暂无已接入的 MCP 工具或 Skill",
    emptyNoToolsDesc:
      "请先在「MCP」添加并测试连接远程 MCP，或在「Skills」安装并启用技能。",
    emptyNoMatchTitle: "没有匹配的工具",
    emptyNoMatchDesc: "换个关键词或调整筛选条件再试。",
    clearFilters: "清空筛选",
    colTool: "工具 / 技能",
    colPolicy: "策略",
    callsMeta: (count) => (count > 0 ? `已调用 ${count} 次` : "未调用"),
    disabledHint: "未启用",
    categoryWrite: "写操作",
    categoryRead: "只读",
    riskLabels: { 高风险: "高风险", 中风险: "中风险", 低风险: "低风险" },
    riskDefault: "按策略",
    highRiskAutoPass: "自动放行",
    highRiskAutoPassTitle: "高风险工具被设为自动通过",
    alwaysAskOption: "默认需审批（高危操作）",
    inheritOption: (defaultLabel) => `沿用默认（${defaultLabel}）`,
    policyAria: (name) => `${name} 策略`,
    expandGroup: (label) => `展开 ${label}`,
    collapseGroup: (label) => `收起 ${label}`,
  },
  en: {
    title: "Tool Permissions",
    searchPlaceholder: "Filter by tool name, server or description",
    searchAria: "Search tools",
    callCountAria: "Filter by tool call count",
    callCountLabels: {
      all: "All calls",
      unused: "Unused (0)",
      called: "Called (≥ 1)",
      gte5: "≥ 5 calls",
      gte20: "≥ 20 calls",
      gte100: "≥ 100 calls",
    },
    sourceAria: "Filter by source",
    sourceLabels: {
      all: "All",
      builtin: "Built-in",
      external_mcp: "Remote MCP",
      platform_mcp: "Platform MCP",
      skill: "Skill",
      custom: "Custom",
    },
    emptyNoToolsTitle: "No connected MCP tools or Skills",
    emptyNoToolsDesc:
      "Add and test a remote MCP server under MCP, or install Skills first.",
    emptyNoMatchTitle: "No matching tools",
    emptyNoMatchDesc: "Try another keyword or adjust the filters.",
    clearFilters: "Clear filters",
    colTool: "Tool / Skill",
    colPolicy: "Policy",
    callsMeta: (count) => (count > 0 ? `Called ${count}` : "Never called"),
    disabledHint: "Disabled",
    categoryWrite: "Write",
    categoryRead: "Read",
    riskLabels: { 高风险: "High", 中风险: "Medium", 低风险: "Low" },
    riskDefault: "Policy",
    highRiskAutoPass: "Auto-allow",
    highRiskAutoPassTitle: "High-risk tool is configured as Allow",
    alwaysAskOption: "Default (Always Ask)",
    inheritOption: (defaultLabel) => `Default (${defaultLabel})`,
    policyAria: (name) => `Policy for ${name}`,
    expandGroup: (label) => `Expand ${label}`,
    collapseGroup: (label) => `Collapse ${label}`,
  },
};

const GROUP_ORDER: ToolSource[] = [
  "builtin",
  "external_mcp",
  "platform_mcp",
  "skill",
  "custom",
];

const BUILTIN_CATEGORY_LABELS: Record<Language, Record<string, string>> = {
  zh: {
    插件开发: "插件开发",
    快捷对话: "快捷对话",
    执行节点: "执行节点",
    内置工具: "内置工具",
    项目管理: "项目管理",
    需求管理: "需求管理",
    测试用例: "测试用例",
    "UI 自动化": "UI 自动化",
    接口测试: "接口测试",
    长期记忆: "长期记忆",
    主动唤醒: "主动唤醒",
    子智能体: "子智能体",
    Skills: "Skills",
  },
  en: {
    插件开发: "Plugin Builder",
    快捷对话: "Quick chat",
    执行节点: "Execution node",
    内置工具: "Built-in",
    项目管理: "Project management",
    需求管理: "Requirements",
    测试用例: "Test Cases",
    "UI 自动化": "UI Automation",
    接口测试: "API Testing",
    长期记忆: "Long-term memory",
    主动唤醒: "Proactive wakeups",
    子智能体: "Sub-agent",
    Skills: "Skills",
  },
};

function formatBuiltinCategory(category: string, language: Language): string {
  return BUILTIN_CATEGORY_LABELS[language][category] || category;
}

function localizedToolLabel(item: ToolCatalogItem, language: Language): string {
  return language === 'en' && item.labelEn ? item.labelEn : item.label;
}

function localizedToolDescription(item: ToolCatalogItem, language: Language): string {
  return language === 'en' && item.descriptionEn ? item.descriptionEn : item.description;
}

function localizedToolCategory(item: ToolCatalogItem, language: Language): string {
  if (item.source === 'platform_mcp') {
    const copy = COPY[language];
    return item.category === '写' ? copy.categoryWrite : copy.categoryRead;
  }
  return item.source === 'builtin'
    ? formatBuiltinCategory(item.category, language)
    : item.category;
}

/** 分组名的显示口径与行内分类一致：内置组按注册表映射，平台 MCP 的「写 / 读」组按文案表映射（WHTEST-2580）。 */
function localizedGroupCategory(group: ToolGroup, language: Language): string {
  if (group.source === 'platform_mcp') {
    const copy = COPY[language];
    return group.name === '写' ? copy.categoryWrite : copy.categoryRead;
  }
  if (group.source === 'builtin') return formatBuiltinCategory(group.name, language);
  return group.name;
}

const SOURCE_TAG: Record<ToolSource, string> = {
  builtin: "status status--accent",
  external_mcp: "status status--accent",
  platform_mcp: "status status--default",
  skill: "status status--accent",
  custom: "status status--default",
};
const SOURCE_COLOR: Record<ToolSource, "processing" | "default"> = {
  builtin: "processing",
  external_mcp: "processing",
  platform_mcp: "default",
  skill: "processing",
  custom: "default",
};

function riskClass(risk: string): string {
  if (risk === "高风险") return "ta-risk ta-risk--high";
  if (risk === "中风险") return "ta-risk ta-risk--mid";
  if (risk === "低风险") return "ta-risk ta-risk--low";
  return "ta-risk";
}

function riskDot(risk: string): string | null {
  if (risk === "高风险") return "dot dot--danger";
  if (risk === "中风险") return "dot dot--warning";
  if (risk === "低风险") return "dot dot--success";
  return null;
}

/** 工具行自己的策略；没配过返回空串（沿用默认）。meta 行与策略列共用这一份判定。 */
function ownToolPolicy(item: ToolCatalogItem, draft: ApprovalDraft): ToolPolicy | "" {
  return draft.toolPolicies[item.key] ?? "";
}

interface ToolTableProps {
  items: ToolCatalogItem[];
  base: ApprovalConfig | null;
  draft: ApprovalDraft;
  onPolicyChange: (key: string, policy: ToolPolicy | "") => void;
}

export function ToolApprovalToolTable({
  items,
  draft,
  onPolicyChange,
}: ToolTableProps) {
  const { language } = useTheme();
  const titleId = useId();
  const copy = COPY[language];
  const [keyword, setKeyword] = useState("");
  const [source, setSource] = useState<SourceFilter>("all");
  const [callCountFilter, setCallCountFilter] =
    useState<CallCountFilter>("all");
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(new Set());
  const [autoCollapsedGroups, setAutoCollapsedGroups] = useState<Set<string>>(
    new Set(),
  );

  const sourceFilters = useMemo<SourceFilter[]>(() => {
    const baseFilters: SourceFilter[] = [
      "all",
      "builtin",
      "external_mcp",
      "platform_mcp",
      "skill",
    ];
    if (items.some((item) => item.source === "custom")) {
      baseFilters.push("custom");
    }
    return baseFilters;
  }, [items]);

  const rows = useMemo(() => {
    const kw = keyword.trim().toLowerCase();
    return items
      .filter((item) => (source === "all" ? true : item.source === source))
      .filter((item) => matchesCallCount(item.callCount, callCountFilter))
      .filter((item) => {
        if (!kw) return true;
        return (
          item.key.toLowerCase().includes(kw) ||
          localizedToolLabel(item, language).toLowerCase().includes(kw) ||
          localizedToolDescription(item, language).toLowerCase().includes(kw) ||
          item.category.toLowerCase().includes(kw) ||
          localizedToolCategory(item, language).toLowerCase().includes(kw)
        );
      });
  }, [items, keyword, source, callCountFilter, language]);

  const trimmedKeyword = keyword.trim();
  // 搜索或按调用次数筛选时忽略手动折叠状态：命中即展开，保证筛选结果始终可见。
  const autoExpand = trimmedKeyword.length > 0 || callCountFilter !== "all";

  // 按「所属服务 / 类型」（item.category）分层：先按来源固定顺序，同来源内按服务名排序。
  const groups = useMemo<ToolGroup[]>(() => {
    const buckets = new Map<string, ToolGroup>();
    rows.forEach((item) => {
      const key = `${item.source}\u0000${item.category}`;
      const bucket = buckets.get(key);
      if (bucket) {
        bucket.items.push(item);
      } else {
        buckets.set(key, {
          key,
          source: item.source,
          name: item.category,
          items: [item],
        });
      }
    });
    const sortByCallCount =
      callCountFilter !== "all" && callCountFilter !== "unused";
    const result = GROUP_ORDER.flatMap((src) =>
      Array.from(buckets.values())
        .filter((group) => group.source === src)
        .sort((left, right) =>
          localizedGroupCategory(left, language).localeCompare(
            localizedGroupCategory(right, language),
            language === "en" ? "en" : "zh-CN",
          ),
        ),
    );
    if (sortByCallCount) {
      result.forEach((group) => {
        group.items.sort(
          (left, right) =>
            right.callCount - left.callCount ||
            localizedToolLabel(left, language).localeCompare(
              localizedToolLabel(right, language),
              language === "en" ? "en" : "zh-CN",
            ),
        );
      });
    }
    return result;
  }, [rows, callCountFilter, language]);

  const applyExpandedKeys = (nextKeys: readonly Key[]) => {
    const next = new Set(nextKeys.map(String));
    const keys = groups.map((group) => groupRowKey(group.key));
    if (autoExpand) {
      // 搜索 / 调用次数筛选默认展开；这里只记录用户显式收起的组。
      setAutoCollapsedGroups(new Set(keys.filter((key) => !next.has(key))));
    } else {
      setExpandedGroups(next);
    }
  };

  const tableRows = useMemo<ToolApprovalRow[]>(
    () =>
      groups.map((group) => {
        const key = groupRowKey(group.key);
        return {
          kind: "group",
          key,
          group,
          isOpen: autoExpand
            ? !autoCollapsedGroups.has(key)
            : expandedGroups.has(key),
          children: group.items.map((item) => ({
            kind: "tool" as const,
            key: item.key,
            item,
          })),
        };
      }),
    [groups, autoExpand, autoCollapsedGroups, expandedGroups],
  );

  const effectiveExpandedKeys = useMemo(
    () =>
      tableRows
        .filter((row) => row.kind === "group" && row.isOpen)
        .map((row) => row.key),
    [tableRows],
  );

  const groupLabelFor = (group: ToolGroup): string =>
    localizedGroupCategory(group, language) || copy.sourceLabels[group.source];

  const policyOptions: Array<ToolPolicy | ""> = ["", ...TOOL_POLICY_OPTIONS];
  const defaultPolicyLabel = formatDefaultPolicy(draft.defaultPolicy, language);

  const tableColumns: TableProps<ToolApprovalRow>["columns"] = [
    {
      title: copy.colTool,
      key: "tool",
      sorter: textSorter<ToolApprovalRow>((row) =>
        row.kind === "group" ? groupLabelFor(row.group) : localizedToolLabel(row.item, language),
      ),
      className: "ta-col-tool",
      onCell: (row) =>
        row.kind === "group" ? { colSpan: 2, className: "ta-group-cell" } : {},
      render: (_, row) => {
        if (row.kind === "group") {
          return (
            <div className="cell-main ta-group-main">
              <span className="ta-group-name">{groupLabelFor(row.group)}</span>
              <span className="ta-group-count">· {row.group.items.length}</span>
            </div>
          );
        }

        const { item } = row;
        const toolLabel = localizedToolLabel(item, language);
        const toolDescription = localizedToolDescription(item, language);
        // 「高风险却自动放行」的告警看的是工具行自己的显式策略。
        const current = ownToolPolicy(item, draft);
        const highRiskAutoPass =
          item.risk === "高风险" && current === "自动通过";
        const dotCls = riskDot(item.risk);
        return (
          <div className="cell-main ta-tool-main">
            <div className="ta-tool-text">
              <div className="ta-tool-name">
                <code title={toolLabel}>{toolLabel}</code>
                {toolLabel !== item.key ? (
                  <span className="cell-sub ta-tool-key">{item.key}</span>
                ) : null}
                {!item.enabled ? (
                  <span className="cell-sub ta-disabled-hint">
                    {copy.disabledHint}
                  </span>
                ) : null}
              </div>
              {toolDescription ? (
                <div className="cell-sub ta-tool-desc" title={toolDescription}>
                  {toolDescription}
                </div>
              ) : null}
              <div className="ta-tool-meta">
                <Tag
                  color={SOURCE_COLOR[item.source]}
                  className={SOURCE_TAG[item.source]}
                >
                  {copy.sourceLabels[item.source]}
                </Tag>
                <span className={riskClass(item.risk)}>
                  {dotCls ? <span className={dotCls} /> : null}
                  {copy.riskLabels[item.risk] ?? copy.riskDefault}
                </span>
                {highRiskAutoPass ? (
                  <span className="ta-risk-warn" title={copy.highRiskAutoPassTitle}>
                    {copy.highRiskAutoPass}
                  </span>
                ) : null}
                <span className="ta-calls-num">
                  {copy.callsMeta(item.callCount)}
                </span>
                <span className="ta-calls-num">
                  {formatLastCalled(item.lastCalled, language)}
                </span>
              </div>
            </div>
          </div>
        );
      },
    },
    {
      title: copy.colPolicy,
      key: "policy",
      // tableLayout fixed + 首行分组格跨列时 CSS 列宽不进 colgroup，列宽必须走 antd width prop。
      width: 176,
      sorter: textSorter<ToolApprovalRow>((row) =>
        row.kind === "group" ? "" : ownToolPolicy(row.item, draft),
      ),
      className: "ta-col-policy",
      onCell: (row) =>
        row.kind === "group" ? { colSpan: 0 } : { className: "ta-policy-cell" },
      render: (_, row) => {
        if (row.kind === "group") return null;
        const { item } = row;
        const current = ownToolPolicy(item, draft);
        const defaultOptionLabel =
          item.approval === "always" && draft.defaultPolicy !== "全部自动通过"
            ? copy.alwaysAskOption
            : copy.inheritOption(defaultPolicyLabel);
        return (
          <Select
            aria-label={copy.policyAria(localizedToolLabel(item, language))}
            value={current}
            onChange={(value) =>
              onPolicyChange(item.key, value as ToolPolicy | "")
            }
          >
            {policyOptions.map((option) => (
              <Select.Option key={option || "inherit"} value={option}>
                {option
                  ? formatToolPolicy(option, language)
                  : defaultOptionLabel}
              </Select.Option>
            ))}
          </Select>
        );
      },
    },
  ];

  return (
    <div className="panel ta-table-panel" data-onboarding="approval-tool-table">
      <div className="ta-panel-head">
        <div className="ta-panel-title" id={titleId}>
          {copy.title}
        </div>
      </div>
      <div className="search-toolbar" data-onboarding="approval-tool-filters">
        <div className="segmented-actions">
          <Segmented<SourceFilter>
            aria-label={copy.sourceAria}
            value={source}
            options={sourceFilters.map((option) => ({
              value: option,
              label: copy.sourceLabels[option],
            }))}
            onChange={setSource}
          />
        </div>
        <div className="search-box">
          <Input
            className="input"
            type="search"
            prefix={<Search size={15} style={{ color: "var(--text-ph)" }} />}
            placeholder={copy.searchPlaceholder}
            aria-label={copy.searchAria}
            value={keyword}
            onChange={(ev) => {
              setKeyword(ev.target.value);
              setAutoCollapsedGroups(new Set());
            }}
          />
          <div className="select-wrap select-wrap--auto">
            <Select
              className="select"
              aria-label={copy.callCountAria}
              value={callCountFilter}
              onChange={(value) => {
                setCallCountFilter(value as CallCountFilter);
                setAutoCollapsedGroups(new Set());
              }}
            >
              {CALL_COUNT_FILTERS.map((option) => (
                <Select.Option key={option} value={option}>
                  {copy.callCountLabels[option]}
                </Select.Option>
              ))}
            </Select>
          </div>
        </div>
      </div>

      {rows.length === 0 ? (
        <ToolApprovalEmpty
          title={
            items.length === 0 ? copy.emptyNoToolsTitle : copy.emptyNoMatchTitle
          }
          desc={
            items.length === 0 ? copy.emptyNoToolsDesc : copy.emptyNoMatchDesc
          }
          action={
            keyword || source !== "all" || callCountFilter !== "all" ? (
              <Button
                htmlType="button"
                className="btn btn-sm"
                onClick={() => {
                  setKeyword("");
                  setSource("all");
                  setCallCountFilter("all");
                }}
                size="small"
              >
                {copy.clearFilters}
              </Button>
            ) : undefined
          }
        />
      ) : (
        <div
          className="ta-table-wrap"
          tabIndex={0}
          role="region"
          aria-labelledby={titleId}
        >
          <Table<ToolApprovalRow>
            className="table table--auto ta-table"
            rowKey="key"
            columns={tableColumns}
            dataSource={tableRows}
            pagination={false}
            tableLayout="fixed"
            expandable={{
              childrenColumnName: "children",
              expandedRowKeys: effectiveExpandedKeys,
              onExpandedRowsChange: applyExpandedKeys,
            }}
            components={{
              // antd v6 的展开图标入口；实心三角与组织管理一致，叶子行保留等宽占位。
              ExpandIcon: ({
                expanded,
                expandable: rowExpandable,
                onClick,
                record,
              }) =>
                rowExpandable ? (
                  <Button
                    className="ta-expand"
                    htmlType="button"
                    aria-label={
                      record?.kind === "group"
                        ? expanded
                          ? copy.collapseGroup(groupLabelFor(record.group))
                          : copy.expandGroup(groupLabelFor(record.group))
                        : undefined
                    }
                    aria-expanded={expanded}
                    icon={expanded ? <CaretDownFilled /> : <CaretRightFilled />}
                    onClick={onClick}
                    variant="text"
                    color="default"
                    size="small"
                  />
                ) : (
                  <span
                    aria-hidden="true"
                    className="ta-expand ta-expand-spacer"
                  />
                ),
            }}
            rowClassName={(row) =>
              row.kind === "group" ? "ta-group-row" : "ta-tool-row"
            }
            onRow={(record, index) => {
              if (record.kind === "group" && index === 0) {
                return { "data-onboarding": "approval-group-row" } as HTMLAttributes<HTMLElement>;
              }
              if (record.kind === "tool" && index === 0) {
                return { "data-onboarding": "approval-tool-row" } as HTMLAttributes<HTMLElement>;
              }
              return {};
            }}
          />
        </div>
      )}
    </div>
  );
}
