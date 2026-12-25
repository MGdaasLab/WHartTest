import type { Language } from '../../host/i18n';
import type {
  BatchAction,
  KindFilter,
  MarketView,
  PluginStatusCode,
  Retention,
  SortBy,
} from './PluginMarket.types';

export interface PluginMarketDictionary {
  pageTitle: string;
  refresh: string;
  refreshing: string;
  installFromFile: string;
  bulkManage: string;
  views: Record<MarketView, string>;
  selectAll: string;
  searchPlaceholder: string;
  searchAria: string;
  loadingText: string;
  sortAria: string;
  sortOptions: Record<SortBy, string>;
  kindAria: string;
  kinds: Record<KindFilter, string>;
  batchAria: string;
  batchSelected: (count: number) => string;
  batchEnable: string;
  batchDisable: string;
  batchUninstall: string;
  batchClear: string;
  noRating: string;
  installsCount: (formatted: string) => string;
  latestPrefix: (ver: string) => string;
  installBtn: string;
  incompatible: string;
  enableAria: (name: string) => string;
  disableAria: (name: string) => string;
  selectAria: (name: string) => string;
  viewDetailAria: (name: string) => string;
  kindNames: { functional: string; integration: string };
  trustNames: { T0: string; T1: string; T2: string };
  bundledBadge: string;
  statusNames: Record<PluginStatusCode, string>;
  empty: {
    updatesTitle: string;
    updatesDesc: string;
    installedTitle: string;
    installedDesc: string;
    marketTitle: string;
    marketDesc: string;
    filteredTitle: string;
    filteredDesc: string;
    clearFilters: string;
  };
  errorLoadTitle: string;
  retry: string;
  close: string;
  cancel: string;
  dialogs: {
    installTitle: (name: string) => string;
    installAgree: string;
    installSubmit: string;
    installing: string;
    installVersion: string;
    versionCatalogNote: (ver: string) => string;
    trustLevel: string;
    officialSigned: string;
    thirdParty: string;
    contributions: string;
    noDependents: string;
    rollbackTitle: (name: string) => string;
    rollbackSubmit: (ver: string) => string;
    rollingBack: string;
    rollbackWarn: string;
    rollbackAgree: (ver: string) => string;
    offlineTitle: string;
    offlineDropHint: string;
    offlineChooseFile: string;
    offlineNoFile: string;
    offlineBadFormat: string;
    offlineTooLarge: string;
    offlineBadVersion: string;
    offlinePluginIdOpt: string;
    offlinePluginIdPlaceholder: string;
    offlineVersionOpt: string;
    offlineVersionPlaceholder: string;
    offlineAutoEnable: string;
    offlineInstallSubmit: string;
    uninstallTitle: (name: string) => string;
    uninstallSubmit: string;
    uninstalling: string;
    uninstallWarn: (count: number) => string;
    retentionLabel: string;
    retentionTitles: Record<Retention, string>;
    retentionDescriptions: Record<Retention, string>;
    uninstallAgree: string;
    disableTitle: (name: string) => string;
    disableSubmit: string;
    disabling: string;
    disableWarn: (count: number) => string;
    disableAgree: string;
    interopConsumersHeading: string;
    interopConsumerRequired: string;
    interopConsumerOptional: string;
    interopConsumerEnabled: string;
    interopConsumerDisabled: string;
    batchProcessing: string;
    batchLabels: Record<BatchAction, string>;
    batchUninstallWarn: string;
    batchAgree: (actionLabel: string, count: number) => string;
  };
  drawer: {
    detailAria: (name: string) => string;
    tabsAria: string;
    tabs: { overview: string; versions: string; permissions: string; apis: string; deps: string };
    openPage: string;
    installAndEnable: string;
    loadFailed: string;
    summary: string;
    contributions: string;
    noContributions: string;
    basicInfo: string;
    packageId: string;
    pluginId: string;
    type: string;
    distribution: string;
    binaryDist: string;
    sourceDist: string;
    signature: string;
    unsignedSig: string;
    verifiedSig: string;
    localPackageLabel: string;
    bundledOriginLabel: string;
    dataClass: string;
    moduleEntry: string;
    noEntry: string;
    coreProtectedNote: string;
    bundledProtectedNote: string;
    uninstallTitle: string;
    uninstallBtn: string;
    footManageHint: string;
    footReadonlyHint: string;
    enableBtn: string;
    disableBtn: string;
  };
  panes: {
    versionTitle: string;
    currentVersionMeta: (count: number) => string;
    currentTag: string;
    snapshotMeta: string;
    rollbackBtn: string;
    compatibility: string;
    kernel: string;
    protocol: string;
    python: string;
    licenseAndSeats: string;
    license: string;
    communityFree: string;
    status: string;
    sku: string;
    seatMode: string;
    readOnly: string;
    yes: string;
    no: string;
    upgradeAllowed: string;
    allowed: string;
    maintenanceExpired: string;
    gracePeriod: string;
    days: (n: number) => string;
    features: string;
    noLicenseInfo: string;
    seatsAssigned: (used: number, total: number) => string;
    noSeatsAssigned: string;
    recentUsage: string;
    noUsageEvents: string;
    rbacPerms: string;
    noRbacPerms: string;
    routePermMissingWarn: string;
    capabilities: string;
    noCapabilities: string;
    dataSharingNote: string;
    networkQuotas: string;
    networkPolicy: string;
    serviceDeps: string;
    injectDeps: string;
    provideServices: string;
    none: string;
    referencedObjects: string;
    diagnostics: string;
    runState: string;
    compatStatus: string;
    compatPass: string;
    compatFail: string;
    missingServices: string;
    missingExports: string;
    serviceProviders: string;
    diagnosticReason: string;
    unknown: string;
  };
  interop: {
    exportsSection: string;
    consumesSection: string;
    consumersSection: string;
    filterAll: string;
    filterData: string;
    filterAction: string;
    noExports: string;
    noFilteredExports: string;
    noConsumes: string;
    noConsumers: string;
    kindDataRead: string;
    kindActionRead: string;
    kindActionWrite: string;
    scopeProject: string;
    scopePlatform: string;
    deprecatedBadge: string;
    inputParams: string;
    outputFields: string;
    noParams: string;
    colField: string;
    colType: string;
    colRequired: string;
    colDesc: string;
    requiredYes: string;
    requiredOptional: string;
    anyOfHint: (groups: string[]) => string;
    snippetTitle: string;
    copySnippet: string;
    copied: string;
    copyFailed: string;
    copyAria: (name: string) => string;
    consumeRequired: string;
    consumeOptional: string;
    modeRead: string;
    modeWrite: string;
    statusLabels: Record<'available' | 'not_installed' | 'disabled' | 'export_missing' | 'mode_mismatch', string>;
    consumerEnabled: string;
    consumerDisabled: string;
  };
  toasts: {
    enabled: (name: string) => string;
    enabledWithSetup: (name: string) => string;
    /** WHTEST-904：已启用但运行依赖未就绪（缺失 / 失败）；title / hint 取自 PluginMarket.setup。 */
    enabledSetupIssue: (name: string, title: string, hint: string) => string;
    disabled: (name: string) => string;
    installed: (name: string, ver: string) => string;
    rolledBack: (name: string, ver: string) => string;
    uninstalled: (name: string) => string;
    offlineInstalledEnabled: (id: string, ver: string) => string;
    offlineInstalledWithSetup: (id: string, ver: string) => string;
    /** WHTEST-904：离线安装并启用后运行依赖未就绪（缺失 / 失败）。 */
    offlineInstalledSetupIssue: (id: string, ver: string, title: string, hint: string) => string;
    offlineInstalledDisabled: (id: string, ver: string) => string;
    batchDone: (action: BatchAction, count: number) => string;
    batchPartial: (
      action: BatchAction,
      okCount: number,
      failedCount: number,
      firstReason?: string,
    ) => string;
    noneSelectedUninstallable: string;
    noneSelectedInstalled: string;
  };
}

