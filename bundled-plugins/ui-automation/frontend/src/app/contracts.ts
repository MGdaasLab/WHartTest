/**
 * Stable contracts between the UI Automation shell and the business slices.
 *
 * Every page tab / editor / run dialog receives its data and navigation helpers through
 * useUiApp() (defined in ../app/context.tsx) and the prop contracts below. Keep this file
 * backwards compatible: later slices implement against these exact shapes.
 *
 * Unified toast / confirm: the shell is wrapped in antd <App> (ConfigProvider > AntdApp >
 * UiAppProvider > shell). Business components should call:
 *
 *   import { App } from 'antd';
 *   const { message, modal } = App.useApp();
 *   message.success('...');
 *   modal.confirm({ title, content, onOk: async () => { ... } });
 *
 * Do not use antd's static message/modal exports and do not build a local toast system.
 */
import type { HostContextValue } from '../hooks/useHost';
import type {
  EnvironmentOption,
  ExecutionNode,
  LegacyEnvironment,
  MissingEnvironment,
  SetupState,
  StatusResponse,
  TabKey,
} from '../types';

/** What afterWrite() should reload: default 'all' = status + environments. */
export type AfterWriteScope = 'status' | 'env' | 'nodes' | 'all';

export interface EnvState {
  envs: EnvironmentOption[];
  envId: string;
  /** Currently selected environment id ('' when missing / none). */
  currentId: string;
  loaded: boolean;
  error: unknown;
  missing: MissingEnvironment | null;
  legacy: LegacyEnvironment[];
  migrationDismissed: boolean;
  selectEnv: (id: string) => void;
  reload: () => Promise<void>;
  dismissMigration: () => void;
}

export interface NodesState {
  items: ExecutionNode[];
  loaded: boolean;
  error: unknown;
  online: () => ExecutionNode[];
  isOnline: (nodeId: string) => boolean;
  selectedId: string;
  remember: (nodeId: string) => void;
  reload: () => Promise<void>;
  optionLabel: (node: ExecutionNode) => string;
}

export interface ScriptPreviewOptions {
  caseIds?: string[];
  suiteId?: string;
}

export interface StartRunOptions {
  caseIds?: string[];
  suiteIds?: string[];
}

/** In-page full-screen views (not dialogs): main list, case editor, script preview, run detail. */
export type UiAppView =
  | { kind: 'main' }
  | { kind: 'case-editor'; caseId: string | null }
  | { kind: 'script-preview'; opts: ScriptPreviewOptions }
  | { kind: 'run-detail'; runId: string }

export interface UiAppContextValue {
  /** Host context from useHost (lang, t, versionId, versionName, versions, scopePref, canWrite, cardSize...). */
  host: HostContextValue;
  status: StatusResponse | null;
  /** Optional host setup status from host.plugin.setup. */
  setupState: SetupState | null;
  refreshStatus: () => Promise<void>;
  env: EnvState;
  nodes: NodesState;
  tab: TabKey;
  switchTab: (tab: TabKey) => void;
  /** Increments when shell-level data changes (clone / case saved / run started); key tabs by it to reload. */
  dataVersion: number;
  bumpDataVersion: () => void;
  /** Reload shell data after a write; default 'all' = status + environments. */
  afterWrite: (scope?: AfterWriteScope | AfterWriteScope[]) => Promise<void>;
  view: UiAppView;
  openCaseEditor: (caseId: string | null) => void;
  closeCaseEditor: () => void;
  openScriptPreview: (opts: ScriptPreviewOptions) => void;
  closeScriptPreview: () => void;
  openRunDetail: (runId: string) => void;
  closeRunDetail: () => void;
  startRunDialog: StartRunOptions | null;
  openStartRunDialog: (opts?: StartRunOptions) => void;
  closeStartRunDialog: () => void;
  lightboxArtifactId: string | null;
  /** Global screenshot lightbox (artifacts/get → data URL). Used by page inspect & run detail. */
  showShot: (artifactId: string) => void;
  closeShot: () => void;
}

/* ---------- Prop contracts for slice-owned components ---------- */

/** 页签工具条内搜索框的壳层绑定（t-1267）：状态在壳层，Tab 只渲染与回传输入。 */
export interface TabSearchBoxProps {
  value: string;
  placeholder: string;
  ariaLabel: string;
  onChange: (value: string) => void;
}

/** Cases / suites tabs receive the shell's debounced per-tab search keyword + search box binding. */
export interface CasesTabProps { keyword: string; search?: TabSearchBoxProps; }
export interface SuitesTabProps { keyword: string; search?: TabSearchBoxProps; }

/** caseId === null means create; otherwise the editor loads cases/get itself. */
export interface CaseEditorProps {
  caseId: string | null;
  onClose: () => void;
  onSaved: () => void;
}

/** The shell owns view switching after a successful start (close dialog, runs tab, run detail). */
export interface StartRunDialogProps {
  caseIds: string[];
  suiteIds: string[];
  onClose: () => void;
  onStarted: (runId: string) => void;
}

export interface RunDetailProps {
  runId: string;
  onClose: () => void;
}

export interface ScriptPreviewProps {
  opts: ScriptPreviewOptions;
  environmentId: string;
  onClose: () => void;
}

export interface CloneVersionDialogProps {
  open: boolean;
  onClose: () => void;
}

export interface LightboxProps {
  artifactId: string | null;
  onClose: () => void;
}
