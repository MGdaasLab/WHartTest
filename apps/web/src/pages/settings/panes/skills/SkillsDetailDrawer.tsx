import { useEffect, useId, useState } from 'react';
import { DrawerResizer, useDrawerResize } from '../../../../host';
import { useTheme } from '../../../../host/ThemeProvider';
import { SKILLS_COPY } from './Skills.copy';
import {
  describeSkillError,
  fetchSkillDetail,
  fetchSkillFileContent,
  localizedSkillCategoryLabel,
  type SkillDetailRecord,
  type SkillFileContent,
  type SkillRecord,
} from './SkillsApi';
import { formatFileSize } from './SkillsImportHelpers';
import { Button, Drawer, Switch, Tabs, Tag, Tree, type TreeDataNode } from 'antd';
import { X } from 'lucide-react';

export interface SkillsDetailDrawerProps {
  skill: SkillRecord | null;
  refreshVersion: number;
  /** 可改 / 开关 / 更新包（ai.skill.edit）：公共项按能力位，本人的私有技能自助（严格私有，列表里看得到的私有项必然是本人的）。 */
  canEdit: boolean;
  /** 可卸载（ai.skill.delete）：口径同 canEdit。 */
  canDelete: boolean;
  onClose: () => void;
  onToggle: (skill: SkillRecord, nextEnabled: boolean) => void;
  onUpdatePackage: (skill: SkillRecord) => void;
  onDelete: (skill: SkillRecord) => void;
}

