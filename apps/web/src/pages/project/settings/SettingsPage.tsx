/**
 * 基本信息页（/app/projects/:projectId/settings）：项目名称 / 描述 / 状态，与平台层项目管理页的编辑弹框是同一份数据源
 * （PUT /api/v1/projects/{id}），分栏面板复用抽屉的 BasicTabPane。
 * - 入口按服务端下发的 project.edit 能力位显隐（路由表 capability），页面内不再判权。
 * - 保存成功后把服务端返回的项目写回项目层缓存并广播项目变化：项目管理页列表重拉，弹框下次打开读到新值
 *   （与项目管理页保存同一口径）；页面以服务端返回值回到干净态。
 * - 保存失败经 shared/configErrors.ts 映射双语；成功提示走页面自己的 Toast。
 */
import { useRef, useState } from 'react';
import { type InputRef } from 'antd';
import { ToastHost, useToasts } from '../../../host/Toast';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { useTheme } from '../../../host/ThemeProvider';
import { cacheProjects } from '../../../host/projectCache';
import {
  notifyProjectChanged,
  projectsApi,
  useProjectDisplayFlags,
} from '../../projects/ProjectsPage.api';
import { BasicTabPane } from '../../projects/ProjectsPage.drawer.panes';
import { PROJECTS_COPY } from '../../projects/ProjectsPage.i18n';
import type { Project, ProjectStatus } from '../../projects/ProjectsPage.types';
import { configErrorMessage } from '../shared/configErrors';
import { useConfigCaps } from '../shared/useConfigCaps';
import { ProjectConfigFrame, projectConfigFrameCopy } from './ProjectConfigFrame';

/**
 * 路由组件。页面本体按项目 id 重挂：切换项目（顶栏项目切换器 / 浏览器前进后退）时，目标项目若已在缓存里，
 * 门控直接放行、路由组件不会重挂，上一个项目的草稿就会留在新项目的页面上。
 */
export function SettingsPage() {
  const { projectId } = useProjectLayer();
  return <SettingsPageBody key={projectId ?? ''} />;
}

function SettingsPageBody() {
  const { projectId, project } = useProjectLayer();
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  const frameCopy = projectConfigFrameCopy(language);
  const { toast, toasts } = useToasts();
  /** project.edit：基本信息页的写能力位；只读用户看到的是不可编辑的表单。 */
  const { canEditProject } = useConfigCaps();
  /** project.archive：状态单选的写能力位，与平台层编辑抽屉同一口径。 */
  const { canArchive } = useProjectDisplayFlags();
  const nameInputRef = useRef<InputRef>(null);
  /** 上一次接受的项目（挂载时取门控给的项目，保存后取服务端返回值）：脏检测的基线。 */
  const [saved, setSaved] = useState<Project | null>(project);
  const [name, setName] = useState(project?.name ?? '');
  const [description, setDescription] = useState(project?.description ?? '');
  const [status, setStatus] = useState<ProjectStatus>(project?.status ?? 'active');
  const [nameInvalid, setNameInvalid] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const dirty =
    saved !== null && (name !== saved.name || description !== saved.description || status !== saved.status);

  const save = async () => {
    if (!saved || !dirty || busy || !canEditProject) return;
    const cleanName = name.trim();
    if (!cleanName) {
      setNameInvalid(true);
      setError(copy.errors.projectNameRequired);
      window.requestAnimationFrame(() => nameInputRef.current?.focus());
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const updated = await projectsApi.update(saved.id, {
        name: cleanName,
        description: description.trim(),
        status,
      });
      setSaved(updated);
      setName(updated.name);
      setDescription(updated.description);
      setStatus(updated.status);
      cacheProjects([updated]);
      notifyProjectChanged({ id: updated.id, name: updated.name });
      toast(copy.toasts.updated(updated.name));
    } catch (err) {
      setError(configErrorMessage(err, language));
    } finally {
      setBusy(false);
    }
  };

  const reset = () => {
    if (!saved) return;
    setName(saved.name);
    setDescription(saved.description);
    setStatus(saved.status);
    setNameInvalid(false);
    setError(null);
  };

  return (
    <ProjectConfigFrame
      moduleId="project-settings"
      projectId={projectId}
      dirty={dirty}
      busy={busy}
      error={error}
      editable={canEditProject}
      onSave={() => void save()}
      onReset={reset}
    >
      {saved ? (
        <BasicTabPane
          mode="edit"
          name={name}
          keyValue=""
          description={description}
          status={status}
          nameInvalid={nameInvalid}
          canEdit={canEditProject}
          canArchive={canArchive}
          busy={busy}
          nameInputRef={nameInputRef}
          copy={copy}
          onNameChange={(next) => {
            setName(next);
            if (nameInvalid && next.trim()) setNameInvalid(false);
            if (error) setError(null);
          }}
          // 编辑态不渲染项目标识（创建后不可修改），这个回调不会被调用。
          onKeyChange={() => {}}
          onDescriptionChange={setDescription}
          onStatusChange={setStatus}
        />
      ) : (
        <div className="prj-policy-note" role="status">
          {frameCopy.loading}
        </div>
      )}
      <ToastHost items={toasts} />
    </ProjectConfigFrame>
  );
}
