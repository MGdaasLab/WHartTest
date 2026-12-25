import type { Language } from '../../../../host/ThemeProvider';
import type { PlatformMcpTool } from './McpServers.types';

export interface PlatformToolGroup {
  key: string;
  label: string;
  tools: PlatformMcpTool[];
}

interface ModuleLabel {
  zh: string;
  en: string;
}

const MODULE_LABELS: Record<string, ModuleLabel> = {
  api_testing: { zh: '接口测试', en: 'API Testing' },
  requirement: { zh: '需求管理', en: 'Requirements' },
  test_case: { zh: '测试用例', en: 'Test Cases' },
  ui: { zh: 'UI 自动化', en: 'UI Automation' },
  voice_input: { zh: '语音输入', en: 'Voice Input' },
  project: { zh: '项目管理', en: 'Project' },
  quickchat: { zh: '快捷对话', en: 'Quick Chat' },
  memory: { zh: '长期记忆', en: 'Memory' },
  wakeup: { zh: '主动唤醒', en: 'Wakeup' },
  subagent: { zh: '子智能体', en: 'Subagents' },
  skill: { zh: 'Skills', en: 'Skills' },
  sop: { zh: '流程 SOP', en: 'Workflows' },
  plugin: { zh: '插件开发', en: 'Plugin Builder' },
  runtime: { zh: '运行环境', en: 'Runtime' },
  traceability: { zh: '需求追踪', en: 'Traceability' },
  other: { zh: '其他', en: 'Other' },
};

// 插件 aiTools 的 domain 形如 plugin_com_wharttest_api_testing：归并回对应业务模块。
const PLUGIN_DOMAIN_ALIASES: Record<string, string> = {
  com_wharttest_api_testing: 'api_testing',
  com_wharttest_requirements: 'requirement',
  com_wharttest_test_cases: 'test_case',
  com_wharttest_ui_automation: 'ui',
  com_wharttest_voice_input: 'voice_input',
};

const MODULE_ORDER = [
  'api_testing',
  'requirement',
  'test_case',
  'ui',
  'voice_input',
  'project',
  'quickchat',
  'memory',
  'wakeup',
  'subagent',
  'skill',
  'sop',
  'plugin',
  'runtime',
  'traceability',
  'other',
];

function inferDomainFromName(name: string): string {
  const bare = name.replace(/^wharttest__/, '');
  if (bare.startsWith('plugin_')) {
    const match = /^plugin_(.+?)__/.exec(bare);
    return match ? `plugin_${match[1]}` : 'plugin';
  }
  if (bare.startsWith('api_testing')) return 'api_testing';
  if (bare.startsWith('requirement')) return 'requirement';
  if (bare.startsWith('test_case')) return 'test_case';
  if (bare.startsWith('ui_')) return 'ui';
  if (bare.startsWith('project')) return 'project';
  if (bare.startsWith('quickchat')) return 'quickchat';
  if (bare.startsWith('memory')) return 'memory';
  if (bare.startsWith('wakeup')) return 'wakeup';
  if (bare.startsWith('subagent')) return 'subagent';
  if (bare.startsWith('skill')) return 'skill';
  if (bare.startsWith('sop')) return 'sop';
  if (bare.startsWith('plugin')) return 'plugin';
  if (bare.startsWith('runtime')) return 'runtime';
  if (bare.startsWith('traceability')) return 'traceability';
  return 'other';
}

export function moduleKeyOf(tool: PlatformMcpTool): string {
  const raw = tool.domain.trim().toLowerCase() || inferDomainFromName(tool.name);
  if (raw === 'projects') return 'project';
  if (raw.startsWith('plugin_')) {
    const pluginKey = raw.slice('plugin_'.length);
    return PLUGIN_DOMAIN_ALIASES[pluginKey] ?? raw;
  }
  return raw;
}

export function moduleLabelOf(key: string, language: Language): string {
  if (key.startsWith('plugin_')) {
    const pluginId = key.slice('plugin_'.length);
    return language === 'en' ? `Plugin · ${pluginId}` : `插件 · ${pluginId}`;
  }
  const label = MODULE_LABELS[key];
  if (label) return label[language];
  return language === 'en' ? key.replace(/_/g, ' ') : key;
}

export function groupPlatformTools(tools: PlatformMcpTool[], language: Language): PlatformToolGroup[] {
  const grouped = new Map<string, PlatformMcpTool[]>();
  for (const tool of tools) {
    const key = moduleKeyOf(tool);
    const list = grouped.get(key);
    if (list) list.push(tool);
    else grouped.set(key, [tool]);
  }
  const orderOf = (key: string): number => {
    const index = MODULE_ORDER.indexOf(key);
    return index >= 0 ? index : MODULE_ORDER.length;
  };
  return Array.from(grouped, ([key, list]) => ({
    key,
    label: moduleLabelOf(key, language),
    tools: list,
  })).sort((left, right) => {
    const orderDiff = orderOf(left.key) - orderOf(right.key);
    if (orderDiff !== 0) return orderDiff;
    return left.label.localeCompare(right.label, language === 'en' ? 'en' : 'zh-CN');
  });
}
