/**
 * 账号设置（右上角头像菜单 →「账号设置」弹窗）的零依赖叶子模块：分区清单、旧页面深链的落点、
 * 打开 / 关闭的请求通道。宿主壳层、路由表、新手指引与 node:test 单测共用，不 import 任何模块。
 *
 * 账号设置收纳只属于当前登录账号的设置：外观与语言（主题 / 语言 / 密度 / 日期格式）、对话形象
 * （快捷对话入口与形象）、通知设置（个人提醒方式与订阅）、修改密码，以及三个个人资源分区：
 * API 密钥、MCP 服务器、工具默认权限——全部登录即可，不设权限点（2026-12-23 起；MCP 服务器分区
 * 内部的服务启停与对外工具开关是全局配置，由分区自己按 ai.mcp.view / ai.mcp.edit 显隐）。
 * 平台级的设置不在这里——通知管理（通道 / 策略 / 发送记录）仍在「系统管理」子菜单。
 */

export type PersonalSettingsSection =
  | 'appearance'
  | 'quickchat'
  | 'notifications'
  | 'password'
  | 'apikeys'
  | 'mcpserver'
  | 'approvals';

export const PERSONAL_SETTINGS_SECTIONS: readonly PersonalSettingsSection[] = [
  'appearance',
  'quickchat',
  'notifications',
  'password',
  'apikeys',
  'mcpserver',
  'approvals',
];

/** 路由 id → 账号设置分区：原「外观与语言」「对话形象」「API 密钥」「MCP 服务器」「工具默认权限」
 * 页面的地址保留为深链落点，命中即打开弹窗的对应分区。 */
const ENTRY_SECTIONS: Readonly<Record<string, PersonalSettingsSection>> = {
  'settings-appearance': 'appearance',
  'settings-quickchat': 'quickchat',
  'settings-apikeys': 'apikeys',
  'settings-mcp-server': 'mcpserver',
  'settings-approvals': 'approvals',
};

/** 该路由是否只是账号设置的深链落点（不渲染独立页面，命中即打开弹窗的对应分区）。 */
export function personalSettingsSectionOfRoute(routeId: string): PersonalSettingsSection | null {
  return ENTRY_SECTIONS[routeId] ?? null;
}

/** 路由 id 集合（路由表登记 hidden 深链路由时用）。 */
export const PERSONAL_SETTINGS_ENTRY_ROUTE_IDS: readonly string[] = Object.keys(ENTRY_SECTIONS);

export type PersonalSettingsRequest =
  | { type: 'open'; section: PersonalSettingsSection }
  | { type: 'close' };

const requestListeners = new Set<(request: PersonalSettingsRequest) => void>();

/**
 * 请求打开账号设置弹窗并停在某个分区（头像菜单 / 命令面板 / 深链落点 / 新手指引都走这里）。
 * 弹窗已打开时只切分区，不重挂。没有宿主监听（登录页等没有壳层的地方）时什么也不发生。
 */
export function requestPersonalSettings(section: PersonalSettingsSection = 'appearance'): void {
  for (const listener of [...requestListeners]) listener({ type: 'open', section });
}

/** 请求收起账号设置弹窗（例如新手指引离开对话形象步骤时）。 */
export function requestPersonalSettingsClose(): void {
  for (const listener of [...requestListeners]) listener({ type: 'close' });
}

export function subscribePersonalSettings(
  listener: (request: PersonalSettingsRequest) => void,
): () => void {
  requestListeners.add(listener);
  return () => {
    requestListeners.delete(listener);
  };
}

/**
 * 「账号设置弹窗已打开」的订阅与当前状态：新手指引据此从导航步骤推进到弹窗内的步骤
 * （不再看地址栏——深链落点打开弹窗后地址会换回原来那一页）。
 * 除订阅外还能同步读到「此刻停在哪个分区」：弹窗的打开与指引的订阅可能落在同一次提交里，
 * 谁先执行不保证，只靠事件会漏掉那一下。
 */
const openedListeners = new Set<(section: PersonalSettingsSection) => void>();
let openedSection: PersonalSettingsSection | null = null;

export function notifyPersonalSettingsOpened(section: PersonalSettingsSection): void {
  openedSection = section;
  for (const listener of [...openedListeners]) listener(section);
}

export function notifyPersonalSettingsClosed(): void {
  openedSection = null;
}

/** 账号设置弹窗此刻停住的分区；没打开回 null。 */
export function openedPersonalSettingsSection(): PersonalSettingsSection | null {
  return openedSection;
}

export function subscribePersonalSettingsOpened(
  listener: (section: PersonalSettingsSection) => void,
): () => void {
  openedListeners.add(listener);
  return () => {
    openedListeners.delete(listener);
  };
}
