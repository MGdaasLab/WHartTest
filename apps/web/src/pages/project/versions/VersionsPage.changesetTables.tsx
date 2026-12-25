/**
 * 变更集的提交表与文件表：对比详情的展开区（VersionsPage.compareDetails.tsx，单个仓库——行首就是仓库名）用它。
 * 各给一个限高的滚动区：服务端上限 2000 / 10000 条，整张表摊开在弹窗里没法看。
 * 列头与文件状态的文案在 VersionsPage.copy.ts 的 changeset 一节；表外的文件状态原样显示状态值，查表只认自有键。
 */
import { useTheme } from '../../../host/ThemeProvider';
import { formatOperationTs } from '../../security/OperationLogs.api';
import { ownValue } from '../shared/configLookup';
import { epochIso } from '../shared/epoch';
import type { ChangesetCommit, ChangesetFile } from '../shared/types';
import { versionsCopy } from './VersionsPage.copy';
import { shortSha } from './VersionsPage.parts';
import { Tag, type TableProps } from 'antd';
import { AppTable as Table, numberSorter, textSorter } from "../../../components/table";

const FILE_STATUS_TAG: Record<string, string> = {
  added: 'status status--success',
  modified: 'status status--accent',
  deleted: 'status status--danger',
};
const FILE_STATUS_COLOR: Record<string, 'success' | 'processing' | 'error'> = {
  added: 'success',
  modified: 'processing',
  deleted: 'error',
};

function FileStatusTag({ status, labels }: { status: string; labels: Readonly<Record<string, string>> }) {
  return (
    <Tag color={ownValue(FILE_STATUS_COLOR, status) ?? 'default'} className={ownValue(FILE_STATUS_TAG, status) ?? 'status status--default'}>{ownValue(labels, status) ?? status}</Tag>
  );
}

export interface ChangesetCommitsTableProps {
  commits: readonly ChangesetCommit[];
}

/** 提交表：短 SHA · 标题、作者（title 是邮箱）、作者时间；`authorTime` 是 epoch 秒（服务端原样给 Git 对象里的时间戳）。 */
export function ChangesetCommitsTable({ commits }: ChangesetCommitsTableProps) {
  const { language, dateFormat } = useTheme();
  const { commitColumns } = versionsCopy(language).changeset;
  const columns: TableProps<ChangesetCommit>['columns'] = [
    {
      title: commitColumns.commit,
      key: 'commit',
      className: 'versions-changes-wide',
      onCell: (commit) => ({ title: commit.summary }),
      sorter: textSorter<ChangesetCommit>((commit) => commit.summary),
      render: (_, commit) => (
        <>
          <span className="pc-mono versions-changes-sha" title={commit.sha}>
            {shortSha(commit.sha)}
          </span>
          {' '}
          {commit.summary}
        </>
      ),
    },
    {
      title: commitColumns.author,
      key: 'author',
      className: 'versions-cell-repo',
      onCell: (commit) => ({ title: commit.authorEmail }),
      sorter: textSorter<ChangesetCommit>((commit) => commit.authorName),
      render: (_, commit) => commit.authorName,
    },
    {
      title: commitColumns.time,
      key: 'time',
      className: 'versions-time',
      sorter: numberSorter<ChangesetCommit>((commit) => commit.authorTime),
      render: (_, commit) => formatOperationTs(epochIso(commit.authorTime), dateFormat),
    },
  ];

  return (
    <div className="table-wrap versions-changes-wrap">
      <Table<ChangesetCommit>
        className="pc-anchor-table versions-changes-table versions-commits-table"
        rowKey={(commit) => `${commit.repoId}:${commit.sha}`}
        columns={columns}
        dataSource={[...commits]}
        pagination={false}
        tableLayout="fixed"
        scroll={{ x: 620, y: 320 }}
      />
    </div>
  );
}

export interface ChangesetFilesTableProps {
  files: readonly ChangesetFile[];
}

/** 文件表：路径（等宽，全值在 title）、变更状态。 */
export function ChangesetFilesTable({ files }: ChangesetFilesTableProps) {
  const { language } = useTheme();
  const { fileColumns, fileStatus } = versionsCopy(language).changeset;
  const columns: TableProps<ChangesetFile>['columns'] = [
    {
      title: fileColumns.path,
      key: 'path',
      className: 'versions-changes-wide',
      onCell: (file) => ({ title: file.path }),
      sorter: textSorter<ChangesetFile>((file) => file.path),
      render: (_, file) => <span className="pc-mono">{file.path}</span>,
    },
    {
      title: fileColumns.status,
      key: 'status',
      sorter: textSorter<ChangesetFile>((file) => fileStatus[file.status]),
      render: (_, file) => <FileStatusTag status={file.status} labels={fileStatus} />,
    },
  ];

  return (
    <div className="table-wrap versions-changes-wrap">
      <Table<ChangesetFile>
        className="pc-anchor-table versions-changes-table versions-files-table"
        rowKey={(file) => `${file.repoId}:${file.path}`}
        columns={columns}
        dataSource={[...files]}
        pagination={false}
        tableLayout="fixed"
        scroll={{ x: 520, y: 320 }}
      />
    </div>
  );
}
