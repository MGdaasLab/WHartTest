/**
 * 个人通知设置接口（GET / PUT /api/v1/notifications/me/preferences）：登录即可，只读写自己的，
 * 契约见 docs/NOTIFICATIONS.md §12.3。只依赖 lib/api；
 * PreferenceMode / EventDraft / Bilingual / NotificationPreferences / PreferenceUpdate 的同形状副本
 * 也在零依赖的 notificationSettings.model.ts 里声明（两处必须同步维护）。
 */
import { api } from '../lib/api';

export interface Bilingual {
  zh: string;
  en: string;
}

export type PreferenceMode = 'own' | 'off';

/** 个人可用的提醒渠道；站内信（inapp）恒 selected。 */
export interface PreferenceChannel {
  key: string;
  label: Bilingual;
  selected: boolean;
  available: boolean;
  /** '' | 'channel_disabled' | 'no_email' */
  reason: string;
}

export interface PreferenceEventGroup {
  key: string;
  label: Bilingual;
}

export interface PreferenceEvent {
  key: string;
  label: Bilingual;
  group: PreferenceEventGroup;
  /** 出现在个人设置哪一栏：platform = 平台级，project = 项目级（只有项目级事件带 projects）。 */
  scope: 'platform' | 'project';
  /** 当事人视角的短文案（如「被移出项目」）；业务事件没有，行名沿用 label。 */
  self?: Bilingual;
  /** 该事件的默认模式：own 开 / off 关。 */
  default: PreferenceMode;
  /** 显式设置过的项目（两档下必然与 default 相反，与 default 相同的条目不存）。 */
  projects: Record<string, PreferenceMode>;
}

export interface PreferenceProject {
  id: string;
  name: string;
}

export interface NotificationPreferences {
  channels: PreferenceChannel[];
  events: PreferenceEvent[];
  projects: PreferenceProject[];
}

export interface EventDraft {
  default: PreferenceMode;
  projects: Record<string, PreferenceMode>;
}

/** PUT 请求体：只带要改的部分；events 逐键整条替换，值给 null 表示恢复默认。 */
export interface PreferenceUpdate {
  channels?: string[];
  events?: Record<string, EventDraft | null>;
}

const PATH = '/api/v1/notifications/me/preferences';

export const notificationSettingsApi = {
  get: (signal?: AbortSignal) => api.request<NotificationPreferences>(PATH, { signal }),
  save: (update: PreferenceUpdate) =>
    api.request<NotificationPreferences>(PATH, { method: 'PUT', json: update }),
};
