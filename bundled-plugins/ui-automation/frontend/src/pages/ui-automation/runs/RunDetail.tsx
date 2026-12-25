import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { CSSProperties, KeyboardEvent as ReactKeyboardEvent, ReactNode } from 'react';
import { Alert, App as AntdApp, Button, Image, Input, Tag } from 'antd';
import type { InputRef } from 'antd';
import { Camera, ChevronDown, ChevronRight, Copy, Download, Eye, Sparkles, Square } from 'lucide-react';
import {
  artifactDataUrl,
  downloadFile,
  errorMessage,
  errCode,
  openChatSession,
  projectRead,
  utf8ToBase64,
  write,
} from '../../../api';
import type { RunDetailProps } from '../../../app/contracts';
import { useUiApp } from '../../../app/context';
import { AppDrawer, AppIcon } from '../../../components';
import { useHost } from '../../../hooks/useHost';
import type { Copy as CopyDict } from '../../../i18n';
import { createGate } from '../cases/aiHandoff';
import { startCaseRepair } from './repairHandoff';
import type { Run, RunCaseResult, RunStep } from '../../../types';
import { formatDurationSec, num, statusTagClassName, statusTagColor } from '../../../utils';
import { WuInlineShot } from './detail/InlineShot';
import { isRunActive, sameRunPayload, shotStepIndex } from './detail/runDetailShared';
import { buildTraceReplayUrl, copyReplayText, fetchTraceContentBase64, platformOrigin } from './detail/trace';
import { parseWhartUiTaskLog } from './detail/whartUiTaskLog';
import { composeRunReport } from './detail/reportExport';
import { base64ToUtf8, reportShotDeps } from './detail/reportExportDom';
import './detail/runDetail.css';
import { runDetailSliceCopy } from './i18nDetail';
import type { RunDetailSliceCopy } from './i18nDetail';

/** 执行状态标签：antd Tag + 全局状态类，语义色由工具函数统一映射。 */
function StatusTag({ status, label }: { status: string; label: string }) {
  return <Tag color={statusTagColor(status)} className={statusTagClassName(status)}>{label}</Tag>;
}

/* ---------- 截图整组预览（antd Image.PreviewGroup）：左右箭头 + ←/→ 键盘 + 「3 / 7」位置 ---------- */

// artifactId → data URL 模块级缓存：详情 1s 轮询整块重渲染、预览翻页要整组 URL，命中零请求。
const shotPreviewCache = new Map<string, string>();

async function loadShotUrl(artifactId: string): Promise<string> {
  const cached = shotPreviewCache.get(artifactId);
  if (cached) return cached;
  const url = await artifactDataUrl(artifactId);
  if (shotPreviewCache.size > 30) shotPreviewCache.clear();
  shotPreviewCache.set(artifactId, url);
  return url;
}

/**
 * 步骤行的可读描述。按 action 合成「点击「目标」/输入「值」到「目标」」等 zh/en 描述：
 * - 用户命名的步骤仍然优先（既有口径 label = name || target）；
 * - 目标取 target 或 usedLocator 摘要；值是后端脱敏后的存量字段（maskDisplayValue /
 *   sweep_secrets 既有口径），前端原样展示、不再二次处理；
 * - 旧 whart-ui steps CLI 回传的步骤没有 action/name/target（只有 goto/wait/断言带
 *   message），有 message 的行 label 留空（正文行自带描述不重复），全空时回落「步骤 N」，
 *   步骤行不再只剩状态与耗时（用户反馈的空白行）。
 */
function stepDescLabel(st: RunStep, slice: RunDetailSliceCopy): string {
  const name = String(st.name || '').trim();
  if (name) return name;
  const target = String(st.target || '').trim() || String(st.usedLocator?.value || '').trim();
  const value = String(st.value || '').trim();
  switch (String(st.action || '').trim()) {
    case 'click': return slice.stepDescClick(target);
    case 'dblclick': return slice.stepDescDblclick(target);
    case 'fill': return slice.stepDescFill(value, target);
    case 'type': return slice.stepDescType(value, target);
    case 'clear': return slice.stepDescClear(target);
    case 'press': return slice.stepDescPress(value);
    case 'select': return slice.stepDescSelect(value, target);
    case 'check': return slice.stepDescCheck(target);
    case 'uncheck': return slice.stepDescUncheck(target);
    case 'hover': return slice.stepDescHover(target);
    case 'scroll': return slice.stepDescScroll();
    default:
      if (target) return target;
      return String(st.message || '').trim() ? '' : slice.stepDescUnlabelled(st.no);
  }
}

