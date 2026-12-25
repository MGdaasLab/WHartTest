import { useCallback, useEffect, useMemo, useState, useSyncExternalStore } from 'react';
import { ApiError, api, getToken, WRITE_SUCCEEDED_EVENT } from '../../lib/api';
import type { Language } from '../../host/ThemeProvider';
import { formatOperationTs } from '../security/OperationLogs.api';
import { ntfCopy } from './Notifications.copy';
import type { TableSortDir } from '../../components/table';

const BASE = '/api/v1/notifications';

/** 通知中心（铃铛）与发送记录页共用的分页大小。 */
export const NOTIFICATION_PAGE_SIZE = 20;

export interface Bilingual {
  zh: string;
  en: string;
}

export type ChannelKind = 'inapp' | 'email' | 'webhook';
export type NotificationLevel = 'info' | 'warning' | 'critical';
export type RecipientMode = 'all' | 'roles' | 'orgs' | 'users' | 'actor';
/** sent / failed 是终态；sending 首次发送中；retrying 失败后等待重试。 */
export type DisplayStatus = 'sent' | 'failed' | 'sending' | 'retrying';

export interface EmailChannelView {
  host: string;
  port: number;
  security: 'ssl' | 'starttls' | 'none' | string;
  username: string;
  fromAddress: string;
  fromName: string;
  recipients: string[];
  hasPassword: boolean;
  passwordMasked: string;
}

export interface WebhookChannelView {
  /** 已脱敏的地址：敏感查询参数与长路径令牌只留掩码。 */
  url: string;
  urlHost: string;
  contentType: string;
  payloadTemplate: string;
  timeoutSeconds: number;
  headerNames: string[];
  hasHeaders: boolean;
  hasSecret: boolean;
  secretMasked: string;
}

export interface NotificationChannel {
  id: string;
  kind: ChannelKind;
  name: string;
  enabled: boolean;
  /** 站内信：内置单例，恒启用，不可编辑 / 删除。 */
  builtin: boolean;
  config: EmailChannelView | WebhookChannelView | Record<string, never>;
  ruleCount: number;
  lastTriggeredAt: string;
  triggerCount: number;
  createdAt: string;
  updatedAt: string;
}

export interface ChannelPayload {
  kind: ChannelKind;
  name: string;
  config: Record<string, unknown>;
  enabled?: boolean;
}

export interface RuleRecipients {
  mode: RecipientMode;
  users: string[];
  roles: string[];
  orgs: string[];
}

export interface NotificationRule {
  id: string;
  name: string;
  enabled: boolean;
  events: string[];
  channels: string[];
  recipients: RuleRecipients;
  /** default = 跟随事件自身的默认级别。 */
  level: 'default' | NotificationLevel | string;
  title: string;
  body: string;
  dedupeMinutes: number;
  lastTriggeredAt: string;
  triggerCount: number;
  createdAt: string;
  updatedAt: string;
}

/** 策略视图里引用的规则摘要（接口字段；页面不展示它，自定义策略以「自定义」行单独列出）。 */
export interface PolicyRuleRef {
  id: string;
  name: string;
  enabled: boolean;
}

/** 平台内置默认通知的一行（页面上「通知策略」表的「内置」行）：某类事件的开关与当事人（只列有默认受众的事件）。 */
export interface NotificationPolicyItem {
  key: string;
  group: string;
  label: Bilingual;
  self: Bilingual;
  subject: PolicySubject | string;
  enabled: boolean;
  rules: PolicyRuleRef[];
}

export interface NotificationPolicy {
  items: NotificationPolicyItem[];
}

export interface NotificationDelivery {
  id: string;
  channelId: string;
  channelKind: ChannelKind | string;
  channelName: string;
  ruleId: string;
  ruleName: string;
  event: string;
  group: string;
  level: NotificationLevel | string;
  target: string;
  title: string;
  body: string;
  link: string;
  status: 'pending' | 'sending' | 'sent' | 'failed' | string;
  displayStatus: DisplayStatus;
  readAt: string;
  repeatCount: number;
  attemptCount: number;
  nextAttemptAt: string;
  lastError: string;
  latencyMs: number | null;
  createdAt: string;
  sentAt: string;
  payload: Record<string, unknown>;
}

