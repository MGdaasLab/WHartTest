/**
 * 快捷对话设置接口封装（settings-quickchat，契约 settings.quickchat@1）。
 *
 * 入口位置（悬浮入口 / 顶栏）与入口形象（内置 + AI / 手动代码定制）全部由
 * /api/v1/ai/quickchat-config 驱动：
 *   GET    /api/v1/ai/quickchat-config
 *   PUT    /api/v1/ai/quickchat-config            { mode?, avatarId? }
 *   POST   /api/v1/ai/quickchat-config/avatars
 *   PUT    /api/v1/ai/quickchat-config/avatars/{id}
 *   DELETE /api/v1/ai/quickchat-config/avatars/{id}
 *   POST   /api/v1/ai/quickchat-config/generate-avatar  { prompt }
 *   POST   /api/v1/ai/quickchat-config/reset
 */
import type { Language } from '../../../../host/ThemeProvider';
import { ApiError, api, type ApiRequestInit } from '../../../../lib/api';
import { routingModelOf } from '../models/ProviderPool';

const BASE = '/api/v1/ai/quickchat-config';

export const QUICK_CHAT_CHANGED_EVENT = 'wharttest:quickchat-changed';
export const QUICK_CHAT_FAB_RESET_EVENT = 'wharttest:quickchat-fab-reset';

function notifyQuickChatChanged(config: QuickChatConfig): QuickChatConfig {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(QUICK_CHAT_CHANGED_EVENT, { detail: config }));
  }
  return config;
}

function notifyQuickChatFabReset(): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(QUICK_CHAT_FAB_RESET_EVENT));
  }
}

export type QuickChatMode = 'floating' | 'topbar';
export type QuickChatRenderType = 'preset' | 'svg' | 'html' | 'image';
export type QuickChatShape = 'capsule' | 'cube' | 'circle' | 'bubble' | 'badge' | 'free';

export interface QuickChatAvatar {
  id: string;
  name: string;
  renderType: QuickChatRenderType;
  shape: QuickChatShape;
  /** 后端图标名（sparkles / bot / brain / message / zap / wand / shield-check）。 */
  icon: string;
  /** 形象主色；为空时前端回落到 --accent。 */
  color: string;
  size?: number;
  width?: number;
  height?: number;
  builtin: boolean;
  prompt?: string;
  description?: string;
  code?: string;
  topbarCode?: string;
  imageUrl?: string;
}

export interface QuickChatAvatarInput {
  name: string;
  renderType: QuickChatRenderType;
  shape?: QuickChatShape;
  icon?: string;
  color?: string;
  size?: number | null;
  width?: number | null;
  height?: number | null;
  code?: string;
  imageUrl?: string;
  description?: string;
  activate?: boolean;
}

export interface QuickChatAvatarMutationResult {
  avatar: QuickChatAvatar;
  config: QuickChatConfig;
}

export interface QuickChatConfig {
  mode: QuickChatMode;
  userId: string;
  selectedAvatarId: string;
  selectedAvatar: QuickChatAvatar;
  builtinAvatars: QuickChatAvatar[];
  customAvatars: QuickChatAvatar[];
}

export const QUICK_CHAT_DRAFT_EVENT = 'wharttest:quickchat-draft';

export interface QuickChatDraftPreview {
  mode: QuickChatMode;
  avatar: QuickChatAvatar;
}

/** 设置页未保存草稿的实时入口预览事件；只更新入口外观，不落库。 */
export function notifyQuickChatDraft(draft: QuickChatDraftPreview | null): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(QUICK_CHAT_DRAFT_EVENT, { detail: draft }));
  }
}

export interface QuickChatModelInfo {
  /** 模块路由里的模块名（固定取 llm_chat）。 */
  moduleName: string;
  /** 生效模型（模块未单独配置时为继承的默认模型）；模型池为空时为空串。 */
  effectiveModel: string;
  /** 路由来源：继承默认 / 独立配置；模型池为空时为「未配置」。 */
  source: string;
  /** 生效模型的系统提示词；后端没配时为空串。 */
  prompt: string;
  /** 模型池里是否有任何模型；false 时页面展示"去新增模型"的空态而不是假模型名。 */
  configured: boolean;
}

