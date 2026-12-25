/**
 * 插件市场页的接口层（真实 Control Plane API）。
 *
 * 请求统一经过 lib/api：自动带会话凭据、统一错误归一化（ApiError）、401 回登录页。
 * 这里只做 URL 拼装与数据钩子，不做任何本地权限/角色判定。
 * 后端契约来源：apps/server/src/wharttest_server/app.py（C10 Plugin Management API + Market），
 * 状态码与响应结构均以 curl 实测为准（2026-11-20）。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { type Language } from '../../host/i18n';
import { useTheme } from '../../host/ThemeProvider';
import { ApiError, api } from '../../lib/api';
import {
  VIEW_PARAM,
  type BatchAction,
  type BatchResult,
  type DetailBundle,
  type MarketPatch,
  type MarketPayload,
  type MarketPlugin,
  type MarketQuery,
  type PluginDetail,
  type PluginDiagnostics,
  type PluginEntitlement,
  type PluginPlacementBundle,
  type PluginSeats,
  type PluginUsage,
  type Retention,
  type RollbackResult,
  type UninstallResult,
  localizeMarketPlugin,
} from './PluginMarket.types';

const BASE = '/api/v1/plugins';
const MARKET = '/api/v1/market/plugins';
const enc = encodeURIComponent;

export const pluginMarketApi = {
  list(query: MarketQuery): Promise<MarketPayload> {
    const params = new URLSearchParams({
      view: VIEW_PARAM[query.view],
      kind: query.kind === 'all' ? 'all' : query.kind,
      sort_by: query.sortBy,
    });
    if (query.keyword.trim()) params.set('keyword', query.keyword.trim());
    return api.request<MarketPayload>(`${MARKET}?${params.toString()}`);
  },

  /**
   * 安装：目录里的条目是运营方已接入的插件。
   * 后端 POST /plugins/install 会用 stub manifest 覆盖同名定义（provides / 权限 / 贡献点
   * 全部丢失），因此安装走 enable —— enable 会登记贡献点并立即生效；
   * 装好即启用，与页面「安装并启用」交互一致。
   */
  install(item: MarketPlugin): Promise<{ pluginId: string; state: string }> {
    return api.request<{ ok: boolean; pluginId: string; state: string }>(
      `${BASE}/${enc(item.pluginId)}/enable`,
      { method: 'POST' },
    );
  },

  /**
   * 本地上传离线插件压缩包（multipart/form-data）。
   */
  installOfflineFile(
    file: File,
    options?: { pluginId?: string; version?: string },
  ): Promise<{
    ok: boolean;
    pluginId: string;
    name?: string;
    version: string;
    enabled: boolean;
    unsigned: boolean;
    upgraded?: boolean;
  }> {
    const form = new FormData();
    form.append('file', file);
    if (options?.pluginId) form.append('pluginId', options.pluginId);
    if (options?.version) form.append('version', options.version);
    return api.request(`${BASE}/install-offline`, { method: 'POST', body: form });
  },

  /**
   * 离线安装（兼容 JSON 元数据路径）。
   */
  installOffline(body: {
    filename: string;
    pluginId?: string;
    version?: string;
  }): Promise<{ ok: boolean; pluginId: string; enabled: boolean; unsigned: boolean }> {
    return api.request(`${BASE}/install-offline`, { method: 'POST', json: body });
  },

  /** 启用插件（未验签 T0 包在安装期即被拒绝，这里没有 override 分支）。 */
  enable(pluginId: string): Promise<{
    ok: boolean;
    pluginId: string;
    state: string;
    setup?: {
      pluginId?: string;
      state?: string;
      /** 进行中 / 失败的阶段（probing / installing / reloading / initializing …）。 */
      phase?: string;
      packages?: string[];
      missing?: string[];
      message?: string;
      error?: string;
      /** 失败原因的稳定错误码（如 runtime_env_timeout）；展示口径见 PluginMarket.setup。 */
      errorCode?: string;
      jobId?: string;
    };
  }> {
    return api.request(`${BASE}/${enc(pluginId)}/enable`, { method: 'POST' });
  },

  disable(pluginId: string): Promise<{ ok: boolean; pluginId: string; state: string }> {
    return api.request(`${BASE}/${enc(pluginId)}/disable`, { method: 'POST' });
  },

  rollback(pluginId: string, targetVersion: string): Promise<RollbackResult> {
    return api.request<RollbackResult>(`${BASE}/${enc(pluginId)}/rollback`, {
      method: 'POST',
      json: { targetVersion },
    });
  },

  async exportZip(pluginId: string, fallbackFilename?: string): Promise<void> {
    const response = await api.fetch(`${BASE}/${enc(pluginId)}/export`, { method: 'GET' });
    if (!response.ok) {
      throw new ApiError(`HTTP ${response.status}`, response.status, null);
    }
    const blob = await response.blob();
    const disposition = response.headers.get('content-disposition') || '';
    const match = disposition.match(/filename="([^"]+)"/);
    const filename = match?.[1] || fallbackFilename || `${pluginId}.zip`;
    const url = URL.createObjectURL(blob);
    try {
      const link = document.createElement('a');
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
    } finally {
      URL.revokeObjectURL(url);
    }
  },

  uninstall(pluginId: string, retention: Retention): Promise<UninstallResult> {
    return api.request<UninstallResult>(`${BASE}/${enc(pluginId)}/uninstall`, {
      method: 'POST',
      json: { retention },
    });
  },

  /** 批量操作。 */
  batch(
    action: BatchAction,
    pluginIds: string[],
    retention: Retention = 'keep',
  ): Promise<BatchResult> {
    return api.request<BatchResult>(`${BASE}/batch`, {
      method: 'POST',
      json: { action, pluginIds, retention },
    });
  },

  /** 详情抽屉一次拉齐：detail 必需，其余为可选（免费插件也有空壳响应，失败不影响抽屉）。 */
  async detailBundle(item: MarketPlugin): Promise<DetailBundle> {
    const pid = enc(item.pluginId || item.marketId);
    const [detail, diagnostics, entitlement, seats, usage, placement] = await Promise.all([
      api.request<PluginDetail>(`${BASE}/${pid}/detail`),
      api.request<PluginDiagnostics>(`${BASE}/${pid}/diagnostics`).catch(() => null),
      api.request<PluginEntitlement>(`${BASE}/${pid}/entitlement`).catch(() => null),
      api.request<PluginSeats>(`${BASE}/${pid}/seats`).catch(() => null),
      api.request<PluginUsage>(`${BASE}/${pid}/usage`).catch(() => null),
      api.request<PluginPlacementBundle>(`${BASE}/${pid}/placement`).catch(() => null),
    ]);
    return { detail, diagnostics, entitlement, seats, usage, placement };
  },
};

