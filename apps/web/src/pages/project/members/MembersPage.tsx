/**
 * 成员与角色页（/app/projects/:projectId/members）：项目成员、负责人与项目角色。候选人与成员的加载和编辑弹框同源
 * （候选人 GET /api/v1/projects/options 的 users、成员 GET …/members，草稿逻辑在 ProjectsPage.drawer.hooks.ts），
 * 分栏面板复用抽屉的 MembersTabPane，保存走成员同步（PUT …/members，整份替换）。
 * - 入口按服务端下发的 project.member.manage 能力位显隐（路由表 capability），页面内不再判权。
 * - 成员拉取失败不阻断编辑（与弹框同一口径），错误就地展示并可重试；「重置」丢弃草稿、以服务端为准。
 * - 保存成功后以服务端返回的成员回到干净态并广播项目变化：项目管理页列表重拉 membersByProject，弹框下次打开读到新值。
 */
import { useState } from 'react';
import { ToastHost, useToasts } from '../../../host/Toast';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { useTheme } from '../../../host/ThemeProvider';
import { notifyProjectChanged, projectsApi, useProjectPolicyOptions } from '../../projects/ProjectsPage.api';
import { useProjectMembersDraft } from '../../projects/ProjectsPage.drawer.hooks';
import { MembersTabPane } from '../../projects/ProjectsPage.drawer.panes';
import { PROJECTS_COPY } from '../../projects/ProjectsPage.i18n';
import { configErrorMessage } from '../shared/configErrors';
import { useConfigCaps } from '../shared/useConfigCaps';
import { ProjectConfigFrame, projectConfigFrameCopy } from '../settings/ProjectConfigFrame';
import { Button } from 'antd';


/**
 * 路由组件。页面本体按项目 id 重挂：切换项目时上一个项目的成员草稿不会留在新项目的页面上，
 * 迟到的成员响应落在已卸载的旧实例上。
 */
export function MembersPage() {
  const { projectId } = useProjectLayer();
  return <MembersPageBody key={projectId ?? ''} />;
}

function MembersPageBody() {
  const { projectId, project } = useProjectLayer();
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  const frameCopy = projectConfigFrameCopy(language);
  const { toast, toasts } = useToasts();
  /** project.member.manage：成员增删改的写能力位；只读用户不能改草稿。 */
  const { canManageMembers } = useConfigCaps();
  const draft = useProjectMembersDraft(project, []);
  const {
    data: options,
    loading: optionsLoading,
    error: optionsError,
    reload: reloadOptions,
  } = useProjectPolicyOptions(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    if (!project || !draft.dirty || busy || !canManageMembers) return;
    setBusy(true);
    setError(null);
    try {
      const result = await projectsApi.replaceMembers(project.id, draft.members);
      draft.accept(result.items);
      notifyProjectChanged({ id: project.id, name: project.name });
      toast(copy.toasts.membersSaved(result.projectName || project.name));
    } catch (err) {
      setError(configErrorMessage(err, language));
    } finally {
      setBusy(false);
    }
  };

  const reset = () => {
    setError(null);
    void draft.reload(true);
  };

  // 首次加载（还没有成员可显示）时给加载态；之后「重置」重拉期间照常显示现有成员，不闪空态。
  const loadingMembers = draft.loading && draft.members.length === 0 && draft.error === null;

  return (
    <ProjectConfigFrame
      moduleId="project-members"
      projectId={projectId}
      dirty={draft.dirty}
      busy={busy}
      error={error}
      editable={canManageMembers}
      onSave={() => void save()}
      onReset={reset}
    >
      {optionsLoading && !options ? <div className="prj-policy-note">{copy.drawer.optionsLoading}</div> : null}
      {optionsError && !options ? (
        <div className="callout callout--danger prj-options-banner" role="alert">
          <span>{optionsError}</span>
          <Button className="btn btn-sm" htmlType="button" onClick={() => void reloadOptions()} size="small">
            {copy.retry}
          </Button>
        </div>
      ) : null}
      {draft.error !== null ? (
        <div className="callout callout--danger prj-options-banner" role="alert">
          <span>{configErrorMessage(draft.error, language)}</span>
          <Button className="btn btn-sm" htmlType="button" onClick={() => void draft.reload()} size="small">
            {copy.retry}
          </Button>
        </div>
      ) : null}
      {loadingMembers ? (
        <div className="prj-policy-note" role="status">
          {frameCopy.loading}
        </div>
      ) : (
        <MembersTabPane
          members={draft.members}
          candidates={options?.users ?? []}
          canManage={canManageMembers}
          busy={busy}
          copy={copy}
          onChange={draft.setMembers}
        />
      )}
      <ToastHost items={toasts} />
    </ProjectConfigFrame>
  );
}
