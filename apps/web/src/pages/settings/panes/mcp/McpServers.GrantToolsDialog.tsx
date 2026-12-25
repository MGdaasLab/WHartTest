/** 已授权客户端工具权限弹窗：沿用「对外暴露的工具」分组视觉，查看/修改 scope 与工具白名单。 */
import { useMemo, useState } from 'react';
import { Button, Checkbox, Segmented, Tag } from 'antd';
import { useTheme, type Language } from '../../../../host';
import { describeMcpError, mcpServersApi } from './McpServers.api';
import { McpChevronIcon } from './McpServers.icons';
import { McpDialog } from './McpServers.states';
import { groupPlatformTools } from './McpServers.toolGroups';
import type { PlatformMcpGrant, PlatformMcpTool } from './McpServers.types';

interface GrantToolsCopy {
  title: (client: string) => string;
  viewTitle: (client: string) => string;
  scopeLegend: string;
  scopeTools: string;
  scopeRead: string;
  defaultPermissionLabel: string;
  allowAll: string;
  allowNone: string;
  selectedSummary: (selected: number, total: number) => string;
  atLeastOne: string;
  readOnlyNotice: string;
  save: string;
  saving: string;
  cancel: string;
  close: string;
  saveFailed: string;
  readTag: string;
  writeTag: string;
  expandGroup: (label: string) => string;
  collapseGroup: (label: string) => string;
}

type GrantScope = 'mcp:tools' | 'mcp:read';

const COPY: Record<Language, GrantToolsCopy> = {
  zh: {
    title: (client) => `工具权限 · ${client}`,
    viewTitle: (client) => `查看工具权限 · ${client}`,
    scopeLegend: '授权范围',
    scopeTools: '全部工具',
    scopeRead: '仅只读',
    defaultPermissionLabel: '工具的默认权限',
    allowAll: '全部允许',
    allowNone: '全部取消',
    selectedSummary: (selected, total) => `已选 ${selected}/${total}`,
    atLeastOne: '至少选择一个允许的工具',
    readOnlyNotice: '该授权已撤销或已过期，仅可查看工具权限。',
    save: '保存',
    saving: '保存中…',
    cancel: '取消',
    close: '关闭',
    saveFailed: '保存工具权限失败，请重试。',
    readTag: '读',
    writeTag: '写',
    expandGroup: (label) => `展开 ${label}`,
    collapseGroup: (label) => `收起 ${label}`,
  },
  en: {
    title: (client) => `Tool access · ${client}`,
    viewTitle: (client) => `View tool access · ${client}`,
    scopeLegend: 'Authorization scope',
    scopeTools: 'All tools',
    scopeRead: 'Read-only',
    defaultPermissionLabel: 'Default tool permission',
    allowAll: 'Allow all',
    allowNone: 'Clear all',
    selectedSummary: (selected, total) => `${selected}/${total} selected`,
    atLeastOne: 'Select at least one allowed tool',
    readOnlyNotice: 'This authorization is revoked or expired and can only be viewed.',
    save: 'Save',
    saving: 'Saving…',
    cancel: 'Cancel',
    close: 'Close',
    saveFailed: 'Failed to save tool access. Please retry.',
    readTag: 'Read',
    writeTag: 'Write',
    expandGroup: (label) => `Expand ${label}`,
    collapseGroup: (label) => `Collapse ${label}`,
  },
};

