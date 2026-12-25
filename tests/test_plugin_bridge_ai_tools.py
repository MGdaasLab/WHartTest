"""Cross-plugin read-only `aiTools` attached to `host.ai.complete` (fail-closed).

A consumer may declare `consumes[].aiTools: true` to let the provider's read-only `aiTools` join
its bridge calls (e.g. the Test Cases plugin browsing requirement documents through the
Requirements plugin). The bridge must attach them only when every gate passes:
- the consumer declared the provider with `aiTools: true`,
- the provider is active and readable under the project's plugin policy,
- the tool is read-mode and actually registered (active plugin with a T1 worker).
Write tools and undeclared providers are never attached; a denied provider degrades to the
caller's own tools instead of failing the call.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_contracts import PluginManifest, ServiceError
from wharttest_server import plugin_ai_service, plugin_bridge_routes


def _manifest(**overrides: Any) -> PluginManifest:
    data: dict[str, Any] = {
        "manifestVersion": 1,
        "id": "com.wharttest.test-cases",
        "name": "Test Cases",
        "version": "0.1.0",
        "kind": "module",
        "tier": "T1",
        "distribution": "binary",
        "data": {"class": "none"},
        "entry": {
            "transport": "jsonrpc",
            "command": ["python", "-u", "worker.py"],
            "timeout": 60,
            "actionPermissions": {
                "documents/search": "project.view",
                "documents/read-section": "project.view",
                "documents/note": "project.view",
                "lookup": "project.view",
            },
        },
    }
    data.update(overrides)
    return PluginManifest.model_validate(data)


PROVIDER_MANIFEST = _manifest(
    id="com.wharttest.requirements",
    name="Requirements",
    aiTools=[
        {"name": "search_document_content", "action": "documents/search", "mode": "read"},
        {"name": "read_document_section", "action": "documents/read-section", "mode": "read"},
        {"name": "write_document_note", "action": "documents/note", "mode": "write"},
    ],
)
CONSUMER_MANIFEST = _manifest(
    optionalConsumes=[
        {
            "pluginId": "com.wharttest.requirements",
            "export": "requirements.source_text@1",
            "mode": "read",
            "aiTools": True,
            "reason": "browse documents while generating cases",
        }
    ]
)
CONSUMER_WITHOUT_DECLARATION = _manifest(
    optionalConsumes=[
        {
            "pluginId": "com.wharttest.requirements",
            "export": "requirements.source_text@1",
            "mode": "read",
        }
    ]
)


class _FakeRuntime:
    def __init__(self, entries: list[Any], *, denied: set[str] | None = None) -> None:
        self.host = SimpleNamespace(entries=entries)
        self.denied = denied or set()

    def check_project_plugin_access(
        self,
        plugin_id: str,
        *,
        method: str = "GET",
        project_id: str | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        if plugin_id in self.denied:
            raise ServiceError("plugin_denied_by_project", "denied", http_status=403)


def _entry(plugin_id: str, manifest: PluginManifest | None, state: str = "active") -> Any:
    return SimpleNamespace(id=plugin_id, state=state, manifest=manifest)


@pytest.fixture(autouse=True)
def _fake_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the provider's two read tools (and the caller's own) exist in the registry."""
    registered = {
        "wharttest__plugin_com_wharttest_requirements__search_document_content": "读",
        "wharttest__plugin_com_wharttest_requirements__read_document_section": "读",
        "wharttest__plugin_com_wharttest_test_cases__own_lookup": "读",
    }
    monkeypatch.setattr(
        plugin_ai_service,
        "get_platform_tool",
        lambda name: SimpleNamespace(mode=registered[name]) if name in registered else None,
    )


def _resolve(rt: _FakeRuntime, manifest: PluginManifest) -> list[str]:
    return plugin_bridge_routes.resolve_bridge_read_tools(
        rt,  # type: ignore[arg-type]
        caller_pid=str(manifest.id),
        caller_manifest=manifest,
        project_id="proj-1",
    )


