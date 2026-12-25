from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

EXPECTED = {
    'com.wharttest.api-testing': {'delete_api': 'ai/delete-api', 'delete_scenario': 'ai/delete-scenario', 'delete_test_item': 'ai/delete-test-item'},
    'com.wharttest.test-cases': {'delete_test_case': 'cases/tool-delete'},
    'com.wharttest.ui-automation': {'delete_ui_case': 'cases/delete', 'delete_ui_suite': 'suites/delete'},
    'com.wharttest.requirements': {'delete_requirement': 'requirements/delete'},
}


def test_plugins_expose_their_own_dynamic_delete_tools() -> None:
    manifests = {}
    for manifest_path in (ROOT / 'bundled-plugins').glob('**/wharttest.plugin.yaml'):
        data = yaml.safe_load(manifest_path.read_text(encoding='utf-8'))
        if data.get('id') in EXPECTED:
            manifests[data['id']] = data
    assert set(manifests) == set(EXPECTED)
    for plugin_id, expected_tools in EXPECTED.items():
        manifest = manifests[plugin_id]
        tools = {tool['name']: tool for tool in manifest.get('aiTools') or []}
        permissions = manifest['entry']['actionPermissions']
        for tool_name, action in expected_tools.items():
            assert tools[tool_name]['action'] == action, (plugin_id, tool_name)
            assert tools[tool_name]['mode'] == 'write', (plugin_id, tool_name)
            assert permissions[action] == 'plugin.data.write', (plugin_id, action)
