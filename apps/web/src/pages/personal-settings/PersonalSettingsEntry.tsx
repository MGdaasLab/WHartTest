/**
 * 原「外观与语言」「对话形象」「API 密钥」「MCP 服务器」「工具默认权限」页面的路由落点
 * （/settings/appearance、/settings/quickchat、/settings/apikeys、/settings/mcp-server、/settings/approvals）。
 *
 * 它们不再是独立页面：这些入口已收进右上角头像菜单的「账号设置」弹窗，地址只为深链 / 书签 /
 * 通知里的链接保留——命中后停在进来前的那一页，打开账号设置并停在对应分区。
 */
import { useEffect } from 'react';
import { navigate } from '../../router';
import { requestPersonalSettings, type PersonalSettingsSection } from '../../host/personalSettings';
import { getChatReturnPath } from '../chat/chatReturnTarget';

function PersonalSettingsEntry({ section }: { section: PersonalSettingsSection }) {
  useEffect(() => {
    // 先把地址换回进来前的那一页（替换历史，不把这个落点留在后退栈里），再打开弹窗：
    // 弹窗记下的「打开时所在页面」就是那一页，页面之后切走时弹窗照常收起。
    navigate(getChatReturnPath(), true);
    requestPersonalSettings(section);
  }, [section]);
  return null;
}

/** /settings/appearance：打开账号设置 → 外观与语言。 */
export function AppearanceEntry() {
  return <PersonalSettingsEntry section="appearance" />;
}

/** /settings/quickchat：打开账号设置 → 对话形象。 */
export function QuickChatEntry() {
  return <PersonalSettingsEntry section="quickchat" />;
}

/** /settings/apikeys：打开账号设置 → API 密钥（登录即可）。 */
export function ApiKeyEntry() {
  return <PersonalSettingsEntry section="apikeys" />;
}

/** /settings/mcp-server：打开账号设置 → MCP 服务器（登录即可）。 */
export function McpServerEntry() {
  return <PersonalSettingsEntry section="mcpserver" />;
}

/** /settings/approvals：打开账号设置 → 工具默认权限（登录即可）。 */
export function ApprovalsEntry() {
  return <PersonalSettingsEntry section="approvals" />;
}