type DrawerTab = 'markdown' | 'files';
export function SkillsDetailDrawer({
  skill,
  refreshVersion,
  canEdit,
  canDelete,
  onClose,
  onToggle,
  onUpdatePackage,
  onDelete,
}: SkillsDetailDrawerProps) {
  const { language } = useTheme();
  const copy = SKILLS_COPY[language];
  const titleId = useId();
  const [tab, setTab] = useState<DrawerTab>('markdown');
  const [detail, setDetail] = useState<SkillDetailRecord | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [selectedPath, setSelectedPath] = useState<string>('');
  const [fileContent, setFileContent] = useState<SkillFileContent | null>(null);
  const [fileLoading, setFileLoading] = useState(false);
  const [fileError, setFileError] = useState<string | null>(null);

  const open = skill !== null;
  const skillId = skill?.id ?? '';
  const drawerResize = useDrawerResize({
    defaultWidth: 760,
    minWidth: 440,
    storageKey: 'wharttest.drawerWidth.skills.v1',
    active: open,
  });

  const requestClose = () => {
    if (drawerResize.shouldIgnoreBackdropClick()) return;
    onClose();
  };

  useEffect(() => {
    if (!skillId) {
      setDetail(null);
      setSelectedPath('');
      setFileContent(null);
      return undefined;
    }
    let alive = true;
    setLoading(true);
    setError(null);
    void fetchSkillDetail(skillId)
      .then((next) => {
        if (!alive) return;
        setDetail(next);
        const firstCompanion = next.files.find((f) => f.kind !== 'skill_md') ?? next.files[0];
        setSelectedPath((prev) =>
          prev && next.files.some((f) => f.path === prev) ? prev : (firstCompanion?.path ?? ''),
        );
      })
      .catch((err) => {
        if (alive) setError(describeSkillError(err, language).message);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [skillId, refreshVersion, language]);

  useEffect(() => {
    if (!skillId || !selectedPath || tab !== 'files') return undefined;
    let alive = true;
    setFileLoading(true);
    setFileError(null);
    void fetchSkillFileContent(skillId, selectedPath)
      .then((res) => {
        if (alive) setFileContent(res);
      })
      .catch((err) => {
        if (alive) setFileError(describeSkillError(err, language).message);
      })
      .finally(() => {
        if (alive) setFileLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [skillId, selectedPath, tab, refreshVersion, language]);

  useEffect(() => {
    setTab('markdown');
    setSelectedPath('');
    setFileContent(null);
    setFileError(null);
  }, [skillId]);

  if (!skill) return null;

  const current = detail ?? {
    ...skill,
    markdown: '',
    files: [],
    fileCount: skill.fileCount ?? 0,
    scriptCount: skill.scriptCount ?? 0,
    referenceCount: 0,
    totalBytes: 0,
  };

  const sourceLabel =
    current.source === 'skillhub' ? copy.drawer.sourceHub : copy.drawer.sourceLocal;
  const fileTreeData: TreeDataNode[] = current.files.map((entry) => ({
    key: entry.path,
    title: (
      <span className="skl-file-row">
        <Tag color={entry.kind === 'script' ? 'processing' : 'default'} className={`tag tag--outline skl-kind-tag skl-kind-tag--${entry.kind}`}>
          {copy.drawer.fileKinds[entry.kind]}
        </Tag>
        <span className="skl-file-row-path" title={entry.path}>
          {entry.path}
        </span>
        <span className="skl-mono">{formatFileSize(entry.sizeBytes)}</span>
      </span>
    ),
  }));

  return (
    <Drawer
      open={open}
      placement="right"
      size={drawerResize.width}
      style={drawerResize.drawerStyle}
      className={drawerResize.resizing ? 'skl-drawer is-resizing' : 'skl-drawer'}
      rootClassName="skl-drawer-root"
      aria-labelledby={titleId}
      title={
        <header className="skl-drawer-head">
          <div className="toolbar-group">
            <h2 id={titleId} className="skl-drawer-title">
              {current.name}
            </h2>
            <span className="skl-mono">v{current.version}</span>
            <Tag color="default" className="tag tag--outline">{sourceLabel}</Tag>
            {current.scope === 'private' ? (
              <Tag color="default" className="tag tag--outline skl-scope-badge">{copy.scope.privateBadge}</Tag>
            ) : null}
            <Tag color="processing" className="tag tag--accent">{localizedSkillCategoryLabel(current.category, current.categoryLabel, language)}</Tag>
          </div>
          <Button
            htmlType="button"
            aria-label={copy.drawer.close}
            onClick={requestClose}
            variant="text"
          >
            <X size={15} color="var(--text-4)" />
          </Button>
        </header>
      }
      classNames={{
        header: 'skl-drawer-header',
        footer: 'skl-drawer-footer',
      }}
      closable={false}
      keyboard
      mask={{ closable: true }}
      onClose={requestClose}
      destroyOnHidden
      footer={
        <footer className="skl-drawer-foot">
          <div className="skl-drawer-foot-left">
            <Switch
              checked={skill.enabled}
              disabled={!canEdit}
              aria-label={
                skill.enabled
                  ? copy.table.disableAction(skill.name)
                  : copy.table.enableAction(skill.name)
              }
              onChange={(checked) => onToggle(skill, checked)}
            />
          </div>
          {canDelete || canEdit ? (
            <div className="skl-drawer-foot-actions">
              {canDelete ? (
                <Button
                  htmlType="button"
                  className="btn btn-sm skl-uninstall-btn"
                  onClick={() => onDelete(skill)}
                  size="small"
                >
                  {copy.drawer.uninstallBtn}
                </Button>
              ) : null}
              {canEdit ? (
                <Button
                  htmlType="button"
                  className="btn btn-sm btn-primary"
                  onClick={() => onUpdatePackage(skill)}
                  type="primary"
                  size="small"
                >
                  {copy.drawer.updateBtn}
                </Button>
              ) : null}
            </div>
          ) : null}
        </footer>
      }
    >

      <div className="skl-drawer-meta-bar">
        <div className="skl-drawer-meta-item">
          <span className="skl-drawer-meta-label">{copy.drawer.metaId}</span>
          <code className="skl-drawer-meta-code">{current.id}</code>
        </div>
        <div className="skl-drawer-meta-item">
          <span className="skl-drawer-meta-label">{copy.drawer.metaFiles}</span>
          <strong className="skl-mono">{current.fileCount}</strong>
        </div>
        <div className="skl-drawer-meta-item">
          <span className="skl-drawer-meta-label">{copy.drawer.metaScripts}</span>
          <strong className="skl-mono">{current.scriptCount}</strong>
        </div>
        <div className="skl-drawer-meta-item">
          <span className="skl-drawer-meta-label">{copy.drawer.metaCalls}</span>
          <strong className="skl-mono">{current.calls}</strong>
        </div>
      </div>

      <div className="skl-drawer-tabs-wrap">
        <Tabs
          className="skl-drawer-tabs"
          activeKey={tab}
          onChange={(key) => setTab(key as DrawerTab)}
          items={[
            {
              key: 'markdown',
              label: copy.drawer.tabMarkdown,
              children: loading ? (
                <div className="skl-drawer-state">{copy.drawer.loading}</div>
              ) : error ? (
                <div className="callout callout--danger" role="alert">
                  <span>{error}</span>
                </div>
              ) : (
                <div className="skl-drawer-panel">
                  {current.description ? (
                    <p className="dialog-text">{current.description}</p>
                  ) : null}
                  {current.markdown ? (
                    <pre className="skl-code-viewer">{current.markdown}</pre>
                  ) : (
                    <div className="skl-drawer-state">{copy.drawer.emptyMarkdown}</div>
                  )}
                </div>
              ),
            },
            {
              key: 'files',
              label: copy.drawer.tabFiles(current.fileCount),
              children: loading ? (
                <div className="skl-drawer-state">{copy.drawer.loading}</div>
              ) : error ? (
                <div className="callout callout--danger" role="alert">
                  <span>{error}</span>
                </div>
              ) : current.files.length === 0 ? (
                <div className="skl-drawer-panel">
                  <div className="skl-drawer-state">{copy.drawer.emptyFiles}</div>
                </div>
              ) : (
                <div className="skl-drawer-panel skl-drawer-panel--split">
                  <div className="skl-files-split">
                    <Tree
                      aria-label={copy.drawer.tabFiles(current.files.length)}
                      blockNode
                      className="app-tree skl-files-tree"
                      selectedKeys={selectedPath ? [selectedPath] : []}
                      onSelect={(keys) => {
                        const next = keys[0];
                        if (typeof next === 'string') setSelectedPath(next);
                      }}
                      showLine={{ showLeafIcon: false }}
                      treeData={fileTreeData}
                    />

                    <div className="skl-file-preview">
                      <div className="skl-file-preview-head">
                        <code>{selectedPath}</code>
                        {fileContent ? (
                          <span className="skl-mono">{formatFileSize(fileContent.sizeBytes)}</span>
                        ) : null}
                      </div>
                      {fileLoading ? (
                        <div className="skl-drawer-state">{copy.drawer.fileLoading}</div>
                      ) : fileError ? (
                        <div className="callout callout--danger" role="alert">
                          <span>{fileError}</span>
                        </div>
                      ) : fileContent?.isBinary ? (
                        <div className="skl-drawer-state">
                          {copy.drawer.binaryFileNotice(formatFileSize(fileContent.sizeBytes))}
                        </div>
                      ) : (
                        <>
                          {fileContent?.truncated ? (
                            <div className="skl-truncated-bar">{copy.drawer.truncatedNotice}</div>
                          ) : null}
                          <pre className="skl-code-viewer skl-code-viewer--flush">
                            {fileContent?.content ?? ''}
                          </pre>
                        </>
                      )}
                    </div>
                  </div>
                </div>
              ),
            },
          ]}
        />
      </div>

      <DrawerResizer resize={drawerResize} />
    </Drawer>
  );
}
