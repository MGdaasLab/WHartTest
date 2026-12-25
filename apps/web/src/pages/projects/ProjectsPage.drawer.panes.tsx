/** 项目配置侧边栏的分栏面板：基本信息、成员、工具权限（MCP / Skill）、插件权限、大模型范围、出网白名单。 */
import React, { useMemo, useState } from "react";
import { Search } from "lucide-react";
import { UserAvatar, useTheme } from "../../host";
import type {
  AiModelRecord,
  ModelTestResult,
} from "../settings/panes/models/ModelConfigApi";
import { ProviderModelCheckTree } from "../settings/panes/models/ProviderModelCheckTree";
import type { ProjectsCopy } from "./ProjectsPage.i18n";
import { memberPickLabel, resolveMemberPick } from "./ProjectsPage.memberPick";
import {
  SYSTEM_ROLES,
  isValidOutboundTarget,
  type ProjectMcpServerRule,
  type ProjectMemberCandidate,
  type ProjectMemberDraft,
  type ProjectPolicy,
  type ProjectPolicyOptions,
  type ProjectStatus,
} from "./ProjectsPage.types";
import {
  AutoComplete,
  Button,
  Card,
  Cascader,
  Checkbox,
  Input,
  Radio,
  Segmented,
  Select,
  Switch,
  Tag,
  type InputRef,
} from "antd";
import {
  buildDefaultModelCascaderOptions,
  defaultModelCascaderValue,
  defaultModelIdFromCascaderValue,
} from "./ProjectsPage.defaultModelOptions";

export interface BasicTabPaneProps {
  mode: "create" | "edit";
  name: string;
  keyValue: string;
  description: string;
  status: ProjectStatus;
  nameInvalid: boolean;
  canEdit: boolean;
  /**
   * 状态单选（归档 / 恢复）按 project.archive 显隐（docs/PERMISSION-ACTIONS.md §2：归档 / 恢复是独立点，
   * 只持 project.edit 的角色改了状态保存会被服务端 403）。没有它时状态只读展示，保存回填的仍是当前值。
   */
  canArchive: boolean;
  busy: boolean;
  nameInputRef: React.RefObject<InputRef>;
  copy: ProjectsCopy;
  onNameChange: (next: string) => void;
  onKeyChange: (next: string) => void;
  onDescriptionChange: (next: string) => void;
  onStatusChange: (next: ProjectStatus) => void;
}

export function BasicTabPane({
  mode,
  name,
  keyValue,
  description,
  status,
  nameInvalid,
  canEdit,
  canArchive,
  busy,
  nameInputRef,
  copy,
  onNameChange,
  onKeyChange,
  onDescriptionChange,
  onStatusChange,
}: BasicTabPaneProps) {
  const b = copy.drawer.basic;
  const disabled = !canEdit || busy;
  // 状态只在「能保存基本信息且有归档点」时可改：基本信息是随保存整单提交的，缺 project.edit 时改了也存不回去。
  const canChangeStatus = canEdit && canArchive;
  return (
    <div className="prj-pane-stack" data-onboarding="project-basic-pane">
      <Card className="prj-section-card">
        <div className="prj-field" data-onboarding="project-name-field">
          <label className="prj-field-label" htmlFor="projects-name">
            {b.nameLabel}
            <span className="req" aria-hidden="true">
              *
            </span>
          </label>
          <Input
            ref={nameInputRef}
            className="input"
            id="projects-name"
            name="projectName"
            type="text"
            maxLength={40}
            required
            autoFocus
            disabled={disabled}
            aria-invalid={nameInvalid ? "true" : undefined}
            value={name}
            placeholder={b.namePlaceholder}
            onChange={(event) => onNameChange(event.target.value)}
          />
        </div>

        {mode === "create" ? (
          <div className="prj-field">
            <label className="prj-field-label" htmlFor="projects-key">
              {b.keyLabel}
            </label>
            <Input
              className="input"
              id="projects-key"
              name="projectKey"
              type="text"
              maxLength={64}
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              disabled={disabled}
              aria-describedby="projects-key-hint"
              value={keyValue}
              placeholder={b.keyPlaceholder}
              onChange={(event) => onKeyChange(event.target.value)}
            />
            <span id="projects-key-hint" className="prj-field-hint">
              {b.keyHint}
            </span>
          </div>
        ) : null}

        <div className="prj-field">
          <label className="prj-field-label" htmlFor="projects-desc">
            {b.descLabel}
          </label>
          <Input.TextArea
            className="textarea"
            id="projects-desc"
            name="projectDescription"
            rows={3}
            maxLength={240}
            disabled={disabled}
            value={description}
            placeholder={b.descPlaceholder}
            onChange={(event) => onDescriptionChange(event.target.value)}
          />
        </div>

        {mode === "edit" ? (
          canChangeStatus ? (
            <fieldset className="prj-field" disabled={busy}>
              <legend className="prj-field-label">{b.statusLabel}</legend>
              <div className="prj-status-radios">
                <label className="prj-radio-label">
                  <Radio
                    name="projectStatus"
                    value="active"
                    checked={status === "active"}
                    onChange={() => onStatusChange("active")}
                  />
                  <span
                    className="prj-status-dot prj-status-dot--active"
                    aria-hidden="true"
                  />
                  <span>{copy.statusLabels.active}</span>
                </label>
                <label className="prj-radio-label">
                  <Radio
                    name="projectStatus"
                    value="archived"
                    checked={status === "archived"}
                    onChange={() => onStatusChange("archived")}
                  />
                  <span
                    className="prj-status-dot prj-status-dot--archived"
                    aria-hidden="true"
                  />
                  <span>{copy.statusLabels.archived}</span>
                </label>
              </div>
            </fieldset>
          ) : (
            <div className="prj-field">
              <span className="prj-field-label">{b.statusLabel}</span>
              <span
                className="prj-radio-label prj-radio-label--static"
                data-status={status}
              >
                <span
                  className={`prj-status-dot prj-status-dot--${status}`}
                  aria-hidden="true"
                />
                <span>{copy.statusLabels[status]}</span>
              </span>
            </div>
          )
        ) : null}
      </Card>
    </div>
  );
}

