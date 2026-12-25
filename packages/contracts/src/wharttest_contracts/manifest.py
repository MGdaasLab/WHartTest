from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from .interop_schema import (
    MAX_INTEROP_CONSUMES,
    MAX_INTEROP_EXPORTS,
    PLUGIN_EXPORT_NAME_RE,
    PLUGIN_ID_INTEROP_RE,
    is_read_only_permission,
    sanitize_interop_text,
    validate_interop_schema_definition,
)

_SETUP_ACTION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}\Z")
# actionPermissions 的条目上限只是清单体量卫生线，不是能力闸门：插件的域动作随功能自然增长
# （接口测试插件在数据模型域之前已有 63 条），64 的旧线上限已不够用，放宽到 96。
MAX_ACTION_PERMISSIONS = 96
_REQ_PKG_SPEC_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?"
    r"(?:\[[A-Za-z0-9._-]+(?:\s*,\s*[A-Za-z0-9._-]+)*\])?"
    r"(?:\s*(?:===|==|!=|<=|>=|~=|<|>)\s*[A-Za-z0-9._*+!-]+"
    r"(?:\s*,\s*(?:===|==|!=|<=|>=|~=|<|>)\s*[A-Za-z0-9._*+!-]+)*)?\Z"
)
_REQ_PKG_FORBIDDEN = ("://", "@", "/", "\\", "..", ";", "&", "|", "`", "$", "\n", "\r", "\x00")

PluginKind = Literal["core", "module", "integration", "executor", "ai", "ui", "feature", "runtime"]
PluginTier = Literal["T0", "T1", "T2"]
PluginScope = Literal["platform", "project"]
NavPlacementMode = Literal["standalone", "group"]
DistributionMode = Literal["binary", "source"]
DataClass = Literal["primary", "auxiliary", "none"]
RetentionPolicy = Literal["keep", "export", "purge"]


class PublisherSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    name: str = ""
    verified: bool = False
    key_id: str | None = Field(default=None, validation_alias=AliasChoices("key_id", "keyId"), serialization_alias="keyId")


class EntrySpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    python: str | None = None
    transport: Literal["jsonrpc", "grpc", "stdio", "http"] | None = None
    command: list[str] = Field(default_factory=list)
    address: str | None = None
    timeout: float | None = Field(
        default=None,
        ge=1.0,
        le=120.0,
        validation_alias=AliasChoices("timeout", "timeout_seconds", "timeoutSeconds"),
        serialization_alias="timeout",
    )
    setup_action: str | None = Field(
        default=None,
        validation_alias=AliasChoices("setup_action", "setupAction"),
        serialization_alias="setupAction",
    )
    action_permissions: dict[str, str] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("action_permissions", "actionPermissions"),
        serialization_alias="actionPermissions",
    )

    @field_validator("setup_action")
    @classmethod
    def _validate_setup_action(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().strip("/")
        if not cleaned:
            return None
        if ".." in cleaned.split("/") or not _SETUP_ACTION_RE.match(cleaned):
            raise ValueError(f"Invalid entry.setupAction: {value!r}")
        return cleaned

    @field_validator("action_permissions")
    @classmethod
    def _validate_action_permissions(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > MAX_ACTION_PERMISSIONS:
            raise ValueError(
                f"entry.actionPermissions accepts at most {MAX_ACTION_PERMISSIONS} entries"
            )
        cleaned: dict[str, str] = {}
        for raw_action, raw_perm in value.items():
            action = str(raw_action or "").strip().strip("/")
            perm = str(raw_perm or "").strip()
            if not action:
                raise ValueError("entry.actionPermissions action key must be non-empty")
            if action != "*" and (".." in action.split("/") or not _SETUP_ACTION_RE.match(action)):
                raise ValueError(f"Invalid entry.actionPermissions action key: {raw_action!r}")
            if not perm or len(perm) > 128 or any(ch.isspace() for ch in perm):
                raise ValueError(f"Invalid entry.actionPermissions permission for {action!r}: {raw_perm!r}")
            cleaned[action.lower()] = perm
        return cleaned


class PluginDependency(BaseModel):
    id: str
    version: str = ">=0.1"


class RequiresSpec(BaseModel):
    plugins: list[PluginDependency] = Field(default_factory=list)
    packages: list[str] = Field(default_factory=list)
    python: str = ">=3.12"
    platform: str = ">=3.0 <4"

    @field_validator("packages")
    @classmethod
    def _validate_packages(cls, items: list[str]) -> list[str]:
        if len(items) > 20:
            raise ValueError("requires.packages accepts at most 20 items")
        cleaned: list[str] = []
        for raw in items:
            spec = str(raw or "").strip()
            if (
                not spec
                or len(spec) > 160
                or spec.startswith("-")
                or any(tok in spec for tok in _REQ_PKG_FORBIDDEN)
                or not _REQ_PKG_SPEC_RE.match(spec)
            ):
                raise ValueError(
                    f"Invalid requires.packages requirement {raw!r}: "
                    "expected a plain PyPI package spec without flags, URLs, or local paths"
                )
            cleaned.append(spec)
        return cleaned


class SourceSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    repo: str
    ref: str
    lockfile: str = "uv.lock"
    build: str = "dockerfile"
    license: str = "WHartTest Open Source License"
    checksum: str


class LicenseSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    free: bool = False
    sku: str | None = None
    features: list[str] = Field(default_factory=list)
    editions: list[Literal["community", "pro", "enterprise", "oem"]] = Field(default_factory=list)


class DataSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    data_class: DataClass = Field(
        default="none",
        validation_alias=AliasChoices("data_class", "class"),
        serialization_alias="class",
    )
    schema_name: str | None = Field(
        default=None,
        validation_alias=AliasChoices("schema_name", "schema"),
        serialization_alias="schema",
    )
    tables: list[str] = Field(default_factory=list)
    retention: RetentionPolicy = "keep"


class PluginNavPlacementSpec(BaseModel):
    """Default navigation placement declared by a plugin manifest (overridable by admin)."""

    model_config = ConfigDict(populate_by_name=True)

    mode: NavPlacementMode = "group"
    group_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("group_key", "groupKey"),
        serialization_alias="groupKey",
    )
    label: str | None = None
    icon: str | None = None
    order: int | None = None


class ClientSlotSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    slot: str
    id: str
    label: str = ""
    order: int = 100
    permission: str | None = None
    contract: str
    path: str | None = None
    scope: PluginScope | None = None
    placement: NavPlacementMode | None = None
    group_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("group_key", "groupKey"),
        serialization_alias="groupKey",
    )
    icon: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class ClientSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    runtime: Literal["bundled", "bundle", "iframe"] = "bundled"
    entry: str | None = None
    sdk: str = "^2.0"
    scope: PluginScope | None = None
    placement: PluginNavPlacementSpec | None = None
    slots: list[ClientSlotSpec] = Field(default_factory=list)
    api_allowlist: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("api_allowlist", "apiAllowlist"),
        serialization_alias="apiAllowlist",
    )


