/**
 * 密钥表：密钥（名称 + 描述副行）· 类型 · Origin · 用户名 · 有效期 · 被引用 · 更新 · 操作（设计稿 §8.3）。
 * 两类密文混在同一张表：键值对行在名称副行列出它有哪些键（`host · port · username · password`），令牌专用的四列给「—」。
 * 文案一律取自 SecretsPage.copy.ts；写入口由调用方按 project.secret.manage 能力位决定是否传入。
 */
import { useTheme } from '../../../host/ThemeProvider';
import { projectPath } from '../../../projectRouteMeta';
import { navigate } from '../../../router';
import { formatOperationTs } from '../../security/OperationLogs.api';
import type { Secret, TokenSecret } from '../shared/types';
import { secretsCopy } from './SecretsPage.copy';
import type { HTMLAttributes } from 'react';
import { Button, Tag, type TableProps } from 'antd';
import { AppTable as Table, numberSorter, textSorter, timestampSorter } from "../../../components/table";


/**
 * `YYYY-MM-DD` 按外观设置的 dateFormat 渲染：有效期是日历日，只取日期 token、不经时区换算
 * （formatOperationTs 是给 ISO 时间戳用的，会把日期当成 UTC 零点再转本地时刻）；其它形状原样返回。
 */
export function formatSecretDate(ymd: string, dateFormat: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(ymd);
  if (!match) return ymd;
  const pattern = dateFormat.replace(/\s*(HH|hh):mm(\s*A)?/g, '').trim() || 'YYYY-MM-DD';
  return pattern.replace(/YYYY/g, match[1]).replace(/MM/g, match[2]).replace(/DD/g, match[3]);
}

function Expiry({ secret, dateFormat }: { secret: TokenSecret; dateFormat: string }) {
  const { language } = useTheme();
  const copy = secretsCopy(language);
  if (!secret.expiresOn) return <span>{copy.expiryNone}</span>;
  return (
    <span className="secrets-expiry">
      <span>{formatSecretDate(secret.expiresOn, dateFormat)}</span>
      {secret.expireState === 'soon' ? (
        <Tag color="warning" className="status status--warning">{copy.expirySoon(secret.daysLeft ?? 0)}</Tag>
      ) : null}
      {secret.expireState === 'expired' ? <Tag color="error" className="status status--danger">{copy.expiryExpired}</Tag> : null}
    </span>
  );
}

