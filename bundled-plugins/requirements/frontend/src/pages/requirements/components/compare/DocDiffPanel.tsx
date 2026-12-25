import { useRef, useState } from 'react';
import type { RefObject } from 'react';
import { App, Button, Segmented } from 'antd';
import { CloseOutlined, DiffOutlined, ThunderboltOutlined, UploadOutlined } from '@ant-design/icons';
import type { Copy } from '../../../../i18n';
import type { RequirementDocVersion } from '../../../../types';
import { DiffView } from './DiffView';
import { SafeMarkdown } from '../Markdown';
import type { DiffLayout, DocAiState, DocDiffData, DocLocalTab } from './types';
import { AiRunningState, EmptyState, TagDanger, TagOk, TagWarn } from './ui';

/**
 * 需求变更页签（renderCompareDocPanel 的 React 移植）：局部页签（变更章节 / AI 差异分析二选一）、
 * 章节徽标（新增 / 修改 / 删除计数与定位）、AI 差异分析面板（加载 / 错误 / 结果 / 空态）与差异视图。
 */

interface DocDiffPanelProps {
  copy: Copy;
  docId: string;
  diff: DocDiffData | null;
  diffLoading: boolean;
  diffError: string;
  versions: RequirementDocVersion[];
  fromVersionId: string;
  toVersionId: string;
  layout: DiffLayout;
  changesOnly: boolean;
  onSetLayout: (layout: DiffLayout) => void;
  onSetChangesOnly: (changesOnly: boolean) => void;
  docLocalTab: DocLocalTab;
  onSetDocLocalTab: (tab: DocLocalTab) => void;
  docAi: DocAiState | null;
  /** 当前文档 × 修订对 × 语言的分析键；docAi.key 不等于它即过期，不展示。 */
  docAiKey: string;
  onRunDocAi: () => void;
  onCloseDocAi: () => void;
  onUploadNewVersion: () => void;
}

