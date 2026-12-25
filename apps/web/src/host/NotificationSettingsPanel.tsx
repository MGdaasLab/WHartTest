/**
 * 个人通知设置（账号设置弹窗 →「通知设置」分区，登录即可，不需要权限位），右侧是一行一项的设置列表：
 * 「提醒方式」一行（站内信恒勾选禁用，邮件自己勾）；「订阅」一行——行首选范围（平台 + 我参与的
 * 进行中项目，下拉切换），下面整宽列出该范围内的事件、一行一个开关（默认全开；平台范围只列平台级事件，
 * 项目范围只列项目级事件）。
 * 进入分区时拉一次 GET；所有改动只改本地草稿，「保存」才发一次 PUT（只带与打开时不同的部分），保存后留在分区里；
 * 「取消」放弃未保存的改动并收起整个弹窗。两个按钮经 actionsHost 渲染到弹窗底部（分区自己不带标题栏）。
 * 默认选中的范围：打开时正处在项目层且项目可见则选中该项目，否则选「平台」。
 * 本组件不 import pages/（宿主壳层与页面模块互引会成环）。
 */
import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useProjectLayer } from './projectLayerContext';
import { useTheme } from './ThemeProvider';
import { useToasts } from './Toast';
import {
  notificationSettingsApi,
  type Bilingual,
  type NotificationPreferences,
  type PreferenceEvent,
} from './notificationSettings.api';
import {
  buildUpdate,
  defaultScope,
  draftFrom,
  effectiveMode,
  eventsInRange,
  isDirty,
  scopeList,
  setChannels,
  setMode,
  type SettingsDraft,
} from './notificationSettings.model';
import { describeSettingsError, ncsCopy } from './notificationSettings.copy';
import './NotificationSettingsPanel.css';
import { Button, Checkbox, Select, Switch } from 'antd';

export interface NotificationSettingsPanelProps {
  /** 账号设置弹窗底部的动作位：「取消 / 保存」渲染到这里。 */
  actionsHost?: HTMLElement | null;
  /** 「取消」：放弃未保存的改动并收起账号设置弹窗。 */
  onClose: () => void;
}

interface EventGroupView {
  key: string;
  label: string;
  events: PreferenceEvent[];
}

/** 按 group.key 聚合事件（保持服务端返回顺序）；分组标题取该组第一个事件的 group.label。 */
function groupEvents(events: PreferenceEvent[], language: 'zh' | 'en'): EventGroupView[] {
  const groups: EventGroupView[] = [];
  const byKey = new Map<string, EventGroupView>();
  for (const event of events) {
    let group = byKey.get(event.group.key);
    if (!group) {
      const label = language === 'en' ? event.group.label.en : event.group.label.zh;
      group = { key: event.group.key, label, events: [] };
      byKey.set(event.group.key, group);
      groups.push(group);
    }
    group.events.push(event);
  }
  return groups;
}

