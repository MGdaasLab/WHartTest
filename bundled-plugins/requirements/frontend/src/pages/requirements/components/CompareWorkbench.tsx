import { useCallback, useEffect, useReducer, useRef, useState } from 'react';
import { App, Button, Segmented, Select } from 'antd';
import { ReloadOutlined, ThunderboltOutlined } from '@ant-design/icons';
import type { RequirementDocVersion, RequirementDocument } from '../../../types';
import { useHost } from '../../../hooks/useHost';
import { api } from '../api';
import { errMsg, formatAiError, invoke as rawInvoke, navigateToPlugin, openChat, rpcHost } from '../../../api';
import AH from '../utils/analysisHandoff.js';
import { CI, PR } from './compare/ci';
import type { ImpactAnalysis, ImpactState } from './compare/ci';
import * as HF from './compare/handoffRefresh';
import type {
  AlignMode,
  AlignRecordView,
  ChangesetData,
  ChangeDocData,
  CodeTab,
  DiffLayout,
  DocAiState,
  DocDiffData,
  DocLocalTab,
  SubView,
} from './compare/types';
import {
  asAlignRecord,
  asAlignReport,
  asChangeDoc,
  asChangeset,
  asDocDiff,
  versionLabelOf,
} from './compare/types';
import { DocDiffPanel } from './compare/DocDiffPanel';
import { useConfirmAction } from '../../../components/ConfirmDialog';
import { CodePanel } from './compare/CodePanel';
import { AlignPanel } from './compare/AlignPanel';
import { impactSubjectPairs } from './compare/CommitImpactDetail';

/**
 * 变更对照工作台（legacy app.js 约 1554-3430 的 React + antd 移植）：
 * 需求变更（文档修订 diff + AI 差异分析）、代码变更（host.project.changeset / changeDoc 读桥 +
 * 提交行影响分析 + AI 差异说明转交）、需码对照（增量 / 全量 AI 对照报告与采纳 / 归档）三个子页签。
 * 顶部源 / 目标文档与项目版本成对下拉跟随 host.versionScope / versionId，重进保留上次选择或
 * 自动选择文档；页内触发的 AI 能力全部转交对话执行（占位落库 + openChat，重进按租期恢复
 * 「进行中」，对话侧工具落库后经 host.dataChanged 信号 / 兜底轮询回读刷新）。
 */

const PLUGIN_ID = 'com.wharttest.requirements';

interface CompareWorkbenchProps {
  docs: RequirementDocument[];
  /** 挂载 / 变化时自动选中文档并切到「需求变更」子页签（文档预览抽屉历史面板的「版本对比」入口）。 */
  focusDocId?: string;
  /** 补录需求 / 归档疑似删除等写操作成功后回调，父级据此刷新文档与需求列表。 */
  onDocsChanged?: () => void;
  /** AI 工具写需求数据的信号（父级订阅 host.dataChanged 递增）：变化即核对转交占位（首帧不触发）。 */
  dataChangeSignal: number;
}

interface CmpState {
  subView: SubView;
  mode: AlignMode;
  docId: string;
  versions: RequirementDocVersion[];
  fromVersionId: string;
  toVersionId: string;
  diff: DocDiffData | null;
  diffLoading: boolean;
  diffError: string;
  layout: DiffLayout;
  changesOnly: boolean;
  docLocalTab: DocLocalTab;
  docAi: DocAiState | null;
  basePvId: string;
  targetPvId: string;
  codeTab: CodeTab;
  changeset: ChangesetData | null;
  codeLoading: boolean;
  codeError: string;
  changeDoc: ChangeDocData | null;
  changeDocError: string;
  /** 「AI 差异说明」转交占位（发起 + 恢复共用一份键表；值 = 占位行的租期锚点）。 */
  restoredCodeDocRuns: Record<string, { updatedAtMs: number }>;
  /** 原始报告（保存时原样回传，不丢字段）；渲染视图由 asAlignReport 派生。 */
  alignReport: Record<string, unknown> | null;
  alignModel: string;
  alignUpdatedAt: string;
  alignLoadedKey: string;
  alignLoading: boolean;
  alignError: string;
  alignHeroOpen: boolean;
  /** 本页发起、尚未收尾的对照运行键（心跳续期与收尾删行）。 */
  alignRunKey: string;
  /** 恢复出来的「进行中」对照（runKey → updatedAtMs），租期到点核对。 */
  restoredAlignRuns: Record<string, { updatedAtMs: number }>;
}

function createInitialState(): CmpState {
  return {
    subView: 'doc',
    mode: 'incremental',
    docId: '',
    versions: [],
    fromVersionId: '',
    toVersionId: '',
    diff: null,
    diffLoading: false,
    diffError: '',
    layout: 'split',
    changesOnly: true,
    docLocalTab: 'sections',
    docAi: null,
    basePvId: '',
    targetPvId: '',
    codeTab: 'commits',
    changeset: null,
    codeLoading: false,
    codeError: '',
    changeDoc: null,
    changeDocError: '',
    restoredCodeDocRuns: {},
    alignReport: null,
    alignModel: '',
    alignUpdatedAt: '',
    alignLoadedKey: '',
    alignLoading: false,
    alignError: '',
    alignHeroOpen: false,
    alignRunKey: '',
    restoredAlignRuns: {},
  };
}

/** documents/versions 的修订行带归属的项目版本 id（共享 types 未收窄，边界处补一处扩展类型）。 */
type DocVersionWithPv = RequirementDocVersion & { projectVersionId?: string };

/** 成对比较的修订自动配对：目标修订优先取归属目标项目版本的稿，基线取另一稿（matchDocRevisionsForPvPair 移植）。 */
function matchDocRevisionsForPvPair(
  versions: DocVersionWithPv[],
  basePvId: string,
  targetPvId: string,
): { fromId: string; toId: string } {
  if (!Array.isArray(versions) || versions.length < 2) {
    return { fromId: '', toId: versions[0]?.id ?? '' };
  }
  const targetMatch = targetPvId
    ? versions.find((v) => String(v.projectVersionId || '') === String(targetPvId))
    : undefined;
  const toId = targetMatch?.id ?? versions[0].id;
  const baseMatch = basePvId
    ? versions.find((v) => String(v.projectVersionId || '') === String(basePvId) && v.id !== toId)
    : undefined;
  const fallback = versions.find((v) => v.id !== toId) ?? versions[1];
  return { fromId: baseMatch?.id ?? fallback.id, toId };
}

function rawListOf(report: Record<string, unknown> | null, key: string): unknown[] {
  const v = report ? report[key] : null;
  return Array.isArray(v) ? v : [];
}

function rawItemOf(list: unknown[], idx: number): Record<string, unknown> | null {
  const raw = list[idx];
  return raw && typeof raw === 'object' && !Array.isArray(raw) ? (raw as Record<string, unknown>) : null;
}