export const PLUGIN_MARKET_I18N: Record<Language, PluginMarketDictionary> = {
  zh: {
    pageTitle: '插件市场',
    refresh: '刷新',
  refreshing: '刷新中…',
    installFromFile: '从文件安装',
    bulkManage: '批量处理',
    views: { market: '全部', installed: '已安装', updates: '可更新' },
    selectAll: '全选当前',
    searchPlaceholder: '搜索插件名称、ID 或能力',
    searchAria: '搜索插件',
    loadingText: '加载中…',
    sortAria: '插件排序',
    sortOptions: { recommend: '默认排序', installs: '安装量优先', rating: '评分优先' },
    kindAria: '插件分类',
    kinds: { all: '全部', functional: '功能模块', integration: '集成连接器' },
    batchAria: '批量操作',
    batchSelected: (count) => `已选 ${count} 个插件`,
    batchEnable: '批量启用',
    batchDisable: '批量停用',
    batchUninstall: '批量卸载',
    batchClear: '清空选择',
    noRating: '暂无评分',
    installsCount: (formatted) => `${formatted} 安装`,
    latestPrefix: (ver) => `v${ver}`,
    installBtn: '安装',
    incompatible: '内核不兼容',
    enableAria: (name) => `启用 ${name}`,
    disableAria: (name) => `停用 ${name}`,
    selectAria: (name) => `选择 ${name}`,
    viewDetailAria: (name) => `查看 ${name} 详情`,
    kindNames: { functional: '功能模块', integration: '集成连接器' },
    trustNames: { T0: 'T0 内置', T1: 'T1 受管', T2: 'T2 隔离' },
    bundledBadge: '系统预置',
    statusNames: {
      installed: '已安装',
      disabled: '已停用',
      updatable: '可更新',
      not_installed: '未安装',
      pending: '待审批',
      load_failed: '装载失败',
      verify_failed: '校验未通过',
      verify_error: '校验异常',
      not_loaded: '未装载',
    },
    empty: {
      updatesTitle: '暂无可更新的插件',
      updatesDesc: '上传同插件新版本压缩包即可本地升级。',
      installedTitle: '尚未安装插件',
      installedDesc: '通过「从文件安装」上传本地插件包（.zip / .whl / .tar.gz / .tgz）。',
      marketTitle: '尚未安装本地插件',
      marketDesc: '点击「从文件安装」上传本地插件包，安装后在此管理启停、版本与卸载。',
      filteredTitle: '没有匹配的插件',
      filteredDesc: '调整搜索关键词或筛选条件后重试。',
      clearFilters: '清除筛选',
    },
    errorLoadTitle: '插件列表加载失败',
    retry: '重试',
    close: '关闭',
    cancel: '取消',
    dialogs: {
      installTitle: (name) => `安装 ${name}`,
      installAgree: '我已确认插件声明的贡献点、权限与数据处置策略',
      installSubmit: '安装并启用',
      installing: '安装中…',
      installVersion: '安装版本',
      versionCatalogNote: (ver) => `v${ver}`,
      trustLevel: '信任级别',
      officialSigned: '已签名',
      thirdParty: '本地包',
      contributions: '贡献点',
      noDependents: '没有依赖该插件的活跃组件。',
      rollbackTitle: (name) => `回滚 ${name}`,
      rollbackSubmit: (ver) => `回滚到 v${ver}`,
      rollingBack: '回滚中…',
      rollbackWarn: '回滚会将插件代码与清单恢复到所选版本快照并重启插件；数据库迁移不会回退。',
      rollbackAgree: (ver) => `确认回滚到 v${ver}`,
      offlineTitle: '从本地文件安装插件',
      offlineDropHint: '拖拽 .zip / .whl / .tar.gz / .tgz 到此处（≤ 50 MB）',
      offlineChooseFile: '选择文件',
      offlineNoFile: '尚未选择文件',
      offlineBadFormat: '仅支持包含 wharttest.plugin.yaml 的 .whl / .tar.gz / .tgz / .zip 压缩包。',
      offlineTooLarge: '文件超过 50 MB 大小限制。',
      offlineBadVersion: '版本号格式不正确（示例：1.2.3）。',
      offlinePluginIdOpt: '校验插件 ID（可选）',
      offlinePluginIdPlaceholder: '留空自动读取包内 wharttest.plugin.yaml',
      offlineVersionOpt: '校验版本（可选）',
      offlineVersionPlaceholder: '留空自动读取清单版本',
      offlineAutoEnable: '安装后立即启用（请确认插件包来源可信）',
      offlineInstallSubmit: '上传并安装',
      uninstallTitle: (name) => `卸载 ${name}`,
      uninstallSubmit: '确认卸载',
      uninstalling: '卸载中…',
      uninstallWarn: (count) => `卸载会回收该插件注册的 ${count} 个贡献点与运行时进程，核心主数据不受影响。`,
      retentionLabel: '数据保留策略',
      retentionTitles: { keep: '保留数据', export: '导出后删除', purge: '彻底删除' },
      retentionDescriptions: {
        keep: '保留数据快照，停用并保留磁盘文件以便重新启用（默认）',
        export: '导出并清理运行态数据',
        purge: '彻底清除插件数据及本地安装目录',
      },
      uninstallAgree: '我确认卸载该插件并了解影响范围',
      disableTitle: (name) => `停用 ${name}`,
      disableSubmit: '确认停用',
      disabling: '停用中…',
      disableWarn: (count) => `当前有 ${count} 个已启用插件正在消费该插件的开放接口，停用后相关联动功能将自动降级或不可用。`,
      disableAgree: '我已了解消费方影响并确认停用',
      interopConsumersHeading: '受影响的跨插件消费方',
      interopConsumerRequired: '强依赖',
      interopConsumerOptional: '可选依赖',
      interopConsumerEnabled: '已启用',
      interopConsumerDisabled: '已停用',
      batchProcessing: '处理中…',
      batchLabels: { enable: '批量启用', disable: '批量停用', uninstall: '批量卸载' },
      batchUninstallWarn: '卸载后贡献点立即回收；核心插件不允许卸载。',
      batchAgree: (actionLabel, count) => `确认${actionLabel}所选 ${count} 个插件`,
    },
    drawer: {
      detailAria: (name) => `${name} 详情`,
      tabsAria: '插件详情分栏',
      tabs: { overview: '概览', versions: '版本与许可', permissions: '权限与能力', apis: '开放接口', deps: '依赖与诊断' },
      openPage: '打开页面',
      installAndEnable: '安装并启用',
      loadFailed: '详情加载失败',
      summary: '简介',
      contributions: '贡献点',
      noContributions: '未声明贡献点',
      basicInfo: '基本信息',
      packageId: '包标识',
      pluginId: '插件 ID',
      type: '类型',
      distribution: '分发形态',
      binaryDist: '二进制',
      sourceDist: '源码',
      signature: '来源状态',
      unsignedSig: '本地未签名',
      verifiedSig: '已签名校验',
      localPackageLabel: '本地安装',
      bundledOriginLabel: '部署预置',
      dataClass: '数据分级',
      moduleEntry: '页面入口',
      noEntry: '无独立页面入口',
      coreProtectedNote: '核心基础服务由平台维护，不支持卸载。',
      bundledProtectedNote: '该插件随部署预置，支持随时启用或停用，不支持卸载。',
      uninstallTitle: '卸载插件',
      uninstallBtn: '卸载插件',
      footManageHint: '变更会即时刷新 composition 与插件运行时状态',
      footReadonlyHint: '当前为只读视图（无插件安装 / 编辑 / 卸载权限）',
      enableBtn: '启用插件',
      disableBtn: '停用插件',
    },
    panes: {
      versionTitle: '版本与快照',
      currentVersionMeta: (count) => `当前激活版本 · 本地快照 ${count} 个`,
      currentTag: '当前',
      snapshotMeta: '历史版本快照',
      rollbackBtn: '回滚到此版本',
      compatibility: '兼容性',
      kernel: '内核版本',
      protocol: '通信协议',
      python: 'Python',
      licenseAndSeats: '许可与席位',
      license: '许可',
      communityFree: '免费 / 开源',
      status: '状态',
      sku: 'SKU',
      seatMode: '席位模式',
      readOnly: '只读',
      yes: '是',
      no: '否',
      upgradeAllowed: '升级许可',
      allowed: '允许',
      maintenanceExpired: '维护期已过期',
      gracePeriod: '宽限期',
      days: (n) => `${n} 天`,
      features: '功能',
      noLicenseInfo: '未获取到许可信息',
      seatsAssigned: (used, total) => `已分配 ${used} / ${total}`,
      noSeatsAssigned: '暂未分配席位',
      recentUsage: '最近用量',
      noUsageEvents: '暂无用量事件',
      rbacPerms: 'RBAC 权限',
      noRbacPerms: '未声明 RBAC 权限',
      routePermMissingWarn: '若该插件暴露后端 HTTP 路由（/api/v1/x/<id>/*），未声明权限时默认拒绝所有调用（含管理员）。请在清单 permissions 中补齐权限，或配置环境变量 WHARTTEST_PLUGIN_ROUTE_FALLBACK_PERMISSION 过渡。',
      capabilities: '能力声明（capabilities）',
      noCapabilities: '未声明额外能力',
      dataSharingNote: '该插件声明参与跨插件数据共享（data:store:shared）：可读写 shared: 共享命名空间中的数据，与其他同样声明的插件互通；各插件私有命名空间的数据仍互相不可见。',
      networkQuotas: '网络与配额',
      networkPolicy: '网络策略',
      serviceDeps: '服务依赖',
      injectDeps: '依赖注入',
      provideServices: '提供服务',
      none: '无',
      referencedObjects: '引用对象',
      diagnostics: '运行时诊断',
      runState: '运行状态',
      compatStatus: '兼容性',
      compatPass: '通过',
      compatFail: '不兼容',
      missingServices: '缺失服务',
      missingExports: '缺失开放接口',
      serviceProviders: '服务提供者数',
      diagnosticReason: '诊断说明',
      unknown: '未知',
    },
    interop: {
      exportsSection: '对外提供的接口',
      consumesSection: '消费的外部接口',
      consumersSection: '被以下插件消费',
      filterAll: '全部',
      filterData: '数据接口',
      filterAction: '操作接口',
      noExports: '该插件未声明对外开放的数据或操作接口',
      noFilteredExports: '当前分类下暂无开放接口',
      noConsumes: '未声明消费其他插件的开放接口',
      noConsumers: '暂无已安装插件消费本插件的开放接口',
      kindDataRead: '数据 · 只读',
      kindActionRead: '操作 · 只读',
      kindActionWrite: '操作 · 写入',
      scopeProject: '项目级',
      scopePlatform: '平台级',
      deprecatedBadge: '已废弃',
      inputParams: '入参字段',
      outputFields: '返回字段',
      noParams: '无固定字段要求',
      colField: '字段',
      colType: '类型',
      colRequired: '必填',
      colDesc: '说明 / 约束',
      requiredYes: '必填',
      requiredOptional: '可选',
      anyOfHint: (groups) => `以下条件至少满足其一：${groups.join(' 或 ')}`,
      snippetTitle: '集成代码片段',
      copySnippet: '复制集成代码',
      copied: '已复制',
      copyFailed: '复制失败',
      copyAria: (name) => `复制 ${name} 集成代码`,
      consumeRequired: '强依赖',
      consumeOptional: '可选依赖',
      modeRead: '只读',
      modeWrite: '写入',
      statusLabels: {
        available: '可用',
        not_installed: '未安装',
        disabled: '已停用',
        export_missing: '接口缺失',
        mode_mismatch: '模式不匹配',
      },
      consumerEnabled: '已启用',
      consumerDisabled: '已停用',
    },
    toasts: {
      enabled: (name) => `已启用「${name}」`,
      enabledWithSetup: (name) => `已启用「${name}」，正在后台自动安装依赖与模型，稍候即可使用`,
      enabledSetupIssue: (name, title, hint) =>
        hint
          ? `已启用「${name}」，但运行依赖未就绪：${title}。${hint}`
          : `已启用「${name}」，但运行依赖未就绪：${title}`,
      disabled: (name) => `已停用「${name}」`,
      installed: (name, ver) => `已安装并启用「${name}」v${ver}`,
      rolledBack: (name, ver) => `已将「${name}」回滚到 v${ver}`,
      uninstalled: (name) => `已卸载「${name}」`,
      offlineInstalledEnabled: (id, ver) => `已安装并启用「${id}」v${ver}`,
      offlineInstalledWithSetup: (id, ver) =>
        `已安装并启用「${id}」v${ver}，正在后台自动准备依赖与模型`,
      offlineInstalledSetupIssue: (id, ver, title, hint) =>
        hint
          ? `已安装并启用「${id}」v${ver}，但运行依赖未就绪：${title}。${hint}`
          : `已安装并启用「${id}」v${ver}，但运行依赖未就绪：${title}`,
      offlineInstalledDisabled: (id, ver) => `已安装「${id}」v${ver}（默认停用，请确认来源后启用）`,
      batchDone: (action, count) => {
        const label = action === 'enable' ? '启用' : action === 'disable' ? '停用' : '卸载';
        return `已${label} ${count} 个插件`;
      },
      batchPartial: (action, okCount, failedCount, firstReason) => {
        const label = action === 'enable' ? '启用' : action === 'disable' ? '停用' : '卸载';
        const tail = firstReason ? `（${firstReason}）` : '';
        return okCount > 0
          ? `已${label} ${okCount} 个插件，${failedCount} 个失败${tail}`
          : `批量${label}失败（${failedCount} 个）${tail}`;
      },
      noneSelectedUninstallable: '所选插件中没有可卸载的插件',
      noneSelectedInstalled: '所选插件均未安装',
    },
  },
  en: {
    pageTitle: 'Marketplace',
    refresh: 'Refresh',
  refreshing: 'Refreshing…',
    installFromFile: 'Install from file',
    bulkManage: 'Batch manage',
    views: { market: 'All', installed: 'Installed', updates: 'Updatable' },
    selectAll: 'Select all',
    searchPlaceholder: 'Search plugin name, ID, or capability',
    searchAria: 'Search plugins',
    loadingText: 'Loading…',
    sortAria: 'Sort plugins',
    sortOptions: { recommend: 'Default', installs: 'Most installed', rating: 'Highest rated' },
    kindAria: 'Plugin category',
    kinds: { all: 'All', functional: 'Modules', integration: 'Integrations' },
    batchAria: 'Batch actions',
    batchSelected: (count) => `${count} selected`,
    batchEnable: 'Enable',
    batchDisable: 'Disable',
    batchUninstall: 'Uninstall',
    batchClear: 'Clear',
    noRating: 'No rating',
    installsCount: (formatted) => `${formatted} installs`,
    latestPrefix: (ver) => `v${ver}`,
    installBtn: 'Install',
    incompatible: 'Incompatible',
    enableAria: (name) => `Enable ${name}`,
    disableAria: (name) => `Disable ${name}`,
    selectAria: (name) => `Select ${name}`,
    viewDetailAria: (name) => `View details for ${name}`,
    kindNames: { functional: 'Module', integration: 'Integration' },
    trustNames: { T0: 'T0 Trusted', T1: 'T1 Managed', T2: 'T2 Sandboxed' },
    bundledBadge: 'Bundled',
    statusNames: {
      installed: 'Installed',
      disabled: 'Disabled',
      updatable: 'Updatable',
      not_installed: 'Not installed',
      pending: 'Pending',
      load_failed: 'Load failed',
      verify_failed: 'Verify failed',
      verify_error: 'Verify error',
      not_loaded: 'Not loaded',
    },
    empty: {
      updatesTitle: 'No updates available',
      updatesDesc: 'Upload a newer package archive of an existing plugin to upgrade locally.',
      installedTitle: 'No plugins installed',
      installedDesc: 'Use "Install from file" to upload a local plugin package (.zip / .whl / .tar.gz / .tgz).',
      marketTitle: 'No local plugins installed',
      marketDesc: 'Click "Install from file" to upload a local plugin package, then manage lifecycle and versions here.',
      filteredTitle: 'No matching plugins',
      filteredDesc: 'Try adjusting the search keyword or clearing active filters.',
      clearFilters: 'Clear filters',
    },
    errorLoadTitle: 'Failed to load plugins',
    retry: 'Retry',
    close: 'Close',
    cancel: 'Cancel',
    dialogs: {
      installTitle: (name) => `Install ${name}`,
      installAgree: 'I have reviewed the declared slots, permissions, and data retention policy',
      installSubmit: 'Install & enable',
      installing: 'Installing…',
      installVersion: 'Version',
      versionCatalogNote: (ver) => `v${ver}`,
      trustLevel: 'Trust tier',
      officialSigned: 'Signed',
      thirdParty: 'Local package',
      contributions: 'Contributions',
      noDependents: 'No active objects depend on this plugin.',
      rollbackTitle: (name) => `Rollback ${name}`,
      rollbackSubmit: (ver) => `Rollback to v${ver}`,
      rollingBack: 'Rolling back…',
      rollbackWarn: 'Rollback restores code and manifest to the selected snapshot; DB migrations are forward-only.',
      rollbackAgree: (ver) => `Confirm rollback to v${ver}`,
      offlineTitle: 'Install plugin from local file',
      offlineDropHint: 'Drop .zip, .whl, .tar.gz, or .tgz here (max 50 MB)',
      offlineChooseFile: 'Choose file',
      offlineNoFile: 'No file selected',
      offlineBadFormat: 'Only .whl, .tar.gz, .tgz, and .zip archives containing wharttest.plugin.yaml are supported.',
      offlineTooLarge: 'File exceeds the 50 MB limit.',
      offlineBadVersion: 'Invalid version format (expected e.g. 1.2.3).',
      offlinePluginIdOpt: 'Verify plugin ID (optional)',
      offlinePluginIdPlaceholder: 'Blank to read from wharttest.plugin.yaml',
      offlineVersionOpt: 'Verify version (optional)',
      offlineVersionPlaceholder: 'Blank to read from manifest',
      offlineAutoEnable: 'Enable immediately after install (confirm package source is trusted)',
      offlineInstallSubmit: 'Upload & install',
      uninstallTitle: (name) => `Uninstall ${name}`,
      uninstallSubmit: 'Confirm uninstall',
      uninstalling: 'Uninstalling…',
      uninstallWarn: (count) => `Uninstalling reclaims ${count} contributions and stops plugin workers. Core master data stays untouched.`,
      retentionLabel: 'Data retention policy',
      retentionTitles: { keep: 'Keep data', export: 'Export & delete', purge: 'Purge completely' },
      retentionDescriptions: {
        keep: 'Retain data and local snapshot files for re-enabling later (default)',
        export: 'Export and drop auxiliary runtime state',
        purge: 'Completely remove plugin state and local files from disk',
      },
      uninstallAgree: 'I confirm uninstalling this plugin',
      disableTitle: (name) => `Disable ${name}`,
      disableSubmit: 'Confirm disable',
      disabling: 'Disabling…',
      disableWarn: (count) =>
        `${count} active plugin(s) consume exposed APIs from this plugin. Disabling it will degrade or disable those integrations.`,
      disableAgree: 'I understand the consumer impact and confirm disabling',
      interopConsumersHeading: 'Affected plugin consumers',
      interopConsumerRequired: 'Required',
      interopConsumerOptional: 'Optional',
      interopConsumerEnabled: 'Enabled',
      interopConsumerDisabled: 'Disabled',
      batchProcessing: 'Processing…',
      batchLabels: { enable: 'Enable selected', disable: 'Disable selected', uninstall: 'Uninstall selected' },
      batchUninstallWarn: 'Contributions are reclaimed; core plugins cannot be uninstalled.',
      batchAgree: (actionLabel, count) => `Confirm "${actionLabel}" for ${count} plugins`,
    },
    drawer: {
      detailAria: (name) => `${name} details`,
      tabsAria: 'Plugin detail sections',
      tabs: { overview: 'Overview', versions: 'Versions', permissions: 'Permissions', apis: 'APIs', deps: 'Dependencies' },
      openPage: 'Open page',
      installAndEnable: 'Install & enable',
      loadFailed: 'Failed to load details',
      summary: 'Summary',
      contributions: 'Contributions',
      noContributions: 'None declared',
      basicInfo: 'Basic info',
      packageId: 'Package',
      pluginId: 'Plugin ID',
      type: 'Type',
      distribution: 'Distribution',
      binaryDist: 'Binary',
      sourceDist: 'Source',
      signature: 'Origin',
      unsignedSig: 'Local unsigned',
      verifiedSig: 'Signature verified',
      localPackageLabel: 'Local package',
      bundledOriginLabel: 'Pre-installed',
      dataClass: 'Data class',
      moduleEntry: 'Page route',
      noEntry: 'No standalone page route',
      coreProtectedNote: 'Core platform services cannot be uninstalled.',
      bundledProtectedNote:
        'Pre-installed with this deployment. You can enable or disable it anytime, but it cannot be uninstalled.',
      uninstallTitle: 'Uninstall plugin',
      uninstallBtn: 'Uninstall',
      footManageHint: 'Changes immediately refresh composition and runtime state',
      footReadonlyHint: 'Read-only view (no permission to install, edit, or uninstall plugins)',
      enableBtn: 'Enable',
      disableBtn: 'Disable',
    },
    panes: {
      versionTitle: 'Versions & snapshots',
      currentVersionMeta: (count) => `Active version · ${count} local snapshot(s)`,
      currentTag: 'Current',
      snapshotMeta: 'Snapshot',
      rollbackBtn: 'Rollback',
      compatibility: 'Compatibility',
      kernel: 'Kernel',
      protocol: 'Protocol',
      python: 'Python',
      licenseAndSeats: 'License & seats',
      license: 'License',
      communityFree: 'Free / Open',
      status: 'State',
      sku: 'SKU',
      seatMode: 'Seat mode',
      readOnly: 'Read-only',
      yes: 'Yes',
      no: 'No',
      upgradeAllowed: 'Upgrades',
      allowed: 'Allowed',
      maintenanceExpired: 'Maintenance expired',
      gracePeriod: 'Grace period',
      days: (n) => `${n} days`,
      features: 'Features',
      noLicenseInfo: 'No license data available.',
      seatsAssigned: (used, total) => `Assigned ${used} / ${total}`,
      noSeatsAssigned: 'No seats assigned yet.',
      recentUsage: 'Recent usage',
      noUsageEvents: 'No usage events.',
      rbacPerms: 'RBAC permissions',
      noRbacPerms: 'No RBAC permissions declared',
      routePermMissingWarn: 'HTTP routes (/api/v1/x/<id>/*) are denied by default (including admins) until permissions are declared in wharttest.plugin.yaml / http.route or WHARTTEST_PLUGIN_ROUTE_FALLBACK_PERMISSION is set.',
      capabilities: 'Capabilities',
      noCapabilities: 'No extra capabilities declared',
      dataSharingNote: 'This plugin declares participation in cross-plugin data sharing (data:store:shared): it can read and write data in shared: namespaces together with other plugins that declare the same capability; private namespaces remain isolated per plugin.',
      networkQuotas: 'Network & quotas',
      networkPolicy: 'Network policy',
      serviceDeps: 'Service dependencies',
      injectDeps: 'Injected',
      provideServices: 'Provided',
      none: 'None',
      referencedObjects: 'Dependents',
      diagnostics: 'Runtime diagnostics',
      runState: 'State',
      compatStatus: 'Compatibility',
      compatPass: 'Compatible',
      compatFail: 'Incompatible',
      missingServices: 'Missing services',
      missingExports: 'Missing exposed APIs',
      serviceProviders: 'Service providers',
      diagnosticReason: 'Message',
      unknown: 'Unknown',
    },
    interop: {
      exportsSection: 'Exposed APIs',
      consumesSection: 'Consumed external APIs',
      consumersSection: 'Consumed by plugins',
      filterAll: 'All',
      filterData: 'Data APIs',
      filterAction: 'Action APIs',
      noExports: 'This plugin does not expose any cross-plugin APIs.',
      noFilteredExports: 'No exposed APIs in this category.',
      noConsumes: 'Does not consume external plugin APIs.',
      noConsumers: 'No installed plugins consume this plugin.',
      kindDataRead: 'Data · Read',
      kindActionRead: 'Action · Read',
      kindActionWrite: 'Action · Write',
      scopeProject: 'Project',
      scopePlatform: 'Platform',
      deprecatedBadge: 'Deprecated',
      inputParams: 'Input parameters',
      outputFields: 'Output fields',
      noParams: 'No fixed fields declared',
      colField: 'Field',
      colType: 'Type',
      colRequired: 'Req',
      colDesc: 'Description / constraints',
      requiredYes: 'Required',
      requiredOptional: 'Optional',
      anyOfHint: (groups) => `At least one required: ${groups.join(' or ')}`,
      snippetTitle: 'Integration snippet',
      copySnippet: 'Copy snippet',
      copied: 'Copied',
      copyFailed: 'Copy failed',
      copyAria: (name) => `Copy integration snippet for ${name}`,
      consumeRequired: 'Required',
      consumeOptional: 'Optional',
      modeRead: 'Read',
      modeWrite: 'Write',
      statusLabels: {
        available: 'Available',
        not_installed: 'Not installed',
        disabled: 'Disabled',
        export_missing: 'Missing API',
        mode_mismatch: 'Mode mismatch',
      },
      consumerEnabled: 'Enabled',
      consumerDisabled: 'Disabled',
    },
    toasts: {
      enabled: (name) => `Enabled "${name}"`,
      enabledWithSetup: (name) => `Enabled "${name}". Auto-installing dependencies & model in background…`,
      enabledSetupIssue: (name, title, hint) =>
        hint
          ? `Enabled "${name}", but its runtime dependencies are not ready: ${title}. ${hint}`
          : `Enabled "${name}", but its runtime dependencies are not ready: ${title}`,
      disabled: (name) => `Disabled "${name}"`,
      installed: (name, ver) => `Installed and enabled "${name}" v${ver}`,
      rolledBack: (name, ver) => `Rolled back "${name}" to v${ver}`,
      uninstalled: (name) => `Uninstalled "${name}"`,
      offlineInstalledEnabled: (id, ver) => `Installed & enabled "${id}" v${ver}`,
      offlineInstalledWithSetup: (id, ver) =>
        `Installed & enabled "${id}" v${ver}. Preparing dependencies & model in background…`,
      offlineInstalledSetupIssue: (id, ver, title, hint) =>
        hint
          ? `Installed & enabled "${id}" v${ver}, but its runtime dependencies are not ready: ${title}. ${hint}`
          : `Installed & enabled "${id}" v${ver}, but its runtime dependencies are not ready: ${title}`,
      offlineInstalledDisabled: (id, ver) => `Installed "${id}" v${ver} (disabled by default; review and enable)`,
      batchDone: (action, count) => `${action === 'enable' ? 'Enabled' : action === 'disable' ? 'Disabled' : 'Uninstalled'} ${count} plugin(s)`,
      batchPartial: (action, okCount, failedCount, firstReason) => {
        const past = action === 'enable' ? 'Enabled' : action === 'disable' ? 'Disabled' : 'Uninstalled';
        const tail = firstReason ? `: ${firstReason}` : '';
        return okCount > 0
          ? `${past} ${okCount} plugin(s), ${failedCount} failed${tail}`
          : `Batch ${action} failed (${failedCount})${tail}`;
      },
      noneSelectedUninstallable: 'No uninstallable plugins in selection',
      noneSelectedInstalled: 'None of the selected plugins are installed',
    },
  },
};

export function marketCopy(language: Language): PluginMarketDictionary {
  return PLUGIN_MARKET_I18N[language] ?? PLUGIN_MARKET_I18N.zh;
}
