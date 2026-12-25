from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

EXPECTED = {
    'com.wharttest.api-testing': {'save_api': 'ai/save-api', 'list_runs': 'ai/list-runs'},
    'com.wharttest.requirements': {'create_requirement': 'requirements/create', 'update_requirement': 'requirements/update'},
    'com.wharttest.ui-automation': {'get_ui_suite': 'suites/get', 'create_ui_case': 'cases/create', 'update_ui_case': 'cases/update', 'create_ui_suite': 'suites/create', 'update_ui_suite': 'suites/update'},
}


def test_plugins_expose_development_and_testing_helpers() -> None:
    manifests = {}
    for manifest_path in (ROOT / 'bundled-plugins').glob('**/wharttest.plugin.yaml'):
        data = yaml.safe_load(manifest_path.read_text(encoding='utf-8'))
        if data.get('id') in EXPECTED:
            manifests[data['id']] = data
    for plugin_id, expected_tools in EXPECTED.items():
        manifest = manifests[plugin_id]
        tools = {tool['name']: tool for tool in manifest.get('aiTools') or []}
        permissions = manifest['entry']['actionPermissions']
        for tool_name, action in expected_tools.items():
            assert tools[tool_name]['action'] == action, (plugin_id, tool_name)
            assert permissions[action] in {'project.view', 'plugin.data.write'}, (plugin_id, action)


def test_ui_case_tools_expose_full_requirement_snapshot() -> None:
    manifest = None
    for manifest_path in (ROOT / 'bundled-plugins').glob('**/wharttest.plugin.yaml'):
        data = yaml.safe_load(manifest_path.read_text(encoding='utf-8'))
        if data.get('id') == 'com.wharttest.ui-automation':
            manifest = data
            break
    assert manifest is not None
    tools = {tool['name']: tool for tool in manifest.get('aiTools') or []}
    for tool_name in ('create_ui_case', 'update_ui_case'):
        schema = tools[tool_name]['inputSchema']['properties']['requirements']
        assert schema['type'] == 'array'
        assert schema['items']['required'] == ['id']
        assert {'code', 'title'} <= set(schema['items']['properties'])
