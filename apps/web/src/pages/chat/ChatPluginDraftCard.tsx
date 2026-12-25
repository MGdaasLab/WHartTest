/**
 * 聊天消息内联插件草稿预览卡：
 * 当插件开发模式的校验/冒烟测试工具返回 `draftPreview` 载荷时，在消息气泡下方直接渲染
 * 实时 T2 沙箱 iframe 预览、源码文件浏览器、声明能力清单与一键安装/更新按钮。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useComposition, useTheme, type Language } from '../../host';
import { PluginIframe, type PluginIframeSessionTokens } from '../../host/PluginIframe';
import { mergeDraftLiveTokens } from '../../host/pluginIframeState';
import { ApiError, apiRequest } from '../../lib/api';
import { APP_BASE, navigate } from '../../router';
import type { ChatToolCall } from './ChatPage.types';
import './ChatPluginDraftCard.css';

export interface PluginDraftMount {
  slot?: string;
  id?: string;
  label?: string;
  path?: string;
  contract?: string;
}

export interface PluginDraftAiTool {
  name: string;
  action: string;
  mode: string;
  description?: string;
}

export interface PluginDraftPreview {
  draftId: string;
  pluginId: string;
  name: string;
  version: string;
  tier: string;
  valid: boolean;
  errors: string[];
  warnings: string[];
  t1Smoke?: {
    ok?: boolean;
    error?: string;
    health?: Record<string, unknown>;
    invoke?: unknown;
  } | null;
  mounts: {
    pages: PluginDraftMount[];
    slots: PluginDraftMount[];
    aiTools: PluginDraftAiTool[];
  };
  apiAllowlist: string[];
  previewUrl: string;
  bridgeToken: string;
  bridgeBasePath: string;
  files: Array<{ path: string; bytes: number }>;
  alreadyInstalled: boolean;
  installedEnabled?: boolean;
  installedVersion: string;
  status?: string;
  draftInstalled?: boolean;
  pluginScope?: 'platform' | 'project';
}

const CARD_COPY: Record<
  Language,
  {
    valid: string;
    invalid: string;
    smokeOk: string;
    installedTag: string;
    disabledTag: string;
    tabPreview: string;
    tabFiles: string;
    tabManifest: string;
    mountPage: string;
    mountSlot: string;
    mountAiTool: string;
    noPreview: string;
    loadingFiles: string;
    filesFailed: string;
    pagesLabel: string;
    slotsLabel: string;
    aiToolsLabel: string;
    allowlistLabel: string;
    none: string;
    installBtn: string;
    upgradeBtn: string;
    reenableBtn: string;
    installedBtn: string;
    installing: string;
    openPage: string;
    openProjects: string;
    openMarket: string;
  }
> = {
  zh: {
    valid: '校验通过',
    invalid: '校验未通过',
    smokeOk: 'T1 握手通过',
    installedTag: '已安装',
    disabledTag: '已停用',
    tabPreview: '实时预览',
    tabFiles: '代码文件',
    tabManifest: '声明能力',
    mountPage: '独立页面',
    mountSlot: '宿主扩展位',
    mountAiTool: 'AI 工具',
    noPreview: '该插件未声明 T2 界面入口或尚未通过校验，可切换到「代码文件」查看源码。',
    loadingFiles: '正在加载草稿文件…',
    filesFailed: '读取草稿文件失败。',
    pagesLabel: '独立页面路由',
    slotsLabel: '宿主 Slot 扩展',
    aiToolsLabel: 'AI 可调用工具 (aiTools)',
    allowlistLabel: 'T2 桥接白名单',
    none: '无',
    installBtn: '安装并启用',
    upgradeBtn: '更新并启用',
    reenableBtn: '重新启用',
    installedBtn: '已安装',
    installing: '安装中…',
    openPage: '打开插件页',
    openProjects: '去项目管理',
    openMarket: '去插件市场',
  },
  en: {
    valid: 'Validated',
    invalid: 'Validation failed',
    smokeOk: 'T1 smoke OK',
    installedTag: 'Installed',
    disabledTag: 'Disabled',
    tabPreview: 'Live preview',
    tabFiles: 'Files',
    tabManifest: 'Capabilities',
    mountPage: 'Page',
    mountSlot: 'Slot',
    mountAiTool: 'AI tool',
    noPreview: 'No T2 UI entry or validation failed. Inspect source under Files.',
    loadingFiles: 'Loading draft files…',
    filesFailed: 'Failed to load draft files.',
    pagesLabel: 'Standalone pages',
    slotsLabel: 'Host slots',
    aiToolsLabel: 'AI tools (aiTools)',
    allowlistLabel: 'T2 bridge allowlist',
    none: 'None',
    installBtn: 'Install & enable',
    upgradeBtn: 'Upgrade & enable',
    reenableBtn: 'Re-enable',
    installedBtn: 'Installed',
    installing: 'Installing…',
    openPage: 'Open plugin',
    openProjects: 'Projects',
    openMarket: 'Marketplace',
  },
};

function parseDraftPreviewFromJson(raw: unknown): PluginDraftPreview | null {
  if (!raw || typeof raw !== 'object') return null;
  const obj = raw as Record<string, unknown>;
  const previewRaw = obj.draftPreview;
  if (!previewRaw || typeof previewRaw !== 'object') return null;
  const p = previewRaw as Record<string, unknown>;
  const draftId = typeof p.draftId === 'string' ? p.draftId.trim() : '';
  if (!draftId) return null;
  const mountsRaw = (p.mounts && typeof p.mounts === 'object' ? p.mounts : {}) as Record<string, unknown>;
  return {
    draftId,
    pluginId: typeof p.pluginId === 'string' ? p.pluginId : '',
    name: typeof p.name === 'string' && p.name ? p.name : draftId,
    version: typeof p.version === 'string' ? p.version : '0.1.0',
    tier: typeof p.tier === 'string' ? p.tier : 'T2',
    valid: Boolean(p.valid),
    errors: Array.isArray(p.errors) ? p.errors.filter((e): e is string => typeof e === 'string') : [],
    warnings: Array.isArray(p.warnings) ? p.warnings.filter((w): w is string => typeof w === 'string') : [],
    t1Smoke: p.t1Smoke && typeof p.t1Smoke === 'object' ? (p.t1Smoke as PluginDraftPreview['t1Smoke']) : null,
    mounts: {
      pages: Array.isArray(mountsRaw.pages) ? (mountsRaw.pages as PluginDraftMount[]) : [],
      slots: Array.isArray(mountsRaw.slots) ? (mountsRaw.slots as PluginDraftMount[]) : [],
      aiTools: Array.isArray(mountsRaw.aiTools) ? (mountsRaw.aiTools as PluginDraftAiTool[]) : [],
    },
    apiAllowlist: Array.isArray(p.apiAllowlist)
      ? p.apiAllowlist.filter((s): s is string => typeof s === 'string')
      : [],
    previewUrl: typeof p.previewUrl === 'string' ? p.previewUrl : '',
    bridgeToken: typeof p.bridgeToken === 'string' ? p.bridgeToken : '',
    bridgeBasePath:
      typeof p.bridgeBasePath === 'string'
        ? p.bridgeBasePath
        : `/api/v1/plugin-studio/drafts/${encodeURIComponent(draftId)}/bridge`,
    files: Array.isArray(p.files) ? (p.files as Array<{ path: string; bytes: number }>) : [],
    alreadyInstalled: Boolean(p.alreadyInstalled),
    installedEnabled: typeof p.installedEnabled === 'boolean' ? p.installedEnabled : undefined,
    installedVersion: typeof p.installedVersion === 'string' ? p.installedVersion : '',
    status: typeof p.status === 'string' ? p.status : undefined,
    draftInstalled: typeof p.draftInstalled === 'boolean' ? p.draftInstalled : undefined,
    pluginScope: p.pluginScope === 'project' ? 'project' : p.pluginScope === 'platform' ? 'platform' : undefined,
  };
}

/** 从消息的 toolCalls 输出里提取最新去重的草稿预览载荷。 */
export function extractDraftPreviews(toolCalls?: ChatToolCall[]): PluginDraftPreview[] {
  if (!toolCalls || toolCalls.length === 0) return [];
  const byDraft = new Map<string, PluginDraftPreview>();
  for (const call of toolCalls) {
    if (!call.output || !call.output.includes('draftPreview')) continue;
    try {
      const parsed = JSON.parse(call.output) as unknown;
      const preview = parseDraftPreviewFromJson(parsed);
      if (preview) {
        byDraft.set(preview.draftId, preview);
      }
    } catch {
      /* 非 JSON 工具输出直接跳过 */
    }
  }
  return Array.from(byDraft.values());
}

