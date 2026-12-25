import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import type { PlatformMcpTool } from '../src/pages/settings/panes/mcp/McpServers.types.ts';
import { groupPlatformTools, moduleKeyOf } from '../src/pages/settings/panes/mcp/McpServers.toolGroups.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');

const tool = (name: string, domain: string): PlatformMcpTool => ({
  name,
  mcpName: name,
  mode: '读',
  description: '',
  exposed: true,
  domain,
});

test('MCP 工具按模块分组，插件工具归并回对应模块', () => {
  const tools = [
    tool('wharttest__api_testing_generate', 'api_testing'),
    tool('wharttest__plugin_com_wharttest_api_testing__run_cases', 'plugin_com_wharttest_api_testing'),
    tool('wharttest__requirement_view', 'requirement'),
    tool('wharttest__plugin_custom_demo__foo', 'plugin_custom_demo'),
    tool('wharttest__test_case_list', ''),
    tool('wharttest__projects_list', 'projects'),
  ];
  const zh = groupPlatformTools(tools, 'zh');
  assert.deepEqual(zh.map((group) => group.key), ['api_testing', 'requirement', 'test_case', 'project', 'plugin_custom_demo']);
  assert.equal(zh[0].label, '接口测试');
  assert.equal(zh[0].tools.length, 2);
  assert.equal(moduleKeyOf(tools[5]), 'project');
  assert.equal(zh[2].label, '测试用例');
  assert.equal(moduleKeyOf(tools[4]), 'test_case');
  assert.equal(zh[3].label, '项目管理');
  assert.equal(zh[4].label, '插件 · custom_demo');
  assert.equal(groupPlatformTools(tools, 'en')[0].label, 'API Testing');
});

test('MCP 工具分组默认收起并使用可访问的展开按钮', () => {
  const panel = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/mcp/McpServers.PlatformPanel.tsx'), 'utf8');
  assert.match(panel, /useState<Set<string>>\(\(\) => new Set\(\)\)/);
  assert.match(panel, /aria-expanded=\{open\}/);
  assert.match(panel, /<McpChevronIcon open=\{open\} \/>/);
  assert.match(panel, /className="mcp-tool-group-switch"/);
  assert.match(panel, /onChange=\{\(checked\) => onToggleGroup\(group\.key, group\.tools, checked\)\}/);
});

test('MCP 服务器页拆分为三个页签（服务器与客户端接入合并）并按页签渲染对应面板', () => {
  const pane = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/mcp/McpServerPane.tsx'), 'utf8');
  assert.match(pane, /type McpTab = 'server' \| 'tools' \| 'grants'/);
  for (const label of ["'服务器与客户端接入'", "'对外暴露的工具'", "'已授权客户端'"]) {
    assert.ok(pane.includes(label), `缺少页签 ${label}`);
  }
  assert.match(pane, /activeTab === 'grants'/);
  assert.match(pane, /view=\{activeTab\}/);
  const panel = fs.readFileSync(path.join(webSrc, 'pages/settings/panes/mcp/McpServers.PlatformPanel.tsx'), 'utf8');
  assert.match(panel, /view: "server" \| "tools"/);
  assert.match(panel, /\{view === "server" \? \(/);
  assert.match(panel, /\{view === "tools" \? \(/);
  assert.match(panel, /\{view === "server" \? \(/);
});
