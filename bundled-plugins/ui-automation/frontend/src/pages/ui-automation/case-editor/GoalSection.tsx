import { Alert, App as AntdApp, Button, Input } from 'antd';
import { Sparkles } from 'lucide-react';
import { AppIcon } from '../../../components';
import type { Copy } from '../../../i18n';
import { MAX_GOAL_CHARS } from './shared';

/** 目标区状态条（aria-live）：生成中 / 完成 / 失败共用一个通知位。 */
export interface GoalStatus {
  kind: 'running' | 'done' | 'error';
  text: string;
  /** 转交会话的 handoffId（t-1209：running 态给「打开会话」入口，聚焦承接的会话）。 */
  handoffId?: string;
}

interface GoalSectionProps {
  goal: string;
  onGoalChange: (next: string) => void;
  /** 正文变化 / 已存过期标记 → 黄条提示目标可能过期（WHTEST-1536）。 */
  staleVisible: boolean;
  staleText: string;
  busy: boolean;
  status: GoalStatus | null;
  onGenerate: () => void;
  /** 打开转交会话（host.openChatSession 按 handoffId 聚焦；缺省不渲染入口）。 */
  onOpenSession?: (handoffId: string) => void;
  copy: Copy;
}

/** whart-ui 执行目标（t-970）：目标文本区 +「AI 生成目标」+ 过期黄条 + 生成状态条。 */
export function GoalSection({
  goal,
  onGoalChange,
  staleVisible,
  staleText,
  busy,
  status,
  onGenerate,
  onOpenSession,
  copy,
}: GoalSectionProps) {
  const handoffId = status?.handoffId || '';
  return (
    <section className="ua-ced-section" data-testid="goal-section">
      <div className="ua-ced-section-head">
        <strong className="ua-ced-section-title">{copy.goalHeading}</strong>
        <Button loading={busy} onClick={onGenerate} title={copy.goalAiBtn} data-testid="goal-ai-btn">
          <AppIcon icon={Sparkles} size={14} />
          <span>{copy.goalAiBtn}</span>
        </Button>
      </div>
      {staleVisible ? (
        <Alert type="warning" showIcon title={staleText} data-testid="goal-stale" />
      ) : null}
      <Input.TextArea
        rows={6}
        maxLength={MAX_GOAL_CHARS}
        value={goal}
        placeholder={copy.goalPh}
        aria-label={copy.goalHeading}
        data-testid="goal-input"
        onChange={(event) => onGoalChange(event.target.value)}
      />
      <p className="ua-ced-hint">{copy.goalHint}</p>
      <div className="ua-ced-goal-status" aria-live="polite" data-testid="goal-status">
        {status ? (
          <>
            <Alert
              type={status.kind === 'error' ? 'error' : 'info'}
              showIcon
              title={status.text}
              data-testid={status.kind === 'error' ? 'goal-status-error' : 'goal-status-info'}
            />
            {handoffId && onOpenSession ? (
              <Button onClick={() => onOpenSession(handoffId)} data-testid="goal-open-session">
                {copy.chatHandoffOpenSession}
              </Button>
            ) : null}
          </>
        ) : null}
      </div>
    </section>
  );
}
