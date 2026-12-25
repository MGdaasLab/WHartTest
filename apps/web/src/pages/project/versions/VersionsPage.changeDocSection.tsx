/**
 * 对比详情下方的「差异说明」（AI 差异说明设计细则 §1）：按这一对的提交标题与文件路径生成的 Markdown——
 * 功能点变动与影响的功能模块范围。数据是 `GET …/versions/{目标}/changeset/doc?base={起始}&lang=`（只要 project.view）；
 * 「生成 / 重新生成 / 重试」是同一路径的 POST，一次请求等到结果，首次可能要 30–90 秒。
 * 该不该出、处于哪个状态、按钮落在哪的纯函数在同名的 VersionsPage.changeDoc.ts。
 *
 * - 由 CompareDetails 在这一对取到了变更时才挂载（changeDocApplicable）；第一层重取时它随之卸载、取到后重新取状态。
 * - 挂载方按「版本对 + 范围」给 key，这里再按界面语言给 key：换了一对版本、范围或语言都整块重挂，zh / en 各存一份。
 *   实例里再有一张票（ticket）：每次发请求换一张，只认最新一张的回包，卸载时作废——生成中关掉弹窗或换了一对版本，
 *   旧请求的结果落不到别处（服务端照常生成并保存，下一次打开直接看到）。
 * - 生成中不动手里的文档：已有的照常显示、可以继续看与复制，按钮变加载态、不可重复点；没有文档时只有按钮与范围说明。
 * - 接口成功却没带回可渲染的文档（契约外）按生成失败处理，手里原有的文档不动。
 * - 复制的反馈不在这里：CompareDialog 把 useCopyNotice 的 copyText 交下来，提示显示在弹窗页脚（弹窗内可见，WHTEST-570）。
 */
import { useEffect, useId, useRef, useState } from 'react';
import { useTheme } from '../../../host/ThemeProvider';
import { ChatMarkdown } from '../../chat/ChatMarkdown';
import { formatOperationTs } from '../../security/OperationLogs.api';
import { projectConfigApi } from '../shared/api';
import { configErrorMessage } from '../shared/configErrors';
import {
  changeDocButton,
  changeDocMeta,
  changeDocRegenerate,
  changeDocView,
  normalizeChangeDoc,
  type ChangeDocAction,
  type ChangeDocFetch,
} from './VersionsPage.changeDoc';
import { versionsCopy } from './VersionsPage.copy';
import { CopyButton } from './VersionsPage.parts';
import { Button, Tag } from 'antd';


export interface ChangeDocSectionProps {
  projectId: string;
  /** 起始版本。 */
  baseId: string;
  /** 目标版本。 */
  targetId: string;
  /** 把差异说明写进剪贴板；成功 / 失败的提示显示在对比弹窗的页脚。 */
  copyText: (text: string) => void;
}

