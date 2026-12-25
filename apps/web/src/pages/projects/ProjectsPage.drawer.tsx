import { Button, Form, Segmented, type InputRef } from 'antd';
/** 项目新建 / 编辑弹框（AppDialog）：基本信息、成员与工具/插件/大模型策略共用这一份表单编排。 */
import { useEffect, useId, useRef, useState } from 'react';
import { AppDialog } from '../../host/AppDialog';
import {
  ONBOARDING_PROJECT_TAB_EVENT,
  parseOnboardingProjectTabDetail,
} from '../../host/onboarding/onboarding';
import { useTheme, type Language } from '../../host/ThemeProvider';
import { ProviderDialog } from '../settings/panes/models/ProviderDialog';
import { ModelConfigEditor } from '../settings/panes/models/ModelConfigEditor';
import { describeError, useProjectPolicyOptions } from './ProjectsPage.api';
import { useProjectMembersDraft, useProjectModels, useProjectPolicyDraft } from './ProjectsPage.drawer.hooks';
import {
  BasicTabPane,
  MembersTabPane,
  ModelsTabPane,
  OutboundTabPane,
  PluginsTabPane,
  ToolsTabPane,
} from './ProjectsPage.drawer.panes';
import { PROJECTS_COPY } from './ProjectsPage.i18n';
import {
  cloneProjectPolicy,
  defaultProjectPolicy,
  missingEnabledPluginRules,
  type Project,
  type ProjectCreateDraft,
  type ProjectDialogTab,
  type ProjectEditDraft,
  type ProjectMember,
  type ProjectMemberDraft,
  type ProjectPolicy,
  type ProjectStatus,
} from './ProjectsPage.types';
import './ProjectsPage.drawer.css';


export interface ProjectDialogProps {
  mode: 'create' | 'edit';
  project: Project | null;
  initialMembers?: ProjectMember[];
  initialTab?: ProjectDialogTab;
  canEditBasic: boolean;
  canArchive: boolean;
  canManageMembers: boolean;
  canManagePolicy: boolean;
  currentUser: { id?: string; name?: string; displayName?: string } | null;
  onClose: () => void;
  onCreate: (draft: ProjectCreateDraft) => Promise<void>;
  onUpdate: (id: string, draft: ProjectEditDraft) => Promise<void>;
  onReplaceMembers: (id: string, members: ProjectMemberDraft[]) => Promise<void>;
  onUpdatePolicy: (id: string, policy: ProjectPolicy) => Promise<void>;
}

const TAB_ORDER: ProjectDialogTab[] = [
  'basic',
  'members',
  'tools',
  'plugins',
  'models',
  'outbound',
];

/** 目录未就绪时保存空的自定义插件范围的提示；项目层策略配置页与弹框同一口径（tests/shellAndProjectDrawerLow 锁着这里的定义）。 */
export const UNREADY_CUSTOM_PLUGINS_HINT: Record<Language, string> = {
  zh: '平台插件目录尚未加载完成，暂无法保存空的自定义插件范围；请等待加载或重试后再保存。',
  en: 'Plugin catalog is not loaded yet. Wait for loading or retry before saving an empty custom plugin scope.',
};

/** 成员草稿的初值：新建时把创建者预填为负责人（有成员管理权限且拿得到名字），编辑时用列表页的成员快照。 */
function initialMembersDraft(
  mode: 'create' | 'edit',
  currentUser: ProjectDialogProps['currentUser'],
  canManageMembers: boolean,
  snapshot: ProjectMember[] | undefined,
): ProjectMemberDraft[] {
  if (mode === 'create') {
    const creatorName = (currentUser?.name || currentUser?.displayName || '').trim();
    if (canManageMembers && creatorName) {
      return [
        {
          name: creatorName,
          userId: currentUser?.id ?? '',
          systemRole: '管理员',
          owner: true,
        },
      ];
    }
    return [];
  }
  return (snapshot ?? []).map((item) => ({ ...item }));
}