export interface LogSummary {
  pending: number;
  failed: number;
  sentToday: number;
}

export interface DeliveryPage {
  items: NotificationDelivery[];
  total: number;
  page: number;
  pageSize: number;
  /** PG 不可用时的降级结果：只包含内存缓冲里的记录。 */
  degraded?: boolean;
  summary?: LogSummary;
}

export interface InboxPage {
  items: NotificationDelivery[];
  total: number;
  page: number;
  pageSize: number;
  /** 本人的全部未读站内信数（不受当前筛选影响），与列表来自同一次读取。 */
  unread: number;
  degraded?: boolean;
}

/** 事件默认受众：actor = 发起人、target_user = 被操作本人、project_members = 项目成员。 */
export type PolicySubject = 'actor' | 'target_user' | 'project_members';

export interface EventCatalogEntry {
  key: string;
  group: string;
  label: Bilingual;
  level: NotificationLevel;
  link: string;
  subject: PolicySubject | string;
  /** 当事人视角的事件文案（个人通知设置的行名）。 */
  self: Bilingual;
}

export interface NotificationMeta {
  channelKinds: Array<{ key: ChannelKind; label: Bilingual; builtin: boolean }>;
  inappChannelId: string;
  recipientModes: Array<{ key: RecipientMode; label: Bilingual }>;
  levels: Array<{ key: 'default' | NotificationLevel; label: Bilingual }>;
  events: {
    groups: Array<{ key: string; label: Bilingual }>;
    events: EventCatalogEntry[];
    levels: NotificationLevel[];
  };
  limits: {
    maxAttempts: number;
    retryDelaysSeconds: number[];
    maxRecipients: number;
    retentionDays: number;
  };
}

export interface RecipientOption {
  id: string;
  name: string;
  email?: string;
  status?: string;
  memberCount?: number;
  parent?: string;
}

export type DeliverySortKey =
  | 'createdAt'
  | 'channelName'
  | 'event'
  | 'target'
  | 'status'
  | 'attemptCount'
  | 'lastError';
export type DeliverySortDir = TableSortDir;

export interface DeliveryQuery {
  channel: string;
  status: string;
  keyword: string;
  sortBy?: DeliverySortKey;
  sortDir?: DeliverySortDir;
  page: number;
  pageSize: number;
}

export interface ReadableError {
  status: number;
  message: string;
}

export interface ChannelTestResult {
  ok: boolean;
  latencyMs: number;
  detail: string;
  deliveryId: string;
}

function encodeId(id: string): string {
  return encodeURIComponent(id);
}

function deliveryParams(query: Omit<DeliveryQuery, 'page' | 'pageSize'>): URLSearchParams {
  const params = new URLSearchParams();
  const keyword = query.keyword.trim();
  if (keyword) params.set('keyword', keyword);
  if (query.channel) params.set('channel', query.channel);
  if (query.status) params.set('status', query.status);
  if (query.sortBy) params.set('sort_by', query.sortBy);
  if (query.sortDir) params.set('sort_dir', query.sortDir);
  return params;
}

