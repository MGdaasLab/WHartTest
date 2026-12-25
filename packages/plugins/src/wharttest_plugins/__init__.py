"""WHartTest L2 official plugins.

The clean production base bundles **no** module/integration plugins: the plugin
market itself (catalog listing, install/enable/disable/upgrade/rollback/
uninstall/offline install, diagnostics, seats & usage) is fully operational with
an empty catalog, and operators install what they actually run.
"""

from __future__ import annotations

from .market_catalog import (
    MARKET_CATALOG_METADATA,
    MARKET_ID_TO_PLUGIN_ID,
    PLUGIN_ID_TO_MARKET_ID,
    build_all_market_plugins,
    is_newer_version,
)


def build_official_plugins() -> dict[str, object]:
    """Bundled (official) plugins shipped with the platform — empty on a clean base."""
    return {**build_all_market_plugins()}


__all__ = [
    "MARKET_CATALOG_METADATA",
    "MARKET_ID_TO_PLUGIN_ID",
    "PLUGIN_ID_TO_MARKET_ID",
    "build_all_market_plugins",
    "build_official_plugins",
    "is_newer_version",
]
