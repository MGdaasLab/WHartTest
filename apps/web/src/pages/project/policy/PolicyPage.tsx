/**
 * 策略配置的四个子页（/app/projects/:projectId/policy/{tools,plugins,models,outbound}）：
 * 工具权限 / 插件权限 / 大模型 / 出网白名单，各复用编辑弹框的同名分栏面板（页内不再有页签）。
 * 四个 pane 改的策略字段互不相交：每页进入时以项目缓存里的服务端策略作快照（useProjectPolicyDraft 的基线），
 * 底部保存条只提「快照 + 本页字段改动」整份 PUT（PUT …/policy）；重置回到本页快照；
 * 跨子页切换各带各的快照，未保存的改动不会漏进别的子页。
 * 候选目录与弹框同源（useProjectPolicyOptions → GET /api/v1/projects/options）。
 * 大模型子页（WHTEST-1264）：项目私有模型的新建 / 编辑 / 启停 / 测试 / 删除是即时动作，不经保存条，
 * 状态机与弹框共用（ProjectsPage.drawer.hooks.ts 的 useProjectModels），弹窗与弹框同一套；
 * 出网白名单子页（WHTEST-1092）与弹框共用 OutboundTabPane，写的是同一份 policy.outbound。
 * - 入口按服务端下发的 project.policy.view 能力位显隐（路由表 capability，四个子页同一查看点），页面内不再判权；
 *   保存条按 project.policy.manage 显隐。
 * - 平台插件目录未就绪时不允许保存空的自定义插件范围（fail-closed，与弹框同一口径）：只拦插件权限子页，
 *   其余子页不写 plugins 字段，保存不受它影响。
 * - 保存成功后以服务端返回的策略回到干净态，并把项目写回项目层缓存、广播项目变化：抽屉下次打开读到新值。
 * - 旧单页路径 /policy 由 PolicyRedirect（隐藏路由 project-policy）重定向到工具权限子页，深链兼容、不发写请求。
 */
import { useEffect, useState } from 'react';
import { AppDialog } from '../../../host/AppDialog';
import { ToastHost, useToasts } from '../../../host/Toast';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { useTheme } from '../../../host/ThemeProvider';
import { cacheProjects } from '../../../host/projectCache';
import { navigate } from '../../../router';
import { UNREADY_CUSTOM_PLUGINS_HINT } from '../../projects/ProjectsPage.drawer';
import { useProjectModels, useProjectPolicyDraft, type ProjectPolicyDraft } from '../../projects/ProjectsPage.drawer.hooks';
import {
  ModelsTabPane,
  OutboundTabPane,
  PluginsTabPane,
  ToolsTabPane,
  type PolicyPaneSharedProps,
} from '../../projects/ProjectsPage.drawer.panes';
import { notifyProjectChanged, projectsApi, useProjectPolicyOptions } from '../../projects/ProjectsPage.api';
import { PROJECTS_COPY, type ProjectsCopy } from '../../projects/ProjectsPage.i18n';
import { cloneProjectPolicy, defaultProjectPolicy, type ProjectPolicyOptions } from '../../projects/ProjectsPage.types';
import { ModelConfigEditor } from '../../settings/panes/models/ModelConfigEditor';
import { ProviderDialog } from '../../settings/panes/models/ProviderDialog';
import { configErrorMessage } from '../shared/configErrors';
import { useConfigCaps } from '../shared/useConfigCaps';
import { ProjectConfigFrame, projectConfigFrameCopy } from '../settings/ProjectConfigFrame';
import { projectPath, type ProjectModuleId } from '../../../projectRouteMeta';
import { Button } from 'antd';


type PolicyPane = 'tools' | 'plugins' | 'models' | 'outbound';

/** 子页 → 路由模块 id：页头标题、data-page 与扩展槽位都从它来（ProjectConfigFrame 按它取双语标题）。 */
const POLICY_MODULE_IDS: Record<PolicyPane, ProjectModuleId> = {
  tools: 'project-policy-tools',
  plugins: 'project-policy-plugins',
  models: 'project-policy-models',
  outbound: 'project-policy-outbound',
};