const MODES: readonly QuickChatMode[] = ['floating', 'topbar'];
const RENDER_TYPES: readonly QuickChatRenderType[] = ['preset', 'svg', 'html', 'image'];
const SHAPES: readonly QuickChatShape[] = ['capsule', 'cube', 'circle', 'bubble', 'badge', 'free'];

export const QUICK_CHAT_MODE_LABELS: Record<Language, Record<QuickChatMode, string>> = {
  zh: {
    floating: '悬浮入口',
    topbar: '顶栏入口',
  },
  en: {
    floating: 'Floating button',
    topbar: 'Top bar',
  },
};

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

function asText(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function asRenderType(value: unknown): QuickChatRenderType {
  const rt = asText(value).toLowerCase() as QuickChatRenderType;
  return RENDER_TYPES.includes(rt) ? rt : 'preset';
}

function asShape(value: unknown, fallback: QuickChatShape = 'circle'): QuickChatShape {
  const shape = asText(value).toLowerCase() as QuickChatShape;
  return SHAPES.includes(shape) ? shape : fallback;
}

function parsePositivePx(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? Math.round(value) : undefined;
}

export function normalizeAvatar(raw: unknown, builtin = false): QuickChatAvatar | null {
  const item = asRecord(raw);
  const id = asText(item.id);
  if (!id) return null;
  const renderType = asRenderType(item.renderType);
  const fallbackShape: QuickChatShape = renderType === 'svg' || renderType === 'html' ? 'free' : 'circle';
  const prompt = asText(item.prompt);
  const description = asText(item.description);
  const code = typeof item.code === 'string' ? item.code.trim() : '';
  const topbarCode = typeof item.topbarCode === 'string' ? item.topbarCode.trim() : '';
  const imageUrl = asText(item.imageUrl);
  const rawSize = parsePositivePx(item.size);
  const rawWidth = parsePositivePx(item.width);
  const rawHeight = parsePositivePx(item.height);
  return {
    id,
    name: asText(item.name) || id,
    renderType,
    shape: asShape(item.shape, fallbackShape),
    icon: asText(item.icon) || 'sparkles',
    color: asText(item.color),
    ...(rawSize !== undefined ? { size: rawSize } : {}),
    ...(rawWidth !== undefined ? { width: rawWidth } : {}),
    ...(rawHeight !== undefined ? { height: rawHeight } : {}),
    builtin: typeof item.builtin === 'boolean' ? item.builtin : builtin,
    ...(prompt ? { prompt } : {}),
    ...(description ? { description } : {}),
    ...(code ? { code } : {}),
    ...(topbarCode ? { topbarCode } : {}),
    ...(imageUrl ? { imageUrl } : {}),
  };
}

function normalizeAvatarList(raw: unknown, builtin: boolean): QuickChatAvatar[] {
  if (!Array.isArray(raw)) return [];
  const seen = new Set<string>();
  return raw
    .map((item) => normalizeAvatar(item, builtin))
    .filter((item): item is QuickChatAvatar => {
      // 同一描述重复生成时后端会追加相同 id 的形象，这里按 id 去重保证前端 key 唯一。
      if (!item || seen.has(item.id)) return false;
      seen.add(item.id);
      return true;
    });
}

export function normalizeConfig(raw: unknown): QuickChatConfig {
  const body = asRecord(raw);
  const builtinAvatars = normalizeAvatarList(body.builtinAvatars, true);
  const customAvatars = normalizeAvatarList(body.customAvatars, false);
  const all = [...builtinAvatars, ...customAvatars];
  const selectedId = asText(body.selectedAvatarId);
  const selectedAvatar =
    normalizeAvatar(body.selectedAvatar) ??
    all.find((avatar) => avatar.id === selectedId) ??
    all[0];
  if (!selectedAvatar) {
    throw new ApiError('快捷对话配置缺少可用的对话形象', 0, raw);
  }
  const mode = asText(body.mode) as QuickChatMode;
  return {
    mode: MODES.includes(mode) ? mode : 'floating',
    userId: asText(body.userId),
    selectedAvatarId: selectedId || selectedAvatar.id,
    selectedAvatar,
    builtinAvatars,
    customAvatars,
  };
}

function requestConfig(path: string, init: ApiRequestInit = {}): Promise<QuickChatConfig> {
  return api.request<unknown>(path, init).then(normalizeConfig);
}

function normalizeAvatarMutation(raw: unknown): QuickChatAvatarMutationResult {
  const body = asRecord(raw);
  const config = normalizeConfig(body.config);
  const avatar = normalizeAvatar(body.avatar) ?? config.selectedAvatar;
  return { avatar, config: notifyQuickChatChanged(config) };
}

export const quickChatApi = {
  get(): Promise<QuickChatConfig> {
    return requestConfig(BASE);
  },

  save(patch: { mode?: QuickChatMode; avatarId?: string }): Promise<QuickChatConfig> {
    return requestConfig(BASE, { method: 'PUT', json: patch }).then(notifyQuickChatChanged);
  },

  createAvatar(payload: QuickChatAvatarInput): Promise<QuickChatAvatarMutationResult> {
    return api
      .request<unknown>(`${BASE}/avatars`, { method: 'POST', json: payload })
      .then(normalizeAvatarMutation);
  },

  updateAvatar(avatarId: string, payload: QuickChatAvatarInput): Promise<QuickChatAvatarMutationResult> {
    return api
      .request<unknown>(`${BASE}/avatars/${encodeURIComponent(avatarId)}`, {
        method: 'PUT',
        json: payload,
      })
      .then(normalizeAvatarMutation);
  },

  async generateAvatar(prompt: string): Promise<QuickChatAvatar> {
    const raw = await api.request<unknown>(`${BASE}/generate-avatar`, {
      method: 'POST',
      json: { prompt },
    });
    const avatar = normalizeAvatar(raw);
    if (!avatar) throw new ApiError('形象生成返回异常，请重试', 0, raw);
    return avatar;
  },

  reset(): Promise<QuickChatConfig> {
    return requestConfig(`${BASE}/reset`, { method: 'POST' }).then((config) => {
      notifyQuickChatFabReset();
      return notifyQuickChatChanged(config);
    });
  },

  deleteAvatar(avatarId: string): Promise<QuickChatConfig> {
    return requestConfig(`${BASE}/avatars/${encodeURIComponent(avatarId)}`, {
      method: 'DELETE',
    }).then(notifyQuickChatChanged);
  },
};

export function hasQuickChatAvatarUpdate(
  toolCalls?: Array<{ name?: string; status?: string }>,
): boolean {
  if (!Array.isArray(toolCalls) || toolCalls.length === 0) return false;
  return toolCalls.some((call) => {
    const name = String(call?.name || '');
    const status = String(call?.status || '');
    return name.includes('quickchat_set_avatar') && status !== 'denied' && status !== 'pending_approval';
  });
}

export async function syncQuickChatConfig(): Promise<QuickChatConfig | null> {
  try {
    const config = await quickChatApi.get();
    return notifyQuickChatChanged(config);
  } catch {
    return null;
  }
}

function localizeRouteModuleName(raw: string, language: Language): string {
  if (language === 'en' && (!raw || raw === 'LLM 对话')) return 'LLM Chat';
  return raw || (language === 'en' ? 'LLM Chat' : 'LLM 对话');
}

function localizeRouteSource(raw: string, configured: boolean, language: Language): string {
  if (!configured) return language === 'en' ? 'Not configured' : '未配置';
  if (language === 'en') {
    if (!raw || raw === '继承默认') return 'Inherited';
    if (raw === '独立配置') return 'Dedicated';
    if (raw === '未配置') return 'Not configured';
    return raw;
  }
  return raw || '继承默认';
}

/**
 * 内置快捷对话形象的显示名按界面语言展示（WHTEST-2580，口径同 localizeRouteModuleName）：
 * 服务端种子名是中文，按稳定的内置 id 映射；自定义形象的名字是用户数据，原样返回。
 */
const BUILTIN_AVATAR_NAMES: Record<Language, Record<string, string>> = {
  zh: {
    'capsule-star': '星蓝',
    'shield-guard': '盾牌守卫小宝',
    'jelly-spirit': '软胶放大镜小精灵',
  },
  en: {
    'capsule-star': 'Star Blue',
    'shield-guard': 'Shield Guard',
    'jelly-spirit': 'Jelly Sprite',
  },
};

export function localizedAvatarName(avatar: Pick<QuickChatAvatar, 'id' | 'name' | 'builtin'>, language: Language): string {
  if (!avatar.builtin) return avatar.name;
  return BUILTIN_AVATAR_NAMES[language][avatar.id] ?? avatar.name;
}

/** 快捷对话走「LLM 对话」模块路由：只读展示生效模型与系统提示词。 */
export async function fetchQuickChatModelInfo(language: Language = 'zh'): Promise<QuickChatModelInfo> {
  const [routingRaw, modelsRaw] = await Promise.all([
    api.request<unknown>('/api/v1/ai/module-routing'),
    api.request<unknown>('/api/v1/ai/models'),
  ]);
  const routingItems = asRecord(routingRaw).items;
  const routingList = Array.isArray(routingItems) ? routingItems.map(asRecord) : [];
  const route =
    routingList.find((item) => asText(item.module) === 'llm_chat') ?? routingList[0] ?? {};

  const modelItems = asRecord(modelsRaw).items;
  const models = Array.isArray(modelItems) ? modelItems.map(asRecord) : [];
  const configured = models.length > 0;
  // 路由值可能是记录 ID（同名模型并存时），也可能是旧数据里的模型名：先按记录 ID 精确解析那条记录，
  // 解析不到再退回名称（WHTEST-1242）——生效模型显示模型名而不是记录 ID，系统提示词也取被点名的那一条。
  const routed = routingModelOf(asText(route.selectedModel), models);
  // 模型池为空时后端返回的 effectiveModel 只是「未配置模型」占位：统一折成空态，
  // 由页面引导去「模型配置」新增模型，而不是把占位文案当成真实模型展示。
  const effectiveModel = configured
    ? asText(routed?.name) ||
      asText(route.effectiveModel) ||
      (language === 'en' ? 'Follow default model' : '跟随默认模型')
    : '';
  const matched = configured
    ? routed ??
      models.find((item) => asText(item.name) === effectiveModel) ??
      models.find((item) => item.isDefault === true) ??
      {}
    : {};

  return {
    moduleName: localizeRouteModuleName(asText(route.name), language),
    effectiveModel,
    source: localizeRouteSource(asText(route.source), configured, language),
    prompt: asText(matched.systemPrompt),
    configured,
  };
}

export function describeQuickChatError(error: unknown, language: Language = 'zh'): string {
  const en = language === 'en';
  if (error instanceof ApiError) {
    if (error.code === 'empty_avatar_name') {
      return en ? 'Please enter an avatar name' : '请输入形象名称';
    }
    if (error.code === 'empty_avatar_prompt') {
      return en ? 'Describe the avatar you want first' : '请先描述你想要的形象';
    }
    if (error.code === 'invalid_quickchat_mode') {
      return en
        ? 'This entry mode is not supported yet; refresh and try again'
        : '入口位置暂不支持该模式，请刷新后重试';
    }
    if (error.code === 'avatar_not_found') {
      return en
        ? 'Selected avatar no longer exists; pick another or refresh'
        : '所选形象已不存在，请重新选择或刷新';
    }
    if (error.code === 'invalid_avatar_code' || error.code === 'invalid_avatar_type') {
      return error.message || (en ? 'Invalid avatar code' : '形象代码不合法，请检查后重试');
    }
    if (error.code === 'invalid_avatar_image') {
      return error.message || (en ? 'Invalid avatar image URL' : '图片地址不合法');
    }
    if (error.code === 'builtin_avatar_readonly') {
      return en ? 'Built-in avatars cannot be modified or deleted' : '内置形象不可编辑或删除';
    }
    if (error.status === 401) {
      return en ? 'Session expired; please sign in again' : '登录状态已失效，请重新登录';
    }
    return error.message || (en ? 'Request failed; please try again later' : '请求失败，请稍后重试');
  }
  if (error instanceof Error && error.message) return error.message;
  return en ? 'Request failed; please try again later' : '请求失败，请稍后重试';
}