/**
 * 截图图注（WHTEST-2238）：对得回步骤的截图写「步骤 N · 步骤描述」，读者不用再按文件名
 * （whart-ui-01-step-01.jpg）猜是哪一步；对不回步骤的（whart-ui 任务级行、旧记录）沿用存储的
 * 展示名。与 HTML 报告的图注同一口径（worker script_export._shot_caption）。
 */
function shotCaption(shotId: string, steps: RunStep[], storedName: string, slice: RunDetailSliceCopy): string {
  const owner = steps[shotStepIndex(shotId, steps)];
  if (!owner) return storedName;
  const desc = stepDescLabel(owner, slice);
  return slice.stepShotCaption(owner.no, desc && desc !== slice.stepDescUnlabelled(owner.no) ? desc : '');
}

interface ExportResult {
  filename?: string;
  mimeType?: string;
  contentBase64?: string;
}

interface RunsGetResponse {
  item?: Run | null;
}

interface TraceReplayState {
  artifactId: string;
  loading: boolean;
  url: string;
  copied: boolean;
}

/** whart-ui 任务日志分区渲染（Playwright 分支不受影响）：命令 mono 单行、结论 pill 行、
 * 步骤列表（pre-wrap 保留缩进）、最终页面 URL / 模型侧耗时合并 meta 行、目标与输出 pre-wrap 多行。 */
function WhartUiTaskLogView({ result, copy }: { result: RunCaseResult; copy: CopyDict }) {
  const raw = typeof result.message === 'string' ? result.message : '';
  const parsed = useMemo(() => parseWhartUiTaskLog(raw), [raw]);
  if (parsed.fallback) {
    // 切不出段落时整块回退渲染原始 message（旧记录 / 异常格式零回归）。
    return (
      <div className="ua-run-step">
        <div className="ua-rd-fallback">{raw || '—'}</div>
      </div>
    );
  }
  const passed = parsed.verdict.includes('执行成功');
  return (
    <div>
      {parsed.command ? (
        <div className="ua-wu-log-sec">
          <div className="ua-wu-log-sec-title">{copy.sectionCommand}</div>
          <div className="ua-wu-log-pre ua-rd-mono">{parsed.command}</div>
        </div>
      ) : null}
      {parsed.verdict ? (
        <div className="ua-wu-log-sec">
          <div className="ua-run-step-line">
            <Tag
              color={passed ? 'success' : 'error'}
              className={passed ? 'status status--success' : 'status status--danger'}
            >
              {passed ? copy.stepStatuses.passed : copy.stepStatuses.failed}
            </Tag>
            <span className="ua-rd-muted">{parsed.verdict}</span>
          </div>
        </div>
      ) : null}
      {parsed.stepsBlock ? (
        <div className="ua-wu-log-sec">
          <div className="ua-wu-log-sec-title">{copy.sectionSteps(String(parsed.stepsCount))}</div>
          <div className="ua-wu-log-pre">{parsed.stepsBlock}</div>
        </div>
      ) : null}
      {parsed.finalUrl || parsed.elapsedMs || parsed.notes.length ? (
        <div className="ua-wu-log-sec">
          <div className="ua-wu-log-sec-title">{copy.sectionMeta}</div>
          <div className="ua-run-meta">
            {parsed.finalUrl ? <span>{copy.sectionFinalUrl}：<b className="ua-rd-mono">{parsed.finalUrl}</b></span> : null}
            {parsed.elapsedMs ? <span>{copy.sectionElapsed}：<b>{parsed.elapsedMs}</b></span> : null}
            {parsed.notes.map((note, i) => <span className="ua-rd-muted" key={i}>{note}</span>)}
          </div>
        </div>
      ) : null}
      {parsed.goal ? (
        <div className="ua-wu-log-sec">
          <div className="ua-wu-log-sec-title">{copy.sectionGoal}</div>
          <div className="ua-wu-log-pre">{parsed.goal}</div>
        </div>
      ) : null}
      <div className="ua-wu-log-sec">
        <div className="ua-wu-log-sec-title">{copy.sectionOutput}</div>
        {/* 输出为空显示「无输出」沿用既有口径。 */}
        <div className="ua-wu-log-pre">{parsed.output || copy.logNoOutput}</div>
      </div>
    </div>
  );
}

