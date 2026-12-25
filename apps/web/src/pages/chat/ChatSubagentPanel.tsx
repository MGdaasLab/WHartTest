/**
 * 顶栏子代理状态入口 + 内部对话轨迹抽屉（同时挂载于完整对话页与快捷对话抽屉顶栏）。
 *
 * - 顶栏入口：类似「子代理 1」胶囊按钮，无子代理记录时隐藏不占空间；运行中带动态指示与实时计数；
 * - 点击打开 AppDrawer：左侧列表切换本会话历次子代理运行，右侧实时展示选中子代理的完整内部对话
 *   （委派任务、思考过程、每一步工具调用的入参/出参、Markdown 结论与告警），彻底消除黑盒感。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button, Tag } from 'antd';
import {
  AlertTriangle,
  Bot,
  Brain,
  ChevronDown,
  ChevronUp,
  Clock,
  RefreshCw,
  TerminalSquare,
  Wrench,
} from 'lucide-react';
import { AppDrawer, AppIcon, EmptyData } from '../../components';
import { apiRequest } from '../../lib/api';
import type { Language } from '../../host/ThemeProvider';
import { ChatMarkdown } from './ChatMarkdown';
import { ChatShimmer } from './ChatShimmer';
import './ChatSubagentPanel.css';

export interface SubagentRunSummary {
  id: string;
  role: string;
  access: string;
  status: 'running' | 'done' | 'error' | 'timeout' | 'interrupted' | string;
  task: string;
  toolCallCount: number;
  inputTokens: number;
  outputTokens: number;
  totalTokens: number;
  maxSteps: number;
  startedAt: string;
  finishedAt: string;
  updatedAt: string;
  errorMessage: string;
  latestActivity: string;
}

export interface SubagentTranscriptEvent {
  id: string;
  kind: 'thinking' | 'text' | 'tool' | 'note' | string;
  text?: string;
  level?: 'info' | 'warning' | 'error' | string;
  toolCallId?: string;
  tool?: string;
  arguments?: Record<string, unknown>;
  status?: 'running' | 'done' | 'denied' | 'error' | string;
  output?: string;
  at?: string;
  finishedAt?: string;
}

export interface SubagentRunDetail extends SubagentRunSummary {
  sessionId: string;
  finalOutput: string;
  events: SubagentTranscriptEvent[];
}

interface SubagentListResponse {
  sessionId: string;
  summary: {
    total: number;
    running: number;
    done: number;
    error: number;
  };
  runs: SubagentRunSummary[];
}

interface SubagentDetailResponse {
  sessionId: string;
  run: SubagentRunDetail;
}

const COPY: Record<
  Language,
  {
    triggerLabel: string;
    triggerTitle: (running: number, total: number) => string;
    drawerTitle: string;
    emptyTitle: string;
    emptyDesc: string;
    taskHeading: string;
    transcriptHeading: string;
    thinkingLabel: string;
    toolInputLabel: string;
    toolOutputLabel: string;
    waitingOutput: string;
    noToolOutput: string;
    refresh: string;
    toolsCount: (n: number) => string;
    tokensCount: (n: number) => string;
    statusLabel: Record<string, string>;
    accessLabel: Record<string, string>;
    toolStatusLabel: Record<string, string>;
  }
> = {
  zh: {
    triggerLabel: '子代理',
    triggerTitle: (running, total) =>
      running > 0
        ? `${running} 个子代理运行中（共 ${total} 次）· 点击查看内部对话`
        : `共 ${total} 次子代理执行 · 点击查看内部对话`,
    drawerTitle: '子代理对话轨迹',
    emptyTitle: '暂无子代理记录',
    emptyDesc: '主智能体委派子代理后，可在此实时查看其内部思考、工具调用与回复过程。',
    taskHeading: '委派任务',
    transcriptHeading: '内部执行过程',
    thinkingLabel: '思考过程',
    toolInputLabel: '入参',
    toolOutputLabel: '返回',
    waitingOutput: '子代理正在思考与执行中…',
    noToolOutput: '（无返回文本）',
    refresh: '刷新',
    toolsCount: (n) => `${n} 次工具`,
    tokensCount: (n) => `${n.toLocaleString()} tokens`,
    statusLabel: {
      running: '运行中',
      done: '已完成',
      error: '异常',
      timeout: '已超时',
      interrupted: '已中断',
    },
    accessLabel: {
      readonly: '只读工具',
      standard: '受控自动放行',
      none: '纯推理',
    },
    toolStatusLabel: {
      running: '执行中',
      done: '已完成',
      denied: '已拒绝',
      error: '失败',
    },
  },
  en: {
    triggerLabel: 'Subagents',
    triggerTitle: (running, total) =>
      running > 0
        ? `${running} running (${total} total) · Inspect live transcript`
        : `${total} subagent runs · Inspect transcript`,
    drawerTitle: 'Subagent Transcripts',
    emptyTitle: 'No subagent runs yet',
    emptyDesc: 'When the main agent dispatches a subagent, its live thinking, tool calls, and output appear here.',
    taskHeading: 'Delegated Task',
    transcriptHeading: 'Internal Transcript',
    thinkingLabel: 'Reasoning',
    toolInputLabel: 'Input',
    toolOutputLabel: 'Output',
    waitingOutput: 'Subagent is reasoning and executing…',
    noToolOutput: '(no output)',
    refresh: 'Refresh',
    toolsCount: (n) => `${n} tools`,
    tokensCount: (n) => `${n.toLocaleString()} tokens`,
    statusLabel: {
      running: 'Running',
      done: 'Done',
      error: 'Error',
      timeout: 'Timeout',
      interrupted: 'Interrupted',
    },
    accessLabel: {
      readonly: 'Read-only',
      standard: 'Auto-allow tools',
      none: 'Reasoning only',
    },
    toolStatusLabel: {
      running: 'Running',
      done: 'Done',
      denied: 'Denied',
      error: 'Error',
    },
  },
};

function statusTagColor(status: string): string {
  if (status === 'running') return 'processing';
  if (status === 'done') return 'success';
  if (status === 'timeout' || status === 'interrupted') return 'warning';
  return 'error';
}

function formatDuration(startedAt: string, finishedAt: string, nowMs: number): string {
  const start = Date.parse(startedAt);
  if (!Number.isFinite(start)) return '';
  const end = finishedAt ? Date.parse(finishedAt) : nowMs;
  if (!Number.isFinite(end)) return '';
  const sec = Math.max(0, Math.round((end - start) / 1000));
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  const rem = sec % 60;
  return `${min}m ${rem}s`;
}

function firstNonEmptyLine(text: string): string {
  const line = text.split('\n').find((l) => l.trim().length > 0) ?? '';
  return line.trim();
}

function formatArgsJson(args?: Record<string, unknown>): string {
  if (!args || Object.keys(args).length === 0) return '';
  try {
    return JSON.stringify(args, null, 2);
  } catch {
    return '';
  }
}

function SubagentThinkingBlock({
  event,
  running,
  label,
}: {
  event: SubagentTranscriptEvent;
  running: boolean;
  label: string;
}) {
  const [open, setOpen] = useState(false);
  const text = (event.text ?? '').trim();
  const preview = firstNonEmptyLine(text);
  if (!text) return null;

  return (
    <div className={`chat-subagent-step chat-subagent-thinking${open ? ' is-open' : ''}`}>
      <Button
        type="text"
        size="small"
        className="chat-subagent-step-head"
        onClick={() => setOpen((prev) => !prev)}
      >
        <span className="chat-subagent-step-head-left">
          <AppIcon icon={Brain} size={14} />
          <ChatShimmer active={running} className="chat-subagent-step-title">
            <span className="chat-subagent-step-kind">{label}</span>
            {preview ? (
              <>
                <span className="chat-subagent-step-sep" aria-hidden="true">·</span>
                <span className="chat-subagent-step-preview">{preview}</span>
              </>
            ) : null}
          </ChatShimmer>
        </span>
        <AppIcon icon={open ? ChevronUp : ChevronDown} size={14} />
      </Button>
      {open ? (
        <div className="chat-subagent-thinking-body">
          <ChatMarkdown content={text} />
        </div>
      ) : null}
    </div>
  );
}

function SubagentToolBlock({
  event,
  copy,
}: {
  event: SubagentTranscriptEvent;
  copy: (typeof COPY)['zh'];
}) {
  const isRunning = event.status === 'running';
  const [open, setOpen] = useState(isRunning);
  const argsJson = useMemo(() => formatArgsJson(event.arguments), [event.arguments]);
  const outputText = (event.output ?? '').trim();
  const statusStr = event.status || 'done';
  const statusLabel = copy.toolStatusLabel[statusStr] ?? statusStr;

  return (
    <div
      className={`chat-subagent-step chat-subagent-tool${isRunning ? ' is-running' : ''}${
        statusStr === 'error' || statusStr === 'denied' ? ' is-error' : ''
      }`}
    >
      <Button
        type="text"
        size="small"
        className="chat-subagent-step-head"
        onClick={() => setOpen((prev) => !prev)}
      >
        <span className="chat-subagent-step-head-left">
          <AppIcon icon={Wrench} size={14} />
          <ChatShimmer active={isRunning} className="chat-subagent-step-title">
            <span className="chat-subagent-tool-name">{event.tool || 'tool'}</span>
          </ChatShimmer>
        </span>
        <span className="chat-subagent-step-head-right">
          <Tag color={statusTagColor(statusStr)} className="status">
            {statusLabel}
          </Tag>
          <AppIcon icon={open ? ChevronUp : ChevronDown} size={14} />
        </span>
      </Button>
      {open ? (
        <div className="chat-subagent-tool-body">
          {argsJson ? (
            <div className="chat-subagent-io-block">
              <div className="chat-subagent-io-label">{copy.toolInputLabel}</div>
              <pre className="chat-subagent-io-pre">{argsJson}</pre>
            </div>
          ) : null}
          {!isRunning ? (
            <div className="chat-subagent-io-block">
              <div className="chat-subagent-io-label">{copy.toolOutputLabel}</div>
              <pre className="chat-subagent-io-pre">{outputText || copy.noToolOutput}</pre>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

export function ChatSubagentHeaderControl({
  sessionId,
  sending = false,
  language = 'zh',
}: {
  sessionId?: string | null;
  sending?: boolean;
  language?: Language;
}) {
  const copy = COPY[language] ?? COPY.zh;
  const [runs, setRuns] = useState<SubagentRunSummary[]>([]);
  const [summary, setSummary] = useState({ total: 0, running: 0, done: 0, error: 0 });
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [detail, setDetail] = useState<SubagentRunDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const prevSendingRef = useRef(false);
  const transcriptEndRef = useRef<HTMLDivElement | null>(null);

  const loadList = useCallback(async (sid: string) => {
    try {
      const res = await apiRequest<SubagentListResponse>(
        `/api/v1/chat/sessions/${encodeURIComponent(sid)}/subagents`,
      );
      const nextRuns = Array.isArray(res?.runs) ? res.runs : [];
      setRuns(nextRuns);
      setSummary(
        res?.summary ?? {
          total: nextRuns.length,
          running: nextRuns.filter((r) => r.status === 'running').length,
          done: nextRuns.filter((r) => r.status === 'done').length,
          error: nextRuns.filter((r) => r.status !== 'running' && r.status !== 'done').length,
        },
      );
    } catch {
      // 静默忽略瞬时查询失败，不影响主对话
    }
  }, []);

  const loadDetail = useCallback(async (sid: string, runId: string, silent = false) => {
    if (!silent) setLoadingDetail(true);
    try {
      const res = await apiRequest<SubagentDetailResponse>(
        `/api/v1/chat/sessions/${encodeURIComponent(sid)}/subagents/${encodeURIComponent(runId)}`,
      );
      if (res?.run) {
        setDetail(res.run);
      }
    } catch {
      // 忽略瞬时拉取失败
    } finally {
      if (!silent) setLoadingDetail(false);
    }
  }, []);

  // 会话切换重置并初次拉取
  useEffect(() => {
    const sid = (sessionId ?? '').trim();
    if (!sid) {
      setRuns([]);
      setSummary({ total: 0, running: 0, done: 0, error: 0 });
      setSelectedRunId(null);
      setDetail(null);
      setDrawerOpen(false);
      return;
    }
    setSelectedRunId(null);
    setDetail(null);
    void loadList(sid);
  }, [sessionId, loadList]);

  // 发送中或抽屉打开且有运行中子代理时，每 2 秒轮询列表
  const hasRunning = summary.running > 0;
  useEffect(() => {
    const sid = (sessionId ?? '').trim();
    if (!sid || (!sending && !(drawerOpen && hasRunning))) return;
    const timer = window.setInterval(() => {
      void loadList(sid);
    }, 2000);
    return () => window.clearInterval(timer);
  }, [sessionId, sending, drawerOpen, hasRunning, loadList]);

  // 回合刚结束时立即补刷一次，确保终态落地
  useEffect(() => {
    const wasSending = prevSendingRef.current;
    prevSendingRef.current = sending;
    const sid = (sessionId ?? '').trim();
    if (wasSending && !sending && sid) {
      void loadList(sid);
    }
  }, [sending, sessionId, loadList]);

  // 抽屉打开时自动选中最新运行中的子代理（否则选中最新一条）
  useEffect(() => {
    if (!drawerOpen || runs.length === 0) return;
    if (selectedRunId && runs.some((r) => r.id === selectedRunId)) return;
    const active = runs.find((r) => r.status === 'running') ?? runs[0];
    if (active) setSelectedRunId(active.id);
  }, [drawerOpen, runs, selectedRunId]);

  const selectedSummary = useMemo(
    () => runs.find((r) => r.id === selectedRunId) ?? null,
    [runs, selectedRunId],
  );
  const selectedIsRunning =
    selectedSummary?.status === 'running' || detail?.status === 'running';

  // 抽屉打开且选中某条记录时拉取详情；运行中每 1.2s 刷新内部对话
  useEffect(() => {
    const sid = (sessionId ?? '').trim();
    if (!drawerOpen || !sid || !selectedRunId) return;
    void loadDetail(sid, selectedRunId, false);
    if (!selectedIsRunning && !sending) return;
    const timer = window.setInterval(() => {
      void loadDetail(sid, selectedRunId, true);
    }, 1200);
    return () => window.clearInterval(timer);
  }, [drawerOpen, sessionId, selectedRunId, selectedIsRunning, sending, loadDetail]);

  // 运行中实时跳动耗时
  useEffect(() => {
    if (!drawerOpen || !hasRunning) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [drawerOpen, hasRunning]);

  // 选中的运行中子代理新事件到来时轻量滚动到底
  const eventCount = detail?.events?.length ?? 0;
  useEffect(() => {
    if (!drawerOpen || !selectedIsRunning) return;
    transcriptEndRef.current?.scrollIntoView({ block: 'end', behavior: 'smooth' });
  }, [drawerOpen, selectedIsRunning, eventCount]);

  if (!sessionId || summary.total === 0) return null;

  const badgeCount = summary.running > 0 ? summary.running : summary.total;
  const activeRun = detail && detail.id === selectedRunId ? detail : null;

  return (
    <>
      <Button
        size="small"
        className={`chat-subagent-trigger${summary.running > 0 ? ' is-running' : ''}`}
        title={copy.triggerTitle(summary.running, summary.total)}
        aria-label={copy.triggerTitle(summary.running, summary.total)}
        onClick={() => {
          setDrawerOpen(true);
          if (sessionId) void loadList(sessionId);
        }}
      >
        <AppIcon icon={TerminalSquare} size={14} />
        <ChatShimmer active={summary.running > 0} className="chat-subagent-trigger-label">
          <span>{copy.triggerLabel}</span>
          <span className="chat-subagent-trigger-count">{badgeCount}</span>
        </ChatShimmer>
      </Button>

      <AppDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        size={820}
        title={
          <div className="chat-subagent-drawer-title">
            <AppIcon icon={Bot} size={16} />
            <span>{copy.drawerTitle}</span>
            <Tag color={summary.running > 0 ? 'processing' : 'default'} className="status no-circle">
              {summary.running > 0
                ? `${summary.running} / ${summary.total}`
                : `${summary.total}`}
            </Tag>
          </div>
        }
        extra={
          <Button
            type="text"
            size="small"
            icon={<AppIcon icon={RefreshCw} size={14} />}
            onClick={() => {
              if (!sessionId) return;
              void loadList(sessionId);
              if (selectedRunId) void loadDetail(sessionId, selectedRunId, false);
            }}
          >
            {copy.refresh}
          </Button>
        }
        styles={{ body: { padding: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden' } }}
      >
        {runs.length === 0 ? (
          <div className="chat-subagent-empty">
            <EmptyData description={copy.emptyTitle} />
            <p className="chat-subagent-empty-desc">{copy.emptyDesc}</p>
          </div>
        ) : (
          <div className="chat-subagent-layout">
            <aside className="chat-subagent-list" aria-label={copy.drawerTitle}>
              {runs.map((run) => {
                const isSelected = run.id === selectedRunId;
                const isRunActive = run.status === 'running';
                const dur = formatDuration(run.startedAt, run.finishedAt, nowMs);
                return (
                  <Button
                    key={run.id}
                    type="text"
                    className={`chat-subagent-list-item${isSelected ? ' is-selected' : ''}`}
                    onClick={() => setSelectedRunId(run.id)}
                  >
                    <div className="chat-subagent-list-top">
                      <span className="chat-subagent-list-role" title={run.role}>
                        {run.role}
                      </span>
                      <Tag color={statusTagColor(run.status)} className="status">
                        {copy.statusLabel[run.status] ?? run.status}
                      </Tag>
                    </div>
                    <div className="chat-subagent-list-activity" title={run.latestActivity}>
                      <ChatShimmer active={isRunActive}>{run.latestActivity}</ChatShimmer>
                    </div>
                    <div className="chat-subagent-list-meta">
                      <span>{copy.toolsCount(run.toolCallCount)}</span>
                      {dur ? <span>{dur}</span> : null}
                    </div>
                  </Button>
                );
              })}
            </aside>

            <section className="chat-subagent-detail">
              {!activeRun ? (
                <div className="chat-subagent-empty">
                  <EmptyData description={loadingDetail ? copy.waitingOutput : copy.emptyTitle} />
                </div>
              ) : (
                <>
                  <header className="chat-subagent-detail-head">
                    <div className="chat-subagent-detail-title-row">
                      <strong className="chat-subagent-detail-role">{activeRun.role}</strong>
                      <Tag color={statusTagColor(activeRun.status)} className="status">
                        {copy.statusLabel[activeRun.status] ?? activeRun.status}
                      </Tag>
                      <Tag color="default" className="status no-circle">
                        {copy.accessLabel[activeRun.access] ?? activeRun.access}
                      </Tag>
                    </div>
                    <div className="chat-subagent-detail-metrics">
                      <span className="chat-subagent-metric">
                        <AppIcon icon={Clock} size={14} />
                        {formatDuration(activeRun.startedAt, activeRun.finishedAt, nowMs) || '0s'}
                      </span>
                      <span className="chat-subagent-metric">
                        <AppIcon icon={Wrench} size={14} />
                        {copy.toolsCount(activeRun.toolCallCount)}
                      </span>
                      {activeRun.totalTokens > 0 ? (
                        <span className="chat-subagent-metric">
                          {copy.tokensCount(activeRun.totalTokens)}
                        </span>
                      ) : null}
                    </div>
                  </header>

                  <div className="chat-subagent-transcript">
                    {/* 1. 主代理委派给子代理的任务指令 */}
                    <div className="chat-subagent-user-bubble">
                      <div className="chat-subagent-section-label">{copy.taskHeading}</div>
                      <div className="chat-subagent-task-text">{activeRun.task}</div>
                    </div>

                    {/* 2. 子代理内部执行轨迹（思考 / 工具调用与结果 / 文本输出 / 告警） */}
                    <div className="chat-subagent-assistant-stream">
                      <div className="chat-subagent-section-label">{copy.transcriptHeading}</div>
                      {activeRun.events.length === 0 ? (
                        activeRun.status === 'running' ? (
                          <div className="chat-subagent-waiting">
                            <ChatShimmer active>{copy.waitingOutput}</ChatShimmer>
                          </div>
                        ) : activeRun.finalOutput ? (
                          <div className="chat-subagent-text-block">
                            <ChatMarkdown content={activeRun.finalOutput} />
                          </div>
                        ) : (
                          <div className="chat-subagent-waiting">{copy.noToolOutput}</div>
                        )
                      ) : (
                        activeRun.events.map((ev, idx) => {
                          const isLast = idx === activeRun.events.length - 1;
                          if (ev.kind === 'thinking') {
                            return (
                              <SubagentThinkingBlock
                                key={ev.id || idx}
                                event={ev}
                                running={activeRun.status === 'running' && isLast}
                                label={copy.thinkingLabel}
                              />
                            );
                          }
                          if (ev.kind === 'tool') {
                            return <SubagentToolBlock key={ev.id || idx} event={ev} copy={copy} />;
                          }
                          if (ev.kind === 'note') {
                            return (
                              <div
                                key={ev.id || idx}
                                className={`chat-subagent-note is-${ev.level || 'warning'}`}
                              >
                                <AppIcon icon={AlertTriangle} size={14} />
                                <span>{ev.text}</span>
                              </div>
                            );
                          }
                          if (ev.kind === 'text' && (ev.text ?? '').trim()) {
                            return (
                              <div key={ev.id || idx} className="chat-subagent-text-block">
                                <ChatMarkdown content={ev.text ?? ''} />
                              </div>
                            );
                          }
                          return null;
                        })
                      )}
                      {activeRun.status === 'running' && activeRun.events.length > 0 ? (
                        <div className="chat-subagent-waiting">
                          <ChatShimmer active>{copy.waitingOutput}</ChatShimmer>
                        </div>
                      ) : null}
                      <div ref={transcriptEndRef} />
                    </div>
                  </div>
                </>
              )}
            </section>
          </div>
        )}
      </AppDrawer>
    </>
  );
}
