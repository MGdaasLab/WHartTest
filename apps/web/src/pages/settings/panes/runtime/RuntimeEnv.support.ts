/**
 * 环境依赖（settings-runtime，契约 settings.runtime@1）接口客户端、边界归一化与中英双语拷贝。
 */
import type { Language } from '../../../../host/i18n';
import { ApiError, apiRequest } from '../../../../lib/api';

export interface RuntimeEnvPackage {
  name: string;
  normalizedName: string;
  version: string;
  summary: string;
  source: 'custom' | 'base';
  removable: boolean;
}

export interface RuntimeEnvConfig {
  indexUrl: string;
  extraIndexUrl: string;
  hasIndexCredentials: boolean;
  hasExtraIndexCredentials: boolean;
  updatedBy: string;
  updatedAt: string;
}

export interface RuntimeEnvJob {
  id: string;
  action: 'init' | 'install' | 'uninstall' | string;
  packages: string[];
  status: 'pending' | 'running' | 'succeeded' | 'failed' | string;
  outputLog: string;
  errorMessage: string;
  actor: string;
  createdAt: string;
  finishedAt: string;
}

export interface RuntimeEnvOverview {
  initialized: boolean;
  venvPath: string;
  pythonExecutable: string;
  hostPythonExecutable: string;
  pythonVersion: string;
  installer: string;
  busy: boolean;
  backend: string;
  canManage: boolean;
  config: RuntimeEnvConfig;
  customPackages: RuntimeEnvPackage[];
  basePackages: RuntimeEnvPackage[];
  customCount: number;
  baseCount: number;
  recentJobs: RuntimeEnvJob[];
}

export interface RuntimeEnvMutationResult {
  job: RuntimeEnvJob;
  overview: RuntimeEnvOverview;
}

function asRecord(raw: unknown): Record<string, unknown> {
  return raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
}

function asString(raw: unknown, fallback = ''): string {
  return typeof raw === 'string' ? raw : fallback;
}

function asNumber(raw: unknown, fallback = 0): number {
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : fallback;
}

function normalizePackage(raw: unknown): RuntimeEnvPackage | null {
  const rec = asRecord(raw);
  const name = asString(rec.name).trim();
  if (!name) return null;
  const source = rec.source === 'custom' ? 'custom' : 'base';
  return {
    name,
    normalizedName: asString(rec.normalizedName, name.toLowerCase()),
    version: asString(rec.version),
    summary: asString(rec.summary),
    source,
    removable: Boolean(rec.removable),
  };
}

export function normalizeConfig(raw: unknown): RuntimeEnvConfig {
  const rec = asRecord(raw);
  return {
    indexUrl: asString(rec.indexUrl),
    extraIndexUrl: asString(rec.extraIndexUrl),
    hasIndexCredentials: Boolean(rec.hasIndexCredentials),
    hasExtraIndexCredentials: Boolean(rec.hasExtraIndexCredentials),
    updatedBy: asString(rec.updatedBy),
    updatedAt: asString(rec.updatedAt),
  };
}

export function normalizeJob(raw: unknown): RuntimeEnvJob {
  const rec = asRecord(raw);
  const packages = Array.isArray(rec.packages)
    ? rec.packages.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    : [];
  return {
    id: asString(rec.id),
    action: asString(rec.action),
    packages,
    status: asString(rec.status, 'pending'),
    outputLog: asString(rec.outputLog),
    errorMessage: asString(rec.errorMessage),
    actor: asString(rec.actor),
    createdAt: asString(rec.createdAt),
    finishedAt: asString(rec.finishedAt),
  };
}

