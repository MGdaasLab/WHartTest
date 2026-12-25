/**
 * 插件 → 宿主对话的「转交执行」通道（`host.openChat`）唯一实现（零依赖叶子模块）。
 *
 * 用法：插件 iframe 经 T2 桥请求 `host.openChat { prompt, autoSend? }`（manifest
 * `client.apiAllowlist` 必须精确声明），宿主先经服务端桥路由校验 + 留痕，然后把 handoff
 * 放进这里的待发队列，并派发可取消的 `wharttest:quickchat-handoff` 事件优先交给右侧快捷
 * 对话抽屉承接（抽屉可用时监听方取出队列、打开抽屉并 preventDefault；autoSend=false 仅
 * 预填草稿）；没人认领（未启用 / 无 ai.chat 权限 / 配置未就绪 / 正在完整对话页）时回退
 * 跳转 `/app/chat?chatHandoff=<id>`，ChatPage 按 id 取出（一次性），新会话自动发送
 * （autoSend=false 时仅预填草稿）。
 *
 * prompt 参数化通用能力：任意插件的「转交对话」弹窗都可以复用（UI 用例生成等后续同模式）。
 * prompt 不进 URL（长度不受查询串限制，也不落到地址栏/历史记录）；队列有界（8 条，FIFO 淘汰）。
 */

export interface PluginChatHandoffScope {
  pluginId: string;
  /** 任务会话标题（系统会话展示用；缺省由服务端回落「插件任务」，不从指令正文自动起标题）。 */
  title?: string;
  /** 任务级工具白名单（严格模式：会话只挂这里列出的平台工具，空 = 不挂任何工具）。 */
  tools?: string[];
  /** 转交 id：插件页把它写进占位行的 progress.handoffId，服务端据此在回合结束时让插件收口那一行。 */
  ref?: string;
}

export interface PluginChatHandoff {
  id: string;
  pluginId: string;
  prompt: string;
  autoSend: boolean;
  /** 可选执行节点 id：插件页已选执行节点时随转交继承到对话输入框与新会话 executionTarget。 */
  nodeId?: string;
  /** 系统会话标题（系统执行会话，列表带「系统」徽标）。 */
  title?: string;
  /** 本任务需要的工具白名单（渐进披露：只挂任务声明的工具，不注入 SOP / 技能 / 记忆）。 */
  tools?: string[];
}

export const PLUGIN_CHAT_HANDOFF_MAX_PROMPT_CHARS = 8000;
const PLUGIN_CHAT_HANDOFF_MAX_NODE_ID_CHARS = 128;
const PLUGIN_CHAT_HANDOFF_MAX_TITLE_CHARS = 80;
const PLUGIN_CHAT_HANDOFF_MAX_TOOLS = 64;
const PLUGIN_CHAT_HANDOFF_TOOL_NAME_RE = /^[A-Za-z0-9_.:\-]{1,128}$/;
// 转交引用：插件页自生成的占位行标识（与服务端 HANDOFF_REF_RE 同形状）。
// 页面在登记占位时就把它写进 progress.handoffId 并随 openChat 传入，会话从出生起就带着
// 这条链接——回合结束的收口不再依赖 openChat 之后的最佳努力回写（回写失败 / 回退跳页 /
// 页面中途被销毁时，占位行再也不会变成无法收口的孤儿，阻塞同范围重新发起整整一个租期）。
const PLUGIN_CHAT_HANDOFF_REF_RE = /^[A-Za-z0-9_.:\-]{1,80}$/;
const PLUGIN_CHAT_HANDOFF_QUEUE_LIMIT = 8;

const pendingHandoffs = new Map<string, PluginChatHandoff>();

/** PluginIframe 派发、useQuickChatEntry 监听的「抽屉承接」事件：detail 只带 handoffId。 */
export const PLUGIN_CHAT_HANDOFF_EVENT = 'wharttest:quickchat-handoff';

/**
 * 入队后派发可取消的抽屉承接事件（同步派发，监听方在同一拍认领）：快捷对话监听方认领时
 * preventDefault，返回 true = 已由抽屉承接（调用方不再跳页）；false = 没人认领，
 * 调用方回退 /app/chat?chatHandoff=<id> 深链（旧跳页行为）。detail 只带 id，不携带 prompt。
 */
