import { useEffect, useMemo, useRef, useState } from 'react';
import { Alert, App, Button, Select, Space } from 'antd';
import { AppDialog } from '../../../components/AppDialog';
import { EmptyData } from '../../../components/empty';
import { ThunderboltOutlined } from '@ant-design/icons';
import { useHost } from '../../../hooks/useHost';
import { errMsg, formatAiError, openChat } from '../../../api';
import type { RequirementDocument, RequirementDocVersion } from '../../../types';
import { api } from '../api';
import SH from '../utils/splitHandoff.js';
import { visibleModulesOf } from './requirements/shared';
import PR from '../utils/pageRuns.js';

const SPLIT_HANDOFF_TOOLS = [
  'wharttest__requirement_generate',
  'wharttest__plugin_com_wharttest_requirements__search_document_content',
  'wharttest__plugin_com_wharttest_requirements__read_document_section',
];

export interface SplitHandoffDialogProps {
  open: boolean;
  documents: RequirementDocument[];
  presetDocId?: string;
  presetModuleId?: string;
  /** 列表「文档版本」筛选当前选中的修订版：在该文档的版本清单里才作为预选（t-1343）。 */
  presetDocVersionId?: string;
  onClose: () => void;
}

/**
 * AI 拆分需求（legacy splitModulesDialog → antd Modal）：选文档 / 修订版本 / 模块范围后
 * 一键转交宿主对话执行（host.openChat）。页面不跑批：进度与结果都在对话里。
 * 跨页并发防护（WHTEST-1385 / 1402）：先查 split_job 占位给可读提示，再用服务端原子
 * acquire 收口竞态；openChat 失败即撤占位；成功后把 handoffId 回写进占位供徽标回跳。
 */