export const notificationsApi = {
  meta: () => api.request<NotificationMeta>(`${BASE}/meta`),

  channels: () => api.request<{ items: NotificationChannel[]; total: number }>(`${BASE}/channels`),
  createChannel: (payload: ChannelPayload) =>
    api.request<NotificationChannel>(`${BASE}/channels`, { method: 'POST', json: payload }),
  updateChannel: (id: string, payload: Partial<ChannelPayload>) =>
    api.request<NotificationChannel>(`${BASE}/channels/${encodeId(id)}`, { method: 'PUT', json: payload }),
  toggleChannel: (id: string, enabled: boolean) =>
    api.request<NotificationChannel>(`${BASE}/channels/${encodeId(id)}/toggle`, {
      method: 'POST',
      json: { enabled },
    }),
  deleteChannel: (id: string) =>
    api.request<{ ok: boolean; deletedChannelId: string; affectedRules: number }>(
      `${BASE}/channels/${encodeId(id)}`,
      { method: 'DELETE' },
    ),
  /** 测试发送：已保存的通道传 channelId，草稿传 kind + config（密钥以请求体为准）。 */
  testChannel: (payload: Record<string, unknown>) =>
    api.request<ChannelTestResult>(`${BASE}/channels/test`, { method: 'POST', json: payload }),

  rules: () => api.request<{ items: NotificationRule[]; total: number }>(`${BASE}/rules`),
  createRule: (payload: Record<string, unknown>) =>
    api.request<NotificationRule>(`${BASE}/rules`, { method: 'POST', json: payload }),
  updateRule: (id: string, payload: Record<string, unknown>) =>
    api.request<NotificationRule>(`${BASE}/rules/${encodeId(id)}`, { method: 'PUT', json: payload }),
  toggleRule: (id: string, enabled: boolean) =>
    api.request<NotificationRule>(`${BASE}/rules/${encodeId(id)}/toggle`, {
      method: 'POST',
      json: { enabled },
    }),
  deleteRule: (id: string) =>
    api.request<{ ok: boolean; deletedRuleId: string }>(`${BASE}/rules/${encodeId(id)}`, {
      method: 'DELETE',
    }),

  policy: () => api.request<NotificationPolicy>(`${BASE}/policy`),
  /** 只提交变化的键：`{ events: { <事件键>: enabled } }`；响应是更新后的完整策略视图。 */
  updatePolicy: (events: Record<string, boolean>) =>
    api.request<NotificationPolicy>(`${BASE}/policy`, { method: 'PUT', json: { events } }),

  recipients: (kind: 'users' | 'roles' | 'orgs', keyword = '', signal?: AbortSignal) =>
    api.request<{ items: RecipientOption[]; total: number; truncated?: boolean }>(
      `${BASE}/recipients?kind=${kind}&keyword=${encodeURIComponent(keyword)}`,
      { signal },
    ),

  deliveries: (query: DeliveryQuery, signal?: AbortSignal) => {
    const params = deliveryParams(query);
    params.set('page', String(query.page));
    params.set('page_size', String(query.pageSize));
    // 「今日送达」的日界必须按查看者时区算：不传时服务端回落到 UTC，UTC+8 的凌晨会把昨天的量算成今天。
    params.set('tz_offset_minutes', String(-new Date().getTimezoneOffset()));
    return api.request<DeliveryPage>(`${BASE}/deliveries?${params.toString()}`, { signal });
  },
  retryDelivery: (id: string) =>
    api.request<{ ok: boolean; id: string }>(`${BASE}/deliveries/${encodeId(id)}/retry`, {
      method: 'POST',
    }),
  /** 导出 CSV：沿用发送记录页当前筛选，表头跟随界面语言，时间列按查看者时区换算。 */
  exportDeliveriesCsv: async (
    query: Omit<DeliveryQuery, 'page' | 'pageSize'>,
    language: Language,
  ): Promise<string> => {
    const params = deliveryParams(query);
    params.set('lang', language);
    // getTimezoneOffset() 是「本地时间比 UTC 慢多少分钟」，偏移量取反；东八区即 480。
    params.set('tz_offset_minutes', String(-new Date().getTimezoneOffset()));
    const response = await api.fetch(`${BASE}/deliveries/export?${params.toString()}`, {
      headers: { Accept: 'text/csv' },
    });
    if (!response.ok) {
      const body = (await response.json().catch(() => null)) as
        | { code?: unknown; message?: unknown }
        | null;
      const code = typeof body?.code === 'string' ? body.code : undefined;
      const fallback = new ApiError(
        typeof body?.message === 'string' ? body.message : `HTTP ${response.status}`,
        response.status,
        body,
        code,
      );
      // 失败时后端返回 JSON 错误（如 503 notification_backend_unavailable）：映射成本地双语文案。
      throw new ApiError(describeNotificationError(fallback, language).message, response.status, body, code);
    }
    const blob = await response.blob();
    const disposition = response.headers.get('content-disposition') || '';
    const matched = /filename="?([^";]+)"?/i.exec(disposition);
    const filename = matched?.[1] || 'wharttest-notification-log.csv';
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    // 立即 revoke 在部分浏览器会让下载拿不到 Blob：等下一轮任务再释放。
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    return filename;
  },

  // ---- 个人通知中心：登录即可，只读写自己的站内信 ----
  inbox: (options: { unread: boolean; page: number; pageSize: number }, signal?: AbortSignal) => {
    const params = new URLSearchParams();
    if (options.unread) params.set('unread', 'true');
    params.set('page', String(options.page));
    params.set('page_size', String(options.pageSize));
    return api.request<InboxPage>(`${BASE}/me?${params.toString()}`, { signal });
  },
  unreadCount: (signal?: AbortSignal) =>
    api.request<{ unread: number; degraded: boolean }>(`${BASE}/me/unread-count`, { signal }),
  markRead: (ids: string[]) => api.request<{ ok: boolean; updated: number }>(`${BASE}/me/read`, {
    method: 'POST',
    json: { ids },
  }),
  markAllRead: () => api.request<{ ok: boolean; updated: number }>(`${BASE}/me/read-all`, { method: 'POST' }),
};

