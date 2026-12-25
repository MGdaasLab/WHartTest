/**
 * 项目层「项目配置」三页（基本信息 / 成员与角色 / 策略配置）共用的页框：页头（标题取路由表 + 宿主词典，页面不另写一份）、
 * 内滚的内容区、吸底的保存条（保存 / 重置，按脏检测启用）与两个项目层扩展槽位。
 * 分栏面板复用平台层项目管理页编辑弹框的（pages/projects/ProjectsPage.drawer.panes.tsx），面板样式也从抽屉的样式表来。
 * 页面只装配、不判权：三页的入口由路由表的 capability 门控，保存条是否可用只看草稿脏不脏。
 */
import React from 'react';
import { routeLabel, type Language } from '../../../host/i18n';
import { Slot } from '../../../host/SlotRenderer';
import { useTheme } from '../../../host/ThemeProvider';
import {
  PROJECT_MODULE_PATHS,
  moduleSegment,
  projectModuleLabel,
  type ProjectModuleId,
} from '../../../projectRouteMeta';
import '../../../pages/projects/ProjectsPage.drawer.css';
import './ProjectConfigFrame.css';
import { Button } from 'antd';


export interface ProjectConfigFrameCopy {
  save: string;
  reset: string;
  saving: string;
  /** 保存条左侧：有未保存的更改。 */
  unsaved: string;
  /** 项目信息尚未就绪时的占位。 */
  loading: string;
}

const FRAME_COPY: Record<Language, ProjectConfigFrameCopy> = {
  zh: { save: '保存', reset: '重置', saving: '保存中…', unsaved: '有未保存的更改', loading: '正在加载…' },
  en: { save: 'Save', reset: 'Reset', saving: 'Saving…', unsaved: 'Unsaved changes', loading: 'Loading…' },
};

export function projectConfigFrameCopy(language: Language): ProjectConfigFrameCopy {
  return FRAME_COPY[language];
}

export interface ProjectConfigFrameProps {
  /** 项目模块 id：页面根的 data-page、页头标题与扩展槽位的 page 键都从它来。 */
  moduleId: ProjectModuleId;
  projectId: string | null;
  dirty: boolean;
  busy: boolean;
  /** 阻止保存的原因（非空时保存禁用并显示在保存条）；没有则按脏检测显示「有未保存的更改」。 */
  blockedHint?: string | null;
  /** 就地展示的错误（保存失败等），在保存条上方。 */
  error?: string | null;
  /**
   * 是否持有本页的写能力位（缺省 true）：false 时不渲染保存 / 重置，面板按只读展示。
   * 写操作的最终判定仍在服务端，这里只决定显隐。
   */
  editable?: boolean;
  onSave: () => void;
  onReset: () => void;
  /** 页头与内容区之间的页签条（策略配置页）。 */
  tabs?: React.ReactNode;
  children: React.ReactNode;
}

export function ProjectConfigFrame({
  moduleId,
  projectId,
  dirty,
  busy,
  blockedHint = null,
  error = null,
  editable = true,
  onSave,
  onReset,
  tabs,
  children,
}: ProjectConfigFrameProps) {
  const { language } = useTheme();
  const copy = projectConfigFrameCopy(language);
  const scope = moduleSegment(PROJECT_MODULE_PATHS[moduleId]);
  const hint = blockedHint ?? (dirty ? copy.unsaved : '');
  return (
    <div className="page page--fixed project-config-page pc-form-page" data-page={moduleId}>
      <header className="page-head">
        <h1 className="page-title">{routeLabel(language, moduleId, projectModuleLabel(moduleId))}</h1>
      </header>
      {tabs}
      <div className="page-body pc-form-body">
        <div className="pc-form-content">{children}</div>
        {projectId ? (
          <>
            <Slot id="project.config.section" contextData={{ scope, projectId }} />
            <Slot id="project.page.tab" contextData={{ page: moduleId, projectId }} />
          </>
        ) : null}
      </div>
      {error ? (
        <div className="callout callout--danger pc-form-error" role="alert">
          {error}
        </div>
      ) : null}
      {editable ? (
        <div className="prj-drawer-foot pc-form-foot">
          <span className="prj-drawer-foot-note" aria-live="polite">
            {hint}
          </span>
          <Button className="btn" htmlType="button" disabled={!dirty || busy} onClick={onReset}>
            {copy.reset}
          </Button>
          <Button
            className="btn btn-primary"
            htmlType="button"
            disabled={!dirty || busy || blockedHint !== null}
            onClick={onSave}
           type="primary">
            {busy ? copy.saving : copy.save}
          </Button>
        </div>
      ) : null}
    </div>
  );
}