/**
 * 执行详情（抽屉）。行为事实源是旧 ui/runs.js 298-974 行的执行详情全部行为：
 * - projectRead("runs/get") 取详情；活动 run 1s 轮询、终态停轮询、卸载清理；
 * - Playwright 引擎分支渲染步骤行（状态 / 动作描述 / 耗时 / 截图），失败步骤可看截图与 AI 诊断；
 *   两个引擎分支都在用例正文之后内嵌铺分步截图（whart-ui 为 t-970 原有形态，Playwright 为
 *   同形态补齐——存量执行的 screenshotIds 本就带分步截图），点击进入同用例的整组预览
 *   （antd Image.PreviewGroup：左右箭头 + ←/→ 键盘 + countRender 位置指示）；
 * - whart-ui 引擎分支按固定前缀切分任务日志分区渲染，缺段只渲染存在的块、异常格式整块回退；
 *   内嵌截图逐张 artifacts/get（缓存防轮询重复拉取、单图失败占位）；
 * - trace 在线回放（地址逐层编码 + 复制）与分块下载（512KB 分片、20MiB 上限）；
 * - AI 修复并重试（t-1208 转交对话执行）：构建修复提示词（含失败上下文要点）→ 服务端原子
 *   占位（repair_job）→ openChat 自动发送 → handoffId 回写占位；诊断、修复与重跑由对话里的
 *   平台工具 wharttest__ui_case_repair 完成，进度与结果全程在对话流可见，不再弹转交模态框，
 *   只出轻量 toast（成功提示附「打开会话」，t-1219）；
 * - 导出 HTML 报告；取消活动 run；关闭走唯一出口 onClose（壳负责还原主页面并刷新列表）；
 * - 多用例执行逐用例收起（默认只留标题行，点头行展开看步骤与截图，状态逐块独立）；
 *   单用例执行保持全展开（头行不带折叠交互）。
 */
