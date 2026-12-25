import { useEffect, useId, useRef, useState } from 'react';
import type { Project } from '../pages/projects/ProjectsPage.types';
import { describeError, projectsApi } from '../pages/projects/ProjectsPage.api';
import { readProjectSort, sortProjects } from '../pages/projects/ProjectsPage.listing';
import { projectPath, projectPluginPath, type ProjectModuleId } from '../projectRoutes';
import { currentPath, navigate, useLocationPath } from '../router';
import { useAuth } from './AuthProvider';
import { switchProject } from './currentProjectSync';
import { shellCopy } from './i18n';
import { cacheProjects } from './projectCache';
import { useProjectLayer } from './ProjectLayer';
import { useTheme } from './ThemeProvider';
import { useCenteredDropdownClamp } from './useCenteredDropdownClamp';
import { Button } from 'antd';
import { bindVersionSwitcherDismiss } from './versionSwitcherDismiss';

type ProjectList = { state: 'loading' } | { state: 'ready'; items: Project[] } | { state: 'failed' };

/** 下拉里的列表加载骨架行数：请求通常很快，用固定 3 行避免高度跳动。 */
const PROJECT_LIST_SKELETON_ROWS = [0, 1, 2];

/**
 * 顶栏项目切换器（仅项目层渲染）：logo 右侧，按钮显示当前项目名，点开只列出进行中的项目（当前项目高亮），
 * 选中即切到该项目的同一模块。回平台层不在这里，走侧栏底部的「平台层」链接（AppShell）。
 *
 * 下拉是一组可 Tab 到的按钮与链接（导航，不是菜单），关闭方式与对话配置气泡一致：
 * 点外部、Esc（焦点回到按钮）、焦点移出、路由变化（含切换成功后的跳转）。
 * 项目层的内容区（含插件自己弹出的抽屉）在插件 iframe 里，点它宿主 document 收不到 pointerdown——这一路由 window
 * 失焦补判（WHTEST-1245，与版本切换器共用零依赖的 versionSwitcherDismiss.ts）。
 * 切换顺序与项目管理页的「进入」相同：都经 currentProjectSync 的 switchProject 显式切换——成功且等待期间人没导航走才
 * 跳转（成功即广播），等待期间导航走了由模块对齐或回滚到出发项目（门控就绪时就是当前项目；已归档 / 无权访问 / 不存在的
 * 页面上不传，免得回滚去 select 一个注定被拒绝的项目）。
 * 同步失败就不切换——界面上的项目必须与服务端的当前项目一致：留在当前项目，下拉保持打开并给出原因。
 */
