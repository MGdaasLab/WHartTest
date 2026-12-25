from __future__ import annotations

from wharttest_server import AsgiTestClient, create_app
from wharttest_server.runtime import PlatformRuntime

SAMPLE_TOOLS = {
    'com.wharttest.api-testing': 'wharttest__api_testing_job_get',
    'com.wharttest.requirements': 'wharttest__requirement_view',
    'com.wharttest.test-cases': 'wharttest__test_case_list',
    'com.wharttest.ui-automation': 'wharttest__ui_run_report',
}

PLUGIN_TOOL_PREFIXES = {
    'com.wharttest.api-testing': 'wharttest__api_testing_',
    'com.wharttest.requirements': 'wharttest__requirement_',
    'com.wharttest.test-cases': 'wharttest__test_case_',
    'com.wharttest.ui-automation': 'wharttest__ui_',
}


def test_disabled_plugin_tools_are_hidden_from_mcp_lists_and_calls(postgres_test_dsn: str) -> None:
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    app = create_app(rt, require_auth=False)
    with AsgiTestClient(app) as client:
        token = str(rt.core.ai_gateway._platform_mcp.get('token') or '')
        headers = {'Authorization': f'Bearer {token}'}
        for plugin_id, prefix in PLUGIN_TOOL_PREFIXES.items():
            disabled = client.post(f'/api/v1/plugins/{plugin_id}/disable')
            assert disabled.status_code == 200, disabled.text

            listed = client.post(
                '/mcp',
                headers=headers,
                json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
            )
            assert listed.status_code == 200
            names = {tool['name'] for tool in listed.json()['result']['tools']}
            assert not [name for name in names if name.startswith(prefix)]
            assert 'wharttest__traceability_matrix' in names

            rest = client.get('/api/v1/ai/mcp/platform').json()
            rest_names = {tool['name'] for tool in rest['tools']}
            assert not [name for name in rest_names if name.startswith(prefix)]

            rules = client.get('/api/v1/ai/tool-approval-rules').json()
            rule_names = {tool['name'] for tool in rules['builtinTools']}
            assert not [name for name in rule_names if name.startswith(prefix)]

            call = client.post(
                '/mcp',
                headers=headers,
                json={
                    'jsonrpc': '2.0',
                    'id': 2,
                    'method': 'tools/call',
                    'params': {'name': SAMPLE_TOOLS[plugin_id], 'arguments': {}},
                },
            )
            body = call.json()
            assert body.get('error', {}).get('code') == -32003
            assert '插件未启用' in body['error']['message']
