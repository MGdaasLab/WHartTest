import { useEffect, useRef, useState } from 'react';
import { Alert, App, Button, Space, Spin, Tabs, Tag } from 'antd';
import { AuditOutlined, DeleteOutlined, DiffOutlined, DownloadOutlined, ThunderboltOutlined, UploadOutlined } from '@ant-design/icons';
import { useHost } from '../../../hooks/useHost';
import { errMsg } from '../../../api';
import type { RequirementDocument, RequirementDocVersion } from '../../../types';
import { api, downloadDocumentOriginal } from '../api';
import { displayDocStatus, formatSize, formatTime } from '../utils/format';
import { SafeMarkdown } from './Markdown';
import { useConfirmDialog } from './ConfirmDialog';
import { AppDrawer } from '../../../components/drawer';

export interface DocViewerDrawerProps {
  open: boolean;
  docId: string;
  /** 打开时定位的历史版本；空 = 最新版本。抽屉内切换版本走本地状态。 */
  versionId?: string;
  documents?: RequirementDocument[];
  onClose: () => void;
  onUpdateVersion: (docId: string) => void;
  onSplit: (docId: string) => void;
  onReview: (docId: string) => void;
  /** 传入时历史版本面板出现「版本对比」入口（legacy data-vh-diff 语义，≥2 个版本才显示）。 */
  onCompare?: (docId: string) => void;
  /** 本页进行中的文档评审集合：命中时状态 pill 优先显示「AI 审核中」。 */
  runningReviewIds?: Set<string>;
}

/** 服务端版本行比共享类型多四个展示字段（projectVersionName / filename / changeRatio）。 */
interface DocVersionRow extends RequirementDocVersion {
  projectVersionName?: string;
  filename?: string;
  changeRatio?: number;
  uploader?: string;
}

interface ViewerDocument extends RequirementDocument {
  activeVersion?: DocVersionRow | null;
  versions?: DocVersionRow[];
  reviewStatus?: string;
}

type ViewerTab = 'text' | 'history';

/**
 * 文档预览抽屉（legacy docViewerDialog → antd Drawer）：原文预览、历史版本列表、
 * 版本删除（确认 + 勾选知悉）、下载原文。版本对比与上传新版本经回调交父级发起。
 */