_AI_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}\Z")
_AI_TOOL_ACTION_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}\Z")


class PluginAiToolSpec(BaseModel):
    """Declarative AI tool contributed by a plugin (registered into AgentScope when active)."""

    model_config = ConfigDict(populate_by_name=True)

    name: str
    description: str = ""
    action: str
    mode: Literal["read", "write"] = "read"
    # t1（缺省）：action 派发到插件的 T1 worker。host：宿主实现的工具——写的是核心主数据
    # （项目配置域），T1 worker 对核心服务没有回写通道；声明仍在清单（可见性跟插件走、权限
    # 登记 entry.actionPermissions），实现与信任边界在宿主（宿主未提供实现时该工具不注册）。
    provider: Literal["t1", "host"] = "t1"
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}},
        validation_alias=AliasChoices("input_schema", "inputSchema"),
        serialization_alias="inputSchema",
    )

    @model_validator(mode="after")
    def _validate_tool(self) -> PluginAiToolSpec:
        self.name = self.name.strip()
        self.action = self.action.strip()
        if not _AI_TOOL_NAME_RE.match(self.name):
            raise ValueError(
                f"Invalid aiTools[].name {self.name!r}: expected lowercase snake_case (2-48 chars)"
            )
        if not _AI_TOOL_ACTION_RE.match(self.action):
            raise ValueError(
                f"Invalid aiTools[].action {self.action!r}: expected 1-64 safe action characters"
            )
        if not isinstance(self.input_schema, dict):
            raise ValueError("aiTools[].inputSchema must be a JSON Schema object")
        schema_type = self.input_schema.get("type")
        if schema_type is not None and schema_type != "object":
            raise ValueError("aiTools[].inputSchema.type must be 'object'")
        if "type" not in self.input_schema:
            self.input_schema = {"type": "object", "properties": {}, **self.input_schema}
        return self


