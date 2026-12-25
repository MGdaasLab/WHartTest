/**
 * 代码仓库页（/app/projects/:projectId/repos）：项目的 Git 仓库登记表（设计稿 §8.4）。
 *
 * - 关联 / 编辑（保存即解析远端）、随时可解除关联（确认框列出受影响的进行中版本）。
 *   同步入口在版本控制页（版本行内的「同步」= 同步该版本绑定的全部仓库），Webhook 也是「版本 × 仓库」的
 *   （版本详情弹窗的锚点表）；「状态」列只读展示仓库行里服务端回写的同步状态（正常 / 异常 + 原因；版本同步与
 *   Webhook 后台同步都会写）。
 * - 行是页面的事实源。
 * - 写入口按服务端下发的 project.repo.manage 能力位渲染，只读用户看到的是没有写按钮的列表（前端不判权）。
 * - 弹窗内的失败显示在弹窗内；弹窗关闭后的结果提示走页面自己的 Toast（§8.2）。
 */
import { useCallback, useEffect, useState } from 'react';
// 直接引 host/Toast 而不经 host 桶文件：桶文件重导出 AppShell → projectRoutes → 本页，会成环（与 VersionsPage / OverviewPage 同一写法）。
import { routeLabel } from '../../../host/i18n';
import { ToastHost, useToasts } from '../../../host/Toast';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { Slot } from '../../../host/SlotRenderer';
import { useTheme } from '../../../host/ThemeProvider';
import { projectConfigApi } from '../shared/api';
import { configErrorMessage } from '../shared/configErrors';
import type { Repo } from '../shared/types';
import { useConfigCaps } from '../shared/useConfigCaps';
import { reposCopy } from './ReposPage.copy';
import { RepoDialog, UnlinkDialog, type RepoDialogState } from './ReposPage.dialogs';
import { ReposTable } from './ReposPage.parts';
import { ReposEmpty, ReposError, ReposSkeleton } from './ReposPage.states';
import '../shared/shared.css';
import './ReposPage.css';
import { Button } from 'antd';
import { Plus } from 'lucide-react';


const ROUTE_ID = 'project-repos';

/** 服务端的列表顺序：创建时间升序，并列按 id（§7.0）。本地展示沿用同一规则，重拉前后行序不跳。 */
function byCreatedAt(a: Repo, b: Repo): number {
  return Date.parse(a.createdAt) - Date.parse(b.createdAt) || a.id.localeCompare(b.id);
}

/**
 * 路由组件。页面本体按项目 id 重挂：切换项目（顶栏项目切换器 / 浏览器前进后退）时，目标项目若已在缓存里，
 * 门控直接放行、路由组件不会重挂，上一个项目的仓库行与开着的弹窗就会落进新项目。
 * 用 key 把整页状态归到当前项目名下——一切换就清空并回到加载态，迟到的响应落在已卸载的旧实例上。
 */
export function ReposPage() {
  const { projectId } = useProjectLayer();
  return <ReposPageBody key={projectId ?? ''} />;
}

function ReposPageBody() {
  const { projectId } = useProjectLayer();
  const { canRepo, canSecret } = useConfigCaps();
  const { language } = useTheme();
  const copy = reposCopy(language);
  const { toast, toasts } = useToasts();

  /** null = 尚未加载到（或尚未加载成功）。 */
  const [repos, setRepos] = useState<Repo[] | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [tick, setTick] = useState(0);
  /** null = 关闭。 */
  const [dialog, setDialog] = useState<RepoDialogState | null>(null);
  const [unlinking, setUnlinking] = useState<Repo | null>(null);

  const reload = useCallback(() => setTick((value) => value + 1), []);

  // 挂载与每次写操作之后拉列表；重拉不清空旧行，列表不闪骨架。
  useEffect(() => {
    if (!projectId) return undefined;
    let alive = true;
    setFailure(null);
    projectConfigApi
      .listRepos(projectId)
      .then((result) => {
        if (alive) setRepos(Array.isArray(result?.items) ? [...result.items].sort(byCreatedAt) : []);
      })
      .catch((err: unknown) => {
        if (alive) setFailure(err);
      });
    return () => {
      alive = false;
    };
  }, [projectId, tick]);

  const openCreate = () => setDialog({ mode: 'create' });

  const onSaved = (saved: Repo, mode: 'create' | 'edit') => {
    setDialog(null);
    reload();
    toast(mode === 'create' ? copy.linked(saved.name) : copy.saved(saved.name));
  };

  if (!projectId) return null;

  const loading = repos === null && failure === null;

  return (
    <div className="page project-config-page repos-page" data-page="project-repos">
      <header className="page-head">
        <h1 className="page-title">{routeLabel(language, ROUTE_ID, '代码仓库')}</h1>
        {canRepo ? (
          <div className="page-actions">
            <Button htmlType="button" onClick={openCreate} type="primary">
              <Plus size={15} /> {copy.link}
            </Button>
          </div>
        ) : null}
      </header>

      {failure ? <ReposError message={configErrorMessage(failure, language)} onRetry={reload} /> : null}
      {loading ? (
        <section className="panel repos-panel" role="status" aria-label={copy.loading}>
          <ReposSkeleton />
        </section>
      ) : null}
      {repos && repos.length === 0 ? (
        <section className="panel repos-panel">
          <ReposEmpty canManage={canRepo} onCreate={openCreate} />
        </section>
      ) : null}
      {repos && repos.length > 0 ? (
        <section className="panel repos-panel" aria-label={copy.listAria}>
          <ReposTable
            repos={repos}
            canManage={canRepo}
            onEdit={(repo) => setDialog({ mode: 'edit', repo })}
            onUnlink={setUnlinking}
          />
        </section>
      ) : null}

      <Slot id="project.config.section" contextData={{ scope: 'repos', projectId }} />
      <Slot id="project.page.tab" contextData={{ page: 'project-repos', projectId }} />

      {/* 一直挂载、用 state 切换：保存成功后父组件把 state 置 null，AppDialog 才能把焦点还给触发按钮。 */}
      <RepoDialog
        state={dialog}
        canSecret={canSecret}
        onClose={() => setDialog(null)}
        onSaved={onSaved}
      />
      <UnlinkDialog
        repo={unlinking}
        onClose={() => setUnlinking(null)}
        onConfirm={async (repo) => {
          if (!projectId) return;
          const result = await projectConfigApi.deleteRepo(projectId, repo.id);
          const affected = Array.isArray(result?.affectedVersions) ? result.affectedVersions.length : 0;
          toast(copy.unlinked(result.name ?? repo.name, affected));
          reload();
        }}
      />
      <ToastHost items={toasts} />
    </div>
  );
}