/** 服务端给出的可展示错误：已知 code 优先映射本地双语文案，未知错误回退到服务端 message。 */
export function describeNotificationError(error: unknown, language: Language): ReadableError {
  const copy = ntfCopy(language);
  if (error instanceof ApiError) {
    const code = error.code ?? '';
    const known = (copy.errors as Record<string, string>)[code];
    if (known) return { status: error.status, message: known };
    const field = (error.payload as { data?: { field?: unknown } } | null)?.data?.field;
    if (typeof field === 'string') {
      // 校验错误由服务端指出字段，文案在本地按字段做双语映射。
      const table =
        code === 'notification_channel_invalid'
          ? copy.channelFields
          : code === 'notification_rule_invalid'
            ? copy.ruleFields
            : null;
      const message = table ? (table as Record<string, string>)[field] : undefined;
      if (message) return { status: error.status, message };
    }
    return { status: error.status, message: error.message || copy.errors.unknown };
  }
  if (error instanceof TypeError) return { status: 0, message: copy.errors.network };
  return {
    status: 0,
    message: error instanceof Error ? error.message : copy.errors.unknown,
  };
}

// ----------------------------------------------------------------------
// 展示辅助
// ----------------------------------------------------------------------
export function bilingual(language: Language, value: Bilingual | undefined, fallback = ''): string {
  if (!value) return fallback;
  return language === 'en' ? value.en : value.zh;
}

export const formatNotificationTs = formatOperationTs;

const RELATIVE_STEPS: Array<[number, Intl.RelativeTimeFormatUnit]> = [
  [1000, 'second'],
  [60_000, 'minute'],
  [3_600_000, 'hour'],
  [86_400_000, 'day'],
];

/** 7 天内用相对时间（「2 分钟前」），更早的返回 null，由调用方按外观设置的日期格式渲染。 */
export function formatRelativeTime(iso: string, language: Language, now = Date.now()): string | null {
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return null;
  const diff = time - now;
  if (Math.abs(diff) >= 7 * 86_400_000) return null;
  // 取不超过时间差的最大单位：每一步用该单位自身的毫秒数作除数。
  let value = Math.round(diff / 1000);
  let unit: Intl.RelativeTimeFormatUnit = 'second';
  for (const [span, candidate] of RELATIVE_STEPS) {
    if (Math.abs(diff) >= span) {
      unit = candidate;
      value = Math.round(diff / span);
    }
  }
  return new Intl.RelativeTimeFormat(language === 'en' ? 'en' : 'zh', { numeric: 'auto' }).format(
    value,
    unit,
  );
}

// ----------------------------------------------------------------------
// 会话级缓存：事件目录与接收人候选在一次访问里不会变化，各页签共用同一份。
// ----------------------------------------------------------------------
interface MetaState {
  data: NotificationMeta | null;
  /** 最近一次 meta 请求的失败；重试时清空。 */
  failure: unknown;
}
let metaState: MetaState = { data: null, failure: null };
let metaRequest: Promise<void> | null = null;
const metaListeners = new Set<() => void>();