const ERROR_CODE_TEXT: Record<string, { zh: string; en: string }> = {
  offline_package_missing_manifest: {
    zh: '压缩包缺少清单文件 wharttest.plugin.yaml',
    en: 'Archive is missing wharttest.plugin.yaml',
  },
  offline_package_invalid_manifest: {
    zh: '插件清单格式或契约校验失败',
    en: 'Invalid plugin manifest schema',
  },
  offline_package_incompatible_sdk: {
    zh: 'T2 插件需声明 client.sdk: "^2.0"（桥接协议 v2），请升级插件包后重新上传',
    en: 'T2 iframe plugin must declare client.sdk "^2.0" (bridge protocol v2). Upgrade the package and retry.',
  },
  offline_package_unsafe_archive: {
    zh: '压缩包包含路径穿越或符号链接，已被安全拦截',
    en: 'Archive blocked by safety checks (path traversal or symlink)',
  },
  offline_package_corrupt_archive: {
    zh: '无法解析压缩包内容，请检查文件是否完整',
    en: 'Unable to read archive; file appears corrupted',
  },
  source_in_t0_forbidden: {
    zh: 'T0 信任域禁止加载源码插件（需使用 T1 或 T2）',
    en: 'Source plugins are forbidden in T0 (requires tier T1 or T2)',
  },
  binary_contains_source: {
    zh: '二进制包检测到源码文件，未通过安全门禁',
    en: 'Binary wheel contains .py source files and was rejected',
  },
  core_install_forbidden: {
    zh: '禁止安装或覆盖核心服务插件',
    en: 'Installing or replacing core plugins is forbidden',
  },
  builtin_plugin_protected: {
    zh: '内置核心插件受保护，不允许覆盖安装',
    en: 'Built-in core plugin cannot be overwritten',
  },
  plugin_has_dependents: {
    zh: '仍有其他活跃插件依赖该插件，请先停用依赖方',
    en: 'Another active plugin depends on this plugin',
  },
  plugin_snapshot_not_found: {
    zh: '未找到目标版本的本地快照',
    en: 'Target version snapshot not found on disk',
  },
  plugin_route_permission_undeclared: {
    zh: '插件 HTTP 路由未声明权限：请在 wharttest.plugin.yaml 的 permissions 或 http.route 声明权限，或联系运维设置 WHARTTEST_PLUGIN_ROUTE_FALLBACK_PERMISSION',
    en: 'Plugin HTTP route declares no permissions. Declare permissions in wharttest.plugin.yaml / http.route or set WHARTTEST_PLUGIN_ROUTE_FALLBACK_PERMISSION.',
  },
  plugin_verify_failed: {
    zh: '本地插件包完整性校验或签名复验失败，请检查文件或重新上传合规包后启用',
    en: 'Local plugin verification failed; restore or re-upload a valid package before enabling.',
  },
  unsigned_t0_forbidden: {
    zh: 'T0 信任域仅允许已签名认证的二进制插件包',
    en: 'Unsigned T0 packages are forbidden; T0 requires a trusted Ed25519 signature.',
  },
  offline_package_too_large: {
    zh: '插件压缩包超出最大体积限制（50 MB）',
    en: 'Plugin archive exceeds the maximum size limit (50 MB).',
  },
  offline_package_invalid_signature: {
    zh: '插件包签名校验失败，文件可能已被篡改或公钥不受信任',
    en: 'Plugin package signature verification failed.',
  },
  offline_package_manifest_mismatch: {
    zh: '指定插件 ID 或版本号与包内清单不一致',
    en: 'Specified plugin ID or version does not match the archive manifest.',
  },
  offline_package_name_invalid: {
    zh: '离线安装包文件名不合法，不能包含路径',
    en: 'Invalid package filename.',
  },
  offline_package_suspicious_compression: {
    zh: '插件包压缩比异常，疑似解压炸弹，已被安全拒绝',
    en: 'Archive rejected due to suspicious compression ratio.',
  },
  offline_package_unsupported_format: {
    zh: '不支持的压缩包格式，仅支持 .whl / .tar.gz / .tgz / .zip',
    en: 'Unsupported archive format; use .whl, .tar.gz, .tgz, or .zip.',
  },
  offline_package_plugin_id_invalid: {
    zh: '插件 ID 格式不合法，需使用反向域名（例如 com.customer.scanner）',
    en: 'Invalid plugin ID; reverse-domain format is required (e.g. com.customer.scanner).',
  },
  offline_package_version_invalid: {
    zh: '插件版本号格式不合法',
    en: 'Invalid plugin version format.',
  },
  plugin_activation_failed: {
    zh: '插件激活失败，已自动回滚为停用状态',
    en: 'Plugin activation failed; changes were rolled back.',
  },
  plugin_not_loaded: {
    zh: '插件尚未装载或磁盘快照不可用',
    en: 'Plugin is not loaded or its disk snapshot is unavailable.',
  },
  plugin_install_busy: {
    zh: '同一插件正在执行其他安装或变更操作，请稍后重试',
    en: 'Another install or lifecycle operation is in progress for this plugin.',
  },
  plugin_upgrade_requires_package: {
    zh: '本地安装包仅支持通过上传新版本压缩包完成升级',
    en: 'Local packages can only be upgraded by uploading a new package archive.',
  },
  plugin_rollback_version_untrusted: {
    zh: '目标历史版本缺少可信安装记录或未通过复验，无法回滚',
    en: 'Target snapshot failed verification or lacks a trusted install record.',
  },
  plugin_already_installed: {
    zh: '该插件已安装，请使用升级或上传新版本压缩包',
    en: 'Plugin is already installed; upload a new package to upgrade.',
  },
  core_disable_forbidden: {
    zh: '核心基础服务插件不允许停用',
    en: 'Core platform plugins cannot be disabled.',
  },
  plugin_interop_not_declared: {
    zh: '调用方清单未声明该跨插件开放接口或缺少精确桥接方法白名单',
    en: 'Caller manifest did not declare this exposed API or exact bridge allowlist entry.',
  },
  plugin_interop_mode_mismatch: {
    zh: '消费方声明的读写模式与目标开放接口不匹配',
    en: 'Declared consume mode does not match the target exposed API mode.',
  },
  plugin_interop_target_unavailable: {
    zh: '目标插件未安装、已停用或在当前项目未开启',
    en: 'Target plugin is not installed, disabled, or not enabled in this project.',
  },
};