const PLUGIN_LIFECYCLE_TOOL_NAMES = new Set([
  'wharttest__plugin_install_draft',
  'wharttest__plugin_rollback',
  'wharttest__plugin_uninstall',
]);

/** 判断工具调用列表里是否有成功完成的插件装卸/回滚动作（用于自动刷新 composition）。 */
export function hasPluginLifecycleChange(toolCalls?: ChatToolCall[]): boolean {
  if (!toolCalls || toolCalls.length === 0) return false;
  return toolCalls.some((call) => {
    const key = call.tool || call.name;
    if (!PLUGIN_LIFECYCLE_TOOL_NAMES.has(key)) return false;
    if (call.status && call.status !== 'done') return false;
    if (!call.output) return true;
    try {
      const parsed = JSON.parse(call.output) as { ok?: boolean };
      return parsed.ok !== false;
    } catch {
      return true;
    }
  });
}

type CardTab = 'preview' | 'files' | 'manifest';

interface LiveDraftDetailResponse {
  status?: string;
  version?: string;
  contents?: Record<string, string>;
  draftPreview?: {
    status?: string;
    version?: string;
    alreadyInstalled?: boolean;
    installedEnabled?: boolean;
    installedVersion?: string;
    draftInstalled?: boolean;
    pluginScope?: 'platform' | 'project';
    previewUrl?: string;
    bridgeToken?: string;
  };
}