export function dispatchPluginChatHandoffEvent(handoffId: string): boolean {
  if (typeof window === 'undefined' || typeof window.dispatchEvent !== 'function') return false;
  const event = new CustomEvent<{ handoffId: string }>(PLUGIN_CHAT_HANDOFF_EVENT, {
    detail: { handoffId },
    cancelable: true,
  });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

/** 抽屉承接的三种去向：抽屉新会话自动发送 / 抽屉仅预填草稿 / 无人承接回退完整对话页深链。 */
export type PluginChatHandoffDelivery = 'drawer-send' | 'drawer-draft' | 'fallback-navigate';

/**
 * 承接决策（纯函数，零依赖）：抽屉可用且实际取到 handoff 才由抽屉承接；
 * 抽屉不可用时不取队列（队列原样留给回退路径的 ChatPage 按 id 消费），autoSend=false 只预填草稿。
 */
export function resolvePluginChatHandoffDelivery(input: {
  handoff: PluginChatHandoff | null;
  drawerAvailable: boolean;
}): PluginChatHandoffDelivery {
  if (!input.drawerAvailable || !input.handoff) return 'fallback-navigate';
  return input.handoff.autoSend ? 'drawer-send' : 'drawer-draft';
}

/** 清洗插件提交的转交指令：剥控制字符（保留换行 / 制表）、trim、限长；空串视为无效。 */
export function sanitizePluginChatHandoffPrompt(raw: unknown): string | null {
  const text = typeof raw === 'string' ? raw : '';
  const cleaned: string[] = [];
  for (const char of text) {
    const code = char.charCodeAt(0);
    // 保留换行 / 制表；剥掉其余 C0、DEL 与 C1 控制字符。
    if ((code === 9 || code === 10 || (code >= 32 && code !== 127)) && !(code >= 128 && code <= 159)) {
      cleaned.push(char);
    }
  }
  const prompt = cleaned.join('').trim().slice(0, PLUGIN_CHAT_HANDOFF_MAX_PROMPT_CHARS);
  return prompt || null;
}

/** 清洗可选执行节点 id：剥控制字符、trim、限长；空串或非字符串返回 undefined。 */
export function sanitizePluginChatHandoffNodeId(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const cleaned: string[] = [];
  for (const char of raw) {
    const code = char.charCodeAt(0);
    if (code >= 32 && code !== 127 && !(code >= 128 && code <= 159)) {
      cleaned.push(char);
    }
  }
  const nodeId = cleaned.join('').trim().slice(0, PLUGIN_CHAT_HANDOFF_MAX_NODE_ID_CHARS);
  return nodeId || undefined;
}

/** 清洗可选标题：剥控制字符、压空白、限长；空串或非字符串返回 undefined。 */
export function sanitizePluginChatHandoffTitle(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const cleaned: string[] = [];
  for (const char of raw) {
    const code = char.charCodeAt(0);
    if (code >= 32 && code !== 127 && !(code >= 128 && code <= 159)) {
      cleaned.push(char);
    }
  }
  const title = cleaned.join('').trim().replace(/\s+/g, ' ').slice(0, PLUGIN_CHAT_HANDOFF_MAX_TITLE_CHARS);
  return title || undefined;
}

/** 清洗可选工具白名单：只留合法注册名、去重、限条数；非数组返回 undefined。 */
export function sanitizePluginChatHandoffTools(raw: unknown): string[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const tools: string[] = [];
  for (const item of raw) {
    if (tools.length >= PLUGIN_CHAT_HANDOFF_MAX_TOOLS) break;
    if (typeof item !== 'string') continue;
    const name = item.trim();
    if (!name || !PLUGIN_CHAT_HANDOFF_TOOL_NAME_RE.test(name) || tools.includes(name)) continue;
    tools.push(name);
  }
  return tools;
}

/** 清洗可选转交引用：只留形状合法的字符串；空串或非法形状返回 undefined（宿主自行生成）。 */
export function sanitizePluginChatHandoffRef(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const ref = raw.trim();
  return ref && PLUGIN_CHAT_HANDOFF_REF_RE.test(ref) ? ref : undefined;
}

/**
 * 校验并组装 handoff 输入：非法（prompt 空 / 超限后仍空 / pluginId 空）返回 null，
 * 由调用方转成可读错误——不做静默降级。
 */
export function preparePluginChatHandoff(
  params: unknown,
  pluginId: string,
): { prompt: string; autoSend: boolean; nodeId?: string; title?: string; tools?: string[]; ref?: string } | null {
  const raw = (params && typeof params === 'object' ? params : {}) as Record<string, unknown>;
  const prompt = sanitizePluginChatHandoffPrompt(raw.prompt);
  if (!prompt) return null;
  const pid = typeof pluginId === 'string' ? pluginId.trim() : '';
  if (!pid) return null;
  const nodeId = sanitizePluginChatHandoffNodeId(raw.nodeId);
  const title = sanitizePluginChatHandoffTitle(raw.title);
  const tools = sanitizePluginChatHandoffTools(raw.tools);
  const ref = sanitizePluginChatHandoffRef(raw.ref);
  return {
    prompt,
    autoSend: raw.autoSend !== false,
    ...(nodeId ? { nodeId } : {}),
    ...(title ? { title } : {}),
    ...(tools ? { tools } : {}),
    ...(ref ? { ref } : {}),
  };
}

export function newPluginChatHandoffId(): string {
  const cryptoObj = typeof crypto !== 'undefined' ? crypto : undefined;
  if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
    return `handoff-${cryptoObj.randomUUID()}`;
  }
  return `handoff-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

/** 校验通过后入队（有界 FIFO；同 id 覆盖）。 */
export function stagePluginChatHandoff(handoff: Omit<PluginChatHandoff, 'id'> & { id?: string }): PluginChatHandoff {
  const nodeId = sanitizePluginChatHandoffNodeId(handoff.nodeId);
  const title = sanitizePluginChatHandoffTitle(handoff.title);
  const tools = sanitizePluginChatHandoffTools(handoff.tools);
  const full: PluginChatHandoff = {
    id: handoff.id || newPluginChatHandoffId(),
    pluginId: handoff.pluginId,
    prompt: handoff.prompt,
    autoSend: handoff.autoSend !== false,
    ...(nodeId ? { nodeId } : {}),
    ...(title ? { title } : {}),
    ...(tools ? { tools } : {}),
  };
  pendingHandoffs.set(full.id, full);
  while (pendingHandoffs.size > PLUGIN_CHAT_HANDOFF_QUEUE_LIMIT) {
    const oldest = pendingHandoffs.keys().next().value;
    if (oldest === undefined) break;
    pendingHandoffs.delete(oldest);
  }
  return full;
}

/** 按 id 一次性取出（取出即删，防止重复发送）：快捷对话抽屉认领与 ChatPage 回退路径共用。 */
export function takePluginChatHandoff(id: string): PluginChatHandoff | null {
  const key = (id || '').trim();
  if (!key) return null;
  const handoff = pendingHandoffs.get(key) ?? null;
  if (handoff) pendingHandoffs.delete(key);
  return handoff;
}

/** 转交 → 新建系统会话范围（与 ChatPage.api 的 ChatHandoffScope 同形）。 */
export function pluginChatHandoffScope(handoff: PluginChatHandoff): PluginChatHandoffScope {
  return {
    pluginId: handoff.pluginId,
    // 转交 id 随会话落到服务端（handoff.ref）：回合结束时平台按它找到插件为这次转交登记的占位行
    // 并收口——会话在任务工具认领之前被停止 / 出错 / 没执行就结束时，那一行不再等 150 秒租期。
    ref: handoff.id,
    ...(handoff.title ? { title: handoff.title } : {}),
    ...(handoff.tools ? { tools: [...handoff.tools] } : {}),
  };
}

/** 测试隔离 / 登出清理。 */
export function clearPluginChatHandoffs(): void {
  pendingHandoffs.clear();
}