/** 统一把异常翻译成双语提示（错误码/HTTP 状态由 ApiError 提供）。 */
export function describeError(err: unknown, language: Language = 'zh'): string {
  const isEn = language === 'en';
  if (err instanceof ApiError) {
    if (err.code && ERROR_CODE_TEXT[err.code]) {
      return isEn ? ERROR_CODE_TEXT[err.code].en : ERROR_CODE_TEXT[err.code].zh;
    }
    if (err.status === 403) {
      return isEn ? 'Permission denied. Ask an administrator for the required permission.' : '当前账号没有该操作的权限，请联系管理员。';
    }
    if (err.status === 404) return isEn ? 'Plugin not found or already removed.' : '插件不存在或已被移除。';
    if (err.status >= 500) {
      return isEn ? `Server error (HTTP ${err.status}). Please retry later.` : `服务端异常（HTTP ${err.status}），请稍后重试。`;
    }
    return isEn ? `Request failed (${err.code || `HTTP ${err.status}`})` : err.message || `请求失败（HTTP ${err.status}）`;
  }
  if (err instanceof Error) return isEn ? 'Operation failed. Please check inputs and retry.' : err.message;
  return isEn ? 'Request failed. Please retry.' : '请求失败，请稍后重试。';
}

export function useDebouncedValue<T>(value: T, delay = 280): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value), delay);
    return () => window.clearTimeout(timer);
  }, [value, delay]);
  return debounced;
}

