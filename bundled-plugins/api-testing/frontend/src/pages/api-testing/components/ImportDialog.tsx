/**
 * 接口导入弹窗，逐语义移植自原生 `ui/apis.js` 的 importDialog：文件（OpenAPI 3 / Swagger 2 /
 * Postman Collection / cURL，.json .yaml .yml .txt，≤20MB → fileToBase64）与文档 URL 两条入口都
 * 先走 `apis/import-preview` / `apis/import-preview-url` 解析预览（不落库），识别结果勾选后
 * `apis/apply-import` 一次导入；OpenAPI / Swagger 文档里的数据模型（definitions /
 * components.schemas）一并出现在预览里，勾选后走 `models/apply-import` 落库；重复项（当前版本里
 * 已有同方法 + 同路径的接口 / 同名模型）默认不勾，勾上
 * 「更新已存在接口」后重复项改为覆盖更新（同名 method + path 的定义按导入内容改写）。
 */
import React, { useEffect, useRef, useState } from 'react';
import { App as AntdApp, Alert, Button, Checkbox, Input, Spin } from 'antd';
import type { InputRef } from 'antd';
import { FileText, Upload, X } from 'lucide-react';
import { AppDialog } from '../../../components/AppDialog';
import { AppUpload } from '../../../components/upload';
import { AppIcon } from '../../../components/icon/AppIcon';
import { MethodBadge } from '../../../components/badges';
import {
  canWriteLibrary,
  currentVersionParams,
  fileToBase64,
  prepare,
  resolveError,
  write,
} from '../../../api';
import { MAX_IMPORT_BYTES, TOAST_LONG_MS } from '../../../constants';
import { num } from '../../../utils/format';
import { useHost } from '../../../hooks/useHost';
import { useEnvs } from '../../../hooks/useEnvs';
import { usePluginModalMask } from '../../../hooks/usePluginModalMask';
import { getCopy } from '../../../i18n';
import { strText } from './apiTreeModel';

interface ImportItem {
  method?: unknown;
  path?: unknown;
  name?: unknown;
  summary?: unknown;
  duplicate?: unknown;
  [key: string]: unknown;
}

/** 预览里的数据模型行（definitions / components.schemas 的解析产物）。 */
interface ImportModel {
  name?: unknown;
  description?: unknown;
  fields?: unknown;
  duplicate?: unknown;
  [key: string]: unknown;
}

export interface ImportDialogProps {
  open: boolean;
  onClose: () => void;
  /** 导入成功：父组件 afterWrite('apis') + 重取列表。 */
  onImported: () => void;
}