/* ---------- 路由组件：页面本体按项目 id 重挂，切换项目时上一个项目的策略草稿与开着的模型弹窗不会留在新项目的页面上。 ---------- */

export function PolicyToolsPage() {
  const { projectId } = useProjectLayer();
  return <PolicyPageBody pane="tools" key={projectId ?? ''} />;
}

export function PolicyPluginsPage() {
  const { projectId } = useProjectLayer();
  return <PolicyPageBody pane="plugins" key={projectId ?? ''} />;
}

export function PolicyOutboundPage() {
  const { projectId } = useProjectLayer();
  return <PolicyPageBody pane="outbound" key={projectId ?? ''} />;
}

export function PolicyModelsPage() {
  const { projectId } = useProjectLayer();
  return <PolicyModelsPageBody key={projectId ?? ''} />;
}

/**
 * 旧单页 /policy（隐藏路由 project-policy）的重定向：落到工具权限子页（replace 历史，
 * 回退键不会再回到重定向页），页面自身不渲染任何策略内容、不发写请求。
 */
export function PolicyRedirect() {
  const { projectId } = useProjectLayer();
  const { language } = useTheme();
  const frameCopy = projectConfigFrameCopy(language);
  useEffect(() => {
    if (projectId) navigate(projectPath(projectId, 'project-policy-tools'), true);
  }, [projectId]);
  return (
    <div className="prj-policy-note" role="status">
      {frameCopy.loading}
    </div>
  );
}

/* ---------- 页面本体 ---------- */

/**
 * 保存链路（四个子页同一条）：PUT …/policy 整份提交「快照 + 本页字段改动」，成功后以服务端返回的策略
 * 回到干净态并把项目写回项目层缓存、广播项目变化（抽屉 / 列表下次打开读到新值）。
 */
function usePolicyPageSave(draft: ProjectPolicyDraft, blockedHint: string | null, canManagePolicy: boolean) {
  const { project } = useProjectLayer();
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  const { toast, toasts } = useToasts();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    if (!project || !draft.dirty || busy || blockedHint || !canManagePolicy) return;
    setBusy(true);
    setError(null);
    try {
      const updated = await projectsApi.updatePolicy(project.id, draft.policy);
      draft.acceptPolicy(updated.policy);
      cacheProjects([updated]);
      notifyProjectChanged({ id: updated.id, name: updated.name });
      toast(copy.toasts.policySaved(updated.name));
    } catch (err) {
      setError(configErrorMessage(err, language));
    } finally {
      setBusy(false);
    }
  };

  return { busy, error, save, toasts, copy, language };
}

/** 候选目录的就绪状态条：未就绪提示与取数失败的重试横幅（弹框同源的目录，四个子页都可能要用）。 */
function PolicyOptionsState({
  options,
  optionsLoading,
  optionsError,
  onRetry,
  copy,
}: {
  options: ProjectPolicyOptions | null;
  optionsLoading: boolean;
  optionsError: string | null;
  onRetry: () => void;
  copy: ProjectsCopy;
}) {
  return (
    <>
      {optionsLoading && !options ? <div className="prj-policy-note">{copy.drawer.optionsLoading}</div> : null}
      {optionsError && !options ? (
        <div className="callout callout--danger prj-options-banner" role="alert">
          <span>{optionsError}</span>
          <Button className="btn btn-sm" htmlType="button" onClick={onRetry} size="small">
            {copy.retry}
          </Button>
        </div>
      ) : null}
    </>
  );
}

/**
 * 工具权限 / 插件权限 / 出网白名单三个子页的公共本体：一页一个 pane，页头标题取各自条目名
 * （ProjectConfigFrame 按 moduleId 取路由表 + 宿主词典），页内没有页签。
 */
