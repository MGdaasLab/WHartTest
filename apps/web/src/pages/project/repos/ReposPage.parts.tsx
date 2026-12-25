/**
 * 仓库表：仓库（名称 + 地址 + 描述）· 凭据 · 状态 · 操作（编辑 · 解除关联）（设计稿 §8.4）。
 * 同步与 Webhook 都在版本控制页（同步在版本行内，Webhook 在版本详情弹窗的锚点表）；这一页只读展示服务端回写的
 * 同步状态（版本同步与 Webhook 后台同步都会写）：正常 / 异常，异常时带原因。文案一律取自 ReposPage.copy.ts；
 * 写入口由调用方按 project.repo.manage 能力位决定是否传入。
 */
import { useTheme } from '../../../host/ThemeProvider';
import { configErrorMessage } from '../shared/configErrors';
import type { Repo } from '../shared/types';
import { reposCopy } from './ReposPage.copy';
import { repoStatus } from './ReposPage.rows';
import type { HTMLAttributes } from 'react';
import { Button, Tag, type TableProps } from 'antd';
import { AppTable as Table, numberSorter, textSorter } from "../../../components/table";


/**
 * 「状态」列：正常 / 异常；异常时原因独占一行。没有「同步中」的进行态（同步在版本控制页）。
 * 完整内容同时写进单元格的 title：长原因折行时，悬停仍能看到全貌。
 */
function StatusValue({ repo }: { repo: Repo }) {
  const { language } = useTheme();
  const { syncStatus: label } = reposCopy(language);
  const { failed, error } = repoStatus(repo);
  const statusLabel = failed ? label.failed : label.ok;
  const reason = error ? configErrorMessage(error, language) : '';
  return (
    <span className="repos-status">
      <Tag className={failed ? 'status status--danger' : 'status status--success'} color={failed ? 'error' : 'success'}>{statusLabel}</Tag>
      {/* 原因独占一行、不带分隔点：与状态标签并排时会把列撑得过宽，折行后也读不清。 */}
      {reason ? <span className="repos-status-reason">{reason}</span> : null}
    </span>
  );
}

function repoStatusCellAttrs(repo: Repo): HTMLAttributes<HTMLElement> {
  const { language } = useTheme();
  const { syncStatus: label } = reposCopy(language);
  const { failed, error } = repoStatus(repo);
  const statusLabel = failed ? label.failed : label.ok;
  const reason = error ? configErrorMessage(error, language) : '';
  return { title: [statusLabel, reason].filter(Boolean).join(' · ') };
}

export interface ReposTableProps {
  repos: Repo[];
  /** 有 project.repo.manage：渲染操作列；只读用户看到的是没有写按钮的列表。 */
  canManage: boolean;
  onEdit: (repo: Repo) => void;
  onUnlink: (repo: Repo) => void;
}

export function ReposTable({ repos, canManage, onEdit, onUnlink }: ReposTableProps) {
  const { language } = useTheme();
  const labels = reposCopy(language);
  const columns: TableProps<Repo>['columns'] = [
    {
      title: labels.table.repo,
      key: 'repo',
      className: 'repos-col-repo',
      sorter: textSorter<Repo>((repo) => repo.name),
      render: (_, repo) => (
        <div className="repos-cell">
          {/* 名称 / 地址列会被压缩出省略号（见 ReposPage.css），完整值放在 title 里 */}
          <span className="ellipsis-title" title={repo.name}>
            {repo.name}
          </span>
          <span className="ellipsis-sub repos-url" title={repo.url}>
            {repo.url}
          </span>
          {repo.description ? (
            <span className="ellipsis-sub repos-desc" title={repo.description}>
              {repo.description}
            </span>
          ) : null}
        </div>
      ),
    },
    {
      title: labels.table.credential,
      key: 'credential',
      className: 'repos-col-cred',
      sorter: textSorter<Repo>((repo) => repo.credential?.name ?? ''),
      render: (_, repo) =>
        repo.credential ? (
          <span className="pc-chip" title={repo.credential.name}>
            {repo.credential.name}
          </span>
        ) : (
          <span className="repos-muted">{labels.noCredential}</span>
        ),
    },
    {
      title: labels.table.status,
      key: 'status',
      className: 'repos-col-status',
      onCell: repoStatusCellAttrs,
      sorter: numberSorter<Repo>((repo) => (repoStatus(repo).failed ? 1 : 0)),
      render: (_, repo) => <StatusValue repo={repo} />,
    },
    ...(canManage
      ? [
          {
            title: labels.table.actions,
            key: 'actions',
            align: 'center' as const,
            className: 'repos-col-actions',
            render: (_: unknown, repo: Repo) => (
              <div className="inline-row-actions">
                <Button htmlType="button" onClick={() => onEdit(repo)} variant="text" color="primary">
                  {labels.actions.edit}
                </Button>
                {/* 解除关联会一并移除进行中版本里的锚点（先经确认框），按危险操作着色。 */}
                <Button
                  htmlType="button"
                  onClick={() => onUnlink(repo)}
                  variant="text"
                  color="danger"
                >
                  {labels.actions.unlink}
                </Button>
              </div>
            ),
          },
        ]
      : []),
  ];

  return (
    <div className="table-wrap">
      <Table<Repo>
        className="table repos-table"
        rowKey="id"
        columns={columns}
        dataSource={repos}
        pagination={false}
        tableLayout="fixed"
        scroll={{ x: 860, y: '100%' }}
        onRow={(repo) =>
          ({ 'data-repo-id': repo.id, 'data-sync-status': repo.syncStatus } as HTMLAttributes<HTMLElement>)
        }
      />
    </div>
  );
}
