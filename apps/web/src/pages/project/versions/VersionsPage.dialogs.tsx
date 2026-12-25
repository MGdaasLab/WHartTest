/**
 * 版本控制页的四个弹窗（设计稿 §8.5）：新建 / 编辑（锚点表：引用 + 「锚点」下拉）、锁定前的锚点核对（当前锚点 / 远端现状）、
 * 详情（时间线 + 远端现状 + 页脚「复制全部」）、锚点级对比。
 * 详情不放立即生效的写操作：归档 / 删除在列表行内（VersionsPage.actions.ts），经页面挂载的确认框（VersionsPage.states.tsx）；
 * 进行中版本的锚点行尾有「Webhook」文字按钮，打开与详情平级的 Webhook 弹窗（VersionsPage.hook.tsx，开关的写操作都在那个弹窗里）。
 * 对比弹窗只放下拉与对齐出来的行，取数、合计与展开区在 VersionsPage.compareDetails.tsx 的 CompareDetails，
 * 表下面的差异说明（VersionsPage.changeDocSection.tsx）也由它挂载。
 *
 * - 弹窗组件常驻挂载、以 open 开合：AppDialog 关闭时由 Ant Design Modal 归还焦点，再卸载内容。
 * - 打开弹窗时的出网请求先渲染行、结果到货再填；每次「打开」只发一次（Vite 开发态 StrictMode 会把 effect 调两次）。
 * - 写失败的处置由 planSaveFailure 分类（VersionsPage.saveFailure.ts，新建 / 编辑、锁定核对与确认框承接的行内动作同一个函数）。
 *   新建 / 编辑（保存）：409 / 404 repo_not_found / 其它失败留在弹窗内显示原因；404 version_not_found（版本已删）关闭弹窗。
 *   repo_not_found（锚点里的仓库已解除关联）的原因落在锚点字段下并点名仓库，
 *   重取仓库列表与引用解析后，已不在列表里的锚点仓库不再保留在表里（VersionsPage.formRows.ts）——不改再存就成功，提交的锚点不含它们；
 *   连撞几次都一样：撞过一次之后版本打开那一刻的锚点快照一并按重取的列表核对，前一次移出的行不会在下一次复活。
 *   编辑保存带修订号（formRows.saveRev，保存那一刻现算、不落成 state）：基线是打开那一刻的 rev；列表重拉到货的最新版本恰好等于
 *   「打开那一刻的快照去掉已解除关联的锚点」时（formRows.baselineIntact：名称 / 备注 / 状态相同，锚点只少了 404 之后移出的那些——
 *   解除关联、同步前移都会让 rev 过期，但内容没被别人改过）才是它的，用户点保存就直接成功。其余差异撞 409 version_stale：
 *   原因说明「已被别人修改」，给「载入最新内容」（用最新版本重建表单）与「保留我的修改」（以最新修订号为基线、表单原样保留，
 *   再点保存就是用自己这份覆盖）——覆盖只能是这个显式动作。绝不自动写入：任何一次 PUT 都只由用户点「保存」触发；
 *   提示正显示时列表到货的最新版本恰好是上述那一种（如同步前移），提示收起、换上它的修订号，仍不发请求。重拉失败给「重试」；
 *   版本已不在列表里（被删除）由页面关闭弹窗并提示。
 *   状态提示由最新版本的状态驱动：当前版本已不在进行中（被锁定 / 发布 / 归档，lockedOut）就按状态已变的说法提示、只给「查看详情」——关掉编辑弹窗、
 *   打开它的只读详情，不装回可编辑的表单（WHTEST-567）；不管提示是撞哪种 409 来的，还是列表在弹窗开着期间刷新才知道的（没有 failure 也出提示），
 *   保存一律禁用。保存撞 409 version_state_conflict（列表没刷新过时编辑一个已被别人锁定的版本）之后、随后那次列表重拉到货之前保存先禁用
 *   （服务端已明确说状态变了）：到货前提示是服务端那句话、重拉失败给「重试」，到货后由状态提示接手；到货时版本又是进行中了则提示收起。
 *   请求体只带这次真正要写的字段（formRows.editPayload）：名称 / 备注没改就不发，锚点的规则不变（显式选了与库里不同的提交也算改动），rev 总是带。
 *   锁定核对与确认框承接的归档 / 删除撞 409 version_stale（kind 'stale'：打开之后版本被别人改过——迁移的条件写入同样按这个码报）时
 *   锁定核对的弹窗保持打开、重新解析锚点并用自己的说法提示；确认框里的说法由页面在决定点换好（它没有「保存」，不说「载入最新内容」）。
 *   同样不自动写入。列表是否重拉、关闭后是否提示由页面按结论执行。
 * - 「引用」列是可自由输入的下拉（组件在 VersionsPage.refPicker.tsx，WHTEST-1097，2026-12-17 改版为统一组件）：
 *   antd Select（凭据下拉同款）点框体即列出该仓库的全部分支与标签（不受输入框当前值过滤），输入时才按包含关系过滤；
 *   没精确命中的手输名称作为清单首位，回车 / 点击即选中（truncated 提示的「可直接输入完整名称」仍然成立）；
 *   弹层由 antd portal 到 body，不被 .table-wrap 裁切、也不被模态弹窗层盖住。
 * - 锚点表的「锚点」列是提交下拉（锚点只认提交 SHA、不靠手输）：弹窗打开（仓库列表到货）就为已勾选、引用非空的行各取一页，
 *   勾选某一行也取——预取走同一个串行队列（一行落定再取下一行，WHTEST-1064）；引用输入框的值变化后 300ms 去抖按该仓库此刻的引用
 *   取一页（POST …/repos/commits），清单滚到底部按 nextOffset 自动追加下一页（antd Select，WHTEST-1110：原生 select 的
 *   「更早的提交…」是动作项、选中即关闭，自绘 Popover 版 2026-12-17 起并入与「引用」列统一的组件），引用变了把已选的提交清回空串（= 分支最新提交）；
 *   读取中下拉禁用并显示「读取中…」，读取失败在下拉旁直接给一行服务端原因 + 行内「重试」（带 refresh 穿透一次冷却），都不影响保存。
 *   编辑且该仓库已是锚点、引用没改时第一项是「保持当前锚点 abc1234」（value 空串 = 上送不带 sha，服务端沿用**此刻**库里的提交，
 *   不动的行不会被保存回退到打开那一刻的旧提交，WHTEST-1065 / 1078；「保持当前锚点」与「当前提交」列跟着当前基线那份记录走）；实时解析
 *   给出了该引用的当前提交且与锚点存的不同时另有一项「分支最新提交 def5678」（选它保存就是重新取最新）；引用改过第一项换回
 *   「分支最新提交」（WHTEST-1067）。
 *   锁定固定的是版本当前的锚点，要包含最新提交先同步。
 * - 锚点表的「当前提交」列：选了锚点提交显示所选的 SHA；没选取所选引用在实时解析里的 SHA（formRows.refSha）：改选分支 / 标签后跟着变；
 *   解析结果里没有的引用显示无值。
 *   取值与提交用同一个引用名（resolveRef）：已有锚点没改引用时是原完整引用名，不落到同名分支上。
 * - 弹窗里的复制（详情的逐行 / 复制全部、锁定核对的逐行、对比弹窗里差异说明的整篇）反馈渲染在弹窗自己的页脚里
 *   （useCopyNotice / CopyNote，role=status）：
 *   模态弹窗覆盖页面，最大化时页面 Toast 不可见（WHTEST-570）。
 */
