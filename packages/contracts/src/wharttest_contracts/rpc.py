from __future__ import annotations

import re
from enum import IntEnum
from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from .manifest import (
    MAX_PLUGIN_NOTIFICATION_FACTS,
    PLUGIN_NOTIFICATION_EVENT_KEY_RE,
    PLUGIN_NOTIFICATION_FACT_KEY_RE,
)


class JsonRpcErrorCode(IntEnum):
    """Standard T1 JSON-RPC 2.0 error codes (KERNEL-DESIGN Appendix I & CONTRACTS-v1 C11)."""

    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603

    PROTOCOL_VERSION_MISMATCH = -32001
    CAPABILITY_DENIED = -32002
    ENTITLEMENT_MISSING = -32003
    TIMEOUT = -32004
    CANCELLED = -32005
    PLUGIN_CRASHED = -32006
    QUOTA_EXCEEDED = -32007


class HelloParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    protocol_version: str = Field(
        default="wharttest.rpc/1",
        validation_alias=AliasChoices("protocol_version", "protocolVersion"),
        serialization_alias="protocolVersion",
    )
    api_version: str = Field(
        default="1.x",
        validation_alias=AliasChoices("api_version", "apiVersion"),
        serialization_alias="apiVersion",
    )
    plugin_version: str = Field(
        default="0.1.0",
        validation_alias=AliasChoices("plugin_version", "pluginVersion"),
        serialization_alias="pluginVersion",
    )
    capabilities: list[str] = Field(default_factory=list)
    capability_token: str | None = Field(
        default=None,
        validation_alias=AliasChoices("capability_token", "capabilityToken"),
        serialization_alias="capabilityToken",
    )
    # Capabilities the host advertises to the worker during the hello handshake (additive).
    # An older host omits this list; a worker must then not attempt host-side RPC callbacks.
    host_capabilities: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("host_capabilities", "hostCapabilities"),
        serialization_alias="hostCapabilities",
    )


class HelloResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    status: str = "accept"
    plugin_version: str = Field(
        default="0.1.0",
        validation_alias=AliasChoices("plugin_version", "pluginVersion"),
        serialization_alias="pluginVersion",
    )
    methods: list[str] = Field(default_factory=list)
    pid: int | None = None
    reason: str = ""


class CapabilityTokenClaims(BaseModel):
    """Short-lived T1 capability token claims (exp <= 15min)."""

    aud: str
    scope: list[str] = Field(default_factory=list)
    tenant: str = "t-1"
    iat: int
    exp: int
    jti: str


class InvokeParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    action: str
    payload: dict[str, Any] = Field(default_factory=dict)
    request_id: str = Field(validation_alias=AliasChoices("request_id", "requestId"), serialization_alias="requestId")
    deadline_ms: int = Field(
        default=5000,
        validation_alias=AliasChoices("deadline_ms", "deadlineMs", "deadline"),
        serialization_alias="deadline",
    )
    tenant: str = "t-1"
    capability_token: str | None = Field(
        default=None,
        validation_alias=AliasChoices("capability_token", "capabilityToken"),
        serialization_alias="capabilityToken",
    )


class RenewParams(BaseModel):
    """Parameters for optional T1 `renew` RPC pushing refreshed capability tokens."""

    model_config = ConfigDict(populate_by_name=True)

    capability_token: str = Field(
        validation_alias=AliasChoices("capability_token", "capabilityToken"),
        serialization_alias="capabilityToken",
    )


_NOTIFICATION_INSTANCE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,119}\Z")
# 链接只收查询串 / 锚点：完整路径由宿主按清单声明的跳转前缀拼出来，插件给不了站外地址。
_NOTIFICATION_LINK_QUERY_RE = re.compile(r"^[?#][A-Za-z0-9._~%!$&'()*+,;=:@/\-]*\Z")
# 上报事实值转成文本后的上限（WHTEST-921）：标题正文按不可信文本渲染，超长的先在契约层截掉。
NOTIFICATION_FACT_MAX_CHARS = 120
# 单次 notifications/drain 最多交出的事件条数（WHTEST-922，docs/NOTIFICATIONS.md §11.2）。
MAX_NOTIFICATION_EVENTS_PER_BATCH = 100


