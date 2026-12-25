/**
 * form-data body editor: an ordered list of text / file fields.
 *
 * Each file field stores a `fileId` returned by `files/upload`; choosing a local file uploads
 * its bytes to the plugin store right away and keeps only the metadata reference in the body.
 * Rows are controlled by RequestEditor (parsed from / serialized to `body.body`).
 */
import React, { useState } from 'react';
import { App as AntdApp, Button, Checkbox, Input, Select, Spin } from 'antd';
import { File as FileIcon, Plus, Upload, X } from 'lucide-react';
import { resolveError, uploadFormFile } from '../../../../api';
import { MAX_UPLOAD_FILE_BYTES } from '../../../../constants';
import { useHost } from '../../../../hooks/useHost';
import { getCopy } from '../../../../i18n';
import { AppIcon } from '../../../../components/icon/AppIcon';
import { AppUpload } from '../../../../components/upload';
import type { MultipartField } from '../../../../types';
import { newMultipartField } from './multipart';

export interface MultipartTableProps {
  value: MultipartField[];
  onChange: (next: MultipartField[]) => void;
  disabled?: boolean;
}

export function MultipartTable({ value, onChange, disabled = false }: MultipartTableProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  const [uploading, setUploading] = useState<ReadonlySet<string>>(new Set());

  const patch = (id: string, next: Partial<MultipartField>) => {
    onChange(value.map((row) => (row.id === id ? { ...row, ...next } : row)));
  };

  const remove = (id: string) => {
    onChange(value.filter((row) => row.id !== id));
  };

  const add = () => {
    onChange([...value, newMultipartField()]);
  };

  const setBusy = (id: string, busy: boolean) => {
    setUploading((prev) => {
      const next = new Set(prev);
      if (busy) next.add(id);
      else next.delete(id);
      return next;
    });
  };

  const pickFile = async (rowId: string, chosen: File | null | undefined) => {
    if (!chosen) return;
    if (chosen.size > MAX_UPLOAD_FILE_BYTES) {
      message.error(t.multipartFileTooLarge);
      return;
    }
    setBusy(rowId, true);
    try {
      const info = await uploadFormFile(chosen);
      patch(rowId, { fileId: info.id, filename: info.filename || chosen.name || 'file' });
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    } finally {
      setBusy(rowId, false);
    }
  };

  const typeOptions = [
    { value: 'text', label: t.fieldTypeLabels.text },
    { value: 'file', label: t.fieldTypeLabels.file },
  ];

  return (
    <div className="at-mp" role="group" aria-label={t.bodyTypeLabels.multipart}>
      <div className="at-mp-head" role="row">
        <span aria-hidden="true" />
        <span>{t.colKey}</span>
        <span>{t.multipartTypeLabel}</span>
        <span>{t.colValue}</span>
        <span aria-hidden="true" />
      </div>
      {value.length ? (
        value.map((row) => {
          const off = disabled || row.enabled === false;
          const busy = uploading.has(row.id);
          return (
            <div key={row.id} className={`at-mp-row${row.enabled === false ? ' is-off' : ''}`} role="row">
              <span className="at-kv-check">
                <Checkbox
                  checked={row.enabled !== false}
                  aria-label={t.toggleEnabledTitle}
                  title={t.toggleEnabledTitle}
                  disabled={disabled}
                  onChange={(e) => patch(row.id, { enabled: e.target.checked })}
                />
              </span>
              <Input
                className="at-mono"
                value={row.key}
                placeholder={t.multipartKeyPlaceholder}
                aria-label={t.colKey}
                spellCheck={false}
                autoComplete="off"
                disabled={off}
                onChange={(e) => patch(row.id, { key: e.target.value })}
              />
              <Select
                value={row.type}
                options={typeOptions}
                aria-label={t.multipartTypeLabel}
                disabled={off}
                onChange={(next) =>
                  patch(
                    row.id,
                    next === 'file' ? { type: 'file', value: '' } : { type: 'text', fileId: '', filename: '' },
                  )
                }
              />
              {row.type === 'file' ? (
                <div className="at-mp-file">
                  <span className="at-mp-file-name" title={row.filename || t.multipartFileNone}>
                    <AppIcon icon={FileIcon} size={14} />
                    <span className="at-ellipsis">{row.filename || t.multipartFileNone}</span>
                  </span>
                  <AppUpload
                    showUploadList={false}
                    multiple={false}
                    disabled={off || busy}
                    beforeUpload={(chosen) => {
                      void pickFile(row.id, chosen as unknown as File);
                      return false;
                    }}
                  >
                    <Button
                      variant="text"
                      color="default"
                      disabled={off || busy}
                      aria-label={row.fileId ? t.multipartReplaceFile : t.multipartChooseFile}
                    >
                      {busy ? (
                        <Spin size="small" />
                      ) : (
                        <AppIcon icon={Upload} size={14} />
                      )}
                      {busy ? t.multipartUploading : row.fileId ? t.multipartReplaceFile : t.multipartChooseFile}
                    </Button>
                  </AppUpload>
                </div>
              ) : (
                <Input
                  value={row.value}
                  placeholder={t.valuePlaceholder}
                  aria-label={t.colValue}
                  spellCheck={false}
                  autoComplete="off"
                  disabled={off}
                  onChange={(e) => patch(row.id, { value: e.target.value })}
                />
              )}
              <Button
                variant="text"
                color="danger"
                className="at-kv-del"
                icon={<AppIcon icon={X} size={14} />}
                title={t.actionRemove}
                aria-label={t.actionRemove}
                disabled={disabled}
                onClick={() => remove(row.id)}
              />
            </div>
          );
        })
      ) : (
        <div className="at-hint">{t.multipartEmpty}</div>
      )}
      <div className="at-mp-foot">
        <Button
          variant="text"
          color="default"
          icon={<AppIcon icon={Plus} size={14} />}
          disabled={disabled}
          onClick={add}
        >
          {t.multipartAddField}
        </Button>
      </div>
    </div>
  );
}
