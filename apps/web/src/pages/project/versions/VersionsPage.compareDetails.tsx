/**
 * 对比详情（对比详情设计稿 §1.4）：起始 / 目标两个版本之间每个仓库的提交与文件，数据是
 * `GET …/versions/{目标}/changeset?base={起始}`（只要 project.view；首次可能现算几十秒，之后命中缓存）。
 * 两个下拉与对齐出来的行在 CompareDialog（VersionsPage.dialogs.tsx）；这里只管取数、合计行、提示与展开区。
 * 对齐、分组与行状态的纯函数在同名的 VersionsPage.compare.ts。
 *
 * - 没有「有范围」的行（两端锚点都在且 sha 不同）就不出网、不出合计行。
 * - 挂载即取一次（不带 refresh）；「重试」重取并带 `&refresh=true`——服务端只对带失败的记录重算。重取期间回到加载态
 *   （重算是整单重取，旧的部分结果先收起，不显示「旧数据 + 新提示」）。
 * - 调用方按「版本对 + 各行的范围」给 key（compareRangeKey）：换了一对版本、或锚点随同步前移换了范围，整块重挂——
 *   展开状态从头来，旧实例上迟到的回包由 effect 的 alive 标志兜住。
 * - 响应里的条目按仓库分给各行（VersionsPage.compare.ts）：「差异」列加载中只有标签，取到后跟「N 提交 · M 文件」
 *   （按反向取到数的仓库标签是「已回退」），没取到的是「未取到」。
 * - 展开区只在取数在途（加载态）或已经取到时才有：没取到的行没有展开按钮——原因与「重试」只在表上方那条提示里，
 *   不在行里再放一遍。展开着的时候结果变成了没取到，展开区自己收起。
 * - 加载提示只出一处：有展开着的行时在展开区里，否则在合计行下面（合计行整块是 role=status，两种情况下读屏器都读得到）。
 * - 部分失败 / 全部失败（unavailable）与截断的提示：与变更集接口的 `failed[]` 说明同一形状。
 * - 表下面是「差异说明」（VersionsPage.changeDocSection.tsx）：这一对取到了变更才挂载，所以第一层重取时它跟着卸载。
 */
import { useEffect, useMemo, useState, type HTMLAttributes, type ReactNode } from 'react';
import type { Language } from '../../../host/i18n';
import { useTheme } from '../../../host/ThemeProvider';
import { projectConfigApi } from '../shared/api';
import { configErrorMessage } from '../shared/configErrors';
import type { Anchor, Changeset, ChangesetFailed } from '../shared/types';
import { changeDocApplicable } from './VersionsPage.changeDoc';
import { ChangeDocSection } from './VersionsPage.changeDocSection';
import { ChangesetCommitsTable, ChangesetFilesTable } from './VersionsPage.changesetTables';
import {
  compareRowExpandable,
  compareRowNote,
  compareRowOpen,
  compareRowResult,
  defaultExpandedRows,
  indexCompareChangeset,
  normalizeChangeset,
  type CompareRow,
  type CompareRowResult,
} from './VersionsPage.compare';
import { versionsCopy } from './VersionsPage.copy';
import { refLabel, shortSha } from './VersionsPage.parts';
import { Button, Tag, type TableProps } from 'antd';
import { AppTable as Table, textSorter } from "../../../components/table";


/** `idle` = 没有可取数的行，不出网。 */
type CompareFetch =
  | { kind: 'idle' }
  | { kind: 'loading' }
  | { kind: 'failed'; error: unknown }
  | { kind: 'loaded'; data: Changeset };

const DIFF_TAG: Record<string, string> = {
  same: 'status status--default',
  changed: 'status status--warning',
  onlyFrom: 'status status--accent',
  onlyTo: 'status status--accent',
  reversed: 'status status--purple',
};
const DIFF_COLOR: Record<string, 'default' | 'warning' | 'processing'> = {
  same: 'default',
  changed: 'warning',
  onlyFrom: 'processing',
  onlyTo: 'processing',
  reversed: 'default',
};