function secretColumns({
  copy,
  projectId,
  dateFormat,
  canManage,
  onEdit,
  onDelete,
}: {
  copy: ReturnType<typeof secretsCopy>;
  projectId: string;
  dateFormat: string;
  canManage: boolean;
  onEdit: (secret: Secret) => void;
  onDelete: (secret: Secret) => void;
}): TableProps<Secret>['columns'] {
  return [
    {
      title: copy.table.name,
      key: 'name',
      className: 'secrets-col-name',
      sorter: textSorter<Secret>((secret) => secret.name),
      render: (_, secret) => {
        // 副行：令牌是「无法解密」标签 + 描述；键值对是它的键名清单（解不开时只剩标签）；数据库凭证无副行。
        const detail =
          secret.kind === 'token' ? secret.description : secret.kind === 'kv' ? (secret.keys ?? []).join(' · ') : '';
        return (
          <div className="secrets-cell">
            {/* 名称列会被压缩出省略号（见 SecretsPage.css），全名放在 title 里 */}
            <span className="ellipsis-title" title={secret.name}>
              {secret.name}
            </span>
            {/* 副行：「无法解密」标签在前，描述 / 键名跟在后；都不占名称那一行的宽度。 */}
            {!secret.decryptable || detail ? (
              <span className="secrets-sub">
                {!secret.decryptable ? <Tag color="error" className="status status--danger">{copy.undecryptable}</Tag> : null}
                {detail ? (
                  <span className="ellipsis-sub" title={detail}>
                    {detail}
                  </span>
                ) : null}
              </span>
            ) : null}
          </div>
        );
      },
    },
    {
      title: copy.table.kind,
      key: 'kind',
      className: 'secrets-col-kind',
      sorter: textSorter<Secret>((secret) =>
        secret.kind === 'token' ? copy.kindToken : secret.kind === 'kv' ? copy.kindKv : copy.kindDatabase,
      ),
      render: (_, secret) => {
        const label =
          secret.kind === 'token' ? copy.kindToken : secret.kind === 'kv' ? copy.kindKv : copy.kindDatabase;
        return <Tag color="default" className="status status--default">{label}</Tag>;
      },
    },
    {
      title: copy.table.origin,
      key: 'origin',
      className: 'secrets-col-origin',
      sorter: textSorter<Secret>((secret) => (secret.kind === 'token' ? secret.origin : '')),
      render: (_, secret) =>
        secret.kind === 'token' ? (
          <span className="pc-mono secrets-ellipsis" title={secret.origin}>
            {secret.origin}
          </span>
        ) : (
          <span className="secrets-muted">{copy.none}</span>
        ),
    },
    {
      title: copy.table.username,
      key: 'username',
      className: 'secrets-col-user',
      sorter: textSorter<Secret>((secret) =>
        secret.kind === 'token' || secret.kind === 'database' ? secret.username : '',
      ),
      render: (_, secret) =>
        secret.kind === 'token' && secret.username ? (
          <span className="secrets-ellipsis" title={secret.username}>
            {secret.username}
          </span>
        ) : secret.kind === 'database' && secret.username ? (
          <span className="secrets-ellipsis" title={secret.username}>
            {secret.username}
          </span>
        ) : (
          <span className="secrets-muted">{copy.none}</span>
        ),
    },
    {
      title: copy.table.expiry,
      key: 'expiry',
      className: 'secrets-col-expiry',
      sorter: timestampSorter<Secret>((secret) => (secret.kind === 'token' ? secret.expiresOn : null)),
      render: (_, secret) =>
        secret.kind === 'token' ? <Expiry secret={secret} dateFormat={dateFormat} /> : <span className="secrets-muted">{copy.none}</span>,
    },
    {
      title: copy.table.referencedBy,
      key: 'referencedBy',
      className: 'secrets-col-refs',
      sorter: numberSorter<Secret>((secret) => secret.referencedBy.length),
      render: (_, secret) => {
        if (secret.kind === 'token' && secret.referencedBy.length) {
          return (
            <span className="secrets-refs">
              {secret.referencedBy.map((repo) => (
                <Button
                  key={repo.repoId}
                  htmlType="button"
                  className="pc-chip pc-chip--link"
                  title={repo.repoName}
                  onClick={() => navigate(projectPath(projectId, 'project-repos'))}
                >
                  {repo.repoName}
                </Button>
              ))}
            </span>
          );
        }
        if (secret.kind === 'database' && secret.referencedBy.length) {
          return (
            <span className="secrets-refs">
              {secret.referencedBy.map((envName) => (
                <Button
                  key={envName}
                  htmlType="button"
                  className="pc-chip pc-chip--link"
                  title={envName}
                  onClick={() => navigate(projectPath(projectId, 'project-environments'))}
                >
                  {envName}
                </Button>
              ))}
            </span>
          );
        }
        return <span className="secrets-muted">{copy.none}</span>;
      },
    },
    {
      title: copy.table.updated,
      key: 'updated',
      className: 'secrets-col-updated',
      sorter: timestampSorter<Secret>((secret) => secret.updatedAt),
      render: (_, secret) => {
        const updatedName = secret.updatedByName || secret.updatedBy || copy.none;
        const updatedTime = formatOperationTs(secret.updatedAt, dateFormat);
        return (
          <span className="secrets-updated" title={`${updatedName} · ${updatedTime}`}>
            <span className="secrets-ellipsis">{updatedName}</span>
            <span className="secrets-time">{updatedTime}</span>
          </span>
        );
      },
    },
    ...(canManage
      ? [
          {
            title: copy.table.actions,
            key: 'actions',
            align: 'center' as const,
            className: 'secrets-col-actions',
            render: (_: unknown, secret: Secret) => {
              return (
                <div className="inline-row-actions">
                  {/* 无法解密的令牌 / 数据库凭证同一入口改叫「重新录入」：仍是编辑弹窗，重点是重填值。键值对只能改名或重建，仍叫「编辑」。 */}
                  <Button htmlType="button" className="btn btn-sm btn-ghost" onClick={() => onEdit(secret)} type="text" size="small">
                    {secret.kind !== 'kv' && !secret.decryptable ? copy.reenter : copy.edit}
                  </Button>
                  <Button
                    htmlType="button"
                    className="btn btn-sm btn-ghost secrets-delete"
                    onClick={() => onDelete(secret)}
                    type="text"
                    size="small"
                  >
                    {copy.delete}
                  </Button>
                </div>
              );
            },
          },
        ]
      : []),
  ];
}

export interface SecretsTableProps {
  secrets: Secret[];
  projectId: string;
  /** 有 project.secret.manage：渲染操作列；只读用户看到的是没有写按钮的列表。 */
  canManage: boolean;
  onEdit: (secret: Secret) => void;
  onDelete: (secret: Secret) => void;
}

export function SecretsTable({ secrets, projectId, canManage, onEdit, onDelete }: SecretsTableProps) {
  const { language, dateFormat } = useTheme();
  const copy = secretsCopy(language);
  const columns = secretColumns({ copy, projectId, dateFormat, canManage, onEdit, onDelete });
  return (
    <div className="table-wrap">
      <Table<Secret>
        className="table table--density secrets-table"
        rowKey="id"
        columns={columns}
        dataSource={secrets}
        pagination={false}
        tableLayout="fixed"
        scroll={{ x: 1120, y: '100%' }}
        onRow={(secret) =>
          ({
            'data-secret-id': secret.id,
            'data-kind': secret.kind,
            'data-expire-state': secret.expireState,
          } as HTMLAttributes<HTMLElement>)
        }
      />
    </div>
  );
}