/**
 * 列表数据钩子：服务端筛选（view / kind / keyword / sort），并叠加上一次写操作的目录补丁。
 * 补丁只在「服务端版本仍等于操作前版本」时生效，服务端回写后自动失效。
 */
export function useMarketList(query: MarketQuery) {
  const { language } = useTheme();
  const { view, kind, keyword, sortBy } = query;
  const [data, setData] = useState<MarketPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [patches, setPatches] = useState<Record<string, MarketPatch>>({});
  const seq = useRef(0);

  const reload = useCallback(async (): Promise<MarketPayload | null> => {
    const ticket = ++seq.current;
    setLoading(true);
    setError(null);
    try {
      const payload = await pluginMarketApi.list({ view, kind, keyword, sortBy });
      if (ticket !== seq.current) return null;
      setData(payload);
      return payload;
    } catch (err) {
      if (ticket === seq.current) setError(describeError(err, language));
      return null;
    } finally {
      if (ticket === seq.current) setLoading(false);
    }
  }, [view, kind, keyword, sortBy, language]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const items = useMemo(() => {
    const list = (data?.items ?? []).map((item) => localizeMarketPlugin(item, language));
    if (Object.keys(patches).length === 0) return list;
    return list.map((item) => {
      const patch = patches[item.pluginId];
      if (!patch || item.version !== patch.fromVersion) return item;
      return {
        ...item,
        version: patch.version ?? item.version,
        latest: patch.latest ?? item.latest,
        status: patch.status ?? item.status,
        statusLabel: patch.statusLabel ?? item.statusLabel,
        installed: patch.installed ?? item.installed,
        enabled: patch.enabled ?? item.enabled,
      };
    });
  }, [data, patches, language]);

  const patch = useCallback((pluginId: string, next: MarketPatch) => {
    setPatches((prev) => ({ ...prev, [pluginId]: next }));
  }, []);

  const clearPatch = useCallback((pluginId: string) => {
    setPatches((prev) => {
      if (!(pluginId in prev)) return prev;
      const next = { ...prev };
      delete next[pluginId];
      return next;
    });
  }, []);

  return { data, items, loading, error, reload, patch, clearPatch, patches };
}