export function normalizeOverview(raw: unknown): RuntimeEnvOverview {
  const rec = asRecord(raw);
  const customPackages = Array.isArray(rec.customPackages)
    ? rec.customPackages.map(normalizePackage).filter((item): item is RuntimeEnvPackage => item !== null)
    : [];
  const basePackages = Array.isArray(rec.basePackages)
    ? rec.basePackages.map(normalizePackage).filter((item): item is RuntimeEnvPackage => item !== null)
    : [];
  const recentJobs = Array.isArray(rec.recentJobs) ? rec.recentJobs.map(normalizeJob) : [];
  return {
    initialized: Boolean(rec.initialized),
    venvPath: asString(rec.venvPath),
    pythonExecutable: asString(rec.pythonExecutable),
    hostPythonExecutable: asString(rec.hostPythonExecutable),
    pythonVersion: asString(rec.pythonVersion, '—'),
    installer: asString(rec.installer, 'pip'),
    busy: Boolean(rec.busy),
    backend: asString(rec.backend, 'memory'),
    canManage: Boolean(rec.canManage),
    config: normalizeConfig(rec.config),
    customPackages,
    basePackages,
    customCount: asNumber(rec.customCount, customPackages.length),
    baseCount: asNumber(rec.baseCount, basePackages.length),
    recentJobs,
  };
}

export const runtimeEnvApi = {
  async overview(): Promise<RuntimeEnvOverview> {
    const raw = await apiRequest<unknown>('/api/v1/system/runtime-env');
    return normalizeOverview(raw);
  },

  async init(): Promise<RuntimeEnvMutationResult> {
    const raw = await apiRequest<unknown>('/api/v1/system/runtime-env/init', { method: 'POST' });
    const rec = asRecord(raw);
    return {
      job: normalizeJob(rec.job),
      overview: normalizeOverview(rec.overview),
    };
  },

  async updateConfig(indexUrl: string, extraIndexUrl: string): Promise<RuntimeEnvConfig> {
    const raw = await apiRequest<unknown>('/api/v1/system/runtime-env/config', {
      method: 'PUT',
      json: { indexUrl, extraIndexUrl },
    });
    const rec = asRecord(raw);
    return normalizeConfig(rec.config);
  },

  async install(packages: string[]): Promise<RuntimeEnvMutationResult> {
    const raw = await apiRequest<unknown>('/api/v1/system/runtime-env/packages', {
      method: 'POST',
      json: { packages },
    });
    const rec = asRecord(raw);
    return {
      job: normalizeJob(rec.job),
      overview: normalizeOverview(rec.overview),
    };
  },

  async uninstall(packageName: string): Promise<RuntimeEnvMutationResult> {
    const raw = await apiRequest<unknown>(
      `/api/v1/system/runtime-env/packages/${encodeURIComponent(packageName)}`,
      { method: 'DELETE' },
    );
    const rec = asRecord(raw);
    return {
      job: normalizeJob(rec.job),
      overview: normalizeOverview(rec.overview),
    };
  },
};

const PKG_SPEC_RE =
  /^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?(?:\[[A-Za-z0-9._-]+(?:\s*,\s*[A-Za-z0-9._-]+)*\])?(?:\s*(?:===|==|!=|<=|>=|~=|<|>)\s*[A-Za-z0-9._*+!-]+(?:\s*,\s*(?:===|==|!=|<=|>=|~=|<|>)\s*[A-Za-z0-9._*+!-]+)*)?$/;
const FORBIDDEN_SPEC_TOKENS = ['://', '@', '/', '\\', '..', ';', '&', '|', '`', '$'];

/** 把空格 / 换行 / 逗号分隔的依赖输入拆成标准条目列表（保留版本约束里的逗号）。 */
export function parsePackageInput(raw: string): string[] {
  return raw
    .split(/[\r\n;]+/)
    .flatMap((line) => line.split(/\s+(?=[A-Za-z0-9_-])/))
    .map((item) => item.trim())
    .filter(Boolean);
}

export function validatePackageInput(raw: string, language: Language): string | null {
  const items = parsePackageInput(raw);
  if (items.length === 0) {
    return language === 'en' ? 'Enter at least one Python package.' : '请至少输入一个依赖包名。';
  }
  if (items.length > 20) {
    return language === 'en' ? 'Install at most 20 packages per request.' : '单次最多安装 20 个依赖包。';
  }
  for (const spec of items) {
    if (
      spec.startsWith('-') ||
      FORBIDDEN_SPEC_TOKENS.some((tok) => spec.includes(tok)) ||
      !PKG_SPEC_RE.test(spec)
    ) {
      return language === 'en'
        ? `Invalid package spec "${spec}". Use standard names like openpyxl>=3.1.`
        : `依赖包规格 "${spec}" 不合法，请使用标准包名与版本约束（如 openpyxl>=3.1）。`;
    }
  }
  return null;
}