export interface MembersTabPaneProps {
  members: ProjectMemberDraft[];
  candidates: ProjectMemberCandidate[];
  canManage: boolean;
  busy: boolean;
  copy: ProjectsCopy;
  onChange: (next: ProjectMemberDraft[]) => void;
}

export function MembersTabPane({
  members,
  candidates,
  canManage,
  busy,
  copy,
  onChange,
}: MembersTabPaneProps) {
  const mCopy = copy.drawer.members;
  const [pickText, setPickText] = useState("");
  const [role, setRole] = useState<string>(SYSTEM_ROLES[1]);
  const [localError, setLocalError] = useState<string | null>(null);

  const ownerCount = members.filter((m) => m.owner).length;
  const existingNames = useMemo(
    () => new Set(members.map((m) => m.name)),
    [members],
  );
  const availableCandidates = useMemo(
    () => candidates.filter((c) => !existingNames.has(c.displayName)),
    [candidates, existingNames],
  );

  const addMember = () => {
    // WHTEST-726：只能添加平台里真实存在的用户，匹配不上就报错、不再落「只有名字」的草稿行。
    const pick = resolveMemberPick(pickText, candidates);
    if (pick.kind === "empty") return;
    if (pick.kind === "not-found") {
      setLocalError(mCopy.notFound);
      return;
    }
    if (pick.kind === "ambiguous") {
      setLocalError(mCopy.ambiguous);
      return;
    }
    if (
      members.some(
        (item) =>
          item.name === pick.name || (!!pick.id && item.userId === pick.id),
      )
    ) {
      setLocalError(mCopy.alreadyAdded);
      return;
    }
    const next: ProjectMemberDraft[] = [
      ...members,
      {
        name: pick.name,
        userId: pick.id,
        systemRole: role,
        owner: members.length === 0,
      },
    ];
    onChange(next);
    setPickText("");
    setLocalError(null);
  };

  const setOwner = (targetName: string) => {
    onChange(
      members.map((item) => ({ ...item, owner: item.name === targetName })),
    );
  };

  const setMemberRole = (targetName: string, nextRole: string) => {
    onChange(
      members.map((item) =>
        item.name === targetName ? { ...item, systemRole: nextRole } : item,
      ),
    );
  };

  const removeMember = (targetName: string) => {
    const remaining = members.filter((item) => item.name !== targetName);
    if (remaining.length > 0 && !remaining.some((item) => item.owner)) {
      remaining[0] = { ...remaining[0], owner: true };
    }
    onChange(remaining);
  };

  return (
    <div className="prj-pane-stack" data-onboarding="project-members-pane">
      <Card className="prj-section-card">
        <div className="prj-members-head">
          <span className="prj-members-count">
            {mCopy.countSummary(members.length, ownerCount)}
          </span>
        </div>

        {members.length === 0 ? (
          <div className="prj-empty-box">{mCopy.empty}</div>
        ) : (
          <div className="prj-members-list">
            {members.map((member) => {
              const blockedOwner = member.owner && members.length > 1;
              const blockedLast = members.length <= 1;
              const roleValue = SYSTEM_ROLES.includes(member.systemRole)
                ? member.systemRole
                : SYSTEM_ROLES[1];
              return (
                <div className="prj-member-row" key={member.name}>
                  <UserAvatar
                    avatarUrl={member.avatarUrl}
                    avatarSeed={member.avatarSeed}
                    userId={member.userId}
                    displayName={member.name}
                    role={member.systemRole}
                    size="sm"
                  />
                  <span className="prj-member-name" title={member.name}>
                    {member.name}
                  </span>
                  <div className="prj-member-role-select">
                    <Select
                      className="select"
                      value={roleValue}
                      disabled={!canManage || busy}
                      aria-label={mCopy.roleLabel}
                      onChange={(value) => setMemberRole(member.name, value)}
                    >
                      {SYSTEM_ROLES.map((r) => (
                        <Select.Option key={r} value={r}>
                          {copy.roleLabels[r] ?? r}
                        </Select.Option>
                      ))}
                    </Select>
                  </div>
                  {member.owner ? (
                    <Tag color="processing" className="tag tag--accent">
                      {mCopy.ownerTag}
                    </Tag>
                  ) : canManage ? (
                    <Button
                      className="btn btn-sm btn-ghost"
                      htmlType="button"
                      disabled={busy}
                      onClick={() => setOwner(member.name)}
                      type="text"
                      size="small"
                    >
                      {mCopy.setOwner}
                    </Button>
                  ) : null}
                  {canManage ? (
                    <Button
                      className="btn btn-sm btn-ghost"
                      htmlType="button"
                      disabled={busy || blockedOwner || blockedLast}
                      title={
                        blockedLast
                          ? mCopy.removeBlockedLast
                          : blockedOwner
                            ? mCopy.removeBlockedOwner
                            : mCopy.remove
                      }
                      onClick={() => removeMember(member.name)}
                      type="text"
                      size="small"
                    >
                      {mCopy.remove}
                    </Button>
                  ) : null}
                </div>
              );
            })}
          </div>
        )}
      </Card>

      {canManage ? (
        <Card className="prj-section-card prj-member-add-card">
          <div className="prj-member-add">
            <AutoComplete
              className="input"
              value={pickText}
              disabled={busy}
              placeholder={mCopy.pickPlaceholder}
              aria-label={mCopy.searchLabel}
              options={availableCandidates.map((candidate) => ({
                key: candidate.id || candidate.displayName,
                value: memberPickLabel(candidate),
              }))}
              filterOption={(inputValue, option) =>
                String(option?.value ?? "")
                  .toLowerCase()
                  .includes(inputValue.trim().toLowerCase())
              }
              onChange={(value) => {
                setPickText(value);
                if (localError) setLocalError(null);
              }}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  addMember();
                }
              }}
            />
            <Select
              className="select"
              value={role}
              disabled={busy}
              aria-label={mCopy.roleLabel}
              onChange={(value) => setRole(value)}
            >
              {SYSTEM_ROLES.map((r) => (
                <Select.Option key={r} value={r}>
                  {copy.roleLabels[r] ?? r}
                </Select.Option>
              ))}
            </Select>
            <Button
              className="btn btn-primary"
              htmlType="button"
              disabled={busy || !pickText.trim()}
              onClick={addMember}
              type="primary"
            >
              {mCopy.addBtn}
            </Button>
          </div>
          {localError ? (
            <div
              className="callout callout--danger prj-drawer-error"
              role="status"
            >
              {localError}
            </div>
          ) : null}
        </Card>
      ) : (
        <p className="prj-policy-note">{copy.drawer.readonlyMembersHint}</p>
      )}
    </div>
  );
}