export function SplitHandoffDialog({ open, documents, presetDocId, presetModuleId, presetDocVersionId, onClose }: SplitHandoffDialogProps) {
  const host = useHost();
  const copy = host.t;
  const { message } = App.useApp();
  const [docId, setDocId] = useState('');
  const [verId, setVerId] = useState('');
  const [modId, setModId] = useState('');
  const [versions, setVersions] = useState<RequirementDocVersion[]>([]);
  const [loadingVersions, setLoadingVersions] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [handingOff, setHandingOff] = useState(false);
  // 防重入闸门（WHTEST-1392）：双击 / 连点只转交一次。
  const gateRef = useRef<ReturnType<typeof SH.createGate> | null>(null);
  if (gateRef.current === null) gateRef.current = SH.createGate();
  const verReqSeqRef = useRef(0);
  // 服务端时钟（serverNow + 本页经过时间）：live / 过期判定与拆分任务同一口径（WHTEST-1389）。
  const clockRef = useRef({ serverNow: 0, fetchedAt: 0 });

  const pageRunsNow = () => {
    const clock = clockRef.current;
    return clock.serverNow > 0 ? clock.serverNow + Math.max(0, Date.now() - clock.fetchedAt) : Date.now();
  };

  useEffect(() => {
    if (!open) return;
    // 每次打开重置选择：显式预选 > 列表第一份（与 legacy openSplitDialog 同判据）；修订版预选
    // 顺序见 loadVersions。依赖只取 open：
    // 打开那一刻的 props 即本次会话的入参，父级重渲染不得重置用户已选的范围。
    const docs = documents;
    const first = presetDocId && docs.some((d) => d.id === presetDocId) ? presetDocId : docs[0]?.id || '';
    const doc = docs.find((d) => d.id === first);
    const mods = doc?.modules || [];
    setDocId(first);
    setModId(presetModuleId && mods.some((m) => m.id === presetModuleId) ? presetModuleId : '');
    setVerId('');
    setVersions([]);
    setLoadError('');
    verReqSeqRef.current += 1;
    if (first) void loadVersions(first);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const loadVersions = async (targetDocId: string) => {
    const seq = ++verReqSeqRef.current;
    setLoadingVersions(true);
    setLoadError('');
    setVersions([]);
    setVerId('');
    try {
      const res = await api.documentVersions(targetDocId);
      if (seq !== verReqSeqRef.current) return;
      const rows = (Array.isArray(res.versions) ? res.versions : []) as RequirementDocVersion[];
      setVersions(rows);
      if (!rows.length) return;
      const scopedDoc = documents.find((d) => d.id === targetDocId);
      const matched = String((scopedDoc as Record<string, unknown> | undefined)?.matchedVersionId || '');
      // 修订版预选顺序（t-1343）：列表「文档版本」筛选的修订版（presetDocVersionId，在该文档
      // rows 里才生效）→ matchedVersionId → 最新（rows[0]，created_at DESC 下标 0）。
      // WHTEST-1634：预选了具体模块时以模块自己的修订版优先——升版对账新增 / 刷新的模块
      // 内容只落在它所在修订版的正文里，拿旧修订版拆它必然拆出空章节（不生成需求点）。
      const presetMod = (scopedDoc?.modules || []).find((m) => m.id === (presetModuleId || ''));
      const modVer = String(presetMod?.docVersionId || presetMod?.firstDocVersionId || '');
      const modVerHit = presetModuleId && modVer && rows.some((v) => v.id === modVer) ? modVer : '';
      const preset = presetDocVersionId && rows.some((v) => v.id === presetDocVersionId) ? presetDocVersionId : '';
      const matchedHit = matched && rows.some((v) => v.id === matched) ? matched : '';
      setVerId(modVerHit || preset || matchedHit || rows[0].id);
    } catch (e) {
      if (seq !== verReqSeqRef.current) return;
      setLoadError(errMsg(e) || 'Load versions failed');
    } finally {
      if (seq === verReqSeqRef.current) setLoadingVersions(false);
    }
  };

  const handleDocChange = (nextDocId: string) => {
    if (nextDocId === docId) return;
    setDocId(nextDocId);
    const nextDoc = documents.find((d) => d.id === nextDocId);
    const mods = nextDoc?.modules || [];
    // 换文档后原模块选择不再成立：仍存在才保留。
    setModId(mods.some((m) => m.id === modId) ? modId : '');
    void loadVersions(nextDocId);
  };

  const selectedDoc = documents.find((d) => d.id === docId) || null;
  const selectedVer = versions.find((v) => v.id === verId) || null;
  // 模块清单跟随所选修订版（t-1120 同口径，与左侧模块树一致）：切文档版本后清单按该修订版
  // 当时可见的模块过滤，已选模块在新版本不可见时清掉，不再拿最新修订版的清单配旧版本范围。
  const versionModules = useMemo(() => visibleModulesOf(selectedDoc, verId), [selectedDoc, verId]);
  useEffect(() => {
    if (!modId) return;
    if (versionModules.some((m) => m.id === modId)) return;
    setModId('');
  }, [modId, versionModules]);
  const selectedMod = versionModules.find((m) => m.id === modId) || null;

  const handoff = async () => {
    const gate = gateRef.current;
    if (!gate || !gate.enter()) return; // 防重入：双击只转交一次
    setHandingOff(true);
    try {
      if (!docId || !verId) return;
      const runKey: string = SH.runKey(docId, verId, modId);
      // 跨页并发防护（WHTEST-1385）：同范围已有存活占位即拒绝。拉取失败不拦正常流程——
      // 对话侧 requirement_generate 还有一道按库判定的同款防护兜底。
      let rows: unknown[] = [];
      try {
        const res = await api.pageRuns({ kind: 'split_job' });
        clockRef.current = { serverNow: PR.toMillis(res.serverNow), fetchedAt: Date.now() };
        rows = Array.isArray(res.runs) ? res.runs : [];
      } catch {
        rows = [];
      }
      const liveSameScope = PR.partitionRuns(rows, pageRunsNow()).live.find(
        (run: { kind: string; runKey: string }) => run.kind === 'split_job' && run.runKey === runKey,
      );
      if (liveSameScope) {
        message.error(copy.splitHandoffBusy);
        return;
      }
      // WHTEST-1402：查询与写入之间的竞态窗口由服务端原子 acquire 收口——busy 即对方刚抢先占位。
      // 转交引用页面自生成、登记时随占位行落库（progress.handoffId）：会话 handoffRef 与占位行
      // 从出生起就是同一条链接，停止 / 出错 / 没执行就结束时平台按引用收口必然找得到这一行。
      const handoffRef = SH.newHandoffRef();
      const saved = await api.savePageRun({
        kind: 'split_job',
        runKey,
        progress: {
          docName: String(selectedDoc?.name || docId).slice(0, 140),
          verLabel: String(selectedVer?.versionLabel || '').slice(0, 120),
          handoffId: handoffRef,
          handoffPending: true,
        },
        acquire: true,
      }).catch(() => null);
      if (saved && (saved as Record<string, unknown>).busy === true) {
        message.error(copy.splitHandoffBusy);
        return;
      }
      // 「全部已拆分模块」（空模块选择）不传 moduleIds：工具按整份文档自动切批。
      const range = {
        docName: selectedDoc?.name || docId,
        docId,
        verLabel: selectedVer?.versionLabel || '',
        verId,
        moduleIds: modId ? [modId] : [],
        modules: selectedMod ? [{ id: selectedMod.id, name: String(selectedMod.name || selectedMod.id) }] : [],
      };
      const prompt = SH.buildPrompt(range, copy.splitHandoffPrompt);
      try {
        await openChat(prompt, true, {
          title: host.lang === 'en' ? 'AI split requirements' : 'AI 拆分需求',
          tools: SPLIT_HANDOFF_TOOLS,
          ref: handoffRef,
        });
      } catch (err) {
        // 宿主拒绝（apiAllowlist 未生效 / 旧宿主）时如实报错，不本地兜底；转交未成功撤掉占位。
        message.error(errMsg(err) || formatAiError(err, copy));
        void api.deletePageRun('split_job', runKey).catch(() => null);
        return;
      }
      onClose();
      message.success(copy.splitHandoffToast);
    } finally {
      gate.release();
      setHandingOff(false);
    }
  };

  const rangeSummary = docId && verId
    ? `${selectedDoc?.name || docId} · ${selectedVer?.versionLabel || ''} · ${selectedMod ? String(selectedMod.name || selectedMod.id) : copy.splitHandoffScopeAll}`
    : '';

  return (
    <AppDialog
      open={open}
      title={copy.aiSplitTitle}
      size="lg"
      busy={handingOff}
      onClose={onClose}
      footer={[
        <Button key="cancel" disabled={handingOff} onClick={onClose}>{copy.cancel}</Button>,
        <Button
          key="run"
          type="primary"
          icon={<ThunderboltOutlined />}
          loading={handingOff}
          disabled={!docId || !verId}
          onClick={() => void handoff()}
        >
          {copy.splitHandoffBtn}
        </Button>,
      ]}
    >
      {documents.length === 0 ? (
        <Alert type="warning" showIcon message={copy.aiNoDoc} />
      ) : (
        <Space direction="vertical" size={12} style={{ width: '100%' }}>
          <Space wrap size={8}>
            <Select
              value={docId || undefined}
              onChange={handleDocChange}
              options={documents.map((d) => ({ value: d.id, label: d.name }))}
              aria-label={copy.colDoc}
              style={{ width: 220 }}
            />
            <Select
              value={verId || undefined}
              placeholder="..."
              loading={loadingVersions}
              disabled={loadingVersions || versions.length === 0}
              onChange={(next) => setVerId(next)}
              options={versions.map((v) => ({
                value: v.id,
                // 只显示文档版本自身；项目版本归属由范围预览行与需求列表表达
                label: v.versionLabel || '-',
              }))}
              aria-label={copy.docVerCol}
              style={{ width: 220 }}
            />
            {versionModules.length > 0 ? (
              <Select
                value={modId || ''}
                onChange={(next) => setModId(next)}
                options={[
                  {
                    value: '',
                    label: copy.splitAllModules,
                  },
                  ...versionModules.map((m) => ({
                    value: m.id,
                    label: String(m.name || m.id),
                  })),
                ]}
                aria-label={copy.colModules}
                style={{ width: 220 }}
              />
            ) : null}
          </Space>
          {loadError ? <Alert type="error" showIcon message={loadError} /> : null}
          {rangeSummary ? <div className="muted-sm" role="status">{rangeSummary}</div> : null}
          <EmptyData
            variant="plain"
            module="requirements"
            title={copy.splitHandoffTitle}
            description={copy.splitHandoffHint}
          />
        </Space>
      )}
    </AppDialog>
  );
}
