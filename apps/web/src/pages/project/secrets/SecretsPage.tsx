/**
 * 凭据配置页（/app/projects/:projectId/secrets）：项目用到的一切密码类凭据（代码仓库令牌、数据库登录凭证、
 * 通用键值对），只写不读（设计稿 §8.3）。
 *
 * - 三类密文混在一张列表里：令牌（供代码仓库出站）、键值对（若干键 / 值，环境旧引用兼容）、
 *   数据库凭证（用户名 + 密码，供环境里的数据库配置直接选择）。新建先弹类型选择，再打开对应的表单弹窗；
 *   编辑按行的类别打开对应的弹窗。没有抽屉、没有详情弹窗——行里已有全部信息。
 * - 写入口按服务端下发的 project.secret.manage 能力位渲染，只读用户看到的是没有写按钮的列表（前端不判权）。
 * - 弹窗内的失败显示在弹窗内；弹窗关闭后的成功提示走页面自己的 Toast（§8.2）。
 */
import { useCallback, useEffect, useState } from 'react';
// 直接取 Toast 模块而不经 host/index.ts 桶文件：桶文件带出 AppShell → projectRoutes → 本页，成环。
import { ToastHost, useToasts } from '../../../host/Toast';
import { Slot } from '../../../host/SlotRenderer';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { useTheme } from '../../../host/ThemeProvider';
import { projectConfigApi } from '../shared/api';
import { configErrorMessage } from '../shared/configErrors';
import type { DatabaseSecret, KvSecret, Secret, TokenSecret } from '../shared/types';
import { useConfigCaps } from '../shared/useConfigCaps';
import { secretsCopy } from './SecretsPage.copy';
import { DatabaseSecretDialog } from './SecretsPage.database';
import { SecretDeleteDialog, SecretDialog } from './SecretsPage.dialogs';
import { KvSecretDialog, SecretKindDialog } from './SecretsPage.kv';
import { SecretsTable } from './SecretsPage.parts';
import { SecretsEmpty, SecretsError, SecretsSkeleton } from './SecretsPage.states';
import './SecretsPage.css';
import { Button } from 'antd';
import { KeyRound } from 'lucide-react';


/** 开着的弹窗：`pick` = 新建先选类型；其余是某个类别的表单弹窗（`secret` 为 null = 新建）。 */
type Dialog =
  | { kind: 'pick'; secret: null }
  | { kind: 'token'; secret: TokenSecret | null }
  | { kind: 'kv'; secret: KvSecret | null }
  | { kind: 'database'; secret: DatabaseSecret | null };

/**
 * 路由组件。页面本体按项目 id 重挂：切换项目（顶栏项目切换器 / 浏览器前进后退）时，目标项目若已在缓存里，
 * 门控直接放行、路由组件不会重挂，上一个项目的密钥行与开着的弹窗就会留在新项目的页面上。
 * 用 key 把整页状态归到当前项目名下——一切换就清空并回到加载态，迟到的响应落在已卸载的旧实例上。
 */
export function SecretsPage() {
  const { projectId } = useProjectLayer();
  return <SecretsPageBody key={projectId ?? ''} />;
}

