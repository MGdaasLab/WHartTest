import { useEffect, useState } from 'react';
import { App as AntdApp, Button, Checkbox, Tag, Typography } from 'antd';
import { AppDialog } from '../../../../components/AppDialog';
import { SettingOutlined } from '@ant-design/icons';
import { useHost } from '../../../../hooks/useHost';
import {
  dimensionsSnapshot,
  getDocReviewData,
  useReviewStoreVersion,
} from './runStore';
import {
  asRecord,
  copyLabel,
  findCheckForDim,
  getFailedReviewDimensions,
  isChecklistItemFailed,
  numVal,
  strVal,
  type CheckRow,
  type DimRow,
} from './checks';

interface Props {
  open: boolean;
  /** Document whose review is about to (re)run. */
  docId: string;
  onClose: () => void;
  onStart: (dimensionIds: string[], mergeExisting: boolean) => void;
  onManageDims: () => void;
}

interface PickStatus {
  failed: boolean;
  score: number | null;
  result: string;
  note: string;
}

function statusOf(dim: DimRow, checklist: CheckRow[]): PickStatus {
  const chk = asRecord(findCheckForDim(dim, checklist));
  if (!chk) return { failed: false, score: null, result: '', note: '' };
  return {
    failed: isChecklistItemFailed(chk),
    score: numVal(chk.score),
    result: strVal(chk.result),
    note: strVal(chk.note),
  };
}

/**
 * Dimension picker before (re-)running the AI review: prevents blind full re-runs, defaults to
 * failed-only selection and states up front whether the run merges into the existing report.
 */
