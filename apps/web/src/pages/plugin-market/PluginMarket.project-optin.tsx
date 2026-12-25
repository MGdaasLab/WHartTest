/**
 * 项目级插件（scope: project）在插件市场启用后的按项目一键授权弹窗。
 *
 * 背景：WHartTest 对项目级插件实行按项目勾选生效（opt-in），避免在插件市场启用后无感侵入每个项目侧栏。
 * 该弹窗在启用项目级插件后自动弹出（亦可在插件详情抽屉随时唤起），让管理员一步勾选要同步开启的项目。
 */
import { useEffect, useMemo, useState } from 'react';
import { useTheme, type Language } from '../../host/ThemeProvider';
import { APP_BASE, navigate } from '../../router';
import { projectsApi } from '../projects/ProjectsPage.api';
import type { Project } from '../projects/ProjectsPage.types';
import { describeError } from './PluginMarket.api';
import { diffOptInProjects, saveOptInChanges } from './PluginMarket.optinSave';
import { DialogError, ModalShell } from './PluginMarket.states';
import { EmptyData } from '../../components/empty';
import { Button, Checkbox, Tag } from 'antd';


interface OptInCopy {
  title: (name: string) => string;
  subtitle: string;
  intro: string;
  loading: string;
  emptyTitle: string;
  emptyDesc: string;
  goProjects: string;
  selectAll: string;
  clearAll: string;
  enabledTag: string;
  skip: string;
  apply: (count: number) => string;
  applyNoChange: string;
  saving: string;
  summary: (selected: number, total: number) => string;
  savedToast: (pluginName: string, enabledCount: number) => string;
  partialSaved: (applied: number) => string;
}

const COPY: Record<Language, OptInCopy> = {
  zh: {
    title: (name) => `为项目开启「${name}」`,
    subtitle: '项目级插件按项目勾选生效',
    intro: '选择需要启用该插件的进行中项目；未勾选的项目不受影响，后续也可在「项目管理 › 编辑 › 插件管理」调整。',
    loading: '正在读取项目列表…',
    emptyTitle: '当前暂无进行中的项目',
    emptyDesc: '前往项目管理新建项目时，在「插件管理」页签勾选该插件即可启用。',
    goProjects: '前往项目管理',
    selectAll: '全选',
    clearAll: '清空',
    enabledTag: '已开启',
    skip: '稍后配置',
    apply: (count) => `应用变更（${count} 个项目）`,
    applyNoChange: '完成',
    saving: '保存中…',
    summary: (selected, total) => `已选 ${selected} / ${total} 个项目`,
    savedToast: (pluginName, enabledCount) =>
      enabledCount > 0
        ? `已为 ${enabledCount} 个项目启用「${pluginName}」`
        : `已更新「${pluginName}」的项目启用范围`,
    partialSaved: (applied) => `其中 ${applied} 个项目已保存，其余未生效，请重试。`,
  },
  en: {
    title: (name) => `Enable "${name}" in Projects`,
    subtitle: 'Project-scoped opt-in',
    intro:
      'Choose active projects where this plugin should be available. You can adjust this anytime under Projects › Edit › Plugins.',
    loading: 'Loading projects…',
    emptyTitle: 'No active projects yet',
    emptyDesc: 'Create a project in Projects and enable this plugin under its Plugins policy tab.',
    goProjects: 'Go to Projects',
    selectAll: 'Select all',
    clearAll: 'Clear',
    enabledTag: 'Enabled',
    skip: 'Configure later',
    apply: (count) => `Apply (${count})`,
    applyNoChange: 'Done',
    saving: 'Saving…',
    summary: (selected, total) => `${selected} / ${total} selected`,
    savedToast: (pluginName, enabledCount) =>
      enabledCount > 0
        ? `Enabled "${pluginName}" for ${enabledCount} project(s)`
        : `Updated project opt-in for "${pluginName}"`,
    partialSaved: (applied) =>
      `${applied} project(s) already saved; the rest were not applied. Please retry.`,
  },
};

export interface ProjectOptInDialogProps {
  pluginId: string;
  pluginName: string;
  /** true 表示刚从插件市场启用后自动唤起：若尚无任何项目开启，默认预选全部进行中项目减少一次点击。 */
  initialAutoPrompt?: boolean;
  onClose: () => void;
  onApplied: (message: string) => void;
}