export function CompareWorkbench({ docs, focusDocId, onDocsChanged, dataChangeSignal }: CompareWorkbenchProps) {
  const host = useHost();
  const { message } = App.useApp();
  const { dialog: confirmDialog, ask: confirmAsk } = useConfirmAction();
  const copy = host.t;
  const lang = host.lang;

  const pvs = host.versions.filter((v) => v.status !== 'archived');
  const findVersionName = useCallback(
    (id: string) => pvs.find((v) => v.id === id)?.name ?? '',
    [pvs],
  );

  const [cmp, setCmp] = useState<CmpState>(createInitialState);
  const stateRef = useRef<CmpState>(cmp);
  const patch = useCallback(
    (p: Partial<CmpState> | ((s: CmpState) => Partial<CmpState>)) => {
      const delta = typeof p === 'function' ? p(stateRef.current) : p;
      const next = { ...stateRef.current, ...delta };
      stateRef.current = next;
      setCmp(next);
    },
    [],
  );

  const reqSeqRef = useRef(0);
  const csSeqRef = useRef(0);
  const docAiReqSeqRef = useRef(0);
  const alignReqSeqRef = useRef(0);
  const initSeqRef = useRef(0);
  const ciRef = useRef<ImpactState>(CI.createState());
  const [ciVersion, bumpCi] = useReducer((n: number) => n + 1, 0);
  const [nowMs, setNowMs] = useState(() => Date.now());

  // 异步链路读到的最新输入（文档清单 / 版本表 / 当前版本）经 ref 传递，回调保持稳定。
  const pvsRef = useRef(pvs);
  useEffect(() => {
    pvsRef.current = pvs;
  }, [pvs]);
  const hostVersionIdRef = useRef(host.versionId);
  useEffect(() => {
    hostVersionIdRef.current = host.versionId;
  }, [host.versionId]);
  const docListRef = useRef(docs);
  useEffect(() => {
    docListRef.current = docs;
  }, [docs]);
  const onDocsChangedRef = useRef(onDocsChanged);
  useEffect(() => {
    onDocsChangedRef.current = onDocsChanged;
  }, [onDocsChanged]);
  const notifyDocsChanged = useCallback(() => {
    onDocsChangedRef.current?.();
  }, []);
  const copyRef = useRef(copy);
  useEffect(() => {
    copyRef.current = copy;
  }, [copy]);
  const langRef = useRef(lang);
  useEffect(() => {
    langRef.current = lang;
  }, [lang]);

  /* ---------- 键与查询 ---------- */

  const docAiKeyOf = useCallback(
    (s: CmpState) => s.docId + '|' + s.fromVersionId + '|' + s.toVersionId + '|' + langRef.current,
    [],
  );

  const getFullBaselinePvId = useCallback((targetPvId: string): string => {
    // 全量对照读「项目基线 → 目标版本」的累计变更：基线取创建时间最早且早于目标的非归档版本。
    // 目标本身已是最早版本时返回空串（避免拿更新的版本作基线产生反向 diff）；
    // 宿主 context 的 versions 缺失 createdAt 时按列表顺序回退。
    const list = pvsRef.current;
    const target = list.find((v) => String(v.id) === String(targetPvId || ''));
    const others = list.filter((v) => String(v.id) !== String(targetPvId || ''));
    if (!others.length) return '';
    const createdAtOf = (v: (typeof list)[number] | undefined): number => {
      const raw = (v as { createdAt?: unknown } | undefined)?.createdAt;
      const t = typeof raw === 'string' ? Date.parse(raw) : NaN;
      return Number.isFinite(t) ? t : 0;
    };
    const targetT = createdAtOf(target);
    const candidates = targetT
      ? others.filter((v) => {
          const t = createdAtOf(v);
          return t > 0 && t < targetT;
        })
      : others;
    if (!candidates.length) return '';
    const oldest = candidates.reduce((acc, v) => {
      const t = createdAtOf(v);
      const accT = createdAtOf(acc);
      return t && (!accT || t < accT) ? v : acc;
    });
    return oldest ? String(oldest.id) : '';
  }, []);

  const getAlignKey = useCallback((s: CmpState): string => {
    if (s.mode === 'full') {
      return 'full|' + s.docId + '|' + s.toVersionId + '|' + s.targetPvId;
    }
    const hasDocPair = Boolean(s.docId && s.fromVersionId && s.toVersionId && s.fromVersionId !== s.toVersionId);
    return (
      'incremental|' + s.docId + '|' + (hasDocPair ? s.fromVersionId : '') + '|' + (hasDocPair ? s.toVersionId : '') +
      '|' + s.basePvId + '|' + s.targetPvId
    );
  }, []);

  const getAlignQuery = useCallback((s: CmpState) => {
    const hasDocPair = Boolean(s.docId && s.fromVersionId && s.toVersionId && s.fromVersionId !== s.toVersionId);
    const full = s.mode === 'full';
    return {
      mode: full ? 'full' : 'incremental',
      documentId: s.docId,
      fromVersionId: full ? '' : hasDocPair ? s.fromVersionId : '',
      toVersionId: full ? s.toVersionId : hasDocPair ? s.toVersionId : '',
      baseProjectVersionId: full ? '' : s.basePvId,
      targetProjectVersionId: s.targetPvId,
    };
  }, []);

  /* ---------- 需求变更：文档修订 diff + AI 差异分析 ---------- */

  const loadSavedDocDiffAi = useCallback(async () => {
    const s = stateRef.current;
    if (!s.docId || !s.fromVersionId || !s.toVersionId || s.fromVersionId === s.toVersionId) return;
    const key = docAiKeyOf(s);
    const seq = ++docAiReqSeqRef.current;
    try {
      const res = await api.getDocDiffAnalysis({
        documentId: s.docId,
        fromVersionId: s.fromVersionId,
        toVersionId: s.toVersionId,
      });
      if (seq !== docAiReqSeqRef.current || docAiKeyOf(stateRef.current) !== key) return;
      const rec = res.analysis && typeof res.analysis === 'object' ? (res.analysis as Record<string, unknown>) : null;
      const text = rec && typeof rec.text === 'string' ? rec.text : '';
      if (!text) return;
      const cur = stateRef.current.docAi;
      // 用户已在当前版本对上发起新分析或已有结果 / 错误时，不覆盖屏幕上的状态。
      if (cur && cur.key === key && (cur.loading || cur.text || cur.error)) return;
      patch({
        docAi: {
          key,
          loading: false,
          text,
          model: rec && typeof rec.model === 'string' ? rec.model : '',
          error: '',
        },
      });
    } catch {
      /* 查不到保持空白态，不打扰 */
    }
  }, [docAiKeyOf, patch]);

  const runDocDiffAi = useCallback(async () => {
    const s = stateRef.current;
    const t = copyRef.current;
    if (!s.docId || s.versions.length < 2 || !s.fromVersionId || !s.toVersionId || s.fromVersionId === s.toVersionId) {
      return;
    }
    const runDocId = s.docId;
    const runFromId = s.fromVersionId;
    const runToId = s.toVersionId;
    const key = docAiKeyOf(s);
    // WHTEST-1524 全量转交：差异分析不再由页面自收结果——占位（服务端原子 acquire）后打开对话
    // 自动发送指令，对话侧 wharttest__requirement_diff_analysis 完成分析与落库；切走 iframe 不丢。
    const runKey = AH.runKey('doc_diff', [runDocId, runFromId, runToId]);
    // 转交引用页面自生成、登记时随占位行落库：会话 handoffRef 与占位行从出生起同链，停止 /
    // 出错时平台按引用收口必然找得到这一行（不再依赖 openChat 之后的最佳努力回写）。
    const handoffRef = AH.newHandoffRef();
    const saved = await api.savePageRun({
      kind: 'doc_diff',
      runKey,
      acquire: true,
      progress: { documentId: runDocId, fromVersionId: runFromId, toVersionId: runToId, handoffId: handoffRef, handoffPending: true },
    }).catch(() => null);
    if (saved && (saved as Record<string, unknown>).busy === true) {
      void message.error(t.analysisHandoffBusy);
      return;
    }
    patch({ docLocalTab: 'docAi', docAi: { key, loading: false, text: t.analysisHandoffNotice, model: '', error: '', handoffPending: true } });
    const prompt = AH.buildPrompt(
      'doc_diff',
      [
        ['documentId', runDocId],
        ['fromVersionId', runFromId],
        ['toVersionId', runToId],
        ['language', langRef.current],
      ],
      null,
      t.diffHandoffPrompt,
    );
    try {
      await openChat(prompt, true, {
        title: langRef.current === 'en' ? 'AI diff analysis' : 'AI 差异分析',
        tools: ['wharttest__requirement_diff_analysis'],
        ref: handoffRef,
      });
    } catch (err) {
      // 宿主拒绝（apiAllowlist 未生效 / 旧宿主）时如实报错，不本地兜底；转交未成功撤掉占位。
      void message.error(errMsg(err) || formatAiError(err, t));
      void api.deletePageRun('doc_diff', runKey).catch(() => null);
      return;
    }
    void message.success(t.analysisHandoffToast);
  }, [docAiKeyOf, patch, message]);

  const loadDocDiff = useCallback(
    async (
      docId: string,
      opts: { fromVersionId?: string; toVersionId?: string; autoMatchPv?: boolean } = {},
    ) => {
      // 换了文档 / 修订对：上一份 AI 差异分析不再对应，直接作废（已落库的按新版本对重新回读）。
      patch({ docAi: null });
      docAiReqSeqRef.current += 1;
      if (!docId) {
        patch({ docId: '', versions: [], fromVersionId: '', toVersionId: '', diff: null, diffError: '' });
        void loadSavedAlignRef.current();
        return;
      }
      const seq = ++reqSeqRef.current;
      patch({ docId, diffLoading: true, diffError: '' });
      try {
        const docRes = await api.documentVersions(docId);
        if (seq !== reqSeqRef.current) return;
        const versions = (Array.isArray(docRes.versions) ? docRes.versions : []) as DocVersionWithPv[];
        if (versions.length < 2) {
          const only = versions[0]?.id ?? '';
          patch({
            versions,
            fromVersionId: only,
            toVersionId: only,
            diff: null,
            diffLoading: false,
          });
          void loadSavedAlignRef.current();
          return;
        }
        let fromId = opts.fromVersionId || '';
        let toId = opts.toVersionId || '';
        if (opts.autoMatchPv || !fromId || !toId) {
          const cur = stateRef.current;
          const matched = matchDocRevisionsForPvPair(versions, cur.basePvId, cur.targetPvId);
          toId = toId || matched.toId || versions[0].id;
          fromId = fromId || matched.fromId || versions[1].id;
        }
        patch({ versions, fromVersionId: fromId, toVersionId: toId });
        // 版本对已定：回读该修订对已落库的 AI 差异分析（不阻塞差异视图加载）。
        void loadSavedDocDiffAi();
        const diffRes = await api.diffDocuments({
          documentId: docId,
          fromVersionId: fromId,
          toVersionId: toId,
        });
        if (seq !== reqSeqRef.current) return;
        patch({ diff: asDocDiff(diffRes.diff), diffLoading: false });
        void loadSavedAlignRef.current();
      } catch (err) {
        if (seq !== reqSeqRef.current) return;
        patch({ diffLoading: false, diffError: errMsg(err) || 'Load diff failed' });
      }
    },
    // loadSavedAlign 在本组件稍后声明：异步触发统一经 ref，回调保持稳定。
    [patch, loadSavedDocDiffAi],
  );

  /* ---------- 代码变更：变更集 + 差异说明 ---------- */

  const loadChangeset = useCallback(
    async ({ refresh = false } = {}) => {
      const s = stateRef.current;
      const list = pvsRef.current;
      if (list.length < 2 || !s.basePvId || !s.targetPvId || s.basePvId === s.targetPvId) {
        patch({ changeset: null, changeDoc: null, codeLoading: false, codeError: '' });
        return;
      }
      const seq = ++csSeqRef.current;
      patch({ codeLoading: true, codeError: '', changeDocError: '' });
      try {
        const [csRes, docRes] = await Promise.all([
          rpcHost<unknown>(
            'host.project.changeset',
            { versionId: s.targetPvId, base: s.basePvId, refresh },
            60000,
          ),
          rpcHost<unknown>(
            'host.project.changeDoc',
            {
              versionId: s.targetPvId,
              base: s.basePvId,
              lang: langRef.current,
              generate: false,
              regenerate: false,
            },
            120000,
          ).catch(() => null),
        ]);
        if (seq !== csSeqRef.current) return;
        patch({ changeset: asChangeset(csRes), changeDoc: asChangeDoc(docRes), codeLoading: false });
        const cur = stateRef.current;
        if (cur.alignLoadedKey !== getAlignKey(cur)) void loadSavedAlignRef.current();
      } catch (err) {
        if (seq !== csSeqRef.current) return;
        patch({ codeLoading: false, codeError: errMsg(err) || 'Load changeset failed' });
      }
    },
    [patch, getAlignKey],
  );

  const runCodeDocHandoff = useCallback(
    async () => {
      const s = stateRef.current;
      const t = copyRef.current;
      if (!s.basePvId || !s.targetPvId || s.basePvId === s.targetPvId) return;
      // WHTEST-1524 全量转交收尾：页面最后一个页内直调（差异说明的页内生成）改为转交对话
      // 执行——占位（code_doc，服务端原子 acquire）后打开对话自动发送指令，对话侧
      // wharttest__requirement_code_doc 走同一领域服务路径（含按周缓存）生成落库；
      // 页面不自收结果，落库后经 dataChanged 信号 / 兜底轮询按 generate:false 读路径回读刷新。
      const runKey = AH.runKey('code_doc', [s.targetPvId, s.basePvId, langRef.current]);
      // 转交引用页面自生成、登记时随占位行落库（与 doc_diff 同口径）。
      const handoffRef = AH.newHandoffRef();
      const saved = await api.savePageRun({
        kind: 'code_doc',
        runKey,
        acquire: true,
        progress: { basePvId: s.basePvId, targetPvId: s.targetPvId, handoffId: handoffRef, handoffPending: true },
      }).catch(() => null);
      if (saved && (saved as Record<string, unknown>).busy === true) {
        void message.error(t.analysisHandoffBusy);
        return;
      }
      patch({ changeDocError: '' });
      const prompt = AH.buildPrompt(
        'code_doc',
        [
          ['versionId', s.targetPvId],
          ['base', s.basePvId],
          ['language', langRef.current],
        ],
        null,
        t.codeDocHandoffPrompt,
      );
      try {
        await openChat(prompt, true, {
          title: langRef.current === 'en' ? 'Version change summary' : '版本差异说明',
          tools: ['wharttest__requirement_code_doc'],
          ref: handoffRef,
        });
      } catch (err) {
        // 宿主拒绝（apiAllowlist 未生效 / 旧宿主）时如实报错，不本地兜底；转交未成功撤掉占位。
        void message.error(errMsg(err) || formatAiError(err, t));
        void api.deletePageRun('code_doc', runKey).catch(() => null);
        return;
      }
      // 占位是存活运行：登记进恢复清单，让面板显示「已转交对话执行」；切走 / 重进不丢，
      // 对话侧工具落库完成后由信号 / 兜底轮询回读清占位。
      patch({
        restoredCodeDocRuns: {
          ...stateRef.current.restoredCodeDocRuns,
          [runKey]: { updatedAtMs: Date.now() },
        },
      });
      void message.success(t.analysisHandoffToast);
    },
    [patch, message],
  );

  /* ---------- 需码对照 ---------- */

  const loadSavedAlign = useCallback(
    async ({ force = false } = {}) => {
      const s = stateRef.current;
      if (s.alignLoading) return;
      const key = getAlignKey(s);
      const hasDocPair = Boolean(s.docId && s.fromVersionId && s.toVersionId && s.fromVersionId !== s.toVersionId);
      const hasCodePair = Boolean(s.basePvId && s.targetPvId && s.basePvId !== s.targetPvId);
      const hasScope = s.mode === 'full' ? Boolean(s.targetPvId) : hasDocPair || hasCodePair;
      if (!hasScope) {
        patch({ alignReport: null, alignModel: '', alignUpdatedAt: '', alignLoadedKey: '', alignError: '' });
        return;
      }
      if (!force && s.alignLoadedKey === key && s.alignReport) return;
      const seq = ++alignReqSeqRef.current;
      try {
        const res = await api.getCompareAlign(getAlignQuery(stateRef.current));
        if (seq !== alignReqSeqRef.current || stateRef.current.alignLoading || getAlignKey(stateRef.current) !== key) {
          return;
        }
        const rec = asAlignRecord(res.comparison);
        patch({
          alignReport: rec?.report ? (res.comparison as Record<string, unknown>).report as Record<string, unknown> : null,
          alignModel: rec?.model ?? '',
          alignUpdatedAt: rec?.updatedAt ?? '',
          alignLoadedKey: key,
          alignError: '',
        });
      } catch {
        /* 查不到保持空白态：活动中的对照视图不受影响 */
      }
    },
    [getAlignKey, getAlignQuery, patch],
  );

  // 循环依赖收口：loadDocDiff / loadChangeset 里触发的 loadSavedAlign 经 ref 调用。
  const loadSavedAlignRef = useRef(loadSavedAlign);
  useEffect(() => {
    loadSavedAlignRef.current = loadSavedAlign;
  }, [loadSavedAlign]);

  const persistAlignReport = useCallback(async (): Promise<boolean> => {
    const s = stateRef.current;
    if (!s.alignReport) return true;
    try {
      const saved = await api.saveCompareAlign({
        ...getAlignQuery(s),
        baseProjectVersionName:
          findVersionName(s.mode === 'full' ? getFullBaselinePvId(s.targetPvId) : s.basePvId) || '-',
        targetProjectVersionName: findVersionName(s.targetPvId) || '-',
        language: langRef.current,
        model: s.alignModel,
        report: s.alignReport,
      });
      const savedRec = saved && typeof saved === 'object' ? (saved as Record<string, unknown>) : null;
      const rec = savedRec && typeof savedRec.comparison === 'object' && savedRec.comparison
        ? (savedRec.comparison as Record<string, unknown>)
        : null;
      if (rec) {
        patch({
          alignReport: typeof rec.report === 'object' && rec.report ? (rec.report as Record<string, unknown>) : s.alignReport,
          alignUpdatedAt: typeof rec.updatedAt === 'string' && rec.updatedAt ? rec.updatedAt : s.alignUpdatedAt,
        });
      }
      return true;
    } catch {
      // 报告同步失败：告知调用方，采纳 / 归档标记绝不静默丢失（可重试）。
      return false;
    }
  }, [getAlignQuery, getFullBaselinePvId, findVersionName, patch]);

  const bumpReport = useCallback(() => {
    patch((cur) => ({ alignReport: cur.alignReport ? { ...cur.alignReport } : cur.alignReport }));
  }, [patch]);

  const archiveRemoved = useCallback(
    (reqId: string, idx: number) => {
      const s = stateRef.current;
      const t = copyRef.current;
      const list = rawListOf(s.alignReport, 'removedByCode');
      const item = rawItemOf(list, idx);
      if (!item || !reqId || item.archived === true) return;
      void confirmAsk({
        title: t.confirmArchiveTitle,
        message: t.confirmArchiveMsg(String(item.reqCode ?? '') || reqId, String(item.reqTitle ?? '')),
        confirmLabel: t.actionArchive,
        cancelLabel: t.cancel,
      }).then(async (ok) => {
        if (!ok) return;
        try {
          await api.archiveRequirement(reqId);
          item.archived = true;
          const synced = await persistAlignReport();
          bumpReport();
          if (synced) void message.success(t.savedOk);
          else void message.warning(t.cmpReportSyncFailedToast(String(item.reqCode ?? '') || reqId));
          notifyDocsChanged();
        } catch (err) {
          // 原 modal.confirm 失败时静默留窗；这里按本文件其余动作的惯例给出可见报错。
          void message.error(errMsg(err));
        }
      });
    },
    [confirmAsk, persistAlignReport, bumpReport, message, notifyDocsChanged],
  );

  const runAlign = useCallback(async () => {
    const s0 = stateRef.current;
    const t = copyRef.current;
    // 恢复出来的「进行中」条目在当前键上时不可重复发起（与真实运行同口径，租期到点回落）。
    if (s0.restoredAlignRuns[getAlignKey(s0)]) return;
    const full = s0.mode === 'full';
    const hasCodePair = Boolean(s0.basePvId && s0.targetPvId && s0.basePvId !== s0.targetPvId);
    const hasDocPair = Boolean(s0.docId && s0.fromVersionId && s0.toVersionId && s0.fromVersionId !== s0.toVersionId);
    const runDocId = s0.docId;
    const runTargetPvId = s0.targetPvId;
    const runBasePvId = s0.basePvId;
    const runToId = full ? s0.toVersionId || '' : hasDocPair ? s0.toVersionId : '';
    const runFromId = full ? '' : hasDocPair ? s0.fromVersionId : '';

    if (full) {
      if (!runTargetPvId) {
        void message.info(t.cmpNeedCodeOrDocToast);
        return;
      }
      if (!getFullBaselinePvId(runTargetPvId)) {
        void message.info(t.cmpFullNeedBaselineToast);
        return;
      }
    } else if (!hasCodePair && !hasDocPair) {
      void message.info(t.cmpNeedCodeOrDocToast);
      return;
    }
    const runKey = getAlignKey(s0);

    patch({ alignLoading: true, alignError: '', alignRunKey: runKey });
    // WHTEST-1524 全量转交：对照不再由页面自收结果——占位（服务端原子 acquire，同键存活即拒绝，
    // WHTEST-1402 口径）后打开对话自动发送指令，对话侧 wharttest__requirement_code_compare 完成
    // 分析与落库；切走 iframe 不丢结果。占位由既有恢复机制展示「进行中」并随租期清理。
    // 转交引用页面自生成、登记时随占位行落库（与 doc_diff 同口径）。
    const handoffRef = AH.newHandoffRef();
    const saved = await api.savePageRun({
      kind: 'compare_align',
      runKey,
      acquire: true,
      progress: { mode: full ? 'full' : 'incremental', documentId: runDocId, handoffId: handoffRef, handoffPending: true },
    }).catch(() => null);
    if (saved && (saved as Record<string, unknown>).busy === true) {
      patch({ alignLoading: false, alignRunKey: '' });
      void message.error(t.analysisHandoffBusy);
      return;
    }
    const prompt = AH.buildPrompt(
      'align',
      [
        // 仅无文档时走 code_only；单版本文档 + 代码版本对走 incremental（带 documentId 限定存量需求范围，
        // from/to 为空，由后端按代码版本对拉变更集联合对照），避免 code_only + documentId 触发 invalid_input。
        ['mode', full ? 'full' : hasCodePair && !runDocId ? 'code_only' : 'incremental'],
        ['documentId', runDocId],
        ['fromVersionId', runFromId],
        ['toVersionId', runToId],
        ['targetProjectVersionId', runTargetPvId],
        ['baseProjectVersionId', full ? getFullBaselinePvId(runTargetPvId) : runBasePvId],
        ['language', langRef.current],
      ],
      null,
      t.alignHandoffPrompt,
    );
    try {
      await openChat(prompt, true, {
        title: langRef.current === 'en' ? 'Requirement-code comparison' : '需码对照',
        tools: ['wharttest__requirement_code_compare'],
        ref: handoffRef,
      });
    } catch (err) {
      // 宿主拒绝（apiAllowlist 未生效 / 旧宿主）时如实报错，不本地兜底；转交未成功撤掉占位。
      patch({ alignLoading: false, alignRunKey: '' });
      void message.error(errMsg(err) || formatAiError(err, t));
      void api.deletePageRun('compare_align', runKey).catch(() => null);
      return;
    }
    patch({ alignLoading: false, alignRunKey: '' });
    // 占位是存活运行：登记进恢复清单并武装租期核对，让面板显示「对照进行中」；
    // 对话侧工具落库完成后，刷新 / 重新选择版本对即可经 align/get 回读报告。
    patch({
      restoredAlignRuns: {
        ...stateRef.current.restoredAlignRuns,
        [runKey]: { updatedAtMs: Date.now() },
      },
    });
    void message.success(t.analysisHandoffToast);
  }, [getAlignKey, getFullBaselinePvId, patch, message]);

  /* ---------- 工作台初始化与上下文跟随 ---------- */

  const initWorkbench = useCallback(
    async (seq: number) => {
      const s = stateRef.current;
      const list = pvsRef.current;
      let restored: AlignRecordView | null = null;
      let restoredRaw: Record<string, unknown> | null = null;
      if (!s.docId && !s.targetPvId) {
        try {
          const res = await api.getCompareAlign({ latest: '1' });
          if (seq !== initSeqRef.current) return;
          const candRaw =
            res.comparison && typeof res.comparison === 'object' ? (res.comparison as Record<string, unknown>) : null;
          const cand = asAlignRecord(candRaw);
          const docs = docListRef.current;
          if (
            cand &&
            candRaw &&
            (!cand.documentId || docs.some((d) => d.id === cand.documentId))
          ) {
            const pvIdSet = new Set(list.map((v) => String(v.id)));
            const currentVersionId = hostVersionIdRef.current;
            const targetMatchesCurrent =
              !currentVersionId ||
              !cand.targetProjectVersionId ||
              String(cand.targetProjectVersionId) === String(currentVersionId);
            const pvsValid =
              (!cand.baseProjectVersionId || pvIdSet.has(String(cand.baseProjectVersionId))) &&
              (!cand.targetProjectVersionId || pvIdSet.has(String(cand.targetProjectVersionId)));
            if (targetMatchesCurrent && pvsValid) {
              restored = cand;
              restoredRaw = candRaw;
            }
          }
        } catch {
          /* 尽力而为：拉不到就按默认规则选择 */
        }
      }
      if (seq !== initSeqRef.current) return;

      if (restored && restoredRaw) {
        const full = restored.mode === 'full';
        let basePvId = restored.baseProjectVersionId;
        const nextPatch: Partial<CmpState> = {
          mode: full ? 'full' : 'incremental',
          targetPvId: restored.targetProjectVersionId,
          docId: restored.documentId,
          fromVersionId: full ? '' : restored.fromVersionId,
          toVersionId: restored.toVersionId,
          alignReport: typeof restoredRaw.report === 'object' && restoredRaw.report ? (restoredRaw.report as Record<string, unknown>) : null,
          alignModel: restored.model,
          alignUpdatedAt: restored.updatedAt,
          alignError: '',
        };
        if (full && !basePvId) {
          // 全量对照的报告不存基线（读的是累计变更），但代码变更页签仍需要一个基线下拉值。
          basePvId = getFullBaselinePvId(restored.targetProjectVersionId);
        }
        nextPatch.basePvId = basePvId;
        patch(nextPatch);
        patch((cur) => ({ alignLoadedKey: getAlignKey(cur) }));
      } else if (list.length >= 2) {
        const validIds = new Set(list.map((v) => String(v.id)));
        const cur = stateRef.current;
        let targetPvId = cur.targetPvId;
        if (!validIds.has(String(targetPvId))) {
          const currentVersionId = hostVersionIdRef.current;
          targetPvId =
            list.find((v) => String(v.id) === String(currentVersionId))?.id ?? list[0].id;
        }
        let basePvId = cur.basePvId;
        if (!validIds.has(String(basePvId)) || basePvId === targetPvId) {
          const idx = list.findIndex((v) => String(v.id) === String(targetPvId));
          const fallbackBase = list[idx + 1] ?? list.find((v) => String(v.id) !== String(targetPvId));
          basePvId = fallbackBase?.id ?? list[0].id;
        }
        patch({ targetPvId, basePvId });
      } else if (list.length === 1) {
        patch({ targetPvId: list[0].id, basePvId: list[0].id });
      } else {
        patch({ targetPvId: '', basePvId: '' });
      }

      const docs = docListRef.current;
      let nextDocId = restored ? restored.documentId : '';
      if (!nextDocId && docs.some((d) => d.id === stateRef.current.docId)) {
        nextDocId = stateRef.current.docId;
      }
      if (!nextDocId && docs.length) {
        const multiVerDoc = docs.find((d) => Array.isArray(d.versionsSummary) && d.versionsSummary.length >= 2);
        nextDocId = (multiVerDoc ?? docs[0]).id;
      }
      const s2 = stateRef.current;
      const keepExistingRevs = Boolean(
        restored || (nextDocId && nextDocId === s2.docId && s2.fromVersionId && s2.toVersionId),
      );
      await Promise.all([
        loadDocDiff(nextDocId, {
          fromVersionId: keepExistingRevs ? s2.fromVersionId : '',
          toVersionId: keepExistingRevs ? s2.toVersionId : '',
          autoMatchPv: !keepExistingRevs,
        }),
        loadChangeset(),
      ]);
    },
    [getAlignKey, getFullBaselinePvId, patch, loadDocDiff, loadChangeset],
  );

  const initSeqStable = useRef(initWorkbench);
  useEffect(() => {
    initSeqStable.current = initWorkbench;
  }, [initWorkbench]);

  // 项目切换：清空全部对照选择（与 legacy applyHostContext 的项目分支同口径），随后重新初始化。
  const projectIdRef = useRef(host.projectId);
  useEffect(() => {
    if (projectIdRef.current === host.projectId) return;
    projectIdRef.current = host.projectId;
    reqSeqRef.current += 1;
    csSeqRef.current += 1;
    docAiReqSeqRef.current += 1;
    alignReqSeqRef.current += 1;
    patch({
      docId: '',
      versions: [],
      fromVersionId: '',
      toVersionId: '',
      diff: null,
      diffLoading: false,
      diffError: '',
      docAi: null,
      changeset: null,
      changeDoc: null,
      codeLoading: false,
      codeError: '',
      changeDocError: '',
      restoredCodeDocRuns: {},
      alignReport: null,
      alignModel: '',
      alignUpdatedAt: '',
      alignLoadedKey: '',
      alignLoading: false,
      alignError: '',
      alignRunKey: '',
    });
  }, [host.projectId, patch]);

  useEffect(() => {
    if (!host.ready) return;
    const seq = ++initSeqRef.current;
    void initSeqStable.current(seq);
    // 跟随顶栏版本范围 / 项目：保留仍有效的选择重载（preserveSelection 语义）。
  }, [host.ready, host.projectId, host.versionId, host.scopePref]);

  // 外部入口（文档预览抽屉「版本对比」）：变化时选中文档并落到「需求变更」子页签。
  const focusDocIdRef = useRef('');
  useEffect(() => {
    const target = String(focusDocId || '').trim();
    if (!target || focusDocIdRef.current === target) return;
    focusDocIdRef.current = target;
    if (!docListRef.current.some((d) => d.id === target)) return;
    patch({ subView: 'doc' });
    void loadDocDiff(target, { autoMatchPv: true });
  }, [focusDocId, patch, loadDocDiff]);

  /* ---------- 对照运行的落库恢复与心跳 ---------- */

  const pageRunsClockRef = useRef({ serverNow: 0, fetchedAt: 0 });
  const pageRunsNow = useCallback(() => {
    const c = pageRunsClockRef.current;
    return c.serverNow > 0 ? c.serverNow + Math.max(0, Date.now() - c.fetchedAt) : Date.now();
  }, []);
  const recheckTimersRef = useRef<Map<string, number>>(new Map());
  // 前向引用对账（声明在下方）：租期到点的核对要把对话侧工具回写的终态行交给对账收敛，
  // 而不是当孤儿盲删（WHTEST-2399 / 2403：占位行租期由工具续约、终态由工具回写）。
  const reconcileHandoffRef = useRef<((rows?: unknown) => Promise<Set<string>>) | null>(null);

  const recheckRestoredAlign = useCallback(
    async (runKey: string) => {
      if (!stateRef.current.restoredAlignRuns[runKey]) return;
      let rows: unknown = [];
      try {
        const res = await api.pageRuns({ kind: 'compare_align' });
        rows = res.runs;
        pageRunsClockRef.current = { serverNow: PR.toMillis(res.serverNow), fetchedAt: Date.now() };
      } catch {
        return; // 拉取失败：条目原样留着，到下一次到点再核对
      }
      const run = PR.restoredAlignRun(rows, runKey, pageRunsNow());
      if (run) {
        patch((s) => ({
          restoredAlignRuns: { ...s.restoredAlignRuns, [runKey]: { updatedAtMs: run.updatedAtMs } },
        }));
        const timers = recheckTimersRef.current;
        const prev = timers.get(runKey);
        if (prev !== undefined) window.clearTimeout(prev);
        timers.set(
          runKey,
          window.setTimeout(() => {
            timers.delete(runKey);
            void recheckRestoredAlign(runKey);
          }, Math.max(0, run.updatedAtMs + PR.LEASE_MS - pageRunsNow())),
        );
        return;
      }
      // 不再 live：终态行（对话侧工具回写 done / failed / cancelled）交给对账收敛——当前键
      // 命中时撤占位给报告 / 可读失败态（删行在收敛里做）；键不匹配的终态行与真孤儿
      // （running 超租期）按孤儿清理，恢复条目一并撤下。
      const { terminal } = PR.partitionRuns(rows, pageRunsNow());
      const row = terminal.find((item) => item.kind === 'compare_align' && item.runKey === runKey);
      if (row && getAlignKey(stateRef.current) === runKey) {
        await reconcileHandoffRef.current?.(rows);
        return;
      }
      void api.deletePageRun('compare_align', runKey).catch(() => null);
      patch((s) => {
        const next = { ...s.restoredAlignRuns };
        delete next[runKey];
        return { restoredAlignRuns: next };
      });
    },
    [pageRunsNow, patch, getAlignKey],
  );

  useEffect(() => {
    if (!host.ready) return;
    let cancelled = false;
    void (async () => {
      let res: Awaited<ReturnType<typeof api.pageRuns>> | null = null;
      try {
        res = await api.pageRuns({});
      } catch {
        return; // 尽力而为：拉不到就不恢复；孤儿行由下次加载或发起页收尾清理
      }
      if (cancelled || !res || !Array.isArray(res.runs)) return;
      pageRunsClockRef.current = { serverNow: PR.toMillis(res.serverNow), fetchedAt: Date.now() };
      const { live, stale, terminal } = PR.partitionRuns(res.runs, pageRunsNow());
      const restored: Record<string, { updatedAtMs: number }> = {};
      const restoredCodeDoc: Record<string, { updatedAtMs: number }> = {};
      const timers = recheckTimersRef.current;
      for (const run of live) {
        if (run.kind !== 'compare_align' && run.kind !== 'code_doc') continue;
        if (run.kind === 'compare_align') {
          restored[run.runKey] = { updatedAtMs: run.updatedAtMs };
          const prev = timers.get(run.runKey);
          if (prev !== undefined) window.clearTimeout(prev);
          timers.set(
            run.runKey,
            window.setTimeout(() => {
              timers.delete(run.runKey);
              void recheckRestoredAlign(run.runKey);
            }, Math.max(0, run.updatedAtMs + PR.LEASE_MS - pageRunsNow())),
          );
        } else {
          // 「AI 差异说明」占位恢复（评审 / 拆分同口径）：重进页面仍显示「已转交对话执行」，
          // 对话侧落库后由信号 / 兜底轮询回读清占位。
          restoredCodeDoc[run.runKey] = { updatedAtMs: run.updatedAtMs };
        }
      }
      patch({
        ...(Object.keys(restored).length ? { restoredAlignRuns: restored } : {}),
        ...(Object.keys(restoredCodeDoc).length ? { restoredCodeDocRuns: restoredCodeDoc } : {}),
      });
      if (cancelled) return;
      // 工具回写的终态行（done / failed / cancelled）先交对账消费：当前键命中的撤占位给
      // 报告 / 失败态；对账把消费过的键回传，剩下的（不属于当前选择）与「running 超租期」
      // 的真孤儿一并删行——终态行不能盲删，否则失败 / 中断事实永远到不了页面（WHTEST-2399）。
      let consumed: Set<string> | null = null;
      try {
        consumed = (await reconcileHandoffRef.current?.(res.runs)) ?? null;
      } catch {
        consumed = null;
      }
      if (cancelled) return;
      const eaten = consumed ?? new Set<string>();
      for (const run of terminal) {
        if (!HF.COMPARE_HANDOFF_KINDS.has(run.kind) || eaten.has(`${run.kind}\n${run.runKey}`)) continue;
        void api.deletePageRun(run.kind, run.runKey).catch(() => null);
      }
      for (const run of stale) {
        if (run.status !== 'running' || !HF.COMPARE_HANDOFF_KINDS.has(run.kind)) continue;
        void api.deletePageRun(run.kind, run.runKey).catch(() => null);
      }
    })();
    return () => {
      cancelled = true;
      for (const timer of recheckTimersRef.current.values()) window.clearTimeout(timer);
      recheckTimersRef.current.clear();
    };
  }, [host.ready, pageRunsNow, recheckRestoredAlign, patch]);

  // 占位行的存活租期由对话侧工具续约（保活同源）：页面不再心跳——页面心跳既撑不住切页
  //（iframe 被销毁），也会在工具死后把行续成假活。本页是否「进行中」一律以行状态为准。

  /* ---------- 对话结束信号：核对转交占位、回读已落库产物（WHTEST-1524 收尾） ---------- */

  // 关闭占位行的 handoffPending（服务端按 {**existing, **incoming} 合并 progress：只覆盖这一个键，
  // 不冲掉 mode / documentId / handoffId 等转交映射）。失败不重试：行按租期自然过期。
  const closeHandoffPending = useCallback((kind: string, runKey: string) => {
    void api.savePageRun({ kind, runKey, progress: { handoffPending: false } }).catch(() => null);
  }, []);

  // 一次信号只跑一轮核对：信号是弱通知（at-most-once），上一轮未收尾时丢弃本轮等下次触发。
  // 返回本轮消费掉的行键集合（`kind\nrunKey`）：挂载对账据此只删没被消费的终态行。
  const handoffBusyRef = useRef(false);
  const reconcileHandoffRuns = useCallback(async (rowsPrefetched?: unknown): Promise<Set<string>> => {
    const consumed = new Set<string>();
    if (handoffBusyRef.current) return consumed;
    handoffBusyRef.current = true;
    try {
      let rows: unknown = rowsPrefetched;
      if (!Array.isArray(rows)) {
        try {
          const res = await api.pageRuns({});
          rows = res.runs;
          pageRunsClockRef.current = { serverNow: PR.toMillis(res.serverNow), fetchedAt: Date.now() };
        } catch {
          return consumed; // 拉不到运行行：本轮放弃，占位按既有租期机制收敛
        }
      }
      // 三类行（WHTEST-2399 / 2403 对账口径）：live = 对话侧工具续租中的真进行中；terminal =
      // 工具回写的 done / failed / cancelled（成功回读产物、失败中断给可读原因后删行）；
      // 「running 超租期」才是孤儿（挂载清理删——工具死了不再挡重发起）。
      const { live, terminal } = PR.partitionRuns(rows, pageRunsNow());
      const s = stateRef.current;
      const terminalRowOf = (kind: string, runKey: string) =>
        terminal.find((run) => run.kind === kind && run.runKey === runKey) || null;

      // 需求变更：当前文档 × 修订对的差异分析转交占位 → 回读已落库分析
      const pairValid = Boolean(s.docId && s.fromVersionId && s.toVersionId && s.fromVersionId !== s.toVersionId);
      const docDiffKey = pairValid ? HF.docDiffRunKey(s.docId, s.fromVersionId, s.toVersionId) : '';
      const docDiffRun = docDiffKey
        ? live.find((run) => run.kind === 'doc_diff' && HF.isHandoffRun(run) && run.runKey === docDiffKey)
        : null;
      // 差异分析失败 / 中断（failed / cancelled，对话侧工具回写终态）：面板从「已转交对话执行」
      // 占位切到错误文案，重新点按钮即可再发起（WHTEST-2399 / 2396：中断后可立即重发起）。
      const failedDiff = docDiffKey
        ? HF.handoffTerminalFailure(terminalRowOf('doc_diff', docDiffKey), copyRef.current.cmpDocDiffHandoffFailed)
        : null;
      if (failedDiff) {
        consumed.add(`doc_diff\n${docDiffKey}`);
        const cur = stateRef.current;
        const key = docAiKeyOf(cur);
        if (cur.docAi && cur.docAi.key === key && cur.docAi.handoffPending) {
          patch({ docAi: { key, loading: false, text: '', model: '', error: failedDiff.reason, handoffPending: false } });
        }
        void api.deletePageRun('doc_diff', docDiffKey).catch(() => null);
      }
      // 终态 done（工具回写）：探测一次产物——落库即出报告；没落库（异常兜底）撤占位回空态。
      // 行消费后删除，不再留在列表里。
      const doneDiffRow = docDiffKey && !failedDiff ? terminalRowOf('doc_diff', docDiffKey) : null;
      if (doneDiffRow && doneDiffRow.status === 'done') {
        consumed.add(`doc_diff\n${docDiffKey}`);
        try {
          const probe = await api.getDocDiffAnalysis({
            documentId: s.docId,
            fromVersionId: s.fromVersionId,
            toVersionId: s.toVersionId,
          });
          const rec = (probe as { analysis?: Record<string, unknown> }).analysis || {};
          const text = HF.isArtifactLanded('doc_diff', probe)
            ? typeof rec.text === 'string' ? rec.text : ''
            : '';
          const cur = stateRef.current;
          const key = docAiKeyOf(cur);
          if (cur.docAi && cur.docAi.key === key && cur.docAi.handoffPending) {
            docAiReqSeqRef.current += 1;
            patch({ docAi: { key, loading: false, text, model: typeof rec.model === 'string' ? rec.model : '', error: '', handoffPending: false } });
          }
        } catch {
          const cur = stateRef.current;
          const key = docAiKeyOf(cur);
          if (cur.docAi && cur.docAi.key === key && cur.docAi.handoffPending) {
            patch({ docAi: { key, loading: false, text: '', model: '', error: '', handoffPending: false } });
          }
        }
        void api.deletePageRun('doc_diff', docDiffKey).catch(() => null);
      }
      if (docDiffRun) {
        try {
          const probe = await api.getDocDiffAnalysis({
            documentId: s.docId,
            fromVersionId: s.fromVersionId,
            toVersionId: s.toVersionId,
          });
          if (HF.shouldClearHandoff('doc_diff', docDiffRun, probe)) {
            const cur = stateRef.current;
            const key = docAiKeyOf(cur);
            const rec = (probe as { analysis?: Record<string, unknown> }).analysis || {};
            if (cur.docAi && cur.docAi.key === key && cur.docAi.handoffPending) {
              docAiReqSeqRef.current += 1;
              patch({
                docAi: {
                  key,
                  loading: false,
                  text: typeof rec.text === 'string' ? rec.text : '',
                  model: typeof rec.model === 'string' ? rec.model : '',
                  error: '',
                  handoffPending: false,
                },
              });
            }
            closeHandoffPending('doc_diff', docDiffRun.runKey);
          }
        } catch {
          /* 回读失败：占位保持，等下一次信号或租期收敛 */
        }
      }

      // 代码变更「AI 差异说明」转交占位：按 generate:false 读路径回读——文档已落库（ready 且正文
      // 非空）即清占位并刷新面板。行查找覆盖 live + 终态行：对话侧生成可达数分钟，行租期由
      // 工具续约、终态由工具回写，落库 / 失败都从这里收敛（页内等待不再被 150 秒租期截断）。
      const codeDocKey = HF.codeDocRunKey(s.targetPvId, s.basePvId, langRef.current);
      if (s.restoredCodeDocRuns[codeDocKey]) {
        const codeDocRow = [...live, ...terminal].find(
          (run) => run.kind === 'code_doc' && run.runKey === codeDocKey,
        );
        // 行已终态（对话侧回写 done / failed / cancelled）也一并收敛：done 走下面的落库回读，
        // failed / cancelled 撤占位给可读失败态（有旧文档时保留文档不遮），重新点按钮即可再发起。
        const codeDocTerminated = Boolean(codeDocRow) && String(codeDocRow?.status || '') !== 'running';
        try {
          const probe = await rpcHost<unknown>(
            'host.project.changeDoc',
            {
              versionId: s.targetPvId,
              base: s.basePvId,
              lang: langRef.current,
              generate: false,
              regenerate: false,
            },
            120000,
          ).catch(() => null);
          // 行已被别的路径删掉（无行可等）时按合成占位判定：只要文档落库就清。
          const rowForCheck = codeDocRow && !codeDocTerminated
            ? codeDocRow
            : { status: 'running', progress: { handoffPending: true } };
          const landed = HF.shouldClearHandoff('code_doc', rowForCheck, probe);
          const termFailure = codeDocTerminated
            ? HF.handoffTerminalFailure(codeDocRow, copyRef.current.cmpCodeDocHandoffFailed)
            : null;
          const failReason = termFailure ? termFailure.reason : '';
          if (landed || failReason) {
            const hasDoc = Boolean(stateRef.current.changeDoc?.doc?.content);
            patch((state) => {
              const next = { ...state.restoredCodeDocRuns };
              delete next[codeDocKey];
              return {
                restoredCodeDocRuns: next,
                ...(landed ? { changeDoc: asChangeDoc(probe), codeError: '' } : {}),
                ...(!landed && failReason
                  ? { changeDocError: hasDoc ? state.changeDocError : failReason }
                  : {}),
              };
            });
            if (codeDocRow && landed) closeHandoffPending('code_doc', codeDocKey);
            if (codeDocRow && codeDocTerminated) {
              consumed.add(`code_doc\n${codeDocRow.runKey}`);
              void api.deletePageRun('code_doc', codeDocRow.runKey).catch(() => null);
            }
          }
        } catch {
          /* 回读失败：占位保持，等下一次信号或轮询 */
        }
      }

      // 需码对照：当前键的对照转交占位 → 回读已落库报告
      const alignRun = live.find(
        (run) => run.kind === 'compare_align' && HF.isHandoffRun(run) && run.runKey === getAlignKey(s),
      );
      if (alignRun) {
        try {
          const probe = await api.getCompareAlign(getAlignQuery(s));
          if (HF.shouldClearHandoff('compare_align', alignRun, probe)) {
            const cur = stateRef.current;
            const curKey = getAlignKey(cur);
            if (curKey === alignRun.runKey) {
              const rec = asAlignRecord((probe as { comparison?: unknown }).comparison);
              const rawComparison = (probe as { comparison?: Record<string, unknown> }).comparison;
              if (rec?.report && rawComparison) {
                alignReqSeqRef.current += 1;
                patch((state) => {
                  const restored = { ...state.restoredAlignRuns };
                  delete restored[curKey];
                  return {
                    alignReport: rawComparison.report as Record<string, unknown>,
                    alignModel: rec.model,
                    alignUpdatedAt: rec.updatedAt,
                    alignLoadedKey: curKey,
                    alignError: '',
                    restoredAlignRuns: restored,
                  };
                });
              }
            }
            closeHandoffPending('compare_align', alignRun.runKey);
          }
        } catch {
          /* 回读失败：占位保持 */
        }
      }

      // 需码对照失败 / 中断：当前键的占位行已终态 failed / cancelled（对话侧工具回写）→
      // 撤恢复条目、清占位行，面板落到错误态（AlignPanel 的 error 分支自带「重试」按钮），
      // 不再一直显示「对照进行中」（WHTEST-2399 / 2396）。
      const alignKeyNow = getAlignKey(s);
      const termAlign = HF.handoffTerminalFailure(terminalRowOf('compare_align', alignKeyNow), copyRef.current.cmpAlignHandoffFailed);
      if (termAlign) {
        consumed.add(`compare_align\n${alignKeyNow}`);
        patch((state) => {
          const restored = { ...state.restoredAlignRuns };
          delete restored[alignKeyNow];
          return {
            alignLoading: false,
            alignError: state.alignLoadedKey === alignKeyNow && state.alignReport ? state.alignError : termAlign.reason,
            restoredAlignRuns: restored,
          };
        });
        void api.deletePageRun('compare_align', alignKeyNow).catch(() => null);
      }
      // 需码对照终态 done：探测一次已落库报告——有就出报告，没有（异常兜底）撤恢复条目回落。
      const doneAlignRow = !termAlign ? terminalRowOf('compare_align', alignKeyNow) : null;
      if (doneAlignRow && doneAlignRow.status === 'done') {
        consumed.add(`compare_align\n${alignKeyNow}`);
        try {
          const probe = await api.getCompareAlign(getAlignQuery(s));
          const cur = stateRef.current;
          const rec = asAlignRecord((probe as { comparison?: unknown }).comparison);
          const rawComparison = (probe as { comparison?: Record<string, unknown> }).comparison;
          if (rec?.report && rawComparison && getAlignKey(cur) === alignKeyNow) {
            alignReqSeqRef.current += 1;
            patch((state) => {
              const restored = { ...state.restoredAlignRuns };
              delete restored[alignKeyNow];
              return {
                alignReport: rawComparison.report as Record<string, unknown>,
                alignModel: rec.model,
                alignUpdatedAt: rec.updatedAt,
                alignLoadedKey: alignKeyNow,
                alignError: '',
                restoredAlignRuns: restored,
              };
            });
          } else {
            patch((state) => {
              const restored = { ...state.restoredAlignRuns };
              delete restored[alignKeyNow];
              return { alignLoading: false, restoredAlignRuns: restored };
            });
          }
        } catch {
          patch((state) => {
            const restored = { ...state.restoredAlignRuns };
            delete restored[alignKeyNow];
            return { alignLoading: false, restoredAlignRuns: restored };
          });
        }
        void api.deletePageRun('compare_align', alignKeyNow).catch(() => null);
      }

      // 提交影响分析：当前版本对下仍挂着转交占位的行 → 经状态机门面回读缓存产物（命中缓存即已落库）。
      // WHTEST-1524 全量转交后分析由对话侧工具落库：prepare 端点与请求拼装收在 commitImpact.js
      // 模块内，工作台不直接持有端点（tests/requirementsCommitImpact.test.ts 同步钉住这一口径）。
      // 行查找覆盖 live + 终态行：工具回写 done / failed / cancelled 都从这里收敛。
      const st = ciRef.current;
      for (const run of [...live, ...terminal]) {
        if (run.kind !== 'commit_impact') continue;
        const isLivePending = HF.isHandoffRun(run);
        const isTerminal = run.status !== 'running';
        if (!isLivePending && !isTerminal) continue;
        const parsed = HF.parseCommitImpactRunKey(run.runKey);
        if (!parsed || parsed.basePvId !== s.basePvId || parsed.targetPvId !== s.targetPvId) continue;
        const rowState = CI.row(st, parsed.commitKey);
        if (!rowState) continue;
        const commit = (s.changeset?.commits ?? []).find((c) => CI.keyOf(c) === parsed.commitKey);
        if (!commit) continue;
        const converge = (apply: () => void) => {
          apply();
          if (isTerminal) {
            consumed.add(`commit_impact\n${run.runKey}`);
            void api.deletePageRun('commit_impact', run.runKey).catch(() => null);
          } else {
            closeHandoffPending('commit_impact', run.runKey);
          }
        };
        if (isTerminal && run.status !== 'done') {
          // 失败 / 中断（对话侧工具回写终态）：行给可读错误 + 重试入口，不再挂着占位。
          const reason =
            HF.handoffTerminalFailure(run, copyRef.current.cmpCommitImpactHandoffFailed)?.reason || '';
          converge(() => {
            if (CI.row(st, parsed.commitKey) === rowState) {
              rowState.status = 'error';
              rowState.error = reason;
              rowState.progress = null;
              bumpCi();
            }
          });
          continue;
        }
        try {
          const probe = await CI.readLandedAnalysis({
            commit,
            changeset: s.changeset,
            basePvId: s.basePvId,
            targetPvId: s.targetPvId,
            basePvName: findVersionName(s.basePvId),
            targetPvName: findVersionName(s.targetPvId),
            lang: langRef.current,
            invoke: (method, httpMethod, payload) => rawInvoke(method, httpMethod, payload),
          });
          const landed = Boolean(probe) && (isLivePending ? HF.shouldClearHandoff('commit_impact', run, probe) : HF.isArtifactLanded('commit_impact', probe));
          if (landed) {
            converge(() => {
              if (CI.row(st, parsed.commitKey) === rowState) {
                const analysis = (probe as { analysis?: unknown }).analysis;
                rowState.analysis = (analysis && typeof analysis === 'object' ? analysis : null) as ImpactAnalysis | null;
                rowState.progress = null;
                bumpCi();
              }
            });
          } else if (isTerminal) {
            // 终态 done 但缓存没命中（异常兜底）：撤占位回落，不把行留在列表里。
            converge(() => {
              if (CI.row(st, parsed.commitKey) === rowState) {
                rowState.progress = null;
                rowState.analysis = null;
                bumpCi();
              }
            });
          }
        } catch {
          if (isTerminal) {
            // 回读失败且行已终态：撤占位回落（不会再有结果），行消费掉。
            converge(() => {
              if (CI.row(st, parsed.commitKey) === rowState) {
                rowState.progress = null;
                rowState.analysis = null;
                bumpCi();
              }
            });
          }
          /* live 行回读失败：占位保持 */
        }
      }

      // 恢复条目对账（挂载恢复与本页发起共用一份清单）：行已不在或不再是存活运行（工具
      // 终态回写 / 已被消费删除）的条目撤下——占位条目跟着行的真实状态走，不自行续命。
      const knownRows = new Map([...live, ...terminal].map((run) => [`${run.kind}\n${run.runKey}`, run]));
      patch((state) => {
        let changed = false;
        const nextAlign = { ...state.restoredAlignRuns };
        for (const key of Object.keys(nextAlign)) {
          const row = knownRows.get(`compare_align\n${key}`);
          if (!row || !PR.isLiveRun(row, pageRunsNow())) {
            delete nextAlign[key];
            changed = true;
          }
        }
        const nextCodeDoc = { ...state.restoredCodeDocRuns };
        for (const key of Object.keys(nextCodeDoc)) {
          const row = knownRows.get(`code_doc\n${key}`);
          if (!row || !PR.isLiveRun(row, pageRunsNow())) {
            delete nextCodeDoc[key];
            changed = true;
          }
        }
        return changed ? { restoredAlignRuns: nextAlign, restoredCodeDocRuns: nextCodeDoc } : {};
      });

      // 对账没消费到的对照家族终态行（不属于当前任何待收尾占位）：事实已过时或已交付，
      // 删行防堆积。其它视图的 kind（评审 / 拆解等）不归这边管，一个都不碰。
      for (const run of terminal) {
        if (!HF.COMPARE_HANDOFF_KINDS.has(run.kind) || consumed.has(`${run.kind}\n${run.runKey}`)) continue;
        void api.deletePageRun(run.kind, run.runKey).catch(() => null);
      }
      return consumed;
    } finally {
      handoffBusyRef.current = false;
    }
  }, [pageRunsNow, patch, docAiKeyOf, getAlignKey, getAlignQuery, closeHandoffPending, findVersionName, bumpCi]);
  // 渲染期直接接线（幂等）：挂载对账可能赶在任何 effect 之前跑到（取数桩即时 resolve），
  // ref 赋值不能晚于第一次消费。
  reconcileHandoffRef.current = reconcileHandoffRuns;

  // dataChangeSignal 消费（与 RequirementsWorkbench 同款 lastSignalRef 口径）：首帧不触发，
  // 之后每次信号对活着的转交占位逐个重拉面板数据——产物已落库就清占位并关闭 handoffPending。
  const lastDataSignalRef = useRef(dataChangeSignal);
  useEffect(() => {
    if (!host.ready) return;
    const changed = HF.handoffSignalChanged(lastDataSignalRef.current, dataChangeSignal);
    lastDataSignalRef.current = dataChangeSignal;
    if (changed) void reconcileHandoffRuns();
  }, [host.ready, dataChangeSignal, reconcileHandoffRuns]);

  // 转交占位的兜底轮询（失败路径不派信号）：对照 / 差异分析占位挂在面板上期间，每拍（与心跳同节奏
  // 20s）核对一次——产物落库即清占位出报告（成功路径不依赖弱信号是否送达），占位行已终态 failed
  // 则给显式失败态。没有占位时不核对，开销为零。
  useEffect(() => {
    if (!host.ready) return undefined;
    const timer = window.setInterval(() => {
      const s = stateRef.current;
      const hasPending =
        Boolean(s.docAi?.handoffPending) ||
        Object.keys(s.restoredAlignRuns).length > 0 ||
        Object.keys(s.restoredCodeDocRuns).length > 0;
      if (hasPending) void reconcileHandoffRuns();
    }, PR.HEARTBEAT_MS);
    return () => window.clearInterval(timer);
  }, [host.ready, reconcileHandoffRuns]);

  /* ---------- 提交影响分析（utils/commitImpact.js 行级状态机） ---------- */

  // 缓存键含版本对与语言：范围一变，旧行状态全部作废。
  useEffect(() => {
    CI.syncScope(ciRef.current, cmp.basePvId + '|' + cmp.targetPvId + '|' + lang);
  }, [cmp.basePvId, cmp.targetPvId, lang]);

  const changesetKey = cmp.changeset;
  useEffect(() => {
    // 变更集重载后，不在清单里的提交不再保留状态。
    const commits = changesetKey?.commits ?? [];
    CI.prune(ciRef.current, commits.map((c) => CI.keyOf(c)));
  }, [changesetKey]);

  const runImpact = useCallback(
    async (key: string, opts: { force?: boolean } = {}) => {
      const s = stateRef.current;
      const t = copyRef.current;
      const st = ciRef.current;
      const commit = (s.changeset?.commits ?? []).find((c) => CI.keyOf(c) === key);
      if (!commit || !s.basePvId || !s.targetPvId) return;
      // WHTEST-1524 全量转交：逐提交影响分析不再由页面自跑（prepare → 取数 → 模型 → save）——
      // 占位（commit_impact，无并发互斥需求、租期自然过期）后打开对话自动发送指令，
      // 对话侧 wharttest__requirement_commit_impact 完成分析与落库；切走 iframe 不丢结果。
      const runKey = `commit:${key}:${s.basePvId}->${s.targetPvId}`;
      const shortSha = CI.shortSha(commit.sha);
      const repoName = String(commit.repoName || commit.repoId || '');
      const summary = String(commit.summary || '').slice(0, 140);
      // 转交引用页面自生成、登记时随占位行落库（与 doc_diff 同口径）。
      const handoffRef = AH.newHandoffRef();
      void api.savePageRun({
        kind: 'commit_impact',
        runKey,
        progress: { repoName, shortSha, summary, handoffId: handoffRef, handoffPending: true },
      }).catch(() => null);
      // 行转入加载态（与 CI.analyze 同款直接改行对象 + bumpCi 触发重渲染）。
      const rowState = CI.row(st, key);
      if (rowState) {
        rowState.status = 'loading';
        rowState.analysis = null;
        rowState.error = '';
        // 行级转交占位标记：对话结束信号到达时据此识别待核对的行（真实直跑分析不经这里）。
        rowState.progress = { handoffPending: true };
      }
      bumpCi();
      const prompt = AH.buildPrompt(
        'commit_impact',
        [
          ['targetProjectVersionId', s.targetPvId],
          ['baseProjectVersionId', s.basePvId],
          ['repoId', String(commit.repoId || '')],
          ['sha', String(commit.sha || '')],
          ['language', langRef.current],
        ],
        null,
        t.commitImpactHandoffPrompt,
      );
      try {
        await openChat(prompt, true, {
          title: langRef.current === 'en' ? 'Commit impact analysis' : '提交影响分析',
          tools: ['wharttest__requirement_commit_impact'],
          ref: handoffRef,
        });
      } catch (err) {
        // 宿主拒绝（apiAllowlist 未生效 / 旧宿主）时如实报错，不本地兜底；转交未成功撤掉占位并复原行。
        void message.error(errMsg(err) || formatAiError(err, t));
        void api.deletePageRun('commit_impact', runKey).catch(() => null);
        if (rowState) {
          rowState.status = 'error';
          rowState.error = formatAiError(err, t);
          rowState.progress = null;
        }
        bumpCi();
        return;
      }
      // 行转入「已转交」展示：分析在对话里进行；对话侧工具落库后，重新发起（force）或刷新
      // 会经既有回读路径读到报告。
      if (rowState) {
        rowState.status = 'ready';
        rowState.analysis = { content: t.analysisHandoffNotice };
      }
      bumpCi();
      void message.success(t.analysisHandoffToast);
    },
    [patch],
  );

  const toggleImpact = useCallback(
    (key: string) => {
      const st = ciRef.current;
      const entry = CI.row(st, key);
      const opening = !(entry && entry.open);
      CI.setOpen(st, key, opening);
      bumpCi();
      // 第一次展开直接分析（命中缓存立刻出结果）；已有结果的行再展开只是重新展示。
      if (opening && (!entry || entry.status === 'idle')) void runImpact(key);
    },
    [runImpact],
  );

  const closeImpact = useCallback((key: string) => {
    CI.setOpen(ciRef.current, key, false);
    bumpCi();
  }, []);

  const copyImpact = useCallback(
    async (key: string) => {
      const t = copyRef.current;
      const entry = CI.row(ciRef.current, key);
      if (!entry || entry.status !== 'ready' || !entry.analysis) return;
      const text = CI.composeCopyText(
        impactSubjectPairs(entry.analysis, t).map(([label, value]) => t.cmpImpactField(label, value)),
        entry.analysis.content,
      );
      const ok = await CI.copyText(text);
      if (ok) void message.success(t.cmpImpactCopied);
      else void message.error(t.cmpImpactCopyFailed);
    },
    [message],
  );

  /* ---------- 加载态计时 ---------- */

  let anyImpactLoading = false;
  for (const row of ciRef.current.rows.values()) {
    if (row.open && row.status === 'loading') {
      anyImpactLoading = true;
      break;
    }
  }
  useEffect(() => {
    if (!anyImpactLoading) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [anyImpactLoading, ciVersion]);

  /* ---------- 交互处理 ---------- */

  const onBasePvChange = useCallback(
    (value: string) => {
      const next: Partial<CmpState> = { basePvId: value };
      const list = pvsRef.current;
      if (value === stateRef.current.targetPvId && list.length >= 2) {
        const alt = list.find((v) => v.id !== value);
        if (alt) next.targetPvId = alt.id;
      }
      patch(next);
      const docId = stateRef.current.docId;
      if (docId) void loadDocDiff(docId, { autoMatchPv: true });
      void loadChangeset();
    },
    [patch, loadDocDiff, loadChangeset],
  );

  const onTargetPvChange = useCallback(
    (value: string) => {
      const next: Partial<CmpState> = { targetPvId: value };
      const list = pvsRef.current;
      if (value === stateRef.current.basePvId && list.length >= 2) {
        const alt = list.find((v) => v.id !== value);
        if (alt) next.basePvId = alt.id;
      }
      patch(next);
      const docId = stateRef.current.docId;
      if (docId) void loadDocDiff(docId, { autoMatchPv: true });
      void loadChangeset();
    },
    [patch, loadDocDiff, loadChangeset],
  );

  const onDocChange = useCallback(
    (value: string) => {
      void loadDocDiff(value, { autoMatchPv: true });
    },
    [loadDocDiff],
  );

  const onDocRevisionChange = useCallback(
    (fromVersionId: string, toVersionId: string) => {
      const docId = stateRef.current.docId;
      if (docId) void loadDocDiff(docId, { fromVersionId, toVersionId });
    },
    [loadDocDiff],
  );

  const onModeChange = useCallback(
    (next: AlignMode) => {
      const cur = stateRef.current;
      // AI 对照运行中禁止切换模式：报告落库键与运行开始时一致，避免脏数据。
      if (cur.alignLoading) return;
      if (cur.mode === next) return;
      alignReqSeqRef.current += 1;
      // 两种对照各自对应一份报告：切换后丢掉旧报告，重拉新模式的已保存结果。
      patch({
        mode: next,
        alignReport: null,
        alignModel: '',
        alignUpdatedAt: '',
        alignLoadedKey: '',
        alignError: '',
      });
      void loadSavedAlign();
    },
    [patch, loadSavedAlign],
  );

  const onOpenReq = useCallback(
    (reqId: string) => {
      const id = String(reqId || '').trim();
      if (!id) return;
      navigateToPlugin(PLUGIN_ID, { reqId: id }).catch((err) => {
        void message.error(errMsg(err));
      });
    },
    [message],
  );

  const onUploadNewVersion = useCallback(() => {
    const docId = stateRef.current.docId;
    if (!docId) return;
    // 上传新修订属于文档管理入口：经 host.navigate 带上文档 id 交给页面壳处理。
    navigateToPlugin(PLUGIN_ID, { documentId: docId }).catch(() => null);
  }, []);

  /* ---------- 派生视图 ---------- */

  const alignKey = getAlignKey(cmp);
  const alignRestored = Boolean(cmp.restoredAlignRuns[alignKey]);
  // 「AI 差异说明」占位键随当前版本对 × 语言派生（服务端按 版本对 × 语言 存文档）。
  const codeDocRunKey = HF.codeDocRunKey(cmp.targetPvId, cmp.basePvId, lang);
  const codeDocHandoffPending = Boolean(cmp.restoredCodeDocRuns[codeDocRunKey]);
  const alignView = cmp.alignReport ? asAlignReport(cmp.alignReport) : null;
  const hasNewReqImpact =
    Boolean(cmp.alignReport) &&
    ('impactedRequirements' in (cmp.alignReport as Record<string, unknown>) ||
      'addedByCode' in (cmp.alignReport as Record<string, unknown>) ||
      'removedByCode' in (cmp.alignReport as Record<string, unknown>));
  const runLabel = cmp.alignReport
    ? cmp.mode === 'full'
      ? copy.cmpRerunFullAlign
      : copy.cmpRerunAlign
    : cmp.mode === 'full'
      ? copy.cmpRunFullAlign
      : copy.cmpRunAlign;
  const hasCodePair = Boolean(cmp.basePvId && cmp.targetPvId && cmp.basePvId !== cmp.targetPvId);
  const hasDocPair = Boolean(cmp.docId && cmp.fromVersionId && cmp.toVersionId && cmp.fromVersionId !== cmp.toVersionId);
  const runAlignDisabled =
    cmp.alignLoading ||
    alignRestored ||
    (cmp.mode === 'full' ? !cmp.targetPvId : !hasCodePair && !hasDocPair);
  const docAiDisabled = Boolean(
    (cmp.docAi && (cmp.docAi.loading || cmp.docAi.handoffPending)) ||
      !cmp.docId ||
      cmp.diffLoading ||
      cmp.versions.length < 2 ||
      cmp.fromVersionId === cmp.toVersionId,
  );
  const refreshCodeDisabled =
    cmp.codeLoading || !cmp.basePvId || !cmp.targetPvId || cmp.basePvId === cmp.targetPvId;
  const fullAlignActive = cmp.mode === 'full' && cmp.subView === 'align';
  const docAiKey = docAiKeyOf(cmp);

  const docOptions = docListRef.current.map((d) => ({ value: d.id, label: d.name }));
  const versionOptions = cmp.versions.map((v) => ({ value: v.id, label: versionLabelOf(v) }));
  const pvOptions = pvs.map((v) => ({ value: v.id, label: v.name || v.id }));

  const subViewOptions = [
    { label: copy.cmpTabDoc, value: 'doc' as SubView },
    { label: copy.cmpTabCode, value: 'code' as SubView },
    { label: copy.cmpTabAlign, value: 'align' as SubView },
  ];
  const scopeOptions = [
    { label: copy.diffChangesOnly, value: 'changes' },
    { label: copy.diffShowAll, value: 'all' },
  ];
  const layoutOptions = [
    { label: copy.diffSplit, value: 'split' as DiffLayout },
    { label: copy.diffUnified, value: 'unified' as DiffLayout },
  ];
  const modeOptions = [
    { label: copy.cmpModeIncremental, value: 'incremental' as AlignMode },
    { label: copy.cmpModeFull, value: 'full' as AlignMode },
  ];

  return (
    <div
      className="cmp-workbench"
      style={{ display: 'flex', flexDirection: 'column', flex: '1 1 auto', minHeight: 0, gap: 10 }}
    >
      {confirmDialog}
      <div className="compare-toolbar">
        <Segmented
          options={subViewOptions}
          value={cmp.subView}
          onChange={(v) => patch({ subView: v as SubView })}
          aria-label={copy.ariaCmpSubView}
        />
        <div className="compare-toolbar-right">
          {cmp.subView === 'doc' ? (
            <>
              {cmp.diff && !cmp.diffLoading && !cmp.diffError ? (
                <div className="diff-stats">
                  <span className="tag tag--success">+{cmp.diff.addedLines}</span>
                  <span className="tag tag--danger">-{cmp.diff.removedLines}</span>
                  <span className={cmp.diff.changeKind === 'new_feature' ? 'tag tag--warning' : 'tag tag--accent'}>
                    {cmp.diff.changeRatio}%
                  </span>
                </div>
              ) : null}
              <Segmented
                options={scopeOptions}
                value={cmp.changesOnly ? 'changes' : 'all'}
                onChange={(v) => patch({ changesOnly: v === 'changes' })}
                aria-label={copy.ariaDiffScope}
              />
              <Segmented
                options={layoutOptions}
                value={cmp.layout}
                onChange={(v) => patch({ layout: v as DiffLayout })}
              />
              <Button icon={<ThunderboltOutlined />} disabled={docAiDisabled} onClick={() => void runDocDiffAi()}>
                {copy.cmpAiDocDiff}
              </Button>
            </>
          ) : null}
          {cmp.subView === 'code' ? (
            <Button
              icon={<ReloadOutlined />}
              disabled={refreshCodeDisabled}
              onClick={() => void loadChangeset({ refresh: true })}
            >
              {copy.cmpRefreshCode}
            </Button>
          ) : null}
          {cmp.subView === 'align' ? (
            <>
              <Segmented
                options={modeOptions}
                value={cmp.mode}
                onChange={(v) => onModeChange(v as AlignMode)}
                aria-label={copy.ariaCmpAlignMode}
              />
              <Button
                type="primary"
                icon={<ThunderboltOutlined />}
                disabled={runAlignDisabled}
                onClick={() => void runAlign()}
              >
                {runLabel}
              </Button>
            </>
          ) : null}
        </div>
      </div>

      <div className="compare-subbar">
        {cmp.subView !== 'code' ? (
          <div className="compare-toolbar-group">
            <div className="field compare-field">
              <label className="field-label compare-field-label" htmlFor="cmp-doc-select">
                {copy.cmpDocLabel}
              </label>
              <Select
                id="cmp-doc-select"
                style={{ minWidth: 160 }}
                value={cmp.docId || undefined}
                placeholder="-"
                options={docOptions}
                disabled={!docOptions.length}
                showSearch
                optionFilterProp="label"
                onChange={(v) => onDocChange(String(v))}
              />
            </div>
            <div className="compare-pair" role="group" aria-label={copy.cmpDocLabel}>
              {!fullAlignActive ? (
                <div className="field compare-field">
                  <label className="field-label" htmlFor="cmp-doc-from">
                    {copy.cmpSourceVersion}
                  </label>
                  <Select
                    id="cmp-doc-from"
                    style={{ minWidth: 120 }}
                    className="mono"
                    value={cmp.fromVersionId || undefined}
                    placeholder="-"
                    options={versionOptions}
                    disabled={versionOptions.length < 2}
                    onChange={(v) => onDocRevisionChange(String(v), stateRef.current.toVersionId)}
                  />
                </div>
              ) : null}
              {!fullAlignActive ? <span className="muted-sm compare-pair-arrow" aria-hidden="true">→</span> : null}
              <div className="field compare-field">
                <label className="field-label" htmlFor="cmp-doc-to">
                  {copy.cmpTargetVersion}
                </label>
                <Select
                  id="cmp-doc-to"
                  style={{ minWidth: 120 }}
                  className="mono"
                  value={cmp.toVersionId || undefined}
                  placeholder="-"
                  options={versionOptions}
                  disabled={fullAlignActive ? !versionOptions.length : versionOptions.length < 2}
                  onChange={(v) => onDocRevisionChange(stateRef.current.fromVersionId, String(v))}
                />
              </div>
            </div>
          </div>
        ) : null}

        {cmp.subView !== 'doc' ? (
          <>
            <span className="sep" aria-hidden="true" style={cmp.subView === 'align' ? undefined : { display: 'none' }} />
            <div className="compare-toolbar-group">
              <span className="compare-field-label">{copy.cmpPvPairLabel}</span>
              <div className="compare-pair" role="group" aria-label={copy.cmpPvPairLabel}>
                {!fullAlignActive ? (
                  <div className="field compare-field">
                    <label className="field-label" htmlFor="cmp-base-pv">
                      {copy.cmpSourceVersion}
                    </label>
                    <Select
                      id="cmp-base-pv"
                      style={{ minWidth: 120 }}
                      value={cmp.basePvId || undefined}
                      placeholder="-"
                      options={pvOptions}
                      disabled={pvOptions.length < 2}
                      onChange={(v) => onBasePvChange(String(v))}
                    />
                  </div>
                ) : null}
                {!fullAlignActive ? <span className="muted-sm compare-pair-arrow" aria-hidden="true">→</span> : null}
                <div className="field compare-field">
                  <label className="field-label" htmlFor="cmp-target-pv">
                    {copy.cmpTargetVersion}
                  </label>
                  <Select
                    id="cmp-target-pv"
                    style={{ minWidth: 120 }}
                    value={cmp.targetPvId || undefined}
                    placeholder="-"
                    options={pvOptions}
                    disabled={fullAlignActive ? false : pvOptions.length < 2}
                    onChange={(v) => onTargetPvChange(String(v))}
                  />
                </div>
              </div>
            </div>
          </>
        ) : null}
      </div>

      {cmp.subView === 'doc' ? (
        <DocDiffPanel
          key={cmp.docId + '|' + cmp.fromVersionId + '|' + cmp.toVersionId}
          copy={copy}
          docId={cmp.docId}
          diff={cmp.diff}
          diffLoading={cmp.diffLoading}
          diffError={cmp.diffError}
          versions={cmp.versions}
          fromVersionId={cmp.fromVersionId}
          toVersionId={cmp.toVersionId}
          layout={cmp.layout}
          changesOnly={cmp.changesOnly}
          onSetLayout={(l) => patch({ layout: l })}
          onSetChangesOnly={(only) => patch({ changesOnly: only })}
          docLocalTab={cmp.docLocalTab}
          onSetDocLocalTab={(tab) => patch({ docLocalTab: tab })}
          docAi={cmp.docAi}
          docAiKey={docAiKey}
          onRunDocAi={() => void runDocDiffAi()}
          onCloseDocAi={() => patch({ docAi: null })}
          onUploadNewVersion={onUploadNewVersion}
        />
      ) : null}

      {cmp.subView === 'code' ? (
        <CodePanel
          copy={copy}
          pvs={pvs}
          basePvId={cmp.basePvId}
          targetPvId={cmp.targetPvId}
          changeset={cmp.changeset}
          codeLoading={cmp.codeLoading}
          codeError={cmp.codeError}
          codeTab={cmp.codeTab}
          onSetCodeTab={(tab) => patch({ codeTab: tab })}
          changeDoc={cmp.changeDoc}
          changeDocHandoffPending={codeDocHandoffPending}
          changeDocError={cmp.changeDocError}
          onGenerateDoc={() => void runCodeDocHandoff()}
          impactState={ciRef.current}
          nowMs={nowMs}
          onToggleImpact={toggleImpact}
          onImpactRun={(key, force) => void runImpact(key, { force })}
          onImpactCopy={(key) => void copyImpact(key)}
          onImpactClose={closeImpact}
        />
      ) : null}

      {cmp.subView === 'align' ? (
        <AlignPanel
          copy={copy}
          report={alignView}
          hasNewReqImpact={hasNewReqImpact}
          model={cmp.alignModel}
          updatedAt={cmp.alignUpdatedAt}
          loading={cmp.alignLoading}
          restored={alignRestored}
          error={cmp.alignError}
          mode={cmp.mode}
          fullBaselineName={cmp.mode === 'full' ? findVersionName(getFullBaselinePvId(cmp.targetPvId)) : ''}
          hasDocDiff={Boolean(cmp.diff)}
          heroOpen={cmp.alignHeroOpen}
          onSetHeroOpen={(open) => patch({ alignHeroOpen: open })}
          runLabel={runLabel}
          onRun={() => void runAlign()}
          onOpenReq={onOpenReq}
          onArchive={archiveRemoved}
        />
      ) : null}
    </div>
  );
}
