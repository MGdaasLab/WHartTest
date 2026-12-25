"""Opt-in cross-plugin shared KV scope (WHTEST-772, decision option a).

Sharing is declaration-gated in both directions: a plugin may read/write the shared
scope only when its manifest `capabilities` contains the exact capability
`data:store:shared` (admins see the declaration in the install/enable capability
list). Undeclared plugins keep strict per-plugin isolation and are denied on any
`shared:*` namespace — fail-closed, no silent fallback.

Physical layout: shared entries live under the reserved owner id `__shared__`,
scoped by tenant only (shared data is intentionally not user-scoped). `__shared__`
can never collide with a real plugin id because `PLUGIN_ID_RE` forbids underscores.
`shared:` is a reserved namespace prefix and can never be used as a private
per-plugin namespace. Uninstall purges only the plugin's own scope, so shared data
survives any single participant's removal.

WHTEST-797 upgrade compatibility: data a plugin wrote to `shared:*` namespaces
before this reservation lives in its own per-user/raw scopes and is NOT migrated.
Declared participants read those old copies through a read-only fallback in the
bridge routes (flagged `legacyFallback`, to be re-put into the shared pool);
undeclared plugins stay denied fail-closed — plugins must ship the declaration to
regain access to their legacy `shared:*` data. The fallback is per-user during the
migration window (WHTEST-992): different users may read different pre-upgrade
copies of the same key until one of them re-puts it into the pool, which then wins
for the whole tenant. A shared delete writes a pool-level tombstone (WHTEST-991)
that stops EVERY user's fallback chain, so other users' old copies cannot
resurrect a deleted key; an explicit put overwrites the marker.

This module is the single decision point for the sharing rule; transport layers
(T2 bridge routes, draft preview) call it instead of re-implementing the check.
"""

from __future__ import annotations

from collections.abc import Iterable

from wharttest_contracts import ServiceError

SHARED_NS_PREFIX = "shared:"
SHARED_OWNER_PLUGIN_ID = "__shared__"
SHARING_CAPABILITY = "data:store:shared"


def declares_data_sharing(capabilities: Iterable[str] | None) -> bool:
    """Whether the manifest declares participation via the exact capability bit."""
    return any(str(cap).strip() == SHARING_CAPABILITY for cap in (capabilities or []))


def resolve_shared_owner(capabilities: Iterable[str] | None, clean_namespace: str) -> str | None:
    """Return the shared owner id for `shared:*` namespaces, or None for private ones.

    Raises ServiceError 403 when the namespace is shared but the caller has not
    declared `data:store:shared`; 400 when the shared name suffix is empty.
    """
    ns = str(clean_namespace or "")
    if not ns.startswith(SHARED_NS_PREFIX):
        return None
    if not declares_data_sharing(capabilities):
        raise ServiceError(
            "plugin_kv_sharing_denied",
            "访问 shared: 共享命名空间须在清单 capabilities 声明 data:store:shared（参与跨插件数据共享）；"
            "声明后即可只读回读升级前存入的 shared:* 存量数据，请重新写入共享池完成迁移（WHTEST-797）。",
            http_status=403,
        )
    if not ns[len(SHARED_NS_PREFIX) :].strip():
        raise ServiceError(
            "plugin_kv_invalid_namespace",
            "shared: 共享命名空间必须带非空名称，如 shared:results。",
            http_status=400,
        )
    return SHARED_OWNER_PLUGIN_ID
