from __future__ import annotations

from typing import Any, BinaryIO, Literal, Protocol, runtime_checkable

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from .auth import DEFAULT_ADMIN_DISPLAY_NAME


class ServiceError(Exception):
    """Standard domain service error (CONTRACTS-v1 C3)."""

    def __init__(self, code: str, message: str, data: dict[str, Any] | None = None, http_status: int = 400):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data or {}
        self.http_status = http_status

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data:
            payload["data"] = self.data
        return payload


class Page[T](BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[T] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = Field(
        default=20,
        validation_alias=AliasChoices("page_size", "pageSize"),
        serialization_alias="pageSize",
    )


class Principal(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    user_id: str = Field(validation_alias=AliasChoices("user_id", "userId"), serialization_alias="userId")
    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    display_name: str = Field(
        default="",
        validation_alias=AliasChoices("display_name", "displayName"),
        serialization_alias="displayName",
    )
    roles: list[str] = Field(default_factory=list)
    permissions: list[str] = Field(default_factory=list)
    data_scope: dict[str, Any] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("data_scope", "dataScope"),
        serialization_alias="dataScope",
    )


class ProjectMember(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str
    user_id: str = Field(
        default="",
        validation_alias=AliasChoices("user_id", "userId"),
        serialization_alias="userId",
    )
    system_role: str = Field(
        default="测试工程师",
        validation_alias=AliasChoices("system_role", "systemRole"),
        serialization_alias="systemRole",
    )
    owner: bool = False
    avatar_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("avatar_url", "avatarUrl"),
        serialization_alias="avatarUrl",
    )
    avatar_seed: str = Field(
        default="",
        validation_alias=AliasChoices("avatar_seed", "avatarSeed"),
        serialization_alias="avatarSeed",
    )


class ProjectMemberAddRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str
    user_id: str = Field(
        default="",
        validation_alias=AliasChoices("user_id", "userId"),
        serialization_alias="userId",
    )
    system_role: str = Field(
        default="测试工程师",
        validation_alias=AliasChoices("system_role", "systemRole"),
        serialization_alias="systemRole",
    )
    owner: bool = False


class ProjectMembersReplaceRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[ProjectMemberAddRequest] = Field(default_factory=list)


class ProjectMcpServerRule(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    enabled: bool = True
    tool_mode: Literal["all", "allowlist"] = Field(
        default="all",
        validation_alias=AliasChoices("tool_mode", "toolMode"),
        serialization_alias="toolMode",
    )
    allowed_tools: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("allowed_tools", "allowedTools"),
        serialization_alias="allowedTools",
    )


class ProjectMcpPolicy(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    mode: Literal["all", "custom"] = "all"
    server_rules: dict[str, ProjectMcpServerRule] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("server_rules", "serverRules"),
        serialization_alias="serverRules",
    )
    platform_tool_mode: Literal["all", "allowlist", "none"] = Field(
        default="all",
        validation_alias=AliasChoices("platform_tool_mode", "platformToolMode"),
        serialization_alias="platformToolMode",
    )
    allowed_platform_tools: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("allowed_platform_tools", "allowedPlatformTools"),
        serialization_alias="allowedPlatformTools",
    )


class ProjectSkillPolicy(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    mode: Literal["all", "custom"] = "all"
    allowed_skill_ids: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("allowed_skill_ids", "allowedSkillIds"),
        serialization_alias="allowedSkillIds",
    )


