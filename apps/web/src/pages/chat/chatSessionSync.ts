/**
 * 完整对话页会话详情同步纯函数（零依赖叶子模块）：
 * 当从快捷对话带 `pluginBuilder=1` 与指定 `session` 深链进入完整对话页时，
 * 若该会话尚未在插件开发模式下发送过消息（服务端 `detail.pluginBuilderMode` 为空/false），
 * 首次同步会话详情不得将刚由 URL 开启的插件开发模式覆盖回 false。
 */

export interface SessionBuilderSyncInput {
  canPluginBuilder: boolean;
  suppressAutoSelect: boolean;
  currentPluginBuilderMode: boolean;
  detailId: string;
  detailPluginBuilderMode?: boolean;
  requestedPluginBuilderSessionId?: string | null;
}

export interface SessionBuilderSyncResult {
  pluginBuilderMode: boolean;
  /** 本次是否命中了 URL `pluginBuilder=1` 的一次性深链覆盖（命中后应消费该标记并保持流程 SOP 模式关闭）。 */
  preserveBuilderOverride: boolean;
}

export function resolveSessionDetailBuilderSync(
  input: SessionBuilderSyncInput,
): SessionBuilderSyncResult {
  if (!input.canPluginBuilder) {
    return {
      pluginBuilderMode: false,
      preserveBuilderOverride: false,
    };
  }
  if (input.suppressAutoSelect) {
    return {
      pluginBuilderMode: input.currentPluginBuilderMode,
      preserveBuilderOverride: false,
    };
  }
  if (
    input.requestedPluginBuilderSessionId &&
    input.detailId === input.requestedPluginBuilderSessionId
  ) {
    return {
      pluginBuilderMode: true,
      preserveBuilderOverride: true,
    };
  }
  return {
    pluginBuilderMode: Boolean(input.detailPluginBuilderMode),
    preserveBuilderOverride: false,
  };
}

/**
 * 消费完 URL 中的 `pluginBuilder` / `pluginId` 深链参数后将其移除，保留 `session` 等其余查询参数，
 * 配合 `navigate(..., true)` 使用以确保路由订阅状态同步更新。
 */
export function stripPluginBuilderQueryParams(path: string): string {
  return stripQueryParams(path, ['pluginBuilder', 'pluginId']);
}

/**
 * 摘掉 URL 里一次性的 `model` 深链参数（WHTEST-707）：它是一次「显式选择」，应用过后就不再参与恢复。
 * 留在地址栏里的话每次刷新都会重新应用，盖掉用户后来在这个会话里选的模型。
 */
export function stripModelQueryParam(path: string): string {
  return stripQueryParams(path, ['model']);
}

/**
 * 消费完 URL 中一次性的 `chatHandoff` 深链参数（t-915：插件转交对话执行）后将其移除：
 * handoff 内容按 id 存在内存队列里（一次性取出），URL 参数只负责触发消费。
 */
export function stripChatHandoffQueryParam(path: string): string {
  return stripQueryParams(path, ['chatHandoff']);
}

function stripQueryParams(path: string, keys: readonly string[]): string {
  const queryAt = path.indexOf('?');
  if (queryAt < 0) return path;
  const basePath = path.slice(0, queryAt);
  const params = new URLSearchParams(path.slice(queryAt + 1));
  if (!keys.some((key) => params.has(key))) {
    return path;
  }
  for (const key of keys) params.delete(key);
  const nextSearch = params.toString();
  return nextSearch ? `${basePath}?${nextSearch}` : basePath;
}
