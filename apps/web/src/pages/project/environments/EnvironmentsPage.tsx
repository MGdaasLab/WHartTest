import { useCallback, useEffect, useState } from 'react';
import { ToastHost, useToasts } from '../../../host/Toast';
import { Slot } from '../../../host/SlotRenderer';
import { useCapability } from '../../../host/CompositionProvider';
import { routeLabel, shellCopy } from '../../../host/i18n';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { useTheme } from '../../../host/ThemeProvider';
import { projectConfigApi } from '../shared/api';
import { configErrorMessage } from '../shared/configErrors';
import type { Environment, EnvironmentGlobal, EnvironmentList, Secret } from '../shared/types';
import '../shared/shared.css';
import { environmentsCopy, savedWarningToast } from './EnvironmentsPage.copy';
import {
  EnvironmentDialog,
  GlobalEnvironmentDialog,
  RemoveEnvironmentDialog,
} from './EnvironmentsPage.dialogs';
import {
  EnvironmentsEmpty,
  EnvironmentsError,
  EnvironmentsSkeleton,
  EnvironmentsTable,
  GlobalCard,
} from './EnvironmentsPage.parts';
import './EnvironmentsPage.css';
import { Button } from 'antd';
import { Plus } from 'lucide-react';


type DialogState = { environment: Environment | null } | null;

export function EnvironmentsPage() {
  const { projectId } = useProjectLayer();
  return <EnvironmentsPageBody key={projectId ?? ''} />;
}

function EnvironmentsPageBody() {
  const { projectId } = useProjectLayer();
  const { language } = useTheme();
  const copy = environmentsCopy(language);
  const canManage = useCapability('project.environment.manage');
  const { toast, toasts } = useToasts();

  const [data, setData] = useState<EnvironmentList | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [tick, setTick] = useState(0);
  const [dialog, setDialog] = useState<DialogState>(null);
  const [globalOpen, setGlobalOpen] = useState(false);
  const [removing, setRemoving] = useState<Environment | null>(null);
  const [secrets, setSecrets] = useState<Secret[]>([]);
  const [secretsError, setSecretsError] = useState<unknown>(null);

  const reload = useCallback(() => setTick((value) => value + 1), []);

  useEffect(() => {
    if (!projectId) return undefined;
    let alive = true;
    setFailure(null);
    projectConfigApi
      .listEnvironments(projectId)
      .then((result) => {
        if (alive) setData(result);
      })
      .catch((err: unknown) => {
        if (alive) {
          setFailure(err);
          setData(null);
        }
      });
    return () => {
      alive = false;
    };
  }, [projectId, tick]);

  useEffect(() => {
    if (!projectId) return undefined;
    let alive = true;
    projectConfigApi
      .listSecrets(projectId)
      .then((result) => {
        if (alive) {
          setSecrets(result.items);
          setSecretsError(null);
        }
      })
      .catch((err: unknown) => {
        if (alive) setSecretsError(err);
      });
    return () => {
      alive = false;
    };
  }, [projectId]);

  const loading = data === null && failure === null;
  const global: EnvironmentGlobal = data?.global ?? {
    variables: [],
    headers: [],
    updatedBy: '',
    updatedByName: '',
    updatedAt: '',
  };

  const setDefault = async (item: Environment) => {
    if (!projectId) return;
    try {
      await projectConfigApi.setDefaultEnvironment(projectId, item.id);
      reload();
      toast(copy.defaultSet(item.name));
    } catch (err) {
      toast(configErrorMessage(err, language), 'error');
    }
  };

  const remove = async () => {
    if (!projectId || !removing) return;
    const target = removing;
    await projectConfigApi.deleteEnvironment(projectId, target.id);
    setRemoving(null);
    reload();
    toast(copy.deleted(target.name));
  };

  return (
    <div className="page project-config-page envs-page" data-page="project-environments">
      <header className="page-head">
        <h1 className="page-title">{routeLabel(language, 'project-environments', copy.title)}</h1>
        {canManage ? (
          <div className="page-actions">
            <Button
              htmlType="button"
              onClick={() => setDialog({ environment: null })}
             type="primary">
              <Plus size={15} /> {copy.create}
            </Button>
          </div>
        ) : null}
      </header>

      {failure ? (
        <EnvironmentsError
          message={configErrorMessage(failure, language)}
          retryLabel={copy.retry}
          onRetry={reload}
        />
      ) : null}
      {loading ? (
        <section className="panel envs-panel" role="status" aria-label={copy.loading}>
          <EnvironmentsSkeleton />
        </section>
      ) : null}
      {data ? (
        <GlobalCard
          global={global}
          copy={copy}
          canManage={canManage}
          onEdit={() => setGlobalOpen(true)}
        />
      ) : null}
      {data && data.items.length === 0 ? (
        <EnvironmentsEmpty
          copy={copy}
          canManage={canManage}
          onCreate={() => setDialog({ environment: null })}
        />
      ) : null}
      {data && data.items.length > 0 ? (
        <section className="panel envs-panel" aria-label={copy.title}>
          <EnvironmentsTable
            items={data.items}
            copy={copy}
            canManage={canManage}
            onEdit={(environment) => setDialog({ environment })}
            onRemove={setRemoving}
            onSetDefault={(environment) => void setDefault(environment)}
          />
        </section>
      ) : null}

      {projectId ? (
        <>
          <Slot id="project.config.section" contextData={{ scope: 'environments', projectId }} />
          <Slot id="project.page.tab" contextData={{ page: 'project-environments', projectId }} />
        </>
      ) : null}

      {projectId && dialog ? (
        <EnvironmentDialog
          key={dialog.environment?.id ?? 'new'}
          open
          environment={dialog.environment}
          projectId={projectId}
          secrets={secrets}
          secretsError={secretsError}
          copy={copy}
          language={language}
          onClose={() => setDialog(null)}
          onSaved={(saved, created, warnings) => {
            reload();
            setDialog(null);
            if (warnings?.length) {
              // 保存成功但带出网白名单提示：警示 toast 点名「策略配置 › 出网白名单」，列表行图标常驻兜底。
              toast(savedWarningToast(copy, saved.name, warnings[0]), 'warning');
              return;
            }
            toast(created ? copy.created(saved.name) : copy.saved(saved.name));
          }}
        />
      ) : null}
      {projectId ? (
        <GlobalEnvironmentDialog
          key={global.updatedAt || 'global-new'}
          open={globalOpen}
          global={global}
          projectId={projectId}
          copy={copy}
          language={language}
          onClose={() => setGlobalOpen(false)}
          onSaved={() => {
            setGlobalOpen(false);
            reload();
            toast(copy.globalSaved);
          }}
        />
      ) : null}
      <RemoveEnvironmentDialog
        environment={removing}
        copy={copy}
        cancelLabel={shellCopy(language).cancel}
        onClose={() => setRemoving(null)}
        onConfirm={remove}
      />
      <ToastHost items={toasts} />
    </div>
  );
}
