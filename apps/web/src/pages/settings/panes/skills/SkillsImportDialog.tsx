import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { AppDialog } from '../../../../host/AppDialog';
import { useTheme } from '../../../../host/ThemeProvider';
import { SKILLS_COPY } from './Skills.copy';
import { skillScopeOptions } from './Skills.caps';
import {
  deriveClientSkillSlug,
  dirDiffersFromSkillId,
  filterFolderFiles,
  formatFileSize,
  type ClientFolderEntry,
} from './SkillsImportHelpers';
import { describeSkillImportError, isSkillIdConflict } from './SkillsImportErrors';
import {
  createSkill,
  importSkillArchive,
  importSkillFolder,
  type ItemScope,
  type SkillImportResult,
  type SkillRecord,
} from './SkillsApi';
import { parseSkillMarkdown } from './SkillsMarkdown';
import { Button, Checkbox, Input, Radio, Tabs, Tag, Upload, type InputRef } from 'antd';


export interface SkillsImportDialogProps {
  open: boolean;
  installedIds: ReadonlySet<string>;
  targetSkill?: SkillRecord | null;
  /** ai.skill.create（composition.uiCapabilities）：可新建公共项，决定默认可见范围与能否选「公共」；私有项自助。 */
  canCreate: boolean;
  onClose: () => void;
  onImported: (skill: SkillImportResult, updated: boolean) => void;
}

type ImportMode = 'archive' | 'folder' | 'markdown';

/** 新建默认：可新建公共项 → 公共，否则私有；更新时沿用该项当前范围。 */
function initialScope(canCreate: boolean, targetSkill?: SkillRecord | null): ItemScope {
  if (targetSkill) return targetSkill.scope === 'private' ? 'private' : 'public';
  return canCreate ? 'public' : 'private';
}

const ARCHIVE_SUFFIXES = ['.zip', '.tar.gz', '.tgz'] as const;
const MAX_UPLOAD_BYTES = 50 * 1024 * 1024;

const SAMPLE_MD = `---
name: api-case-generator
description: Generate positive and boundary API test cases from OpenAPI specs.
version: 1.0.0
tags: [api, testcase]
---
1. Read the OpenAPI specification and identify authentication & schema constraints.
2. Generate positive, negative, and boundary test cases.`;

