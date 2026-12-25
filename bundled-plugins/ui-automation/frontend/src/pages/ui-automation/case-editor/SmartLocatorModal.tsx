import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Input } from 'antd';
import { Sparkles } from 'lucide-react';
import { errorMessage, openChatSession } from '../../../api';
import { AppDialog, AppIcon } from '../../../components';
import type { Copy } from '../../../i18n';
import type { Language, Locator } from '../../../types';
import { buildPrompt, sanitizeValue } from '../cases/aiHandoff';
import { LOCATOR_SUGGEST_PAGE_RUN_KIND, buildHandoff, isHandoffBusy, locatorSuggestRunKey, pollHandoffResult } from '../chatHandoff';

interface LocatorRecommendation {
  primary?: Locator;
  reason?: string;
}

interface SmartLocatorModalProps {
  open: boolean;
  /** 打开时意图输入的初值（该步骤的名称）。 */
  stepName: string;
  onClose: () => void;
  /** 填回步骤：回填策略 / 值（旧 apply 口径）。 */
  onApply: (locator: Locator) => void;
  copy: Copy;
  lang: Language;
}

/**
 * AI 推荐定位器弹窗（t-1209 转交对话执行）：意图 → 统一转交（占位 + openChat 自动发送）
 * → 对话里的 wharttest__ui_locator_suggest 生成并回填占位 → 轮询取回推荐展示。
 * 采纳 / 否决逻辑不变：推荐写回弹窗推荐态，用户点「应用」才落步骤。
 */
export function SmartLocatorModal({ open, stepName, onClose, onApply, copy, lang }: SmartLocatorModalProps) {
  const [intent, setIntent] = useState('');
  const [dom, setDom] = useState('');
  const [rec, setRec] = useState<LocatorRecommendation | null>(null);
  const [running, setRunning] = useState(false);
  const [handoffId, setHandoffId] = useState('');
  const [error, setError] = useState('');
  // 弹窗可能在校轮在途时被关闭：cancelled 回调读最新 open，关闭即收敛（不写任何状态）。
  const openRef = useRef(open);
  useEffect(() => {
    openRef.current = open;
  }, [open]);

  // 每次打开都是新一轮：意图带步骤名称初值，上一轮结果 / 错误清空。
  useEffect(() => {
    if (open) {
      setIntent(stepName || '');
      setDom('');
      setRec(null);
      setRunning(false);
      setHandoffId('');
      setError('');
    }
  }, [open, stepName]);

  const openSession = async (id: string) => {
    try {
      await openChatSession(id);
    } catch (err) {
      setError(errorMessage(err, lang));
    }
  };

  const run = async () => {
    const wanted = intent.trim();
    if (!wanted || running) return;
    setRunning(true);
    setHandoffId('');
    setError('');
    try {
      const runKey = locatorSuggestRunKey(wanted, dom);
      // 数据段：工具入参收进围栏（DOM 快照本体随占位 progress 携带，不进指令正文）。
      const pairs: Array<[string, string]> = [
        ['tool', 'wharttest__ui_locator_suggest'],
        ['intent', sanitizeValue(wanted, 400)],
        ['runKey', runKey],
        ['language', lang],
      ];
      if (dom.trim()) pairs.push(['domSnapshot', '已随转交占位携带']);
      const prompt = buildPrompt('ui_locator_suggest', pairs, [], copy.aiLocatorHandoffPrompt);
      const handed = await buildHandoff({
        kind: LOCATOR_SUGGEST_PAGE_RUN_KIND,
        runKey,
        prompt,
        title: copy.aiLocatorTitle,
        tools: ['wharttest__ui_locator_suggest'],
        progress: { intent: sanitizeValue(wanted, 2000), domSnapshot: dom.slice(0, 20000) },
      });
      setHandoffId(handed.handoffId || '');
      const outcome = await pollHandoffResult({
        kind: LOCATOR_SUGGEST_PAGE_RUN_KIND,
        runKey,
        cancelled: () => !openRef.current,
        pick: (progress) => {
          const result = progress.result;
          if (!result || typeof result !== 'object') return null;
          const primary = (result as { primary?: unknown }).primary;
          if (!primary || typeof primary !== 'object') return null;
          const locator = primary as Locator;
          if (!locator.strategy || !locator.value) return null;
          const reason = (result as { reason?: unknown }).reason;
          return { primary: locator, reason: typeof reason === 'string' ? reason : undefined };
        },
      });
      if (!openRef.current) return;
      if (outcome.state === 'done') {
        setRec(outcome.result);
      } else if (outcome.state === 'error') {
        setError(outcome.message || copy.aiLocatorHandoffFailed);
      } else if (outcome.state === 'gone') {
        setError(copy.aiLocatorHandoffGone);
      } else if (outcome.state === 'timeout') {
        setError(copy.aiLocatorHandoffTimeout);
      }
    } catch (err) {
      setError(isHandoffBusy(err) ? copy.aiLocatorHandoffBusy : errorMessage(err, lang));
    } finally {
      if (openRef.current) setRunning(false);
    }
  };

  const primary = rec?.primary;
  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={copy.aiLocatorTitle}
      size="md"
      footer={(
        <>
          <Button onClick={onClose}>{copy.close}</Button>
          <Button type="primary" loading={running} onClick={() => void run()} data-testid="ai-loc-run">
            <AppIcon icon={Sparkles} size={14} />
            <span>{copy.aiLocatorRun}</span>
          </Button>
        </>
      )}
    >
      <div className="ua-ced-field" style={{ marginBottom: 12 }}>
        <label className="ua-ced-label" htmlFor="ua-ai-loc-intent">{copy.aiLocatorIntent}</label>
        <Input
          id="ua-ai-loc-intent"
          value={intent}
          data-testid="ai-loc-intent"
          onChange={(event) => setIntent(event.target.value)}
        />
      </div>
      <div className="ua-ced-field" style={{ marginBottom: 12 }}>
        <label className="ua-ced-label" htmlFor="ua-ai-loc-dom">{copy.aiLocatorDom}</label>
        <Input.TextArea
          id="ua-ai-loc-dom"
          rows={6}
          className="ua-ced-mono"
          value={dom}
          data-testid="ai-loc-dom"
          onChange={(event) => setDom(event.target.value)}
        />
      </div>
      <div data-testid="ai-loc-out">
        {running ? (
          <>
            <Alert type="info" showIcon title={handoffId ? copy.aiLocatorHandedOff : copy.loading} />
            {handoffId ? (
              <div style={{ marginTop: 8 }}>
                <Button data-testid="ai-loc-open-session" onClick={() => void openSession(handoffId)}>
                  {copy.chatHandoffOpenSession}
                </Button>
              </div>
            ) : null}
          </>
        ) : null}
        {!running && error ? <Alert type="error" showIcon title={error} /> : null}
        {!running && !error && primary ? (
          <div data-testid="ai-loc-rec">
            <div>
              <strong>{primary.strategy}</strong>
              {': '}
              <code className="ua-ced-mono">{primary.value}</code>
            </div>
            {rec?.reason ? <div className="ua-ced-hint">{rec.reason}</div> : null}
            <Button
              type="primary"
              data-testid="ai-loc-apply"
              onClick={() => {
                onApply(primary);
                onClose();
              }}
            >
              {copy.aiLocatorApply}
            </Button>
          </div>
        ) : null}
      </div>
    </AppDialog>
  );
}
