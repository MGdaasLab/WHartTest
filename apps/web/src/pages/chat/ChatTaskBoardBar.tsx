/**
 * 会话级任务看板条（挂载于主对话与快捷对话抽屉输入框正上方）。
 * 读取 GET /api/v1/chat/sessions/{sessionId}/tasks；发送中每 2.5s 轻量轮询、结束立即刷新。
 * 无任务时返回 null，完全不占空间。
 */
import { useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Circle,
  ListTodo,
  Loader2,
} from 'lucide-react';
import { apiRequest } from '../../lib/api';
import type { Language } from '../../host/ThemeProvider';
import { sortTasksByStage } from './ChatTaskBoardBar.sort';
import './ChatTaskBoardBar.css';

export interface ChatSessionTaskItem {
  id: string;
  subject: string;
  description?: string;
  state: 'pending' | 'in_progress' | 'completed';
  metadata?: Record<string, unknown>;
}

interface ChatSessionTasksSummary {
  total: number;
  pending: number;
  inProgress: number;
  completed: number;
  blocked: number;
  actionableCount: number;
}

interface ChatSessionTasksResponse {
  sessionId: string;
  tasks: ChatSessionTaskItem[];
  summary: ChatSessionTasksSummary;
}

const COPY: Record<
  Language,
  {
    title: string;
    expand: string;
    collapse: string;
    inProgress: (n: number) => string;
    blocked: (n: number) => string;
    done: string;
  }
> = {
  zh: {
    title: '任务看板',
    expand: '展开任务列表',
    collapse: '收起任务列表',
    inProgress: (n) => `${n} 进行中`,
    blocked: (n) => `${n} 阻塞`,
    done: '全部结清',
  },
  en: {
    title: 'Tasks',
    expand: 'Expand tasks',
    collapse: 'Collapse tasks',
    inProgress: (n) => `${n} active`,
    blocked: (n) => `${n} blocked`,
    done: 'All done',
  },
};

function isBlockedTask(task: ChatSessionTaskItem): boolean {
  if (task.state === 'completed') return false;
  const meta = task.metadata;
  return Boolean(meta && (meta.blocked || meta.skipped));
}

function getBlockedReason(task: ChatSessionTaskItem): string {
  const reason = task.metadata?.reason;
  return typeof reason === 'string' ? reason.trim() : '';
}

export function ChatTaskBoardBar({
  sessionId,
  sending = false,
  language = 'zh',
  variant = 'chat',
}: {
  sessionId?: string | null;
  sending?: boolean;
  language?: Language;
  variant?: 'chat' | 'quickchat';
}) {
  const [tasks, setTasks] = useState<ChatSessionTaskItem[]>([]);
  const [summary, setSummary] = useState<ChatSessionTasksSummary | null>(null);
  const [expanded, setExpanded] = useState(false);
  const prevSendingRef = useRef(false);
  const copy = COPY[language] ?? COPY.zh;

  useEffect(() => {
    const sid = (sessionId ?? '').trim();
    if (!sid) {
      setTasks([]);
      setSummary(null);
      return;
    }

    let cancelled = false;
    const load = async () => {
      try {
        const res = await apiRequest<ChatSessionTasksResponse>(
          `/api/v1/chat/sessions/${encodeURIComponent(sid)}/tasks`,
        );
        if (cancelled) return;
        setTasks(Array.isArray(res?.tasks) ? res.tasks : []);
        setSummary(res?.summary ?? null);
      } catch {
        // 静默忽略瞬时查询失败，不影响主对话输入
      }
    };

    void load();
    if (!sending) return () => { cancelled = true; };

    const timer = window.setInterval(() => {
      void load();
    }, 2500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [sessionId, sending]);

  useEffect(() => {
    const wasSending = prevSendingRef.current;
    prevSendingRef.current = sending;
    const sid = (sessionId ?? '').trim();
    if (wasSending && !sending && sid) {
      void apiRequest<ChatSessionTasksResponse>(
        `/api/v1/chat/sessions/${encodeURIComponent(sid)}/tasks`,
      )
        .then((res) => {
          setTasks(Array.isArray(res?.tasks) ? res.tasks : []);
          setSummary(res?.summary ?? null);
        })
        .catch(() => {});
    }
  }, [sending, sessionId]);

  if (!sessionId || tasks.length === 0) return null;

  const total = summary?.total ?? tasks.length;
  const completed = summary?.completed ?? tasks.filter((t) => t.state === 'completed').length;
  const blocked = summary?.blocked ?? tasks.filter((t) => isBlockedTask(t)).length;
  const inProgress =
    summary?.inProgress ??
    tasks.filter((t) => t.state === 'in_progress' && !isBlockedTask(t)).length;
  const settled = completed + blocked;
  const percent = total > 0 ? Math.min(100, Math.round((settled / total) * 100)) : 0;

  return (
    <div
      className={`chat-task-board chat-task-board--${variant}`}
      data-testid="chat-task-board"
    >
      <button
        type="button"
        className="chat-task-board-head"
        aria-expanded={expanded}
        aria-label={expanded ? copy.collapse : copy.expand}
        onClick={() => setExpanded((prev) => !prev)}
      >
        <span className="chat-task-board-title">
          <ListTodo size={13} aria-hidden="true" />
          <span>{copy.title}</span>
          <span className="chat-task-board-count">
            {completed}/{total}
          </span>
          {inProgress > 0 ? (
            <span className="chat-task-board-meta chat-task-board-meta--active">
              {copy.inProgress(inProgress)}
            </span>
          ) : null}
          {blocked > 0 ? (
            <span className="chat-task-board-meta chat-task-board-meta--blocked">
              {copy.blocked(blocked)}
            </span>
          ) : null}
          {inProgress === 0 && blocked === 0 && completed === total ? (
            <span className="chat-task-board-meta chat-task-board-meta--done">
              {copy.done}
            </span>
          ) : null}
        </span>
        <span className="chat-task-board-right">
          <span className="chat-task-board-progress" aria-hidden="true">
            <span
              className="chat-task-board-progress-fill"
              style={{ width: `${percent}%` }}
            />
          </span>
          {expanded ? (
            <ChevronDown size={14} aria-hidden="true" />
          ) : (
            <ChevronUp size={14} aria-hidden="true" />
          )}
        </span>
      </button>
      {expanded ? (
        <ul className="chat-task-board-list">
          {sortTasksByStage(tasks).map((task) => {
            const taskBlocked = isBlockedTask(task);
            const reason = taskBlocked ? getBlockedReason(task) : '';
            const statusClass =
              task.state === 'completed'
                ? 'is-completed'
                : taskBlocked
                  ? 'is-blocked'
                  : task.state === 'in_progress'
                    ? 'is-active'
                    : 'is-pending';
            return (
              <li key={task.id} className={`chat-task-board-item ${statusClass}`}>
                <span className="chat-task-board-icon" aria-hidden="true">
                  {task.state === 'completed' ? (
                    <CheckCircle2 size={13} />
                  ) : taskBlocked ? (
                    <AlertTriangle size={13} />
                  ) : task.state === 'in_progress' ? (
                    <Loader2 size={13} className="chat-task-board-spin" />
                  ) : (
                    <Circle size={13} />
                  )}
                </span>
                <span className="chat-task-board-subject">{task.subject}</span>
                {reason ? (
                  <span className="chat-task-board-reason" title={reason}>
                    {reason}
                  </span>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : null}
    </div>
  );
}