export function DocViewerDrawer({ open, docId, versionId, documents, onClose, onUpdateVersion, onSplit, onReview, onCompare, runningReviewIds }: DocViewerDrawerProps) {
  const host = useHost();
  const copy = host.t;
  const { message } = App.useApp();
  const { confirm, dialog } = useConfirmDialog();
  const [doc, setDoc] = useState<ViewerDocument | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [previewVersionId, setPreviewVersionId] = useState('');
  const [activeTab, setActiveTab] = useState<ViewerTab>('text');
  const [reloadToken, setReloadToken] = useState(0);
  const bodyRef = useRef<HTMLDivElement>(null);

  // （重新）打开：预览版本回到 props 给定的版本，页签回到原文。
  useEffect(() => {
    if (!open) return;
    setPreviewVersionId(versionId || '');
    setActiveTab('text');
  }, [open, docId, versionId]);

  useEffect(() => {
    if (!open || !docId) return;
    let cancelled = false;
    setLoading(true);
    setLoadError('');
    void (async () => {
      try {
        const res = await api.getDocument(docId, previewVersionId || undefined);
        if (cancelled) return;
        setDoc((res.document as ViewerDocument) || null);
      } catch (e) {
        if (cancelled) return;
        setDoc(null);
        setLoadError(errMsg(e));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [open, docId, previewVersionId, reloadToken]);

  // 复用同一个抽屉换文档 / 换版本时，把上次读到的滚动位置归零（WHTEST-1277 同源口径）。
  useEffect(() => {
    bodyRef.current?.scrollTo({ top: 0 });
  }, [doc?.id, previewVersionId, activeTab]);

  const versions: DocVersionRow[] = doc?.versions || [];
  const activeVersion = doc?.activeVersion || null;

  const downloadVersion = async (verId: string) => {
    if (!doc) return;
    try {
      await downloadDocumentOriginal(doc.id, verId);
    } catch (e) {
      message.error(errMsg(e));
    }
  };

  const confirmDeleteVersion = (ver: DocVersionRow) => {
    if (!doc) return;
    confirm({
      title: copy.viewerDeleteVersionConfirmTitle,
      message: copy.viewerDeleteVersionConfirmMsg(doc.name, ver.versionLabel || ''),
      actionLabel: copy.actionDelete,
      requireAck: true,
      ackLabel: copy.confirmDeleteAck,
      onConfirm: async () => {
        try {
          await api.deleteDocumentVersion(doc.id, ver.id);
          message.success(copy.viewerVersionDeleted(ver.versionLabel || ''));
          // 删的是正在预览的版本就落回最新版本，否则留在原版本上（重新拉取刷新版本列表与预览）。
          if (previewVersionId === ver.id) setPreviewVersionId('');
          else setReloadToken((n) => n + 1);
        } catch (e) {
          message.error(errMsg(e));
        }
      },
    });
  };

  const previewNode = activeVersion?.text ? (
    <div className="doc-preview-box doc-preview-box--rich">
      <SafeMarkdown text={activeVersion.text} />
    </div>
  ) : (
    <div className="doc-preview-box">(Empty)</div>
  );

  const historyNode = doc ? (
    <div>
      <div className="viewer-history-head">
        <span className="muted-sm">{copy.viewerHistory} ({versions.length})</span>
        <Space size={4} wrap>
          {onCompare && versions.length >= 2 ? (
            <Button icon={<DiffOutlined />} onClick={() => onCompare(doc.id)}>
              {copy.compareVersions}
            </Button>
          ) : null}
          <Button icon={<UploadOutlined />} onClick={() => onUpdateVersion(doc.id)}>
            {copy.actionUpdateVersion}
          </Button>
        </Space>
      </div>
      <div className="viewer-history-list">
        {versions.length === 0 ? (
          <div className="muted-sm" style={{ padding: 12 }}>{copy.cardEmpty}</div>
        ) : versions.map((v, idx) => {
          const isActive = Boolean(v.id) && v.id === (activeVersion?.id || '');
          const isLatest = idx === 0;
          const deltaTag = v.changeKind === 'initial'
            ? <Tag>{copy.lblInitial}</Tag>
            : (
              <Tag color={v.changeKind === 'new_feature' ? 'warning' : 'success'}>
                {Number(v.changeRatio || 0)}%
              </Tag>
            );
          return (
            <div
              key={v.id || idx}
              className={`viewer-ver-item${isActive ? ' is-active' : ''}`}
              role="button"
              tabIndex={0}
              onClick={() => setPreviewVersionId(v.id)}
              onKeyDown={(e) => {
                if (e.key !== 'Enter' && e.key !== ' ') return;
                if ((e.target as HTMLElement).closest('button')) return;
                e.preventDefault();
                setPreviewVersionId(v.id);
              }}
            >
              <div className="viewer-ver-main">
                <div className="viewer-ver-top">
                  <span className="mono viewer-ver-label">{v.versionLabel || '-'}</span>
                  {isLatest ? <Tag color="processing">{copy.viewerLatestBadge}</Tag> : null}
                  {isActive ? <Tag color="success">{copy.viewerCurrentBadge}</Tag> : null}
                  {v.projectVersionName ? <Tag className="mono">{v.projectVersionName}</Tag> : null}
                  {deltaTag}
                </div>
                <div className="viewer-ver-sub">
                  <span>{v.filename || '-'}</span>
                  {v.changeNote ? <span>· {v.changeNote}</span> : null}
                  <span>· {v.uploader || '-'} · {formatTime(v.createdAt)}</span>
                </div>
              </div>
              <Space size={2} onClick={(e) => e.stopPropagation()}>
                <Button
                  type="text"
                  icon={<DownloadOutlined />}
                  onClick={() => void downloadVersion(v.id)}
                >
                  {copy.downloadOriginal}
                </Button>
                {versions.length > 1 ? (
                  <Button
                    type="text"
                    danger
                    icon={<DeleteOutlined />}
                    title={copy.viewerDeleteVersionTitle}
                    onClick={() => confirmDeleteVersion(v)}
                  >
                    {copy.viewerDeleteVersionBtn}
                  </Button>
                ) : null}
              </Space>
            </div>
          );
        })}
      </div>
    </div>
  ) : null;

  const fallbackName = (documents || []).find((d) => d.id === docId)?.name || docId;
  // legacy 同判据：本页正在跑的评审优先显示「AI 审核中」，否则按落库的评审状态。
  const effectiveStatus = docId && runningReviewIds?.has(docId)
    ? 'reviewing'
    : displayDocStatus(doc?.reviewStatus);
  const statusLabel = (copy.docStatusLabels as Record<string, string>)[effectiveStatus] || effectiveStatus;

  return (
    <>
      <AppDrawer
        open={open}
        onClose={onClose}
        size={720}
        destroyOnHidden
        title={doc ? (
          <Space wrap size={8} align="center">
            <span>{doc.name}</span>
            <span className="tag">
              {doc.docType} · {activeVersion?.versionLabel || doc.currentVersion} · {formatSize(activeVersion?.fileSize || doc.fileSize)}
            </span>
            <span className={`status-pill status-pill--${effectiveStatus}`}>{statusLabel}</span>
          </Space>
        ) : fallbackName}
        extra={doc ? (
          <Button icon={<UploadOutlined />} onClick={() => onUpdateVersion(doc.id)}>
            {copy.actionUpdateVersion}
          </Button>
        ) : null}
        footer={doc ? (
          <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap' }}>
            <Space size={8} wrap>
              <Button icon={<DownloadOutlined />} onClick={() => void downloadVersion(activeVersion?.id || '')}>
                {copy.downloadOriginal}
              </Button>
              <Button icon={<ThunderboltOutlined />} onClick={() => onSplit(doc.id)}>{copy.actionSplit}</Button>
              <Button icon={<AuditOutlined />} onClick={() => onReview(doc.id)}>{copy.actionReview}</Button>
            </Space>
            <Button type="primary" onClick={onClose}>{copy.close}</Button>
          </div>
        ) : null}
      >
        {loading ? (
          <div style={{ display: 'flex', justifyContent: 'center', padding: 48 }}>
            <Spin />
          </div>
        ) : loadError ? (
          <Alert
            type="error"
            showIcon
            message={loadError}
            action={(
              <Button onClick={() => setReloadToken((n) => n + 1)}>
                {copy.retrySingleDimBtn}
              </Button>
            )}
          />
        ) : (
          <div ref={bodyRef} style={{ height: '100%', overflow: 'auto' }}>
            <Tabs
              className="doc-viewer-tabs"
              activeKey={activeTab}
              onChange={(key) => setActiveTab(key === 'history' ? 'history' : 'text')}
              items={[
                { key: 'text', label: copy.actionView, children: previewNode },
                { key: 'history', label: `${copy.viewerHistory} (${versions.length})`, children: historyNode },
              ]}
            />
          </div>
        )}
      </AppDrawer>
      {dialog}
    </>
  );
}
