"""WHTEST-798 regression: independent, configurable quotas for the shared KV scope.

Root cause: key quota was counted per `(tenant_id, plugin_id)`; every participant's
`shared:*` write landed on the single reserved owner `__shared__`, so one plugin
filling 500 keys in one shared namespace blocked all other participants on every
shared namespace (400 `plugin_kv_quota_exceeded` naming `__shared__`).

Fix: the shared scope no longer reuses the per-plugin quota — writes are counted
per shared namespace (sub-quota) plus an independent tenant-level shared pool
cap, both configurable (constructor / env), and quota errors never expose the
reserved owner id `__shared__`.
"""

from __future__ import annotations

import pytest
from wharttest_contracts import ServiceError
from wharttest_services.plugin_kv_sharing import SHARED_OWNER_PLUGIN_ID
from wharttest_services.plugin_kv_store import (
    MAX_KEYS_SHARED_NAMESPACE,
    MAX_KEYS_SHARED_TOTAL,
    SHARED_NS_QUOTA_ENV,
    SHARED_POOL_QUOTA_ENV,
    PgPluginDataStore,
)


def test_whtest_798_full_shared_namespace_does_not_block_other_namespaces() -> None:
    """The defect scenario: participant A fills `shared:hog`; participant B must
    still write `shared:victim` (memory mode = memory-only store, no PG needed)."""
    store = PgPluginDataStore(max_keys_per_plugin=2, max_keys_shared_namespace=3)
    for i in range(3):
        store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:hog", f"hog-{i}", {"v": i})

    # Namespace sub-quota trips with a business message that never names `__shared__`.
    with pytest.raises(ServiceError) as hog_quota:
        store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:hog", "hog-3", {"v": 3})
    assert hog_quota.value.code == "plugin_kv_quota_exceeded"
    assert hog_quota.value.http_status == 400
    assert "__shared__" not in hog_quota.value.message
    assert "shared:hog" in hog_quota.value.message

    # WHTEST-798: other participants' writes to their own shared namespaces still work.
    store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:victim", "k1", {"v": 1})
    assert store.get("t-1", SHARED_OWNER_PLUGIN_ID, "shared:victim", "k1") == {"v": 1}

    # Updating an existing key never consumes quota.
    store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:hog", "hog-0", {"v": "updated"})
    assert store.get("t-1", SHARED_OWNER_PLUGIN_ID, "shared:hog", "hog-0") == {"v": "updated"}


def test_whtest_798_shared_pool_cap_is_independent_and_message_safe() -> None:
    """The tenant-level shared pool cap is separate from the namespace sub-quota
    (many namespaces cannot grow the pool unboundedly) and its error message
    likewise never leaks `__shared__`."""
    store = PgPluginDataStore(max_keys_shared_namespace=2, max_keys_shared_total=3)
    store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:a", "k1", {"v": 1})
    store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:a", "k2", {"v": 2})
    store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:b", "k1", {"v": 1})

    with pytest.raises(ServiceError) as pool_quota:
        store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:b", "k2", {"v": 2})
    assert pool_quota.value.code == "plugin_kv_quota_exceeded"
    assert "__shared__" not in pool_quota.value.message

    # Tenants are isolated: another tenant's shared pool is untouched.
    store.put("t-2", SHARED_OWNER_PLUGIN_ID, "shared:a", "k1", {"v": 1})


def test_whtest_798_private_plugin_quota_unchanged_by_shared_quotas() -> None:
    """Private scopes keep the per-plugin quota and its message (which names the
    plugin's own id, never the shared owner)."""
    store = PgPluginDataStore(max_keys_per_plugin=1)
    store.put("t-1", "custom.share-a", "u:u-admin:prefs", "p1", {"v": 1})
    with pytest.raises(ServiceError) as plugin_quota:
        store.put("t-1", "custom.share-a", "u:u-admin:prefs", "p2", {"v": 2})
    assert plugin_quota.value.code == "plugin_kv_quota_exceeded"
    assert "custom.share-a" in plugin_quota.value.message
    assert "__shared__" not in plugin_quota.value.message
    assert MAX_KEYS_SHARED_NAMESPACE == 500
    assert MAX_KEYS_SHARED_TOTAL == 5000


def test_whtest_798_shared_quotas_configurable_via_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defaults are overridable per deployment via env; explicit constructor
    values still win over env."""
    monkeypatch.setenv(SHARED_NS_QUOTA_ENV, "2")
    monkeypatch.setenv(SHARED_POOL_QUOTA_ENV, "6")
    store = PgPluginDataStore()
    store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:cfg", "k1", {"v": 1})
    store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:cfg", "k2", {"v": 2})
    with pytest.raises(ServiceError) as env_quota:
        store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:cfg", "k3", {"v": 3})
    assert env_quota.value.code == "plugin_kv_quota_exceeded"
    assert "2" in env_quota.value.message

    # Explicit kwarg overrides env; invalid env values fall back to the default.
    monkeypatch.setenv(SHARED_NS_QUOTA_ENV, "not-a-number")
    assert PgPluginDataStore(max_keys_shared_namespace=4)._max_keys_shared_namespace == 4
    assert PgPluginDataStore()._max_keys_shared_namespace == MAX_KEYS_SHARED_NAMESPACE