function AnchorCell({ anchor }: { anchor: Anchor | null }) {
  if (!anchor) return <span className="versions-muted">—</span>;
  return (
    <span className="versions-compare-cell" title={`${anchor.repoUrl} ${anchor.ref} ${anchor.sha}`}>
      <span>{refLabel(anchor.ref)}</span>
      <span className="pc-mono">{shortSha(anchor.sha)}</span>
    </span>
  );
}

/** 提示里逐个点名没取到的仓库：「仓库 · 引用：原因」。 */
function failedLines(failed: readonly ChangesetFailed[], language: Language): { key: string; text: string }[] {
  const { failedLine } = versionsCopy(language).compare;
  return failed.map((item, index) => ({
    key: `${item.repoId ?? ''}\u0000${item.ref}\u0000${index}`,
    text: failedLine(
      `${item.repoName} · ${refLabel(item.ref)}`,
      item.error ? configErrorMessage(item.error, language) : '',
    ),
  }));
}

function CompareDiffCell({ row, result }: { row: CompareRow; result: CompareRowResult | null }) {
  const { language } = useTheme();
  const t = versionsCopy(language).compare;
  const reversed = result?.state === 'done' && result.reversed;
  // 「差异」列标签后面的一句（compareRowNote）：取到 → 「N 提交 · M 文件」；没取到 → 「未取到」；
  // 两端都在、提交相同、只有引用不同的行 → 「提交相同」；其余只有标签。
  const noteKind = compareRowNote(row, result);
  const note =
    noteKind?.kind === 'counts' ? (
      <span className="versions-compare-note">{t.counts(noteKind.commits, noteKind.files)}</span>
    ) : noteKind?.kind === 'notFetched' ? (
      <span className="versions-compare-note versions-compare-note--danger">{t.notFetched}</span>
    ) : noteKind?.kind === 'sameCommit' ? (
      <span className="versions-compare-note versions-compare-note--muted">{t.sameCommit}</span>
    ) : null;

  return (
    <span className="versions-compare-diff">
      <Tag color={DIFF_COLOR[reversed ? 'reversed' : row.kind] ?? 'default'} className={DIFF_TAG[reversed ? 'reversed' : row.kind] ?? 'status status--default'}>
        {reversed ? t.reversed : t.diff[row.kind]}
      </Tag>
      {note}
    </span>
  );
}

function CompareRowPanel({ result }: { result: CompareRowResult | null }) {
  const { language } = useTheme();
  const t = versionsCopy(language).compare;

  // 展开区只在取数在途或已经取到时打开（compareRowExpandable）：取到给这个仓库的两张表，否则就是加载态。
  // 没取到的行没有展开区——原因与重试在表上方的提示里。
  const panel: ReactNode =
    result?.state === 'done' ? (
      <>
        {result.reversed ? <div className="versions-muted">{t.reversedNote}</div> : null}
        {result.commits.length ? <ChangesetCommitsTable commits={result.commits} /> : null}
        {result.files.length ? <ChangesetFilesTable files={result.files} /> : null}
        {result.commits.length === 0 && result.files.length === 0 ? (
          <div className="versions-muted">{t.noChanges}</div>
        ) : null}
      </>
    ) : (
      <div className="versions-muted">{t.loading}</div>
    );

  return <div className="versions-compare-panel">{panel}</div>;
}

export interface CompareDetailsProps {
  projectId: string;
  /** 起始版本。 */
  baseId: string;
  /** 目标版本：变更集是「目标相对起始」。 */
  targetId: string;
  /** 两个版本对齐出来的行（compareVersions）。 */
  rows: readonly CompareRow[];
  /** 差异说明的「复制」：反馈显示在对比弹窗的页脚（CompareDialog 的 useCopyNotice）。 */
  copyText: (text: string) => void;
}