export function ProjectDialog({
  mode,
  project,
  initialMembers,
  initialTab = 'basic',
  canEditBasic,
  canArchive,
  canManageMembers,
  canManagePolicy,
  currentUser,
  onClose,
  onCreate,
  onUpdate,
  onReplaceMembers,
  onUpdatePolicy,
}: ProjectDialogProps) {
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  const formId = useId();
  const nameInputRef = useRef<InputRef>(null);

  const [tab, setTab] = useState<ProjectDialogTab>(initialTab);
  const [name, setName] = useState(project?.name ?? '');
  const [keyValue, setKeyValue] = useState('');
  const [description, setDescription] = useState(project?.description ?? '');
  const [status, setStatus] = useState<ProjectStatus>(project?.status ?? 'active');
  const [nameInvalid, setNameInvalid] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  /* 新手指引进入各页签步骤时派发切换事件，自动展示对应面板；非法 / 非白名单页签忽略。 */
  useEffect(() => {
    const handleTab = (event: Event) => {
      const detail = parseOnboardingProjectTabDetail(
        (event as CustomEvent<unknown>).detail,
      );
      if (!detail) return;
      setTab(detail.tab);
    };
    window.addEventListener(ONBOARDING_PROJECT_TAB_EVENT, handleTab);
    return () =>
      window.removeEventListener(ONBOARDING_PROJECT_TAB_EVENT, handleTab);
  }, []);

  const canEditProject = canEditBasic;
  const canSubmit = canEditProject || (mode === 'edit' && (canManageMembers || canManagePolicy));

  const {
    data: options,
    loading: optionsLoading,
    error: optionsError,
    reload: reloadOptions,
  } = useProjectPolicyOptions(canManageMembers || canManagePolicy);

  // 策略 / 成员 / 项目私有模型三份草稿的状态机与项目层的配置页（基本信息 / 成员与角色 / 策略配置）共用，
  // 编排在 ProjectsPage.drawer.hooks.ts；弹框只负责摆放分栏、嵌套弹窗与保存。
  const {
    policy,
    dirty: policyDirty,
    dirtyRef: policyDirtyRef,
    changePolicy: handlePolicyChange,
    amendPolicy,
  } = useProjectPolicyDraft(() =>
    mode === 'edit' && project ? cloneProjectPolicy(project.policy) : defaultProjectPolicy(),
  );
  const { members, dirtyRef: membersDirtyRef, setMembers } = useProjectMembersDraft(
    mode === 'edit' ? project : null,
    initialMembersDraft(mode, currentUser, canManageMembers, initialMembers),
    // 成员数据按能力位取（WHTEST-728）：无 member.manage 的调用方不发这次必 403 的取数。
    canManageMembers,
  );
  const models = useProjectModels({
    project: mode === 'edit' ? project : null,
    language,
    options,
    policy,
    onPolicyChange: handlePolicyChange,
    amendPolicy,
    describeError,
  });

  const willSubmitPolicy =
    canManagePolicy &&
    (canEditProject
      ? policyDirty
      : mode === 'edit' && (!canManageMembers || policyDirty));
  const hasUnreadyEmptyCustomPlugins =
    !options &&
    willSubmitPolicy &&
    policy.plugins.mode === 'custom' &&
    Object.keys(policy.plugins.pluginRules).length === 0;
  const displayError =
    error ?? (hasUnreadyEmptyCustomPlugins ? UNREADY_CUSTOM_PLUGINS_HINT[language] : null);
  const canDismissDialog = !busy && !models.modelEditorOpen && !models.deletingModel;
  const requestClose = () => {
    if (!canDismissDialog) return;
    onClose();
  };

  useEffect(() => {
    if (!options) return;
    setError((prev) =>
      prev === UNREADY_CUSTOM_PLUGINS_HINT.zh || prev === UNREADY_CUSTOM_PLUGINS_HINT.en
        ? null
        : prev,
    );
  }, [options]);

  // 新建项目抽屉的插件启用默认值（用户口径：创建项目时默认全部勾选）：目录就绪后把清单里平台已启用的
  // 插件全部补成「勾选启用」。只补草稿里还没有的条目——用户已手动勾 / 取消的选择不被晚到或重载的清单
  // 冲掉；编辑抽屉不走这里（按项目已保存策略回显）。经 changePolicy 记脏：这份默认与空授权基线不同，
  // 创建载荷要带上整份策略才能在服务端生效；清单为空或无可补条目时不动草稿、也不记脏。
  useEffect(() => {
    if (mode !== 'create' || !options || !canManagePolicy) return;
    const candidateIds = options.plugins
      .filter((plugin) => plugin.enabled)
      .map((plugin) => plugin.id);
    const additions = missingEnabledPluginRules(policy, candidateIds);
    if (!additions) return;
    handlePolicyChange({
      ...policy,
      plugins: {
        ...policy.plugins,
        pluginRules: { ...policy.plugins.pluginRules, ...additions },
      },
    });
  }, [mode, options, policy, canManagePolicy, handlePolicyChange]);

  const handleSubmit = async () => {
    if (!canSubmit || busy) return;
    if (hasUnreadyEmptyCustomPlugins) {
      setError(UNREADY_CUSTOM_PLUGINS_HINT[language]);
      setTab('plugins');
      return;
    }

    if (canEditProject) {
      const cleanName = name.trim();
      if (!cleanName) {
        setNameInvalid(true);
        setError(copy.errors.projectNameRequired);
        setTab('basic');
        window.requestAnimationFrame(() => nameInputRef.current?.focus());
        return;
      }
      const cleanKey = keyValue.trim().toLowerCase();
      if (mode === 'create' && cleanKey && !/^[a-z0-9-]+$/.test(cleanKey)) {
        setError(copy.errors.invalidProjectKey);
        setTab('basic');
        return;
      }

      setBusy(true);
      setError(null);
      try {
        if (mode === 'create') {
          await onCreate({
            name: cleanName,
            key: cleanKey,
            description: description.trim(),
            ...(canManageMembers && members.length > 0 ? { members } : {}),
            ...(canManagePolicy && policyDirtyRef.current ? { policy } : {}),
          });
        } else if (project) {
          await onUpdate(project.id, {
            name: cleanName,
            description: description.trim(),
            // 始终回填当前 status：没有 project.archive 时状态单选不可改，值没变就不要求归档点（服务端只在值变化时要）。
            status,
            ...(canManageMembers && membersDirtyRef.current ? { members } : {}),
            ...(canManagePolicy && policyDirtyRef.current ? { policy } : {}),
          });
        }
        onClose();
      } catch (err) {
        setError(describeError(err, language));
      } finally {
        setBusy(false);
      }
      return;
    }

    if (mode === 'edit' && project && (canManageMembers || canManagePolicy)) {
      setBusy(true);
      setError(null);
      try {
        if (canManageMembers && (!canManagePolicy || membersDirtyRef.current)) {
          await onReplaceMembers(project.id, members);
        }
        if (canManagePolicy && (!canManageMembers || policyDirtyRef.current)) {
          await onUpdatePolicy(project.id, policy);
        }
        onClose();
      } catch (err) {
        setError(describeError(err, language));
      } finally {
        setBusy(false);
      }
    }
  };

  let footHint = '';
  if (!canEditProject && mode === 'edit') {
    if (canManageMembers && !canManagePolicy) {
      footHint = copy.drawer.readonlyProjectHint;
    } else if (canManagePolicy && !canManageMembers) {
      footHint = copy.drawer.readonlyBasicForPolicyHint;
    } else if (canManagePolicy && canManageMembers && tab === 'basic') {
      footHint = copy.drawer.readonlyBasicForPolicyHint;
    }
  } else if (
    canEditProject &&
    !canManagePolicy &&
    (tab === 'tools' || tab === 'plugins' || tab === 'models' || tab === 'outbound')
  ) {
    footHint = copy.drawer.readonlyPolicyHint;
  }

  const titleText =
    mode === 'create' ? copy.drawer.createTitle : copy.drawer.editTitle(project?.name ?? '');

  return (
    <>
      <AppDialog
        open
        onClose={requestClose}
        title={titleText}
        size="lg"
        className="prj-dialog"
        busy={!canDismissDialog}
        footer={
          <div className="prj-dialog-foot">
            <span className="prj-dialog-foot-note">{footHint}</span>
            <Button className="btn" htmlType="button" disabled={!canDismissDialog} onClick={requestClose}>
              {copy.cancel}
            </Button>
            {canSubmit ? (
              <Button
                className="btn btn-primary"
                htmlType="submit"
                form={formId}
                data-onboarding={mode === 'create' ? 'project-create-submit' : undefined}
                disabled={busy || hasUnreadyEmptyCustomPlugins}
                type="primary"
              >
                {busy
                  ? copy.saving
                  : mode === 'create'
                    ? copy.createSubmit
                    : copy.saveChanges}
              </Button>
            ) : null}
          </div>
        }
      >
        <Form
          id={formId}
          className="prj-dialog-form"
          data-onboarding="project-dialog"
          onFinish={() => void handleSubmit()}
          noValidate
        >
          <Segmented<ProjectDialogTab>
            className="prj-dialog-tabs"
            aria-label={copy.drawer.tabsAria}
            value={tab}
            onChange={setTab}
            options={TAB_ORDER.map((tabId) => ({
              value: tabId,
              label: (
                <span data-onboarding={`project-tab-${tabId}`}>
                  {copy.drawer.tabs[tabId]}
                </span>
              ),
            }))}
          />

          <div className="prj-dialog-body">
            {optionsLoading &&
            !options &&
            ((tab === 'members' && canManageMembers) ||
              ((tab === 'tools' || tab === 'plugins' || tab === 'models' || tab === 'outbound') &&
                canManagePolicy)) ? (
              <div className="prj-policy-note">{copy.drawer.optionsLoading}</div>
            ) : null}
            {optionsError &&
            !options &&
            ((tab === 'members' && canManageMembers) ||
              ((tab === 'tools' || tab === 'plugins' || tab === 'models' || tab === 'outbound') &&
                canManagePolicy)) ? (
              <div className="callout callout--danger prj-options-banner">
                <span>{copy.drawer.optionsError}</span>
                <Button className="btn btn-sm" htmlType="button" onClick={() => void reloadOptions()} size="small">
                  {copy.retry}
                </Button>
              </div>
            ) : null}

            {tab === 'basic' ? (
              <BasicTabPane
                mode={mode}
                name={name}
                keyValue={keyValue}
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
                onKeyChange={setKeyValue}
                onDescriptionChange={setDescription}
                onStatusChange={setStatus}
              />
            ) : null}

            {tab === 'members' ? (
              <MembersTabPane
                members={members}
                candidates={options?.users ?? []}
                canManage={canManageMembers}
                busy={busy}
                copy={copy}
                onChange={setMembers}
              />
            ) : null}

            {tab === 'tools' ? (
              <ToolsTabPane
                policy={policy}
                options={options}
                canEdit={canManagePolicy}
                busy={busy}
                copy={copy}
                onChange={handlePolicyChange}
              />
            ) : null}

            {tab === 'plugins' ? (
              <PluginsTabPane
                policy={policy}
                options={options}
                canEdit={canManagePolicy}
                busy={busy}
                copy={copy}
                onChange={handlePolicyChange}
              />
            ) : null}

            {tab === 'models' ? (
              <ModelsTabPane
                mode={mode}
                archived={mode === 'edit' && project?.status === 'archived'}
                policy={policy}
                options={options}
                canEdit={canManagePolicy}
                busy={busy}
                copy={copy}
                onChange={handlePolicyChange}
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
            ) : null}

            {tab === 'outbound' ? (
              <OutboundTabPane
                policy={policy}
                canEdit={canManagePolicy}
                busy={busy}
                copy={copy}
                onChange={handlePolicyChange}
              />
            ) : null}

            {displayError ? (
              <div className="callout callout--danger prj-dialog-error" role="alert">
                {displayError}
              </div>
            ) : null}
          </div>
        </Form>
      </AppDialog>

      {mode === 'edit' && project ? (
        <>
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
        </>
      ) : null}

      <AppDialog
        open={models.deletingModel !== null}
        onClose={models.cancelDeleteProjectModel}
        title={models.deletingModel ? copy.drawer.models.deleteConfirmTitle(models.deletingModel.name) : ''}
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
              {models.deletingModelBusy ? copy.confirm.processing : copy.drawer.models.deleteConfirmAction}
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
  );
}