export interface PolicyPaneSharedProps {
  policy: ProjectPolicy;
  options: ProjectPolicyOptions | null;
  canEdit: boolean;
  busy: boolean;
  copy: ProjectsCopy;
  onChange: (next: ProjectPolicy) => void;
}

export function ToolsTabPane({
  policy,
  options,
  canEdit,
  busy,
  copy,
  onChange,
}: PolicyPaneSharedProps) {
  const tCopy = copy.drawer.tools;
  const [mcpQuery, setMcpQuery] = useState("");
  const [skillQuery, setSkillQuery] = useState("");
  const disabled = !canEdit || busy;

  const mcpServers = options?.mcpServers ?? [];
  const platformTools = options?.platformTools ?? [];
  const skills = options?.skills ?? [];

  const filteredServers = useMemo(() => {
    const q = mcpQuery.trim().toLowerCase();
    if (!q) return mcpServers;
    return mcpServers.filter(
      (srv) =>
        srv.name.toLowerCase().includes(q) || srv.id.toLowerCase().includes(q),
    );
  }, [mcpServers, mcpQuery]);

  const filteredSkills = useMemo(() => {
    const q = skillQuery.trim().toLowerCase();
    if (!q) return skills;
    return skills.filter(
      (sk) =>
        sk.name.toLowerCase().includes(q) ||
        sk.id.toLowerCase().includes(q) ||
        sk.categoryLabel.toLowerCase().includes(q),
    );
  }, [skills, skillQuery]);

  const setMcpMode = (mode: "all" | "custom") => {
    onChange({ ...policy, mcp: { ...policy.mcp, mode } });
  };

  const setServerRule = (sid: string, rule: ProjectMcpServerRule) => {
    onChange({
      ...policy,
      mcp: {
        ...policy.mcp,
        serverRules: { ...policy.mcp.serverRules, [sid]: rule },
      },
    });
  };

  const toggleServerEnabled = (sid: string, checked: boolean) => {
    const current = policy.mcp.serverRules[sid] ?? {
      enabled: false,
      toolMode: "all" as const,
      allowedTools: [],
    };
    setServerRule(sid, { ...current, enabled: checked });
  };

  const setServerToolMode = (
    sid: string,
    toolMode: "all" | "allowlist",
    allToolNames: string[],
  ) => {
    const current = policy.mcp.serverRules[sid] ?? {
      enabled: true,
      toolMode: "all" as const,
      allowedTools: [],
    };
    const nextAllowed =
      toolMode === "allowlist" && current.allowedTools.length === 0
        ? [...allToolNames]
        : current.allowedTools;
    setServerRule(sid, {
      ...current,
      enabled: true,
      toolMode,
      allowedTools: nextAllowed,
    });
  };

  const toggleServerTool = (
    sid: string,
    toolName: string,
    checked: boolean,
  ) => {
    const current = policy.mcp.serverRules[sid] ?? {
      enabled: true,
      toolMode: "allowlist" as const,
      allowedTools: [],
    };
    const next = checked
      ? Array.from(new Set([...current.allowedTools, toolName]))
      : current.allowedTools.filter((item) => item !== toolName);
    setServerRule(sid, {
      ...current,
      enabled: true,
      toolMode: "allowlist",
      allowedTools: next,
    });
  };

  const setPlatformToolMode = (
    platformToolMode: "all" | "allowlist" | "none",
  ) => {
    const nextAllowed =
      platformToolMode === "allowlist" &&
      policy.mcp.allowedPlatformTools.length === 0
        ? platformTools.map((t) => t.name)
        : policy.mcp.allowedPlatformTools;
    onChange({
      ...policy,
      mcp: {
        ...policy.mcp,
        platformToolMode,
        allowedPlatformTools: nextAllowed,
      },
    });
  };

  const togglePlatformTool = (toolName: string, checked: boolean) => {
    const next = checked
      ? Array.from(new Set([...policy.mcp.allowedPlatformTools, toolName]))
      : policy.mcp.allowedPlatformTools.filter((item) => item !== toolName);
    onChange({
      ...policy,
      mcp: { ...policy.mcp, allowedPlatformTools: next },
    });
  };

  const setSkillMode = (mode: "all" | "custom") => {
    onChange({ ...policy, skills: { ...policy.skills, mode } });
  };

  const toggleSkill = (sid: string, checked: boolean) => {
    const next = checked
      ? Array.from(new Set([...policy.skills.allowedSkillIds, sid]))
      : policy.skills.allowedSkillIds.filter((item) => item !== sid);
    onChange({
      ...policy,
      skills: { ...policy.skills, allowedSkillIds: next },
    });
  };

  return (
    <div className="prj-pane-stack" data-onboarding="project-tools-pane">
      <Card className="prj-policy-block prj-section-card">
        <div className="prj-policy-head">
          <h3 className="prj-policy-title">{tCopy.mcpTitle}</h3>
          <Segmented<"all" | "custom">
            className="prj-segmented"
            aria-label={tCopy.mcpModeAria}
            value={policy.mcp.mode}
            disabled={disabled}
            options={[
              { value: "all", label: tCopy.inheritAll },
              { value: "custom", label: tCopy.customAllow },
            ]}
            onChange={setMcpMode}
          />
        </div>

        {policy.mcp.mode !== "all" ? (
          <>
            {mcpServers.length > 0 ? (
              <div className="prj-subtoolbar">
                <Input
                  className="input"
                  type="search"
                  prefix={
                    <Search size={15} style={{ color: "var(--text-ph)" }} />
                  }
                  value={mcpQuery}
                  placeholder={tCopy.mcpSearchPlaceholder}
                  aria-label={tCopy.mcpSearchPlaceholder}
                  onChange={(event) => setMcpQuery(event.target.value)}
                />
              </div>
            ) : null}

            {filteredServers.length === 0 ? (
              <div className="prj-empty-box">{tCopy.mcpEmpty}</div>
            ) : (
              <div className="prj-card-list">
                {filteredServers.map((srv) => {
                  const rule = policy.mcp.serverRules[srv.id] ?? {
                    enabled: false,
                    toolMode: "all" as const,
                    allowedTools: [],
                  };
                  const allToolNames = srv.tools.map((t) => t.name);
                  return (
                    <Card className="prj-rule-card" key={srv.id}>
                      <div className="prj-rule-card-head">
                        <label className="prj-rule-check">
                          <Checkbox
                            checked={rule.enabled}
                            disabled={disabled}
                            onChange={(event) =>
                              toggleServerEnabled(srv.id, event.target.checked)
                            }
                          />
                          <span className="prj-rule-copy">
                            <span className="prj-rule-title">
                              <span>{srv.name}</span>
                              <Tag color="default" className="tag tag--outline">
                                {srv.transport}
                              </Tag>
                              {!srv.enabled ? (
                                <Tag
                                  color="default"
                                  className="tag tag--outline"
                                >
                                  {tCopy.disabledTag}
                                </Tag>
                              ) : null}
                            </span>
                            <span className="prj-rule-sub prj-mono">
                              {srv.id}
                            </span>
                          </span>
                        </label>

                        {rule.enabled ? (
                          <Segmented<"all" | "allowlist">
                            className="prj-segmented"
                            value={rule.toolMode}
                            disabled={disabled}
                            options={[
                              { value: "all", label: tCopy.allTools },
                              {
                                value: "allowlist",
                                label: tCopy.allowlistTools,
                              },
                            ]}
                            onChange={(value) =>
                              setServerToolMode(srv.id, value, allToolNames)
                            }
                          />
                        ) : null}
                      </div>

                      {rule.enabled && rule.toolMode === "allowlist" ? (
                        srv.tools.length === 0 ? (
                          <p className="prj-field-hint prj-field-hint--spaced">
                            {tCopy.noDiscoveredTools}
                          </p>
                        ) : (
                          <>
                            <div className="prj-subtoolbar prj-subtoolbar--compact">
                              <span className="prj-field-hint">
                                {tCopy.toolCount(
                                  rule.allowedTools.length,
                                  srv.tools.length,
                                )}
                              </span>
                              <div className="prj-subtoolbar-actions">
                                <Button
                                  className="btn btn-sm btn-ghost"
                                  htmlType="button"
                                  disabled={disabled}
                                  onClick={() =>
                                    setServerRule(srv.id, {
                                      enabled: true,
                                      toolMode: "allowlist",
                                      allowedTools: allToolNames,
                                    })
                                  }
                                  type="text"
                                  size="small"
                                >
                                  {tCopy.selectAll}
                                </Button>
                                <Button
                                  className="btn btn-sm btn-ghost"
                                  htmlType="button"
                                  disabled={disabled}
                                  onClick={() =>
                                    setServerRule(srv.id, {
                                      enabled: true,
                                      toolMode: "allowlist",
                                      allowedTools: [],
                                    })
                                  }
                                  type="text"
                                  size="small"
                                >
                                  {tCopy.clearAll}
                                </Button>
                              </div>
                            </div>
                            <div className="prj-tool-sublist">
                              {srv.tools.map((tool) => (
                                <label
                                  className="prj-tool-subitem"
                                  key={tool.name}
                                  title={tool.description}
                                >
                                  <Checkbox
                                    checked={rule.allowedTools.includes(
                                      tool.name,
                                    )}
                                    disabled={disabled}
                                    onChange={(event) =>
                                      toggleServerTool(
                                        srv.id,
                                        tool.name,
                                        event.target.checked,
                                      )
                                    }
                                  />
                                  <span className="prj-tool-subname">
                                    {tool.name}
                                  </span>
                                </label>
                              ))}
                            </div>
                          </>
                        )
                      ) : null}
                    </Card>
                  );
                })}
              </div>
            )}

            <div className="prj-platform-section">
              <div className="prj-policy-head prj-policy-head--compact">
                <span className="prj-rule-title">
                  {tCopy.platformToolsTitle}
                </span>
                <Segmented<"all" | "allowlist" | "none">
                  className="prj-segmented"
                  value={policy.mcp.platformToolMode}
                  disabled={disabled}
                  options={[
                    { value: "all", label: tCopy.platformModeAll },
                    { value: "allowlist", label: tCopy.platformModeAllowlist },
                    { value: "none", label: tCopy.platformModeNone },
                  ]}
                  onChange={setPlatformToolMode}
                />
              </div>
              {policy.mcp.platformToolMode === "allowlist" ? (
                platformTools.length === 0 ? (
                  <span className="prj-field-hint">
                    {tCopy.noDiscoveredTools}
                  </span>
                ) : (
                  <div className="prj-tool-sublist">
                    {platformTools.map((tool) => (
                      <label
                        className="prj-tool-subitem"
                        key={tool.name}
                        title={tool.description}
                      >
                        <Checkbox
                          checked={policy.mcp.allowedPlatformTools.includes(
                            tool.name,
                          )}
                          disabled={disabled}
                          onChange={(event) =>
                            togglePlatformTool(tool.name, event.target.checked)
                          }
                        />
                        <span className="prj-tool-subname">{tool.name}</span>
                      </label>
                    ))}
                  </div>
                )
              ) : null}
            </div>
          </>
        ) : null}
      </Card>

      <Card className="prj-policy-block prj-section-card">
        <div className="prj-policy-head">
          <h3 className="prj-policy-title">{tCopy.skillsTitle}</h3>
          <Segmented<"all" | "custom">
            className="prj-segmented"
            aria-label={tCopy.skillModeAria}
            value={policy.skills.mode}
            disabled={disabled}
            options={[
              { value: "all", label: tCopy.inheritAll },
              { value: "custom", label: tCopy.customAllow },
            ]}
            onChange={setSkillMode}
          />
        </div>

        {policy.skills.mode !== "all" ? (
          <>
            {skills.length > 0 ? (
              <div className="prj-subtoolbar">
                <Input
                  className="input"
                  type="search"
                  prefix={
                    <Search size={15} style={{ color: "var(--text-ph)" }} />
                  }
                  value={skillQuery}
                  placeholder={tCopy.skillSearchPlaceholder}
                  aria-label={tCopy.skillSearchPlaceholder}
                  onChange={(event) => setSkillQuery(event.target.value)}
                />
                <div className="prj-subtoolbar-actions">
                  <Button
                    className="btn btn-sm btn-ghost"
                    htmlType="button"
                    disabled={disabled || filteredSkills.length === 0}
                    onClick={() => {
                      const nextIds = skillQuery.trim()
                        ? Array.from(
                            new Set([
                              ...policy.skills.allowedSkillIds,
                              ...filteredSkills.map((s) => s.id),
                            ]),
                          )
                        : filteredSkills.map((s) => s.id);
                      onChange({
                        ...policy,
                        skills: { ...policy.skills, allowedSkillIds: nextIds },
                      });
                    }}
                    type="text"
                    size="small"
                  >
                    {tCopy.selectAll}
                  </Button>
                  <Button
                    className="btn btn-sm btn-ghost"
                    htmlType="button"
                    disabled={disabled || filteredSkills.length === 0}
                    onClick={() => {
                      const visibleIds = new Set(
                        filteredSkills.map((s) => s.id),
                      );
                      const nextIds = skillQuery.trim()
                        ? policy.skills.allowedSkillIds.filter(
                            (id) => !visibleIds.has(id),
                          )
                        : [];
                      onChange({
                        ...policy,
                        skills: { ...policy.skills, allowedSkillIds: nextIds },
                      });
                    }}
                    type="text"
                    size="small"
                  >
                    {tCopy.clearAll}
                  </Button>
                </div>
              </div>
            ) : null}

            {filteredSkills.length === 0 ? (
              <div className="prj-empty-box">{tCopy.skillsEmpty}</div>
            ) : (
              <div className="prj-card-list">
                {filteredSkills.map((sk) => (
                  <Card className="prj-rule-card" key={sk.id}>
                    <label className="prj-rule-check">
                      <Checkbox
                        checked={policy.skills.allowedSkillIds.includes(sk.id)}
                        disabled={disabled}
                        onChange={(event) =>
                          toggleSkill(sk.id, event.target.checked)
                        }
                      />
                      <span className="prj-rule-copy">
                        <span className="prj-rule-title">
                          <span>{sk.name}</span>
                          {sk.categoryLabel ? (
                            <Tag color="default" className="tag tag--outline">
                              {sk.categoryLabel}
                            </Tag>
                          ) : null}
                          {!sk.enabled ? (
                            <Tag color="default" className="tag tag--outline">
                              {tCopy.disabledTag}
                            </Tag>
                          ) : null}
                        </span>
                        <span className="prj-rule-sub">
                          <span className="prj-mono">{sk.id}</span>
                          {sk.description ? ` · ${sk.description}` : ""}
                        </span>
                      </span>
                    </label>
                  </Card>
                ))}
              </div>
            )}
          </>
        ) : null}
      </Card>
    </div>
  );
}