export function ChangeDocSection({ projectId, baseId, targetId, copyText }: ChangeDocSectionProps) {
  const { language, dateFormat } = useTheme();
  const copy = versionsCopy(language);
  const t = copy.changeDoc;
  const titleId = useId();
  const [state, setState] = useState<ChangeDocFetch>({ kind: 'loading' });
  /** 0 = 首次取状态（不带任何条件）；之后每次「重试」+1。 */
  const [attempt, setAttempt] = useState(0);
  /** 请求的票：每次发请求换一张，只认最新一张的回包；卸载时作废。 */
  const ticket = useRef(0);

  useEffect(() => {
    const current = ++ticket.current;
    projectConfigApi
      .versionChangeDoc(projectId, targetId, baseId, language)
      .then((raw) => {
        if (current === ticket.current) {
          setState({ kind: 'loaded', data: normalizeChangeDoc(raw), busy: false, failure: null });
        }
      })
      .catch((error: unknown) => {
        if (current === ticket.current) setState({ kind: 'failed', error });
      });
    return () => {
      ticket.current += 1;
    };
  }, [projectId, targetId, baseId, language, attempt]);

  const reload = () => {
    setState({ kind: 'loading' });
    setAttempt((value) => value + 1);
  };

  /** 生成差异说明（没有文档）/ 重新生成（已有）/ 重试（上一次失败）是同一个请求，差别只在要不要强制重跑。 */
  const generate = () => {
    if (state.kind !== 'loaded' || state.busy) return;
    const held = state;
    const current = ++ticket.current;
    setState({ ...held, busy: true, failure: null });
    projectConfigApi
      .generateVersionChangeDoc(projectId, targetId, {
        base: baseId,
        lang: language,
        regenerate: changeDocRegenerate(held.data),
      })
      .then((raw) => {
        if (current !== ticket.current) return;
        const data = normalizeChangeDoc(raw);
        setState({
          kind: 'loaded',
          data: data.doc ? data : held.data,
          busy: false,
          failure: data.doc ? null : { error: null },
        });
      })
      .catch((error: unknown) => {
        if (current !== ticket.current) return;
        setState({ kind: 'loaded', data: held.data, busy: false, failure: { error } });
      });
  };

  const view = changeDocView(state);
  // 服务端说这一对没有可描述的变更 / 变更没取到：不出这一块（钩子都已调完，可以早返回）。
  if (view.kind === 'hidden') return null;

  const button = changeDocButton(view);
  const busy = view.kind === 'loading' || view.kind === 'loadFailed' ? false : view.busy;
  const doc = view.kind === 'doc' ? view.doc : null;
  const failure = view.kind === 'loading' || view.kind === 'loadFailed' ? null : view.failure;
  const stale = view.kind === 'doc' && view.stale;
  const meta = doc ? changeDocMeta(doc, t, (iso) => formatOperationTs(iso, dateFormat)) : '';
  const actionButton = (action: ChangeDocAction) => (
    <Button htmlType="button" className="btn btn-sm" disabled={busy} aria-busy={busy ? 'true' : undefined} onClick={generate} size="small">
      {busy ? t.generating : action === 'retry' ? copy.retry : t[action]}
    </Button>
  );

  return (
    <section className="versions-section versions-doc-root" aria-labelledby={titleId}>
      <div className="versions-doc-head">
        <h3 id={titleId} className="versions-section-title">
          {t.title}
        </h3>
        {doc ? <Tag color="default" className="tag">{t.aiTag}</Tag> : null}
        {doc ? (
          <div className="versions-doc-actions">
            <CopyButton label={t.copy} onCopy={() => copyText(doc.content)} />
            {button?.at === 'header' ? actionButton(button.action) : null}
          </div>
        ) : null}
      </div>

      {/* 生成失败 / 文档过期：一条提示，那颗「生成」按钮就在提示里（没有失败也没有过期时它在标题行或正文开头）。 */}
      {failure ? (
        <div className="callout callout--danger pc-dialog-alert versions-callout" role="alert">
          <div className="versions-callout-text">
            <span>{t.generateFailed}</span>
            {failure.error !== null ? <div>{configErrorMessage(failure.error, language)}</div> : null}
          </div>
          {button?.at === 'hint' ? actionButton(button.action) : null}
        </div>
      ) : stale ? (
        <div className="callout callout--warning pc-dialog-alert versions-callout" role="status">
          <div className="versions-callout-text">
            <span>{t.stale}</span>
          </div>
          {button?.at === 'hint' ? actionButton(button.action) : null}
        </div>
      ) : null}

      {view.kind === 'loading' ? (
        <div className="versions-doc-start">
          <span className="versions-muted">{t.loading}</span>
        </div>
      ) : view.kind === 'loadFailed' ? (
        <div className="callout callout--danger pc-dialog-alert versions-callout" role="alert">
          <div className="versions-callout-text">
            <span>{t.loadFailed}</span>
            <div>{configErrorMessage(view.error, language)}</div>
          </div>
          <Button htmlType="button" className="btn btn-sm" onClick={reload} size="small">
            {copy.retry}
          </Button>
        </div>
      ) : view.kind === 'none' ? (
        <div className="versions-doc-start">
          {button?.at === 'body' ? actionButton(button.action) : null}
          <span className="versions-muted">{t.scope}</span>
        </div>
      ) : (
        <div className="versions-doc-body">
          <ChatMarkdown content={view.doc.content} />
        </div>
      )}
      {/* 常驻的 live region（内容变化时读屏器才播报，临时插入的区域不一定播）：生成中与生成完成（元信息出现）都从这里播。
          任何状态下都挂着，空的时候不占位。 */}
      <div role="status">
        {busy ? <span className="versions-sr">{t.generating}</span> : null}
        {meta ? <div className="versions-doc-meta">{meta}</div> : null}
      </div>
    </section>
  );
}
