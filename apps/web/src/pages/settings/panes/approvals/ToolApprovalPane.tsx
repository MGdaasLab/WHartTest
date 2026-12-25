/**
 * 工具审批（账号设置弹窗 →「工具默认权限」分区，原设置页 settings-approvals，契约 settings.approvals@1）。
 *
 * 真实配置与清单：
 *   - 默认策略与生效概览
 *   - 工具默认权限表（内置工具 + 远程 MCP + 平台 MCP + 已安装 Skill，支持按工具覆盖或恢复沿用默认；
 *     同名平台 MCP 工具并入内置行，不重复展示）
 * 「恢复默认 / 保存策略」经 actionsHost 渲染到账号设置弹窗底部。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Slot, ToastHost, useTheme, useToasts, type Language } from '../../../../host';
import { describeApprovalError, toolApprovalApi, type CatalogMissingFlags } from './ToolApproval.api';
import {
  buildSavePlan,
  useApprovalDraft,
  useApprovalSnapshot,
  verifySaved,
  type SavePlan,
} from './ToolApproval.hooks';
import { ToolApprovalPolicyPanel } from './ToolApproval.PolicyPanel';
import { ToolApprovalToolTable } from './ToolApproval.ToolTable';
import {
  ApprovalConfirmDialog,
  ToolApprovalEmpty,
  ToolApprovalErrorState,
  ToolApprovalNotice,
  ToolApprovalSkeleton,
  type ToolApprovalNoticeState,
} from './ToolApproval.states';
import type { ToolPolicy } from './ToolApproval.types';
import './ToolApprovalPane.css';
import './ToolApproval.Panels.css';
import { Button } from 'antd';
import { RotateCcw, Save } from 'lucide-react';


const COPY: Record<
  Language,
  {
    title: string;
    reset: string;
    refreshing: string;
    savePolicy: string;
    retry: string;
    reloadCatalog: string;
    emptyTitle: string;
    emptyDesc: string;
    savedOk: (count: number) => string;
    savedMismatch: string;
    warnPlatformMcp: string;
    warnExternalMcp: string;
    warnSkills: string;
  }
> = {
  zh: {
    title: '工具默认权限',
    reset: '重置',
    refreshing: '刷新中…',
    savePolicy: '保存策略',
    retry: '重试',
    reloadCatalog: '重新拉取',
    emptyTitle: '没有可用的审批策略',
    emptyDesc: '后端返回了空配置，请重试或联系管理员。',
    savedOk: (count) => `审批策略已保存，${count} 项变更回读校验通过`,
    savedMismatch: '策略已提交，但回读结果与预期不一致',
    warnPlatformMcp: '平台 MCP 工具清单未取到',
    warnExternalMcp: '远程 MCP 工具清单未取到',
    warnSkills: '已安装 Skill 清单未取到',
  },
  en: {
    title: 'Tool permissions',
    reset: 'Reset',
    refreshing: 'Refreshing…',
    savePolicy: 'Save policy',
    retry: 'Retry',
    reloadCatalog: 'Reload',
    emptyTitle: 'No approval policy available',
    emptyDesc: 'Server returned an empty configuration. Retry or contact an administrator.',
    savedOk: (count) => `Saved and verified ${count} policy updates`,
    savedMismatch: 'Submitted, but read-back state differed from expected draft',
    warnPlatformMcp: 'Platform MCP tool list unavailable',
    warnExternalMcp: 'Remote MCP tool list unavailable',
    warnSkills: 'Installed Skills list unavailable',
  },
};

function formatCatalogWarnings(missing: CatalogMissingFlags | undefined, language: Language): string[] {
  if (!missing) return [];
  const copy = COPY[language];
  const out: string[] = [];
  if (missing.platformMcp) out.push(copy.warnPlatformMcp);
  if (missing.externalMcp) out.push(copy.warnExternalMcp);
  if (missing.skills) out.push(copy.warnSkills);
  return out;
}

export interface ToolApprovalPaneProps {
  /** 账号设置弹窗底部的动作位：「恢复默认 / 保存策略」经 portal 渲染到这里。 */
  actionsHost?: HTMLElement | null;
}

