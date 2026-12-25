"""WHartTest 3.0 Python backend SDK for T1 plugins.

Wraps the base platform's T1 contract so plugin workers do not re-implement protocol,
host-context, outbound-guard, sealing and notification plumbing. See ``README.md`` in this
package's directory for examples.
"""

from __future__ import annotations

from .env import DEFAULT_DATA_DIR_NAME, ENV_DATA_DIR, ENV_SEAL_KEY, plugin_data_dir
from .errors import HostRpcError, PluginError
from .files import HostFilesClient
from .node_http import HostNodeHttpClient
from .host import (
    AI_CONCURRENCY_MAX,
    DEFAULT_AI_CONCURRENCY,
    DEFAULT_TENANT,
    AiJobContext,
    AiLimits,
    HostContext,
)
from .notify import (
    DEFAULT_DRAIN_BUDGET_BYTES,
    DEFAULT_QUEUE_CAPACITY,
    MAX_NOTIFICATION_EVENTS_PER_BATCH,
    NotificationEvent,
    NotificationQueue,
)
from .outbound import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_BODY_BYTES,
    MAX_RESPONSE_BYTES,
    OutboundAllowlist,
    OutboundClient,
    OutboundError,
    PreparedRequest,
    Target,
    is_blocked_ip,
    parse_allowlist,
    preflight_url,
    resolve_target,
    send,
)
from .seal import (
    SEAL_KEY_ENV,
    SEAL_PREFIX,
    SealUnavailable,
    is_sealed,
    seal_available,
    seal_secret,
    unseal_secret,
)
from .worker import (
    DEFAULT_FRAME_BUDGET_BYTES,
    PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    ActionContext,
    PluginWorker,
    RpcErrorCode,
)

__version__ = "0.1.0"

__all__ = [
    "AI_CONCURRENCY_MAX",
    "ActionContext",
    "AiJobContext",
    "AiLimits",
    "DEFAULT_AI_CONCURRENCY",
    "DEFAULT_DATA_DIR_NAME",
    "DEFAULT_DRAIN_BUDGET_BYTES",
    "DEFAULT_FRAME_BUDGET_BYTES",
    "DEFAULT_QUEUE_CAPACITY",
    "DEFAULT_TENANT",
    "DEFAULT_TIMEOUT_SECONDS",
    "ENV_DATA_DIR",
    "ENV_SEAL_KEY",
    "HostContext",
    "HostFilesClient",
    "HostNodeHttpClient",
    "HostRpcError",
    "MAX_BODY_BYTES",
    "MAX_NOTIFICATION_EVENTS_PER_BATCH",
    "MAX_RESPONSE_BYTES",
    "NotificationEvent",
    "NotificationQueue",
    "OutboundAllowlist",
    "OutboundClient",
    "OutboundError",
    "PluginError",
    "PluginWorker",
    "PreparedRequest",
    "PROTOCOL_VERSION",
    "RpcErrorCode",
    "SEAL_KEY_ENV",
    "SEAL_PREFIX",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "SealUnavailable",
    "Target",
    "is_blocked_ip",
    "is_sealed",
    "parse_allowlist",
    "plugin_data_dir",
    "preflight_url",
    "resolve_target",
    "seal_available",
    "seal_secret",
    "send",
    "unseal_secret",
]
