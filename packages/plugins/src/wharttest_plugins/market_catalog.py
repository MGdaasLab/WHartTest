"""WHartTest L2 plugin market catalog.

The production base ships **no** bundled module/integration plugins: the pack
only publishes the 8 L1 core services, and the plugin market is served from an
empty catalog (user requirement: no "backend implemented but no UI" placeholder
plugins). Custom plugins are onboarded through the market APIs
(install / enable / disable / upgrade / rollback / uninstall / offline install),
so this module only keeps the bookkeeping the market needs:

* `MARKET_ID_TO_PLUGIN_ID` / `PLUGIN_ID_TO_MARKET_ID` — short market id (used by
  `/api/v1/plugins/{id}/...` aliases and the market cards) <-> reverse-domain
  plugin id, empty on a clean base;
* `MARKET_CATALOG_METADATA` — the marketplace card records, empty on a clean base;
* `build_all_market_plugins` — the bundled plugins, empty on a clean base;
* `parse_version` / `is_newer_version` — version comparison used by
  upgrade / check-updates / rollback.
"""

from __future__ import annotations

from typing import Any

from wharttest_kernel import Plugin

# Bi-directional mapping between frontend market short IDs and reverse-domain
# plugin IDs. Empty on a clean base: official plugins are not bundled anymore.
MARKET_ID_TO_PLUGIN_ID: dict[str, str] = {}

PLUGIN_ID_TO_MARKET_ID: dict[str, str] = {v: k for k, v in MARKET_ID_TO_PLUGIN_ID.items()}

# Rich marketplace catalog metadata (one record per market card). Empty on a
# clean base, so `GET /api/v1/market/plugins` returns an empty list.
MARKET_CATALOG_METADATA: list[dict[str, Any]] = []


def parse_version(version: str) -> tuple[int, ...]:
    """Parse a dotted plugin version into a comparable tuple.

    Non-numeric suffixes (-beta.1, +build) are ignored so catalog bookkeeping
    never has to reason about pre-release ordering.
    """
    parts: list[int] = []
    for token in str(version).strip().split("."):
        digits = ""
        for char in token:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) if parts else (0,)


def is_newer_version(candidate: str, baseline: str) -> bool:
    """True when candidate is a strictly newer plugin version than baseline."""
    return parse_version(candidate) > parse_version(baseline)


def build_all_market_plugins() -> dict[str, Plugin]:
    """Bundled market plugins keyed by plugin id.

    Empty by design: the base is a clean platform skeleton, and every plugin in
    the market is installed by the operator instead of shipping placeholder
    backend code without a frontend.
    """
    return {}