export function ToolApprovalPane({ actionsHost }: ToolApprovalPaneProps) {
  const { language } = useTheme();
  const copy = COPY[language];

  const snapshot = useApprovalSnapshot();
  const base = snapshot.data?.config ?? null;
  const catalog = snapshot.data?.catalog ?? [];
  const draftState = useApprovalDraft(base, snapshot.version, language);
  const { draft } = draftState;

  const { items: toasts, push: toast, dismiss: dismissToast } = useToasts();
  // 带明细的保存校验提示需常驻页内（富内容），仅瞬时成功反馈走气泡 Toast。
  const [notice, setNotice] = useState<ToolApprovalNoticeState | null>(null);
  const noticeTimer = useRef<number | null>(null);
  const notify = useCallback((next: ToolApprovalNoticeState) => {
    setNotice(next);
    if (noticeTimer.current) window.clearTimeout(noticeTimer.current);
    noticeTimer.current = window.setTimeout(() => setNotice(null), 8000);
  }, []);

  useEffect(
    () => () => {
      if (noticeTimer.current) window.clearTimeout(noticeTimer.current);
    },
    [],
  );

  const [plan, setPlan] = useState<SavePlan | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const warnings = useMemo(
    () => formatCatalogWarnings(snapshot.data?.missing, language),
    [language, snapshot.data?.missing],
  );

  const openConfirm = () => {
    if (!base || !draft) return;
    setSaveError(null);
    setPlan(buildSavePlan(base, draft, catalog, language));
  };

  const confirmSave = async () => {
    if (!plan || !base || !draft) return;
    setSaving(true);
    setSaveError(null);
    const changeCount = plan.changes.length;
    try {
      const saved = await toolApprovalApi.save(plan.payload);
      const verification = verifySaved(saved, draft, base, language);
      setPlan(null);
      if (verification.ok) {
        toast(copy.savedOk(changeCount), 'success');
      } else {
        notify({
          tone: 'danger',
          text: copy.savedMismatch,
          details: verification.mismatches.slice(0, 6),
        });
      }
      await snapshot.reload(true);
    } catch (error) {
      setSaveError(describeApprovalError(error, language));
    } finally {
      setSaving(false);
    }
  };

  const dirty = draftState.dirty;

  return (
    <div className="ta-page" data-page="settings-approvals">
      {/* 「恢复默认 / 保存策略」经 portal 渲染到账号设置弹窗底部的动作位（保存按钮带新手指引标记）。 */}
      {actionsHost
        ? createPortal(
            <>
              <Button
                htmlType="button"
                onClick={() => draftState.reset()}
                disabled={!dirty || saving}>
                <RotateCcw size={15} /> {copy.reset}
              </Button>
              <Button
                htmlType="button"
                onClick={openConfirm}
                data-onboarding="approval-save-policy"
                disabled={!dirty || saving || !base}
               type="primary">
                <Save size={15} /> {snapshot.reloading && !saving ? copy.refreshing : copy.savePolicy}
              </Button>
            </>,
            actionsHost,
          )
        : null}

      {notice ? <ToolApprovalNotice notice={notice} onDismiss={() => setNotice(null)} /> : null}

      {snapshot.status === 'loading' ? <ToolApprovalSkeleton /> : null}

      {snapshot.status === 'error' ? (
        <ToolApprovalErrorState message={snapshot.error} onRetry={() => void snapshot.reload()} />
      ) : null}

      {snapshot.status === 'ready' && snapshot.error ? (
        <div className="callout callout--danger inline-feedback ta-inline-alert" role="alert">
          <span>{snapshot.error}</span>
          <Button htmlType="button" className="btn btn-sm" onClick={() => void snapshot.reload()} size="small">
            {copy.retry}
          </Button>
        </div>
      ) : null}

      {snapshot.status === 'ready' && warnings.length > 0 ? (
        <div className="callout inline-feedback ta-inline-alert">
          <span>{warnings.join(' · ')}</span>
          <Button htmlType="button" className="btn btn-sm btn-ghost" onClick={() => void snapshot.reload(true)} type="text" size="small">
            {copy.reloadCatalog}
          </Button>
        </div>
      ) : null}

      {snapshot.status === 'ready' && !base ? (
        <ToolApprovalEmpty title={copy.emptyTitle} desc={copy.emptyDesc} />
      ) : null}

      {snapshot.status === 'ready' && base && draft ? (
        <div className="ta-body">
          <ToolApprovalPolicyPanel
            draft={draft}
            base={base}
            catalog={catalog}
            onPatch={(patch) => draftState.patch(patch)}
          />
          <ToolApprovalToolTable
            items={catalog}
            base={base}
            draft={draft}
            onPolicyChange={(key, policy) => draftState.setToolPolicy(key, policy as ToolPolicy | '')}
          />
        </div>
      ) : null}

      <Slot id="settings.section" contextData={{ scope: 'approvals' }} />

      {plan ? (
        <ApprovalConfirmDialog
          changes={plan.changes}
          busy={saving}
          error={saveError}
          onCancel={() => {
            if (saving) return;
            setPlan(null);
            setSaveError(null);
          }}
          onConfirm={() => void confirmSave()}
        />
      ) : null}

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
