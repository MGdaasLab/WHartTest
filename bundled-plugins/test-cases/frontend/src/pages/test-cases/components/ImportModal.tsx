import React, { useState, useRef, useCallback } from 'react';
import { Button, Alert, Typography, Spin, List, Space } from 'antd';
import { AppDialog, AppUpload } from '../../../components';
import { DownloadOutlined, UploadOutlined, InboxOutlined } from '@ant-design/icons';
import { read, write, fileToBase64, downloadFile, resolveError } from '../../../api';
import type { ImportPreview, Language } from '../../../types';
import type { Copy } from '../../../i18n';

interface Props {
  open: boolean;
  lang: Language;
  t: Copy;
  onClose: () => void;
  onImported: () => void;
}

export function ImportModal({ open, lang, t, onClose, onImported }: Props) {
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [parsing, setParsing] = useState(false);
  const [importing, setImporting] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState<number | null>(null);
  const [duplicates, setDuplicates] = useState(0);
  const [templateBusy, setTemplateBusy] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const reset = useCallback(() => {
    setFile(null); setPreview(null); setParsing(false);
    setImporting(false); setError(''); setResult(null); setDuplicates(0);
    if (fileInputRef.current) fileInputRef.current.value = '';
  }, []);

  const handleClose = () => { reset(); onClose(); };

  const downloadTemplate = async () => {
    setTemplateBusy(true);
    try {
      const res = await read('imports/template', {}) as { filename?: string; mimeType?: string; contentBase64?: string };
      if (res?.contentBase64) {
        await downloadFile(res.filename || 'template.xlsx', res.mimeType || 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', res.contentBase64);
      }
    } catch (e) {
      setError(resolveError(e, t.errorCodes, lang));
    } finally { setTemplateBusy(false); }
  };

  const handleFile = async (f: File) => {
    reset();
    setFile(f);
    setParsing(true);
    setError('');
    try {
      const base64 = await fileToBase64(f);
      const res = await write('imports/preview', {
        filename: f.name, mimeType: f.type || 'application/octet-stream', contentBase64: base64,
      }) as ImportPreview;
      setPreview(res);
    } catch (e) {
      setError(resolveError(e, t.errorCodes, lang));
    } finally { setParsing(false); }
  };

  const doImport = async () => {
    if (!file || !preview) return;
    setImporting(true);
    setError('');
    try {
      const base64 = await fileToBase64(file);
      const res = await write('imports/apply', {
        filename: file.name, mimeType: file.type || 'application/octet-stream', contentBase64: base64,
      }) as { imported?: number; created?: number; duplicates?: number };
      const count = Number(res?.imported ?? res?.created) || 0;
      // 与已有用例同标题的行在服务端被跳过（WHTEST-1346）：数量单独说一句，不算失败。
      setDuplicates(Number(res?.duplicates) || 0);
      setResult(count);
      onImported();
    } catch (e) {
      setError(resolveError(e, t.errorCodes, lang));
    } finally { setImporting(false); }
  };

  const canImport = preview && preview.valid > 0 && !parsing && !importing;

  return (
    <AppDialog
      title={t.importTitle}
      open={open}
      onClose={handleClose}
      busy={importing}
      size="md"
      footer={result !== null ? (
        <Button onClick={handleClose}>{t.close}</Button>
      ) : (
        <Space>
          <Button onClick={handleClose}>{t.cancel}</Button>
          <Button type="primary" onClick={doImport} disabled={!canImport} loading={importing}>
            {t.importStart}
          </Button>
        </Space>
      )}
    >
      {error && <Alert type="error" message={error} showIcon style={{ marginBottom: 12 }} />}
      {result !== null ? (
        <Alert
          type="success"
          message={duplicates > 0 ? t.importDoneSkipped(String(result), String(duplicates)) : t.importDone(String(result))}
          showIcon
        />
      ) : (
        <>
          <Space style={{ marginBottom: 12 }}>
            <Button icon={<DownloadOutlined />} onClick={downloadTemplate} loading={templateBusy}>
              {t.downloadTemplate}
            </Button>
          </Space>
          <AppUpload.Dragger
            accept=".xlsx,.csv"
            maxCount={1}
            showUploadList={false}
            beforeUpload={(f) => { void handleFile(f); return false; }}
            style={{ marginBottom: 12 }}
          >
            <p className="ant-upload-drag-icon"><InboxOutlined /></p>
            <p className="ant-upload-text" style={{ fontSize: 13 }}>{file ? file.name : t.importCases}</p>
          </AppUpload.Dragger>
          {parsing && <div style={{ textAlign: 'center', padding: 12 }}><Spin /> {t.importParsing}</div>}
          {preview && (
            <>
              <Typography.Text strong style={{ display: 'block', marginBottom: 8 }}>
                {t.importPreviewStats(String(preview.total), String(preview.valid), String(preview.invalid))}
              </Typography.Text>
              {(preview.sample?.length ?? 0) > 0 && (
                <List
                  dataSource={preview.sample || []}
                  style={{ marginBottom: 8 }}
                  renderItem={(item) => (
                    <List.Item style={{ padding: '6px 0' }}>
                      <Typography.Text style={{ fontSize: 13 }} ellipsis>
                        {item.title}{item.module ? ` · ${item.module}` : ''}{item.priority ? ` · ${item.priority}` : ''}
                      </Typography.Text>
                    </List.Item>
                  )}
                />
              )}
              {(preview.errors?.length ?? 0) > 0 && (
                <>
                  <Typography.Text strong style={{ fontSize: 13 }}>
                    {t.importErrorsTitle(String(preview.errors.length))}
                  </Typography.Text>
                  <div className="tc-import-errors" style={{ marginTop: 4 }}>
                    {preview.errors.slice(0, 20).map((e, i) => (
                      <div key={i} className="tc-import-error">
                        <span style={{ fontWeight: 500, flexShrink: 0 }}>{t.importRowLabel(String(e.row))}</span>
                        <span>{t.importRowErrors[e.code] ? (typeof t.importRowErrors[e.code] === 'function' ? (t.importRowErrors[e.code] as (d: string) => string)(e.detail || '') : String(t.importRowErrors[e.code])) : e.message || e.code}</span>
                      </div>
                    ))}
                  </div>
                  {preview.errorsTruncated && (
                    <Typography.Text type="secondary" style={{ fontSize: 13 }}>{t.importErrorsMore}</Typography.Text>
                  )}
                </>
              )}
              {preview.total === 0 && <Alert type="info" message={t.importNoData} />}
              {preview.total > 0 && preview.valid === 0 && <Alert type="warning" message={t.importAllInvalid} />}
            </>
          )}
        </>
      )}
    </AppDialog>
  );
}


