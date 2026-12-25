import type { CompositionResponse } from '@wharttest/ui-plugin-sdk';
import { ApiError, apiFetch } from './lib/api';

/**
 * Stage A build-time composition consumer.
 *
 * 基座不再内置任何模块插件前端产物（12 个官方模块插件已随后端一并移除），
 * 因此这里没有 BUNDLED_UI_PLUGINS：页面与贡献点一律以服务端下发的
 * /api/ui/composition 为准（CONTRACTS-v1 C1：前端只装配、不判权）。
 */
export async function fetchComposition(
  etag?: string,
  projectId?: string | null,
): Promise<{
  notModified: boolean;
  composition?: CompositionResponse;
}> {
  // WHTEST-1417: 引导期 composition 是页面的关键请求——给它设硬超时，服务端卡死时落到
  // 可重试的错误态（而不是无限加载），快速刷新风暴下不再出现永远停在加载中的页面。
  const COMPOSITION_TIMEOUT_MS = 20_000;
  const headers: Record<string, string> = {};
  if (etag) headers['If-None-Match'] = etag;
  const qs = projectId ? `?projectId=${encodeURIComponent(projectId)}` : '';
  const response = await apiFetch(`/api/ui/composition${qs}`, {
    headers,
    cache: etag ? 'no-cache' : 'no-store',
    authRedirect: false,
    signal: AbortSignal.timeout(COMPOSITION_TIMEOUT_MS),
  });
  if (response.status === 304) {
    return { notModified: true };
  }
  if (!response.ok) {
    throw new ApiError(
      `Failed to fetch composition (${response.status})`,
      response.status,
      undefined,
    );
  }
  const composition = (await response.json()) as CompositionResponse;
  return { notModified: false, composition };
}
