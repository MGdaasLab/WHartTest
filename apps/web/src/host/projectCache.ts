import type { Project } from '../pages/projects/ProjectsPage.types';

/**
 * 项目快照缓存（模块级，按项目 id）：项目管理页列表加载与项目层重校验成功时写入，
 * 「进入」项目时直接就绪、详情走后台重校验，只有深链 / 刷新才出现加载态。
 *
 * 依赖约束：本模块必须是零运行时依赖（只有 type import）。AuthProvider 在登录账号变化时调用
 * clearProjectCache()，而 ProjectLayer 所在的导入链会绕回 AuthProvider——清理钩子不能挂在那条链上。
 * 同理，页面模块（pages/*）只从这里取缓存函数，不从 host/ProjectLayer 转出。
 */
const projectCache = new Map<string, Project>();
/** 缓存的代数：clearProjectCache() 每清一次加一。清空之前发出的请求，落定时据此作废——它的响应属于上一个登录账号。 */
let generation = 0;

/** 写入已知的项目快照（只增改不整体替换：列表可能带筛选，不能用一次结果覆盖全量）。 */
export function cacheProjects(projects: readonly Project[]): void {
  for (const project of projects) {
    if (project && project.id) projectCache.set(project.id, project);
  }
}

export function getCachedProject(projectId: string): Project | undefined {
  return projectCache.get(projectId);
}

/** 项目被删除或确认不存在时移出缓存，下次进入走加载态而不是先闪一下旧数据。 */
export function dropCachedProject(projectId: string): void {
  projectCache.delete(projectId);
}

/**
 * 登录账号变化（登出 / 会话失效 / /auth/me 换了账号）时清空：缓存里是上一个登录用户可见的项目快照（名称、归档态），
 * SPA 内不刷新页面，不清的话下一个账号经后退键落到项目深链会先渲染出别人的项目名。清空时代数加一。
 */
export function clearProjectCache(): void {
  projectCache.clear();
  generation += 1;
}

/**
 * 读取代数：发请求之前记下，响应落定时变了（期间清空过——换账号时清空与按账号 id 重挂之间还隔着一拍）就别再往缓存里写。
 */
export function projectCacheGeneration(): number {
  return generation;
}