function PolicyPageBody({ pane }: { pane: Exclude<PolicyPane, 'models'> }) {
  const { projectId, project } = useProjectLayer();
  const { language } = useTheme();
  const frameCopy = projectConfigFrameCopy(language);
  /** project.policy.manage：本子页字段的写能力位，保存条据此显隐。 */
  const { canManagePolicy } = useConfigCaps();

  const {
    data: options,
    loading: optionsLoading,
    error: optionsError,
    reload: reloadOptions,
  } = useProjectPolicyOptions(true);
  // 进入本子页时的策略快照：基线取自门控拉到的项目详情（服务端数据），保存 / 重置都只相对它。
  const draft = useProjectPolicyDraft(() =>
    project ? cloneProjectPolicy(project.policy) : defaultProjectPolicy(),
  );

  // 目录未就绪 + 插件权限子页的草稿已是空的自定义插件范围：保存会把「什么都不启用」写进去，先拦住（弹框同一口径）。
  // 只有本子页写 plugins 字段，其余两个子页保存的是快照原值，不受此拦截影响。
  const blockedHint =
    pane === 'plugins' &&
    !options &&
    draft.dirty &&
    draft.policy.plugins.mode === 'custom' &&
    Object.keys(draft.policy.plugins.pluginRules).length === 0
      ? UNREADY_CUSTOM_PLUGINS_HINT[language]
      : null;

  const { busy, error, save, toasts, copy } = usePolicyPageSave(draft, blockedHint, canManagePolicy);

  const panelProps: PolicyPaneSharedProps = {
    policy: draft.policy,
    options,
    canEdit: canManagePolicy,
    busy,
    copy,
    onChange: draft.changePolicy,
  };

  return (
    <ProjectConfigFrame
      moduleId={POLICY_MODULE_IDS[pane]}
      projectId={projectId}
      dirty={draft.dirty}
      busy={busy}
      blockedHint={blockedHint}
      error={error}
      editable={canManagePolicy}
      onSave={() => void save()}
      onReset={draft.resetPolicy}
    >
      {project ? (
        <>
          <PolicyOptionsState
            options={options}
            optionsLoading={optionsLoading}
            optionsError={optionsError}
            onRetry={() => void reloadOptions()}
            copy={copy}
          />

          <div className="prj-pane-stack">
            {pane === 'tools' ? <ToolsTabPane {...panelProps} /> : null}
            {pane === 'plugins' ? <PluginsTabPane {...panelProps} /> : null}
            {pane === 'outbound' ? <OutboundTabPane {...panelProps} /> : null}
          </div>
        </>
      ) : (
        <div className="prj-policy-note" role="status">
          {frameCopy.loading}
        </div>
      )}
      <ToastHost items={toasts} />
    </ProjectConfigFrame>
  );
}

/**
 * 大模型子页：范围草稿与另三个子页同一条快照 / 保存链路，外加项目私有模型池
 * （useProjectModels：增删改测都是即时动作不经保存条）与它的三个弹窗（弹框同一套）。
 */
