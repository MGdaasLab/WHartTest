/**
 * 当前项目变化事件（零依赖模块）：window 事件 `wh:projectchange`，供宿主与插件页监听。
 *
 * 进入项目层的入口（项目管理页「进入」、顶栏切换器、深链 / 刷新 / 前进后退时的门控）都经
 * `host/currentProjectSync.ts` 把项目设为服务端当前项目，成功后由它派发；
 * 删除当前项目、归档 / 改名当前项目、新建首个项目这些不经 select 的变化由页面自己派发（经 `pages/ProjectsPage.api.ts` 的转出）。
 * 宿主据此刷新 composition，列表 / 门户卡片等「当前项目」相关视图据此重新拉取数据。
 */

export const PROJECT_CHANGED_EVENT = 'wh:projectchange';

export interface ProjectChangedDetail {
  id: string;
  name: string;
}

/** 广播当前项目变化（{ key, name }，兼容旧的键 id）。 */
export function notifyProjectChanged(detail: ProjectChangedDetail): void {
  if (typeof window === 'undefined') return;
  try {
    window.dispatchEvent(
      new CustomEvent(PROJECT_CHANGED_EVENT, { detail: { key: detail.id, id: detail.id, name: detail.name } }),
    );
  } catch {
    /* 没有 CustomEvent 时忽略：下次进入页面仍会重新拉取 */
  }
}

/** 订阅当前项目变化，返回取消订阅函数。 */
export function subscribeProjectChanged(handler: (detail: ProjectChangedDetail) => void): () => void {
  if (typeof window === 'undefined') return () => {};
  const listener = (event: Event) => {
    const detail = (event as CustomEvent<{ id?: string; key?: string; name?: string }>).detail ?? {};
    handler({ id: detail.id || detail.key || '', name: detail.name || '' });
  };
  window.addEventListener(PROJECT_CHANGED_EVENT, listener);
  return () => window.removeEventListener(PROJECT_CHANGED_EVENT, listener);
}
