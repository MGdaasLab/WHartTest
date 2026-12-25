from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_WRITE_TOOLS = {
    "com.wharttest.requirements": {
        "create_module": ("modules/create", {"documentId", "name"}),
    },
    "com.wharttest.test-cases": {
        "create_module": ("modules/create", {"projectVersionId", "name"}),
    },
    "com.wharttest.api-testing": {
        "create_module": ("modules/create", {"projectVersionId", "name"}),
    },
    "com.wharttest.ui-automation": {
        "create_module": ("modules/create", {"name"}),
    },
}

EXPECTED_READ_TOOLS = {
    "com.wharttest.ui-automation": {
        "list_ui_modules": "modules/list",
    },
}


def _load_manifests() -> dict[str, dict]:
    manifests = {}
    for manifest_path in (ROOT / "bundled-plugins").glob("**/wharttest.plugin.yaml"):
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        if data.get("id") in EXPECTED_WRITE_TOOLS:
            manifests[data["id"]] = data
    return manifests


def test_plugins_expose_dynamic_create_module_tools() -> None:
    manifests = _load_manifests()
    assert set(manifests) == set(EXPECTED_WRITE_TOOLS)
    for plugin_id, expected_tools in EXPECTED_WRITE_TOOLS.items():
        manifest = manifests[plugin_id]
        tools = {tool["name"]: tool for tool in manifest.get("aiTools") or []}
        permissions = manifest["entry"]["actionPermissions"]
        for tool_name, (action, required_fields) in expected_tools.items():
            assert tools[tool_name]["action"] == action, (plugin_id, tool_name)
            assert tools[tool_name]["mode"] == "write", (plugin_id, tool_name)
            assert permissions[action] == "plugin.data.write", (plugin_id, action)
            assert set(tools[tool_name]["inputSchema"]["required"]) == required_fields, (
                plugin_id,
                tool_name,
            )


def test_ui_automation_exposes_list_ui_modules_tool() -> None:
    manifests = _load_manifests()
    for plugin_id, expected_tools in EXPECTED_READ_TOOLS.items():
        manifest = manifests[plugin_id]
        tools = {tool["name"]: tool for tool in manifest.get("aiTools") or []}
        permissions = manifest["entry"]["actionPermissions"]
        for tool_name, action in expected_tools.items():
            assert tools[tool_name]["action"] == action, (plugin_id, tool_name)
            assert tools[tool_name]["mode"] == "read", (plugin_id, tool_name)
            assert permissions[action] == "project.view", (plugin_id, action)
