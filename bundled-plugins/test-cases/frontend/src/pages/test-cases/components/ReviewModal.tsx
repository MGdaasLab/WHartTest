import React, { useCallback, useEffect, useState } from 'react';
import { Space, Button, Tag, Alert, Spin, Typography, App as AntdApp } from 'antd';
import { AppDrawer } from '../../../components';
import { CheckOutlined, CloseOutlined, UndoOutlined } from '@ant-design/icons';
import { read, resolveError } from '../../../api';
import type { TestCase, Language } from '../../../types';
import type { Copy } from '../../../i18n';
import { reviewCase } from '../hooks/useCases';
import { CaseDetail } from './CaseDetail';
import { AiImproveFooter, AiImprovePanel, AiImproveTitle, AiImproveTrigger } from './AiImprove';
import { useAiImprove } from '../hooks/useAiImprove';
import { countAppliedChanges } from '../utils/improve';

interface Props {
  open: boolean;
  caseItem: TestCase | null;
  lang: Language;
  t: Copy;
  canWrite: boolean;
  onClose: () => void;
  onDone: () => void;
  onCaseChanged: () => void;
}

function statusColor(status: string): string {
  if (status === 'approved') return 'success';
  if (status === 'rejected') return 'error';
  return 'processing';
}

export function ReviewModal({
  open, caseItem, lang, t, canWrite, onClose, onDone, onCaseChanged,
}: Props) {
  const { message } = AntdApp.useApp();
  const [busy, setBusy] = useState(false);
  const [detail, setDetail] = useState<TestCase | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [reloadToken, setReloadToken] = useState(0);
  const [aiOpen, setAiOpen] = useState(false);
  const caseId = caseItem?.id || '';

  // The list row is brief; the reviewer must see the stored steps, preconditions, tags and
  // requirements, and AI improve reads the stored case. Reload whenever the dialog opens.
  useEffect(() => {
    setAiOpen(false);
    setLoadError('');
    setDetail(null);
    setLoading(false);
    if (!open || !caseId) return undefined;
    let cancelled = false;
    setLoading(true);
    void (async () => {
      try {
        const res = await read('cases/get', { id: caseId }) as { item?: TestCase };
        const item = res?.item;
        if (cancelled) return;
        if (!item?.id) throw new Error(t.errorCodes.not_found);
        setDetail(item);
      } catch (e) {
        if (!cancelled) setLoadError(resolveError(e, t.errorCodes, lang));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [open, caseId, reloadToken, lang, t]);

  const handleApplied = useCallback((item: TestCase, statusBefore: string) => {
    const previous = detail ?? caseItem;
    setDetail(item);
    const reset = statusBefore === 'approved' && item.status === 'pending';
    const changed = String(countAppliedChanges(item, previous));
    message[reset ? 'info' : 'success'](
      reset ? t.improveAppliedReset(changed) : t.improveAppliedOk(changed),
    );
    onCaseChanged();
  }, [detail, caseItem, message, t, onCaseChanged]);

  const activeCase = caseItem && detail && detail.id === caseItem.id ? detail : null;
  const ai = useAiImprove({
    active: open && Boolean(activeCase),
    open: aiOpen,
    caseItem: activeCase,
    lang,
    t,
    onApplied: handleApplied,
    onExit: () => setAiOpen(false),
    onReady: (count) => message.info(t.aiImproveReady(String(count))),
  });

  if (!caseItem) return null;

  const displayCase = activeCase ?? caseItem;
  const status = String(displayCase.status);
  // Reviewing without the stored detail is what this dialog exists to prevent; keep the
  // decisions disabled until the detail has loaded and retry on failure.
  const detailReady = Boolean(activeCase);

  const doAction = async (action: 'approve' | 'reject' | 'submit') => {
    if (busy || !detailReady) return;
    setBusy(true);
    try {
      await reviewCase(caseItem.id, action);
      onDone();
      onClose();
    } catch (e) {
      message.error(resolveError(e, t.errorCodes, lang));
    } finally {
      setBusy(false);
    }
  };

  const footer = aiOpen ? (
    <AiImproveFooter
      ai={ai}
      t={t}
      backLabel={t.aiBackToDetail}
      onBack={() => setAiOpen(false)}
    />
  ) : (
    <div className="tc-review-footer">
      <AiImproveTrigger
        t={t}
        running={ai.running}
        readyCount={ai.phase === 'ready' ? ai.suggestions.length : 0}
        disabled={!detailReady || !canWrite || busy}
        onClick={() => setAiOpen(true)}
      />
      <Space wrap>
        <Button onClick={onClose} disabled={busy}>{t.close}</Button>
        {status === 'rejected' && (
          <Button
            icon={<UndoOutlined />}
            disabled={!detailReady || busy || !canWrite}
            onClick={() => void doAction('submit')}
          >
            {t.submitReview}
          </Button>
        )}
        {status === 'pending' && (
          <>
            <Button
              danger
              icon={<CloseOutlined />}
              disabled={!detailReady || busy || !canWrite}
              onClick={() => void doAction('reject')}
            >
              {t.reject}
            </Button>
            <Button
              type="primary"
              icon={<CheckOutlined />}
              loading={busy}
              disabled={!detailReady || !canWrite}
              onClick={() => void doAction('approve')}
            >
              {t.approve}
            </Button>
          </>
        )}
      </Space>
    </div>
  );

  return (
    <AppDrawer
      title={aiOpen ? <AiImproveTitle ai={ai} t={t} /> : t.reviewTitle}
      open={open}
      onClose={ai.applying ? () => undefined : onClose}
      size={760}
      keyboard={!busy && !ai.applying}
      closable={!busy && !ai.applying}
      footer={footer}
    >
      {aiOpen ? (
        <AiImprovePanel ai={ai} caseItem={activeCase} t={t} />
      ) : (
        <>
      <div className="tc-review-head">
        <div className="tc-review-meta">
          <span className="tc-review-code">{displayCase.code}</span>
          <Tag color={statusColor(status)} style={{ marginInlineEnd: 0 }}>
            {t.statusLabels[status] || status}
          </Tag>
        </div>
        <Typography.Title level={5} className="tc-review-title">
          {displayCase.title}
        </Typography.Title>
      </div>
      {loadError && (
        <Alert
          type="error"
          showIcon
          message={loadError}
          action={(
            <Button disabled={loading} onClick={() => setReloadToken((n) => n + 1)}>
              {t.retry}
            </Button>
          )}
          style={{ marginBottom: 12 }}
        />
      )}
      {loading && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message={<Space size={8}><Spin />{t.loading}</Space>}
        />
      )}
      {activeCase && <CaseDetail item={activeCase} t={t} />}
        </>
      )}
    </AppDrawer>
  );
}