def test_undeclared_provider_tools_are_never_attached() -> None:
    rt = _FakeRuntime([_entry("com.wharttest.requirements", PROVIDER_MANIFEST)])
    assert _resolve(rt, CONSUMER_WITHOUT_DECLARATION) == []


def test_declared_provider_read_tools_are_attached_and_write_tools_are_not() -> None:
    rt = _FakeRuntime([_entry("com.wharttest.requirements", PROVIDER_MANIFEST)])
    assert _resolve(rt, CONSUMER_MANIFEST) == [
        "wharttest__plugin_com_wharttest_requirements__search_document_content",
        "wharttest__plugin_com_wharttest_requirements__read_document_section",
    ]


def test_provider_disabled_or_missing_contributes_nothing() -> None:
    disabled = _FakeRuntime(
        [_entry("com.wharttest.requirements", PROVIDER_MANIFEST, state="disabled")]
    )
    assert _resolve(disabled, CONSUMER_MANIFEST) == []
    assert _resolve(_FakeRuntime([]), CONSUMER_MANIFEST) == []


def test_provider_not_authorized_in_project_contributes_nothing() -> None:
    manifest = _manifest(
        id="com.wharttest.test-cases",
        name="Test Cases",
        aiTools=[{"name": "own_lookup", "action": "lookup", "mode": "read"}],
        optionalConsumes=CONSUMER_MANIFEST.optional_consumes,
    )
    rt = _FakeRuntime(
        [_entry("com.wharttest.requirements", PROVIDER_MANIFEST)],
        denied={"com.wharttest.requirements"},
    )
    # The caller's own read tool stays; the denied provider's tools are dropped.
    assert _resolve(rt, manifest) == [
        "wharttest__plugin_com_wharttest_test_cases__own_lookup"
    ]


def test_unregistered_provider_tool_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        plugin_ai_service,
        "get_platform_tool",
        lambda name: SimpleNamespace(mode="读")
        if name.endswith("__search_document_content")
        else None,
    )
    rt = _FakeRuntime([_entry("com.wharttest.requirements", PROVIDER_MANIFEST)])
    assert _resolve(rt, CONSUMER_MANIFEST) == [
        "wharttest__plugin_com_wharttest_requirements__search_document_content"
    ]


def test_registered_write_tool_is_never_attached(monkeypatch: pytest.MonkeyPatch) -> None:
    # A registration drift (same name registered as a write tool) must fail closed even when the
    # manifest declares that name as read.
    monkeypatch.setattr(
        plugin_ai_service,
        "get_platform_tool",
        lambda name: SimpleNamespace(mode="写")
        if name.endswith("__search_document_content")
        else SimpleNamespace(mode="读")
        if name.endswith("__read_document_section")
        else None,
    )
    rt = _FakeRuntime([_entry("com.wharttest.requirements", PROVIDER_MANIFEST)])
    assert _resolve(rt, CONSUMER_MANIFEST) == [
        "wharttest__plugin_com_wharttest_requirements__read_document_section"
    ]


def test_ai_tools_requires_read_mode_on_the_consume_spec() -> None:
    with pytest.raises(ValueError):
        _manifest(
            optionalConsumes=[
                {
                    "pluginId": "com.wharttest.requirements",
                    "export": "requirements.source_text@1",
                    "mode": "write",
                    "aiTools": True,
                }
            ]
        )


def test_ai_tools_flag_is_optional_and_serializes_as_camel_case() -> None:
    spec = CONSUMER_MANIFEST.optional_consumes[0]
    assert spec.ai_tools is True
    assert spec.model_dump(by_alias=True)["aiTools"] is True
    # Existing manifests without the field keep working and serialize it as false.
    plain = CONSUMER_WITHOUT_DECLARATION.optional_consumes[0]
    assert plain.ai_tools is False