export function DimensionPickDialog({ open, docId, onClose, onStart, onManageDims }: Props) {
  const host = useHost();
  const copy = host.t;
  useReviewStoreVersion();
  const [selected, setSelected] = useState<Set<string>>(new Set());

  const { dims } = dimensionsSnapshot();
  const review = open && docId ? getDocReviewData(docId)?.review || null : null;
  const checklist: CheckRow[] = review
    ? ((asRecord(review)?.checklist as unknown as CheckRow[] | undefined) || [])
    : [];

  useEffect(() => {
    if (!open || !docId) return;
    const { failedDims } = getFailedReviewDimensions(review, dims);
    const defaults = failedDims.length
      ? failedDims.map((d) => d.id)
      : dims.filter((d) => d.enabled).map((d) => d.id);
    const next = defaults.length ? defaults : dims.length ? [dims[0].id] : [];
    setSelected(new Set(next));
  }, [open, docId, review, dims]);

  const enabledDims = dims.filter((d) => d.enabled);
  const { failedDims } = getFailedReviewDimensions(review, dims);
  const failedIdSet = new Set(failedDims.map((d) => d.id));

  const selectedList = dims.filter((d) => selected.has(d.id));
  const selCount = selectedList.length;
  const isOnlyFailed =
    failedDims.length > 0 &&
    selCount === failedDims.length &&
    selectedList.every((d) => failedIdSet.has(d.id));
  const allEnabledSelected =
    enabledDims.length > 0 &&
    selCount >= enabledDims.length &&
    enabledDims.every((d) => selected.has(d.id));
  const willMerge = Boolean(review && selCount > 0 && (isOnlyFailed || !allEnabledSelected));

  const quickSelect = (mode: 'failed' | 'all' | 'clear') => {
    if (mode === 'failed') {
      setSelected(new Set(failedDims.map((d) => d.id)));
    } else if (mode === 'all') {
      const pool = enabledDims.length ? enabledDims : dims;
      setSelected(new Set(pool.map((d) => d.id)));
    } else {
      setSelected(new Set());
    }
  };

  const start = () => {
    const ids = dims.filter((d) => selected.has(d.id)).map((d) => d.id);
    if (!ids.length) return;
    onStart(ids, Boolean(review && (isOnlyFailed || !allEnabledSelected)));
  };

  const confirmLabel = isOnlyFailed
    ? copy.docReviewPickStartFailed(selCount)
    : willMerge
      ? copy.docReviewPickStartSelected(selCount, dims.length)
      : copy.docReviewPickStartAll(selCount);

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      size="lg"
      title={(
        <span>
          {copy.docReviewPickTitle}
          <Tag style={{ marginLeft: 8 }}>{selCount} / {dims.length}</Tag>
        </span>
      )}
      footer={(
        <div style={{ display: 'flex', justifyContent: 'space-between' }}>
          <Button icon={<SettingOutlined />} onClick={onManageDims}>{copy.editReviewDims}</Button>
          <div style={{ display: 'flex', gap: 8 }}>
            <Button onClick={onClose}>{copy.cancel}</Button>
            <Button type="primary" disabled={selCount === 0} onClick={start}>{confirmLabel}</Button>
          </div>
        </div>
      )}
    >
      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, marginBottom: 10 }}>
        <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
          {failedDims.length > 0 ? (
            <Button type={isOnlyFailed ? 'primary' : 'default'} onClick={() => quickSelect('failed')}>
              {copy.docReviewPickOnlyFailed(failedDims.length)}
            </Button>
          ) : null}
          <Button
            type={!isOnlyFailed && allEnabledSelected ? 'primary' : 'default'}
            onClick={() => quickSelect('all')}
          >
            {copy.docReviewPickAllEnabled(enabledDims.length || dims.length)}
          </Button>
          <Button onClick={() => quickSelect('clear')}>{copy.docReviewPickClear}</Button>
        </div>
      </div>

      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
        {dims.map((dim) => {
          const st = statusOf(dim, checklist);
          const descText = st.failed && st.note ? st.note : dim.description;
          return (
            <label
              key={dim.id}
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 12,
                padding: '6px 8px',
                borderRadius: 6,
                cursor: 'pointer',
                background: st.failed ? 'var(--danger-soft, rgba(255,77,79,0.08))' : 'transparent',
              }}
            >
              <span style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0 }}>
                <Checkbox
                  checked={selected.has(dim.id)}
                  onChange={(e) => {
                    setSelected((prev) => {
                      const next = new Set(prev);
                      if (e.target.checked) next.add(dim.id);
                      else next.delete(dim.id);
                      return next;
                    });
                  }}
                />
                <span style={{ display: 'flex', flexDirection: 'column', minWidth: 0 }}>
                  <span style={{ fontWeight: 500 }}>{dim.name}</span>
                  {descText ? (
                    <Typography.Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-all' }}>
                      {descText}
                    </Typography.Text>
                  ) : null}
                </span>
              </span>
              <span style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
                {st.failed ? (
                  <Tag color="error">{copy.docReviewPickStatusFailed}</Tag>
                ) : st.result ? (
                  <>
                    {st.score !== null ? (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {copy.scorePoints(Math.round(st.score))}
                      </Typography.Text>
                    ) : null}
                    <Tag color={resultTagColor(st.result, st.failed)}>
                      {copyLabel(copy.checkResultLabels, st.result)}
                    </Tag>
                  </>
                ) : (
                  <Tag>{copy.docReviewPickStatusUnreviewed}</Tag>
                )}
              </span>
            </label>
          );
        })}
      </div>

      {selCount > 0 ? (
        <Typography.Text
          type={willMerge ? undefined : 'secondary'}
          style={{ display: 'block', marginTop: 10, fontSize: 12 }}
        >
          {willMerge ? copy.docReviewPickMergeHint(selCount) : copy.docReviewPickFullHint(selCount)}
        </Typography.Text>
      ) : (
        <Typography.Text type="danger" style={{ display: 'block', marginTop: 10, fontSize: 12 }} role="alert">
          {copy.dimAtLeastOneHint}
        </Typography.Text>
      )}
    </AppDialog>
  );
}

function resultTagColor(result: string, failed: boolean): 'success' | 'error' | 'default' | 'warning' {
  if (failed) return 'error';
  if (result === 'pass') return 'success';
  if (result === 'fail') return 'error';
  if (result === 'na') return 'default';
  return 'warning';
}
