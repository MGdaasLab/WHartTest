import { Button, Switch } from 'antd';
import { AudioLines, Braces, CodeXml, Mic } from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import type { Copy } from '../../../i18n';
import type { ComponentStatus, VoiceComponent } from '../../../types';
import { ApiEndpointPanel, ComposerPanel, ProviderPanel, SenseVoicePanel } from './panels';

const COMPONENT_ICONS: Record<string, LucideIcon> = {
  'speech-to-text': AudioLines,
  'speech-to-text-sensevoice': Braces,
  'api-speech-to-text': CodeXml,
  'chat-voice-input': Mic,
};

interface ComponentsListProps {
  lang: 'zh' | 'en';
  t: Copy;
  components: VoiceComponent[];
  enabledCount: number;
  expandedComp: string | null;
  busy: boolean;
  // Render props for each panel, supplied by the page (it owns the actions).
  renderPanel: (comp: VoiceComponent) => React.ReactNode;
  onToggleExpand: (compId: string) => void;
  onToggleComponent: (configKey: string, enabled: boolean) => void;
}

function statusTone(status: ComponentStatus): string {
  if (status === 'ready') return 'ok';
  if (status === 'needs_setup') return 'warn';
  return 'off';
}

/**
 * The four worker-reported components with per-component enable switches and
 * inline configuration panels (one expanded at a time, like the legacy UI).
 */
export function ComponentsList({
  lang, t, components, enabledCount, expandedComp, busy, renderPanel, onToggleExpand, onToggleComponent,
}: ComponentsListProps) {
  return (
    <section className="vi-components" aria-labelledby="vi-components-heading">
      <div className="vi-section-head">
        <h2 id="vi-components-heading" className="vi-section-title">{t.componentsTitle}</h2>
        <span className="vi-section-meta" data-testid="components-summary">
          {t.componentsCount(components.length, enabledCount)}
        </span>
      </div>
      <div className="vi-component-list">
        {components.map((comp) => {
          const statusKey: ComponentStatus = comp.status || (comp.enabled ? 'ready' : 'disabled');
          const isExpanded = expandedComp === comp.id;
          const Icon = COMPONENT_ICONS[comp.id] || Mic;
          const title = lang === 'en' ? comp.titleEn || comp.title : comp.title;
          const desc = lang === 'en' ? comp.descriptionEn || comp.description : comp.description;
          return (
            <div className="vi-comp-item" key={comp.id} data-comp-id={comp.id}>
              <div className="vi-comp-row">
                <div className="vi-comp-main">
                  <div className="vi-comp-icon"><Icon size={20} /></div>
                  <div className="vi-comp-text">
                    {/* 标题用语言感知的 title（titleEn 回退）：直接渲染 comp.title 会让英文界面恒显中文 */}
                    <div className="vi-comp-title">{title}</div>
                    <div className="vi-comp-desc">{desc}</div>
                    <div className="vi-comp-id">{comp.id}</div>
                    <div className="vi-comp-pkg">{comp.packageName}</div>
                  </div>
                </div>
                <div className="vi-comp-controls">
                  <span className={`vi-status-badge vi-status-badge--${statusTone(statusKey)}`} data-testid={`comp-status-${comp.id}`}>
                    <span className="vi-status-dot" aria-hidden="true" />
                    <span>{t.statusLabels[statusKey]}</span>
                  </span>
                  <Button
                    onClick={() => onToggleExpand(comp.id)}
                    aria-expanded={isExpanded ? 'true' : 'false'}
                    data-testid={`btn-expand-${comp.id}`}
                  >
                    {isExpanded ? t.collapseBtn : t.configureBtn}
                  </Button>
                  <Switch
                    checked={comp.enabled}
                    onChange={(next) => onToggleComponent(comp.configKey, next)}
                    aria-label={title}
                    data-testid={`comp-switch-${comp.id}`}
                  />
                </div>
              </div>
              {isExpanded ? renderPanel(comp) : null}
            </div>
          );
        })}
      </div>
    </section>
  );
}