export function ChatPluginDraftCard({ preview }: { preview: PluginDraftPreview }) {
  const { language } = useTheme();
  const { can, refresh } = useComposition();
  /** plugin.edit：插件工坊的草稿卡（读取实时草稿、安装 / 更新草稿插件），docs/PERMISSION-ACTIONS.md §4。 */
  const canManage = can('plugin.edit');
  const copy = CARD_COPY[language] ?? CARD_COPY.zh;

  const [tab, setTab] = useState<CardTab>(preview.valid && preview.previewUrl ? 'preview' : 'manifest');
  const [contents, setContents] = useState<Record<string, string> | null>(null);
  const [loadingFiles, setLoadingFiles] = useState(false);
  const loadingFilesRef = useRef(false);
  const [filesError, setFilesError] = useState('');
  const [selectedFile, setSelectedFile] = useState<string>(preview.files[0]?.path ?? 'wharttest.plugin.yaml');

  const [liveDraft, setLiveDraft] = useState<LiveDraftDetailResponse['draftPreview'] | null>(null);
  const [installing, setInstalling] = useState(false);
  const [installError, setInstallError] = useState('');
  const [installedVer, setInstalledVer] = useState<string | null>(null);
  const mountedRef = useRef(true);
  const renewPromiseRef = useRef<Promise<PluginIframeSessionTokens | null> | null>(null);
  const activeTokensRef = useRef<{ previewUrl: string; bridgeToken: string }>({
    previewUrl: preview.previewUrl,
    bridgeToken: preview.bridgeToken,
  });
  activeTokensRef.current = {
    previewUrl: liveDraft?.previewUrl || preview.previewUrl,
    bridgeToken: liveDraft?.bridgeToken || preview.bridgeToken,
  };

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      renewPromiseRef.current = null;
    };
  }, []);

  useEffect(() => {
    setContents(null);
    loadingFilesRef.current = false;
    setLoadingFiles(false);
    setFilesError('');
    setLiveDraft(null);
    renewPromiseRef.current = null;
  }, [preview.draftId]);

  const syncDraftDetail = useCallback(
    (forceRenew: boolean): Promise<PluginIframeSessionTokens | null> => {
      if (!canManage) return Promise.resolve(null);
      if (forceRenew && renewPromiseRef.current) {
        return renewPromiseRef.current;
      }
      const draftIdSnapshot = preview.draftId;
      const task = apiRequest<LiveDraftDetailResponse>(
        `/api/v1/plugin-studio/drafts/${encodeURIComponent(draftIdSnapshot)}?includeContents=false`,
      )
        .then((res) => {
          if (!mountedRef.current) return null;
          const incoming = res.draftPreview;
          if (!incoming) return null;
          const merged = mergeDraftLiveTokens({
            currentPreviewUrl: activeTokensRef.current.previewUrl,
            currentBridgeToken: activeTokensRef.current.bridgeToken,
            incomingPreviewUrl: incoming.previewUrl,
            incomingBridgeToken: incoming.bridgeToken,
            forceRenew,
          });
          setLiveDraft((prev) => ({
            ...prev,
            ...incoming,
            previewUrl: merged.previewUrl,
            bridgeToken: merged.bridgeToken,
          }));
          if (!incoming.draftInstalled) {
            setInstalledVer(null);
          }
          return merged.previewUrl
            ? { src: merged.previewUrl, bridgeToken: merged.bridgeToken || undefined }
            : null;
        })
        .catch(() => null)
        .finally(() => {
          if (renewPromiseRef.current === task) {
            renewPromiseRef.current = null;
          }
        });
      if (forceRenew) {
        renewPromiseRef.current = task;
      }
      return task;
    },
    [canManage, preview.draftId],
  );

  // 挂载时与插件启停/安装事件触发时只拉轻量状态与按需续签令牌（includeContents=false），避免长会话逐卡通读草稿源码。
  useEffect(() => {
    if (!canManage) return undefined;
    const syncLiveStatus = () => {
      void syncDraftDetail(false);
    };
    syncLiveStatus();
    document.addEventListener('wh:pluginschange', syncLiveStatus);
    return () => {
      document.removeEventListener('wh:pluginschange', syncLiveStatus);
    };
  }, [canManage, syncDraftDetail]);

  const handleRefreshDraftSession = useCallback(
    () => syncDraftDetail(true),
    [syncDraftDetail],
  );

  useEffect(() => {
    if (tab !== 'files' || contents !== null || loadingFilesRef.current) return;
    let alive = true;
    loadingFilesRef.current = true;
    setLoadingFiles(true);
    setFilesError('');
    apiRequest<LiveDraftDetailResponse>(
      `/api/v1/plugin-studio/drafts/${encodeURIComponent(preview.draftId)}?includeContents=true`,
    )
      .then((res) => {
        if (!alive) return;
        const map = res.contents ?? {};
        setContents(map);
        if (res.draftPreview) {
          const incoming = res.draftPreview;
          const merged = mergeDraftLiveTokens({
            currentPreviewUrl: activeTokensRef.current.previewUrl,
            currentBridgeToken: activeTokensRef.current.bridgeToken,
            incomingPreviewUrl: incoming.previewUrl,
            incomingBridgeToken: incoming.bridgeToken,
            forceRenew: false,
          });
          setLiveDraft((prev) => ({
            ...prev,
            ...incoming,
            previewUrl: merged.previewUrl,
            bridgeToken: merged.bridgeToken,
          }));
        }
        const firstKey = Object.keys(map)[0];
        if (firstKey) {
          setSelectedFile((prev) => (map[prev] !== undefined ? prev : firstKey));
        }
      })
      .catch(() => {
        if (alive) setFilesError(copy.filesFailed);
      })
      .finally(() => {
        loadingFilesRef.current = false;
        if (alive) setLoadingFiles(false);
      });
    return () => {
      alive = false;
      loadingFilesRef.current = false;
    };
  }, [tab, contents, preview.draftId, copy.filesFailed]);

  const handleInstall = async () => {
    if (!canManage || !preview.valid || installing) return;
    setInstalling(true);
    setInstallError('');
    try {
      const res = await apiRequest<{ ok: boolean; version: string }>(
        `/api/v1/plugin-studio/drafts/${encodeURIComponent(preview.draftId)}/install`,
        { method: 'POST', json: { enable: true } },
      );
      const finalVer = res.version || preview.version;
      setInstalledVer(finalVer);
      setLiveDraft((prev) => ({
        ...prev,
        status: 'installed',
        version: finalVer,
        alreadyInstalled: true,
        installedEnabled: true,
        installedVersion: finalVer,
        draftInstalled: true,
      }));
      document.dispatchEvent(new Event('wh:pluginschange'));
      void refresh(true);
    } catch (err) {
      setInstallError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setInstalling(false);
    }
  };

  const handleReenable = async (targetPluginId: string, targetVer: string) => {
    if (!canManage || !targetPluginId || installing) return;
    setInstalling(true);
    setInstallError('');
    try {
      await apiRequest<{ ok?: boolean }>(
        `/api/v1/plugins/${encodeURIComponent(targetPluginId)}/enable`,
        { method: 'POST' },
      );
      const finalVer = targetVer || preview.version;
      setInstalledVer(finalVer);
      setLiveDraft((prev) => ({
        ...prev,
        status: 'installed',
        version: finalVer,
        alreadyInstalled: true,
        installedEnabled: true,
        installedVersion: finalVer,
        draftInstalled: true,
      }));
      document.dispatchEvent(new Event('wh:pluginschange'));
      void refresh(true);
    } catch (err) {
      setInstallError(err instanceof ApiError ? err.message : String(err));
    } finally {
      setInstalling(false);
    }
  };

  const pluginAlreadyInstalled = Boolean(
    installedVer || (liveDraft ? liveDraft.alreadyInstalled : preview.alreadyInstalled),
  );
  const isInstalledEnabled = Boolean(
    installedVer
      ? true
      : liveDraft?.installedEnabled !== undefined
        ? liveDraft.installedEnabled
        : (preview.installedEnabled ?? pluginAlreadyInstalled),
  );
  const currentInstalledVersion =
    installedVer || liveDraft?.installedVersion || preview.installedVersion || '';
  const effectiveDraftVersion = liveDraft?.version || preview.version;
  const isThisDraftInstalled = Boolean(
    installedVer || (liveDraft ? Boolean(liveDraft.draftInstalled) : Boolean(preview.draftInstalled)),
  );
  const effectivePluginScope: 'platform' | 'project' =
    liveDraft?.pluginScope ??
    preview.pluginScope ??
    (preview.mounts.pages.some((p) => p.slot?.startsWith('project.')) ||
    preview.mounts.slots.some((s) => s.slot?.startsWith('project.'))
      ? 'project'
      : 'platform');
  const activePreviewUrl = liveDraft?.previewUrl || preview.previewUrl;
  const activeBridgeToken = liveDraft?.bridgeToken || preview.bridgeToken;

  const firstPagePath = preview.mounts.pages[0]?.path || '';
  const openInstalledPage = () => {
    if (!firstPagePath) return;
    const clean = firstPagePath.startsWith('/') ? firstPagePath : `/${firstPagePath}`;
    navigate(`${APP_BASE}${clean}`);
  };

  const fileList = contents ? Object.keys(contents) : preview.files.map((f) => f.path);

  return (
    <section className="cpdc-card" data-plugin-draft-card={preview.draftId}>
      <div className="cpdc-head">
        <div className="cpdc-title-wrap">
          <div className="cpdc-title-row">
            <span className="cpdc-name">{preview.name}</span>
            <span className="tag">{preview.tier}</span>
            <span className={`tag ${preview.valid ? 'tag--success' : 'tag--danger'}`}>
              {preview.valid ? copy.valid : copy.invalid}
            </span>
            {preview.t1Smoke?.ok ? <span className="tag tag--accent">{copy.smokeOk}</span> : null}
            {isThisDraftInstalled ? (
              <span className="tag tag--success">{copy.installedTag}</span>
            ) : pluginAlreadyInstalled && !isInstalledEnabled ? (
              <span className="tag">{copy.disabledTag}</span>
            ) : null}
          </div>
          <span className="cpdc-meta">
            {preview.pluginId || preview.draftId} · v
            {isThisDraftInstalled && currentInstalledVersion ? currentInstalledVersion : effectiveDraftVersion}
          </span>
        </div>

        <div className="cpdc-badges">
          {preview.mounts.pages.length > 0 ? <span className="tag">{copy.mountPage}</span> : null}
          {preview.mounts.slots.length > 0 ? <span className="tag">{copy.mountSlot}</span> : null}
          {preview.mounts.aiTools.length > 0 ? (
            <span className="tag tag--accent">
              {copy.mountAiTool} ({preview.mounts.aiTools.length})
            </span>
          ) : null}
        </div>
      </div>

      <div className="cpdc-tabbar">
        <div className="cpdc-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'preview'}
            className={`cpdc-tab${tab === 'preview' ? ' cpdc-tab--active' : ''}`}
            onClick={() => setTab('preview')}
          >
            {copy.tabPreview}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'files'}
            className={`cpdc-tab${tab === 'files' ? ' cpdc-tab--active' : ''}`}
            onClick={() => setTab('files')}
          >
            {copy.tabFiles} ({preview.files.length})
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'manifest'}
            className={`cpdc-tab${tab === 'manifest' ? ' cpdc-tab--active' : ''}`}
            onClick={() => setTab('manifest')}
          >
            {copy.tabManifest}
          </button>
        </div>
      </div>

      <div className="cpdc-body">
        {preview.errors.length > 0 ? (
          <ul className="cpdc-errors">
            {preview.errors.map((errText, i) => (
              <li key={i}>{errText}</li>
            ))}
          </ul>
        ) : null}

        {tab === 'preview' ? (
          preview.valid && activePreviewUrl ? (
            <div className="cpdc-preview-frame">
              <PluginIframe
                pluginId={preview.pluginId || preview.draftId}
                src={activePreviewUrl}
                title={preview.name}
                apiAllowlist={preview.apiAllowlist}
                bridgeToken={activeBridgeToken}
                bridgeBasePath={preview.bridgeBasePath}
                onRefreshSession={canManage ? handleRefreshDraftSession : undefined}
                minHeight={260}
              />
            </div>
          ) : (
            <div className="cpdc-empty">{copy.noPreview}</div>
          )
        ) : null}

        {tab === 'files' ? (
          loadingFiles ? (
            <div className="cpdc-empty">{copy.loadingFiles}</div>
          ) : filesError ? (
            <div className="cpdc-empty">{filesError}</div>
          ) : (
            <div className="cpdc-files-layout">
              <div className="cpdc-file-pills">
                {fileList.map((filePath) => (
                  <button
                    key={filePath}
                    type="button"
                    className={`cpdc-file-pill${selectedFile === filePath ? ' cpdc-file-pill--active' : ''}`}
                    onClick={() => setSelectedFile(filePath)}
                  >
                    {filePath}
                  </button>
                ))}
              </div>
              <pre className="cpdc-code">{contents?.[selectedFile] ?? ''}</pre>
            </div>
          )
        ) : null}

        {tab === 'manifest' ? (
          <div className="cpdc-manifest-list">
            <div className="cpdc-manifest-group">
              <span className="cpdc-manifest-label">{copy.pagesLabel}</span>
              <div className="cpdc-chip-row">
                {preview.mounts.pages.length > 0 ? (
                  preview.mounts.pages.map((p, idx) => (
                    <span className="tag" key={`${p.id || idx}`}>
                      {p.label || p.id} ({p.path})
                    </span>
                  ))
                ) : (
                  <span>{copy.none}</span>
                )}
              </div>
            </div>
            <div className="cpdc-manifest-group">
              <span className="cpdc-manifest-label">{copy.slotsLabel}</span>
              <div className="cpdc-chip-row">
                {preview.mounts.slots.length > 0 ? (
                  preview.mounts.slots.map((s, idx) => (
                    <span className="tag" key={`${s.id || idx}`}>
                      {s.slot}: {s.label || s.id}
                    </span>
                  ))
                ) : (
                  <span>{copy.none}</span>
                )}
              </div>
            </div>
            <div className="cpdc-manifest-group">
              <span className="cpdc-manifest-label">{copy.aiToolsLabel}</span>
              <div className="cpdc-chip-row">
                {preview.mounts.aiTools.length > 0 ? (
                  preview.mounts.aiTools.map((tool) => (
                    <span className="tag tag--accent" key={tool.name} title={tool.description}>
                      {tool.name} ({tool.mode})
                    </span>
                  ))
                ) : (
                  <span>{copy.none}</span>
                )}
              </div>
            </div>
            <div className="cpdc-manifest-group">
              <span className="cpdc-manifest-label">{copy.allowlistLabel}</span>
              <div className="cpdc-chip-row">
                {preview.apiAllowlist.length > 0 ? (
                  preview.apiAllowlist.map((m) => (
                    <span className="tag" key={m}>
                      {m}
                    </span>
                  ))
                ) : (
                  <span>{copy.none}</span>
                )}
              </div>
            </div>
          </div>
        ) : null}
      </div>

      {canManage ? (
        <div className="cpdc-foot">
          <span className={`cpdc-foot-status${installError ? ' cpdc-foot-status--err' : ''}`}>
            {installError}
          </span>
          <div className="cpdc-foot-actions">
            {isThisDraftInstalled && effectivePluginScope === 'platform' && firstPagePath ? (
              <button type="button" className="btn btn-sm" onClick={openInstalledPage}>
                {copy.openPage}
              </button>
            ) : null}
            {isThisDraftInstalled && effectivePluginScope === 'project' ? (
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => navigate(`${APP_BASE}/projects`)}
              >
                {copy.openProjects}
              </button>
            ) : null}
            {isThisDraftInstalled || (pluginAlreadyInstalled && !isInstalledEnabled) ? (
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => navigate(`${APP_BASE}/plugin-market`)}
              >
                {copy.openMarket}
              </button>
            ) : null}
            {isThisDraftInstalled ? (
              <button type="button" className="btn btn-sm" disabled>
                {copy.installedBtn}
              </button>
            ) : (
              <button
                type="button"
                className="btn btn-primary btn-sm"
                disabled={
                  (!(
                    pluginAlreadyInstalled &&
                    !isInstalledEnabled &&
                    Boolean(preview.pluginId) &&
                    currentInstalledVersion === effectiveDraftVersion
                  ) &&
                    !preview.valid) ||
                  installing
                }
                onClick={() =>
                  void (pluginAlreadyInstalled &&
                  !isInstalledEnabled &&
                  Boolean(preview.pluginId) &&
                  currentInstalledVersion === effectiveDraftVersion
                    ? handleReenable(preview.pluginId, currentInstalledVersion)
                    : handleInstall())
                }
              >
                {installing
                  ? copy.installing
                  : pluginAlreadyInstalled && !isInstalledEnabled && currentInstalledVersion === effectiveDraftVersion
                    ? copy.reenableBtn
                    : pluginAlreadyInstalled
                      ? copy.upgradeBtn
                      : copy.installBtn}
              </button>
            )}
          </div>
        </div>
      ) : null}
    </section>
  );
}