/** 章节定位（jumpToDiffSection 的 React 移植）：按标题找标题行，滚动 + 闪烁；找不到给提示。 */
function useSectionJump(
  diff: DocDiffData | null,
  layout: DiffLayout,
  viewRef: RefObject<HTMLDivElement | null>,
  onNotFound: () => void,
) {
  return (sectionTitle: string, kind: string) => {
    const container = viewRef.current;
    if (!diff || !container) return;
    const isUnified = layout === 'unified';
    const sourceRows: Array<Record<string, unknown>> = isUnified
      ? (diff.unified as unknown as Array<Record<string, unknown>>)
      : (diff.sideBySide as unknown as Array<Record<string, unknown>>);
    const normalizedTarget = sectionTitle.replace(/\s*\(#\d+\)\s*$/, '').trim();
    const headingRe = /^(#{1,6})\s+(.+?)\s*#*\s*$/;
    const rowText = (row: Record<string, unknown>): string => {
      if (isUnified) {
        if (kind === 'removed' && row.kind === 'insert') return '';
        if (kind !== 'removed' && row.kind === 'delete') return '';
        return String(row.text || '');
      }
      return kind === 'removed' ? String(row.leftText || '') : String(row.rightText || '');
    };

    let headingIdx = -1;
    let headingLevel = 6;
    for (let i = 0; i < sourceRows.length; i += 1) {
      const m = headingRe.exec(rowText(sourceRows[i]).trim());
      if (!m) continue;
      if (m[2].trim() === normalizedTarget) {
        headingIdx = i;
        headingLevel = m[1].length;
        break;
      }
    }
    if (headingIdx < 0) {
      onNotFound();
      return;
    }
    let endIdx = sourceRows.length;
    for (let i = headingIdx + 1; i < sourceRows.length; i += 1) {
      const m = headingRe.exec(rowText(sourceRows[i]).trim());
      if (m && m[1].length <= headingLevel) {
        endIdx = i;
        break;
      }
    }

    let targetTr = container.querySelector('tr[data-diff-row="' + headingIdx + '"]');
    if (!targetTr) {
      for (let i = headingIdx + 1; i < endIdx; i += 1) {
        const cand = container.querySelector('tr[data-diff-row="' + i + '"]');
        if (cand) {
          targetTr = cand;
          break;
        }
      }
    }
    if (!targetTr) {
      onNotFound();
      return;
    }
    container.querySelectorAll('tr.diff-jump-flash').forEach((el) => el.classList.remove('diff-jump-flash'));
    (targetTr as HTMLElement).scrollIntoView({ behavior: 'smooth', block: 'center' });
    void (targetTr as HTMLElement).offsetWidth;
    (targetTr as HTMLElement).classList.add('diff-jump-flash');
  };
}

export function DocDiffPanel({
  copy,
  docId,
  diff,
  diffLoading,
  diffError,
  versions,
  fromVersionId,
  toVersionId,
  layout,
  changesOnly,
  onSetLayout,
  onSetChangesOnly,
  docLocalTab,
  onSetDocLocalTab,
  docAi,
  docAiKey,
  onRunDocAi,
  onCloseDocAi,
  onUploadNewVersion,
}: DocDiffPanelProps) {
  const { message } = App.useApp();
  const viewRef = useRef<HTMLDivElement | null>(null);
  const [sectionsOpen, setSectionsOpen] = useState(false);
  const [activeSection, setActiveSection] = useState<{ title: string; kind: string } | null>(null);
  const jumpToDiffSection = useSectionJump(diff, layout, viewRef, () => {
    message.info(copy.diffSecJumpNotFound);
  });

  const sc = diff?.sectionChanges ?? { added: [], modified: [], removed: [] };
  const totalSec = sc.added.length + sc.modified.length + sc.removed.length;
  const aiVisible = Boolean(docAi && docAi.key === docAiKey);
  const aiActive = docLocalTab === 'docAi';
  // 版本对不可分析（修订不足两个 / 起止相同）时说明原因；差异还在加载时版本未知，不下结论。
  const aiBlocked = !diffLoading && !(versions.length >= 2 && fromVersionId !== toVersionId);

  const sectionButton = (title: string, kind: string, cls: string, prefix: string) => (
    <Button
      key={kind + '-' + title}
      type="text"
      className={'tag ' + cls + ' diff-sec-btn' + (activeSection?.title === title && activeSection?.kind === kind ? ' is-active' : '')}
      title={copy.diffSecJumpTitle}
      onClick={() => {
        setActiveSection({ title, kind });
        jumpToDiffSection(title, kind);
      }}
    >
      {prefix + ' ' + title}
    </Button>
  );

  let content;
  if (diffLoading) {
    content = <AiRunningState title={copy.cmpLoadingDoc} hint={copy.cmpLoadingHint} />;
  } else if (diffError) {
    content = <EmptyState icon={<DiffOutlined />} title={diffError} />;
  } else if (!docId || !diff) {
    content = (
      <div className="diff-single-empty">
        <EmptyState
          icon={<DiffOutlined />}
          title={docId ? copy.cmpNoDocVersionsTitle : copy.docsEmptyTitle}
          desc={docId ? copy.cmpNoDocVersionsDesc : copy.docsEmptyDesc}
          actions={
            docId ? (
              <Button type="primary" icon={<UploadOutlined />} onClick={onUploadNewVersion}>
                {copy.uploadNewVer}
              </Button>
            ) : undefined
          }
        />
      </div>
    );
  } else {
    content = <DiffView ref={viewRef} diff={diff} layout={layout} changesOnly={changesOnly} copy={copy} />;
  }

  return (
    <div className="compare-panel">
      {docId ? (
        <Segmented
          className="cmp-doc-local-tabs"
          options={[
            { label: copy.diffSectionsLabel, value: 'sections' as DocLocalTab },
            { label: copy.cmpAiDocDiff, value: 'docAi' as DocLocalTab },
          ]}
          value={docLocalTab}
          onChange={(v) => onSetDocLocalTab(v as DocLocalTab)}
        />
      ) : null}

      {aiActive ? (
        aiVisible ? (
            <div className="cmp-doc-ai">
              <div className="cmp-doc-ai-head">
                <div className="row gap-8">
                  <ThunderboltOutlined aria-hidden="true" />
                  <b>{copy.cmpAiDocDiffTitle}</b>
                  {docAi?.model ? <span className="tag mono">{docAi.model}</span> : null}
                </div>
                <div className="row gap-8">
                  <Button type="text" onClick={onRunDocAi} disabled={Boolean(docAi?.loading || docAi?.handoffPending)}>
                    {copy.cmpAiDocDiffRegen}
                  </Button>
                  <Button type="text" icon={<CloseOutlined />} aria-label={copy.close} onClick={onCloseDocAi} />
                </div>
              </div>
              <div className="cmp-doc-ai-body">
                {docAi?.loading || docAi?.handoffPending ? (
                  <AiRunningState title={copy.cmpAiDocDiffTitle} hint={copy.cmpAiDocDiffRunning} />
                ) : docAi?.error ? (
                  <div className="muted-sm" style={{ color: 'var(--danger)' }}>
                    {docAi.error}
                  </div>
                ) : (
                  <SafeMarkdown text={docAi?.text || ''} />
                )}
              </div>
            </div>
        ) : (
          <div className="cmp-doc-ai-empty">
            <EmptyState
              icon={<ThunderboltOutlined />}
              title={aiBlocked ? copy.cmpNoDocVersionsTitle : copy.cmpAiDocDiffEmptyTitle}
              desc={aiBlocked ? copy.cmpNoDocVersionsDesc : copy.cmpAiDocDiffEmptyDesc}
            />
          </div>
        )
      ) : null}

      {!aiActive && docId && diff && !diffLoading && !diffError && totalSec > 0 ? (
        <details className="diff-sections-box" open={sectionsOpen} onToggle={(e) => setSectionsOpen((e.target as HTMLDetailsElement).open)}>
          <summary className="diff-sections-summary">
            <span className="diff-sections-summary-left">
              <span className="diff-sections-label">{copy.diffSectionsLabel}</span>
            </span>
            <span className="diff-sections-counts">
              {sc.added.length ? <TagOk>{copy.diffSecAdded(sc.added.length)}</TagOk> : null}
              {sc.modified.length ? <TagWarn>{copy.diffSecModified(sc.modified.length)}</TagWarn> : null}
              {sc.removed.length ? <TagDanger>{copy.diffSecRemoved(sc.removed.length)}</TagDanger> : null}
            </span>
          </summary>
          <div className="diff-sections-list">
            {sc.added.map((s) => sectionButton(s, 'added', 'tag--success', '+'))}
            {sc.modified.map((s) => sectionButton(s, 'modified', 'tag--warning', '~'))}
            {sc.removed.map((s) => sectionButton(s, 'removed', 'tag--danger', '-'))}
          </div>
        </details>
      ) : null}

      {!aiActive ? content : null}
    </div>
  );
}