class PluginAiJobsSpec(BaseModel):
    """Server-driven durable AI job contract (docs/FRONTEND-PLUGIN-CONTRACT.md §8).

    A T1 plugin that declares this block lets the control plane own the generation loop: the page
    only creates / observes / cancels a job, so navigating away, switching versions or closing the
    tab can no longer strand a running job. Action names are plugin-defined; payload shapes follow
    the contract. ``driver: page`` keeps the legacy page-driven behaviour.
    """

    model_config = ConfigDict(populate_by_name=True)

    driver: Literal["page", "server"] = "page"
    start: str = "ai/job-create"
    resume: str = "ai/job-resume"
    cancel: str = "ai/job-cancel"
    status: str = "ai/job-get"
    # Internal compact view (indexes / status only) used to drive very large jobs whose full view
    # is trimmed by the worker's output budget. Not exposed to pages.
    state: str = "ai/job-state"
    heartbeat: str = "ai/job-heartbeat"
    interrupt: str = "ai/job-interrupt"
    prepare: str = "ai/prepare-generate"
    parse: str = "ai/parse-generate"
    fail: str = "ai/job-batch"
    discard: str = "ai/job-discard"
    apply: str = "cases/apply-ai"
    list_pending: str = Field(
        default="ai/job-list-pending",
        validation_alias=AliasChoices("list_pending", "listPending"),
        serialization_alias="listPending",
    )
    mark_applied: str = Field(
        default="ai/job-mark-applied",
        validation_alias=AliasChoices("mark_applied", "markApplied"),
        serialization_alias="markApplied",
    )
    # Tool mode: the model writes the plugin's data itself by calling the plugin's OWN `aiTools`
    # named here (read and write) during a job turn. There is no text answer to `parse` and no
    # `apply` step; the manifest validator ties every named tool to an `aiTools` entry of the
    # same plugin whose action carries a permission (docs/FRONTEND-PLUGIN-CONTRACT.md §8.4).
    tools: list[str] = Field(default_factory=list)
    # Tool-call rounds one batch may take in tool mode (the bridge's fixed 6 only cover a lookup
    # or two; writing a batch of records takes one call each).
    max_tool_iters: int = Field(
        default=40,
        ge=6,
        le=200,
        validation_alias=AliasChoices("max_tool_iters", "maxToolIters"),
        serialization_alias="maxToolIters",
    )

    @field_validator("tools")
    @classmethod
    def _validate_tools(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        for name in value:
            name = name.strip()
            if not _AI_TOOL_NAME_RE.match(name):
                raise ValueError(
                    f"Invalid aiJobs.tools entry {name!r}: expected an aiTools name (lowercase snake_case)"
                )
            if name in seen:
                raise ValueError(f"Duplicate aiJobs.tools entry: {name!r}")
            seen.add(name)
        return [name.strip() for name in value]

    @field_validator(
        "start",
        "resume",
        "cancel",
        "status",
        "state",
        "heartbeat",
        "interrupt",
        "prepare",
        "parse",
        "fail",
        "discard",
        "apply",
        "list_pending",
        "mark_applied",
    )
    @classmethod
    def _validate_action(cls, value: str) -> str:
        action = str(value or "").strip().strip("/")
        if not _AI_TOOL_ACTION_RE.match(action):
            raise ValueError(f"Invalid aiJobs action {value!r}: expected 1-64 safe action characters")
        return action


class PluginExportSpec(BaseModel):
    """Declarative cross-plugin API contract exported by a T1 plugin (docs/PLUGIN-INTEROP-CONTRACT.md §2.1)."""

    model_config = ConfigDict(populate_by_name=True)

    name: str
    kind: Literal["data", "action"]
    mode: Literal["read", "write"] = "read"
    title: str
    title_en: str = Field(
        default="",
        validation_alias=AliasChoices("title_en", "titleEn"),
        serialization_alias="titleEn",
    )
    description: str
    description_en: str = Field(
        default="",
        validation_alias=AliasChoices("description_en", "descriptionEn"),
        serialization_alias="descriptionEn",
    )
    action: str
    permission: str | None = None
    scope: PluginScope | None = None
    input_schema: dict[str, Any] = Field(
        validation_alias=AliasChoices("input_schema", "inputSchema"),
        serialization_alias="inputSchema",
    )
    output_schema: dict[str, Any] = Field(
        validation_alias=AliasChoices("output_schema", "outputSchema"),
        serialization_alias="outputSchema",
    )
    deprecated: bool = False
    deprecated_reason: str | None = Field(
        default=None,
        validation_alias=AliasChoices("deprecated_reason", "deprecatedReason"),
        serialization_alias="deprecatedReason",
    )
    deprecated_reason_en: str | None = Field(
        default=None,
        validation_alias=AliasChoices("deprecated_reason_en", "deprecatedReasonEn"),
        serialization_alias="deprecatedReasonEn",
    )

    @model_validator(mode="after")
    def _validate_export(self) -> PluginExportSpec:
        self.name = self.name.strip()
        if not PLUGIN_EXPORT_NAME_RE.match(self.name):
            raise ValueError(
                f"Invalid exports[].name {self.name!r}: expected '<domain>.<resource>@<major>' without '..' or wildcards"
            )
        if self.kind == "data" and self.mode != "read":
            raise ValueError(
                f"Invalid exports[{self.name!r}]: kind='data' only permits mode='read' (use kind='action' for write)"
            )
        self.title = sanitize_interop_text(self.title, max_len=60)
        if not self.title:
            raise ValueError(f"exports[{self.name!r}].title must be non-empty")
        self.title_en = sanitize_interop_text(self.title_en, max_len=80)
        self.description = sanitize_interop_text(self.description, max_len=400)
        if not self.description:
            raise ValueError(f"exports[{self.name!r}].description must be non-empty")
        self.description_en = sanitize_interop_text(self.description_en, max_len=500)
        if self.deprecated_reason is not None:
            self.deprecated_reason = sanitize_interop_text(self.deprecated_reason, max_len=200) or None
        if self.deprecated_reason_en is not None:
            self.deprecated_reason_en = sanitize_interop_text(self.deprecated_reason_en, max_len=200) or None

        clean_action = self.action.strip().strip("/")
        if not clean_action or ".." in clean_action.split("/") or not _SETUP_ACTION_RE.match(clean_action):
            raise ValueError(f"Invalid exports[{self.name!r}].action: {self.action!r}")
        self.action = clean_action

        if self.permission is not None:
            perm = self.permission.strip()
            if not perm or len(perm) > 128 or any(ch.isspace() for ch in perm):
                raise ValueError(f"Invalid exports[{self.name!r}].permission: {self.permission!r}")
            self.permission = perm
            if self.mode == "write" and is_read_only_permission(perm):
                raise ValueError(
                    f"Invalid exports[{self.name!r}]: write export cannot declare read-only permission {perm!r}"
                )
            if perm.startswith("project.") and self.scope == "platform":
                raise ValueError(
                    f"Invalid exports[{self.name!r}]: project permission {perm!r} cannot use scope='platform'"
                )

        self.input_schema = validate_interop_schema_definition(
            self.input_schema, field_label=f"exports[{self.name!r}].inputSchema"
        )
        self.output_schema = validate_interop_schema_definition(
            self.output_schema, field_label=f"exports[{self.name!r}].outputSchema"
        )
        return self


class PluginConsumeSpec(BaseModel):
    """Declarative cross-plugin API consumption contract (docs/PLUGIN-INTEROP-CONTRACT.md §2.2)."""

    model_config = ConfigDict(populate_by_name=True)

    plugin_id: str = Field(
        validation_alias=AliasChoices("plugin_id", "pluginId"),
        serialization_alias="pluginId",
    )
    export: str
    mode: Literal["read", "write"] = "read"
    # Opt-in: also let the provider's read-only `aiTools` join this plugin's `host.ai.complete`
    # calls (fail-closed: provider must be active and authorized in the project, write tools are
    # never attached). Only meaningful for read consumes.
    ai_tools: bool = Field(
        default=False,
        validation_alias=AliasChoices("ai_tools", "aiTools"),
        serialization_alias="aiTools",
    )
    reason: str = ""
    reason_en: str = Field(
        default="",
        validation_alias=AliasChoices("reason_en", "reasonEn"),
        serialization_alias="reasonEn",
    )

    @model_validator(mode="after")
    def _validate_consume(self) -> PluginConsumeSpec:
        self.plugin_id = self.plugin_id.strip()
        self.export = self.export.strip()
        if not PLUGIN_ID_INTEROP_RE.match(self.plugin_id):
            raise ValueError(
                f"Invalid consumes[].pluginId {self.plugin_id!r}: wildcards and underscores are forbidden"
            )
        if not PLUGIN_EXPORT_NAME_RE.match(self.export):
            raise ValueError(
                f"Invalid consumes[].export {self.export!r}: expected '<domain>.<resource>@<major>'"
            )
        if self.ai_tools and self.mode != "read":
            raise ValueError("consumes[].aiTools may only be declared together with mode: read")
        self.reason = sanitize_interop_text(self.reason, max_len=240)
        self.reason_en = sanitize_interop_text(self.reason_en, max_len=300)
        return self


MAX_PLUGIN_NOTIFICATION_EVENTS = 20
MAX_PLUGIN_NOTIFICATION_FACTS = 12
# 事件键形如 ``run.finished``：小写点分，进入目录时再冠以插件 id（``<plugin-id>/run.finished``）。
PLUGIN_NOTIFICATION_EVENT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+\Z")
_NOTIFICATION_FACT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\Z")
# 公开名（WHTEST-921）：wire 层（rpc.py）的事实键归一与清单侧校验共用同一形态，防止两处漂移。
PLUGIN_NOTIFICATION_FACT_KEY_RE = _NOTIFICATION_FACT_KEY_RE
# 事件跳转前缀是插件自己页面的站内相对路径（如 ``/api-testing``），绝不允许带协议、主机或查询串。
_NOTIFICATION_LINK_RE = re.compile(r"^/(?:[A-Za-z0-9._~-]+/)*[A-Za-z0-9._~-]*\Z")


class PluginNotificationFactSpec(BaseModel):
    """插件事件里允许出现的一个事实字段（``notification.event@1``，docs/NOTIFICATIONS.md §11）。"""

    model_config = ConfigDict(populate_by_name=True)

    key: str
    label: str = ""
    label_en: str = Field(
        default="",
        validation_alias=AliasChoices("label_en", "labelEn"),
        serialization_alias="labelEn",
    )

    @model_validator(mode="after")
    def _validate_fact(self) -> PluginNotificationFactSpec:
        self.key = self.key.strip()
        if not _NOTIFICATION_FACT_KEY_RE.match(self.key):
            raise ValueError(f"Invalid notifications.events[].facts[].key {self.key!r}")
        self.label = sanitize_interop_text(self.label, max_len=40)
        self.label_en = sanitize_interop_text(self.label_en, max_len=60)
        return self


class PluginNotificationEventSpec(BaseModel):
    """T1 插件在清单里声明「我会上报这个事件」：宿主只放行声明过的事件键与事实字段。"""

    model_config = ConfigDict(populate_by_name=True)

    key: str
    title: str
    title_en: str = Field(
        default="",
        validation_alias=AliasChoices("title_en", "titleEn"),
        serialization_alias="titleEn",
    )
    level: Literal["info", "warning", "critical"] = "info"
    link: str = ""
    facts: list[PluginNotificationFactSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_event(self) -> PluginNotificationEventSpec:
        self.key = self.key.strip()
        if len(self.key) > 64 or not PLUGIN_NOTIFICATION_EVENT_KEY_RE.match(self.key):
            raise ValueError(
                f"Invalid notifications.events[].key {self.key!r}: expected lowercase dotted segments"
            )
        self.title = sanitize_interop_text(self.title, max_len=60)
        if not self.title:
            raise ValueError(f"notifications.events[{self.key!r}].title must be non-empty")
        self.title_en = sanitize_interop_text(self.title_en, max_len=80)
        if len(self.facts) > MAX_PLUGIN_NOTIFICATION_FACTS:
            raise ValueError(
                f"notifications.events[{self.key!r}] accepts at most {MAX_PLUGIN_NOTIFICATION_FACTS} facts"
            )
        seen: set[str] = set()
        for fact in self.facts:
            if fact.key in seen:
                raise ValueError(f"Duplicate fact key {fact.key!r} in notifications.events[{self.key!r}]")
            seen.add(fact.key)
        self.link = self.link.strip()
        if self.link and (len(self.link) > 128 or not _NOTIFICATION_LINK_RE.match(self.link)):
            raise ValueError(
                f"notifications.events[{self.key!r}].link {self.link!r} must be a site-relative path"
            )
        # 浏览器会把 ``/a/../..`` 这类点段归一化掉，宿主拼出来的链接会跳到任意站内路径：清单里就不放行。
        if self.link and any(segment in (".", "..") for segment in self.link.split("/")):
            raise ValueError(
                f"notifications.events[{self.key!r}].link {self.link!r} must not contain '.' or '..' segments"
            )
        return self


class PluginNotificationsSpec(BaseModel):
    """清单顶层 ``notifications``：T1 插件声明的事件目录，对应 ``notification.event@1`` 贡献点。"""

    model_config = ConfigDict(populate_by_name=True)

    events: list[PluginNotificationEventSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_notifications(self) -> PluginNotificationsSpec:
        if len(self.events) > MAX_PLUGIN_NOTIFICATION_EVENTS:
            raise ValueError(
                f"notifications.events accepts at most {MAX_PLUGIN_NOTIFICATION_EVENTS} entries"
            )
        seen: set[str] = set()
        for event in self.events:
            if event.key in seen:
                raise ValueError(f"Duplicate key {event.key!r} in notifications.events")
            seen.add(event.key)
        return self


def plugin_notification_link_page(link: str, slots: Sequence[ClientSlotSpec]) -> ClientSlotSpec | None:
    """清单事件 ``link`` 落在本插件哪个页面路由槽位上（WHTEST-919）；不在任何自有页面路由下返回 None。

    页面路由取 ``slots`` 里 ``contract`` 去掉 ``@版本`` 后是 ``page.route`` /
    ``project.page.route`` 且 ``path`` 非空的槽位；``link`` 等于其中一条、或以
    「该路径 + ``/``」开头（子路径）才算归属。没有任何页面路由槽位时一律不算——
    宿主不知道能把人带到哪里，宁可拒绝也不猜（防止声明 ``/app/admin`` 这类别人的页面）。
    同时落在多条页面路由下时取 ``path`` 最长（最具体）的那条：宿主拼站内链接时按它定位页面。
    """
    cleaned = link.strip()
    if not cleaned:
        return None
    matched: ClientSlotSpec | None = None
    matched_path = ""
    for slot in slots:
        contract = str(slot.contract or "").split("@", 1)[0]
        if contract not in ("page.route", "project.page.route"):
            continue
        path = str(slot.path or "").strip()
        if not path or not (cleaned == path or cleaned.startswith(f"{path}/")):
            continue
        if len(path) > len(matched_path):
            matched, matched_path = slot, path
    return matched


def plugin_notification_link_allowed(link: str, slots: Sequence[ClientSlotSpec]) -> bool:
    """清单事件 ``link`` 是否落在本插件自己的页面路由下（归属规则见 ``plugin_notification_link_page``）。"""
    return plugin_notification_link_page(link, slots) is not None


class CompatibilitySpec(BaseModel):
    kernel: str = ">=3.0 <4"
    protocol: str = "wharttest.rpc/1"
    sdk: str = "^2.0"


# ----------------------------------------------------------------------
# 概览指标（overview.metrics）：插件只声明并供数指标，概览图表卡由基座统一绘制
# （前端插件契约 §9；数据经 worker 动作 `overview/metric` 提供）。
# ----------------------------------------------------------------------

_OVERVIEW_METRIC_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
MAX_PLUGIN_OVERVIEW_METRICS = 8
OverviewMetricFormat = Literal["number", "series", "distribution"]
OverviewMetricChartType = Literal[
    "stat",
    "gauge",
    "progress",
    "line",
    "area",
    "column",
    "bar",
    "pie",
    "donut",
]

#: 数据格式 → 可选的图表类型（前端插件契约 §9.3 的格式映射，基座与前端同一份口径）；
#: 指标可经 ``overview.metrics[].charts`` 在这个集合之内收窄（前端插件契约 §9.1）。
OVERVIEW_FORMAT_CHARTS: dict[str, tuple[OverviewMetricChartType, ...]] = {
    "number": ("stat", "gauge", "progress"),
    "series": ("line", "area", "column", "bar"),
    "distribution": ("pie", "donut", "column", "bar"),
}


class OverviewDenominatorRef(BaseModel):
    """比率指标的分母（``overview.metrics[].denominator``）：另一个插件声明的**计数**指标。

    worker 只供分子；宿主按同一版本范围向对方插件取分母并合成百分比（前端插件契约 §9.3）。
    两个插件互不可见——T1 worker 之间不互通，跨插件的数只在本宿主合成。
    """

    model_config = ConfigDict(populate_by_name=True)

    plugin_id: str = Field(
        validation_alias=AliasChoices("plugin_id", "pluginId"),
        serialization_alias="pluginId",
    )
    metric: str

    @field_validator("plugin_id")
    @classmethod
    def _validate_plugin_id(cls, value: Any) -> str:
        cleaned = str(value or "").strip()
        if not PLUGIN_ID_INTEROP_RE.match(cleaned):
            raise ValueError(f"Invalid overview denominator pluginId {value!r}")
        return cleaned

    @field_validator("metric")
    @classmethod
    def _validate_metric(cls, value: Any) -> str:
        cleaned = str(value or "").strip()
        if not _OVERVIEW_METRIC_ID_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid overview denominator metric {value!r}")
        return cleaned


class OverviewMetricSpec(BaseModel):
    """清单 ``overview.metrics[]`` 的一条指标声明：插件内唯一的 id、数据格式与双语显示名。

    ``charts`` 可选：该指标适配的图表类型，必须是所属格式默认集合（``OVERVIEW_FORMAT_CHARTS``）
    的非空子集、去重保序；缺省 = 格式默认集合。目录按声明下发，前端弹窗在此基础上再按数据收窄
    （计数类 number 取不到 total 时只剩数字卡）。
    """

    model_config = ConfigDict(populate_by_name=True)

    id: str
    format: OverviewMetricFormat
    name: str
    name_en: str = Field(
        default="",
        validation_alias=AliasChoices("name_en", "nameEn"),
        serialization_alias="nameEn",
    )
    charts: list[OverviewMetricChartType] | None = None
    denominator: OverviewDenominatorRef | None = None

    @model_validator(mode="after")
    def _validate_denominator(self) -> OverviewMetricSpec:
        if self.denominator is not None and self.format != "number":
            raise ValueError("overview.metrics[].denominator is only allowed on format='number' metrics")
        return self

    @model_validator(mode="after")
    def _validate_charts(self) -> OverviewMetricSpec:
        if self.charts is None:
            return self
        if not self.charts:
            raise ValueError("overview.metrics[].charts must declare at least one chart type")
        allowed = OVERVIEW_FORMAT_CHARTS[self.format]
        seen: set[str] = set()
        for chart in self.charts:
            if chart not in allowed:
                raise ValueError(
                    f"overview.metrics[].charts entry {chart!r} is not a valid chart for format={self.format!r}"
                )
            if chart in seen:
                raise ValueError(f"Duplicate overview.metrics[].charts entry {chart!r}")
            seen.add(chart)
        return self

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: Any) -> str:
        cleaned = str(value or "").strip()
        if not _OVERVIEW_METRIC_ID_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid overview metric id: {value!r}")
        return cleaned

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: Any) -> str:
        cleaned = sanitize_interop_text(value, max_len=40)
        if not cleaned:
            raise ValueError("overview.metrics[].name must be non-empty")
        return cleaned

    @field_validator("name_en")
    @classmethod
    def _validate_name_en(cls, value: Any) -> str:
        return sanitize_interop_text(value, max_len=80)


class OverviewSpec(BaseModel):
    """清单顶层 ``overview``：插件给项目概览提供的指标目录与分组显示名。

    ``name`` / ``nameEn`` 是概览「添加图表组件」弹窗里本插件分组（数据来源）的显示名；
    ``name`` 缺省回落清单 ``name``（内置插件的分组名对齐《质量指标》的类型列：需求 / 用例 /
    接口自动化 / UI自动化）。
    """

    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(
        default="",
        validation_alias=AliasChoices("name"),
        serialization_alias="name",
    )
    name_en: str = Field(
        default="",
        validation_alias=AliasChoices("name_en", "nameEn"),
        serialization_alias="nameEn",
    )
    metrics: list[OverviewMetricSpec] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _validate_group_name(cls, value: Any) -> str:
        return sanitize_interop_text(value, max_len=40)

    @field_validator("name_en")
    @classmethod
    def _validate_group_name_en(cls, value: Any) -> str:
        return sanitize_interop_text(value, max_len=80)

    @model_validator(mode="after")
    def _validate_metrics(self) -> OverviewSpec:
        if len(self.metrics) > MAX_PLUGIN_OVERVIEW_METRICS:
            raise ValueError(f"overview.metrics accepts at most {MAX_PLUGIN_OVERVIEW_METRICS} entries")
        seen: set[str] = set()
        for metric in self.metrics:
            if metric.id in seen:
                raise ValueError(f"Duplicate overview metric id {metric.id!r}")
            seen.add(metric.id)
        return self


class SignatureSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    algo: Literal["ed25519"] = "ed25519"
    key_id: str = Field(validation_alias=AliasChoices("key_id", "keyId"), serialization_alias="keyId")
    manifest_hash: str | None = Field(
        default=None,
        validation_alias=AliasChoices("manifest_hash", "manifestHash"),
        serialization_alias="manifestHash",
    )
    files: str = "wharttest.plugin.sig"


class PluginManifest(BaseModel):
    """Manifest v1 authoritative model (CONTRACTS-v1 C6 & C14)."""

    model_config = ConfigDict(populate_by_name=True)

    manifest_version: int = Field(
        default=1,
        validation_alias=AliasChoices("manifest_version", "manifestVersion"),
        serialization_alias="manifestVersion",
    )
    id: str
    name: str
    name_en: str = Field(
        default="",
        validation_alias=AliasChoices("name_en", "nameEn"),
        serialization_alias="nameEn",
    )
    version: str = "0.1.0"
    api_version: str = Field(
        default="1.x",
        validation_alias=AliasChoices("api_version", "apiVersion"),
        serialization_alias="apiVersion",
    )
    kind: PluginKind = "module"
    tier: PluginTier = "T0"
    distribution: DistributionMode = "binary"
    source: SourceSpec | None = None
    description: str = ""
    description_en: str = Field(
        default="",
        validation_alias=AliasChoices("description_en", "descriptionEn"),
        serialization_alias="descriptionEn",
    )
    publisher: PublisherSpec | None = None
    entry: EntrySpec | str | None = None
    provides: list[str] = Field(default_factory=list)
    inject: list[str] = Field(default_factory=list)
    optional_inject: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("optional_inject", "optionalInject"),
        serialization_alias="optionalInject",
    )
    requires: RequiresSpec = Field(default_factory=RequiresSpec)
    permissions: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    license: LicenseSpec | None = None
    license_sku: str | None = Field(
        default=None,
        validation_alias=AliasChoices("license_sku", "licenseSku"),
        serialization_alias="licenseSku",
    )
    data: DataSpec | None = None
    data_class: DataClass | None = Field(default=None, exclude=True)
    required: bool = False
    config_schema: str | None = Field(
        default=None,
        validation_alias=AliasChoices("config_schema", "configSchema"),
        serialization_alias="configSchema",
    )
    client: ClientSpec | None = None
    ai_tools: list[PluginAiToolSpec] = Field(
        default_factory=list,
        validation_alias=AliasChoices("ai_tools", "aiTools"),
        serialization_alias="aiTools",
    )
    ai_jobs: PluginAiJobsSpec | None = Field(
        default=None,
        validation_alias=AliasChoices("ai_jobs", "aiJobs"),
        serialization_alias="aiJobs",
    )
    exports: list[PluginExportSpec] = Field(default_factory=list)
    notifications: PluginNotificationsSpec | None = None
    overview: OverviewSpec | None = None
    consumes: list[PluginConsumeSpec] = Field(default_factory=list)
    optional_consumes: list[PluginConsumeSpec] = Field(
        default_factory=list,
        validation_alias=AliasChoices("optional_consumes", "optionalConsumes"),
        serialization_alias="optionalConsumes",
    )
    compatibility: CompatibilitySpec = Field(default_factory=CompatibilitySpec)
    signature: SignatureSpec | None = None

    @model_validator(mode="after")
    def _validate_manifest_contracts(self) -> PluginManifest:
        if self.manifest_version != 1:
            raise ValueError(f"Unsupported manifestVersion: {self.manifest_version}, expected 1")

        # Normalize data spec
        if self.data is None:
            inferred_class: DataClass = self.data_class or ("primary" if self.kind == "core" else "none")
            self.data = DataSpec(data_class=inferred_class)
        elif self.data_class is not None:
            self.data.data_class = self.data_class

        # Normalize license spec
        if self.license is None:
            if self.license_sku:
                self.license = LicenseSpec(sku=self.license_sku)
            else:
                self.license = LicenseSpec(free=True, editions=["community"])
        elif self.license.sku and not self.license_sku:
            self.license_sku = self.license.sku

        # C6.7 & C14: Source plugin delivery rules
        if self.distribution == "source":
            if self.tier == "T0":
                raise ValueError("Source distribution is forbidden in T0; source plugins must use tier T1 or T2")
            if self.source is None:
                raise ValueError("Source distribution requires 'source' specification (repo/ref/lockfile/build/license/checksum)")
            if self.license and not self.license.sku:
                self.license.free = True

        # C6.4: Data ownership rules
        effective_data_class = self.data.data_class
        if effective_data_class == "primary" and self.kind != "core":
            raise ValueError(f"data.class='primary' is only allowed for kind='core', got kind={self.kind!r}")
        if self.kind == "core" and effective_data_class != "primary":
            raise ValueError("kind='core' plugins must declare data.class='primary'")
        if effective_data_class == "auxiliary":
            if self.tier != "T0":
                raise ValueError(f"data.class='auxiliary' is only allowed for tier='T0', got tier={self.tier!r}")
            if self.kind not in ("module", "integration", "ai", "feature"):
                raise ValueError(f"data.class='auxiliary' is not allowed for kind={self.kind!r}")
        if self.tier in ("T1", "T2") and effective_data_class != "none":
            raise ValueError(f"tier={self.tier!r} must have data.class='none', got {effective_data_class!r}")
        if self.kind == "ui" and effective_data_class != "none":
            raise ValueError("kind='ui' must have data.class='none'")

        # C6.3: Capabilities must be concrete, wildcard '*' is forbidden
        for cap in self.capabilities:
            if "*" in cap:
                raise ValueError(f"Wildcard capability is forbidden by C6.3: {cap!r}")
            parts = cap.split(":")
            if len(parts) < 2 or not all(p.strip() for p in parts):
                raise ValueError(f"Capability must be specific (<domain>:<action>[:<target>]): {cap!r}")

        # Additive contract: overview metrics need a T1 worker to serve the data (fail-closed).
        if self.overview is not None and self.overview.metrics:
            if self.tier != "T1":
                raise ValueError("overview.metrics is only allowed for tier='T1' plugins with a JSON-RPC worker")
            if self.entry is None:
                raise ValueError("overview.metrics requires an 'entry' specification")
            # 分母只能来自别的插件：指向自己的计数指标等于让宿主替本插件做除法，还会和自己递归。
            for metric in self.overview.metrics:
                if metric.denominator is not None and metric.denominator.plugin_id == self.id:
                    raise ValueError(
                        "overview.metrics[].denominator must reference another plugin's metric"
                    )

        # Additive contract: server-driven AI jobs need a T1 worker the control plane can drive.
        if self.ai_jobs is not None:
            if self.tier != "T1":
                raise ValueError("aiJobs is only allowed for tier='T1' plugins with a JSON-RPC worker")
            if self.entry is None:
                raise ValueError("aiJobs requires an 'entry' specification")
            # The runner executes these actions on the user's behalf through the T1 client, which
            # bypasses the HTTP action-permission gate. Requiring every declared action to carry a
            # permission keeps that bypass from becoming an escalation (fail-closed).
            declared_actions = {
                str(key).strip().strip("/").lower()
                for key in (getattr(self.entry, "action_permissions", None) or {})
            }
            # Tool mode has nothing to parse and nothing to apply: the tools write the data.
            tool_mode = bool(self.ai_jobs.tools)
            required_actions = [
                self.ai_jobs.start,
                self.ai_jobs.resume,
                self.ai_jobs.cancel,
                self.ai_jobs.status,
                self.ai_jobs.heartbeat,
                self.ai_jobs.interrupt,
                self.ai_jobs.prepare,
                self.ai_jobs.fail,
                self.ai_jobs.discard,
                *([] if tool_mode else [self.ai_jobs.parse, self.ai_jobs.apply]),
            ]
            missing_actions = [
                action for action in required_actions if action.lower() not in declared_actions
            ]
            if missing_actions:
                raise ValueError(
                    "aiJobs actions must be declared in entry.actionPermissions: "
                    f"{missing_actions}"
                )
            if tool_mode:
                self._validate_ai_job_tools()

        # Additive contract: declarative AI tools require a backend execution tier
        if self.ai_tools:
            if self.tier == "T2":
                raise ValueError(
                    "aiTools is not allowed for tier='T2' (pure browser UI plugins have no backend worker); use tier='T1'"
                )
            if self.tier == "T1" and self.entry is None:
                raise ValueError("aiTools on tier='T1' requires an 'entry' specification")
            seen_tool_names: set[str] = set()
            for tool in self.ai_tools:
                if tool.name in seen_tool_names:
                    raise ValueError(f"Duplicate aiTools[].name in manifest: {tool.name!r}")
                seen_tool_names.add(tool.name)

        # Cross-plugin interop exports contract (docs/PLUGIN-INTEROP-CONTRACT.md §2.1 & §2.3)
        if self.exports:
            if self.tier != "T1":
                raise ValueError(
                    f"exports is only allowed for tier='T1' plugins in v1, got tier={self.tier!r}"
                )
            if self.entry is None or isinstance(self.entry, str):
                raise ValueError("exports on tier='T1' requires an EntrySpec 'entry' definition")
            if len(self.exports) > MAX_INTEROP_EXPORTS:
                raise ValueError(f"exports accepts at most {MAX_INTEROP_EXPORTS} items")
            action_perms = self.entry.action_permissions
            if not action_perms:
                raise ValueError("exports requires entry.actionPermissions to declare action RBAC baseline")
            seen_exports: set[str] = set()
            for exp in self.exports:
                if exp.name in seen_exports:
                    raise ValueError(f"Duplicate exports[].name in manifest: {exp.name!r}")
                seen_exports.add(exp.name)
                act_perm = action_perms.get(exp.action.lower()) or action_perms.get("*")
                if not act_perm:
                    raise ValueError(
                        f"exports[{exp.name!r}].action {exp.action!r} is not covered by entry.actionPermissions"
                    )
                if exp.permission and is_read_only_permission(exp.permission) and not is_read_only_permission(act_perm):
                    raise ValueError(
                        f"exports[{exp.name!r}].permission {exp.permission!r} cannot downgrade entry.actionPermissions {act_perm!r}"
                    )
                if exp.mode == "write" and is_read_only_permission(act_perm):
                    raise ValueError(
                        f"exports[{exp.name!r}] has mode='write' but entry.actionPermissions[{exp.action!r}] is read-only ({act_perm!r})"
                    )
                eff_perm = exp.permission or act_perm
                if exp.scope is None:
                    if eff_perm.startswith("project."):
                        exp.scope = "project"
                    elif self.client and self.client.scope:
                        exp.scope = self.client.scope
                    else:
                        exp.scope = "platform"
                if eff_perm.startswith("project.") and exp.scope != "project":
                    raise ValueError(
                        f"exports[{exp.name!r}] uses project permission {eff_perm!r} and must have scope='project'"
                    )

        # 插件事件声明（notification.event@1）：只有带常驻 worker 的 T1 插件能上报事件——
        # T2 没有后端，页面自己要发站内信走 T2 桥的 host.notify；T0 暂不开放。
        if self.notifications is not None:
            if self.tier != "T1":
                raise ValueError(
                    f"notifications is only allowed for tier='T1' plugins in v1, got tier={self.tier!r}"
                )
            if self.entry is None or isinstance(self.entry, str):
                raise ValueError("notifications on tier='T1' requires an EntrySpec 'entry' definition")
            # 事件跳转必须落在本插件自己的页面路由下（WHTEST-919）：形态合法不等于归属合法，
            # 放行 /app/admin 这类别人的路径，宿主就把人带到别的插件（或平台设置页）去了。
            slots = self.client.slots if self.client else []
            for event in self.notifications.events:
                if event.link and not plugin_notification_link_allowed(event.link, slots):
                    raise ValueError(
                        f"notifications.events[{event.key!r}].link {event.link!r} "
                        "must stay under this plugin's own page.route paths"
                    )

        # Cross-plugin interop consumes / optionalConsumes contract (§2.2)
        all_consumes = [*self.consumes, *self.optional_consumes]
        if all_consumes:
            if len(all_consumes) > MAX_INTEROP_CONSUMES:
                raise ValueError(
                    f"consumes + optionalConsumes accepts at most {MAX_INTEROP_CONSUMES} entries combined"
                )
            seen_consume_keys: set[tuple[str, str]] = set()
            for item in all_consumes:
                if item.plugin_id == self.id:
                    raise ValueError(
                        f"Plugin {self.id!r} cannot declare consuming its own export {item.export!r}; use plugin.invoke"
                    )
                key = (item.plugin_id, item.export)
                if key in seen_consume_keys:
                    raise ValueError(
                        f"Duplicate consume declaration for ({item.plugin_id!r}, {item.export!r})"
                    )
                seen_consume_keys.add(key)

        return self

    def _validate_ai_job_tools(self) -> None:
        """`aiJobs.tools` names the plugin's own `aiTools` (fail-closed).

        Only a tool declared by the same plugin may be attached to its job turns, and its action
        must carry a permission in `entry.actionPermissions`: a write tool behind a read-only
        permission would let a viewer write through the model.
        """
        declared = {
            str(key).strip().strip("/").lower(): str(value).strip()
            for key, value in (getattr(self.entry, "action_permissions", None) or {}).items()
            if str(value).strip()
        }
        own_tools = {tool.name: tool for tool in self.ai_tools}
        for name in self.ai_jobs.tools if self.ai_jobs else []:
            tool = own_tools.get(name)
            if tool is None:
                raise ValueError(
                    f"aiJobs.tools[{name!r}] is not declared in this plugin's aiTools: a job may "
                    "only call the plugin's own tools"
                )
            permission = declared.get(tool.action.lower()) or declared.get("*")
            if not permission:
                raise ValueError(
                    f"aiJobs tool {name!r} maps to action {tool.action!r}, which is not covered by "
                    "entry.actionPermissions"
                )
            if tool.mode == "write" and is_read_only_permission(permission):
                raise ValueError(
                    f"aiJobs tool {name!r} is a write tool but entry.actionPermissions"
                    f"[{tool.action!r}] is read-only ({permission!r})"
                )

    @property
    def effective_data_class(self) -> DataClass:
        return self.data.data_class if self.data else "none"

    @property
    def effective_sku(self) -> str | None:
        if self.license and self.license.sku:
            return self.license.sku
        return self.license_sku


class Bundle(BaseModel):
    id: str
    config: dict[str, Any] = Field(default_factory=dict)


class PatchRow(BaseModel):
    id: str | None = None
    name: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    disabled: bool | None = None


class Patch(BaseModel):
    id: str | None = None
    config: dict[str, Any] | None = None
    disabled: bool | None = None
    insert: list[PatchRow] = Field(default_factory=list)
    layer: str = "patch"


class Profile(BaseModel):
    name: str
    bundles: list[Bundle]
    patches: list[Patch] = Field(default_factory=list)


class ExplainStep(BaseModel):
    layer: str
    action: Literal["bundle", "insert", "override_config", "override_disabled"]
    config: dict[str, Any] | None = None
    disabled: bool | None = None


class ComposedRow(BaseModel):
    id: str
    config: dict[str, Any] = Field(default_factory=dict)
    disabled: bool = False
    source: Literal["bundle", "insert"] = "bundle"
    config_source_layer: str = "bundle"
    disabled_source_layer: str = "bundle"
    history: list[ExplainStep] = Field(default_factory=list)