export function RunDetail({ runId, onClose }: RunDetailProps) {
  const app = useUiApp();
  const host = useHost();
  const copy = host.t;
  const slice = runDetailSliceCopy(host.lang);
  const { message } = AntdApp.useApp();

  const [run, setRun] = useState<Run | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<unknown>(null);
  const runRef = useRef<Run | null>(null);
  // 最近一次真正进入 state 的载荷（WHTEST-2152 防闪：同载荷轮询秒不再整块重渲）。
  const appliedRunRef = useRef<Run | null>(null);
  const loadSeq = useRef(0);
  const [replay, setReplay] = useState<TraceReplayState | null>(null);

  /* ---------- 多用例块的收起 / 展开：默认逐块收起、状态独立；单用例执行保持全展开 ---------- */
  const [expandedCases, setExpandedCases] = useState<ReadonlySet<string>>(new Set());
  const toggleCaseExpanded = useCallback((caseKey: string) => {
    setExpandedCases((prev) => {
      const next = new Set(prev);
      if (next.has(caseKey)) next.delete(caseKey);
      else next.add(caseKey);
      return next;
    });
  }, []);

  /* ---------- 截图整组预览：artifactId → data URL 预取 + 打开位置（用例内成组翻页） ---------- */
  const [shotUrls, setShotUrls] = useState<Record<string, string>>({});
  const [shotPreview, setShotPreview] = useState<{ caseKey: string; index: number } | null>(null);

  // 用例结果行的 screenshotIds（旧数据只有单张 screenshotId 时回落），与渲染处同一口径。
  const caseShotIds = useCallback(
    (c: RunCaseResult): string[] =>
      Array.isArray(c.screenshotIds) && c.screenshotIds.length
        ? c.screenshotIds
        : (c.screenshotId ? [c.screenshotId] : []),
    [],
  );

  // 详情加载后预取整组截图 URL：预览翻页/按钮直达都要即点即开（缓存命中零请求）。
  const shotIdsKey = useMemo(
    () => (run?.results || []).flatMap((c) => caseShotIds(c)).join(','),
    [run, caseShotIds],
  );
  useEffect(() => {
    if (!shotIdsKey) return undefined;
    let alive = true;
    const ids = shotIdsKey.split(',').filter(Boolean);
    void (async () => {
      await Promise.all(
        ids.map(async (id) => {
          if (shotPreviewCache.has(id)) return;
          try {
            await loadShotUrl(id);
          } catch {
            // 单图失败只让本图预览占位（空 src），不拖垮其它图；内嵌位照旧展示错误占位。
          }
        }),
      );
      if (!alive) return;
      const next: Record<string, string> = {};
      for (const id of ids) next[id] = shotPreviewCache.get(id) || '';
      setShotUrls(next);
    })();
    return () => { alive = false; };
  }, [shotIdsKey]);

  // 打开某用例的整组预览第 index 张；打开前确保整组 URL 就绪（即点即开不闪空图）。
  const openShotPreview = useCallback(async (caseKey: string, shotIds: string[], index: number) => {
    await Promise.all(
      shotIds.map(async (id) => {
        if (shotPreviewCache.has(id)) return;
        try {
          await loadShotUrl(id);
        } catch {
          // 同上：单图失败占位，不阻塞打开。
        }
      }),
    );
    const ready: Record<string, string> = {};
    for (const id of shotIds) ready[id] = shotPreviewCache.get(id) || '';
    setShotUrls((prev) => ({ ...prev, ...ready }));
    setShotPreview({ caseKey, index: Math.max(0, Math.min(index, shotIds.length - 1)) });
  }, []);

  // 行内入口（按钮/内嵌图）按 artifactId 换算组内位置；不在整组里的步骤私有截图回落宿主灯箱。
  const openCaseShotArtifact = useCallback(
    (caseKey: string, shotIds: string[], artifactId: string) => {
      const index = shotIds.indexOf(artifactId);
      if (index >= 0) void openShotPreview(caseKey, shotIds, index);
      else app.showShot(artifactId);
    },
    [app, openShotPreview],
  );

  const refreshDetail = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      const res = await projectRead<RunsGetResponse>('runs/get', { runId });
      if (seq !== loadSeq.current) return;
      const item = res?.item || null;
      runRef.current = item;
      // 轮询防闪（WHTEST-2152）：执行中的静止秒 runs/get 返回同载荷时跳过 setState，
      // 不让整块详情逐秒全量重渲；任一字段变化立即照常更新。
      if (sameRunPayload(appliedRunRef.current, item)) return;
      appliedRunRef.current = item;
      setRun(item);
      setLoaded(true);
      setLoadError(null);
    } catch (err) {
      if (seq !== loadSeq.current) return;
      setLoadError(err);
      setLoaded(true);
    }
  }, [runId]);

  // 打开 / 切换 run：重置回放态（旧 openDetail 口径），重新拉详情。
  useEffect(() => {
    runRef.current = null;
    appliedRunRef.current = null;
    setRun(null);
    setLoaded(false);
    setLoadError(null);
    setReplay(null);
    // 展开 / 收起状态跟着 run 走：切换后多用例一律回到默认收起。
    setExpandedCases(new Set());
    void refreshDetail();
  }, [refreshDetail]);

  const active = !!run && isRunActive(run.status);
  // 活动 run 1s 轮询；落终态 / 加载失败即停；卸载随 effect 清理（旧 detailPoll 语义）。
  useEffect(() => {
    if (!active || loadError) return undefined;
    const timer = window.setInterval(() => void refreshDetail(), 1000);
    return () => window.clearInterval(timer);
  }, [active, loadError, refreshDetail]);

  /* ---------- 取消活动 run（删除归列表切片，详情内不重复实现） ---------- */
  const [cancelling, setCancelling] = useState(false);
  const onCancelRun = useCallback(async () => {
    const current = runRef.current;
    if (!current) return;
    setCancelling(true);
    try {
      await write('runs/cancel', { runId: current.id });
      await refreshDetail();
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    } finally {
      setCancelling(false);
    }
  }, [host.lang, message, refreshDetail]);

  /* ---------- 导出 HTML 报告 ---------- */
  const [exporting, setExporting] = useState(false);
  const onExport = useCallback(async () => {
    const current = runRef.current;
    if (!current) return;
    setExporting(true);
    try {
      const res = await write<ExportResult>('exports/run', {
        runId: current.id,
        projectName: host.projectName || host.projectId,
        versionName: host.versionName || '',
      });
      // 骨架里的截图是 whart-shot: 占位符：逐张取回后嵌原图或缩略图（预算与选档见
      // reportExport.ts），再经宿主落盘——每一步的截图都进报告。
      const { html } = await composeRunReport(
        base64ToUtf8(String(res?.contentBase64 || '')),
        reportShotDeps(slice.reportShotUnavailable),
      );
      await downloadFile(
        String(res?.filename || ''),
        String(res?.mimeType || 'text/html'),
        utf8ToBase64(html),
      );
      message.success(copy.exportDone);
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    } finally {
      setExporting(false);
    }
  }, [copy, host.lang, host.projectId, host.projectName, host.versionName, message, slice.reportShotUnavailable]);

  /* ---------- Trace 下载（分块） ---------- */
  const [traceBusyId, setTraceBusyId] = useState('');
  const onDownloadTrace = useCallback(async (artifactId: string) => {
    setTraceBusyId(artifactId);
    try {
      const res = await fetchTraceContentBase64(artifactId);
      await downloadFile(res.filename, res.mimeType, res.contentBase64);
      message.success(copy.exportDone);
    } catch (err) {
      if (errCode(err) === 'trace_too_large') message.error(copy.runTraceTooLarge);
      else message.error(errorMessage(err, host.lang));
    } finally {
      setTraceBusyId('');
    }
  }, [copy, host.lang, message]);

  /* ---------- Trace 在线回放（免下载）：复制回放地址到新标签页打开 ---------- */
  const replayInputRef = useRef<InputRef | null>(null);
  const onOpenReplay = useCallback(async (artifactId: string) => {
    setReplay({ artifactId, loading: true, url: '', copied: false });
    try {
      const prep = await projectRead<{ viewerBase?: string; traceUrl?: string }>('trace/viewer-prepare', { artifactId });
      const origin = platformOrigin();
      setReplay({
        artifactId,
        loading: false,
        url: buildTraceReplayUrl(origin, String(prep?.viewerBase || ''), String(prep?.traceUrl || '')),
        copied: false,
      });
    } catch (err) {
      setReplay(null);
      message.error(errorMessage(err, host.lang));
    }
  }, [host.lang, message]);

  const onCopyReplay = useCallback(async () => {
    const url = replay?.url;
    if (!url) return;
    const ok = await copyReplayText(url);
    if (ok) {
      setReplay((prev) => (prev && prev.url === url ? { ...prev, copied: true } : prev));
      return;
    }
    // navigator.clipboard 与 execCommand 都失败：聚焦并全选输入框，用户仍可 Ctrl+C 手动复制。
    replayInputRef.current?.focus();
    replayInputRef.current?.select();
  }, [replay]);

  /* ---------- AI 修复并重试（转交对话执行，t-1208；t-1219 弹窗改轻量 toast） ---------- */
  // 防重入闸门：双击 / 连点只转交一次（与「AI 生成用例」弹窗同款）。
  const repairGateRef = useRef<ReturnType<typeof createGate> | null>(null);
  if (repairGateRef.current === null) repairGateRef.current = createGate();

  const onOpenSession = useCallback(
    (handoffId: string) => {
      openChatSession(handoffId).catch((err: unknown) => {
        message.error(errorMessage(err, host.lang));
      });
    },
    [host.lang, message],
  );

  const startDiagnose = useCallback(async (caseId: string, stepNo: number) => {
    const gate = repairGateRef.current;
    if (!gate || !gate.enter()) return;
    // 快照点击那一刻的失败执行（运行编号 / 失败步骤要点）：转交提示词只引用失败上下文要点，
    // 真正的上下文聚合、模型分析与修复落库都由对话工具 wharttest__ui_case_repair 完成；
    // 提示词组装、转交链路与 toast 收尾收口在 repairHandoff（t-1378 提取，执行记录列表行入口共用）。
    try {
      await startCaseRepair({
        runId,
        run: runRef.current,
        caseId,
        stepNo,
        message,
        lang: host.lang,
        copy,
        onOpenSession,
      });
    } finally {
      gate.release();
    }
  }, [copy, host.lang, message, onOpenSession, runId]);

  const titleText = run ? `${copy.runDetailTitle} · ${run.code} ${run.name}` : copy.runDetailTitle;
  const isWhartUi = run?.engine === 'whart-ui';

  let body: ReactNode;
  if (!loaded) {
    body = <div className="ua-view-state" role="status">{copy.loading}</div>;
  } else if (!run) {
    // 加载失败：给出可重试的错误态（旧版静默停轮询；重构版补可读出口）。
    body = (
      <div className="ua-view-state">
        <Alert
          type="error"
          showIcon
          title={slice.detailLoadFailed}
          description={loadError ? errorMessage(loadError, host.lang) : undefined}
          action={<Button onClick={() => void refreshDetail()}>{copy.retry}</Button>}
        />
      </div>
    );
  } else {
    // 多用例执行逐块收起；单用例（含 0 用例的取消执行）维持原有全展开形态。
    const results = run.results || [];
    const multiCase = results.length > 1;
    // 截图条统一等分口径（t-1393）：多用例时所有用例的截图条都按「全组最大条数」等分，
    // 少图条左对齐、右侧留白，不再各自等分参差不齐；单用例取本条条数，等分占满整行。
    // 数值经行内 --shot-count 交给 runDetail.css 的 flex-basis calc 消费。
    const maxShotCount = Math.max(1, ...results.map((c) => caseShotIds(c).length));
    const rate = run.passRate === null || run.passRate === undefined ? '—' : `${run.passRate}%`;
    body = (
      <div className="ua-rd-inner">
        <div className="ua-rd-kpis">
          <div className="ua-rd-kpi">
            <span className="ua-rd-kpi-value"><StatusTag status={String(run.status)} label={copy.runStatuses[run.status] || String(run.status)} /></span>
            <span className="ua-rd-kpi-label">{copy.colStatus}</span>
          </div>
          <div className="ua-rd-kpi">
            <span className="ua-rd-kpi-value">{num(run.passed)} / {num(run.total)}</span>
            <span className="ua-rd-kpi-label">{copy.colTotal}</span>
          </div>
          <div className="ua-rd-kpi">
            <span className="ua-rd-kpi-value">{rate}</span>
            <span className="ua-rd-kpi-label">{copy.colPassRate}</span>
          </div>
          <div className="ua-rd-kpi">
            <span className="ua-rd-kpi-value">{formatDurationSec(run.durationMs)} {copy.durationUnitSec}</span>
            <span className="ua-rd-kpi-label">{copy.colDuration}</span>
          </div>
        </div>
        <div className="ua-run-meta">
          <span>{copy.runNodeLabel}：<b>{run.nodeName || '—'}</b></span>
          <span>{copy.runEnvLabel}：<b>{run.environmentName || '—'}</b></span>
          <span>{copy.runEngineLabel}：<b>{isWhartUi ? copy.engineWhartUi : copy.enginePlaywright}</b></span>
          <span>{copy.runBrowserLabel}：<b>Chromium · {run.headless ? copy.runHeadlessShort : copy.runHeadedShort}</b></span>
        </div>
        {run.errorMessage ? <Alert type="error" showIcon title={run.errorMessage} /> : null}
        {results.map((c) => {
          const traceId = c.traceArtifactId || '';
          const caseFailed = c.status === 'failed' || c.status === 'error';
          const shotIds = caseShotIds(c);
          const caseKey = c.caseId || c.code;
          const shotNames = Array.isArray(c.screenshotNames) ? c.screenshotNames : [];
          const steps = Array.isArray(c.steps) ? c.steps : [];
          // 截图图注：对得回步骤的写步骤名，其余沿用存储的展示名；收起条与展开态用同一份。
          const shotCaptions = shotIds.map((id, i) => shotCaption(id, steps, String(shotNames[i] || ''), slice));
          // 多用例时该块默认收起（点用例头展开）；单用例恒展开、头行不带折叠交互。
          const caseExpanded = !multiCase || expandedCases.has(caseKey);
          return (
            <div className="ua-rd-case" key={c.caseId || c.code}>
              {/* 多用例：整条头行是展开 / 收起开关（role=button + aria-expanded，Enter / 空格同效）；
                  头行右侧动作按钮区 stopPropagation 保持原行为，不触发折叠。 */}
              <div
                className={multiCase ? 'ua-rd-case-head ua-rd-case-head--toggle' : 'ua-rd-case-head'}
                {...(multiCase ? {
                  role: 'button',
                  tabIndex: 0,
                  'aria-expanded': caseExpanded,
                  onClick: () => toggleCaseExpanded(caseKey),
                  onKeyDown: (event: ReactKeyboardEvent<HTMLDivElement>) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault();
                      toggleCaseExpanded(caseKey);
                    }
                  },
                } : {})}
              >
                {multiCase ? (
                  <span className="ua-rd-case-chevron" aria-hidden="true">
                    <AppIcon icon={caseExpanded ? ChevronDown : ChevronRight} size={14} />
                  </span>
                ) : null}
                <span className="ua-rd-mono">{c.code}</span>
                <strong>{c.name}</strong>
                <StatusTag status={String(c.status)} label={copy.stepStatuses[c.status] || String(c.status)} />
                {c.goalBackfilled ? <Tag color="purple" className="status no-circle status--purple">{copy.runGoalBackfilledBadge}</Tag> : null}
                <span className="ua-rd-duration">{formatDurationSec(c.durationMs)} {copy.durationUnitSec}</span>
                <div className="ua-rd-case-acts" onClick={(event) => event.stopPropagation()}>
                  {traceId ? (
                    <Button onClick={() => void onOpenReplay(traceId)}>
                      <AppIcon icon={Eye} size={12} />
                      <span>{copy.runReplayTrace}</span>
                    </Button>
                  ) : null}
                  {traceId ? (
                    <Button loading={traceBusyId === traceId} onClick={() => void onDownloadTrace(traceId)}>
                      <AppIcon icon={Download} size={12} />
                      <span>{copy.runDownloadTrace}</span>
                    </Button>
                  ) : null}
                  {/* whart-ui 无步骤表格、AI 诊断入口隐藏；Playwright 失败用例行展示 AI 修复并重试。
                      （收起态的截图入口已从头行「查看截图 1..N」文字按钮改为头行下方缩略图条，t-1392。） */}
                  {!isWhartUi && caseFailed ? (
                    <Button onClick={() => void startDiagnose(c.caseId, 0)}>
                      <AppIcon icon={Sparkles} size={12} />
                      <span>{copy.runDiagnose}</span>
                    </Button>
                  ) : null}
                </div>
              </div>
              {/* 任务级截图缩略图条：仅多用例收起态渲染（t-1392）——收起时正文截图网格不可见，
                  这排缩略图是唯一截图入口；与展开态 .ua-wu-shots-row 同款单排 flex nowrap 等分
                  布局（无论多少张都在同一排，图多等分压缩变小），点击缩略图直达同一整组预览
                  第 i 张（复用 openShotPreview + PreviewGroup），未就绪沿用
                  同尺寸占位块；缩略图下方的图注（步骤名，见 shotCaption）单行省略、悬停 title 看全文。 */}
              {!caseExpanded && shotIds.length ? (
                <div className="ua-rd-case-strip">
                  {/* --shot-count 统一全组最大条数（t-1393）：条宽不随本条张数变化。 */}
                  <div className="ua-wu-shots-row" style={{ '--shot-count': maxShotCount } as CSSProperties}>
                    {shotIds.map((id, i) => (
                      <WuInlineShot
                        key={id}
                        artifactId={id}
                        alt={shotCaptions[i] || copy.runViewShot}
                        caption={shotCaptions[i]}
                        onOpen={(artifactId) => openCaseShotArtifact(caseKey, shotIds, artifactId)}
                      />
                    ))}
                  </div>
                </div>
              ) : null}
              {/* 失败 / 取消用例的 trace 回放提示（引擎侧 traceArtifactId 非空才渲染）；
                  多用例收起时连同正文一起不渲染，用例块只剩标题行。 */}
              {traceId && caseExpanded ? <div className="ua-rd-hint">{copy.runTraceHint}</div> : null}
              {caseExpanded ? (
              <div className="ua-rd-case-body">
                {isWhartUi ? (
                  <WhartUiTaskLogView result={c} copy={copy} />
                ) : steps.length ? (
                  steps.map((st) => {
                    const stepFailed = st.status === 'failed' || st.status === 'error';
                    return (
                      <div className="ua-run-step" key={st.stepId || st.no}>
                        <div className="ua-run-step-main">
                          <div className="ua-run-step-line">
                            <span className="ua-step-no">{st.no}</span>
                            <span className="ua-rd-mono">{st.action}</span>
                            <span>{stepDescLabel(st, slice)}</span>
                            <StatusTag status={String(st.status)} label={copy.stepStatuses[st.status] || String(st.status)} />
                            {st.locatorHealed ? <Tag color="warning" className="status no-circle status--warning">{copy.runHealedBadge}</Tag> : null}
                            <span className="ua-rd-duration">{formatDurationSec(st.durationMs)} {copy.durationUnitSec}</span>
                          </div>
                          {st.message ? <div className="ua-run-step-msg">{st.message}</div> : null}
                        </div>
                        <div className="ua-rd-case-acts">
                          {st.screenshotId ? (
                            <Button onClick={() => openCaseShotArtifact(caseKey, shotIds, st.screenshotId)}>
                              <AppIcon icon={Camera} size={12} />
                              <span>{copy.runViewShot}</span>
                            </Button>
                          ) : null}
                          {stepFailed ? (
                            <Button
                              aria-label={copy.runDiagnose}
                              title={copy.runDiagnose}
                              onClick={() => void startDiagnose(c.caseId, st.no)}
                            >
                              <AppIcon icon={Sparkles} size={12} />
                            </Button>
                          ) : null}
                        </div>
                      </div>
                    );
                  })
                ) : (
                  <div className="ua-rd-muted">{c.message || '—'}</div>
                )}
                {/* 内嵌截图：whart-ui 任务日志（输出）之后的原有形态（t-970）；Playwright 分支
                    在步骤列表之后同位置铺分步截图（存量执行本就带分步 screenshotIds，用户反馈
                    「截图不在下面显示」的直接恢复点）。screenshotIds 非空才渲染。 */}
                {shotIds.length ? (
                  <div className="ua-wu-shots">
                    <div className="ua-wu-log-sec-title">{copy.runViewShot}</div>
                    {/* --shot-count 同收起态缩略图条：展开 / 收起两个形态尺寸一致（t-1393）。 */}
                    <div className="ua-wu-shots-row" style={{ '--shot-count': maxShotCount } as CSSProperties}>
                      {shotIds.map((id, i) => (
                        <WuInlineShot
                          key={id}
                          artifactId={id}
                          alt={shotCaptions[i] || copy.runViewShot}
                          caption={shotCaptions[i]}
                          onOpen={(artifactId) => openCaseShotArtifact(caseKey, shotIds, artifactId)}
                        />
                      ))}
                    </div>
                  </div>
                ) : null}
              </div>
              ) : null}
              {/* 同一用例的截图成组预览：antd 内置左右箭头与 ←/→ 键盘切换，countRender 显示
                  「3 / 7」位置；点击任意内嵌图（展开态网格 / 收起态缩略图条）直达对应张，
                  不用关掉再点下一张。预览组挂在用例块上、不随用例收起卸载——多用例收起时
                  头行下方缩略图条仍直达大图。 */}
              {shotIds.length ? (
                <Image.PreviewGroup
                  items={shotIds.map((id) => shotUrls[id] || '')}
                  preview={{
                    open: shotPreview?.caseKey === caseKey,
                    current: shotPreview?.caseKey === caseKey ? shotPreview.index : 0,
                    onOpenChange: (open, info) => {
                      if (!open) setShotPreview(null);
                      else setShotPreview({ caseKey, index: info.current });
                    },
                    onChange: (current) =>
                      setShotPreview((prev) => (prev && prev.caseKey === caseKey ? { ...prev, index: current } : prev)),
                    countRender: (current, total) => `${current} / ${total}`,
                  }}
                />
              ) : null}
            </div>
          );
        })}
        {replay ? (
          <div className="ua-rd-replay">
            <div className="ua-rd-replay-head">
              <strong>{copy.runReplayTitle}</strong>
              <div className="ua-rd-case-acts">
                {replay.loading ? null : (
                  <Button onClick={() => void onCopyReplay()}>
                    <AppIcon icon={Copy} size={12} />
                    <span>{copy.runReplayCopy}</span>
                  </Button>
                )}
                <Button onClick={() => setReplay(null)}>{copy.runCloseReplay}</Button>
              </div>
            </div>
            {replay.loading ? (
              <div className="ua-view-state" role="status">{copy.loading}</div>
            ) : (
              <>
                <Input
                  ref={replayInputRef}
                  className="ua-rd-replay-url ua-rd-mono"
                  readOnly
                  value={replay.url}
                  aria-label={copy.runReplayUrlLabel}
                  title={copy.runReplayUrlLabel}
                  onFocus={(e) => e.target.select()}
                />
                {replay.copied ? <Alert type="info" showIcon title={copy.runReplayCopied} /> : null}
                <div className="ua-rd-muted">{copy.runReplayHint}</div>
              </>
            )}
          </div>
        ) : null}
      </div>
    );
  }

  return (
    <AppDrawer
      open
      onClose={onClose}
      title={<span data-testid="run-detail-title">{titleText}</span>}
      size={900}
      className="ua-rd-drawer"
    >
      <div className="ua-view" aria-label={copy.runDetailTitle}>
        <div className="ua-view-body" data-testid="run-detail-body">{body}</div>
        <footer className="ua-view-foot">
          {active ? (
            <Button danger loading={cancelling} onClick={() => void onCancelRun()}>
              <AppIcon icon={Square} size={14} />
              <span>{copy.runCancel}</span>
            </Button>
          ) : null}
          <div className="ua-spacer" />
          <Button loading={exporting} onClick={() => void onExport()}>
            <AppIcon icon={Download} size={14} />
            <span>{copy.downloadHtml}</span>
          </Button>
          </footer>
      </div>
    </AppDrawer>
  );
}
