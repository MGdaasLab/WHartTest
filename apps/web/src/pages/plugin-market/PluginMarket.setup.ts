/**
 * 插件依赖准备（setup）状态的展示口径（WHTEST-904）。
 *
 * 服务端的 `GET /api/v1/plugins/{id}/setup-status` 与 `POST …/setup-retry` 给的是稳定字段
 * （state / phase / errorCode / missing / jobId）加一句中文的 message / error。这里把它归一成
 * 「原因 → 中英文案 + 下一步」，几处共用同一份，不各写一套：
 * - 插件市场页启用后的提示；
 * - T2 桥 `host.plugin.setup` / `host.plugin.retrySetup` 的应答：插件页面拿到的 message / error
 *   已按宿主当前语言本地化，服务端原句留在 messageDetail / errorDetail；
 * - 桥等这两个请求受理的上限与到点文案。
 *
 * 零依赖：`apps/web/tests/pluginMarketSetup.test.ts` 用 node --test 直接执行。
 */

export type PluginSetupLanguage = 'zh' | 'en';

/** 服务端 setup 状态里参与展示的字段；其余字段不参与归一。 */
export interface PluginSetupStatus {
  pluginId?: string;
  state?: string;
  phase?: string;
  missing?: unknown;
  message?: string;
  error?: string;
  errorCode?: string;
  jobId?: string;
}

/**
 * - idle / ready：没有要说的；
 * - probing / installing / reloading / initializing：进行中（state 是 installing 或 initializing）；
 * - missing：清单声明的依赖探测不到（idle / skipped，或就绪后被移除）；skipped：自动准备未开启；
 * - timeout / install_failed / init_failed / busy / failed：准备失败的原因（state 是 failed）。
 */
export type PluginSetupReason =
  | 'idle'
  | 'ready'
  | 'probing'
  | 'installing'
  | 'reloading'
  | 'initializing'
  | 'missing'
  | 'skipped'
  | 'timeout'
  | 'install_failed'
  | 'init_failed'
  | 'busy'
  | 'failed';

const FAILURE_CODES: Readonly<Record<string, PluginSetupReason>> = {
  runtime_env_timeout: 'timeout',
  runtime_env_install_failed: 'install_failed',
  runtime_env_init_failed: 'init_failed',
  runtime_env_busy: 'busy',
};

/** 还没下发 errorCode 的服务端：按它自己的失败句兜底归类。 */
const FAILURE_TEXTS: ReadonlyArray<readonly [RegExp, PluginSetupReason]> = [
  [/超时/u, 'timeout'],
  [/安装依赖(?:失败|异常)/u, 'install_failed'],
  [/虚拟环境失败/u, 'init_failed'],
  [/环境依赖变更任务正在执行/u, 'busy'],
];

function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function missingPackages(status: PluginSetupStatus): string[] {
  const raw = status.missing;
  if (!Array.isArray(raw)) return [];
  return raw.filter((item): item is string => typeof item === 'string' && item.trim() !== '');
}

export function classifyPluginSetup(status: PluginSetupStatus | null | undefined): PluginSetupReason {
  if (!status || typeof status !== 'object') return 'idle';
  const state = text(status.state) || 'idle';
  // 进行中优先于「缺依赖」：安装任务跑着的时候 missing 就是它正在装的那几个包。
  if (state === 'installing') {
    const phase = text(status.phase);
    return phase === 'probing' ? 'probing' : phase === 'reloading' ? 'reloading' : 'installing';
  }
  if (state === 'initializing') return 'initializing';
  if (state === 'failed') {
    const code = text(status.errorCode);
    if (code && Object.hasOwn(FAILURE_CODES, code)) return FAILURE_CODES[code] ?? 'failed';
    const error = text(status.error);
    for (const [pattern, reason] of FAILURE_TEXTS) {
      if (pattern.test(error)) return reason;
    }
    return 'failed';
  }
  if (missingPackages(status).length > 0) return 'missing';
  if (state === 'skipped') return 'skipped';
  if (state === 'ready') return 'ready';
  return 'idle';
}

export interface PluginSetupCopy {
  title: string;
  /** 下一步；进行中没有。 */
  hint: string;
}