interface RecipientListing {
  items: readonly RecipientOption[];
  /** 成员数超过单次返回上限：清单不完整，不能据此判定某个 id 已被删除。 */
  truncated: boolean;
}
type RecipientKind = 'users' | 'roles' | 'orgs';
const recipientSnapshot = new Map<RecipientKind, RecipientListing>();
const recipientRequests = new Map<RecipientKind, Promise<void>>();
/** 缓存的归属会话：换账号（token 变化）后上一账号的通讯录不能继续展示。 */
let recipientCacheToken: string | null = getToken();
const recipientListeners = new Set<() => void>();

function emit(listeners: Set<() => void>): void {
  listeners.forEach((listener) => listener());
}

/** 通讯录发生变化（或换账号）时清掉缓存：下次挂载 / 打开规则编辑器会重新拉取。 */
export function invalidateRecipientCache(kind?: RecipientKind): void {
  if (kind) recipientSnapshot.delete(kind);
  else recipientSnapshot.clear();
  emit(recipientListeners);
}

/** 全量清单只拉一次；并发挂载共用同一个在途请求，失败后由调用方的重试再次发起。 */
function loadRecipients(kind: RecipientKind): Promise<void> {
  const cached = recipientSnapshot.get(kind);
  if (cached) return Promise.resolve();
  const inflight = recipientRequests.get(kind);
  if (inflight) return inflight;
  const request = notificationsApi
    .recipients(kind)
    .then((result) => {
      recipientSnapshot.set(kind, { items: result.items, truncated: Boolean(result.truncated) });
    })
    .finally(() => {
      recipientRequests.delete(kind);
      emit(recipientListeners);
    });
  recipientRequests.set(kind, request);
  return request;
}

function subscribeMeta(listener: () => void): () => void {
  metaListeners.add(listener);
  return () => {
    metaListeners.delete(listener);
  };
}

function getMeta(): MetaState {
  return metaState;
}

/** 请求 meta：已有数据或在途请求时直接返回，多个消费者同时挂载 / 重试也只发一次。 */
function requestMeta(): void {
  if (metaState.data || metaRequest) return;
  metaRequest = notificationsApi
    .meta()
    .then((result) => {
      metaState = { data: result, failure: null };
    })
    .catch((err: unknown) => {
      metaState = { data: null, failure: err };
    })
    .finally(() => {
      metaRequest = null;
      emit(metaListeners);
    });
}

/** meta 失败后重试：清掉失败状态并重新请求。 */
function retryMeta(): void {
  if (metaState.data || metaRequest) return;
  if (metaState.failure) {
    metaState = { data: null, failure: null };
    emit(metaListeners);
  }
  requestMeta();
}

function subscribeRecipients(listener: () => void): () => void {
  recipientListeners.add(listener);
  return () => {
    recipientListeners.delete(listener);
  };
}

export interface SharedLoad<T> {
  data: T | null;
  loading: boolean;
  error: ReadableError | null;
}

/** 事件目录（通道类型 / 级别 / 接收人方式 / 事件清单），整个会话只请求一次；失败后由 retry 重发。 */
export function useNotificationMeta(
  language: Language,
): SharedLoad<NotificationMeta> & { retry: () => void } {
  const state = useSyncExternalStore(subscribeMeta, getMeta, getMeta);
  useEffect(() => {
    requestMeta();
  }, []);
  // 错误对象按 (原始错误, 语言) 记忆：调用方把它放进 effect 依赖时不会每次渲染都拿到新引用。
  const error = useMemo(
    () => (state.failure ? describeNotificationError(state.failure, language) : null),
    [state.failure, language],
  );
  return { data: state.data, loading: !state.data && !state.failure, error, retry: retryMeta };
}

/**
 * 接收人候选（成员 / 角色 / 组织）。不带关键词时取全量并在会话内缓存；
 * 带关键词时改为服务端搜索——成员数超过单次返回上限时，只在前端过滤全量清单会漏掉后面的人。
 */