export function CompareDetails({ projectId, baseId, targetId, rows, copyText }: CompareDetailsProps) {
  const { language } = useTheme();
  const copy = versionsCopy(language);
  const t = copy.compare;
  /** 有可取数的行才出网、才出合计行。 */
  const active = rows.some((row) => row.ranged);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => defaultExpandedRows(rows));
  /** 0 = 首次加载（不带 refresh）；之后每次「重试」+1，都带 refresh。 */
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState<CompareFetch>({ kind: active ? 'loading' : 'idle' });

  useEffect(() => {
    if (!active) return undefined;
    let alive = true;
    projectConfigApi
      .versionCompareChangeset(projectId, targetId, baseId, attempt > 0)
      .then((raw) => {
        if (alive) setState({ kind: 'loaded', data: normalizeChangeset(raw) });
      })
      .catch((error: unknown) => {
        if (alive) setState({ kind: 'failed', error });
      });
    return () => {
      alive = false;
    };
  }, [projectId, targetId, baseId, active, attempt]);

  const index = useMemo(() => (state.kind === 'loaded' ? indexCompareChangeset(state.data) : null), [state]);
  const data = state.kind === 'loaded' ? state.data : null;
  const loading = active && state.kind === 'loading';
  // 合计只在取到了数（ready）时给数字；全部没取到（unavailable）与加载中 / 失败一样留空。
  const numbers = data !== null && data.status === 'ready' ? data.summary : null;
  const truncated = data !== null && data.status === 'ready' && data.truncated;
  const failures = data !== null && data.failed.length > 0 ? failedLines(data.failed, language) : null;

  const retry = () => {
    setState({ kind: 'loading' });
    setAttempt((value) => value + 1);
  };
  const toggle = (key: string) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (!next.delete(key)) next.add(key);
      return next;
    });
  // 每一行此刻的结论与展开状态都是现算的：结果变成没取到时展开区自己收起（compareRowOpen）。
  const lines = rows.map((row) => {
    const result = index ? compareRowResult(index, row) : null;
    return {
      row,
      result,
      expandable: compareRowExpandable(row, result, loading),
      open: compareRowOpen(row, result, loading, expanded),
    };
  });
  /** 有展开着的行时加载提示只在展开区里出一次，合计行下面留给读屏器一行。 */
  const anyOpen = lines.some((line) => line.open);

  const columns: TableProps<CompareRow>['columns'] = [
    {
      title: t.columns.repo,
      key: 'repo',
      onCell: (row) =>
        ({ title: row.from?.repoUrl ?? row.to?.repoUrl } as HTMLAttributes<HTMLElement>),
      sorter: textSorter<CompareRow>((row) => row.repoName),
      render: (_, row) => row.repoName,
    },
    {
      title: t.columns.from,
      key: 'from',
      sorter: textSorter<CompareRow>((row) =>
        row.from ? `${refLabel(row.from.ref)} ${row.from.sha}` : '',
      ),
      render: (_, row) => <AnchorCell anchor={row.from} />,
    },
    {
      title: t.columns.to,
      key: 'to',
      sorter: textSorter<CompareRow>((row) =>
        row.to ? `${refLabel(row.to.ref)} ${row.to.sha}` : '',
      ),
      render: (_, row) => <AnchorCell anchor={row.to} />,
    },
    {
      title: t.columns.diff,
      key: 'diff',
      sorter: textSorter<CompareRow>((row) => {
        const result = index ? compareRowResult(index, row) : null;
        const reversed = result?.state === 'done' && result.reversed;
        return reversed ? t.reversed : t.diff[row.kind];
      }),
      render: (_, row) => (
        <CompareDiffCell row={row} result={index ? compareRowResult(index, row) : null} />
      ),
    },
  ];

  const retryButton = (
    <Button htmlType="button" className="btn btn-sm" onClick={retry} size="small">
      {copy.retry}
    </Button>
  );
  const stat = (value: number | null) =>
    value === null ? (
      <dd className="versions-compare-stat versions-compare-stat--empty">—</dd>
    ) : (
      <dd className="versions-compare-stat">{value}</dd>
    );

  let hint: ReactNode = null;
  if (state.kind === 'failed') {
    hint = (
      <div className="callout callout--danger pc-dialog-alert versions-callout" role="alert">
        <div className="versions-callout-text">
          <span>{t.loadFailed}</span>
          <div>{configErrorMessage(state.error, language)}</div>
        </div>
        {retryButton}
      </div>
    );
  } else if (data !== null && (data.status === 'unavailable' || failures !== null)) {
    // 全部没取到（unavailable）按 alert；部分失败时合计与取到的行照常显示，按 status。unavailable 时 failed 一定非空
    // （服务端口径）；万一为空也给一句话，不出只有重试的提示。
    const unavailable = data.status === 'unavailable';
    hint = (
      <div className="callout callout--warning pc-dialog-alert versions-callout" role={unavailable ? 'alert' : 'status'}>
        <div className="versions-callout-text">
          <span>{unavailable ? t.unavailable : t.partial(failures?.length ?? 0)}</span>
          {failures ? (
            <ul className="versions-alert-lines">
              {failures.map((line) => (
                <li key={line.key}>{line.text}</li>
              ))}
            </ul>
          ) : null}
        </div>
        {retryButton}
      </div>
    );
  }

  return (
    <>
      {active ? (
        <div className="versions-compare-summary" role="status" aria-busy={loading ? 'true' : undefined}>
          <div className="versions-compare-total-line">
            <span>{t.total}</span>
            <dl className="versions-compare-stats">
              <div>
                <dt>{t.commits}</dt>
                {stat(numbers ? numbers.commits : null)}
              </div>
              <div>
                <dt>{t.files}</dt>
                {stat(numbers ? numbers.files : null)}
              </div>
              <div>
                <dt>{t.contributors}</dt>
                {stat(numbers ? numbers.contributors : null)}
              </div>
            </dl>
          </div>
          {loading ? anyOpen ? (
            <span className="versions-sr">{t.loading}</span>
          ) : (
            <div className="versions-muted">{t.loading}</div>
          ) : null}
        </div>
      ) : null}
      {truncated ? <div className="versions-muted versions-compare-truncated">{t.truncated}</div> : null}
      {hint}
      <div className="table-wrap">
        <Table<CompareRow>
          className="pc-anchor-table versions-compare-table"
          rowKey="key"
          columns={columns}
          dataSource={rows}
          pagination={false}
          tableLayout="fixed"
          scroll={{ x: 760, y: 360 }}
          expandable={{
            rowExpandable: (row) =>
              compareRowExpandable(row, index ? compareRowResult(index, row) : null, loading),
            // 对比入口的切换标识沿用 main 的幽灵按钮（versions-compare-toggle）：静态 e2e 断言、悬停与 aria-expanded
            // 旋转的样式都挂在它上；不用 antd 默认展开图标。
            expandIcon: ({ expanded, expandable: canExpand, onExpand: onExpandRow, record }) =>
              canExpand ? (
                <button
                  type="button"
                  className="btn btn-sm btn-ghost versions-compare-toggle"
                  aria-label={t.expand(record.repoName)}
                  aria-expanded={expanded}
                  onClick={(event) => onExpandRow(record, event)}
                >
                  <svg className="ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                    <path d="M9 6l6 6-6 6" />
                  </svg>
                </button>
              ) : null,
            expandedRowKeys: lines.filter((line) => line.open).map((line) => line.row.key),
            onExpand: (_expanded, row) => toggle(row.key),
            expandedRowRender: (row) => (
              <CompareRowPanel result={index ? compareRowResult(index, row) : null} />
            ),
          }}
        />
      </div>
      {/* 差异说明只在这一对取到了变更时才出（加载中 / 没取到 / 没有变更都不出）。按界面语言作 key：zh / en 各存一份，
          换语言从头取；生成中的那一份落定后服务端照常保存，只是不再落在这里。 */}
      {changeDocApplicable(data) ? (
        <ChangeDocSection key={language} projectId={projectId} baseId={baseId} targetId={targetId} copyText={copyText} />
      ) : null}
    </>
  );
}
