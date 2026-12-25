import type { Language } from '../../host/i18n';
import type { LlmLogColumnKey, TimePreset, TrendGranularity } from './LlmLogs.api';

export interface LlmLogsCopy {
  title: string;
  kpiRequests: string;
  kpiRequestsSub: (ok: number, err: number) => string;
  kpiTokens: string;
  kpiTokensSub: (inp: string, out: string, cache: string) => string;
  kpiLatency: string;
  kpiLatencySub: (ttft: string) => string;
  kpiCacheHit: string;
  kpiCacheHitSub: (tps: number) => string;
  timeRangeLabel: string;
  presets: Record<Exclude<TimePreset, 'custom'>, string>;
  dateStartPlaceholder: string;
  dateEndPlaceholder: string;
  granularityLabel: string;
  granularities: Record<TrendGranularity, string>;
  distModelTitle: string;
  distSourceTitle: string;
  distProjectTitle: string;
  trendTitle: string;
  byTokens: string;
  byRequests: string;
  distColName: string;
  distColReqs: string;
  distColTokens: string;
  distColCache: string;
  platformLayerLabel: string;
  seriesInput: string;
  seriesOutput: string;
  seriesCacheWrite: string;
  seriesCacheRead: string;
  seriesCacheHitRate: string;
  noChartData: string;
  filterModel: string;
  filterSource: string;
  filterProject: string;
  filterEffort: string;
  filterType: string;
  filterStatus: string;
  allOption: string;
  typeStream: string;
  typeSync: string;
  statusOk: string;
  statusError: string;
  keywordPlaceholder: string;
  refresh: string;
  refreshing: string;
  reset: string;
  columnSettings: string;
  exportCsv: string;
  exporting: string;
  exportedToast: (filename: string) => string;
  exportFailed: string;
  tableCaption: string;
  sortableDesc: string;
  sortedStatus: (col: string, dir: 'asc' | 'desc') => string;
  columns: Record<LlmLogColumnKey, string>;
  ttftLabel: string;
  totalDurationLabel: string;
  outputTpsLabel: string;
  emptyTitle: string;
  emptyFilteredTitle: string;
  emptyDesc: string;
  permissionDeniedTitle: string;
  permissionDeniedDesc: string;
  loadFailed: string;
  retry: string;
  degradedHint: string;
  pageSummary: (total: number, page: number, totalPages: number) => string;
  detailTitle: string;
  close: string;
  openSession: string;
  detailMeta: {
    id: string;
    time: string;
    model: string;
    provider: string;
    reasoning: string;
    endpoint: string;
    source: string;
    type: string;
    status: string;
    finishReason: string;
    actor: string;
    project: string;
    agent: string;
    session: string;
    tokensTitle: string;
    uncachedInput: string;
    output: string;
    cacheRead: string;
    cacheWrite: string;
    totalTokens: string;
    cacheHitRate: string;
    latencyTitle: string;
    ttft: string;
    duration: string;
    outputTps: string;
    errorTitle: string;
  };
}

