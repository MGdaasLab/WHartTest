/**
 * 「筛选会话 → 项目」的真实项目名单 hook（t-913）。
 * collectSessionProjectOptions 只看已加载会话，新建项目还没有会话就永远不出现在筛选里；
 * 这里按顶栏项目切换器同源同口径拉取进行中的项目（projectsApi.list({ status: 'active' })），
 * 订阅 subscribeProjectChanged 在新建 / 归档 / 改名后实时刷新，项目选择器打开时可经
 * refreshProjectNames 立即再拉一次（SessionProjectSelect 的 onOpenProjectOptions）。
 * 失败静默回落：保留上一次快照（初始为空），会话派生选项不受影响，不阻断会话列表。
 * 合并本身是共享纯函数 mergeChatProjectFilterOptions（ChatPage.sessionGroups.ts），
 * 完整对话页左栏与快捷对话抽屉两处宿主单一实现。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { projectsApi, subscribeProjectChanged } from '../projects/ProjectsPage.api';
import { cacheProjects } from '../../host/projectCache';
import type { Project } from '../projects/ProjectsPage.types';

export function useActiveProjectFilterNames(): {
  /** 进行中的项目名称（已去空白、去重）；由调用方经 mergeChatProjectFilterOptions 并进选项。 */
  projectNames: string[];
  /** 浮层打开时立即刷新一次（与顶栏切换器「每次打开都重新拉」同一手法）。 */
  refreshProjectNames: () => void;
} {
  const [projects, setProjects] = useState<Project[]>([]);
  const seqRef = useRef(0);

  const load = useCallback(() => {
    const seq = ++seqRef.current;
    projectsApi
      .list({ status: 'active', keyword: '' })
      .then((res) => {
        if (seq !== seqRef.current) return;
        const items = res.items ?? [];
        // 与顶栏切换器一致：拉到的快照写进共享项目缓存（进入项目时直接就绪）。
        cacheProjects(items);
        setProjects(items);
      })
      .catch(() => {
        /* 项目列表不可用时静默保留旧快照：筛选仍有会话派生项兜底 */
      });
  }, []);

  useEffect(() => {
    load();
    const unsubscribe = subscribeProjectChanged(load);
    return () => {
      seqRef.current += 1;
      unsubscribe();
    };
  }, [load]);

  const projectNames = useMemo(
    () => projects.map((project) => (project?.name ?? '').trim()).filter(Boolean),
    [projects],
  );

  return { projectNames, refreshProjectNames: load };
}