export function pluginSetupCopy(
  reason: PluginSetupReason,
  language: PluginSetupLanguage,
  options: { packages?: readonly string[]; detail?: string } = {},
): PluginSetupCopy | null {
  const list = (options.packages ?? []).join(', ');
  const detail = (options.detail ?? '').trim();
  if (language === 'en') {
    switch (reason) {
      case 'probing':
        return {
          title: 'Checking runtime dependencies; missing packages will be installed automatically…',
          hint: '',
        };
      case 'installing':
        return {
          title: list
            ? `Installing runtime dependencies: ${list}`
            : 'Installing runtime dependencies in the background…',
          hint: '',
        };
      case 'reloading':
        return { title: 'Dependencies installed; restarting the plugin worker…', hint: '' };
      case 'initializing':
        return { title: 'Initializing plugin resources and models…', hint: '' };
      case 'missing':
        return {
          title: `Runtime dependencies not detected: ${list}`,
          hint: 'Click “Retry setup” to install them automatically; on a restricted network, configure a mirror under Settings → Runtime first.',
        };
      case 'skipped':
        return {
          title: 'Automatic setup is off, so plugin resources and models are not initialized yet',
          hint: 'Click “Retry setup” to run it now.',
        };
      case 'timeout':
        return {
          title: 'Runtime dependency install timed out and was aborted',
          hint: 'Retry the install. On a slow network or for large packages (e.g. sherpa-onnx), ask an admin to raise WHARTTEST_PLUGIN_DEP_INSTALL_TIMEOUT_SECONDS and retry; the job log is under Settings → Runtime.',
        };
      case 'install_failed':
        return {
          title: 'Runtime dependency install failed',
          hint: 'Check the network or switch the mirror under Settings → Runtime, then retry; the job log there has the details.',
        };
      case 'init_failed':
        return {
          title: 'The plugin runtime environment failed to initialize',
          hint: 'Check free disk space and that the Python interpreter is available; the job log is under Settings → Runtime.',
        };
      case 'busy':
        return {
          title: 'Another runtime deps job is still running',
          hint: 'Wait for it to finish, then click “Retry setup”.',
        };
      case 'failed':
        return {
          title: detail ? `Runtime dependency setup failed: ${detail}` : 'Runtime dependency setup failed',
          hint: 'Retry the install; if it keeps failing, check the job log under Settings → Runtime.',
        };
      default:
        return null;
    }
  }
  switch (reason) {
    case 'probing':
      return { title: '正在检查运行依赖，缺失的包会自动安装…', hint: '' };
    case 'installing':
      return {
        title: list ? `正在安装运行依赖：${list}` : '正在后台安装运行依赖…',
        hint: '',
      };
    case 'reloading':
      return { title: '依赖安装完成，正在重启插件工作进程…', hint: '' };
    case 'initializing':
      return { title: '正在初始化插件资源与模型…', hint: '' };
    case 'missing':
      return {
        title: `未检测到运行依赖：${list}`,
        hint: '点「重试安装」自动安装；网络受限时先到「系统 → 环境依赖」配置镜像源。',
      };
    case 'skipped':
      return {
        title: '自动准备未开启，插件资源与模型尚未初始化',
        hint: '点「重试安装」确认执行。',
      };
    case 'timeout':
      return {
        title: '运行依赖安装超时，已中止',
        hint: '可重试安装；网络慢或依赖包较大（如 sherpa-onnx）时，请管理员调大 WHARTTEST_PLUGIN_DEP_INSTALL_TIMEOUT_SECONDS 后重试，任务日志见「系统 → 环境依赖」。',
      };
    case 'install_failed':
      return {
        title: '运行依赖安装失败',
        hint: '检查网络，或到「系统 → 环境依赖」更换镜像源后重试，具体原因见那里的任务日志。',
      };
    case 'init_failed':
      return {
        title: '插件运行环境初始化失败',
        hint: '检查磁盘空间与 Python 解释器是否可用，任务日志见「系统 → 环境依赖」。',
      };
    case 'busy':
      return {
        title: '已有环境依赖任务正在执行',
        hint: '等它完成后再点「重试安装」。',
      };
    case 'failed':
      return {
        title: detail ? `运行依赖准备失败：${detail}` : '运行依赖准备失败',
        hint: '可重试安装；仍失败请查看「系统 → 环境依赖」里的任务日志。',
      };
    default:
      return null;
  }
}

function joinCopy(copy: PluginSetupCopy, language: PluginSetupLanguage): string {
  if (!copy.hint) return copy.title;
  return language === 'en' ? `${copy.title}. ${copy.hint}` : `${copy.title}。${copy.hint}`;
}

