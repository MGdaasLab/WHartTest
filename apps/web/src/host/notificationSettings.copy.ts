/**
 * 个人通知设置（账号设置弹窗 →「通知设置」分区）的双语文案。
 * 以 zh 的结构作为类型，en 必须逐键对齐（由 TypeScript 保证中英文完全对称）。
 */
import type { Language } from './ThemeProvider';

const zh = {
  title: '通知设置',
  saved: '通知设置已保存',
  channelsTitle: '提醒方式',
  eventsTitle: '订阅',
  /** 左栏范围列表的无障碍名。 */
  scopeAria: '通知范围',
  /** 左栏第一项：平台范围（平台级事件，改的是各事件的默认开关）。 */
  platform: '平台',
  emptyEvents: '暂无可订阅的事件',
  loading: '加载中…',
  retry: '重试',
  cancel: '取消',
  save: '保存',
  saving: '保存中…',
  /** available=false 的渠道行右侧给出的原因；未知原因不展示。 */
  channelReasons: {
    channel_disabled: '平台未启用该渠道',
    no_email: '你的账号没有邮箱',
  } as Record<string, string>,
  /**
   * 保存失败（400 notification_preference_invalid）按 data.reason 给出的具体原因，一句话说清怎么办；
   * 未知 reason 落到按 data.field 的通用文案（fieldFallbacks），再兜底服务端 message。
   */
  reasons: {
    invalid: '提交的内容格式不正确，请刷新页面后重试。',
    channel_unavailable: '所选提醒方式当前不可用（邮件渠道未启用或缺少站内信），请调整勾选后再保存。',
    unknown_event: '部分事件已不存在（如插件被停用），请刷新页面后再调整订阅。',
    unknown_project: '部分项目不存在或已无权访问，请刷新页面后再调整订阅。',
    not_project_scoped: '该事件不接受按项目设置，请刷新页面后重试。',
    too_many_events: '订阅的事件数量超出上限，请减少后再保存。',
    too_many_projects: '单个事件的按项目设置超出上限，请减少后再保存。',
  } as Record<string, string>,
  /** data.reason 未命中时按 field 兜底的通用文案。 */
  fieldFallbacks: {
    channels: '提醒方式保存失败',
    events: '订阅保存失败',
  } as Record<string, string>,
  /** 映射不到错误码时的阶段兜底：5xx 与没有状态信息时不直出服务端 message（可能含内部细节）。 */
  generic: {
    load: '加载失败，请稍后重试',
    save: '保存失败，请稍后重试',
  },
  errors: {
    notification_preference_invalid: '提交的设置不合法，请刷新后重试。',
    notification_backend_unavailable: '通知数据库暂不可用，请稍后重试。',
    network: '网络异常，请检查连接后重试。',
  },
};

export type NcsCopy = typeof zh;

const en: NcsCopy = {
  title: 'Notification settings',
  saved: 'Notification settings saved',
  channelsTitle: 'Reminder channels',
  eventsTitle: 'Subscriptions',
  scopeAria: 'Notification scope',
  platform: 'Platform',
  emptyEvents: 'Nothing to subscribe to yet',
  loading: 'Loading…',
  retry: 'Retry',
  cancel: 'Cancel',
  save: 'Save',
  saving: 'Saving…',
  channelReasons: {
    channel_disabled: 'Not enabled by the platform',
    no_email: 'Your account has no email address',
  } as Record<string, string>,
  reasons: {
    invalid: 'The submitted content is malformed. Reload the page and try again.',
    channel_unavailable:
      'A selected reminder channel is unavailable (email not enabled or in-app missing). Adjust the checkboxes and save again.',
    unknown_event:
      'Some events no longer exist (for example, their plugin was disabled). Reload the page and adjust subscriptions again.',
    unknown_project:
      'Some projects no longer exist or you no longer have access. Reload the page and adjust subscriptions again.',
    not_project_scoped: 'This event does not take per-project settings. Reload the page and try again.',
    too_many_events: 'The number of subscribed events exceeds the limit. Remove some and save again.',
    too_many_projects:
      'The number of per-project settings on one event exceeds the limit. Remove some and save again.',
  } as Record<string, string>,
  fieldFallbacks: {
    channels: 'Failed to save reminder channels',
    events: 'Failed to save subscriptions',
  } as Record<string, string>,
  generic: {
    load: 'Could not load, please try again later',
    save: 'Could not save, please try again later',
  },
  errors: {
    notification_preference_invalid: 'The submitted settings are invalid. Reload and try again.',
    notification_backend_unavailable: 'The notification database is unavailable. Please try again later.',
    network: 'Network error. Check your connection and try again.',
  },
};

export function ncsCopy(language: Language): NcsCopy {
  return language === 'en' ? en : zh;
}

/** ApiError 形状的鸭子类型（避免在本文件引入 lib/api 的运行时依赖）；字段缺失时按 undefined 处理。 */
interface ApiErrorShape {
  code?: unknown;
  message?: unknown;
  status?: unknown;
  payload?: unknown;
}

/** 400 响应体里的 data.field / data.reason（payload = { code, message, data }）。 */
function errorData(error: ApiErrorShape): { field?: string; reason?: string } {
  const data = (error.payload as { data?: unknown } | undefined)?.data;
  if (!data || typeof data !== 'object') return {};
  const info = data as { field?: unknown; reason?: unknown };
  return {
    field: typeof info.field === 'string' ? info.field : undefined,
    reason: typeof info.reason === 'string' ? info.reason : undefined,
  };
}

/** 已知原因码 / 错误码映射成本地双语文案；400 notification_preference_invalid 优先按 data.reason → data.field。
 * 映射不到时：只有 4xx 才透传服务端 message；5xx 与没有状态信息的一律走阶段通用文案，
 * 不把服务端 message（可能含内部细节）直出给用户。 */
export function describeSettingsError(
  error: unknown,
  language: Language,
  phase: 'load' | 'save',
): string {
  const t = ncsCopy(language);
  if (error instanceof TypeError) return t.errors.network;
  if (!(error instanceof Error)) return t.generic[phase];
  const shape = error as ApiErrorShape;
  const code = typeof shape.code === 'string' ? shape.code : '';
  if (code === 'notification_preference_invalid') {
    const data = errorData(shape);
    const reason = data.reason ? t.reasons[data.reason] : undefined;
    if (reason) return reason;
    const field = data.field ? t.fieldFallbacks[data.field] : undefined;
    if (field) return field;
  }
  const known = code ? (t.errors as Record<string, string>)[code] : undefined;
  if (known) return known;
  const status = typeof shape.status === 'number' ? shape.status : undefined;
  if (status !== undefined && status >= 400 && status < 500) {
    const message = typeof shape.message === 'string' ? shape.message.trim() : '';
    if (message) return message;
  }
  return t.generic[phase];
}