class ProjectPluginRule(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    enabled: bool = True
    access: Literal["full", "readonly"] = "full"

    @field_validator("access", mode="before")
    @classmethod
    def _collapse_readonly_access(cls, value: Any) -> Any:
        """WHTEST-1470：读写档位已从产品口径下线——存量 readonly 规则一律收敛为 full。

        前端 normalizeProjectPolicy 同口径收敛（保存随整份回写落库）；这里在模型入口收敛，
        让存量库数据、响应体与 `plugin_access()` 判定统一按 full 放行，保留 Literal 以兼容
        旧快照与旧客户端报文的兼容解析。"""
        if value == "readonly":
            return "full"
        return value


class ProjectPluginPolicy(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    mode: Literal["all", "custom"] = "all"
    plugin_rules: dict[str, ProjectPluginRule] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("plugin_rules", "pluginRules"),
        serialization_alias="pluginRules",
    )

    def is_plugin_allowed(self, plugin_id: str, *, require_opt_in: bool = False) -> bool:
        if require_opt_in or self.mode == "custom":
            rule = self.plugin_rules.get(plugin_id)
            return bool(rule is not None and rule.enabled)
        return True

    def plugin_access(
        self,
        plugin_id: str,
        *,
        require_opt_in: bool = False,
    ) -> Literal["full", "readonly", "deny"]:
        if require_opt_in or self.mode == "custom":
            rule = self.plugin_rules.get(plugin_id)
            if rule is None or not rule.enabled:
                return "deny"
            return rule.access
        return "full"

    def fingerprint(self) -> str:
        pairs = ",".join(
            f"{pid}:{int(rule.enabled)}:{rule.access}"
            for pid, rule in sorted(self.plugin_rules.items())
        )
        if self.mode != "custom":
            return f"all:{pairs}" if pairs else "all"
        return f"custom:{pairs}"


class ProjectModelPolicy(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    mode: Literal["all", "custom"] = "all"
    allowed_model_ids: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("allowed_model_ids", "allowedModelIds"),
        serialization_alias="allowedModelIds",
    )
    default_model_id: str = Field(
        default="",
        validation_alias=AliasChoices("default_model_id", "defaultModelId"),
        serialization_alias="defaultModelId",
    )


class ProjectNodePolicy(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    allowed_node_ids: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("allowed_node_ids", "allowedNodeIds"),
        serialization_alias="allowedNodeIds",
    )

    def is_node_allowed(self, node_id: str | None) -> bool:
        clean = str(node_id or "").strip()
        return bool(clean and clean in self.allowed_node_ids)


class ProjectOutboundPolicy(BaseModel):
    """项目出网目标白名单（WHTEST-826）：插件向控制面所在机器以外发请求的目标必须命中。

    条目支持 IP 字面量、CIDR 网段与主机名（精确匹配）；**为空即全部拒绝**（fail-closed），
    命中判定在 T1 worker 的出网守卫里按宿主注入的这份清单执行，服务端只存取与注入。
    """

    model_config = ConfigDict(populate_by_name=True)

    allowed_targets: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("allowed_targets", "allowedTargets"),
        serialization_alias="allowedTargets",
    )


class ExecutionTarget(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    mode: Literal["none", "node"] = "none"
    node_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("node_id", "nodeId"),
        serialization_alias="nodeId",
    )

    @model_validator(mode="after")
    def _validate_target(self) -> ExecutionTarget:
        if self.mode == "node":
            clean = str(self.node_id or "").strip()
            if not clean:
                raise ValueError("mode='node' requires an explicit non-empty nodeId")
            self.node_id = clean
        else:
            self.node_id = None
        return self


