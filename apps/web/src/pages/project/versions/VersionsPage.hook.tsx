/**
 * 版本详情里的「版本 × 仓库」Webhook 弹窗（docs/PROJECT-CONFIG.md §5「Webhook 同步」）：
 * 开启 / 重新生成 / 关闭这个版本里这个仓库的 Webhook 主动同步。
 *
 * - 未开启：一句说明 + 「开启」；开启后显示通知地址（按当前访问源拼成完整地址）、两种调用方式（GitLab 原生 Webhook 的
 *   Secret token、流水线里的 curl 示例——示例里的令牌用占位符）、「重新生成令牌」与「关闭 Webhook」。
 * - 明文令牌只在「开启 / 重新生成」的那一次响应里出现：只在本趟弹窗里显示，关掉即清、下次打开没有了
 *   （照 ConnectNodeDialog 的「只显示一次」写法）；库里只有它的哈希。
 * - 这一趟的状态（开 / 关、地址、令牌）由弹窗自己持有（HookPanel，规则在零依赖的 VersionsPage.hookRules.ts）：
 *   打开那一刻从锚点里取一份快照，之后只随自己的写操作结果变，不随列表刷新变——别人开 / 关过之后的重拉，
 *   都不能把刚签发的令牌藏掉或把地址换回旧的，用户点「完成」之前令牌一直在。
 *   写成功后经 onChanged 把结果交给调用方落进本地覆盖（重拉在途时再打开同一行也按新状态显示）。
 * - 重新生成会换掉地址与令牌（旧的立即失效）：一点「重新生成」就先把屏上的旧令牌收起——请求途中不给复制一个马上作废的令牌，
 *   失败之后也不再显示一个可能已被换掉的令牌。
 * - 失败留在弹窗内显示原因（configErrorMessage 翻译），并经 onFailed 交给调用方决定要不要立刻重拉列表
 *   （版本已被锁定 / 删除时页面会收起这个弹窗）；复制走 lib/clipboard.ts（回落会挂进最上面的模态层）。
 * - 与详情弹窗平级渲染：套在详情里面会让内层弹窗开在祖先模态里。
 */
import { useEffect, useId, useRef, useState } from 'react';
import { copyText } from '../../../lib/clipboard';
import { AppDialog } from '../../../host/AppDialog';
import { shellCopy } from '../../../host/i18n';
import { useProjectLayer } from '../../../host/projectLayerContext';
import { useTheme } from '../../../host/ThemeProvider';
import { projectConfigApi } from '../shared/api';
import { configErrorMessage } from '../shared/configErrors';
import type { VersionHook } from '../shared/types';
import { versionsCopy } from './VersionsPage.copy';
import {
  hookAddress,
  hookPanelClosed,
  hookPanelEnabled,
  hookPanelFrom,
  hookPanelOn,
  hookPanelRegenerating,
  type HookPanel,
} from './VersionsPage.hookRules';
import { Button } from 'antd';


const COPY_FEEDBACK_MS = 2000;

type CopyTarget = 'address' | 'token';

/** 弹窗这一趟打开的「版本 × 仓库」：调用方在打开那一刻从详情锚点里取的快照，弹窗期间不再随列表更新。 */
export interface VersionHookTarget {
  versionId: string;
  repoId: string;
  repoName: string;
  /** 锚点里的 Webhook 通知地址（站内根相对路径）；没开（或开着却没地址）为 null。 */
  hookUrl: string | null;
}

export interface VersionHookDialogProps {
  /** null = 关闭。 */
  target: VersionHookTarget | null;
  /** 用户关闭（取消 / 完成 / Esc / 遮罩 / 右上角）。 */
  onClose: () => void;
  /** 开启 / 重新生成 / 关闭成功之后：`hook` 是新的 Webhook（关闭为 null），调用方据此落进本地覆盖并重拉列表。 */
  onChanged: (hook: VersionHook | null) => void;
  /** 开启 / 关闭失败：调用方按错误码决定要不要立刻重拉列表（版本已不在进行中时收起弹窗）。 */
  onFailed: (error: unknown) => void;
}