class PluginNotificationEvent(BaseModel):
    """T1 worker 经可选方法 ``notifications/drain`` 交出的一条业务事件（docs/NOTIFICATIONS.md §11）。

    这里只做形态归一；事件是否声明过、项目与操作人是否可信，由宿主在接入闸里逐条复核（默认拒绝）。
    """

    model_config = ConfigDict(populate_by_name=True)

    event: str
    instance_key: str = Field(
        validation_alias=AliasChoices("instance_key", "instanceKey"), serialization_alias="instanceKey"
    )
    project_id: str = Field(
        default="",
        validation_alias=AliasChoices("project_id", "projectId"),
        serialization_alias="projectId",
    )
    actor_id: str = Field(
        default="", validation_alias=AliasChoices("actor_id", "actorId"), serialization_alias="actorId"
    )
    target_id: str = Field(
        default="", validation_alias=AliasChoices("target_id", "targetId"), serialization_alias="targetId"
    )
    target_name: str = Field(
        default="",
        validation_alias=AliasChoices("target_name", "targetName"),
        serialization_alias="targetName",
    )
    link_query: str = Field(
        default="",
        validation_alias=AliasChoices("link_query", "linkQuery"),
        serialization_alias="linkQuery",
    )
    facts: dict[str, str] = Field(default_factory=dict)

    @field_validator("facts", mode="before")
    @classmethod
    def _scalar_facts(cls, value: Any) -> dict[str, str]:
        """事实只收标量：数字 / 布尔转成文本（截到 ``NOTIFICATION_FACT_MAX_CHARS``），其余丢弃。

        键名必须与清单侧的事实键同一形态（``PLUGIN_NOTIFICATION_FACT_KEY_RE``）：空键、
        带换行 / 大写开头 / 超长的键直接丢弃，不给宿主的渲染与目录拼接留下不可信字段名。
        """
        if not isinstance(value, dict):
            return {}
        out: dict[str, str] = {}
        for key, item in value.items():
            fact_key = str(key)
            if not PLUGIN_NOTIFICATION_FACT_KEY_RE.match(fact_key):
                continue
            if isinstance(item, bool):
                out[fact_key] = "true" if item else "false"
            elif isinstance(item, (str, int, float)):
                out[fact_key] = str(item)[:NOTIFICATION_FACT_MAX_CHARS]
        return out

    @model_validator(mode="after")
    def _validate_event(self) -> PluginNotificationEvent:
        self.event = self.event.strip()
        # 与清单侧一致：事件键最长 64 字符（WHTEST-920），超长的键在契约层就拒掉。
        if len(self.event) > 64 or not PLUGIN_NOTIFICATION_EVENT_KEY_RE.match(self.event):
            raise ValueError(f"Invalid notification event key {self.event!r}")
        if not _NOTIFICATION_INSTANCE_KEY_RE.match(self.instance_key):
            raise ValueError(f"Invalid notification instanceKey {self.instance_key!r}")
        if len(self.project_id) > 64 or len(self.actor_id) > 64:
            raise ValueError("notification projectId / actorId must be at most 64 characters")
        if len(self.target_id) > 128 or len(self.target_name) > 500:
            raise ValueError("notification targetId / targetName is too long")
        if self.link_query and (
            len(self.link_query) > 200 or not _NOTIFICATION_LINK_QUERY_RE.match(self.link_query)
        ):
            raise ValueError(f"Invalid notification linkQuery {self.link_query!r}")
        if len(self.facts) > MAX_PLUGIN_NOTIFICATION_FACTS:
            raise ValueError(f"notification accepts at most {MAX_PLUGIN_NOTIFICATION_FACTS} facts")
        return self


class PluginNotificationsDrainResult(BaseModel):
    """``notifications/drain`` 的应答：worker 交出攒下的事件并清空自己的队列。"""

    events: list[PluginNotificationEvent] = Field(
        default_factory=list,
        max_length=MAX_NOTIFICATION_EVENTS_PER_BATCH,
    )
    """worker 端因队列满而丢弃的事件数（只用于诊断）。"""
    dropped: int = Field(default=0, ge=0, le=1_000_000)


STANDARD_T1_RPC_METHODS: tuple[str, ...] = ("hello", "health", "invoke", "cancel", "shutdown")
NOTIFICATIONS_DRAIN_METHOD = "notifications/drain"
OPTIONAL_T1_RPC_METHODS: tuple[str, ...] = ("renew", NOTIFICATIONS_DRAIN_METHOD)