class ProjectPolicy(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    mcp: ProjectMcpPolicy = Field(default_factory=ProjectMcpPolicy)
    skills: ProjectSkillPolicy = Field(default_factory=ProjectSkillPolicy)
    plugins: ProjectPluginPolicy = Field(default_factory=ProjectPluginPolicy)
    models: ProjectModelPolicy = Field(default_factory=ProjectModelPolicy)
    nodes: ProjectNodePolicy = Field(default_factory=ProjectNodePolicy)
    outbound: ProjectOutboundPolicy = Field(default_factory=ProjectOutboundPolicy)


class Project(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    name: str
    description: str = ""
    testing_notes: str = Field(
        default="",
        validation_alias=AliasChoices("testing_notes", "testingNotes"),
        serialization_alias="testingNotes",
    )
    status: str = "active"
    # 项目创建时间（t-1319）：只由创建路径写入一次，更新 / 归档 / 恢复不动它。存量数据没有历史
    # 创建时间可考，由持久化层回填各行的 updated_at（语义上「至少有值可排序」），默认空串。
    created_at: str = Field(
        default="",
        validation_alias=AliasChoices("created_at", "createdAt", "created"),
        serialization_alias="createdAt",
    )
    modules_count: int = Field(
        default=0,
        validation_alias=AliasChoices("modules_count", "modulesCount", "modules"),
        serialization_alias="modulesCount",
    )
    cases_count: int = Field(
        default=0,
        validation_alias=AliasChoices("cases_count", "casesCount", "cases"),
        serialization_alias="casesCount",
    )
    updated_at: str = Field(
        default="10-27 14:20",
        validation_alias=AliasChoices("updated_at", "updatedAt", "updated"),
        serialization_alias="updatedAt",
    )
    template: str = "回归模板"
    owner: str = DEFAULT_ADMIN_DISPLAY_NAME
    members_count: int = Field(
        default=0,
        validation_alias=AliasChoices("members_count", "membersCount"),
        serialization_alias="membersCount",
    )
    policy: ProjectPolicy = Field(default_factory=ProjectPolicy)


class ProjectCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str
    key: str = ""
    description: str = ""
    testing_notes: str = Field(
        default="",
        validation_alias=AliasChoices("testing_notes", "testingNotes"),
    )
    template: str = "空白项目"
    members: list[ProjectMemberAddRequest] | None = None
    policy: ProjectPolicy | None = None


class ProjectUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str | None = None
    description: str | None = None
    testing_notes: str | None = Field(
        default=None,
        validation_alias=AliasChoices("testing_notes", "testingNotes"),
    )
    status: str | None = None
    members: list[ProjectMemberAddRequest] | None = None
    policy: ProjectPolicy | None = None


class ProjectPluginRuleUpdateRequest(BaseModel):
    """增量修改单个插件的项目 opt-in 规则（WHTEST-752）：只带开关，不带整份策略。

    服务端按此刻库里的策略合并这一条规则，access 等其余字段与模型/节点/MCP 等
    其他治理域一律保留服务端现值，客户端旧快照不会整包覆盖他人并发修改。
    """

    model_config = ConfigDict(populate_by_name=True)

    enabled: bool


class ProjectFilter(BaseModel):
    status: str | None = None
    keyword: str | None = None


class Requirement(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    project_id: str = Field(validation_alias=AliasChoices("project_id", "projectId"), serialization_alias="projectId")
    title: str
    status: str = "draft"
    version: int = 1


class RequirementCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str | None = None
    project_id: str = Field(validation_alias=AliasChoices("project_id", "projectId"), serialization_alias="projectId")
    title: str
    status: str = "draft"


class RequirementFilter(BaseModel):
    status: str | None = None
    keyword: str | None = None
    page: int = 1
    page_size: int = 20


class CaseStep(BaseModel):
    action: str
    target: str = ""
    expected: str = ""


class Case(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    project_id: str = Field(validation_alias=AliasChoices("project_id", "projectId"), serialization_alias="projectId")
    requirement_id: str = Field(
        validation_alias=AliasChoices("requirement_id", "requirementId"),
        serialization_alias="requirementId",
    )
    title: str
    steps: list[CaseStep | dict[str, Any]] = Field(default_factory=list)
    version: int = 1


class CaseCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str | None = None
    project_id: str = Field(validation_alias=AliasChoices("project_id", "projectId"), serialization_alias="projectId")
    requirement_id: str = Field(
        validation_alias=AliasChoices("requirement_id", "requirementId"),
        serialization_alias="requirementId",
    )
    title: str
    steps: list[CaseStep | dict[str, Any]] = Field(default_factory=list)


class CaseUpdate(BaseModel):
    title: str | None = None
    steps: list[CaseStep | dict[str, Any]] | None = None


class Execution(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    project_id: str = Field(validation_alias=AliasChoices("project_id", "projectId"), serialization_alias="projectId")
    plan_id: str = Field(validation_alias=AliasChoices("plan_id", "planId"), serialization_alias="planId")
    executor: str = "web.playwright"
    state: str = "queue.waiting"
    runner_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("runner_id", "runnerId"),
        serialization_alias="runnerId",
    )
    created_at: str = Field(validation_alias=AliasChoices("created_at", "createdAt"), serialization_alias="createdAt")
    case_ids: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("case_ids", "caseIds"),
        serialization_alias="caseIds",
    )


class ExecutionCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str | None = None
    project_id: str = Field(validation_alias=AliasChoices("project_id", "projectId"), serialization_alias="projectId")
    plan_id: str = Field(validation_alias=AliasChoices("plan_id", "planId"), serialization_alias="planId")
    executor: str = "web.playwright"
    case_ids: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("case_ids", "caseIds"),
        serialization_alias="caseIds",
    )
    idempotency_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("idempotency_key", "idempotencyKey"),
        serialization_alias="idempotencyKey",
    )


class Defect(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    project_id: str = Field(validation_alias=AliasChoices("project_id", "projectId"), serialization_alias="projectId")
    execution_id: str = Field(
        validation_alias=AliasChoices("execution_id", "executionId"),
        serialization_alias="executionId",
    )
    title: str
    severity: str = "high"
    status: str = "open"
    version: int = 1


class DefectCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str | None = None
    project_id: str = Field(validation_alias=AliasChoices("project_id", "projectId"), serialization_alias="projectId")
    execution_id: str = Field(
        validation_alias=AliasChoices("execution_id", "executionId"),
        serialization_alias="executionId",
    )
    title: str
    severity: str = "high"
    status: str = "open"
    idempotency_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("idempotency_key", "idempotencyKey"),
        serialization_alias="idempotencyKey",
    )


class DefectFilter(BaseModel):
    status: str | None = None
    severity: str | None = None
    page: int = 1
    page_size: int = 20


class FileRef(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    filename: str
    size: int
    mime: str = "application/octet-stream"
    hash: str
    url: str | None = None


class ApprovalItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    approval_type: str = Field(
        validation_alias=AliasChoices("approval_type", "approvalType"),
        serialization_alias="approvalType",
    )
    subject: str
    requester: str
    state: str = "pending"
    decision_by: str | None = None
    reason: str = ""
    created_at: str = Field(validation_alias=AliasChoices("created_at", "createdAt"), serialization_alias="createdAt")


class AuditEventRecord(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    plugin_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("plugin_id", "pluginId"),
        serialization_alias="pluginId",
    )
    actor: str
    action: str
    resource: str = ""
    decision: str = "allow"
    reason: str = ""
    trace_id: str = Field(validation_alias=AliasChoices("trace_id", "traceId"), serialization_alias="traceId")
    ts: str


class OperationLogRecord(BaseModel):
    """操作日志条目（安全 · oplog.read）：面向用户的系统操作留痕，与审计事件互补。

    与 `AuditEventRecord` 的分工：审计是合规导向的 allow/deny 决策留痕；操作日志
    是面向运维/管理员的"谁在什么时候对什么做了什么、从哪台机器"完整记录，
    由 `CoreOperationLogService` 持有并落 `core_operation_logs` 表。
    """

    model_config = ConfigDict(populate_by_name=True)

    id: str
    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    actor: str
    actor_name: str = Field(
        default="",
        validation_alias=AliasChoices("actor_name", "actorName"),
        serialization_alias="actorName",
    )
    module: str = "platform"
    action: str
    path: str = ""
    status: str = "success"
    status_code: int | None = Field(
        default=None,
        validation_alias=AliasChoices("status_code", "statusCode"),
        serialization_alias="statusCode",
    )
    ip: str = ""
    user_agent: str = Field(
        default="",
        validation_alias=AliasChoices("user_agent", "userAgent"),
        serialization_alias="userAgent",
    )
    trace_id: str = Field(
        default="",
        validation_alias=AliasChoices("trace_id", "traceId"),
        serialization_alias="traceId",
    )
    detail: str = ""
    ts: str


@runtime_checkable
class IdentityService(Protocol):
    def current_principal(self) -> Principal: ...
    def get_project(self, id: str) -> Project: ...
    def list_projects(self, filter: ProjectFilter | None = None) -> list[Project]: ...


@runtime_checkable
class RequirementsService(Protocol):
    def get(self, id: str) -> Requirement: ...
    def list(self, project_id: str, filter: RequirementFilter | None = None) -> Page[Requirement]: ...
    def create(self, dto: RequirementCreate) -> Requirement: ...
    def update_status(self, id: str, status: str, version: int) -> Requirement: ...


@runtime_checkable
class CasesService(Protocol):
    def get(self, id: str) -> Case: ...
    def list_by_requirement(self, req_id: str) -> list[Case]: ...
    def create(self, dto: CaseCreate) -> Case: ...
    def update(self, id: str, dto: CaseUpdate, version: int) -> Case: ...


@runtime_checkable
class ExecutionService(Protocol):
    def enqueue(self, dto: ExecutionCreate) -> Execution: ...
    def cancel(self, id: str) -> None: ...
    def get(self, id: str) -> Execution: ...


@runtime_checkable
class DefectsService(Protocol):
    def create(self, dto: DefectCreate) -> Defect: ...
    def update_status(self, id: str, status: str, version: int) -> Defect: ...
    def list(self, project_id: str, filter: DefectFilter | None = None) -> Page[Defect]: ...


@runtime_checkable
class FilesService(Protocol):
    def put(self, tenant_id: str, filename: str, stream: bytes | BinaryIO, mime: str = "application/octet-stream") -> FileRef: ...
    def get_url(self, file_id: str, ttl: int = 3600) -> str: ...
    def delete(self, file_id: str) -> None: ...
