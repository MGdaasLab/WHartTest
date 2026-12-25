import React, { useMemo } from 'react';
import { Alert, Button, Checkbox, Spin } from 'antd';
import { AppIcon, EmptyData } from '../../../components';
import { ArrowLeft, Check, RefreshCw, Sparkles } from 'lucide-react';
import type { StoredImproveSuggestion } from '../../../api';
import type { TestCase } from '../../../types';
import type { Copy } from '../../../i18n';
import type { AiImproveController } from '../hooks/useAiImprove';
import {
  diffSteps,
  diffText,
  formatStepText,
  suggestionBeforeValue,
} from '../utils/improveDiff';
import type { DiffToken, StepDiffRow, TextDiff } from '../utils/improveDiff';
import { toCaseSteps } from '../utils/steps';

function localizeWarning(raw: string, t: Copy): string {
  if (raw === 'ai_output_truncated' || raw === 'suggestions_dropped') {
    const copy = t.warnings[raw];
    if (typeof copy === 'string') return copy;
    if (typeof copy === 'function') return copy();
  }
  const match = /^suggestions_dropped:(\d+)$/.exec(raw);
  if (match) return t.aiSuggestionsDropped(match[1]);
  return raw;
}

function TokenSpans({ tokens, empty }: { tokens: DiffToken[]; empty: string }) {
  if (!tokens.length) return <span className="tc-ai-empty">{empty}</span>;
  return (
    <>
      {tokens.map((token, index) => {
        if (token.kind === 'same') return <React.Fragment key={index}>{token.text}</React.Fragment>;
        return (
          <span key={index} className={token.kind === 'del' ? 'tc-ai-seg-del' : 'tc-ai-seg-ins'}>
            {token.text}
          </span>
        );
      })}
    </>
  );
}

function TextCompare({ diff, t }: { diff: TextDiff; t: Copy }) {
  return (
    <div className="tc-ai-compare">
      <div className="tc-ai-compare-col tc-ai-compare-col--before">
        <div className="tc-ai-compare-label">{t.aiDiffBefore}</div>
        <div className="tc-ai-compare-value">
          <TokenSpans tokens={diff.before} empty={t.suggestionEmpty} />
        </div>
      </div>
      <div className="tc-ai-compare-col">
        <div className="tc-ai-compare-label">{t.aiDiffAfter}</div>
        <div className="tc-ai-compare-value">
          <TokenSpans tokens={diff.after} empty={t.suggestionEmpty} />
        </div>
      </div>
    </div>
  );
}