export function validateMirrorUrlInput(raw: string, language: Language): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  if (trimmed.length > 500 || /\s/.test(trimmed)) {
    return language === 'en'
      ? 'Mirror URL must not contain spaces and must be under 500 chars.'
      : '镜像地址不能包含空白字符，且长度不超过 500。';
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return language === 'en' ? 'Only http:// or https:// URLs are supported.' : '仅支持 http:// 或 https:// 地址。';
    }
    return null;
  } catch {
    return language === 'en'
      ? 'Enter a valid http:// or https:// mirror URL.'
      : '请输入有效的 http:// 或 https:// 镜像源地址。';
  }
}

export function describeRuntimeEnvError(error: unknown, language: Language): string {
  if (error instanceof ApiError) {
    if (error.status === 403) {
      return language === 'en'
        ? 'Insufficient permission for runtime environment operation.'
        : '当前账号无权执行该环境依赖操作。';
    }
    if (language === 'en') {
      if (error.code === 'runtime_env_store_unavailable') {
        return 'Runtime environment storage (PostgreSQL) is currently unavailable. Please retry later.';
      }
      if (error.code === 'runtime_env_busy') {
        return 'Another runtime environment job is already running. Please wait and retry.';
      }
      if (error.code === 'runtime_env_protected_package') {
        return 'Protected core packaging tools cannot be removed.';
      }
      if (error.code === 'runtime_env_package_not_custom') {
        return 'This package is not in custom plugin dependencies (host base packages are read-only).';
      }
      if (error.code === 'runtime_env_not_initialized') {
        return 'Isolated plugin virtual environment is not initialized yet.';
      }
    }
    return error.message || `HTTP ${error.status}`;
  }
  if (error instanceof Error && error.message) return error.message;
  return language === 'en' ? 'Request failed. Please retry.' : '请求失败，请稍后重试。';
}

export function formatTimestamp(raw: string, language: Language): string {
  if (!raw) return '—';
  const parsed = Date.parse(raw);
  if (Number.isNaN(parsed)) return raw;
  try {
    return new Intl.DateTimeFormat(language === 'en' ? 'en-US' : 'zh-CN', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    }).format(new Date(parsed));
  } catch {
    return raw;
  }
}

export interface RuntimeEnvCopy {
  title: string;
  refresh: string;
  refreshing: string;
  initVenv: string;
  initializing: string;
  loading: string;
  loadFailed: string;
  retry: string;
  overviewTitle: string;
  statusReady: string;
  statusNotInit: string;
  statusBusy: string;
  statPython: string;
  statCustom: string;
  statBase: string;
  statInstaller: string;
  kvVenvPath: string;
  kvPythonExec: string;
  kvStorageBackend: string;
  backendPostgres: string;
  backendMemory: string;
  notInitializedPath: string;
  customTitle: string;
  installLabel: string;
  installPlaceholder: string;
  installAction: string;
  installing: string;
  colPackage: string;
  colVersion: string;
  colSummary: string;
  colActions: string;
  uninstall: string;
  emptyCustom: string;
  mirrorTitle: string;
  indexUrlLabel: string;
  extraIndexUrlLabel: string;
  indexPlaceholder: string;
  extraPlaceholder: string;
  credentialsSaved: string;
  saveMirror: string;
  savingMirror: string;
  clearMirror: string;
  mirrorUpdatedBy: (actor: string, time: string) => string;
  tabBase: (count: number) => string;
  tabJobs: (count: number) => string;
  searchBasePlaceholder: string;
  searchBaseAria: string;
  emptyBaseMatch: string;
  emptyJobs: string;
  colAction: string;
  colTargets: string;
  colStatus: string;
  colActor: string;
  colTime: string;
  viewLog: string;
  actionInit: string;
  actionInstall: string;
  actionUninstall: string;
  jobRunning: string;
  jobSucceeded: string;
  jobFailed: string;
  jobPending: string;
  confirmUninstallTitle: string;
  confirmUninstallBody: (pkgName: string) => string;
  cancel: string;
  confirmUninstallBtn: string;
  uninstalling: string;
  logDialogTitle: (jobId: string) => string;
  logEmpty: string;
  close: string;
  noticeInitOk: string;
  noticeMirrorOk: string;
  noticeInstallOk: (pkgs: string[]) => string;
  noticeUninstallOk: (pkgName: string) => string;
  customTableRegionAria: string;
  baseTableRegionAria: string;
  jobsTableRegionAria: string;
}

