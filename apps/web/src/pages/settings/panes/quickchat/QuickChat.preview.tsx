/**
 * 入口预览：用一块模拟工作区的画布展示当前入口位置与形象。
 * floating → 悬浮入口；topbar → 顶栏入口；面板为打开后的对话小窗。
 * canChat 来自 composition 的展示能力（ai.chat），只影响提示，不做授权判断。
 */
import { Tag } from 'antd';
import { useTheme, type Language } from '../../../../host';
import type { QuickChatAvatar, QuickChatMode } from './QuickChat.api';
import { QuickChatAvatarArt, QuickChatEntryChip, topbarAvatarOf } from './QuickChat.avatar';
import './QuickChat.stage.css';

const PREVIEW_COPY: Record<Language, { title: string; badge: string; locked: string }> = {
  zh: {
    title: '快捷对话',
    badge: '预览',
    locked: '当前账号未下发入口',
  },
  en: {
    title: 'Quick chat',
    badge: 'Preview',
    locked: 'Quick chat is not enabled for this account',
  },
};

export function QuickChatPreviewStage({
  avatar,
  mode,
  canChat,
}: {
  avatar: QuickChatAvatar;
  mode: QuickChatMode;
  canChat: boolean;
}) {
  const { language } = useTheme();
  const copy = PREVIEW_COPY[language] ?? PREVIEW_COPY.zh;

  return (
    <div className="qc-stage" aria-hidden="true">
      <div className="qc-stage-bar">
        <span className="qc-stage-dots">
          <span className="qc-stage-dot" />
          <span className="qc-stage-dot" />
          <span className="qc-stage-dot" />
        </span>
        <span className="qc-stage-search" />
        <span className="qc-stage-bar-right">
          {mode === 'topbar' ? (
            <span className="qc-stage-topentry">
              <QuickChatEntryChip avatar={topbarAvatarOf(avatar)} size="sm" />
            </span>
          ) : null}
          <span className="qc-stage-account" />
        </span>
      </div>

      <div className="qc-stage-page">
        <span className="qc-stage-line qc-stage-line--w42" />
        <span className="qc-stage-line qc-stage-line--w58" />
        <span className="qc-stage-line qc-stage-line--w33" />
      </div>

      <div className="qc-stage-panel">
        <div className="qc-stage-panel-head">
          <QuickChatAvatarArt
            avatar={mode === 'topbar' ? topbarAvatarOf(avatar) : avatar}
            size="sm"
          />
          <span className="qc-stage-panel-title">{copy.title}</span>
          <Tag color="default" className="qc-stage-panel-tag">{copy.badge}</Tag>
        </div>
        <span className="qc-stage-panel-line qc-stage-line--w82" />
        <span className="qc-stage-panel-line qc-stage-line--w64" />
        <span className="qc-stage-panel-line qc-stage-line--w74" />
        <div className="qc-stage-panel-input" />
      </div>

      {mode === 'floating' ? (
        <span className="qc-stage-fab">
          <QuickChatEntryChip avatar={avatar} size="md" />
        </span>
      ) : null}

      {canChat ? null : <span className="qc-stage-locked">{copy.locked}</span>}
    </div>
  );
}