export function ProjectOptInDialog({
  pluginId,
  pluginName,
  initialAutoPrompt = false,
  onClose,
  onApplied,
}: ProjectOptInDialogProps) {
  const { language } = useTheme();
  const c = COPY[language];

  const [projects, setProjects] = useState<Project[]>([]);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    setError(null);
    projectsApi
      .list({ status: 'active', keyword: '' })
      .then((res) => {
        if (!alive) return;
        const active = res.items.filter((p) => p.status !== 'archived');
        setProjects(active);
        const alreadyEnabled = active
          .filter((p) => Boolean(p.policy.plugins.pluginRules[pluginId]?.enabled))
          .map((p) => p.id);
        if (initialAutoPrompt && alreadyEnabled.length === 0 && active.length > 0) {
          setSelected(new Set(active.map((p) => p.id)));
        } else {
          setSelected(new Set(alreadyEnabled));
        }
      })
      .catch((err) => {
        if (alive) setError(describeError(err, language));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [pluginId, initialAutoPrompt, language]);

  const changedProjects = useMemo(
    () => diffOptInProjects(projects, pluginId, selected),
    [projects, pluginId, selected],
  );

  const toggleProject = (id: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const handleSave = async () => {
    if (changedProjects.length === 0) {
      onClose();
      return;
    }
    setSaving(true);
    setError(null);
    // 增量提交（WHTEST-752）：每个项目只改这一条插件规则，服务端按现值合并，
    // 不再 PUT 打开弹窗时的整份旧策略，他人对模型/节点/MCP 的并发修改不被覆盖。
    const result = await saveOptInChanges(changedProjects, pluginId, selected, {
      updatePluginRule: (id, pid, enabled) => projectsApi.updatePluginRule(id, pid, enabled),
      listActiveProjects: async () => {
        const res = await projectsApi.list({ status: 'active', keyword: '' });
        return res.items.filter((p) => p.status !== 'archived');
      },
    });
    if (!result.failed) {
      // WHTEST-777：applied 是写入总数（开启+关闭），「已为 N 个项目启用」只能数差量里
      // 真正开启（被勾选）的项目；成功时全部差量已写入。纯取消勾选时为 0，落到通用「已更新…启用范围」文案。
      onApplied(c.savedToast(pluginName, changedProjects.filter((p) => selected.has(p.id)).length));
      onClose();
    } else {
      // 部分失败对账：换成最新列表（勾选的目标状态保留），重试只提交剩余差量，
      // 已写入的项目不会按旧数据重复提交。
      if (result.refreshed) setProjects(result.refreshed);
      const base = describeError(result.error, language);
      setError(result.applied > 0 ? `${base} ${c.partialSaved(result.applied)}` : base);
    }
    setSaving(false);
  };

  return (
    <ModalShell
      title={c.title(pluginName)}
      subtitle={c.subtitle}
      size="md"
      busy={saving}
      onClose={onClose}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={saving}>
            {c.skip}
          </Button>
          {projects.length === 0 && !loading ? (
            <Button
              className="btn btn-primary"
              htmlType="button"
              onClick={() => {
                onClose();
                navigate(`${APP_BASE}/projects`);
              }}
             type="primary">
              {c.goProjects}
            </Button>
          ) : (
            <Button
              className="btn btn-primary"
              htmlType="button"
              disabled={loading || saving}
              onClick={() => void handleSave()}
             type="primary">
              {saving
                ? c.saving
                : changedProjects.length > 0
                  ? c.apply(changedProjects.length)
                  : c.applyNoChange}
            </Button>
          )}
        </>
      }
    >
      <p className="pmk-optin-intro">{c.intro}</p>
      {loading ? (
        <div className="pmk-optin-empty">{c.loading}</div>
      ) : projects.length === 0 ? (
        <EmptyData variant="plain" title={c.emptyTitle} description={c.emptyDesc} />
      ) : (
        <>
          <div className="pmk-optin-bar">
            <span className="pmk-optin-summary">{c.summary(selected.size, projects.length)}</span>
            <div className="pmk-optin-bar-actions">
              <Button
                className="btn btn-xs btn-ghost"
                htmlType="button"
                disabled={saving}
                onClick={() => setSelected(new Set(projects.map((p) => p.id)))}
               type="text">
                {c.selectAll}
              </Button>
              <Button
                className="btn btn-xs btn-ghost"
                htmlType="button"
                disabled={saving}
                onClick={() => setSelected(new Set())}
               type="text">
                {c.clearAll}
              </Button>
            </div>
          </div>
          <div className="pmk-optin-list" role="group" aria-label={c.title(pluginName)}>
            {projects.map((proj) => {
              const checked = selected.has(proj.id);
              const alreadyOn = Boolean(proj.policy.plugins.pluginRules[pluginId]?.enabled);
              return (
                <label className={`pmk-optin-row${checked ? ' is-checked' : ''}`} key={proj.id}>
                  <Checkbox

                    checked={checked}
                    disabled={saving}
                    onChange={() => toggleProject(proj.id)}
                  />
                  <span className="pmk-optin-info">
                    <span className="pmk-optin-name">{proj.name}</span>
                    <span className="pmk-optin-key pmk-mono">{proj.id}</span>
                  </span>
                  {alreadyOn ? <Tag color="success" className="badge badge--success">{c.enabledTag}</Tag> : null}
                </label>
              );
            })}
          </div>
        </>
      )}
      <DialogError message={error} />
    </ModalShell>
  );
}
