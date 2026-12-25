import { createContext, useContext } from 'react';
import type { Project } from '../pages/projects/ProjectsPage.types';

/**
 * 项目层上下文的叶子模块（运行时只依赖 react）：类型、context 的创建与取值都在这里。
 * 门控 host/ProjectLayer.tsx 从这里 import 并原样转出；页面模块（pages/project/*）直接从这里取 useProjectLayer，
 * 不要 import host/ProjectLayer——它依赖路由表 projectRoutes.ts，而路由表登记着页面组件（循环依赖）。
 * 当前项目由壳层从 URL 解析一次后放进上下文，页面只用 useProjectLayer() 读取，不要再自己读地址栏。
 * 前端不判成员 / 角色：项目是否存在、是否归档、当前用户能否访问，全部以服务端 GET /api/v1/projects/{id} 的结果为准。
 */
/**
 * ready = 可以渲染页面；loading = 骨架；archived（已归档）= 详情照常渲染（写操作由服务端拒绝，WHTEST-758）；
 * 其余是不可用页：not_found（404：不存在 / 跨租户 / 不可见，服务端不区分）、forbidden（403：缺 project.view 或角色已不存在）、
 * error（网络 / 5xx 等加载失败，唯一可重试的）。
 */
export type ProjectLayerStatus = 'ready' | 'loading' | 'not_found' | 'forbidden' | 'archived' | 'error';

export interface ProjectLayerValue {
  /** 当前项目 id；平台层为 null。 */
  projectId: string | null;
  /** 已就绪的项目；未就绪（加载中 / 不存在）时为 null。 */
  project: Project | null;
  status: ProjectLayerStatus;
  /** 重新拉取项目信息（error 态的「重试」）。 */
  retry: () => void;
  /**
   * 正在看这一层的登录账号 id；平台层或会话里还没有用户时为 null。
   * 壳层从会话取一次放进上下文：按「用户 × 项目」记的状态（如当前版本偏好，versionContext.ts）从这里取，
   * 叶子模块与页面不必 import AuthProvider（它的导入链绕回壳层，会成环）。
   */
  userId: string | null;
}

const NO_PROVIDER: ProjectLayerValue = {
  projectId: null,
  project: null,
  status: 'ready',
  retry: () => {},
  userId: null,
};

/** Provider 在 host/ProjectLayer.tsx（状态机在那边）；这里只放 context 本身，两边引的是同一个实例。 */
export const ProjectLayerContext = createContext<ProjectLayerValue>(NO_PROVIDER);

/** 平台层（或不在壳层内）返回 projectId / project 为 null、status 为 ready。 */
export function useProjectLayer(): ProjectLayerValue {
  return useContext(ProjectLayerContext);
}