export function ProjectSwitcher({
  moduleId,
  pluginSlug,
  activePluginId,
}: {
  moduleId: ProjectModuleId | undefined;
  pluginSlug?: string;
  activePluginId?: string;
}) {
  const { language } = useTheme();
  const { user } = useAuth();
  const t = shellCopy(language);
  const { projectId, project, status } = useProjectLayer();
  const path = useLocationPath();
  const menuId = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const ticketRef = useRef(0);
  /** 一次切换在途：期间再点选项不重复发请求。用 ref 而不是 state——同一帧内的连点都读得到。 */
  const switchingRef = useRef(false);
  const [open, setOpen] = useState(false);
  useCenteredDropdownClamp(open, panelRef);
  const [list, setList] = useState<ProjectList>({ state: 'ready', items: [] });
  /** 最近一次切换失败的原因；下一次尝试或路由变化（切换成功 / 前进后退）时清掉。 */
  const [switchError, setSwitchError] = useState<string | null>(null);

  // 每次打开都重新拉一次进行中的项目：新建 / 归档 / 改名后的结果立即可见。
  useEffect(() => {
    if (!open) return;
    const ticket = ++ticketRef.current;
    setList({ state: 'loading' });
    projectsApi
      .list({ status: 'active', keyword: '' })
      .then((res) => {
        if (ticket !== ticketRef.current) return;
        cacheProjects(res.items);
        setList({ state: 'ready', items: res.items });
      })
      .catch(() => {
        if (ticket === ticketRef.current) setList({ state: 'failed' });
      });
  }, [open]);

  // 卸载（含换账号时整个子树重挂）后在途的列表请求作废：晚到的响应是上一个账号看到的项目，不能再写进项目缓存。
  useEffect(
    () => () => {
      ticketRef.current += 1;
    },
    [],
  );

  // 路由变化（浏览器前进 / 后退等）时收起。
  useEffect(() => {
    setOpen(false);
    setSwitchError(null);
  }, [path]);

  // 打开期间的四路收起信号都在零依赖叶子里（与版本切换器同一份）：宿主内的点外部 / 焦点移出、焦点进了插件
  // iframe（它的点击到不了宿主 document，靠 window 失焦补判）、Esc（焦点回到按钮）。
  useEffect(() => {
    if (!open) return;
    return bindVersionSwitcherDismiss({
      root: () => rootRef.current,
      dismiss: () => setOpen(false),
      escape: () => {
        setOpen(false);
        triggerRef.current?.focus();
      },
    });
  }, [open]);

  if (!projectId) return null;
  const name = project?.name || projectId;

  const choose = async (target: Project) => {
    if (switchingRef.current) return;
    if (target.id === projectId || (!moduleId && !pluginSlug)) {
      setOpen(false);
      return;
    }
    switchingRef.current = true;
    setSwitchError(null);
    const fromPath = currentPath();
    const targetRoutePath = moduleId
      ? projectPath(target.id, moduleId)
      : pluginSlug && activePluginId && target.policy?.plugins?.pluginRules?.[activePluginId]?.enabled
        ? projectPluginPath(target.id, pluginSlug)
        : projectPath(target.id, 'project-overview');
    try {
      // 「等待期间人有没有导航走」由这里判断（模块不读路由）；出发项目只在门控就绪时才传：已归档 / 无权访问 / 不存在的
      // 页面上服务端会拒绝 select，回滚过去没有意义。
      const result = await switchProject(target, {
        stayed: () => currentPath() === fromPath,
        origin: status === 'ready' && project ? project.id : undefined,
        go: () => {
          cacheProjects([target]);
          navigate(targetRoutePath);
        },
      });
      // 等待期间人已导航走（后退 / 前进 / 点了别的导航）：模块已对齐或回滚，切换器随路由收起，不必再提示。
      if (result.outcome === 'failed' && !result.moved) {
        // 不广播、不跳转：留在当前项目，下拉保持打开，给出可读的原因。
        setSwitchError(describeError(result.error, language));
      }
    } finally {
      switchingRef.current = false;
    }
  };

  if (status === 'loading') {
    return (
      <Button className="select-shell select-shell--loading" htmlType="button" disabled title={t.projectLoading}>
        <span className="project-current-name skeleton project-switcher-skeleton" />
        <span className="project-select-arrow" aria-hidden="true" />
      </Button>
    );
  }

  // 下拉顺序跟随项目管理列表的排序：读同一份按用户的排序偏好（readProjectSort）、
  // 用同一份排序纯函数（sortProjects，白名单与列表页共用，都在 ProjectsPage.listing）；
  // 过滤口径不变——这里只列进行中的项目（上方 list 拉取 status: 'active'）。
  const items = list.state === 'ready' ? sortProjects(list.items, readProjectSort(user?.id)) : [];

  return (
    <div className="project-selector" ref={rootRef}>
      <Button
        ref={triggerRef}
        className={`select-shell${open ? ' open' : ''}`}
        htmlType="button"
        title={t.switchProject}
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        onClick={() => setOpen((current) => !current)}
      >
        <span className="project-current-name">{name}</span>
        <span className="project-select-arrow" aria-hidden="true" />
      </Button>
      {open ? (
        <div className="project-dropdown" id={menuId} ref={panelRef}>
          <div className="project-options" role="group" aria-label={t.switchProject} aria-busy={list.state === 'loading'}>
            {list.state === 'loading' ? (
              <div className="project-options-loading" role="status" aria-label={t.projectLoading}>
                {PROJECT_LIST_SKELETON_ROWS.map((row) => (
                  <div key={row} className="project-option project-option--loading" aria-hidden="true">
                    <span className="po-dot" />
                    <span className="project-option-name skeleton" />
                  </div>
                ))}
              </div>
            ) : null}
            {items.map((item) => {
              const current = item.id === projectId;
              return (
                <div
                  key={item.id}
                  className={`project-option${current ? ' active' : ''}`}
                  aria-current={current ? 'true' : undefined}
                  onClick={() => void choose(item)}
                  title={item.name}
                >
                  <span className="po-dot" aria-hidden="true" />
                  <span className="project-option-name">{item.name}</span>
                </div>
              );
            })}
            {list.state === 'failed' ? <div className="dropdown-note">{t.projectListFailed}</div> : null}
            {switchError ? (
              <div className="dropdown-note" role="alert">
                {t.projectSwitchFailed(switchError)}
              </div>
            ) : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}