export function NotificationSettingsPanel({ actionsHost, onClose }: NotificationSettingsPanelProps) {
  const { language } = useTheme();
  const t = ncsCopy(language);
  const { push: toast } = useToasts();
  // 打开时正处在项目层 → 订阅范围默认选中该项目。弹窗打开期间 projectId 可能随路由变化，用 ref 取挂载那一刻的值，
  // 不把 projectId 放进加载 effect 的依赖（避免无关的重拉）。
  const { projectId: layerProjectId } = useProjectLayer();
  const layerProjectIdRef = useRef(layerProjectId);
  layerProjectIdRef.current = layerProjectId;

  const [prefs, setPrefs] = useState<NotificationPreferences | null>(null);
  const [draft, setDraft] = useState<SettingsDraft | null>(null);
  const [saved, setSaved] = useState<SettingsDraft | null>(null);
  /** '' = 平台范围；否则为项目 id。 */
  const [range, setRange] = useState('');
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [saveError, setSaveError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    let alive = true;
    const controller = new AbortController();
    setLoadError(null);
    setLoading(true);
    notificationSettingsApi
      .get(controller.signal)
      .then((result) => {
        if (!alive) return;
        const next = draftFrom(result);
        setPrefs(result);
        setDraft(next);
        setSaved(next);
        setRange(defaultScope(result, layerProjectIdRef.current));
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (!alive || controller.signal.aborted) return;
        setLoadError(err);
        setLoading(false);
      });
    return () => {
      alive = false;
      controller.abort();
    };
  }, [reloadTick]);

  const retry = () => setReloadTick((value) => value + 1);

  const toggleChannel = (key: string) => {
    setDraft((prev) => {
      if (!prev) return prev;
      const next = prev.channels.includes(key)
        ? prev.channels.filter((entry) => entry !== key)
        : [...prev.channels, key];
      return setChannels(prev, next);
    });
  };

  const setEventOn = (eventKey: string, on: boolean) => {
    // 两档开关：开 = 'own'，关 = 'off'；平台范围写事件 default，项目范围写显式项目条目，都走同一条 setMode。
    setDraft((prev) => (prev ? setMode(prev, eventKey, range, on ? 'own' : 'off') : prev));
  };

  const save = async () => {
    if (!draft || !saved || busy) return;
    const update = buildUpdate(draft, saved);
    if (!update) return;
    setBusy(true);
    setSaveError(null);
    try {
      await notificationSettingsApi.save(update);
      // 保存后留在分区里：草稿即已保存值，保存按钮随之置灰，直到又有新的改动。
      setSaved(draft);
      toast(t.saved, 'success');
    } catch (err) {
      setSaveError(err);
    } finally {
      setBusy(false);
    }
  };

  const textOf = (value: Bilingual) => (language === 'en' ? value.en : value.zh);

  const renderEventRow = (event: PreferenceEvent) => {
    if (!draft) return null;
    const on = effectiveMode(draft, event.key, range) !== 'off';
    // 行名优先用当事人视角短文案（「被移出项目」）；插件事件、待审批没有，沿用事件名。
    const label = event.self ? textOf(event.self) : textOf(event.label);
    return (
      <div key={event.key} className="ncs-event-row">
        <span className="ncs-event-name">{label}</span>
        <Switch checked={on} aria-label={label} onChange={(checked) => setEventOn(event.key, checked)} />
      </div>
    );
  };

  const ready = !loading && prefs !== null && draft !== null && saved !== null;
  const dirty = ready ? isDirty(draft, saved) : false;
  const scopes = prefs ? scopeList(prefs, t.platform) : [];
  const visibleEvents = ready && prefs ? eventsInRange(prefs.events, range) : [];

  return (
    <div className="ncs">
      {actionsHost
        ? createPortal(
            <div className="ncs-actions">
              <Button htmlType="button" className="btn" disabled={busy} onClick={onClose}>
                {t.cancel}
              </Button>
              <Button
                htmlType="button"
                className="btn btn-primary"
                disabled={busy || !dirty}
                onClick={() => void save()}
                type="primary"
              >
                {busy ? t.saving : t.save}
              </Button>
            </div>,
            actionsHost,
          )
        : null}

      {saveError ? (
        <div className="callout callout--danger ncs-notice" role="alert">
          <span>{describeSettingsError(saveError, language, 'save')}</span>
        </div>
      ) : null}
      {loading ? (
        <div className="ncs-state" role="status">
          {t.loading}
        </div>
      ) : null}
      {!loading && loadError ? (
        <div className="callout callout--danger ncs-notice" role="alert">
          <span>{describeSettingsError(loadError, language, 'load')}</span>
          <Button htmlType="button" className="inline-retry ncs-retry" onClick={retry}>
            {t.retry}
          </Button>
        </div>
      ) : null}
      {ready && prefs && draft ? (
        <div className="ps-rows">
          <div className="ps-row">
            <span className="ps-row-label">{t.channelsTitle}</span>
            <div className="ps-row-control ncs-channel-list">
              {prefs.channels.map((channel) => {
                const isInapp = channel.key === 'inapp';
                const locked = isInapp || !channel.available;
                const reason = channel.available ? '' : (t.channelReasons[channel.reason] ?? '');
                return (
                  <label
                    key={channel.key}
                    className={
                      channel.available || isInapp ? 'ncs-channel-row' : 'ncs-channel-row is-locked'
                    }
                  >
                    <Checkbox
                      checked={draft.channels.includes(channel.key)}
                      disabled={locked}
                      onChange={() => toggleChannel(channel.key)}
                    />
                    <span className="ncs-channel-name">{textOf(channel.label)}</span>
                    {reason ? <span className="ncs-channel-reason">{reason}</span> : null}
                  </label>
                );
              })}
            </div>
          </div>
          <div className="ps-row">
            <span className="ps-row-label">{t.eventsTitle}</span>
            <div className="ps-row-control">
              {/* 范围（平台 + 我参与的进行中项目）可能很多，用可搜索的下拉而不是铺开成一排页签 */}
              <Select
                className="ncs-scope"
                aria-label={t.scopeAria}
                value={range}
                showSearch
                optionFilterProp="label"
                popupMatchSelectWidth={false}
                onChange={(value) => setRange(value)}
                options={scopes.map((scope) => ({ value: scope.id, label: scope.name }))}
              />
            </div>
            <div className="ps-row-body ncs-events">
              {visibleEvents.length === 0 ? (
                <div className="ncs-state">{t.emptyEvents}</div>
              ) : (
                groupEvents(visibleEvents, language).map((group) => (
                  <div key={group.key} className="ncs-group">
                    <div className="ncs-group-title">{group.label}</div>
                    {group.events.map(renderEventRow)}
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