export const COPY: Record<Language, RuntimeEnvCopy> = {
  zh: {
    title: '环境依赖',
    refresh: '刷新',
    refreshing: '刷新中…',
    initVenv: '初始化隔离环境',
    initializing: '初始化中…',
    loading: '正在加载插件运行环境信息…',
    loadFailed: '无法读取插件运行环境信息',
    retry: '重试',
    overviewTitle: '插件隔离环境',
    statusReady: '已就绪',
    statusNotInit: '未初始化',
    statusBusy: '任务执行中',
    statPython: 'Python 版本',
    statCustom: '自定义依赖',
    statBase: '宿主基础依赖',
    statInstaller: '安装引擎',
    kvVenvPath: '虚拟环境目录',
    kvPythonExec: '当前解释器',
    kvStorageBackend: '配置存储',
    backendPostgres: 'PostgreSQL',
    backendMemory: '内存模式',
    notInitializedPath: '首次安装依赖或点击「初始化隔离环境」时自动创建',
    customTitle: '自定义依赖',
    installLabel: '安装 Python 依赖包',
    installPlaceholder: '例如：openpyxl>=3.1 beautifulsoup4',
    installAction: '安装依赖',
    installing: '安装中…',
    colPackage: '包名',
    colVersion: '版本',
    colSummary: '说明',
    colActions: '操作',
    uninstall: '卸载',
    emptyCustom: '尚未安装插件自定义依赖，T1 插件可直接复用下方宿主基础依赖。',
    mirrorTitle: 'PyPI 镜像源',
    indexUrlLabel: '主镜像源（index-url）',
    extraIndexUrlLabel: '附加镜像源（extra-index-url）',
    indexPlaceholder: 'https://pypi.tuna.tsinghua.edu.cn/simple',
    extraPlaceholder: 'https://pypi.internal.example/simple',
    credentialsSaved: '已保存凭据',
    saveMirror: '保存镜像源',
    savingMirror: '保存中…',
    clearMirror: '恢复默认',
    mirrorUpdatedBy: (actor, time) => `最近更新：${actor || '—'} · ${time}`,
    tabBase: (count) => `宿主基础依赖 (${count})`,
    tabJobs: (count) => `变更任务 (${count})`,
    searchBasePlaceholder: '筛选基础包名或说明…',
    searchBaseAria: '筛选宿主基础依赖',
    emptyBaseMatch: '没有匹配的宿主基础依赖。',
    emptyJobs: '暂无环境依赖变更记录。',
    colAction: '动作',
    colTargets: '依赖包',
    colStatus: '状态',
    colActor: '操作人',
    colTime: '时间',
    viewLog: '查看日志',
    actionInit: '初始化环境',
    actionInstall: '安装依赖',
    actionUninstall: '卸载依赖',
    jobRunning: '执行中',
    jobSucceeded: '成功',
    jobFailed: '失败',
    jobPending: '等待中',
    confirmUninstallTitle: '确认卸载自定义依赖',
    confirmUninstallBody: (pkgName) =>
      `将从插件隔离环境中卸载 ${pkgName}，不影响宿主基座包；依赖该包的 T1 插件需重新安装后才能使用。`,
    cancel: '取消',
    confirmUninstallBtn: '确认卸载',
    uninstalling: '卸载中…',
    logDialogTitle: (jobId) => `任务日志 · ${jobId}`,
    logEmpty: '无输出日志。',
    close: '关闭',
    noticeInitOk: '插件隔离虚拟环境已初始化。',
    noticeMirrorOk: 'PyPI 镜像源配置已保存。',
    noticeInstallOk: (pkgs) => `已安装依赖：${pkgs.join(', ')}`,
    noticeUninstallOk: (pkgName) => `已卸载依赖：${pkgName}`,
    customTableRegionAria: '插件自定义依赖列表',
    baseTableRegionAria: '宿主基础依赖列表',
    jobsTableRegionAria: '环境依赖变更任务列表',
  },
  en: {
    title: 'Runtime',
    refresh: 'Refresh',
    refreshing: 'Refreshing…',
    initVenv: 'Initialize venv',
    initializing: 'Initializing…',
    loading: 'Loading plugin runtime environment…',
    loadFailed: 'Failed to load runtime environment',
    retry: 'Retry',
    overviewTitle: 'Isolated plugin venv',
    statusReady: 'Ready',
    statusNotInit: 'Not initialized',
    statusBusy: 'Running',
    statPython: 'Python',
    statCustom: 'Custom packages',
    statBase: 'Host base packages',
    statInstaller: 'Installer',
    kvVenvPath: 'Venv directory',
    kvPythonExec: 'Python binary',
    kvStorageBackend: 'Config store',
    backendPostgres: 'PostgreSQL',
    backendMemory: 'Memory only',
    notInitializedPath: 'Created automatically on first package install or Initialize venv',
    customTitle: 'Custom packages',
    installLabel: 'Install Python packages',
    installPlaceholder: 'e.g. openpyxl>=3.1 beautifulsoup4',
    installAction: 'Install',
    installing: 'Installing…',
    colPackage: 'Package',
    colVersion: 'Version',
    colSummary: 'Summary',
    colActions: 'Actions',
    uninstall: 'Uninstall',
    emptyCustom: 'No custom plugin packages installed yet. T1 plugins inherit host base packages read-only.',
    mirrorTitle: 'PyPI mirrors',
    indexUrlLabel: 'Primary index URL',
    extraIndexUrlLabel: 'Extra index URL',
    indexPlaceholder: 'https://pypi.org/simple',
    extraPlaceholder: 'https://pypi.internal.example/simple',
    credentialsSaved: 'Credentials saved',
    saveMirror: 'Save mirrors',
    savingMirror: 'Saving…',
    clearMirror: 'Reset default',
    mirrorUpdatedBy: (actor, time) => `Updated by ${actor || '—'} · ${time}`,
    tabBase: (count) => `Host base (${count})`,
    tabJobs: (count) => `Jobs (${count})`,
    searchBasePlaceholder: 'Filter base packages…',
    searchBaseAria: 'Filter host base packages',
    emptyBaseMatch: 'No host base packages match your filter.',
    emptyJobs: 'No runtime dependency jobs recorded yet.',
    colAction: 'Action',
    colTargets: 'Packages',
    colStatus: 'Status',
    colActor: 'Actor',
    colTime: 'Time',
    viewLog: 'View log',
    actionInit: 'Init venv',
    actionInstall: 'Install',
    actionUninstall: 'Uninstall',
    jobRunning: 'Running',
    jobSucceeded: 'Succeeded',
    jobFailed: 'Failed',
    jobPending: 'Pending',
    confirmUninstallTitle: 'Uninstall custom package',
    confirmUninstallBody: (pkgName) =>
      `Remove ${pkgName} from the isolated plugin venv. Host base packages are untouched; T1 plugins importing it will require reinstalling it.`,
    cancel: 'Cancel',
    confirmUninstallBtn: 'Uninstall',
    uninstalling: 'Uninstalling…',
    logDialogTitle: (jobId) => `Job log · ${jobId}`,
    logEmpty: 'No output recorded.',
    close: 'Close',
    noticeInitOk: 'Isolated plugin virtual environment initialized.',
    noticeMirrorOk: 'PyPI mirror settings saved.',
    noticeInstallOk: (pkgs) => `Installed: ${pkgs.join(', ')}`,
    noticeUninstallOk: (pkgName) => `Removed: ${pkgName}`,
    customTableRegionAria: 'Custom plugin packages',
    baseTableRegionAria: 'Host base packages',
    jobsTableRegionAria: 'Runtime environment jobs',
  },
};