function PolicyModelsPageBody() {
  const { projectId, project } = useProjectLayer();
  const { language } = useTheme();
  const frameCopy = projectConfigFrameCopy(language);
  /** project.policy.manage：模型范围的写能力位与项目模型池的写入口显隐。 */
  const { canManagePolicy } = useConfigCaps();

  const {
    data: options,
    loading: optionsLoading,
    error: optionsError,
    reload: reloadOptions,
  } = useProjectPolicyOptions(true);
  const draft = useProjectPolicyDraft(() =>
    project ? cloneProjectPolicy(project.policy) : defaultProjectPolicy(),
  );
  const { busy, error, save, toasts, copy } = usePolicyPageSave(draft, null, canManagePolicy);
  const models = useProjectModels({
    project,
    language,
    options,
    policy: draft.policy,
    onPolicyChange: draft.changePolicy,
    amendPolicy: draft.amendPolicy,
    describeError: configErrorMessage,
  });

  const panelProps: PolicyPaneSharedProps = {
    policy: draft.policy,
    options,
    canEdit: canManagePolicy,
    busy,
    copy,
    onChange: draft.changePolicy,
  };

  return (
    <ProjectConfigFrame
      moduleId={POLICY_MODULE_IDS.models}
      projectId={projectId}
      dirty={draft.dirty}
      busy={busy}
      error={error}
      editable={canManagePolicy}
      onSave={() => void save()}
      onReset={draft.resetPolicy}
    >
      {project ? (
        <>
          <PolicyOptionsState
            options={options}
            optionsLoading={optionsLoading}
            optionsError={optionsError}
            onRetry={() => void reloadOptions()}
            copy={copy}
          />

          <div className="prj-pane-stack">
            <ModelsTabPane
              {...panelProps}
              mode="edit"
              archived={project.status === 'archived'}
              projectModels={models.projectModels}
              projectModelsLoading={models.projectModelsLoading}
              projectModelsError={models.projectModelsError}
              togglingModelId={models.togglingModelId}
              testingModelId={models.testingModelId}
              testResultsById={models.testResultsById}
              onRetryProjectModels={() => void models.reloadProjectModels()}
              onAddProjectModel={models.openCreateProjectProvider}
              onEditProjectModel={models.openEditProjectModel}
              onToggleProjectModel={(record, enabled) => void models.toggleProjectModel(record, enabled)}
              onTestProjectModel={(record) => void models.testProjectModel(record)}
              onDeleteProjectModel={models.requestDeleteProjectModel}
            />
          </div>

          {/* 项目私有模型的三个弹窗：与弹框同一套（添加供应商 / 编辑器与删除确认都渲染在页面根下，不嵌在表单里）。 */}
          {/* 添加供应商（WHTEST-1264）：模型配置页同款 ProviderDialog；项目侧必须勾选模型，
              提交时拆成 N 条项目模型（保存链路仍是 /api/v1/projects/{id}/models）。 */}
          <ProviderDialog
            open={models.providerDialogOpen}
            mode="create"
            initial={null}
            saving={models.providerDialogSaving}
            error={models.providerDialogError}
            createRequiresModels
            onFetchModels={async (draft) => (await models.fetchProviderRemoteModels?.(draft)) ?? []}
            onSubmit={(draft, _selectedIds, selectedModels) =>
              void models.submitProjectProvider(draft, selectedModels ?? [])
            }
            onClose={models.closeProviderDialog}
          />
          <ModelConfigEditor
            open={models.modelEditorOpen}
            mode={models.modelEditorMode}
            initial={models.modelDraftInitial}
            providers={models.modelProviders}
            allModels={models.fallbackPoolModels}
            editing={models.editingModel}
            saving={models.modelEditorSaving}
            error={models.modelEditorError}
            hideDefaultToggle
            editTitle={copy.drawer.models.editModalTitle}
            onTestDraft={models.testDraftProjectModel}
            onFetchRemoteModels={models.fetchRemoteProjectModels}
            onClose={models.closeModelEditor}
            onSubmit={(draft) => void models.submitProjectModel(draft)}
          />
          <AppDialog
            open={models.deletingModel !== null}
            onClose={models.cancelDeleteProjectModel}
            title={
              models.deletingModel ? copy.drawer.models.deleteConfirmTitle(models.deletingModel.name) : ''
            }
            size="sm"
            busy={models.deletingModelBusy}
            footer={
              <div className="prj-delete-confirm-foot">
                <Button
                  className="btn"
                  htmlType="button"
                  autoFocus
                  disabled={models.deletingModelBusy}
                  onClick={models.cancelDeleteProjectModel}
                >
                  {copy.cancel}
                </Button>
                <Button
                  className="btn btn-danger"
                  htmlType="button"
                  disabled={models.deletingModelBusy}
                  onClick={() => void models.confirmDeleteProjectModel()}
                 danger>
                  {models.deletingModelBusy
                    ? copy.confirm.processing
                    : copy.drawer.models.deleteConfirmAction}
                </Button>
              </div>
            }
          >
            <p className="prj-delete-confirm-desc">{copy.drawer.models.deleteConfirmDesc}</p>
            {models.deletingModelError ? (
              <div className="callout callout--danger prj-drawer-error" role="alert">
                {models.deletingModelError}
              </div>
            ) : null}
          </AppDialog>
        </>
      ) : (
        <div className="prj-policy-note" role="status">
          {frameCopy.loading}
        </div>
      )}
      <ToastHost items={toasts} />
    </ProjectConfigFrame>
  );
}