export function PluginsTabPane({
  policy,
  options,
  canEdit,
  busy,
  copy,
  onChange,
}: PolicyPaneSharedProps) {
  const pCopy = copy.drawer.plugins;
  const { language } = useTheme();
  const [query, setQuery] = useState("");
  const disabled = !canEdit || busy;
  const optionsReady = options !== null;
  // WHTEST-1361: 项目插件授权去掉『继承平台插件』口径——平台 / 项目插件一律按显式授权展示与生效。
  // WHTEST-1477: 平台层已停用的插件不在项目管理 / 项目策略里展示——停用插件在服务端本就
  // 不可调用（插件未启用即 404），配置界面上给它勾选授权只会造成「授权了却不生效」的误解。
  const plugins = useMemo(
    () => (options?.plugins ?? []).filter((plugin) => plugin.enabled),
    [options?.plugins],
  );

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return plugins;
    return plugins.filter(
      (p) =>
        p.name.toLowerCase().includes(q) ||
        p.nameEn.toLowerCase().includes(q) ||
        p.id.toLowerCase().includes(q),
    );
  }, [plugins, query]);

  const selectedCount = useMemo(
    () =>
      plugins.filter((p) => Boolean(policy.plugins.pluginRules[p.id]?.enabled))
        .length,
    [plugins, policy.plugins.pluginRules],
  );

  // WHTEST-1470: 插件权限收口为「勾选启用/禁用」——读写档位已从界面移除，授权一律按 full 提交。
  const setPluginRule = (pid: string, enabled: boolean) => {
    onChange({
      ...policy,
      plugins: {
        ...policy.plugins,
        pluginRules: {
          ...policy.plugins.pluginRules,
          [pid]: { enabled, access: "full" },
        },
      },
    });
  };

  const setAllFiltered = (enabled: boolean) => {
    const nextRules = { ...policy.plugins.pluginRules };
    for (const plugin of filtered) {
      nextRules[plugin.id] = { enabled, access: "full" };
    }
    onChange({
      ...policy,
      plugins: {
        ...policy.plugins,
        pluginRules: nextRules,
      },
    });
  };

  return (
    <div className="prj-pane-stack" data-onboarding="project-plugins-pane">
      <Card className="prj-policy-block prj-section-card">
        <p className="prj-policy-note">
          {pCopy.note}
          {plugins.length > 0
            ? ` · ${pCopy.countSummary(selectedCount, plugins.length)}`
            : ""}
        </p>

        {plugins.length > 0 ? (
          <div className="prj-subtoolbar">
            <Input
              className="input"
              type="search"
              prefix={<Search size={15} style={{ color: "var(--text-ph)" }} />}
              value={query}
              placeholder={pCopy.searchPlaceholder}
              aria-label={pCopy.searchPlaceholder}
              onChange={(event) => setQuery(event.target.value)}
            />
            <div className="prj-subtoolbar-actions">
              <Button
                className="btn btn-sm btn-ghost"
                htmlType="button"
                disabled={disabled || filtered.length === 0}
                onClick={() => setAllFiltered(true)}
                type="text"
                size="small"
              >
                {pCopy.selectAll}
              </Button>
              <Button
                className="btn btn-sm btn-ghost"
                htmlType="button"
                disabled={disabled || filtered.length === 0}
                onClick={() => setAllFiltered(false)}
                type="text"
                size="small"
              >
                {pCopy.clearAll}
              </Button>
            </div>
          </div>
        ) : null}

        {!optionsReady ? null : filtered.length === 0 ? (
          <div className="prj-empty-box">{pCopy.customEmpty}</div>
        ) : (
          <div className="prj-card-list prj-plugin-list">
            {filtered.map((plugin) => {
              const rule = policy.plugins.pluginRules[plugin.id] ?? {
                enabled: false,
                access: "full" as const,
              };
              // 内置插件清单自带英文名 / 描述：英文界面优先显示（WHTEST-2580），缺省回中文名。
              const displayName =
                language === "en" && plugin.nameEn ? plugin.nameEn : plugin.name;
              const displayDesc =
                language === "en" && plugin.descriptionEn
                  ? plugin.descriptionEn
                  : plugin.description;
              return (
                <Card className="prj-rule-card" key={plugin.id}>
                  <div className="prj-rule-card-head">
                    <label className="prj-rule-check">
                      <Checkbox
                        checked={rule.enabled}
                        disabled={disabled}
                        onChange={(event) =>
                          setPluginRule(plugin.id, event.target.checked)
                        }
                      />
                      <span className="prj-rule-copy">
                        <span className="prj-rule-title">
                          <span>{displayName}</span>
                          <Tag color="default" className="tag tag--outline">
                            {plugin.scope === "project"
                              ? pCopy.scopeProjectTag
                              : pCopy.scopePlatformTag}
                          </Tag>
                          {plugin.version ? (
                            <Tag color="default" className="tag tag--outline">
                              v{plugin.version}
                            </Tag>
                          ) : null}
                          {!plugin.enabled ? (
                            <Tag color="default" className="tag tag--outline">
                              {copy.drawer.tools.disabledTag}
                            </Tag>
                          ) : null}
                        </span>
                        <span className="prj-rule-sub">
                          <span className="prj-mono">{plugin.id}</span>
                          {displayDesc ? (
                            <span title={displayDesc}>{` · ${displayDesc}`}</span>
                          ) : null}
                        </span>
                      </span>
                    </label>
                  </div>
                </Card>
              );
            })}
          </div>
        )}
      </Card>
    </div>
  );
}

