/**
 * 个人通知设置（账号设置弹窗 →「通知设置」分区）的纯数据模型：零依赖，不 import 任何模块。
 * 草稿以「每个事件的 default（=「平台」范围的模式）+ projects 里的显式项目覆盖」表达；
 * 与默认值相同的显式设置不保留（点了与 default 相同的模式即移除该项目条目）。
 * NotificationPreferences / PreferenceUpdate 等契约类型的正本在 notificationSettings.api.ts，
 * 这里为保持零依赖按相同形状再声明一份（两处必须同步维护）。
 */

export type PreferenceMode = 'own' | 'off';

export interface Bilingual {
  zh: string;
  en: string;
}

export interface PreferenceChannelInfo {
  key: string;
  label: Bilingual;
  selected: boolean;
  available: boolean;
  /** '' | 'channel_disabled' | 'no_email' */
  reason: string;
}

export interface PreferenceEventInfo {
  key: string;
  label: Bilingual;
  group: { key: string; label: Bilingual };
  /** 出现在个人设置哪一栏：platform = 平台级，project = 项目级（只有项目级事件带 projects）。 */
  scope: 'platform' | 'project';
  /** 当事人视角的短文案（如「被移出项目」）；业务事件没有，行名沿用 label。 */
  self?: Bilingual;
  /** 该事件的默认模式：own 开 / off 关。 */
  default: PreferenceMode;
  /** 显式设置过的项目（两档下必然与 default 相反，与 default 相同的条目不存）。 */
  projects: Record<string, PreferenceMode>;
}

export interface PreferenceProjectInfo {
  id: string;
  name: string;
}

/** 左栏的一个范围选项：id 为空串表示「平台」，否则为项目 id。 */
export interface ScopeOption {
  id: string;
  name: string;
}

export interface NotificationPreferences {
  channels: PreferenceChannelInfo[];
  events: PreferenceEventInfo[];
  projects: PreferenceProjectInfo[];
}

export interface EventDraft {
  default: PreferenceMode;
  projects: Record<string, PreferenceMode>;
}

export interface SettingsDraft {
  channels: string[];
  events: Record<string, EventDraft>;
}

export interface PreferenceUpdate {
  channels?: string[];
  events?: Record<string, EventDraft | null>;
}

/** 从服务端返回的偏好构造草稿：每个事件都进草稿（保留服务端 default），渠道只留勾选的 key。 */
export function draftFrom(preferences: NotificationPreferences): SettingsDraft {
  const events: Record<string, EventDraft> = {};
  for (const event of preferences.events) {
    events[event.key] = { default: event.default, projects: { ...event.projects } };
  }
  return {
    channels: preferences.channels.filter((channel) => channel.selected).map((channel) => channel.key),
    events,
  };
}

/**
 * 左栏范围清单：第一项「平台」（id 为空串、name 由调用方按语言传入），其后是我参与的
 * 进行中项目（保持服务端返回顺序）。
 */
export function scopeList(preferences: NotificationPreferences, platformName: string): ScopeOption[] {
  return [
    { id: '', name: platformName },
    ...preferences.projects.map((project) => ({ id: project.id, name: project.name })),
  ];
}

/**
 * 打开时默认选中的范围：正处在项目层且该项目在可见清单里 → 选中它；否则选「平台」。
 */
export function defaultScope(preferences: NotificationPreferences, layerProjectId: string | null): string {
  return layerProjectId && preferences.projects.some((project) => project.id === layerProjectId)
    ? layerProjectId
    : '';
}

/**
 * 当前范围下要列出的事件：平台范围只列平台级事件；项目范围只列项目级事件——
 * 平台级事件不接受按项目设置，列出来点了保存会 400（not_project_scoped）。
 */
export function eventsInRange(events: PreferenceEventInfo[], range: string): PreferenceEventInfo[] {
  return events.filter((event) => (range === '' ? event.scope === 'platform' : event.scope === 'project'));
}