function StepsCompare({ rows, t }: { rows: StepDiffRow[]; t: Copy }) {
  return (
    <div className="tc-ai-steps">
      <div className="tc-ai-steps-head">
        <span>{t.aiDiffBefore}</span>
        <span>{t.aiDiffAfter}</span>
      </div>
      {rows.map((row, index) => {
        if (row.kind === 'same') {
          return (
            <div key={index} className="tc-ai-steps-same">
              <span className="tc-ai-step-no">{row.index}.</span>
              <span>{formatStepText(row.step)}</span>
            </div>
          );
        }
        const beforeTokens: DiffToken[] = row.kind === 'modified'
          ? row.beforeText
          : row.kind === 'removed' ? [{ kind: 'del', text: formatStepText(row.step) }] : [];
        const afterTokens: DiffToken[] = row.kind === 'modified'
          ? row.afterText
          : row.kind === 'added' ? [{ kind: 'ins', text: formatStepText(row.step) }] : [];
        const beforeNo = row.kind === 'modified' || row.kind === 'removed' ? row.beforeIndex : null;
        const afterNo = row.kind === 'modified' || row.kind === 'added' ? row.afterIndex : null;
        return (
          <div key={index} className="tc-ai-steps-row">
            <div className="tc-ai-steps-cell tc-ai-steps-cell--before">
              {beforeNo !== null && (
                <>
                  <span className="tc-ai-step-no">{beforeNo}.</span>
                  <TokenSpans tokens={beforeTokens} empty="" />
                </>
              )}
            </div>
            <div className="tc-ai-steps-cell tc-ai-steps-cell--after">
              {afterNo !== null && (
                <>
                  <span className="tc-ai-step-no">{afterNo}.</span>
                  <TokenSpans tokens={afterTokens} empty="" />
                </>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function SuggestionCard({
  item,
  caseItem,
  picked,
  disabled,
  onToggle,
  t,
}: {
  item: StoredImproveSuggestion;
  caseItem: TestCase | null;
  picked: boolean;
  disabled: boolean;
  onToggle: (key: string, checked: boolean) => void;
  t: Copy;
}) {
  const label = t.suggestionLabels[item.field] || item.field;
  const before = suggestionBeforeValue(caseItem, item.field);
  const stepsMode = item.field === 'steps';
  const textDiff = useMemo(() => {
    if (stepsMode) return null;
    const oldText = Array.isArray(before) ? '' : String(before ?? '');
    const newText = typeof item.value === 'string' ? item.value : '';
    return diffText(oldText, newText);
  }, [stepsMode, before, item.value]);
  const stepRows = useMemo(() => {
    if (!stepsMode) return null;
    return diffSteps(toCaseSteps(before), toCaseSteps(item.value));
  }, [stepsMode, before, item.value]);

  return (
    <section className={`tc-ai-card${picked ? '' : ' tc-ai-card--unpicked'}`} aria-label={label}>
      <div className="tc-ai-card-head">
        <Checkbox
          className="tc-ai-card-check"
          checked={picked}
          disabled={disabled}
          onChange={(event) => onToggle(item.key, event.target.checked)}
          aria-label={t.aiAdoptSuggestion(label)}
        />
        <div className="tc-ai-card-headmain">
          <div className="tc-ai-field">{label}</div>
          {item.reason && <div className="tc-ai-reason">{item.reason}</div>}
        </div>
      </div>
      <div className="tc-ai-card-body">
        {stepRows ? <StepsCompare rows={stepRows} t={t} /> : textDiff ? <TextCompare diff={textDiff} t={t} /> : null}
      </div>
    </section>
  );
}

export function AiImprovePanel({
  ai,
  caseItem,
  t,
}: {
  ai: AiImproveController;
  caseItem: TestCase | null;
  t: Copy;
}) {
  if (ai.loading) {
    return (
      <div className="tc-ai-waiting">
        <Spin />
      </div>
    );
  }
  if (ai.phase === 'idle') return null;
  if (ai.running) {
    return (
      <div className="tc-ai-waiting">
        <Spin />
        <div className="tc-ai-waiting-title">{t.aiImproveRunning}</div>
        <div className="tc-ai-waiting-meta">{t.aiWaited(ai.elapsed)}</div>
        <div className="tc-ai-waiting-hint">{t.aiImproveCanLeave}</div>
      </div>
    );
  }
  const warnings = ai.warnings
    .map((raw) => localizeWarning(raw, t))
    .filter(Boolean);
  const allPicked = ai.suggestions.length > 0 && ai.pickedCount === ai.suggestions.length;
  return (
    <div className="tc-ai-panel">
      {ai.error && <Alert type="error" showIcon message={ai.error} />}
      {ai.summary && ai.phase !== 'error' && (
        <div className="tc-ai-summary">
          <AppIcon icon={Sparkles} size={16} className="tc-ai-summary-icon" />
          <div className="tc-ai-summary-text">{ai.summary}</div>
        </div>
      )}
      {warnings.length > 0 && (
        <Alert type="warning" showIcon message={warnings.join(' ')} />
      )}
      {ai.phase === 'empty' ? (
        <EmptyData variant="plain" title={t.aiImproveNoSuggestions} description="" />
      ) : ai.phase === 'ready' && ai.suggestions.length > 0 ? (
        <>
          <div className="tc-ai-toolbar">
            <Checkbox
              indeterminate={ai.pickedCount > 0 && ai.pickedCount < ai.suggestions.length}
              checked={allPicked}
              disabled={ai.applying}
              onChange={(event) => ai.setAll(event.target.checked)}
            >
              {t.aiSelectAll}
            </Checkbox>
            <span className="tc-ai-toolbar-count">
              {t.aiDiffAdoptHint(String(ai.pickedCount), String(ai.suggestions.length))}
            </span>
          </div>
          <div className="tc-ai-list">
            {ai.suggestions.map((item) => (
              <SuggestionCard
                key={item.key}
                item={item}
                caseItem={caseItem}
                picked={ai.picked.has(item.key)}
                disabled={ai.applying}
                onToggle={ai.toggle}
                t={t}
              />
            ))}
          </div>
        </>
      ) : null}
    </div>
  );
}

export function AiImproveFooter({
  ai,
  t,
  backLabel,
  onBack,
}: {
  ai: AiImproveController;
  t: Copy;
  backLabel: string;
  onBack: () => void;
}) {
  const showRegenerate = ai.phase === 'ready' || ai.phase === 'empty' || ai.phase === 'error';
  const ready = ai.phase === 'ready' && ai.suggestions.length > 0;
  return (
    <div className="tc-ai-footer">
      <Button
        icon={<AppIcon icon={ArrowLeft} size={14} />}
        onClick={onBack}
        disabled={ai.applying}
      >
        {backLabel}
      </Button>
      <div className="tc-ai-footer-actions">
        {showRegenerate && (
          <Button
            icon={<AppIcon icon={RefreshCw} size={14} />}
            onClick={ai.regenerate}
            disabled={ai.applying}
          >
            {t.aiRegenerate}
          </Button>
        )}
        {ready && (
          <>
            <Button
              onClick={() => ai.apply(true)}
              loading={ai.applying}
            >
              {t.adoptAll}
            </Button>
            <Button
              type="primary"
              icon={<AppIcon icon={Check} size={14} />}
              onClick={() => ai.apply(false)}
              loading={ai.applying}
              disabled={ai.pickedCount === 0}
            >
              {t.adoptSelected(String(ai.pickedCount))}
            </Button>
          </>
        )}
      </div>
    </div>
  );
}

export function AiImproveTrigger({
  t,
  running,
  readyCount,
  loading,
  disabled,
  onClick,
}: {
  t: Copy;
  running: boolean;
  readyCount: number;
  loading?: boolean;
  disabled?: boolean;
  onClick: () => void;
}) {
  return (
    <Button
      icon={running ? <Spin size="small" /> : <AppIcon icon={Sparkles} size={14} />}
      onClick={onClick}
      disabled={disabled}
      loading={loading}
      title={running ? t.aiImproveRunning : undefined}
    >
      {t.aiImprove}
      {!running && readyCount > 0 && (
        <span className="tc-ai-trigger-count">{readyCount}</span>
      )}
    </Button>
  );
}

export function AiImproveTitle({ ai, t }: { ai: AiImproveController; t: Copy }) {
  const count = ai.phase === 'ready' ? ai.suggestions.length : 0;
  return (
    <span className="tc-ai-dialog-title">
      <span>{t.aiImprove}</span>
      {count > 0 && <span className="tc-ai-title-count">{t.aiImproveCount(count)}</span>}
    </span>
  );
}