export function McpGrantToolsDialog({
  grant,
  availableTools,
  onClose,
  onSaved,
}: {
  grant: PlatformMcpGrant;
  availableTools: PlatformMcpTool[];
  onClose: () => void;
  onSaved: (grant: PlatformMcpGrant) => Promise<void> | void;
}) {
  const { language } = useTheme();
  const copy = COPY[language] ?? COPY.zh;
  const readonly = grant.status !== 'active';
  const exposedTools = useMemo(
    () => availableTools.filter((tool) => tool.exposed),
    [availableTools],
  );
  const groupList = useMemo(
    () => groupPlatformTools(exposedTools, language),
    [exposedTools, language],
  );
  const initialScope: GrantScope = grant.scope === 'mcp:tools' ? 'mcp:tools' : 'mcp:read';
  const availableNames = useMemo(() => new Set(exposedTools.map((tool) => tool.name)), [exposedTools]);
  const [selectedScope, setSelectedScope] = useState<GrantScope>(initialScope);
  const [selectedToolNames, setSelectedToolNames] = useState<string[]>(() => {
    const eligible = exposedTools.filter(
      (tool) => initialScope === 'mcp:tools' || tool.mode !== '写',
    );
    if (!grant.allowedTools.length) return eligible.map((tool) => tool.name);
    return grant.allowedTools.filter((name) => availableNames.has(name));
  });
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(() => new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const eligibleMode = (mode: string) => selectedScope === 'mcp:tools' || mode !== '写';
  const eligibleNames = exposedTools
    .filter((tool) => eligibleMode(tool.mode))
    .map((tool) => tool.name);
  const toggleGroup = (names: string[], checked: boolean) => {
    setSelectedToolNames((prev) =>
      checked
        ? Array.from(new Set([...prev, ...names]))
        : prev.filter((name) => !names.includes(name)),
    );
  };
  const toggleTool = (name: string, checked: boolean) => {
    setSelectedToolNames((prev) =>
      checked ? (prev.includes(name) ? prev : [...prev, name]) : prev.filter((item) => item !== name),
    );
  };
  const selectAllEligible = (checked: boolean) => {
    setSelectedToolNames((prev) =>
      checked
        ? Array.from(new Set([...prev, ...eligibleNames]))
        : prev.filter((name) => !eligibleNames.includes(name)),
    );
  };
  const changeScope = (nextScope: GrantScope) => {
    setSelectedScope(nextScope);
    setSelectedToolNames(
      exposedTools
        .filter((tool) => nextScope === 'mcp:tools' || tool.mode !== '写')
        .map((tool) => tool.name),
    );
  };
  const toggleGroupExpanded = (key: string) => {
    setExpandedGroups((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };
  const save = async () => {
    if (readonly || busy) return;
    if (selectedToolNames.length === 0) {
      setError(copy.atLeastOne);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await mcpServersApi.updatePlatformGrant(grant.id, {
        scope: selectedScope,
        allowedTools: selectedToolNames,
      });
      await onSaved(res.item);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? describeMcpError(err) : copy.saveFailed);
      setBusy(false);
    }
  };

  return (
    <McpDialog
      open
      size="lg"
      busy={busy}
      title={readonly ? copy.viewTitle(grant.clientName) : copy.title(grant.clientName)}
      onClose={onClose}
      footer={
        readonly ? (
          <Button htmlType="button" className="btn" onClick={onClose}>
            {copy.close}
          </Button>
        ) : (
          <>
            <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
              {copy.cancel}
            </Button>
            <Button
              htmlType="button"
              className="btn btn-primary"
              type="primary"
              onClick={() => void save()}
              disabled={busy || selectedToolNames.length === 0}
            >
              {busy ? copy.saving : copy.save}
            </Button>
          </>
        )
      }
    >
      <div className="mcp-grant-tools">
        {readonly ? (
          <div className="callout callout--warning" role="status">
            <span>{copy.readOnlyNotice}</span>
          </div>
        ) : null}
        <div className="mcp-grant-tools-scope-row">
          <span className="mcp-grant-tools-label">{copy.scopeLegend}</span>
          <Segmented<GrantScope>
            aria-label={copy.scopeLegend}
            value={selectedScope}
            disabled={readonly || busy}
            options={[
              { value: 'mcp:tools', label: copy.scopeTools },
              { value: 'mcp:read', label: copy.scopeRead },
            ]}
            onChange={changeScope}
          />
        </div>
        <div className="mcp-grant-tools-summary">
          <div className="mcp-grant-tools-summary-meta">
            <span className="mcp-grant-tools-summary-title">{copy.defaultPermissionLabel}</span>
            <span className="mcp-grant-tools-summary-count">
              {copy.selectedSummary(selectedToolNames.length, eligibleNames.length)}
            </span>
          </div>
          {!readonly ? (
            <div className="mcp-grant-tools-summary-actions">
              <Button
                htmlType="button"
                disabled={busy || eligibleNames.length === 0}
                onClick={() => selectAllEligible(true)}
              >
                {copy.allowAll}
              </Button>
              <Button
                htmlType="button"
                disabled={busy || selectedToolNames.length === 0}
                onClick={() => selectAllEligible(false)}
              >
                {copy.allowNone}
              </Button>
            </div>
          ) : null}
        </div>
        <div className="mcp-grant-tools-panel">
          {groupList.length === 0 ? (
            <div className="mcp-grant-tools-empty">{copy.atLeastOne}</div>
          ) : (
            groupList.map((group) => {
              const groupEligible = group.tools.filter((tool) => eligibleMode(tool.mode));
              const names = groupEligible.map((tool) => tool.name);
              const selectedCount = names.filter((name) => selectedToolNames.includes(name)).length;
              const allSelected = names.length > 0 && selectedCount === names.length;
              const open = expandedGroups.has(group.key);
              return (
                <section className="mcp-tool-group" key={group.key}>
                  <div className="mcp-tool-group-head-row">
                    <Checkbox
                      className="mcp-grant-tools-check"
                      checked={allSelected}
                      indeterminate={selectedCount > 0 && !allSelected}
                      disabled={readonly || busy || names.length === 0}
                      onChange={(event) => toggleGroup(names, event.target.checked)}
                    />
                    <Button
                      htmlType="button"
                      variant="text"
                      color="default"
                      className="mcp-tool-group-head"
                      aria-expanded={open}
                      aria-label={open ? copy.collapseGroup(group.label) : copy.expandGroup(group.label)}
                      onClick={() => toggleGroupExpanded(group.key)}
                    >
                      <McpChevronIcon open={open} />
                      <span className="mcp-tool-group-label" title={group.label}>
                        {group.label}
                      </span>
                      <span className="mcp-tool-group-count">
                        {selectedCount}/{names.length}
                      </span>
                    </Button>
                  </div>
                  {open ? (
                    <div className="mcp-tool-group-list">
                      {group.tools.map((tool) => {
                        const blocked = selectedScope === 'mcp:read' && tool.mode === '写';
                        return (
                          <div className="mcp-tool-row" key={tool.name}>
                            <Checkbox
                              className="mcp-grant-tools-check"
                              checked={!blocked && selectedToolNames.includes(tool.name)}
                              disabled={readonly || busy || blocked}
                              onChange={(event) => toggleTool(tool.name, event.target.checked)}
                            />
                            <div className="mcp-tool-copy">
                              <div className="mcp-tool-name">
                                {tool.name}
                                <Tag
                                  color={tool.mode === '写' ? 'warning' : 'default'}
                                  className="status no-circle"
                                >
                                  {tool.mode === '写' ? copy.writeTag : copy.readTag}
                                </Tag>
                              </div>
                              <div className="mcp-tool-desc" title={tool.description || tool.mcpName}>
                                {tool.description || tool.mcpName}
                              </div>
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  ) : null}
                </section>
              );
            })
          )}
        </div>
        {error ? (
          <div className="callout callout--danger" role="alert">
            <span>{error}</span>
          </div>
        ) : null}
      </div>
    </McpDialog>
  );
}