/**
 * 当前范围的有效模式：显式项目设置 → 事件 default → 'own'。
 * projectId 为空串表示「平台」范围（只看 default）。
 */
export function effectiveMode(draft: SettingsDraft, eventKey: string, projectId: string): PreferenceMode {
  const entry = draft.events[eventKey];
  if (!entry) return 'own';
  if (projectId) {
    const explicit = entry.projects[projectId];
    if (explicit) return explicit;
  }
  return entry.default;
}

/**
 * 不可变地写入某范围的模式。「平台」范围（projectId 空串）写 EventDraft.default；
 * 具体项目：与该事件 default 相同的模式移除显式条目（无变化时返回原引用），不同则写入。
 */
export function setMode(
  draft: SettingsDraft,
  eventKey: string,
  projectId: string,
  mode: PreferenceMode,
): SettingsDraft {
  const entry = draft.events[eventKey] ?? { default: 'own', projects: {} };
  let next: EventDraft;
  if (!projectId) {
    next = { default: mode, projects: entry.projects };
  } else if (mode === entry.default) {
    if (!(projectId in entry.projects)) return draft;
    const projects = { ...entry.projects };
    delete projects[projectId];
    next = { default: entry.default, projects };
  } else {
    next = { default: entry.default, projects: { ...entry.projects, [projectId]: mode } };
  }
  return { ...draft, events: { ...draft.events, [eventKey]: next } };
}

/** 整体替换勾选的渠道；站内信恒在，重复项去掉。 */
export function setChannels(draft: SettingsDraft, keys: string[]): SettingsDraft {
  const merged = keys.includes('inapp') ? keys : ['inapp', ...keys];
  return { ...draft, channels: [...new Set(merged)] };
}

function sameChannels(left: string[], right: string[]): boolean {
  if (left.length !== right.length) return false;
  const rightSet = new Set(right);
  return left.every((key) => rightSet.has(key));
}

function sameProjects(left: Record<string, PreferenceMode>, right: Record<string, PreferenceMode>): boolean {
  const leftKeys = Object.keys(left);
  if (leftKeys.length !== Object.keys(right).length) return false;
  return leftKeys.every((key) => right[key] === left[key]);
}

function sameEvent(left: EventDraft, right: EventDraft): boolean {
  return left.default === right.default && sameProjects(left.projects, right.projects);
}

function sameEvents(
  left: Record<string, EventDraft>,
  right: Record<string, EventDraft>,
): boolean {
  const leftKeys = Object.keys(left);
  if (leftKeys.length !== Object.keys(right).length) return false;
  const rightEntries = right;
  return leftKeys.every((key) => {
    const other = rightEntries[key];
    return other !== undefined && sameEvent(left[key], other);
  });
}

/** 草稿与已保存值是否有差异（渠道按集合比较，与顺序无关）。 */
export function isDirty(draft: SettingsDraft, saved: SettingsDraft): boolean {
  return !sameChannels(draft.channels, saved.channels) || !sameEvents(draft.events, saved.events);
}

/**
 * 计算提交给 PUT 的增量：渠道变了整体带上；每个有差异的事件带 { default, projects }；
 * 只存在于已保存值里的事件（草稿里被删掉）按恢复默认提交 null。无任何差异返回 null。
 */
export function buildUpdate(draft: SettingsDraft, saved: SettingsDraft): PreferenceUpdate | null {
  const update: PreferenceUpdate = {};
  if (!sameChannels(draft.channels, saved.channels)) update.channels = [...draft.channels];
  const events: Record<string, EventDraft | null> = {};
  const keys = new Set([...Object.keys(draft.events), ...Object.keys(saved.events)]);
  for (const key of keys) {
    const next = draft.events[key];
    if (!next) {
      events[key] = null;
      continue;
    }
    const prev = saved.events[key];
    if (!prev || !sameEvent(next, prev)) {
      events[key] = { default: next.default, projects: { ...next.projects } };
    }
  }
  if (Object.keys(events).length > 0) update.events = events;
  return Object.keys(update).length > 0 ? update : null;
}