import { type HTMLAttributes, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { ApiError } from '../../../lib/api';
import { AppDialog } from '../../../host/AppDialog';
import { shellCopy, type Language } from '../../../host/i18n';
import { useTheme } from '../../../host/ThemeProvider';
import { copyText as writeClipboard } from '../../../lib/clipboard';
import { projectConfigApi } from '../shared/api';
import { configErrorCode, configErrorMessage } from '../shared/configErrors';
import type {
  Anchor,
  AnchorRow,
  CommitPageItem,
  RefsRow,
  Repo,
  Version,
  VersionInput,
  VersionStatus,
} from '../shared/types';
import { anchorRows, baselineIntact, detachedAnchors, editPayload, refSha, saveRev, shaAfterRefInput, type FormRepo, type SubmittedAnchor } from './VersionsPage.formRows';
import { AppForm, AppFormItem } from '../../../components/form';
import { CommitPicker } from './VersionsPage.commitPicker';
import { commitPickOptions } from './VersionsPage.commitOptions';
import { RefPicker } from './VersionsPage.refPicker';
import {
  CopyButton,
  ShaText,
  StatusTag,
  VersionTimeline,
  anchorKey,
  defaultComparePair,
  probeKey,
  refLabel,
  shortSha,
} from './VersionsPage.parts';
import { CompareDetails } from './VersionsPage.compareDetails';
import { compareRangeKey, compareVersions } from './VersionsPage.compare';
import { canManageVersionHook } from './VersionsPage.hookRules';
import { planSaveFailure, type SaveFailurePlan } from './VersionsPage.saveFailure';
import { versionsCopy } from './VersionsPage.copy';
import { Button, Checkbox, Input, Select, type TableProps } from 'antd';
import { AppTable as Table, numberSorter, textSorter } from "../../../components/table";


const NO_ROWS: AnchorRow[] = [];
const NO_ANCHORS: Anchor[] = [];
const NO_REPOS: Repo[] = [];
const NO_REFS: readonly string[] = [];

/** 「锚点」下拉一页的条数（与服务端 `/repos/commits` 的缺省一致）。 */
const COMMIT_PAGE = 50;

/** 提交标题截到约 40 字（超出的以省略号收尾）：下拉项里放不下长标题，完整标题在变更集里看。 */
const clipSummary = (summary: string): string =>
  summary.length > 40 ? `${summary.slice(0, 39)}…` : summary;

/** 提交时间（epoch 秒）的月-日：下拉项里的那一小段日期，按本地时区。 */
const formatDay = (epochSeconds: number): string => {
  const date = new Date(epochSeconds * 1000);
  return `${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
};

/** 一行「锚点」下拉的取数状态：`ref` 是取数时的引用（与提交同一解析），`items` 新到旧。 */
interface RowCommits {
  ref: string;
  items: CommitPageItem[];
  nextOffset: number | null;
  loading: boolean;
  failed: boolean;
  /** 失败的原因（服务端给的错误对象，configErrorMessage 出文案：认证失败 / 引用不存在 / 排队已满各不相同，WHTEST-1069）。 */
  error: unknown;
  /** 失败那一页的 offset（行内「重试」按它带 `refresh` 再取）。 */
  failedOffset: number;
}

/** 每次「打开」只跑一次 load：StrictMode 的二次 effect、开合期间的其它重渲染都不重复发请求。 */
function useOncePerOpen(open: boolean, load: () => void): void {
  const loadRef = useRef(load);
  loadRef.current = load;
  const armed = useRef(false);
  useEffect(() => {
    if (!open) {
      armed.current = false;
      return;
    }
    if (armed.current) return;
    armed.current = true;
    loadRef.current();
  }, [open]);
}

/** 400 + `data.unresolved[]`（保存 / 锁定锚点整单失败）里的逐行原因，显示在弹窗的错误提示里。 */
function unresolvedLines(error: unknown, language: Language): { repoName: string; message: string }[] {
  const payload: unknown = error instanceof ApiError ? error.payload : error;
  const data = payload && typeof payload === 'object' ? (payload as { data?: unknown }).data : undefined;
  const rows = data && typeof data === 'object' ? (data as { unresolved?: unknown }).unresolved : undefined;
  if (!Array.isArray(rows)) return [];
  return rows.flatMap((row) => {
    if (!row || typeof row !== 'object') return [];
    const item = row as { repoName?: unknown; error?: unknown };
    return [
      {
        repoName: typeof item.repoName === 'string' ? item.repoName : '',
        message: item.error ? configErrorMessage(item.error, language) : '',
      },
    ];
  });
}

interface DialogAction {
  label: string;
  onClick: () => void;
  disabled: boolean;
}

/** 弹窗内的错误提示：一句话，必要时附逐行原因；带 actions 时右侧给按钮（如 version_stale 的「载入最新内容」与「保留我的修改」）。 */
function DialogAlert({ error, lines, actions }: { error: unknown; lines?: { repoName: string; message: string }[]; actions?: DialogAction[] }) {
  const { language } = useTheme();
  const body = (
    <>
      <span>{configErrorMessage(error, language)}</span>
      {lines && lines.length ? (
        <ul className="versions-alert-lines">
          {lines.map((line) => (
            <li key={`${line.repoName}|${line.message}`}>
              {line.repoName}
              {line.message ? `：${line.message}` : ''}
            </li>
          ))}
        </ul>
      ) : null}
    </>
  );
  if (!actions?.length) return <div className="callout callout--danger pc-dialog-alert versions-alert" role="alert"><div>{body}</div></div>;
  return (
    <div className="callout callout--danger pc-dialog-alert versions-alert versions-callout" role="alert">
      <div className="versions-callout-text">{body}</div>
      {actions.length ? (
        <div className="versions-alert-actions">
          {actions.map((action) => (
            <Button key={action.label} htmlType="button" className="btn btn-sm" onClick={action.onClick} disabled={action.disabled} size="small">
              {action.label}
            </Button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

/**
 * 弹窗内「加载失败」的提示：标题 + 原因 + 重试（锁定前的锚点核对、详情、新建 / 编辑的仓库列表与引用解析共用）。
 * 整单失败只给一句原因的话，用户不知道是哪一步失败、也只能关掉弹窗重开。
 */
function LoadFailedAlert({ title, error, onRetry }: { title: string; error: unknown; onRetry: () => void }) {
  const { language } = useTheme();
  return (
    <div className="callout callout--danger pc-dialog-alert versions-callout" role="alert">
      <div className="versions-callout-text">
        <span>{title}</span>
        <div>{configErrorMessage(error, language)}</div>
      </div>
      <Button htmlType="button" className="btn btn-sm" onClick={onRetry} size="small">
        {versionsCopy(language).retry}
      </Button>
    </div>
  );
}

/* ========== 弹窗里的复制反馈 ========== */

interface CopyNoticeState {
  text: string;
  failed: boolean;
}

/**
 * 弹窗里复制的成功 / 失败提示（WHTEST-570）：模态弹窗覆盖页面，页面 Toast 在弹窗（尤其最大化）下不可见，
 * 所以提示渲染在弹窗自己的页脚里（CopyNote，role=status）。成功 2 秒后收起；失败留到下一次复制或关闭——它要人手动选择，得看得见。
 * 弹窗打开与关闭都清掉上一次的提示与定时器，并换一张票：上一次打开期间还没落定的复制（剪贴板写入在途时按 Esc 关掉）落定后对不上票，
 * 一律丢弃——2 秒内重新打开同一弹窗，不会显示上一次的「已复制」/「复制失败」。
 */
function useCopyNotice(open: boolean) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  const [notice, setNotice] = useState<CopyNoticeState | null>(null);
  const timer = useRef<number | null>(null);
  /** 复制的票：每次打开 / 关闭与每次复制都换一张，只认最新一张的结果。 */
  const ticket = useRef(0);
  const clearTimer = useCallback(() => {
    if (timer.current !== null) {
      window.clearTimeout(timer.current);
      timer.current = null;
    }
  }, []);
  useEffect(() => {
    ticket.current += 1;
    clearTimer();
    setNotice(null);
    return clearTimer;
  }, [open, clearTimer]);
  const copyText = useCallback(
    async (text: string) => {
      clearTimer();
      const current = ++ticket.current;
      const ok = await writeClipboard(text);
      // 弹窗关过（或又复制了一次）：这次的结果不属于当前这一次打开，丢弃。
      if (current !== ticket.current) return;
      setNotice(ok ? { text: copy.copied, failed: false } : { text: copy.copyFailed, failed: true });
      if (ok) timer.current = window.setTimeout(() => setNotice(null), 2000);
    },
    [clearTimer, copy],
  );
  return { notice, copyText };
}

/** 常驻的 live region：内容变化时读屏器才播报（临时插入的区域不一定播）。空的时候不占位。 */
function CopyNotice({ notice }: { notice: CopyNoticeState | null }) {
  return (
    <span className={`versions-copy-note${notice?.failed ? ' versions-copy-note--failed' : ''}`} role="status">
      {notice?.text ?? ''}
    </span>
  );
}

/* ========== 实时解析：POST /versions/{id}/anchors（锁定核对与详情共用） ========== */

interface AnchorProbe {
  rows: AnchorRow[];
  /** 首次解析在途。 */
  loading: boolean;
  /** 整单失败的原因对象（configErrorMessage 翻译）；null = 没失败。 */
  failed: unknown | null;
  reload: () => void;
}

function useAnchorProbe(open: boolean, projectId: string, versionId: string | null): AnchorProbe {
  const [state, setState] = useState<{ rows: AnchorRow[]; loading: boolean; failed: unknown | null }>({
    rows: NO_ROWS,
    loading: false,
    failed: null,
  });
  const ticket = useRef(0);

  const load = useCallback(() => {
    if (!versionId) return;
    const current = ++ticket.current;
    setState({ rows: NO_ROWS, loading: true, failed: null });
    void projectConfigApi.versionAnchors(projectId, versionId).then(
      (res) => {
        // 只认最新一次请求的结果（重试 / 刷新时旧响应可能后到）。
        if (current !== ticket.current) return;
        setState({ rows: Array.isArray(res?.items) ? res.items : NO_ROWS, loading: false, failed: null });
      },
      (err: unknown) => {
        if (current !== ticket.current) return;
        setState({ rows: NO_ROWS, loading: false, failed: err });
      },
    );
  }, [projectId, versionId]);

  useOncePerOpen(open, load);
  return { rows: state.rows, loading: state.loading, failed: state.failed, reload: load };
}

/** 把逐行结果按「仓库 + 引用」对到版本的锚点上；对不上的行不猜（按序号兜底会把别的仓库的 SHA 当成将固化的值）。 */
function useProbeIndex(rows: AnchorRow[]): Map<string, AnchorRow> {
  return useMemo(() => new Map(rows.map((row) => [probeKey(row), row] as const)), [rows]);
}

/* ========== 锁定前的锚点核对 ========== */

interface LockLine {
  anchor: Anchor;
  row: AnchorRow | null;
}

export interface LockVersionDialogProps {
  projectId: string;
  /** 要锁定的版本（列表里的最新对象）；null = 关闭。 */
  version: Version | null;
  /** 锁定成功。 */
  onLocked: (version: Version) => void;
  /** 锁定失败：带上分类结论（planSaveFailure）。closeDialog 时弹窗随后由页面关掉；否则原因留在弹窗里。 */
  onLockFailed: (error: unknown, plan: SaveFailurePlan) => void;
  onClose: () => void;
}

/**
 * 锁定前的锚点核对：每个锚点一行「仓库 · 引用 · 当前锚点（将固化）· 远端现状」。
 * 「当前锚点（将固化）」恒为版本里存的那个提交——锁定固定的是版本当前的锚点，不再自动跳到引用顶端（2026-12-07 起）；
 * 远端现状 = 一致 / 已前移（旁边一句提示：要包含最新提交先同步）/ 解析原因，已前移的行与详情一样两列高亮。
 * 有解析不了的行就标出原因并禁用确认；详情弹窗不变。
 * 确认失败同样只有 planSaveFailure 一个决定点：409（含 version_state_conflict，版本已被别人改动）弹窗保持打开、页面立刻重拉列表；
 * 404 version_not_found（版本已删）关闭弹窗并提示；其它只显示原因。
 * 服务端锁定时仍要求每个引用实时解析得了，仍失败就回 400 version_lock_unresolved：逐行原因显示在弹窗里，并重新解析让行里的原因对得上。
 * 409 version_stale（planSaveFailure 的 kind 'stale'：打开之后版本被别人改过）：弹窗保持打开，提示已被别人改动并重新解析锚点——
 * 弹窗里的版本随列表重拉换成最新的一份，「当前锚点 / 远端现状」两列对得上它，由用户看过后再决定是否锁定；不自动重发。
 */
export function LockVersionDialog({ projectId, version, onLocked, onLockFailed, onClose }: LockVersionDialogProps) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  const t = copy.lock;
  const open = version !== null;
  const versionId = version?.id ?? null;
  const anchors = version?.anchors ?? NO_ANCHORS;
  // 零锚点的版本没有可核对的行（也不能锁定）：不出网解析。
  const probe = useAnchorProbe(open && anchors.length > 0, projectId, versionId);
  const { notice, copyText } = useCopyNotice(open);
  const [busy, setBusy] = useState(false);
  /** 失败原因；stale = 409 version_stale（版本已被别人修改）：提示换成锁定核对自己的说法，并重新解析锚点。 */
  const [failure, setFailure] = useState<{ error: unknown; stale: boolean } | null>(null);
  useEffect(() => {
    if (open) {
      setBusy(false);
      setFailure(null);
    }
  }, [open]);

  const index = useProbeIndex(probe.rows);
  const lines: LockLine[] = anchors.map((anchor) => ({ anchor, row: index.get(probeKey(anchor)) ?? null }));
  const unresolved = lines.filter(({ row }) => !row || !row.ok || !row.sha).length;
  const canConfirm = open && !busy && !probe.loading && probe.failed === null && anchors.length > 0 && unresolved === 0;

  const lockColumns: TableProps<LockLine>['columns'] = [
    {
      title: t.columns.repo,
      key: 'repo',
      width: 220,
      className: 'versions-cell-repo',
      onCell: ({ anchor }) => ({ title: anchor.repoUrl } as HTMLAttributes<HTMLElement>),
      sorter: textSorter<LockLine>((line) => line.anchor.repoName),
      render: (_, line) => line.anchor.repoName,
    },
    {
      title: t.columns.ref,
      key: 'ref',
      width: 160,
      className: 'versions-cell-ref',
      onCell: ({ anchor }) => ({ title: anchor.ref } as HTMLAttributes<HTMLElement>),
      sorter: textSorter<LockLine>((line) => refLabel(line.anchor.ref)),
      render: (_, line) => refLabel(line.anchor.ref),
    },
    {
      title: t.columns.current,
      key: 'current',
      width: 120,
      className: 'versions-sha-cell',
      sorter: textSorter<LockLine>((line) => line.anchor.sha),
      render: (_, line) => <ShaText sha={line.anchor.sha} muted short />,
    },
    {
      title: t.columns.remote,
      key: 'remote',
      width: 190,
      className: 'versions-sha-cell versions-cell-next',
      sorter: numberSorter<LockLine>((line) => {
        const anchorSha = line.anchor.sha || null;
        const remoteSha = line.row?.ok === true && line.row.sha ? line.row.sha : null;
        if (remoteSha !== null) return remoteSha === anchorSha ? 0 : 1;
        if (line.row?.error?.code === 'remote_commit_missing') return 2;
        if (line.row?.error) return 3;
        return 4;
      }),
      render: (_, line) => {
        // 将固化：锁定固定的是版本当前的锚点（不再跳到远端顶端）；远端现状照旧实时解析，只用于核对显示。
        const next = line.anchor.sha || null;
        const missing = line.row !== null && line.row.error?.code === 'remote_commit_missing';
        const remoteSha = line.row?.ok === true && line.row.sha ? line.row.sha : null;
        const differ = next !== null && remoteSha !== null && remoteSha !== next;
        if (remoteSha !== null) {
          return differ ? (
            <span className="versions-remote versions-remote--moved">
              {t.remoteAhead}
              <ShaText sha={remoteSha} muted short />
            </span>
          ) : (
            <span className="versions-remote versions-remote--ok">{t.remoteSame}</span>
          );
        }
        if (probe.loading) return <span className="versions-muted">…</span>;
        if (probe.failed !== null) return <span className="versions-muted">—</span>;
        if (missing) {
          // 锚点的提交被 force push 抹掉了（WHTEST-1081）：短标签 + 表格下方的提示，确认锁定禁用（unresolved 计数）。
          return <span className="versions-reason">{t.commitMissing}</span>;
        }
        if (line.row?.error) {
          return <span className="versions-reason">{configErrorMessage(line.row.error, language)}</span>;
        }
        return <span className="versions-muted">—</span>;
      },
    },
    {
      title: <span className="versions-sr">{t.copySha}</span>,
      key: 'copy',
      width: 90,
      className: 'versions-col-copy',
      render: (_, line) => (
        <CopyButton
          label={t.copySha}
          disabled={!line.anchor.sha}
          onCopy={() => void copyText(line.anchor.sha)}
        />
      ),
    },
  ];

  const confirm = async () => {
    if (!version) return;
    setBusy(true);
    setFailure(null);
    try {
      const locked = await projectConfigApi.lockVersion(projectId, version.id);
      setBusy(false);
      onLocked(locked);
    } catch (err) {
      setBusy(false);
      const plan = planSaveFailure(err);
      // 不关弹窗的失败，原因留在弹窗里；关弹窗的（版本已删）原因不再显示——页面关掉它、重拉列表并提示。
      if (!plan.closeDialog) setFailure({ error: err, stale: plan.kind === 'stale' });
      // 锚点在打开弹窗之后变了（version_lock_unresolved），或版本被别人改过（version_stale）：重新解析一次，让行里的原因与两列 SHA
      // 对得上最新的一份。不自动重发：再次锁定只能由用户点「锁定」。
      if (configErrorCode(err) === 'version_lock_unresolved' || plan.kind === 'stale') probe.reload();
      onLockFailed(err, plan);
    }
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={t.title(version?.name ?? '')}
      size="lg"
      busy={busy}
      className="versions-dialog"
      footer={
        <>
          {/* 复制反馈在页脚左侧（弹窗内可见，WHTEST-570）；取消与锁定仍靠右。 */}
          <div className="versions-footer-start">
            <CopyNotice notice={notice} />
          </div>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy} data-autofocus>
            {shellCopy(language).cancel}
          </Button>
          <Button htmlType="button" className="btn btn-primary" onClick={() => void confirm()} disabled={!canConfirm} type="primary">
            {busy ? t.confirming : t.confirm}
          </Button>
        </>
      }
    >
      {anchors.length === 0 ? (
        <div className="versions-fact">{t.empty}</div>
      ) : (
        <div className="table-wrap">
          <Table<LockLine>
            className="pc-anchor-table versions-lock-table"
            rowKey={(line) => anchorKey(line.anchor)}
            columns={lockColumns}
            dataSource={lines}
            pagination={false}
            tableLayout="fixed"
            scroll={{ x: 760, y: 320 }}
            rowClassName={({ anchor, row }) =>
              row?.ok === true && row.sha !== null && row.sha !== anchor.sha ? 'versions-differ' : ''
            }
          />
        </div>
      )}
      {lines.some(({ anchor, row }) => row !== null && row.ok && row.sha !== null && row.sha !== anchor.sha) ? (
        <div className="versions-lock-hint versions-muted">{t.movedHint}</div>
      ) : null}
      {lines.some(({ row }) => row !== null && row.error?.code === 'remote_commit_missing') ? (
        <div className="versions-lock-hint versions-muted">{t.missingHint}</div>
      ) : null}
      {probe.failed !== null ? <LoadFailedAlert title={t.anchorsFailed} error={probe.failed} onRetry={probe.reload} /> : null}
      {failure !== null ? (
        <DialogAlert
          // 版本被别人改过（version_stale）：提示说锚点已按最新内容重新核对，不说「载入最新内容后再保存」（这里没有保存）。
          error={failure.stale ? { message: t.stale } : failure.error}
          lines={!failure.stale && configErrorCode(failure.error) === 'version_lock_unresolved' ? unresolvedLines(failure.error, language) : undefined}
        />
      ) : null}
    </AppDialog>
  );
}

/* ========== 详情 ========== */

/** 远端现状（§7.3）：一致 / 已前移 / 引用已不存在 / 仓库已解除关联；其它失败给原因。 */
function RemoteState({ anchor, row, loading }: { anchor: Anchor; row: AnchorRow | undefined; loading: boolean }) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  if (row === undefined) {
    return <span className="versions-muted">{loading ? copy.resolving : '—'}</span>;
  }
  if (row.error) {
    const code = row.error.code;
    const known = code === 'repo_unlinked'
      ? copy.detail.remote.unlinked
      : code === 'remote_ref_missing'
        ? copy.detail.remote.refMissing
        : null;
    return (
      <span className={known ? 'versions-remote versions-remote--warn' : 'versions-reason'}>
        {known ?? configErrorMessage(row.error, language)}
      </span>
    );
  }
  if (!row.ok || !row.sha) return <span className="versions-muted">—</span>;
  if (row.sha === anchor.sha) return <span className="versions-remote versions-remote--ok">{copy.detail.remote.same}</span>;
  return (
    <span className="versions-remote versions-remote--moved">
      {copy.detail.remote.ahead}
      <ShaText sha={row.sha} muted short />
    </span>
  );
}

export interface VersionDetailDialogProps {
  projectId: string;
  /** 正在查看的版本（列表里的最新对象，归档后时间线随之更新）；null = 关闭。 */
  version: Version | null;
  /** 有 project.version.manage 才解析远端现状（出网读接口同样受它守护）；写操作在列表行内（归档 / 删除经确认框），详情弹窗不放写操作。 */
  canVersion: boolean;
  /** 打开某个「版本 × 仓库」的 Webhook 弹窗：只在进行中的版本（且有 project.version.manage）显示这个按钮。 */
  onHook: (version: Version, anchor: Anchor) => void;
  onClose: () => void;
}

export function VersionDetailDialog({ projectId, version, canVersion, onHook, onClose }: VersionDetailDialogProps) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  const t = copy.detail;
  const open = version !== null;
  const anchors = version?.anchors ?? NO_ANCHORS;
  // 零锚点的版本没有可核对的行：不出网解析。
  const probe = useAnchorProbe(open && canVersion && anchors.length > 0, projectId, version?.id ?? null);
  const { notice, copyText } = useCopyNotice(open);
  // Webhook 只对进行中的版本开放（后端对其余状态一律 409）：锁定的看一眼没意义，按钮也不出。
  const hookable = version !== null && canManageVersionHook(canVersion, version.status);

  const index = useProbeIndex(probe.rows);

  const remoteColumns: TableProps<Anchor>['columns'] = canVersion
    ? [
        {
          title: t.columns.remote,
          key: 'remote',
          width: 190,
          className: 'versions-cell-remote',
          sorter: numberSorter<Anchor>((anchor) => {
            const row = index.get(probeKey(anchor));
            if (row === undefined) return 4;
            if (row.error) return 3;
            if (!row.ok || !row.sha) return 4;
            return row.sha === anchor.sha ? 0 : 1;
          }),
          render: (_, anchor: Anchor) => (
            <RemoteState anchor={anchor} row={index.get(probeKey(anchor))} loading={probe.loading} />
          ),
        },
      ]
    : [];
  const webhookColumns: TableProps<Anchor>['columns'] = hookable
    ? [
        {
          title: <span className="versions-sr">{t.webhook}</span>,
          key: 'webhook',
          width: 110,
          className: 'versions-col-hook',
          render: (_, anchor: Anchor) =>
            version ? (
              <Button
                htmlType="button"
                className="btn btn-sm btn-ghost"
                title={t.webhookAria(anchor.repoName)}
                aria-label={t.webhookAria(anchor.repoName)}
                onClick={() => onHook(version, anchor)}
                type="text"
                size="small"
              >
                {t.webhook}
              </Button>
            ) : null,
        },
      ]
    : [];

  const detailColumns: TableProps<Anchor>['columns'] = [
    {
      title: t.columns.repo,
      key: 'repo',
      width: 220,
      className: 'versions-cell-repo',
      onCell: (anchor) => ({ title: anchor.repoUrl } as HTMLAttributes<HTMLElement>),
      sorter: textSorter<Anchor>((anchor) => anchor.repoName),
      render: (_, anchor) => anchor.repoName,
    },
    {
      title: t.columns.ref,
      key: 'ref',
      width: 160,
      className: 'versions-cell-ref',
      onCell: (anchor) => ({ title: anchor.ref } as HTMLAttributes<HTMLElement>),
      sorter: textSorter<Anchor>((anchor) => refLabel(anchor.ref)),
      render: (_, anchor) => refLabel(anchor.ref),
    },
    {
      title: t.columns.commit,
      key: 'commit',
      width: 120,
      className: 'versions-sha-cell',
      sorter: textSorter<Anchor>((anchor) => anchor.sha),
      render: (_, anchor) => <ShaText sha={anchor.sha} short />,
    },
    ...(remoteColumns ?? []),
    ...(webhookColumns ?? []),
    {
      title: <span className="versions-sr">{t.copySha}</span>,
      key: 'copy',
      width: 90,
      className: 'versions-col-copy',
      render: (_, anchor) => <CopyButton label={t.copySha} onCopy={() => void copyText(anchor.sha)} />,
    },
  ];

  const copyAll = () => {
    if (version) void copyText(version.anchors.map((anchor) => `${anchor.repoUrl}\t${anchor.ref}\t${anchor.sha}`).join('\n'));
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={
        <span className="versions-detail-title">
          {version?.name}
          {version ? <StatusTag status={version.status} /> : null}
        </span>
      }
      size="lg"
      className="versions-dialog"
      footer={
        <>
          {/* 「复制全部」与它的复制反馈（弹窗内可见，WHTEST-570）在页脚左侧；页脚没有别的动作——写操作都在列表行内。
              初始焦点在「复制全部」上：它是详情里的第一个动作，只读用户的页脚也只有它。
              零锚点时它禁用、聚不了焦，就不标：AppDialog 没有目标时不调 focus()，初始焦点由 showModal()
              落在弹窗里第一个可聚焦元素（头部第一个按钮）上，仍在弹窗内。 */}
          <div className="versions-footer-start">
            <Button
              htmlType="button"
              className="btn"
              onClick={copyAll}
              disabled={anchors.length === 0}
              data-autofocus={anchors.length > 0 ? 'true' : undefined}
            >
              {t.copyAll}
            </Button>
            <CopyNotice notice={notice} />
          </div>
        </>
      }
    >
      {version ? (
        <>
          <VersionTimeline version={version} />
          {version.note ? (
            <div className="versions-note">
              <div className="versions-section-title">{t.note}</div>
              <p className="versions-note-text">{version.note}</p>
            </div>
          ) : null}
          {anchors.length === 0 ? (
            <div className="versions-fact">{copy.noAnchors}</div>
          ) : (
            <div className="table-wrap">
              <Table<Anchor>
                className="pc-anchor-table versions-detail-table"
                rowKey={(anchor) => anchorKey(anchor)}
                columns={detailColumns}
                dataSource={anchors}
                pagination={false}
                tableLayout="fixed"
                scroll={{ x: 840, y: 320 }}
              />
            </div>
          )}
          {canVersion && probe.failed !== null ? (
            <LoadFailedAlert title={t.anchorsFailed} error={probe.failed} onRetry={probe.reload} />
          ) : null}
        </>
      ) : null}
    </AppDialog>
  );
}

/* ========== 新建 / 编辑 ========== */

export type VersionFormState = { mode: 'create' } | { mode: 'edit'; version: Version };

interface Draft {
  checked: boolean;
  /** 引用输入框的值：短名或完整引用名，原样提交（服务端解析成完整引用名）。 */
  ref: string;
  /**
   * 「锚点」下拉选中的提交：空串 = 「保持当前锚点」（引用没改时上送不带 sha、服务端沿用**此刻**库里的提交，
   * WHTEST-1078）/ 分支最新提交（引用改过或新建）；只有显式选了某个提交才带它的 sha。
   */
  sha: string;
}

/** 409 version_stale 之后那次列表重拉的状态（页面按共享 store 的快照推出；没撞过 stale 时为 undefined）。 */
export type StaleListState = 'pending' | 'failed' | 'arrived';

export interface VersionFormDialogProps {
  projectId: string;
  /** null = 关闭；编辑时带打开那一刻的版本快照（保存时带上它的 rev，服务端据此做并发保护）。 */
  state: VersionFormState | null;
  onSaved: (saved: Version, mode: 'create' | 'edit') => void;
  /** 保存失败：带上分类结论（planSaveFailure）。closeDialog 时弹窗随后由页面关掉（state 置 null）；否则原因留在弹窗内。 */
  onSaveFailed: (error: unknown, plan: SaveFailurePlan) => void;
  /**
   * 编辑中，列表里同一个版本、且与打开那一刻不是同一个修订号的那一份（列表重拉到货后才有；否则 undefined）。
   * 恰好等于「打开那一刻去掉已解除关联的锚点」时保存就带上它的修订号（formRows.baselineIntact）；否则是 409 version_stale 提示里
   * 「载入最新内容」与「保留我的修改」的依据；它已不在进行中时（lockedOut）提示与保存按钮都听它的。
   */
  latest?: Version | null;
  /** 撞 409（version_stale / version_state_conflict）之后列表重拉的状态：在途（动作都还不能点）/ 失败（给「重试」）/ 已到货（latest 有了，或版本已不在——页面会关掉弹窗）。 */
  staleList?: StaleListState;
  /** 409 version_stale 后的「载入最新内容」：用这个最新版本重建表单（已填的内容被替换）；点了才换。 */
  onReloadLatest?: (latest: Version) => void;
  /** 提示里的「重试」：再拉一次版本列表。 */
  onRetryList?: () => void;
  onClose: () => void;
}

/**
 * 新建 / 编辑弹窗：版本号、备注、锚点表。锚点表打开时并行取仓库列表（先出行）与 `POST /repos/refs`
 * （结果到货后填「当前提交」与引用建议）；可达的仓库默认勾选，不可达的行显示原因且默认不勾选。
 * 仓库列表或引用解析整单失败时给「标题 + 原因 + 重试」，不用关掉弹窗重开。
 * 编辑时只在锚点确实改了才带 `anchors`（只改名 / 改备注不出网）；名称 / 备注没改也不带（formRows.editPayload，服务端部分合并）。
 *
 * 没被用户明确取消勾选的锚点不能丢：编辑时版本已锚定的仓库一定在表里（保持勾选与原引用），仓库列表到货前「保存」禁用——
 * 列表未就绪时保存，提交的是一张不完整的表，服务端照单把锚点改掉。引用解析失败不挡保存：它只给建议，解析由服务端在保存时做。
 */
export function VersionFormDialog({ projectId, state, onSaved, onSaveFailed, latest, staleList, onReloadLatest, onRetryList, onClose }: VersionFormDialogProps) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  const t = shellCopy(language);
  const { form } = copy;
  const open = state !== null;
  const editing = state?.mode === 'edit' ? state.version : null;

  const [name, setName] = useState('');
  const [note, setNote] = useState('');
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [repos, setRepos] = useState<Repo[] | null>(null);
  const [reposFailed, setReposFailed] = useState<unknown | null>(null);
  /** 最近一次成功的实时解析；重新解析期间保留上一次结果，行的默认勾选才不会在重试途中闪回未勾选。 */
  const [refs, setRefs] = useState<RefsRow[] | null>(null);
  const [refsLoading, setRefsLoading] = useState(false);
  const [refsFailed, setRefsFailed] = useState<unknown | null>(null);
  /** 「锚点」下拉的取数状态（每行一份）：引用输入框的值变化后 300ms 去抖取第一页，滚到清单底部追加下一页。 */
  const [commits, setCommits] = useState<Record<string, RowCommits>>({});
  const [busy, setBusy] = useState(false);
  /** 表单底部的失败原因；stale = 编辑保存撞 409 version_stale（planSaveFailure 的结论，版本已被别人修改）：提示旁给「载入最新内容」与「保留我的修改」。 */
  const [failure, setFailure] = useState<{ error: unknown; stale: boolean } | null>(null);
  /** 编辑保存的基线：null = 打开那一刻的 rev；用户点过「保留我的修改」后是当时最新版本的 rev（formRows.saveRev）。 */
  const [baseline, setBaseline] = useState<number | null>(null);
  /** 锚点字段的失败原因（404 repo_not_found：锚点里的仓库已解除关联）：只跟锚点表有关，显示在锚点字段下而不是表单底部。 */
  const [anchorFailure, setAnchorFailure] = useState<unknown | null>(null);
  /**
   * 要按重取的仓库列表核对的选择（非 null 时生效）：撞过 404 repo_not_found（记下最近一次提交勾选的锚点仓库），或点过「保留我的修改」
   * （记下当时勾选的）。列表到货后，已不在项目里的锚点仓库就是被解除关联的，行不再保留；连同版本打开那一刻的锚点快照一起核对。
   */
  const [vetted, setVetted] = useState<SubmittedAnchor[] | null>(null);
  const [invalidRef, setInvalidRef] = useState<string | null>(null);
  /** 实时解析的票：只认最新一次请求的结果（重新解析时旧响应可能后到）。 */
  const ticket = useRef(0);
  /** 「锚点」下拉取数的票（每行一张）与去抖计时器：只认最新一次请求的结果；弹窗打开 / 关闭都清计时器。 */
  const commitTickets = useRef<Record<string, number>>({});
  const commitTimers = useRef<Record<string, number>>({});
  const uid = useId();
  const formId = `${uid}-form`;
  const nameId = `${uid}-name`;
  const noteId = `${uid}-note`;

  // 表单初值随每次打开重置（「载入最新内容」换了 state 也算一次）：下拉的取数状态与去抖计时器一并清掉；
  // 预取队列同时作废（WHTEST-1080）——关掉弹窗 / 重开 / 换 state 后，队列里剩余的仓库不再逐个出站。
  useEffect(() => {
    cancelPrefetch();
    if (!state) return;
    setName(editing?.name ?? '');
    setNote(editing?.note ?? '');
    setDrafts({});
    setBusy(false);
    setFailure(null);
    setBaseline(null);
    setAnchorFailure(null);
    setVetted(null);
    setInvalidRef(null);
    setCommits({});
    for (const timer of Object.values(commitTimers.current)) window.clearTimeout(timer);
    commitTimers.current = {};
  }, [state]);
  useEffect(() => () => {
    cancelPrefetch();
    for (const timer of Object.values(commitTimers.current)) window.clearTimeout(timer);
    commitTimers.current = {};
  }, []);

  /** 拉一次实时解析：成功才替换 refs；失败只记原因（上一次结果仍可用于默认值）。 */
  const loadRefs = (reset: boolean) => {
    const current = ++ticket.current;
    if (reset) setRefs(null);
    setRefsLoading(true);
    setRefsFailed(null);
    void projectConfigApi.repoRefs(projectId).then(
      (res) => {
        if (current !== ticket.current) return;
        setRefs(Array.isArray(res?.items) ? res.items : []);
        setRefsLoading(false);
      },
      (err: unknown) => {
        if (current !== ticket.current) return;
        setRefsFailed(err);
        setRefsLoading(false);
      },
    );
  };
  // 仓库列表用自己的一张票丢弃过期响应（refs 的票在 loadRefs 里）：打开时取一次，失败后由提示里的「重试」再取。
  const reposTicket = useRef(0);
  /** 拉仓库列表：失败只记原因，不影响已经到货的引用解析结果。 */
  const loadRepos = () => {
    const current = ++reposTicket.current;
    setRepos(null);
    setReposFailed(null);
    void projectConfigApi.listRepos(projectId).then(
      (res) => {
        if (current === reposTicket.current) setRepos(Array.isArray(res?.items) ? res.items : NO_REPOS);
      },
      (err: unknown) => {
        if (current === reposTicket.current) setReposFailed(err);
      },
    );
  };
  const load = () => {
    loadRepos();
    loadRefs(true);
  };
  useOncePerOpen(open, load);

  /**
   * 拉某行「锚点」下拉的一页提交（POST …/repos/commits，只读）：``offset > 0`` 是滚到清单底部的追加，
   * ``refresh`` 给行内「重试」穿透一次组合冷却。引用空着就清掉这一行的取数状态；失败保留已加载的部分、记下失败的 offset
   * 与服务端给的原因（WHTEST-1069）。返回的 Promise 在这页落定（成功或失败）时 resolve——预取队列按它串行（WHTEST-1064）。
   */
  const loadCommits = (repoId: string, ref: string, offset = 0, refresh = false): Promise<void> => {
    const trimmed = ref.trim();
    if (!trimmed) {
      setCommits((prev) => {
        if (!(repoId in prev)) return prev;
        const next = { ...prev };
        delete next[repoId];
        return next;
      });
      return Promise.resolve();
    }
    const current = (commitTickets.current[repoId] ?? 0) + 1;
    commitTickets.current[repoId] = current;
    setCommits((prev) => ({
      ...prev,
      [repoId]: {
        ref: trimmed,
        items: offset === 0 ? [] : (prev[repoId]?.items ?? []),
        nextOffset: offset === 0 ? null : (prev[repoId]?.nextOffset ?? null),
        loading: true,
        failed: false,
        error: null,
        failedOffset: 0,
      },
    }));
    return projectConfigApi.repoCommits(projectId, { repoId, ref: trimmed, offset, limit: COMMIT_PAGE, refresh }).then(
      (res) => {
        if (current !== commitTickets.current[repoId]) return;
        const page = Array.isArray(res?.items) ? res.items : [];
        setCommits((prev) => {
          const before = prev[repoId];
          const known = offset === 0 ? [] : (before?.items ?? []);
          const items = offset === 0 ? page : [...known, ...page.filter((item) => !known.some((seen) => seen.sha === item.sha))];
          return {
            ...prev,
            [repoId]: { ref: trimmed, items, nextOffset: res?.nextOffset ?? null, loading: false, failed: false, error: null, failedOffset: 0 },
          };
        });
      },
      (err: unknown) => {
        if (current !== commitTickets.current[repoId]) return;
        setCommits((prev) => {
          const before = prev[repoId];
          return {
            ...prev,
            [repoId]: {
              ref: trimmed,
              items: before?.items ?? [],
              nextOffset: offset === 0 ? null : (before?.nextOffset ?? null),
              loading: false,
              failed: true,
              error: err,
              failedOffset: offset,
            },
          };
        });
      },
    );
  };

  // ---- 「锚点」下拉的预取（WHTEST-1064）：打开弹窗（仓库列表到货）对已勾选、引用非空的行各取第一页，勾选某一行也取；
  // 队列串行（一行落定再取下一行），不一次并发几十个出站；引用变化后的去抖取数保持不变。drafts / commits 用 ref 镜像：
  // 队列在事件之间异步跑，闭包里的 state 会过期。
  const draftsRef = useRef(drafts);
  draftsRef.current = drafts;
  const commitsRef = useRef(commits);
  commitsRef.current = commits;
  const prefetchQueue = useRef<{ repoId: string; ref: string }[]>([]);
  const prefetchRunning = useRef(false);
  /** 预取的代数（WHTEST-1080）：关弹窗 / 重开 / 换 state 时 +1，队列清空、循环退出、在途那一次的结果作废（不写 commits）。 */
  const prefetchEpoch = useRef(0);
  const prefetchJob = useRef<{ repoId: string } | null>(null);
  const cancelPrefetch = () => {
    prefetchQueue.current = [];
    prefetchEpoch.current += 1;
    const job = prefetchJob.current;
    if (job) {
      // 在途那一次作废：把这一行的票作废掉，回包落下来也不写 commits（弹窗已关 / 已换 state）。
      commitTickets.current[job.repoId] = (commitTickets.current[job.repoId] ?? 0) + 1;
      prefetchJob.current = null;
    }
  };
  const enqueuePrefetch = (jobs: { repoId: string; ref: string }[]) => {
    const wanted = jobs.filter((job) => job.ref.trim());
    if (wanted.length === 0) return;
    prefetchQueue.current.push(...wanted);
    void runPrefetch();
  };
  const runPrefetch = async (): Promise<void> => {
    if (prefetchRunning.current) return;
    prefetchRunning.current = true;
    const epoch = prefetchEpoch.current;
    try {
      while (prefetchQueue.current.length > 0 && epoch === prefetchEpoch.current) {
        const job = prefetchQueue.current.shift()!;
        const draft = draftsRef.current[job.repoId];
        if (draft && !draft.checked) continue; // 中途被取消勾选：跳过
        const state = commitsRef.current[job.repoId];
        if (state && (state.loading || (state.ref === job.ref.trim() && state.error === null && !state.failed))) continue; // 在途 / 已有这份清单：票去重的另一道
        prefetchJob.current = job;
        await loadCommits(job.repoId, job.ref);
        prefetchJob.current = null;
      }
    } finally {
      prefetchRunning.current = false;
      // 取消时若这一轮已经退出、而重新打开又已经入队（旧请求落定得比「重开 + 列表到货」还慢），这里接着跑新的队列——
      // 否则重新打开后没有任何在跑的循环，预取就停在那一次上（WHTEST-1080 的「重开照常」）。
      if (prefetchQueue.current.length > 0) void runPrefetch();
    }
  };

  /** 被解除关联的锚点仓库：仓库列表重取到货才算——行不再保留，原因点名（撞过 404 / 点过「保留我的修改」之后版本打开那一刻的锚点快照一并按列表核对）。 */
  const detached = useMemo(() => detachedAnchors(vetted, repos, editing?.anchors ?? null), [vetted, repos, editing]);
  /** 锚点表的行（顺序、编辑时已锚定的仓库一定在表里、列表没到货时的形状都由 anchorRows 规定；实时解析只给已在表里的仓库填值）。 */
  const rows: FormRepo[] = useMemo(
    () => anchorRows({ repos, anchors: editing?.anchors ?? null, detached }),
    [repos, editing, detached],
  );

  /**
   * 「库里的锚点」取自当前基线那份记录（WHTEST-1078 第二层）：这次保存会带的 rev 对应哪份，未改动行的「保持当前锚点 xxx」
   * 与「当前提交」列就跟着哪份——409 换基线（载入最新内容 / 保留我的修改）之后显示与落库一致，不再停在打开那一刻的快照。
   * saveRev 的 rev 恰好是 latest 的 → 库里就是 latest；否则还是打开那一刻的编辑基线。
   */
  const savedRev = editing !== null ? saveRev(latest, editing, baseline ?? editing.rev, detached) : null;
  const storedVersion =
    editing !== null && latest !== null && latest !== undefined && savedRev === latest.rev ? latest : editing;
  const existing = useMemo(() => {
    const map = new Map<string, Anchor>();
    // 进行中版本的锚点恒有 repoId（§2.3）；并发残留的 null 行不进编辑表。
    for (const anchor of storedVersion?.anchors ?? NO_ANCHORS) if (anchor.repoId) map.set(anchor.repoId, anchor);
    return map;
  }, [storedVersion]);
  const refsById = useMemo(() => new Map((refs ?? []).map((row) => [row.repoId, row] as const)), [refs]);

  /**
   * 一行的默认值：已锚定的仓库（编辑）保持勾选与原引用；其余仓库新建时可达即勾选，
   * 引用框填 `/repos/refs` 行上的远端 HEAD 分支（解析没到货时留空，可手输）。
   * 编辑时不自动加锚点。
   */
  const defaultDraft = (repo: FormRepo): Draft => {
    const anchor = existing.get(repo.id);
    // 已有锚点的行：sha 初值空串 = 「保持当前锚点」（WHTEST-1078）——上送不带 sha、交给服务端沿用**此刻**库里的提交
    //（编辑期间的同步前移不会被保存回退）。「保持当前锚点」的显示跟着当前基线那份记录走（existing）。
    if (anchor) return { checked: true, ref: refLabel(anchor.ref), sha: '' };
    const row = refsById.get(repo.id);
    return {
      checked: !editing && row ? row.ok && Boolean(row.sha) : false,
      ref: row?.defaultBranch ?? '',
      sha: '',
    };
  };
  const draftOf = (repo: FormRepo): Draft => drafts[repo.id] ?? defaultDraft(repo);
  const update = (repo: FormRepo, patch: Partial<Draft>) =>
    setDrafts((prev) => ({ ...prev, [repo.id]: { ...(prev[repo.id] ?? defaultDraft(repo)), ...patch } }));

  /** 引用没改动时回传原来的完整引用名：短名在同名分支与标签并存时会被解析成分支，「没改」不能变成「改了」。提交与「当前提交」列都用它（列里显示的才是将要落库的提交）。 */
  const resolveRefValue = (repo: FormRepo, value: string): string => {
    const anchor = existing.get(repo.id);
    return anchor && value === refLabel(anchor.ref) ? anchor.ref : value;
  };
  const resolveRef = (repo: FormRepo): string => resolveRefValue(repo, draftOf(repo).ref.trim());

  /**
   * 引用输入框的值变化：解析后的引用仍等于该行库里锚点的引用时不清已选的提交（回到 / 保持「保持当前锚点」，WHTEST-1079——
   * `main` → `mai` → `main` 这类往返不把下拉打空）；解析后的引用真的变了才清掉（= 分支顶端）。清完 300ms 去抖按此刻的引用取
   * 「锚点」下拉的第一页。值直接进计时器闭包、经 resolveRefValue 归一（不走会过期的 drafts）：敲到一半的计时器总被下一次按键重置，
   * 落进取数的永远是最终值。
   */
  const onRefInput = (repo: FormRepo, value: string) => {
    const anchor = existing.get(repo.id);
    const nextRef = resolveRefValue(repo, value);
    update(repo, { ref: value, sha: shaAfterRefInput(anchor, nextRef, draftOf(repo).sha) });
    const pending = commitTimers.current[repo.id];
    if (pending !== undefined) window.clearTimeout(pending);
    commitTimers.current[repo.id] = window.setTimeout(() => {
      delete commitTimers.current[repo.id];
      void loadCommits(repo.id, nextRef);
    }, 300);
  };

  /** 锚点表是否齐了：仓库列表到货才算（在途或整单失败都不算）。没齐时能提交的只是用户看得见的那部分行，保存按钮禁用。 */
  const listReady = repos !== null && reposFailed === null;
  // 打开弹窗且仓库列表到货：对已勾选、引用非空的行各取「锚点」下拉的第一页（WHTEST-1064）。refs 到货会让新建行的默认勾选
  // 从 false 翻成 true（defaultDraft 按解析结果定），所以 refsById 也在依赖里；重复入队的行由队列的去重跳过。
  useEffect(() => {
    if (!state || !listReady) return;
    enqueuePrefetch(
      rows
        .filter((repo) => (drafts[repo.id] ?? defaultDraft(repo)).checked)
        .map((repo) => ({ repoId: repo.id, ref: resolveRef(repo) })),
    );
    // 只在「打开 / 列表就绪 / refs 到货」这三个跳变上预取：行内容随后变化由勾选与去抖取数各自接管。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state, listReady, refsById]);
  /**
   * 编辑中，列表里同一个版本、且与打开那一刻不是同一个修订号的那一份（latest）已不在进行中（被锁定 / 发布 / 归档）：保存不可能成功，
   * 任何情况下不对非进行中的版本提供可用的保存（WHTEST-567）——提示与保存按钮都由它驱动（noticeError / noticeActions / saveBlocked）。
   */
  const lockedOut = editing !== null && latest !== undefined && latest !== null && latest.status !== 'active';
  /**
   * 保存撞过 409 version_state_conflict（服务端已明确说版本不在进行中了，如列表没刷新过时编辑一个已被别人锁定的版本）：随后那次列表重拉
   * 到货之前保存先禁用（saveBlocked）；到货后由 lockedOut 接手——提示换成状态已变的说法、只给「查看详情」；重拉失败给「重试」。
   */
  const stateConflict = failure !== null && !failure.stale && configErrorCode(failure.error) === 'version_state_conflict';
  /** 撞 409 之后那次列表重拉已到货（没撞过时恒为真）。 */
  const listSettled = staleList === undefined || staleList === 'arrived';
  useEffect(() => {
    // 状态冲突之后列表到货，版本又是进行中了（别人又解锁回来）：原因已不存在，提示收起、保存恢复（下一次保存按修订号的规则走）。
    if (stateConflict && listSettled && !lockedOut) setFailure(null);
  }, [stateConflict, listSettled, lockedOut]);
  /** 此刻不能保存：当前版本已不在进行中；或保存撞过 409 version_state_conflict、列表还没到货。 */
  const saveBlocked = lockedOut || (stateConflict && !listSettled);

  /** 表里此刻勾选的锚点（提交时发出的那一组）：没动过的行不带 sha（「保持当前锚点」= 空串，服务端沿用此刻库里的提交，WHTEST-1078）；引用空着的行记在 missing 里。 */
  const collectAnchors = (): { anchors: { repoId: string; ref: string; sha?: string }[]; missing: FormRepo | null } => {
    const anchors: { repoId: string; ref: string; sha?: string }[] = [];
    let missing: FormRepo | null = null;
    for (const repo of rows) {
      if (!draftOf(repo).checked) continue;
      const ref = resolveRef(repo);
      if (!ref) missing ??= repo;
      else {
        const sha = draftOf(repo).sha;
        anchors.push(sha ? { repoId: repo.id, ref, sha } : { repoId: repo.id, ref });
      }
    }
    return { anchors, missing };
  };
  /** 记下此刻勾选的锚点仓库：随后重取的仓库列表到货后，已不在项目里的就是被解除关联的（detachedAnchors）。 */
  const vetChecked = () => setVetted(rows.filter((repo) => draftOf(repo).checked).map((repo) => ({ repoId: repo.id, repoName: repo.name })));

  const submit = async () => {
    if (!state || busy || !listReady) return;
    if (saveBlocked) return;
    const versionName = name.trim();
    if (!versionName) {
      setFailure({ error: { message: form.nameRequired }, stale: false });
      document.getElementById(nameId)?.focus();
      return;
    }
    const { anchors, missing } = collectAnchors();
    if (missing) {
      setInvalidRef(missing.id);
      setFailure({ error: { message: form.refRequired }, stale: false });
      document.getElementById(`${uid}-ref-${missing.id}`)?.focus();
      return;
    }
    const payload: VersionInput = {};
    if (state.mode === 'create') {
      payload.name = versionName;
      payload.note = note.trim();
      if (anchors.length) payload.anchors = anchors;
    } else {
      // 修订号（formRows.saveRev）：基线是打开那一刻的 rev（或「保留我的修改」换成的）；列表重拉到货的最新版本恰好等于「打开那一刻去掉
      // 已解除关联的锚点」时是它的。这期间别人保存过 → 409 version_stale，不覆盖他保存的内容（新建没有修订号）。
      const rev = saveRev(latest, state.version, baseline ?? state.version.rev, detached);
      Object.assign(payload, editPayload(state.version, { name: versionName, note: note.trim(), anchors }, rev));
    }
    setBusy(true);
    setFailure(null);
    setAnchorFailure(null);
    try {
      const saved =
        state.mode === 'edit'
          ? await projectConfigApi.updateVersion(projectId, state.version.id, payload)
          : await projectConfigApi.createVersion(projectId, payload);
      setBusy(false);
      onSaved(saved, state.mode);
    } catch (err) {
      setBusy(false);
      const plan = planSaveFailure(err);
      const code = configErrorCode(err);
      // 不关弹窗的失败，原因留在弹窗里：仓库已解除关联（404 repo_not_found）只跟锚点表有关，落在锚点字段下，已填的其它内容不动。
      // 关弹窗的（404 version_not_found：保存不可能再成功）原因不再显示——页面关掉它、重拉列表并提示。
      if (!plan.closeDialog) {
        if (code === 'repo_not_found') setAnchorFailure(err);
        else setFailure({ error: err, stale: plan.kind === 'stale' });
      }
      onSaveFailed(err, plan);
      // 仓库被解除关联：重取仓库列表与引用解析——列表到货后已不在项目里的锚点仓库就是被解除关联的，它的锚点行不再保留（不改再存就成功）。
      // 提交勾选的仓库与版本打开那一刻的快照都核对：只记这一次提交的话，上一次移出的仓库会被快照补回表里、保持勾选（detachedAnchors）。
      if (code === 'repo_not_found') {
        vetChecked();
        load();
      }
      // 锚点解析不了：重新解析一次，让「当前提交」列的原因对得上此刻的远端。
      else if (code === 'version_anchors_unresolved') loadRefs(false);
    }
  };

  const staleShown = failure?.stale === true;
  useEffect(() => {
    // 提示正显示时列表重拉到货，最新版本恰好是「打开那一刻去掉已解除关联的锚点」（formRows.baselineIntact）：这正是不出提示的那一种
    // （同步前移、解除关联移出锚点都会让 rev 过期，内容没被别人改过）——提示收起，基线换成它的修订号。不发任何请求：用户点保存才带新基线发出去。
    if (!staleShown || !editing || !latest || !listReady || !baselineIntact(latest, editing, detached)) return;
    setFailure(null);
  }, [staleShown, editing, latest, listReady, detached]);

  /** 「保留我的修改」：以最新修订号为基线、表单原样保留、提示收起——用户明知别人改过、仍要用自己这份覆盖的显式动作（不提供别的覆盖途径）。锚点里指向已不在项目里的仓库的选择移出。 */
  const keepMine = () => {
    if (!editing || !latest) return;
    setBaseline(latest.rev);
    setFailure(null);
    vetChecked();
  };

  /** 提示里的原因由最新版本的状态驱动：当前版本已不在进行中（被锁定 / 发布 / 归档）——其实是状态变了，按状态已变的说法，不管撞的是哪种 409、还是列表在弹窗开着期间刷新才知道的。 */
  const noticeError = lockedOut ? { message: form.stateChanged } : failure?.error;
  /**
   * 提示旁最多两个动作。当前版本已不在进行中 → 只有「查看详情」（页面关掉编辑弹窗、打开只读详情，不装回表单）。
   * 撞 409 version_stale：「载入最新内容」恒在（列表到货才能点）；另给「保留我的修改」——最新版本在途时禁用等它到货，重拉失败换成「重试」
   * （页面在这次重拉到货前不给 latest，WHTEST-566）。撞 409 version_state_conflict：重拉失败给「重试」，否则没有动作（到货后由状态提示接手）。
   */
  const noticeActions = (): DialogAction[] | undefined => {
    if (lockedOut) return [{ label: form.viewDetail, onClick: () => latest && onReloadLatest?.(latest), disabled: busy || !latest }];
    if (!staleShown) {
      return stateConflict && staleList === 'failed' ? [{ label: copy.retry, onClick: () => onRetryList?.(), disabled: busy }] : undefined;
    }
    const actions: DialogAction[] = [
      { label: form.reloadLatest, onClick: () => latest && onReloadLatest?.(latest), disabled: busy || !latest },
    ];
    if (latest) actions.push({ label: form.keepMine, onClick: keepMine, disabled: busy });
    else if (staleList === 'failed') actions.push({ label: copy.retry, onClick: () => onRetryList?.(), disabled: busy });
    else actions.push({ label: form.keepMine, onClick: keepMine, disabled: true });
    return actions;
  };

  /**
   * 「锚点」列的下拉（锚点只认提交 SHA、不靠手输）：编辑且引用没改（当前 resolveRef 与库里那条锚点相同）时第一项是
   * 「保持当前锚点 abc1234」，value 空串 = 上送不带 sha、服务端沿用此刻库里的提交（WHTEST-1065 / 1078，标签的 SHA 跟当前基线走）；
   * 引用改过 → 换回「分支最新提交」（value 空 = 提交时取
   * 分支顶端），「分支最新提交 def5678」那一项也不再出现（WHTEST-1067）。其后是所取一页里该引用最近的提交，
   * 滚到清单底部自动按 nextOffset 追加下一页（antd Select，WHTEST-1110，2026-12-17 与「引用」列统一）。
   * 读取中下拉禁用并显示「读取中…」；读取失败在下拉旁直接给一行服务端原因
   * （configErrorMessage，认证失败 / 引用不存在 / 排队已满各不相同，WHTEST-1069）与「重试」（带 refresh 穿透一次冷却）——都不影响保存。
   */
  const pickCell = (repo: FormRepo) => {
    const state = commits[repo.id];
    const draft = draftOf(repo);
    const anchor = existing.get(repo.id);
    const keep = editing && anchor !== undefined && resolveRef(repo) === anchor.ref;
    /** 编辑里这一行仍是库里的锚点：第一项「保持当前锚点」，标签的 SHA 跟当前基线走。 */
    const kept = keep && anchor !== undefined ? anchor : null;
    const tip = kept ? refSha(refsById.get(repo.id), resolveRef(repo)) : null;
    const options = commitPickOptions({
      // 「保持当前锚点」的 value 是空串（= 上送不带 sha，服务端沿用此刻库里的提交，WHTEST-1078）；
      // 标签里的 SHA 跟着当前基线那份记录（existing）走，409 换基线后显示与落库一致。
      keepSha: kept ? kept.sha : null,
      newestSha: tip && kept && tip !== kept.sha ? tip : null,
      items: state?.items ?? [],
      shortSha,
      clipSummary,
      formatDay,
      labels: {
        keep: form.pickTipKeep,
        latest: form.pickTipLatest,
        newest: form.pickTipNewest,
        commit: form.commitOption,
      },
    });
    // 选中的提交不在已加载的页里（重新取过第一页）：按钮上仍显示它的短 SHA，不把第一项冒充成选中项。
    const picked = options.find((option) => option.value === draft.sha);
    return (
      <div className="versions-pick-line">
        <CommitPicker
          value={draft.sha}
          valueLabel={picked?.label ?? (draft.sha ? shortSha(draft.sha) : (options[0]?.label ?? ''))}
          options={options}
          refName={state?.ref ?? ''}
          loading={state?.loading === true}
          itemCount={state?.items.length ?? 0}
          nextOffset={state?.nextOffset ?? null}
          failed={state?.failed === true}
          disabled={busy || !draft.checked}
          ariaLabel={form.pickLabel(repo.name)}
          loadingLabel={form.pickLoading}
          onLoadMore={() => void loadCommits(repo.id, state?.ref ?? '', state?.nextOffset ?? 0)}
          onChange={(sha) => update(repo, { sha })}
        />
        {state?.failed ? (
          <span className="versions-reason" role="status">
            {configErrorMessage(state.error, language)}
          </span>
        ) : null}
        {state?.failed ? (
          <Button
            htmlType="button"
            className="btn btn-sm"
            onClick={() => void loadCommits(repo.id, state.ref, state.failedOffset, true)}
           size="small">
            {copy.retry}
          </Button>
        ) : null}
      </div>
    );
  };

  const commitCell = (repo: FormRepo) => {
    const anchor = existing.get(repo.id);
    const keep = editing && anchor !== undefined && resolveRef(repo) === anchor.ref;
    const picked = draftOf(repo).sha;
    // 引用没改、仍是「保持当前锚点」：落库的是服务端沿用的库里提交（WHTEST-1078）——列显示库里这个（随当前基线走，
    // 编辑期间的同步前移在这里看得见），不是实时解析的顶端。
    if (keep && !picked && anchor.sha) {
      return (
        <span className="pc-mono versions-sha versions-sha--short" title={anchor.sha}>
          {shortSha(anchor.sha)}
        </span>
      );
    }
    // 显式选了锚点提交：列显示所选的（将要落库的）那个。
    if (picked) {
      return (
        <span className="pc-mono versions-sha versions-sha--short" title={picked}>
          {shortSha(picked)}
        </span>
      );
    }
    const row = refsById.get(repo.id);
    // 结果没到 → 解析中；到了但没有这一行（或整单失败）→ 无值可填。
    if (!row) return <span className="versions-muted">{refsLoading ? copy.resolving : '—'}</span>;
    // 所选引用在远端的当前提交（formRows.refSha），按提交时同一个引用名取值（resolveRef）：改选分支 / 标签后跟着变；行的 sha 是默认分支的，不拿它顶替。
    // 已有锚点没改引用时提交的是原完整引用名（refs/tags/x 只看标签）——引用框里显示的是短名，短名在同名分支与标签并存时解析成分支，
    // 按它取值列里显示的就是另一个提交，与保存后列表 / 实际锚定的对不上。
    // 解析结果里没有这个引用（手输的、不存在的、超出建议上限的）→ 无值可填，保存时仍由服务端解析。
    const sha = refSha(row, resolveRef(repo));
    if (sha) {
      return (
        <span className="pc-mono versions-sha versions-sha--short" title={sha}>
          {shortSha(sha)}
        </span>
      );
    }
    if (row.error) return <span className="versions-reason">{configErrorMessage(row.error, language)}</span>;
    return <span className="versions-muted">—</span>;
  };

  const formColumns: TableProps<FormRepo>['columns'] = [
    {
      title: form.columns.anchor,
      key: 'anchor',
      width: 80,
      className: 'versions-col-anchor',
      render: (_, repo) => {
        const draft = draftOf(repo);
        return (
          <Checkbox
            checked={draft.checked}
            aria-label={form.anchorLabel(repo.name)}
            disabled={busy}
            onChange={(event) => {
              update(repo, { checked: event.target.checked });
              // 勾选即预取这一行的「锚点」下拉（WHTEST-1064）；走同一个串行队列，取消勾选的行会被队列跳过。
              if (event.target.checked) enqueuePrefetch([{ repoId: repo.id, ref: resolveRef(repo) }]);
            }}
          />
        );
      },
    },
    {
      title: form.columns.repo,
      key: 'repo',
      width: 220,
      className: 'versions-cell-repo',
      onCell: (repo) =>
        ({ title: repo.url ? `${repo.name} · ${repo.url}` : repo.name } as HTMLAttributes<HTMLElement>),
      sorter: textSorter<FormRepo>((repo) => repo.name),
      render: (_, repo) => repo.name,
    },
    {
      title: form.columns.ref,
      key: 'ref',
      width: 230,
      className: 'versions-cell-ref',
      sorter: textSorter<FormRepo>((repo) => draftOf(repo).ref),
      render: (_, repo) => (
        <RefPicker
          inputId={`${uid}-ref-${repo.id}`}
          value={draftOf(repo).ref}
          branches={refsById.get(repo.id)?.branches ?? NO_REFS}
          tags={refsById.get(repo.id)?.tags ?? NO_REFS}
          truncated={refsById.get(repo.id)?.truncated === true}
          loading={refsLoading}
          disabled={busy}
          invalid={invalidRef === repo.id}
          ariaLabel={form.refLabel(repo.name)}
          copy={form}
          onChange={(value) => onRefInput(repo, value)}
        />
      ),
    },
    {
      title: form.columns.pick,
      key: 'pick',
      className: 'versions-cell-pick',
      sorter: textSorter<FormRepo>((repo) => draftOf(repo).sha),
      render: (_, repo) => pickCell(repo),
    },
    {
      title: form.columns.commit,
      key: 'commit',
      width: 150,
      className: 'versions-cell-commit',
      sorter: textSorter<FormRepo>((repo) => {
        const anchor = existing.get(repo.id);
        const keep = editing && anchor !== undefined && resolveRef(repo) === anchor.ref;
        const picked = draftOf(repo).sha;
        if (keep && !picked && anchor.sha) return anchor.sha;
        if (picked) return picked;
        const row = refsById.get(repo.id);
        if (!row) return '';
        return refSha(row, resolveRef(repo)) ?? '';
      }),
      render: (_, repo) => commitCell(repo),
    },
  ];

  /** 仓库列表还在途（含失败后的重试）：这时即使一行都没有也只是「还没到」，不能显示成「项目还没有关联仓库」。 */
  const listPending = repos === null && reposFailed === null;

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={editing ? form.editTitle : form.createTitle}
      size="lg"
      busy={busy}
      className="versions-dialog"
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          <Button htmlType="submit" form={formId} className="btn btn-primary" data-onboarding="version-save" disabled={busy || !listReady || saveBlocked} type="primary">
            {busy ? t.saving : t.save}
          </Button>
        </>
      }
    >
      <AppForm id={formId} noValidate onFinish={() => void submit()}>
        <AppFormItem id={nameId} htmlFor={nameId} label={form.name} required>
          <Input
            id={nameId}
            type="text"
            data-onboarding="version-name-input"
            data-autofocus
            maxLength={64}
            value={name}
            placeholder={form.namePlaceholder}
            autoComplete="off"
            disabled={busy}
            onChange={(event) => setName(event.target.value)}
          />
        </AppFormItem>
        <AppFormItem id={noteId} htmlFor={noteId} label={form.note}>
          <Input.TextArea
            id={noteId}
            rows={2}
            data-onboarding="version-note-input"
            maxLength={200}
            value={note}
            disabled={busy}
            onChange={(event) => setNote(event.target.value)}
          />
        </AppFormItem>

        <section className="versions-section" aria-label={form.anchors} data-onboarding="version-anchors-section">
        <h3 className="versions-section-title">{form.anchors}</h3>
        {/* 列表失败时提示与锚点表并存：编辑态的表里是版本已有的锚点（保存仍禁用），直到重试成功。 */}
        {reposFailed !== null ? (
          <LoadFailedAlert title={form.reposFailed} error={reposFailed} onRetry={loadRepos} />
        ) : null}
        {rows.length > 0 ? (
          <div className="table-wrap">
            <Table<FormRepo>
              className="pc-anchor-table versions-form-table"
              rowKey="id"
              columns={formColumns}
              dataSource={rows}
              pagination={false}
              tableLayout="fixed"
              scroll={{ x: 860, y: 360 }}
              onRow={(repo) => ({ 'data-repo': repo.id } as HTMLAttributes<HTMLElement>)}
            />
          </div>
        ) : listPending ? (
          <div className="versions-fact versions-fact--muted" role="status">
            {copy.resolving}
          </div>
        ) : reposFailed !== null ? null : (
          <div className="versions-fact">{form.noRepos}</div>
        )}
        {refsFailed !== null ? (
          <LoadFailedAlert title={form.refsFailed} error={refsFailed} onRetry={() => loadRefs(false)} />
        ) : null}
        {anchorFailure !== null ? (
          <DialogAlert
            error={anchorFailure}
            lines={detached.map((item) => ({ repoName: item.repoName, message: form.anchorDetached }))}
          />
        ) : null}
      </section>
      </AppForm>

      {lockedOut || failure !== null ? (
        <DialogAlert
          // 版本已不在进行中：状态已变的说法 +「查看详情」（不管撞的是哪种 409、还是列表在弹窗开着期间刷新才知道的）。
          // 撞 version_stale：给「载入最新内容」与「保留我的修改」（列表重拉到货（latest 有了）才能点——到货前点了只会把旧内容重置一遍，
          // 所以先禁用；重拉失败给「重试」）。覆盖只能是「保留我的修改」这一个显式动作。
          error={noticeError}
          actions={noticeActions()}
          lines={!lockedOut && failure && configErrorCode(failure.error) === 'version_anchors_unresolved' ? unresolvedLines(failure.error, language) : undefined}
        />
      ) : null}
    </AppDialog>
  );
}

/* ========== 对比 ========== */

/** 下拉项里的状态短标签：表外的状态原样显示状态值（查表只认自有键，写法同 StatusTag）。 */
function statusLabel(labels: Record<string, string>, status: VersionStatus): string {
  return Object.prototype.hasOwnProperty.call(labels, status) ? labels[status] : status;
}

export interface CompareDialogProps {
  projectId: string;
  open: boolean;
  /** 全部状态的版本（含归档），服务端按创建时间降序。 */
  versions: Version[];
  currentId: string | null;
  onClose: () => void;
}

const NO_COMPARE_ROWS: ReturnType<typeof compareVersions> = [];

/**
 * 锚点级对比：起始 / 目标两个下拉 + 表「仓库 · 起始 · 目标 · 差异」；没有调换按钮，重选两个下拉即可。
 * 两份锚点在前端对齐（compareVersions），行与合计、展开区由 CompareDetails 按对齐的结果渲染并取数，
 * 表下面的差异说明也在它里面（这一对取到了变更才出）。差异说明的「复制」经 copyText 交回去，反馈落在页脚。
 */
export function CompareDialog({ projectId, open, versions, currentId, onClose }: CompareDialogProps) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  const t = copy.compare;
  const status = shellCopy(language).versionStatus;
  const [pair, setPair] = useState<{ fromId: string; toId: string } | null>(null);
  const uid = useId();
  const { notice, copyText } = useCopyNotice(open);
  useOncePerOpen(open, () => setPair(defaultComparePair(versions, currentId)));

  const from = versions.find((item) => item.id === pair?.fromId) ?? null;
  const to = versions.find((item) => item.id === pair?.toId) ?? null;
  const sameVersion = !from || !to || from.id === to.id;
  const rows = sameVersion ? NO_COMPARE_ROWS : compareVersions(from, to);

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={t.title}
      size="lg"
      className="versions-dialog"
      footer={
        <>
          {/* 差异说明的「复制」的反馈在页脚左侧（弹窗内可见，WHTEST-570）；关闭仍靠右。 */}
          <div className="versions-footer-start">
            <CopyNotice notice={notice} />
          </div>
          <Button htmlType="button" className="btn" onClick={onClose}>
            {shellCopy(language).close}
          </Button>
        </>
      }
    >
      <div className="versions-compare-picks">
        <div className="field">
          <label className="field-label" htmlFor={`${uid}-from`}>
            {t.from}
          </label>
            <Select
              id={`${uid}-from`}
              data-autofocus
              value={pair?.fromId ?? ''}
              onChange={(value) => setPair((prev) => ({ fromId: value, toId: prev?.toId ?? '' }))}
            >
              {versions.map((item) => (
                <Select.Option key={item.id} value={item.id}>
                  {`${item.name} · ${statusLabel(status, item.status)}`}
                </Select.Option>
              ))}
            </Select>
        </div>
        <div className="field">
          <label className="field-label" htmlFor={`${uid}-to`}>
            {t.to}
          </label>
            <Select
              id={`${uid}-to`}
              value={pair?.toId ?? ''}
              onChange={(value) => setPair((prev) => ({ fromId: prev?.fromId ?? '', toId: value }))}
            >
              {versions.map((item) => (
                <Select.Option key={item.id} value={item.id}>
                  {`${item.name} · ${statusLabel(status, item.status)}`}
                </Select.Option>
              ))}
            </Select>
        </div>
      </div>
      {sameVersion ? (
        <div className="versions-fact">{t.pickTwo}</div>
      ) : rows.length === 0 ? (
        <div className="versions-fact">{t.bothEmpty}</div>
      ) : (
        // 取数的那一块按「版本对 + 各行的范围」作 key：换了一对版本、或锚点随同步前移换了范围就整块重挂（展开状态从头来，
        // 旧请求的迟到回包落在已卸载的实例上被丢弃），不会把上一对的合计与展开内容显示在这一对下面。
        <CompareDetails
          key={`${from.id}\u0000${to.id}\u0000${compareRangeKey(rows)}`}
          projectId={projectId}
          baseId={from.id}
          targetId={to.id}
          rows={rows}
          copyText={copyText}
        />
      )}
    </AppDialog>
  );
}