export function useRecipientOptions(
  kind: 'users' | 'roles' | 'orgs',
  language: Language,
  keyword = '',
): SharedLoad<readonly RecipientOption[]> & { retry: () => void } {
  const needle = keyword.trim();
  const data = useSyncExternalStore(
    subscribeRecipients,
    () => recipientSnapshot.get(kind as RecipientKind)?.items ?? null,
    () => recipientSnapshot.get(kind as RecipientKind)?.items ?? null,
  );
  const [filtered, setFiltered] = useState<readonly RecipientOption[] | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [reloadTick, setReloadTick] = useState(0);

  // 换账号后清空上一会话的通讯录缓存（登录 / 退出都是 SPA 内跳转，模块状态不会自动重置）。
  useEffect(() => {
    const token = getToken();
    if (token === recipientCacheToken) return;
    recipientCacheToken = token;
    invalidateRecipientCache();
    setReloadTick((value) => value + 1);
  }, []);

  // 不带关键词时取全量；失败后可通过 retry 重新发起。清空搜索框也会回到这条路径重新拉取。
  useEffect(() => {
    if (needle) return undefined;
    let alive = true;
    setFailure(null);
    loadRecipients(kind as RecipientKind).catch((err: unknown) => {
      if (alive) setFailure(err);
    });
    return () => {
      alive = false;
    };
  }, [kind, needle, reloadTick]);

  // 通讯录的写操作成功后作废缓存：新成员 / 新角色 / 新组织必须立刻出现在规则编辑器里。
  useEffect(() => {
    const onWrite = (event: Event) => {
      const path = String((event as CustomEvent<{ path?: string }>).detail?.path ?? '');
      if (!/^\/api\/v1\/(users|organizations|roles)(\/|$)/.test(path)) return;
      invalidateRecipientCache();
      setReloadTick((value) => value + 1);
    };
    window.addEventListener(WRITE_SUCCEEDED_EVENT, onWrite);
    return () => window.removeEventListener(WRITE_SUCCEEDED_EVENT, onWrite);
  }, []);

  // 关键词搜索：200ms 防抖；被新关键词取代的旧请求直接取消，迟到的结果也不会覆盖新关键词。
  useEffect(() => {
    if (!needle) {
      setFiltered(null);
      return undefined;
    }
    let alive = true;
    const controller = new AbortController();
    setFailure(null);
    const timer = window.setTimeout(() => {
      notificationsApi
        .recipients(kind, needle, controller.signal)
        .then((result) => {
          if (alive) setFiltered(result.items);
        })
        .catch((err: unknown) => {
          if (alive && !controller.signal.aborted) setFailure(err);
        });
    }, 200);
    return () => {
      alive = false;
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [kind, needle, reloadTick]);

  const shown = needle ? filtered : data;
  const error = useMemo(
    () => (failure && !shown ? describeNotificationError(failure, language) : null),
    [failure, language, shown],
  );
  const retry = useCallback(() => setReloadTick((value) => value + 1), []);
  return { data: shown, loading: !shown && !error, error, retry };
}

/**
 * 已选接收人里确认已不在通讯录中的 id（成员 / 角色 / 组织被删除）。只以「不带关键词且未截断」
 * 的完整清单为准：关键词搜索的结果集只是被筛掉了，不能据此判定已删除；清单尚未加载或已截断时返回空。
 */
export function useMissingRecipients(kind: 'users' | 'roles' | 'orgs', ids: readonly string[]): string[] {
  const listing = useSyncExternalStore(
    subscribeRecipients,
    () => recipientSnapshot.get(kind) ?? null,
    () => recipientSnapshot.get(kind) ?? null,
  );
  return useMemo(() => {
    if (!listing || listing.truncated) return [];
    const known = new Set(listing.items.map((item) => item.id));
    return ids.filter((id) => !known.has(id));
  }, [listing, ids]);
}

/** id → 名称 的映射，用于把规则里的引用渲染成可读名称。 */
export function useRecipientNameMap(
  options: SharedLoad<readonly RecipientOption[]>,
): Map<string, RecipientOption> {
  return useMemo(() => new Map((options.data ?? []).map((item) => [item.id, item])), [options.data]);
}