function SecretsPageBody() {
  const { projectId } = useProjectLayer();
  const { canSecret } = useConfigCaps();
  const { language } = useTheme();
  const copy = secretsCopy(language);
  const { toast, toasts } = useToasts();

  const [secrets, setSecrets] = useState<Secret[] | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [tick, setTick] = useState(0);
  /** null = 关闭。 */
  const [dialog, setDialog] = useState<Dialog | null>(null);
  const [removing, setRemoving] = useState<Secret | null>(null);

  const reload = useCallback(() => setTick((value) => value + 1), []);

  // 挂载与每次写操作之后拉列表；写操作后的重拉不清空旧行，列表不闪骨架。失败则清空数据，回到带重试的错误态。
  useEffect(() => {
    if (!projectId) return undefined;
    let alive = true;
    setFailure(null);
    projectConfigApi
      .listSecrets(projectId)
      .then((result) => {
        if (alive) setSecrets(result.items);
      })
      .catch((err: unknown) => {
        if (alive) {
          setFailure(err);
          setSecrets(null);
        }
      });
    return () => {
      alive = false;
    };
  }, [projectId, tick]);

  const loading = secrets === null && failure === null;
  const openCreate = () => setDialog({ kind: 'pick', secret: null });
  const openEdit = (secret: Secret) => {
    if (secret.kind === 'kv') setDialog({ kind: 'kv', secret });
    else if (secret.kind === 'database') setDialog({ kind: 'database', secret });
    else setDialog({ kind: 'token', secret });
  };

  const onSaved = (saved: Secret) => {
    const wasEdit = dialog?.secret ?? null;
    setDialog(null);
    reload();
    toast(wasEdit ? copy.saved(saved.name) : copy.created(saved.name));
  };

  return (
    <div className="page project-config-page secrets-page" data-page="project-secrets">
      <header className="page-head">
        <h1 className="page-title">{copy.title}</h1>
        {canSecret ? (
          <div className="page-actions">
            <Button htmlType="button" onClick={openCreate} type="primary">
              <KeyRound size={15} /> {copy.create}
            </Button>
          </div>
        ) : null}
      </header>

      {failure ? <SecretsError message={configErrorMessage(failure, language)} onRetry={reload} /> : null}
      {loading ? (
        <section className="panel secrets-panel" role="status" aria-label={copy.loading}>
          <SecretsSkeleton />
        </section>
      ) : null}
      {secrets && secrets.length === 0 ? (
        <section className="panel secrets-panel">
          <SecretsEmpty canCreate={canSecret} onCreate={openCreate} />
        </section>
      ) : null}
      {secrets && secrets.length > 0 ? (
        <section className="panel secrets-panel" aria-label={copy.listAria}>
          <SecretsTable
            secrets={secrets}
            projectId={projectId ?? ''}
            canManage={canSecret}
            onEdit={openEdit}
            onDelete={setRemoving}
          />
        </section>
      ) : null}

      {projectId ? (
        <>
          <Slot id="project.config.section" contextData={{ scope: 'secrets', projectId }} />
          <Slot id="project.page.tab" contextData={{ page: 'project-secrets', projectId }} />
        </>
      ) : null}

      {/* 三个弹窗一直挂载、用 open 切换：保存成功后父组件把 open 置 false，AppDialog 才能把焦点还给触发按钮。
          类型选择排在两个表单弹窗之前：选了类型后它先关（焦点回到「新建密钥」）、表单弹窗再开（焦点落到第一个控件）。 */}
      <SecretKindDialog
        open={dialog?.kind === 'pick'}
        onClose={() => setDialog(null)}
        onPick={(kind) => setDialog({ kind, secret: null })}
      />
      <SecretDialog
        open={dialog?.kind === 'token'}
        secret={dialog?.kind === 'token' ? dialog.secret : null}
        onClose={() => setDialog(null)}
        onSaved={onSaved}
      />
      <KvSecretDialog
        open={dialog?.kind === 'kv'}
        secret={dialog?.kind === 'kv' ? dialog.secret : null}
        onClose={() => setDialog(null)}
        onSaved={onSaved}
      />
      <DatabaseSecretDialog
        open={dialog?.kind === 'database'}
        secret={dialog?.kind === 'database' ? dialog.secret : null}
        onClose={() => setDialog(null)}
        onSaved={onSaved}
      />
      <SecretDeleteDialog
        open={removing !== null}
        secret={removing}
        onClose={() => setRemoving(null)}
        onConfirm={async () => {
          if (!removing || !projectId) return;
          await projectConfigApi.deleteSecret(projectId, removing.id);
          toast(copy.deleted(removing.name));
          reload();
        }}
      />
      <ToastHost items={toasts} />
    </div>
  );
}