export interface ModelsTabPaneProps extends PolicyPaneSharedProps {
  mode: "create" | "edit";
  archived?: boolean;
  projectModels?: AiModelRecord[];
  projectModelsLoading?: boolean;
  projectModelsError?: string | null;
  togglingModelId?: string | null;
  testingModelId?: string | null;
  testResultsById?: Record<
    string,
    ModelTestResult | { ok: false; message: string }
  >;
  onRetryProjectModels?: () => void;
  onAddProjectModel?: () => void;
  onEditProjectModel?: (model: AiModelRecord) => void;
  onToggleProjectModel?: (model: AiModelRecord, enabled: boolean) => void;
  onTestProjectModel?: (model: AiModelRecord) => void;
  onDeleteProjectModel?: (model: AiModelRecord) => void;
}

export function ModelsTabPane({
  mode,
  archived = false,
  policy,
  options,
  canEdit,
  busy,
  copy,
  onChange,
  projectModels = [],
  projectModelsLoading = false,
  projectModelsError = null,
  togglingModelId = null,
  testingModelId = null,
  testResultsById = {},
  onRetryProjectModels,
  onAddProjectModel,
  onEditProjectModel,
  onToggleProjectModel,
  onTestProjectModel,
  onDeleteProjectModel,
}: ModelsTabPaneProps) {
  const mCopy = copy.drawer.models;
  const disabled = !canEdit || busy;
  const customDisabled = disabled || archived;
  const platformModels = options?.models ?? [];

  const availableProjectDefaultChatModels = useMemo(
    () => projectModels.filter((m) => m.enabled && m.modelType !== "embedding"),
    [projectModels],
  );

  // WHTEST-1321: 项目默认对话模型的选项要能分清供应商——同名模型可挂在不同服务商下并存。
  const availablePlatformDefaultChatModels = useMemo(
    () =>
      platformModels.filter(
        (m) =>
          m.enabled &&
          m.modelType !== "embedding" &&
          (policy.models.mode === "all" ||
            policy.models.allowedModelIds.includes(m.id)),
      ),
    [platformModels, policy.models.mode, policy.models.allowedModelIds],
  );

  // 勾选集合用 Set：服务商分组树的二级行按 id 查 O(1)，避免每行 includes 扫全量清单。
  const allowedModelIdSet = useMemo(
    () => new Set(policy.models.allowedModelIds),
    [policy.models.allowedModelIds],
  );
  const staleDisabledDefaultModel = useMemo(() => {
    const defId = policy.models.defaultModelId;
    if (!defId) return null;
    if (
      availableProjectDefaultChatModels.some((m) => m.id === defId) ||
      availablePlatformDefaultChatModels.some((m) => m.id === defId)
    ) {
      return null;
    }
    return (
      projectModels.find((m) => m.id === defId && !m.enabled) ??
      platformModels.find((m) => m.id === defId && !m.enabled) ??
      null
    );
  }, [
    policy.models.defaultModelId,
    availableProjectDefaultChatModels,
    availablePlatformDefaultChatModels,
    projectModels,
    platformModels,
  ]);

  // WHTEST-1321: 默认对话模型改两级选择——一级先选供应商（含「跟随平台默认」与项目私有分组），
  // 二级再选该来源下已启用的对话模型；分组规则与模型配置页同口径（providerId 优先）。
  const defaultModelOptions = useMemo(
    () =>
      buildDefaultModelCascaderOptions({
        followGlobalLabel: mCopy.followGlobalDefault,
        projectGroupLabel: mCopy.defaultOptGroupProject,
        unassignedLabel: mCopy.unassignedProvider,
        projectModels: availableProjectDefaultChatModels,
        platformModels: availablePlatformDefaultChatModels,
        staleDisabledModel: staleDisabledDefaultModel,
        disabledSuffix: copy.drawer.tools.disabledTag,
      }),
    [
      mCopy.followGlobalDefault,
      mCopy.defaultOptGroupProject,
      mCopy.unassignedProvider,
      availableProjectDefaultChatModels,
      availablePlatformDefaultChatModels,
      staleDisabledDefaultModel,
      copy.drawer.tools.disabledTag,
    ],
  );

  const setModelMode = (nextMode: "all" | "custom") => {
    const allowed = policy.models.allowedModelIds;
    let defaultModelId = policy.models.defaultModelId;
    const isProjectDefault = availableProjectDefaultChatModels.some(
      (m) => m.id === defaultModelId,
    );
    if (
      nextMode === "custom" &&
      defaultModelId &&
      !isProjectDefault &&
      !allowed.includes(defaultModelId)
    ) {
      defaultModelId = "";
    }
    onChange({
      ...policy,
      models: { ...policy.models, mode: nextMode, defaultModelId },
    });
  };

  const toggleModel = (mid: string, checked: boolean) => {
    const allowedModelIds = checked
      ? Array.from(new Set([...policy.models.allowedModelIds, mid]))
      : policy.models.allowedModelIds.filter((item) => item !== mid);
    const defaultModelId =
      !checked && policy.models.defaultModelId === mid
        ? ""
        : policy.models.defaultModelId;
    onChange({
      ...policy,
      models: { ...policy.models, allowedModelIds, defaultModelId },
    });
  };

  return (
    <div className="prj-pane-stack" data-onboarding="project-models-pane">
      <Card className="prj-policy-block prj-section-card">
        <div className="prj-policy-head">
          <div className="prj-policy-title-group">
            <h3 className="prj-policy-title">{mCopy.customTitle}</h3>
            {mode === "edit" && projectModels.length > 0 ? (
              <Tag color="default" className="tag tag--outline">
                {projectModels.length}
              </Tag>
            ) : null}
          </div>
          {mode === "edit" && canEdit ? (
            <Button
              className="btn btn-sm btn-primary"
              htmlType="button"
              disabled={customDisabled}
              onClick={onAddProjectModel}
              type="primary"
              size="small"
            >
              + {mCopy.addProviderBtn}
            </Button>
          ) : null}
        </div>

        {mode === "create" ? (
          <div className="prj-empty-box">{mCopy.customCreateHint}</div>
        ) : (
          <>
            {archived ? (
              <p className="prj-policy-note">{mCopy.archivedHint}</p>
            ) : null}
            {projectModelsError ? (
              <div
                className="callout callout--danger prj-options-banner"
                role="alert"
              >
                <span>{projectModelsError || mCopy.loadFailed}</span>
                {onRetryProjectModels ? (
                  <Button
                    className="btn btn-sm"
                    htmlType="button"
                    onClick={onRetryProjectModels}
                    size="small"
                  >
                    {copy.retry}
                  </Button>
                ) : null}
              </div>
            ) : null}
            {projectModelsLoading && projectModels.length === 0 ? (
              <div className="prj-policy-note">
                {copy.drawer.optionsLoading}
              </div>
            ) : projectModels.length === 0 ? (
              <div className="prj-empty-box">{mCopy.customSectionEmpty}</div>
            ) : (
              <div className="prj-card-list">
                {projectModels.map((model) => {
                  const isToggling = togglingModelId === model.id;
                  const isTesting = testingModelId === model.id;
                  const testOutcome = testResultsById[model.id];
                  return (
                    <div
                      className={
                        model.enabled
                          ? "prj-rule-card prj-custom-model-card"
                          : "prj-rule-card prj-custom-model-card is-disabled"
                      }
                      key={model.id}
                    >
                      <div className="prj-rule-card-head prj-custom-model-head">
                        <div className="prj-rule-copy">
                          <span className="prj-rule-title">
                            <span>{model.name}</span>
                            <Tag color="processing" className="tag tag--accent">
                              {mCopy.projectPrivateTag}
                            </Tag>
                            <Tag color="default" className="tag tag--outline">
                              {model.modelType === "embedding"
                                ? mCopy.embeddingTag
                                : mCopy.chatTag}
                            </Tag>
                            {model.undecryptable ? (
                              <Tag color="error" className="tag tag--danger">
                                {mCopy.undecryptableTag}
                              </Tag>
                            ) : null}
                          </span>
                          <span className="prj-rule-sub">
                            {model.provider} ·{" "}
                            <span className="prj-mono">{model.modelId}</span>
                            {" · "}
                            {model.hasApiKey
                              ? mCopy.keyConfigured(
                                  model.apiKeyMasked || "****",
                                )
                              : mCopy.keyUnconfigured}
                          </span>
                        </div>

                        {canEdit ? (
                          <div className="prj-custom-model-actions">
                            <Switch
                              className="prj-switch"
                              checked={model.enabled}
                              aria-label={mCopy.enabledToggleAria(model.name)}
                              title={mCopy.enabledToggleAria(model.name)}
                              disabled={customDisabled || isToggling}
                              size="small"
                              onChange={(checked) =>
                                onToggleProjectModel?.(model, checked)
                              }
                            />
                            <Button
                              className="btn btn-sm btn-ghost"
                              htmlType="button"
                              disabled={disabled || isTesting}
                              onClick={() => onTestProjectModel?.(model)}
                              type="text"
                              size="small"
                            >
                              {isTesting ? mCopy.testingBtn : mCopy.testBtn}
                            </Button>
                            <Button
                              className="btn btn-sm btn-ghost"
                              htmlType="button"
                              disabled={customDisabled}
                              onClick={() => onEditProjectModel?.(model)}
                              type="text"
                              size="small"
                            >
                              {mCopy.editBtn}
                            </Button>
                            <Button
                              className="btn btn-sm btn-ghost prj-btn-danger-text"
                              htmlType="button"
                              disabled={customDisabled}
                              onClick={() => onDeleteProjectModel?.(model)}
                              type="text"
                              danger
                              size="small"
                            >
                              {mCopy.deleteBtn}
                            </Button>
                          </div>
                        ) : (
                          <Tag color="default" className="tag tag--outline">
                            {model.enabled
                              ? copy.drawer.tools.enabledTag
                              : copy.drawer.tools.disabledTag}
                          </Tag>
                        )}
                      </div>

                      {testOutcome ? (
                        <div
                          className={
                            testOutcome.ok
                              ? "prj-custom-model-status is-ok"
                              : "prj-custom-model-status is-error"
                          }
                          role="status"
                          aria-live="polite"
                        >
                          {testOutcome.message}
                        </div>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            )}
          </>
        )}
      </Card>

      <Card className="prj-policy-block prj-section-card">
        <div className="prj-policy-head">
          <h3 className="prj-policy-title">{mCopy.title}</h3>
          <Segmented<"all" | "custom">
            className="prj-segmented"
            aria-label={mCopy.modeAria}
            value={policy.models.mode}
            disabled={disabled}
            options={[
              { value: "all", label: mCopy.inheritAll },
              { value: "custom", label: mCopy.customAllow },
            ]}
            onChange={setModelMode}
          />
        </div>

        {policy.models.mode === "all" ? null : platformModels.length === 0 ? (
          <div className="prj-empty-box">{mCopy.customEmpty}</div>
        ) : (
          <>
            <div className="prj-subtoolbar">
              <span className="prj-field-hint">
                {copy.drawer.tools.toolCount(
                  policy.models.allowedModelIds.length,
                  platformModels.length,
                )}
              </span>
              <div className="prj-subtoolbar-actions">
                <Button
                  className="btn btn-sm btn-ghost"
                  htmlType="button"
                  disabled={disabled}
                  onClick={() =>
                    onChange({
                      ...policy,
                      models: {
                        ...policy.models,
                        allowedModelIds: platformModels.map((m) => m.id),
                      },
                    })
                  }
                  type="text"
                  size="small"
                >
                  {copy.drawer.tools.selectAll}
                </Button>
                <Button
                  className="btn btn-sm btn-ghost"
                  htmlType="button"
                  disabled={disabled}
                  onClick={() => {
                    const keepProjectDefault =
                      availableProjectDefaultChatModels.some(
                        (m) => m.id === policy.models.defaultModelId,
                      );
                    onChange({
                      ...policy,
                      models: {
                        ...policy.models,
                        allowedModelIds: [],
                        defaultModelId: keepProjectDefault
                          ? policy.models.defaultModelId
                          : "",
                      },
                    });
                  }}
                  type="text"
                  size="small"
                >
                  {copy.drawer.tools.clearAll}
                </Button>
              </div>
            </div>
            {/* WHTEST-1264：与模型配置页同款——一级服务商（可展开），二级是该服务商下可勾选的模型行。 */}
            <ProviderModelCheckTree
              models={platformModels}
              selectedIds={allowedModelIdSet}
              disabled={disabled}
              onToggle={toggleModel}
            />
          </>
        )}
      </Card>

      <Card className="prj-section-card">
        <div className="prj-field">
          <span className="prj-field-label" id="prj-default-model-label">
            {mCopy.defaultModelLabel}
          </span>
          <Cascader
            className="select"
            aria-labelledby="prj-default-model-label"
            value={defaultModelCascaderValue(
              defaultModelOptions,
              policy.models.defaultModelId,
            )}
            options={defaultModelOptions}
            disabled={disabled}
            changeOnSelect={false}
            displayRender={(labels) => labels[labels.length - 1] ?? ""}
            onChange={(values) =>
              onChange({
                ...policy,
                models: {
                  ...policy.models,
                  defaultModelId: defaultModelIdFromCascaderValue(values),
                },
              })
            }
          />
        </div>
      </Card>
    </div>
  );
}

export interface OutboundTabPaneProps {
  policy: ProjectPolicy;
  canEdit: boolean;
  busy: boolean;
  copy: ProjectsCopy;
  onChange: (next: ProjectPolicy) => void;
}

/** 出网目标白名单（WHTEST-826）：条目为 IP / CIDR / 主机名；空清单 = 插件出网全部拒绝。 */
export function OutboundTabPane({
  policy,
  canEdit,
  busy,
  copy,
  onChange,
}: OutboundTabPaneProps) {
  const disabled = !canEdit || busy;
  const oCopy = copy.drawer.outbound;
  const targets = policy.outbound.allowedTargets;
  const [draft, setDraft] = useState("");
  const [invalid, setInvalid] = useState(false);

  const addTarget = () => {
    const text = draft.trim();
    if (!text) {
      return;
    }
    if (!isValidOutboundTarget(text)) {
      setInvalid(true);
      return;
    }
    setInvalid(false);
    setDraft("");
    if (targets.includes(text)) {
      return;
    }
    onChange({
      ...policy,
      outbound: { allowedTargets: [...targets, text] },
    });
  };

  const removeTarget = (target: string) => {
    onChange({
      ...policy,
      outbound: { allowedTargets: targets.filter((item) => item !== target) },
    });
  };

  return (
    <div className="prj-pane-stack" data-onboarding="project-outbound-pane">
      <Card className="prj-policy-block prj-section-card">
        <p className="prj-field-hint prj-field-hint--spaced">{oCopy.hint}</p>
        <p className="prj-field-hint prj-field-hint--spaced">
          {oCopy.emptyWhitelistNote}
        </p>

        <div className="prj-subtoolbar prj-subtoolbar--outbound">
          <Input
            className="input"
            type="text"
            value={draft}
            placeholder={oCopy.inputPlaceholder}
            aria-label={oCopy.inputAria}
            disabled={disabled}
            onChange={(event) => {
              setDraft(event.target.value);
              setInvalid(false);
            }}
            onKeyDown={(event) => {
              // 组词态回车是选词不是提交（与上方成员输入框同一守卫）。
              if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                event.preventDefault();
                addTarget();
              }
            }}
          />
          <div className="prj-subtoolbar-actions">
            <Button
              className="btn btn-sm btn-ghost"
              htmlType="button"
              disabled={disabled || !draft.trim()}
              onClick={addTarget}
              type="text"
              size="small"
            >
              {oCopy.addBtn}
            </Button>
          </div>
        </div>
        {invalid ? (
          <p className="prj-field-hint">{oCopy.invalidEntry}</p>
        ) : null}

        {targets.length === 0 ? (
          <div className="prj-empty-box">{oCopy.empty}</div>
        ) : (
          <div className="prj-card-list">
            {targets.map((target) => (
              <Card className="prj-rule-card cwbmd-card" key={target}>
                <span className="prj-rule-copy">
                  <span className="prj-rule-title">
                    <span className="prj-mono">{target}</span>
                  </span>
                </span>
                <Button
                  className="btn btn-sm btn-ghost"
                  htmlType="button"
                  disabled={disabled}
                  aria-label={oCopy.removeAria(target)}
                  onClick={() => removeTarget(target)}
                  type="text"
                  size="small"
                >
                  ✕
                </Button>
              </Card>
            ))}
          </div>
        )}
      </Card>
    </div>
  );
}