export function SkillsImportDialog({
  open,
  installedIds,
  targetSkill = null,
  canCreate,
  onClose,
  onImported,
}: SkillsImportDialogProps) {
  const { language } = useTheme();
  const copy = SKILLS_COPY[language];
  const baseId = useId();

  const [mode, setMode] = useState<ImportMode>('archive');
  const [archiveFile, setArchiveFile] = useState<File | null>(null);

  const [folderEntries, setFolderEntries] = useState<ClientFolderEntry[]>([]);
  const [folderName, setFolderName] = useState('');
  const [folderSkillMd, setFolderSkillMd] = useState('');
  const [folderError, setFolderError] = useState<string | null>(null);

  const [mdText, setMdText] = useState('');
  const [mdFileName, setMdFileName] = useState('');

  const [skillId, setSkillId] = useState('');
  const [overwrite, setOverwrite] = useState(false);
  const [scope, setScope] = useState<ItemScope>('private');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const folderFilesRef = useRef<File[]>([]);
  const folderPickTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const skillIdInputRef = useRef<InputRef | null>(null);

  const isLockedUpdate = Boolean(targetSkill);

  useEffect(() => {
    if (!open) return;
    setMode('archive');
    setArchiveFile(null);
    setFolderEntries([]);
    setFolderName('');
    setFolderSkillMd('');
    setFolderError(null);
    setMdText('');
    setMdFileName('');
    setSkillId(targetSkill?.id ?? '');
    setOverwrite(Boolean(targetSkill));
    setScope(initialScope(canCreate, targetSkill));
    setSubmitting(false);
    setError(null);
  }, [open, targetSkill, canCreate]);

  /** 不能新建公共项时只能建 / 保持私有：不渲染「公共」选项，提交时也只会带 private。 */
  const scopeOptions: ReadonlyArray<ItemScope> = skillScopeOptions(canCreate, targetSkill?.scope ?? null);

  const parsedMd = useMemo(() => parseSkillMarkdown(mdText, language), [mdText, language]);
  const parsedFolderMd = useMemo(
    () => (folderSkillMd ? parseSkillMarkdown(folderSkillMd, language) : null),
    [folderSkillMd, language],
  );

  const derivedSlug = useMemo(() => {
    if (targetSkill) return targetSkill.id;
    if (mode === 'archive' && archiveFile) {
      return deriveClientSkillSlug(archiveFile.name, '');
    }
    if (mode === 'folder') {
      return deriveClientSkillSlug(folderName, parsedFolderMd?.value?.name ?? '');
    }
    if (mode === 'markdown') {
      return deriveClientSkillSlug(mdFileName, parsedMd.value?.name ?? '');
    }
    return '';
  }, [targetSkill, mode, archiveFile, folderName, parsedFolderMd, mdFileName, parsedMd]);

  const effectiveId = (skillId.trim() || derivedSlug).trim();
  const idAlreadyInstalled = Boolean(effectiveId && installedIds.has(effectiveId));
  const blockedByCollision = idAlreadyInstalled && !overwrite;
  /** 文件夹模式：前端已经知道包内目录名，目录与将落下的 ID 不一致时导入前先说明（压缩包解压前看不到）。 */
  const folderDirMismatch =
    mode === 'folder' &&
    !folderError &&
    Boolean(parsedFolderMd?.ok) &&
    dirDiffersFromSkillId(folderName, effectiveId);

  const archiveNameLower = archiveFile?.name.toLowerCase() ?? '';
  const archiveSupported = archiveFile
    ? ARCHIVE_SUFFIXES.some((suffix) => archiveNameLower.endsWith(suffix))
    : false;
  const archiveTooLarge = archiveFile ? archiveFile.size > MAX_UPLOAD_BYTES : false;

  const folderScriptCount = useMemo(
    () => folderEntries.filter((entry) => entry.kind === 'script').length,
    [folderEntries],
  );

  const canSubmit = useMemo(() => {
    if (submitting || blockedByCollision) return false;
    if (mode === 'archive') {
      return Boolean(archiveFile && archiveSupported && !archiveTooLarge);
    }
    if (mode === 'folder') {
      return Boolean(folderEntries.length > 0 && !folderError && parsedFolderMd?.ok);
    }
    return Boolean(mdText.trim().length > 0 && parsedMd.ok);
  }, [
    submitting,
    blockedByCollision,
    mode,
    archiveFile,
    archiveSupported,
    archiveTooLarge,
    folderEntries.length,
    folderError,
    parsedFolderMd,
    mdText,
    parsedMd.ok,
  ]);

  /** AntD Upload 会为目录里的每个文件各触发一次 beforeUpload；合并到微任务后按完整清单解析一次。 */
  const scheduleFolderPick = (files: File[]) => {
    folderFilesRef.current = files;
    if (folderPickTimerRef.current) clearTimeout(folderPickTimerRef.current);
    folderPickTimerRef.current = setTimeout(() => {
      folderPickTimerRef.current = null;
      void handleFolderPick(folderFilesRef.current);
    }, 0);
  };

  const handleFolderPick = async (files: File[]) => {
    if (files.length === 0) return;
    setError(null);
    const { entries, topFolder, totalBytes } = filterFolderFiles(files);
    if (entries.length === 0) {
      setFolderEntries([]);
      setFolderName('');
      setFolderSkillMd('');
      setFolderError(copy.importDialog.folderEmptyError);
      return;
    }
    if (totalBytes > MAX_UPLOAD_BYTES) {
      setFolderEntries([]);
      setFolderName(topFolder);
      setFolderSkillMd('');
      setFolderError(copy.importDialog.archiveTooLarge);
      return;
    }
    const skillMdCandidates = entries
      .filter((entry) => entry.relativePath.split('/').pop()?.toLowerCase() === 'skill.md')
      .sort((a, b) => a.relativePath.split('/').length - b.relativePath.split('/').length);
    const mainMd = skillMdCandidates[0];
    if (!mainMd) {
      setFolderEntries(entries);
      setFolderName(topFolder);
      setFolderSkillMd('');
      setFolderError(copy.importDialog.folderMissingSkillMd);
      return;
    }
    try {
      const content = await mainMd.file.text();
      setFolderEntries(entries);
      setFolderName(topFolder || mainMd.file.name);
      setFolderSkillMd(content);
      setFolderError(null);
    } catch {
      setFolderError(copy.importDialog.mdReadError);
    }
  };

  const handleMdFile = async (file: File | undefined) => {
    if (!file) return;
    try {
      const content = await file.text();
      setMdText(content);
      setMdFileName(file.name);
      setError(null);
    } catch {
      setError(copy.importDialog.mdReadError);
    }
  };

  const submit = async () => {
    if (!canSubmit) return;
    setSubmitting(true);
    setError(null);
    const explicitSkillId = skillId.trim() || undefined;
    const willUpdate = Boolean(targetSkill || (effectiveId && installedIds.has(effectiveId) && overwrite));
    try {
      let saved: SkillImportResult;
      if (mode === 'archive' && archiveFile) {
        saved = await importSkillArchive({
          file: archiveFile,
          skillId: explicitSkillId,
          overwrite,
          scope,
        });
      } else if (mode === 'folder') {
        saved = await importSkillFolder({
          files: folderEntries.map((item) => ({ file: item.file, relativePath: item.relativePath })),
          folderName,
          skillId: explicitSkillId,
          overwrite,
          scope,
        });
      } else {
        if (!parsedMd.ok || !parsedMd.value) {
          setSubmitting(false);
          return;
        }
        saved = await createSkill({
          id: explicitSkillId || (derivedSlug || undefined),
          name: parsedMd.value.name,
          version: parsedMd.value.version,
          category: parsedMd.value.category,
          description: parsedMd.value.description,
          tags: parsedMd.value.tags,
          markdown: mdText,
          overwrite,
          scope,
        });
      }
      onImported(saved, willUpdate);
    } catch (err) {
      const readable = describeSkillImportError(err, language, {
        skillId: effectiveId,
        collidesInstalled: isLockedUpdate || idAlreadyInstalled,
        idEditable: !isLockedUpdate,
      });
      setError(readable.message);
      setSubmitting(false);
      if (isSkillIdConflict(readable) && !isLockedUpdate) {
        // ID 被占用：把焦点交回 Skill ID 输入框并全选，换一个 ID 即可直接重试。
        window.requestAnimationFrame(() => {
          const input = skillIdInputRef.current;
          if (!input) return;
          input.focus();
          input.select();
        });
      }
    }
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      busy={submitting}
      size="lg"
      title={targetSkill ? copy.importDialog.updateTitle(targetSkill.name) : copy.importDialog.title}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={submitting}>
            {copy.importDialog.cancel}
          </Button>
          <Button
            className="btn btn-primary"
            htmlType="button"
            data-onboarding="skills-import-submit"
            onClick={() => void submit()}
            disabled={!canSubmit}
           type="primary">
            {submitting
              ? copy.importDialog.submitting
              : overwrite && (isLockedUpdate || idAlreadyInstalled)
                ? copy.importDialog.submitUpdate
                : copy.importDialog.submitImport}
          </Button>
        </>
      }
    >
      <Tabs
        className="skl-import-tabs"
        activeKey={mode}
        onChange={(key) => {
          if (submitting) return;
          setMode(key as ImportMode);
          setError(null);
        }}
        items={[
          {
            key: 'archive',
            label: copy.importDialog.modeArchive,
            disabled: submitting,
            children: (
              <div className="skl-tabpanel-body">
                <Upload.Dragger
                  classNames={{ trigger: 'skl-dropzone' }}
                  accept=".zip,.tar.gz,.tgz"
                  disabled={submitting}
                  showUploadList={false}
                  fileList={[]}
                  beforeUpload={(file) => {
                    setArchiveFile(file);
                    setError(null);
                    return false;
                  }}
                >
                  <div className="skl-drop-title">{copy.importDialog.archiveDropHint}</div>
                  <div className="skl-drop-sub">{copy.importDialog.archiveFormatsHint}</div>
                  <Button className="btn btn-sm" htmlType="button" disabled={submitting} size="small">
                    {copy.importDialog.archiveChooseBtn}
                  </Button>
                </Upload.Dragger>

                {archiveFile ? (
                  <div className="skl-picked-summary">
                    <span className="skl-picked-name">{archiveFile.name}</span>
                    <span className="skl-mono">{formatFileSize(archiveFile.size)}</span>
                  </div>
                ) : null}

                {archiveFile && !archiveSupported ? (
                  <div className="callout callout--danger skl-import-check" role="alert">
                    <span>{copy.importDialog.archiveInvalidFormat}</span>
                  </div>
                ) : null}

                {archiveFile && archiveTooLarge ? (
                  <div className="callout callout--danger skl-import-check" role="alert">
                    <span>{copy.importDialog.archiveTooLarge}</span>
                  </div>
                ) : null}
              </div>
            ),
          },
          {
            key: 'folder',
            label: copy.importDialog.modeFolder,
            disabled: submitting,
            children: (
              <div className="skl-tabpanel-body">
                <div className="skl-dropzone">
                  <div className="skl-drop-title">{copy.importDialog.folderDropHint}</div>
                  <Upload
                    directory
                    multiple
                    disabled={submitting}
                    showUploadList={false}
                    fileList={[]}
                    beforeUpload={(_file, files) => {
                      scheduleFolderPick(files);
                      return false;
                    }}
                  >
                    <Button className="btn btn-sm" htmlType="button" disabled={submitting} size="small">
                      {copy.importDialog.folderChooseBtn}
                    </Button>
                  </Upload>
                </div>

                {folderEntries.length > 0 ? (
                  <div className="skl-folder-preview">
                    <div className="skl-picked-summary">
                      <span className="skl-picked-name">
                        {copy.importDialog.folderSummary(
                          folderName || 'skill',
                          folderEntries.length,
                          folderScriptCount,
                        )}
                      </span>
                      {parsedFolderMd?.ok && parsedFolderMd.value ? (
                        <span className="skl-mono">
                          {parsedFolderMd.value.name} · v{parsedFolderMd.value.version}
                        </span>
                      ) : null}
                    </div>
                    <ul className="skl-folder-list">
                      {folderEntries.slice(0, 40).map((entry) => (
                        <li key={entry.relativePath} className="skl-folder-item">
                          <Tag color={entry.kind === 'script' ? 'processing' : 'default'} className={`tag tag--outline skl-kind-tag skl-kind-tag--${entry.kind}`}>
                            {copy.drawer.fileKinds[entry.kind]}
                          </Tag>
                          <code className="skl-folder-path">{entry.relativePath}</code>
                          <span className="skl-mono">{formatFileSize(entry.file.size)}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null}

                {folderError ? (
                  <div className="callout callout--danger skl-import-check" role="alert">
                    <span>{folderError}</span>
                  </div>
                ) : null}

                {!folderError && parsedFolderMd && !parsedFolderMd.ok ? (
                  <div className="callout callout--danger skl-import-check" role="alert">
                    <span>{parsedFolderMd.error}</span>
                  </div>
                ) : null}
              </div>
            ),
          },
          {
            key: 'markdown',
            label: copy.importDialog.modeMarkdown,
            disabled: submitting,
            children: (
              <div className="skl-tabpanel-body">
                <div className="skl-import-head">
                  <label className="field-label" htmlFor={`${baseId}-md-input`}>
                    {copy.importDialog.mdContentLabel(mdFileName || undefined)}
                  </label>
                  <Upload
                    accept=".md,.markdown,text/markdown,text/plain"
                    disabled={submitting}
                    showUploadList={false}
                    fileList={[]}
                    beforeUpload={(file) => {
                      void handleMdFile(file);
                      return false;
                    }}
                  >
                    <Button className="btn btn-sm" htmlType="button" disabled={submitting} size="small">
                      {copy.importDialog.mdChooseBtn}
                    </Button>
                  </Upload>
                </div>

                <div className="field skl-import-field">
                  <Input.TextArea
                    className="input skl-import-textarea"
                    id={`${baseId}-md-input`}
                    spellCheck={false}
                    placeholder={SAMPLE_MD}
                    value={mdText}
                    onChange={(event) => setMdText(event.target.value)}
                    disabled={submitting}
                  />
                </div>

                {mdText.trim().length > 0 && parsedMd.ok && parsedMd.value ? (
                  <div className="callout skl-import-check" role="status">
                    <span>
                      {copy.importDialog.parsedStatus(
                        parsedMd.value.name,
                        parsedMd.value.version,
                        parsedMd.value.instructionLines,
                      )}
                    </span>
                  </div>
                ) : null}

                {mdText.trim().length > 0 && !parsedMd.ok ? (
                  <div className="callout callout--danger skl-import-check" role="alert">
                    <span>{parsedMd.error}</span>
                  </div>
                ) : null}
              </div>
            ),
          },
        ]}
      />
      <div className="skl-import-options" data-onboarding="skills-import-options">
        <fieldset className="skl-scope-field">
          <legend className="field-label">{copy.importDialog.scopeLabel}</legend>
          <Radio.Group
            className="radio-option-list skl-scope-options"
            value={scope}
            disabled={submitting}
            onChange={(event) => setScope(event.target.value as ItemScope)}
          >
            {scopeOptions.map((option) => (
              <Radio key={option} value={option}>
                {option === 'public' ? copy.importDialog.scopePublic : copy.importDialog.scopePrivate}
              </Radio>
            ))}
          </Radio.Group>
          {!canCreate ? <span className="field-hint">{copy.importDialog.scopePublicOnlyAdmins}</span> : null}
        </fieldset>
        <div className="field skl-import-id-field">
          <label className="field-label" htmlFor={`${baseId}-skill-id`}>
            {copy.importDialog.skillIdLabel}
          </label>
                    <Input
                      ref={skillIdInputRef}
            id={`${baseId}-skill-id`}
            className="input skl-hub-mono"
            type="text"
            value={skillId}
            readOnly={isLockedUpdate}
            disabled={submitting || isLockedUpdate}
            placeholder={copy.importDialog.skillIdPlaceholder(derivedSlug)}
            onChange={(event) => {
              setSkillId(event.target.value);
              setError(null);
            }}
          />
        </div>
        <label className="skl-overwrite-check">
          <Checkbox

            checked={overwrite}
            disabled={submitting || isLockedUpdate}
            onChange={(event) => {
              setOverwrite(event.target.checked);
              setError(null);
            }}
          />
          <span>{copy.importDialog.overwriteLabel}</span>
        </label>
      </div>

      {blockedByCollision ? (
        <div className="callout skl-import-check" role="status">
          <span>{copy.importDialog.existsConflictHint}</span>
        </div>
      ) : null}

      {folderDirMismatch ? (
        <div className="callout skl-import-check" role="status">
          <span>{copy.importDialog.dirMismatchHint(folderName, effectiveId)}</span>
        </div>
      ) : null}

      {error ? (
        <div className="callout callout--danger skl-import-check" role="alert">
          <span>{error}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