export function VersionHookDialog({ target, onClose, onChanged, onFailed }: VersionHookDialogProps) {
  const { language } = useTheme();
  const { projectId } = useProjectLayer();
  const copy = versionsCopy(language);
  const t = shellCopy(language);
  const h = copy.hook;
  const errorId = useId();
  // 关闭的那一帧 target 已是 null：沿用最后一份，标题不在弹窗消失前闪空。
  const [lastSeen, setLastSeen] = useState(target);
  if (target && target !== lastSeen) setLastSeen(target);
  const shown = target ?? lastSeen;

  /** 本趟弹窗的显示态（地址 / 一次性令牌）；只随本弹窗的开 / 关结果变。 */
  const [panel, setPanel] = useState<HookPanel>(() => hookPanelFrom(target?.hookUrl ?? null));
  const [busy, setBusy] = useState<'enable' | 'disable' | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [copied, setCopied] = useState<{ target: CopyTarget; ok: boolean } | null>(null);
  const copyTimer = useRef<number | null>(null);

  const open = target !== null;
  // target 每换一次（打开 / 关闭）就在渲染时同步重置弹窗自己的状态：新的一趟第一帧就是锚点里的形态，明文令牌不跨趟保留，
  // 上一次的失败提示与复制反馈也不带进新的一趟；关掉即清令牌。
  const [seenTarget, setSeenTarget] = useState(target);
  if (target !== seenTarget) {
    setSeenTarget(target);
    setPanel(hookPanelFrom(target?.hookUrl ?? null));
    setBusy(null);
    setFailure(null);
    setCopied(null);
  }

  useEffect(
    () => () => {
      if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
    },
    [],
  );

  // 提交途中父组件一重渲染就会换掉回调：以 ref 取最新值。
  const onChangedRef = useRef(onChanged);
  onChangedRef.current = onChanged;
  const onFailedRef = useRef(onFailed);
  onFailedRef.current = onFailed;

  const on = hookPanelOn(panel);
  const address = hookAddress(window.location.origin, panel.url);

  const doCopy = async (which: CopyTarget, text: string) => {
    if (!text) return;
    const ok = await copyText(text);
    setCopied({ target: which, ok });
    if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
    copyTimer.current = window.setTimeout(() => setCopied(null), COPY_FEEDBACK_MS);
  };

  // 开启与重新生成是同一个接口（开过则重新生成：地址与令牌都换新、旧的立即失效）。
  const enable = async () => {
    if (busy || !target || !projectId) return;
    setBusy('enable');
    setFailure(null);
    // 先收起旧令牌：重新生成之后它就作废了，请求途中与失败之后都不该再当成有效的显示。
    setPanel((prev) => hookPanelRegenerating(prev));
    try {
      const result = await projectConfigApi.enableVersionHook(projectId, target.versionId, target.repoId);
      setPanel(hookPanelEnabled({ url: result.hook.url, secret: result.secret }));
      onChangedRef.current(result.hook);
    } catch (err) {
      setFailure(configErrorMessage(err, language));
      onFailedRef.current(err);
    } finally {
      setBusy(null);
    }
  };

  const disable = async () => {
    if (busy || !target || !projectId) return;
    setBusy('disable');
    setFailure(null);
    try {
      await projectConfigApi.disableVersionHook(projectId, target.versionId, target.repoId);
      setPanel(hookPanelClosed());
      onChangedRef.current(null);
    } catch (err) {
      setFailure(configErrorMessage(err, language));
      onFailedRef.current(err);
    } finally {
      setBusy(null);
    }
  };

  const labelOf = (which: CopyTarget, idle: string) =>
    copied?.target === which ? (copied.ok ? h.copied : h.copyFailed) : idle;
  const pending = busy !== null;

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={shown ? h.title(shown.repoName) : ''}
      busy={pending}
      className="versions-dialog"
      footer={
        on ? (
          <>
            <Button htmlType="button" className="btn btn-danger" onClick={() => void disable()} disabled={pending} danger>
              {busy === 'disable' ? h.disabling : h.disable}
            </Button>
            <Button htmlType="button" className="btn" onClick={() => void enable()} disabled={pending}>
              {busy === 'enable' ? h.submitting : h.regenerate}
            </Button>
            <Button htmlType="button" className="btn btn-primary" onClick={onClose} disabled={pending} data-autofocus type="primary">
              {h.done}
            </Button>
          </>
        ) : (
          <>
            <Button htmlType="button" className="btn" onClick={onClose} disabled={pending}>
              {t.cancel}
            </Button>
            <Button
              htmlType="button"
              className="btn btn-primary"
              onClick={() => void enable()}
              disabled={pending}
              aria-describedby={failure ? errorId : undefined}
             type="primary">
              {busy === 'enable' ? h.submitting : h.enable}
            </Button>
          </>
        )
      }
    >
      {on ? (
        <>
          <div className="field">
            <span className="field-label">{h.address}</span>
            <div className="versions-hook-value">
              <code className="pc-mono">{address}</code>
              <Button htmlType="button" className="btn btn-sm" onClick={() => void doCopy('address', address)} size="small">
                {labelOf('address', h.copyAddress)}
              </Button>
            </div>
          </div>

          {panel.issued ? (
            <div className="field">
              <span className="field-label">{h.token}</span>
              <div className="versions-hook-value">
                <code className="pc-mono">{panel.issued}</code>
                <Button htmlType="button" className="btn btn-sm" onClick={() => void doCopy('token', panel.issued ?? '')} size="small">
                  {labelOf('token', h.copyToken)}
                </Button>
              </div>
              <span className="field-hint">{h.tokenOnce}</span>
            </div>
          ) : null}

          <div className="field">
            <span className="field-label">{h.usage}</span>
            <ul className="versions-hook-usage">
              <li>{h.gitlab}</li>
              <li>
                {h.pipeline}
                <pre className="versions-hook-cmd">
                  <code>{h.curl(address)}</code>
                </pre>
              </li>
            </ul>
          </div>
          <span className="field-hint">{h.regenerateHint}</span>
        </>
      ) : (
        <p className="dialog-text dialog-text--wrap">{h.off}</p>
      )}
      {failure ? (
        <div className="callout callout--danger pc-dialog-alert" id={errorId} role="alert">
          <span>{failure}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