export function ImportDialog({ open, onClose, onImported }: ImportDialogProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const envs = useEnvs();
  const { message } = AntdApp.useApp();
  usePluginModalMask(open);

  const [file, setFile] = useState<{ name: string } | null>(null);
  const [url, setUrl] = useState('');
  const [items, setItems] = useState<ImportItem[]>([]);
  const [models, setModels] = useState<ImportModel[]>([]);
  const [picked, setPicked] = useState<ReadonlySet<number>>(new Set());
  const [pickedModels, setPickedModels] = useState<ReadonlySet<number>>(new Set());
  const [sourceName, setSourceName] = useState('');
  const [sourceRef, setSourceRef] = useState<unknown>(undefined);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [updateExisting, setUpdateExisting] = useState(false);
  const [loading, setLoading] = useState(false);
  const [applying, setApplying] = useState(false);
  const [error, setError] = useState<unknown>(null);

  const seqRef = useRef(0);
  const urlRef = useRef<InputRef | null>(null);
  const writable = canWriteLibrary();

  const clear = () => {
    seqRef.current += 1;
    setFile(null);
    setUrl('');
    setItems([]);
    setModels([]);
    setPicked(new Set());
    setPickedModels(new Set());
    setSourceName('');
    setSourceRef(undefined);
    setWarnings([]);
    setUpdateExisting(false);
    setLoading(false);
    setError(null);
  };

  // 每次打开都是干净入口。
  useEffect(() => {
    if (!open) return;
    clear();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const applyPreview = (res: unknown, fallbackName: string) => {
    const data = (res && typeof res === 'object' ? res : {}) as {
      items?: unknown;
      models?: unknown;
      sourceName?: unknown;
      sourceRef?: unknown;
      warnings?: unknown;
      source_name?: unknown;
      truncated?: unknown;
      returned?: unknown;
      itemsTotal?: unknown;
    };
    const rows = (Array.isArray(data.items) ? data.items : []).filter(
      (item): item is ImportItem => Boolean(item) && typeof item === 'object',
    );
    const modelRows = (Array.isArray(data.models) ? data.models : []).filter(
      (item): item is ImportModel => Boolean(item) && typeof item === 'object',
    );
    setItems(rows);
    setModels(modelRows);
    setSourceName(strText(data.sourceName) || fallbackName);
    setSourceRef(data.sourceRef);
    setWarnings((Array.isArray(data.warnings) ? data.warnings : []).map((line) => strText(line)).filter(Boolean));
    // 帧级降级（worker 的 _fit_frame 裁掉了接口行）也要在弹窗里说一声，不能静默少行（WHTEST-1858）。
    const frameCut = data.truncated === true && Number(data.returned) < Number(data.itemsTotal);
    if (frameCut) {
      const cut = [
        ...(Array.isArray(data.warnings) ? data.warnings : []).map((line) => strText(line)).filter(Boolean),
        t.previewTruncated(strText(data.returned), strText(data.itemsTotal)),
      ];
      setWarnings(cut);
    }
    // selected 只是建议，重复项默认不勾（契约 §9.7）
    setPicked(new Set(rows.map((item, idx) => (item.selected !== false ? idx : -1)).filter((idx) => idx >= 0)));
    setPickedModels(
      new Set(modelRows.map((item, idx) => (item.selected !== false ? idx : -1)).filter((idx) => idx >= 0)),
    );
    setLoading(false);
  };

  const pickFile = async (chosen: File | null | undefined) => {
    if (!chosen) return;
    if (chosen.size > MAX_IMPORT_BYTES) {
      message.error(t.errFileTooLarge);
      return;
    }
    const seq = ++seqRef.current;
    setFile({ name: chosen.name });
    setItems([]);
    setModels([]);
    setPicked(new Set());
    setPickedModels(new Set());
    setSourceName('');
    setSourceRef(undefined);
    setWarnings([]);
    setLoading(true);
    setError(null);
    try {
      const contentBase64 = await fileToBase64(chosen);
      // 「当前版本」范围里带上 projectVersionId：后端按它找出当前版本里已有「同方法 + 同路径」的接口，
      // 这些条目回 duplicate: true、默认不勾；「全部版本」视图下没有目标版本，不带。
      const res = await prepare('apis/import-preview', {
        name: chosen.name,
        contentBase64,
        ...currentVersionParams(),
      });
      if (seq !== seqRef.current) return;
      applyPreview(res, chosen.name);
    } catch (err) {
      if (seq !== seqRef.current) return;
      setLoading(false);
      setError(err);
    }
  };

  const fetchUrl = async (value: string) => {
    const target = String(value || '').trim();
    if (!/^https?:\/\//i.test(target)) {
      message.error(t.importUrlInvalid);
      urlRef.current?.focus();
      return;
    }
    const seq = ++seqRef.current;
    setFile({ name: target });
    setItems([]);
    setModels([]);
    setPicked(new Set());
    setPickedModels(new Set());
    setSourceName('');
    setSourceRef(undefined);
    setWarnings([]);
    setLoading(true);
    setError(null);
    try {
      // 只把地址交给 worker 下载：出网守卫按项目白名单决定放不放行，解析与文件导入同一套。
      // 跳过 TLS 证书校验跟随页头所选环境的配置（环境在项目配置里统一管理）。
      const res = await prepare('apis/import-preview-url', {
        url: target,
        ...currentVersionParams(),
        ...(envs.selectedEnv?.insecureSkipVerify ? { insecureSkipVerify: true } : {}),
      });
      if (seq !== seqRef.current) return;
      applyPreview(res, target);
    } catch (err) {
      if (seq !== seqRef.current) return;
      setLoading(false);
      setError(err);
      // 失败回到可编辑的地址行，地址留在输入框里，改一下就能重试。
      setFile(null);
    }
  };

  const togglePicked = (idx: number, on: boolean) => {
    setPicked((prev) => {
      const next = new Set(prev);
      if (on) next.add(idx);
      else next.delete(idx);
      return next;
    });
  };

  const togglePickedModel = (idx: number, on: boolean) => {
    setPickedModels((prev) => {
      const next = new Set(prev);
      if (on) next.add(idx);
      else next.delete(idx);
      return next;
    });
  };

  const setAllPicked = (on: boolean) => {
    setPicked(on ? new Set(items.map((_, idx) => idx)) : new Set());
  };

  const setAllModelsPicked = (on: boolean) => {
    setPickedModels(on ? new Set(models.map((_, idx) => idx)) : new Set());
  };

  const applyImport = async () => {
    if (applying || (!picked.size && !pickedModels.size)) return;
    if (!writable) {
      message.error(t.versionRequired);
      return;
    }
    setApplying(true);
    let modelsCreated = 0;
    let modelsUpdated = 0;
    let modelsSkipped = 0;
    let idByName: Record<string, string> = {};
    try {
      // 数据模型先落库（引用币种）：接口字段行的 ref（定义名）要按这一次落库的模型换成 id，
      // models/apply-import 的 idByName 覆盖 created / updated / 已存在的 skipped。
      const selectedModels = models.filter((_, idx) => pickedModels.has(idx)).map((item) => ({ ...item, selected: true }));
      if (selectedModels.length) {
        const modelsRes = (await write('models/apply-import', {
          sourceName,
          updateExisting,
          models: selectedModels,
        })) as { created?: unknown; updated?: unknown; skipped?: unknown; idByName?: unknown } | null;
        modelsCreated = Array.isArray(modelsRes?.created) ? modelsRes.created.length : Number(modelsRes?.created) || 0;
        modelsUpdated = Array.isArray(modelsRes?.updated) ? modelsRes.updated.length : Number(modelsRes?.updated) || 0;
        modelsSkipped = Array.isArray(modelsRes?.skipped) ? modelsRes.skipped.length : Number(modelsRes?.skipped) || 0;
        idByName =
          modelsRes?.idByName && typeof modelsRes.idByName === 'object'
            ? (modelsRes.idByName as Record<string, string>)
            : {};
      }
      // 接口与数据模型按各自所选分别落库：纯 schema 文档（没有接口只有模型）不发空接口请求
      // （后端对空 items 会拒绝，WHTEST-1837）；接口带上模型映射，引用在这一次导入里闭环。
      const selected = items.filter((_, idx) => picked.has(idx)).map((item) => ({ ...item, selected: true }));
      const res = selected.length
        ? ((await write('apis/apply-import', {
            sourceName,
            ...(sourceRef !== undefined ? { sourceRef } : {}),
            updateExisting,
            items: selected,
            ...(selectedModels.length ? { modelIdByName: idByName } : {}),
          })) as { created?: unknown; updated?: unknown; skipped?: unknown } | null)
        : null;
      const created = Array.isArray(res?.created) ? res.created.length : Number(res?.created) || 0;
      const updated = Array.isArray(res?.updated) ? res.updated.length : Number(res?.updated) || 0;
      const skipped = Array.isArray(res?.skipped) ? res.skipped.length : Number(res?.skipped) || 0;
      const parts = [
        created ? t.importedOk(created) : '',
        updated ? t.importUpdatedOk(updated) : '',
        modelsCreated ? t.importModelsOk(modelsCreated) : '',
        modelsUpdated ? t.importModelsUpdated(modelsUpdated) : '',
      ].filter(Boolean);
      if (!parts.length && !skipped && !modelsSkipped) parts.push(t.importedOk(0));
      if (skipped) parts.push(t.importDuplicateCount(skipped));
      if (modelsSkipped) parts.push(t.importModelsSkipped(modelsSkipped));
      message.success(parts.join('，'));
      onClose();
      onImported();
    } catch (err) {
      // 模型已落库而接口失败：披露已导入的模型数，弹窗留着可改选重试（重发按重复跳过幂等兜底）。
      const okModels = [
        modelsCreated ? t.importModelsOk(modelsCreated) : '',
        modelsUpdated ? t.importModelsUpdated(modelsUpdated) : '',
      ]
        .filter(Boolean)
        .join('，');
      const msg = resolveError(err) || t.errUnknown;
      message.error(
        okModels ? t.importModelsOkApisFailed(okModels, msg) : msg,
        TOAST_LONG_MS / 1000,
      );
    } finally {
      setApplying(false);
    }
  };

  const hasItems = items.length > 0;
  const hasModels = models.length > 0;
  const dupCount = items.filter((item) => item.duplicate).length;
  const modelsDupCount = models.filter((model) => model.duplicate).length;
  const allPicked = hasItems && picked.size === items.length;
  const somePicked = picked.size > 0 && picked.size < items.length;
  const allModelsPicked = hasModels && pickedModels.size === models.length;
  const someModelsPicked = pickedModels.size > 0 && pickedModels.size < models.length;
  const pickedTotal = picked.size + pickedModels.size;

  const banner = error ? (
    <Alert type="error" showIcon message={resolveError(error)} />
  ) : warnings.length ? (
    <Alert
      type="warning"
      showIcon
      message={
        <span>
          {warnings.map((line, idx) => (
            <React.Fragment key={idx}>
              {idx > 0 ? <br /> : null}
              {line}
            </React.Fragment>
          ))}
        </span>
      }
    />
  ) : null;

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={t.importApis}
      size="lg"
      busy={applying}
      footer={
        <div className="at-dlg-foot">
          {dupCount || modelsDupCount ? (
            <Checkbox
              className="at-import-update"
              checked={updateExisting}
              disabled={applying}
              title={t.importUpdateExistingHint}
              onChange={(e) => setUpdateExisting(e.target.checked)}
              aria-label={t.importUpdateExisting}
            >
              {t.importUpdateExisting}
            </Checkbox>
          ) : (
            <span className="at-muted at-ellipsis" />
          )}
          {dupCount ? <span className="at-muted at-ellipsis">{t.importDuplicateCount(dupCount)}</span> : null}
          {modelsDupCount ? (
            <span className="at-muted at-ellipsis">{t.importModelsSkipped(modelsDupCount)}</span>
          ) : null}
          <span className="at-spacer" />
          <Button onClick={onClose} disabled={applying}>
            {t.cancel}
          </Button>
          <Button
            type="primary"
            loading={applying}
            disabled={!writable || pickedTotal === 0}
            onClick={() => void applyImport()}
          >
            {t.importSelected(pickedTotal)}
          </Button>
        </div>
      }
    >
      <div className="at-stack">
        {!file ? (
          <>
            <AppUpload.Dragger
              accept=".json,.yaml,.yml,.txt"
              showUploadList={false}
              multiple={false}
              className="at-dropzone-upload"
              beforeUpload={(chosen) => {
                void pickFile(chosen as unknown as File);
                return false;
              }}
            >
              <div className="at-dropzone">
                <span className="at-dropzone-icon">
                  <AppIcon icon={Upload} size={16} />
                </span>
                <span className="at-dropzone-title">{t.dropTitle}</span>
                <span className="at-dropzone-hint">{t.dropHint}</span>
              </div>
            </AppUpload.Dragger>
            <div className="at-import-url">
              <Input
                ref={urlRef}
                type="url"
                inputMode="url"
                spellCheck={false}
                autoComplete="off"
                placeholder={t.importUrlPlaceholder}
                aria-label={t.importUrlPlaceholder}
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key !== 'Enter') return;
                  e.preventDefault();
                  void fetchUrl(url);
                }}
              />
              <Button onClick={() => void fetchUrl(url)}>{t.importUrlFetch}</Button>
            </div>
          </>
        ) : (
          <div className="at-file-row">
            <AppIcon icon={FileText} size={16} />
            <span className="at-ellipsis at-file-name" title={file.name}>
              {file.name}
            </span>
            {loading ? <Spin size="small" /> : null}
            <Button
              variant="text"
              color="default"
              icon={<AppIcon icon={X} size={14} />}
              title={t.actionRemove}
              aria-label={t.actionRemove}
              disabled={applying}
              onClick={clear}
            />
          </div>
        )}
        {hasItems ? (
          <div className="at-import">
            <div className="at-import-bar">
              <Checkbox
                indeterminate={somePicked}
                checked={allPicked}
                onChange={(e) => setAllPicked(e.target.checked)}
                aria-label={t.importDetected}
              >
                <span className="at-row">
                  <span>{t.importDetected}</span>
                  <span className="at-count">{num(items.length)}</span>
                </span>
              </Checkbox>
              <div className="at-row">
                <Button variant="text" color="default" onClick={() => setAllPicked(false)}>
                  {t.actionSelectNone}
                </Button>
                <Button variant="text" color="default" onClick={() => setAllPicked(true)}>
                  {t.actionSelectAll}
                </Button>
              </div>
            </div>
            <div className="at-import-list" role="group" aria-label={t.importDetected}>
              {items.map((item, idx) => {
                const on = picked.has(idx);
                const name = strText(item.summary || item.name);
                const willUpdate = Boolean(item.duplicate) && updateExisting && on;
                return (
                  <div
                    className={`at-import-row${on ? ' is-picked' : ''}`}
                    key={idx}
                    onClick={() => togglePicked(idx, !on)}
                  >
                    <Checkbox
                      checked={on}
                      onChange={(e) => {
                        e.stopPropagation();
                        togglePicked(idx, e.target.checked);
                      }}
                      onClick={(e) => e.stopPropagation()}
                      aria-label={name || strText(item.path)}
                    />
                    <MethodBadge method={strText(item.method)} />
                    <span className="at-mono at-import-path at-ellipsis" title={strText(item.path)}>
                      {strText(item.path)}
                    </span>
                    <span className="at-import-name at-ellipsis" title={name}>
                      {name}
                    </span>
                    {item.duplicate ? (
                      <span
                        className={`at-tag${willUpdate ? ' at-tag--accent' : ''}`}
                        title={willUpdate ? t.importUpdateExistingHint : t.importSkipped}
                      >
                        {willUpdate ? t.importDuplicateUpdate : t.importDuplicate}
                      </span>
                    ) : null}
                  </div>
                );
              })}
            </div>
          </div>
        ) : null}
        {hasModels ? (
          <div className="at-import">
            <div className="at-import-bar">
              <Checkbox
                indeterminate={someModelsPicked}
                checked={allModelsPicked}
                onChange={(e) => setAllModelsPicked(e.target.checked)}
                aria-label={t.tabModels}
              >
                <span className="at-row">
                  <span>{t.tabModels}</span>
                  <span className="at-count">{num(models.length)}</span>
                </span>
              </Checkbox>
              {modelsDupCount ? <span className="at-muted at-ellipsis">{t.importDuplicateCount(modelsDupCount)}</span> : null}
            </div>
            <div className="at-import-list" role="group" aria-label={t.tabModels}>
              {models.map((model, idx) => {
                const on = pickedModels.has(idx);
                const name = strText(model.name);
                const fieldCount = Array.isArray(model.fields) ? model.fields.length : 0;
                return (
                  <div
                    className={`at-import-row${on ? ' is-picked' : ''}`}
                    key={idx}
                    onClick={() => togglePickedModel(idx, !on)}
                  >
                    <Checkbox
                      checked={on}
                      onChange={(e) => {
                        e.stopPropagation();
                        togglePickedModel(idx, e.target.checked);
                      }}
                      onClick={(e) => e.stopPropagation()}
                      aria-label={name}
                    />
                    <span className="at-import-name at-ellipsis" title={name}>
                      {name}
                    </span>
                    <span className="at-muted at-import-fieldcount at-num">{num(fieldCount)}</span>
                    <span className="at-import-desc at-ellipsis at-muted" title={strText(model.description)}>
                      {strText(model.description)}
                    </span>
                    {model.duplicate ? <span className="at-tag">{t.importDuplicate}</span> : null}
                  </div>
                );
              })}
            </div>
          </div>
        ) : null}
        {loading && !hasItems ? (
          <div className="at-inline-loading" role="status">
            <Spin />
            <span>{t.loading}</span>
          </div>
        ) : null}
        {banner}
      </div>
    </AppDialog>
  );
}
