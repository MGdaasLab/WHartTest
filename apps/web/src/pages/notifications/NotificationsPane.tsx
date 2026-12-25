/**
 * 服务 · 通知管理：通道 / 通知策略 / 发送记录三个 Segmented 视图。
 * 视图写入 URL hash（可分享、可从通道卡片「日志」带入筛选深链）；页面可见性由服务端
 * composition 的 notification.view / notification.manage 能力位控制，写入口只按 notification.manage
 * 显隐，页面内所有读写仍以服务端鉴权为准。
 */
import { useCallback, useEffect, useState } from 'react';
import { Slot, useComposition, useTheme } from '../../host';
import { useLocationPath } from '../../router';
import { ChannelsTab } from './ChannelsTab';
import { DeliveriesTab } from './DeliveriesTab';
import { ntfCopy } from './Notifications.copy';
import { EmptyState } from './Notifications.ui';
import { PolicyTab } from './PolicyTab';
import './NotificationsPane.css';
import { Segmented } from 'antd';


type TabKey = 'channels' | 'policy' | 'log';

const TAB_KEYS: readonly TabKey[] = ['channels', 'policy', 'log'];
const DEFAULT_TAB: TabKey = 'channels';

function readTab(): TabKey {
  if (typeof window === 'undefined') return DEFAULT_TAB;
  const hash = window.location.hash.replace(/^#/, '');
  return (TAB_KEYS as readonly string[]).includes(hash) ? (hash as TabKey) : DEFAULT_TAB;
}

export function NotificationsPane() {
  const { language } = useTheme();
  const { composition, can } = useComposition();
  const path = useLocationPath();
  const copy = ntfCopy(language);
  const [tab, setTab] = useState<TabKey>(readTab);
  const [logPreset, setLogPreset] = useState<string | null>(null);

  // 离开再回到本页时按当前 URL 的 hash 重新定位页签（路由跳转会清掉 hash）；
  // 手改地址栏或跟随同页锚点链接时由 hashchange 跟进。
  useEffect(() => {
    setTab(readTab());
    const onHashChange = () => setTab(readTab());
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, [path]);

  const selectTab = (next: TabKey) => {
    setTab(next);
    if (typeof window === 'undefined') return;
    // replaceState：切换页签不产生历史记录，返回键不会在页签之间来回跳。
    // app.html 声明了 <base href="/app/">；只写 `#tab` 会被解析到 /app/ 并丢掉当前路由，所以这里必须带完整 pathname。
    const url = `${window.location.pathname}${window.location.search}${next === DEFAULT_TAB ? '' : `#${next}`}`;
    window.history.replaceState(window.history.state, '', url);
  };

  const clearPreset = useCallback(() => setLogPreset(null), []);
  // composition 尚未下发时先不下「无权限」的结论（避免闪一下权限提示），也不提前发起必然 403 的请求。
  const ready = composition !== null;
  const denied = ready && !can('notification.edit') && !can('notification.view');

  // 三个页签都保持一屏固定：标题 / Segmented 不随内容滚，所有内容都只在 .ntf-pane 内滚动。
  return (
    <div className="page ntf page--fixed" data-page="notifications">
      <header className="page-head">
        <h1 className="page-title">{copy.title}</h1>
      </header>
      {ready ? (
        denied ? (
          <div className="panel ntf-denied">
            <EmptyState title={copy.permissionDenied} />
          </div>
        ) : (
          <>
            <Segmented<TabKey>
              className="ntf-segmented"
              aria-label={copy.title}
              value={tab}
              options={TAB_KEYS.map((key) => ({ value: key, label: copy.tabs[key] }))}
              onChange={(next) => selectTab(next)}
            />
            <div className="ntf-pane">
              {tab === 'channels' ? (
                <ChannelsTab
                  onOpenLog={(channelId) => {
                    setLogPreset(channelId);
                    selectTab('log');
                  }}
                />
              ) : tab === 'policy' ? (
                <PolicyTab />
              ) : (
                <DeliveriesTab presetChannel={logPreset} onPresetConsumed={clearPreset} />
              )}
            </div>
            {/* 插件通道（企微 / 飞书 / 钉钉等）后续经 notification.channel@1 贡献点挂载自己的页签。 */}
            <Slot id="page.tab" contextData={{ page: 'notifications' }} />
          </>
        )
      ) : null}
    </div>
  );
}