export interface LocalizedPluginSetup extends PluginSetupStatus {
  reason: PluginSetupReason;
  /** 下一步；进行中为空串。 */
  hint: string;
  /** 服务端原句；message / error 已被本地化文案替换时保留在这里。 */
  messageDetail?: string;
  errorDetail?: string;
}

/**
 * 给插件页面的状态：原字段原样保留，另加 reason / hint；能归因时 message（进行中、缺依赖）或
 * error（失败）换成当前语言的「结论 + 下一步」，服务端原句留在 *Detail。归不了因的不动。
 */
export function localizePluginSetup(
  status: PluginSetupStatus | null | undefined,
  language: PluginSetupLanguage,
): LocalizedPluginSetup | null | undefined {
  if (!status || typeof status !== 'object') return status;
  const reason = classifyPluginSetup(status);
  const copy = pluginSetupCopy(reason, language, {
    packages: missingPackages(status),
    detail: text(status.error),
  });
  if (!copy) return { ...status, reason, hint: '' };
  const sentence = joinCopy(copy, language);
  if (reason === 'timeout' || reason === 'install_failed' || reason === 'init_failed' || reason === 'busy' || reason === 'failed') {
    return { ...status, reason, hint: copy.hint, error: sentence, errorDetail: status.error ?? '' };
  }
  return { ...status, reason, hint: copy.hint, message: sentence, messageDetail: status.message ?? '' };
}

export interface PluginSetupOutcome {
  /** provisioning = 后台进行中；ok = 无需处理；issue = 需要用户处理（缺依赖 / 失败）。 */
  kind: 'provisioning' | 'ok' | 'issue';
  tone: 'info' | 'success' | 'warning' | 'error';
  title: string;
  hint: string;
}

/** 市场页启用后的提示口径：按原因决定语气与正文。 */
export function pluginSetupOutcome(
  status: PluginSetupStatus | null | undefined,
  language: PluginSetupLanguage,
): PluginSetupOutcome {
  const reason = classifyPluginSetup(status);
  const copy =
    pluginSetupCopy(reason, language, {
      packages: missingPackages(status ?? {}),
      detail: text(status?.error),
    }) ?? { title: '', hint: '' };
  if (reason === 'probing' || reason === 'installing' || reason === 'reloading' || reason === 'initializing') {
    return { kind: 'provisioning', tone: 'info', title: copy.title, hint: '' };
  }
  if (reason === 'missing' || reason === 'skipped' || reason === 'busy') {
    return { kind: 'issue', tone: 'warning', title: copy.title, hint: copy.hint };
  }
  if (reason === 'timeout' || reason === 'install_failed' || reason === 'init_failed' || reason === 'failed') {
    return { kind: 'issue', tone: 'error', title: copy.title, hint: copy.hint };
  }
  return { kind: 'ok', tone: 'success', title: '', hint: '' };
}

/**
 * 桥等 setup-retry / setup-status 受理的上限。修复后 setup-retry 只等锁、不等依赖探测，正常
 * 不到一秒就回；到点说明服务端确实没来得及受理，回一句带下一步的话，比插件页面自己的
 * 「RPC timeout」更有用，也不让这次 RPC 一直挂着。取 12 秒：早于插件 SDK 默认的 15 秒请求
 * 超时，插件页面看到的是这句文案而不是超时。
 */
export const PLUGIN_SETUP_RPC_TIMEOUT_MS = 12_000;

export interface PluginSetupDeadline {
  signal: AbortSignal;
  expired(): boolean;
  dispose(): void;
}

export function createPluginSetupDeadline(timeoutMs: number = PLUGIN_SETUP_RPC_TIMEOUT_MS): PluginSetupDeadline {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  return {
    signal: controller.signal,
    expired: () => controller.signal.aborted,
    dispose: () => clearTimeout(timer),
  };
}

export function pluginSetupRpcTimeoutMessage(method: string, language: PluginSetupLanguage): string {
  const retry = method === 'host.plugin.retrySetup';
  if (language === 'en') {
    return retry
      ? 'The server did not acknowledge the dependency setup request in time; the install may still be running in the background. Refresh later to check its status.'
      : 'The server did not return the dependency setup status in time. Please try again later.';
  }
  return retry
    ? '服务端未及时受理依赖准备请求，安装可能仍在后台进行；请稍后刷新查看状态。'
    : '服务端未及时返回依赖准备状态，请稍后重试。';
}