export const LLM_LOGS_COPY: Record<Language, LlmLogsCopy> = {
  zh: {
    title: '模型请求',
    kpiRequests: '总请求数',
    kpiRequestsSub: (ok, err) => (err > 0 ? `成功 ${ok} · 失败 ${err}` : `所选范围内 · 全部成功`),
    kpiTokens: '总 Token',
    kpiTokensSub: (inp, out, cache) => `输入 ${inp} / 输出 ${out} / 缓存 ${cache}`,
    kpiLatency: '平均耗时',
    kpiLatencySub: (ttft) => `平均首字 ${ttft}`,
    kpiCacheHit: '缓存命中率',
    kpiCacheHitSub: (tps) => (tps > 0 ? `均速 ${tps.toFixed(1)} tok/s` : '暂无速率样本'),
    timeRangeLabel: '时间范围',
    presets: {
      '24h': '近 24 小时',
      '7d': '近 7 天',
      '30d': '近 30 天',
      all: '全部',
    },
    dateStartPlaceholder: '开始时间',
    dateEndPlaceholder: '结束时间',
    granularityLabel: '粒度',
    granularities: {
      hour: '按小时',
      day: '按天',
    },
    distModelTitle: '模型分布',
    distSourceTitle: '调用来源分布',
    distProjectTitle: '项目分布',
    trendTitle: 'Token 使用趋势',
    byTokens: '按 Token',
    byRequests: '按请求数',
    distColName: '名称',
    distColReqs: '请求',
    distColTokens: 'Token',
    distColCache: '缓存命中',
    platformLayerLabel: '平台层',
    seriesInput: '未缓存输入',
    seriesOutput: '输出',
    seriesCacheWrite: '缓存写入',
    seriesCacheRead: '缓存读取',
    seriesCacheHitRate: '缓存命中率',
    noChartData: '所选时间范围内暂无模型请求数据',
    filterModel: '模型',
    filterSource: '调用来源',
    filterProject: '所属项目',
    filterEffort: '推理强度',
    filterType: '类型',
    filterStatus: '状态',
    allOption: '全部',
    typeStream: '流式',
    typeSync: '非流式',
    statusOk: '成功',
    statusError: '失败',
    keywordPlaceholder: '搜索模型、操作人、会话或错误…',
    refresh: '刷新',
    refreshing: '刷新中…',
    reset: '重置',
    columnSettings: '列设置',
    exportCsv: '导出 CSV',
    exporting: '导出中…',
    exportedToast: (filename) => `已导出 ${filename}`,
    exportFailed: '导出失败，请稍后重试',
    tableCaption: '大模型请求明细记录列表',
    sortableDesc: '可排序',
    sortedStatus: (col, dir) => `已按 ${col} ${dir === 'asc' ? '升序' : '降序'}排列`,
    columns: {
      model: '模型',
      reasoning: '推理强度',
      endpoint: '端点',
      source: '调用来源',
      actorProject: '操作人 / 项目',
      stream: '类型',
      status: '状态',
      tokens: 'TOKEN',
      latency: '延迟',
      time: '时间',
    },
    ttftLabel: '首字',
    totalDurationLabel: '总耗时',
    outputTpsLabel: '输出 TPS',
    emptyTitle: '暂无大模型请求记录',
    emptyFilteredTitle: '当前筛选条件下无匹配记录',
    emptyDesc: '在对话、快捷助手、流程 SOP 或版本差异说明中调用模型后，此处会自动记录每次请求明细。',
    permissionDeniedTitle: '暂无查看权限',
    permissionDeniedDesc: '当前角色未授予「查看大模型请求日志与统计（llmlog.read）」权限，请联系平台管理员在角色与权限中开启。',
    loadFailed: '加载模型请求记录失败',
    retry: '重试',
    degradedHint: '数据库暂不可用，当前仅展示内存缓冲记录。',
    pageSummary: (total, page, totalPages) => `共 ${total.toLocaleString()} 条 · 第 ${page} / ${totalPages} 页`,
    detailTitle: '模型请求详情',
    close: '关闭',
    openSession: '打开关联会话',
    detailMeta: {
      id: '请求 ID',
      time: '时间',
      model: '模型',
      provider: '厂商',
      reasoning: '推理强度',
      endpoint: '请求端点',
      source: '调用来源',
      type: '传输方式',
      status: '状态',
      finishReason: '结束原因',
      actor: '操作人',
      project: '所属项目',
      agent: '执行成员',
      session: '关联会话',
      tokensTitle: 'Token 构成',
      uncachedInput: '未缓存输入',
      output: '输出 Token',
      cacheRead: '缓存命中',
      cacheWrite: '缓存写入',
      totalTokens: '总 Token',
      cacheHitRate: '缓存命中率',
      latencyTitle: '延迟与吞吐',
      ttft: '首字延迟 (TTFT)',
      duration: '总耗时',
      outputTps: '输出速率 (TPS)',
      errorTitle: '错误信息',
    },
  },
  en: {
    title: 'Model Logs',
    kpiRequests: 'Total requests',
    kpiRequestsSub: (ok, err) => (err > 0 ? `${ok} succeeded · ${err} failed` : `Within range · All succeeded`),
    kpiTokens: 'Total tokens',
    kpiTokensSub: (inp, out, cache) => `In ${inp} / Out ${out} / Cache ${cache}`,
    kpiLatency: 'Avg latency',
    kpiLatencySub: (ttft) => `Avg TTFT ${ttft}`,
    kpiCacheHit: 'Cache hit rate',
    kpiCacheHitSub: (tps) => (tps > 0 ? `Avg ${tps.toFixed(1)} tok/s` : 'No throughput sample'),
    timeRangeLabel: 'Time range',
    presets: {
      '24h': 'Last 24h',
      '7d': 'Last 7d',
      '30d': 'Last 30d',
      all: 'All',
    },
    dateStartPlaceholder: 'Start time',
    dateEndPlaceholder: 'End time',
    granularityLabel: 'Granularity',
    granularities: {
      hour: 'Hourly',
      day: 'Daily',
    },
    distModelTitle: 'Model distribution',
    distSourceTitle: 'Caller distribution',
    distProjectTitle: 'Project distribution',
    trendTitle: 'Token usage trend',
    byTokens: 'By tokens',
    byRequests: 'By requests',
    distColName: 'Name',
    distColReqs: 'Requests',
    distColTokens: 'Tokens',
    distColCache: 'Cache hit',
    platformLayerLabel: 'Platform',
    seriesInput: 'Input',
    seriesOutput: 'Output',
    seriesCacheWrite: 'Cache write',
    seriesCacheRead: 'Cache read',
    seriesCacheHitRate: 'Cache hit rate',
    noChartData: 'No model requests in selected range',
    filterModel: 'Model',
    filterSource: 'Source',
    filterProject: 'Project',
    filterEffort: 'Reasoning',
    filterType: 'Type',
    filterStatus: 'Status',
    allOption: 'All',
    typeStream: 'Stream',
    typeSync: 'Sync',
    statusOk: 'Success',
    statusError: 'Failed',
    keywordPlaceholder: 'Search model, actor, session, or error…',
    refresh: 'Refresh',
    refreshing: 'Refreshing…',
    reset: 'Reset',
    columnSettings: 'Columns',
    exportCsv: 'Export CSV',
    exporting: 'Exporting…',
    exportedToast: (filename) => `Exported ${filename}`,
    exportFailed: 'Export failed. Please try again.',
    tableCaption: 'LLM model request logs table',
    sortableDesc: 'Sortable',
    sortedStatus: (col, dir) => `Sorted by ${col}, ${dir === 'asc' ? 'ascending' : 'descending'}`,
    columns: {
      model: 'Model',
      reasoning: 'Reasoning',
      endpoint: 'Endpoint',
      source: 'Source',
      actorProject: 'Actor / Project',
      stream: 'Type',
      status: 'Status',
      tokens: 'Tokens',
      latency: 'Latency',
      time: 'Time',
    },
    ttftLabel: 'TTFT',
    totalDurationLabel: 'Total',
    outputTpsLabel: 'TPS',
    emptyTitle: 'No model request logs yet',
    emptyFilteredTitle: 'No logs match current filters',
    emptyDesc: 'Model calls from chat, Quick Chat, workflow SOPs, or release diffs are recorded here automatically.',
    permissionDeniedTitle: 'Access denied',
    permissionDeniedDesc: 'Your role does not include the llmlog.read permission. Ask a platform administrator to grant it under Roles & permissions.',
    loadFailed: 'Failed to load model request logs',
    retry: 'Retry',
    degradedHint: 'Database unavailable — showing in-memory buffer only.',
    pageSummary: (total, page, totalPages) => `${total.toLocaleString()} records · Page ${page} / ${totalPages}`,
    detailTitle: 'Model request details',
    close: 'Close',
    openSession: 'Open chat session',
    detailMeta: {
      id: 'Request ID',
      time: 'Timestamp',
      model: 'Model',
      provider: 'Provider',
      reasoning: 'Reasoning effort',
      endpoint: 'Endpoint',
      source: 'Source',
      type: 'Mode',
      status: 'Status',
      finishReason: 'Finish reason',
      actor: 'Actor',
      project: 'Project',
      agent: 'Agent',
      session: 'Session',
      tokensTitle: 'Token breakdown',
      uncachedInput: 'Uncached input',
      output: 'Output tokens',
      cacheRead: 'Cache read',
      cacheWrite: 'Cache write',
      totalTokens: 'Total tokens',
      cacheHitRate: 'Cache hit rate',
      latencyTitle: 'Latency & throughput',
      ttft: 'Time to first token (TTFT)',
      duration: 'Total duration',
      outputTps: 'Output TPS',
      errorTitle: 'Error message',
    },
  },
};
