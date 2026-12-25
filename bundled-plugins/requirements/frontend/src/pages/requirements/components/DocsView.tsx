import { useMemo, useState } from 'react';
import { Button, Dropdown, Input, Select, Space, Table, Tag } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import type { MenuProps } from 'antd';
import { Ellipsis, RefreshCw, Trash2 } from 'lucide-react';
import { AppIcon } from '../../../components/icon';
import { EmptyData } from '../../../components/empty';
import { AppPagination, DEFAULT_PAGE_SIZE } from '../../../components/pagination';
import {
  numberSorter,
  sortDirFromTableOrder,
  tableSortOrder,
  textSorter,
  timestampSorter,
  type TableSortDir,
} from '../../../components/table';
import { useHost } from '../../../hooks/useHost';
import type { RequirementDocument } from '../../../types';
import { displayDocStatus, formatSize, formatTime, isDocReviewed, versionScopedDocs } from '../utils/format';

type DocsSortKey =
  | 'doc'
  | 'currentVersion'
  | 'projectVersionName'
  | 'moduleCount'
  | 'requirementCount'
  | 'status'
  | 'uploader'
  | 'updatedAt';

export interface DocsViewProps {
  documents: RequirementDocument[];
  loading: boolean;
  runningReviewIds?: Set<string>;
  splitRunningIds?: Set<string>;
  onOpenViewer: (docId: string, versionId?: string) => void;
  /** 行内「编辑」入口（文档版本号 + 关联项目版本）：按宿主 canWrite 显隐的写入口。 */
  onEdit: (doc: RequirementDocument) => void;
  onUpdateVersion: (docId: string) => void;
  onSplit: (docId: string) => void;
  onReview: (docId: string) => void;
  onDelete: (doc: RequirementDocument) => void;
  onJumpRequirements: (docId: string) => void;
  onImport: () => void;
}

export function DocsView({
  documents,
  loading,
  runningReviewIds,
  splitRunningIds,
  onOpenViewer,
  onEdit,
  onUpdateVersion,
  onSplit,
  onReview,
  onDelete,
  onJumpRequirements,
  onImport,
}: DocsViewProps) {
  const host = useHost();
  const copy = host.t;
  const [keyword, setKeyword] = useState('');
  const [status, setStatus] = useState('');
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [sort, setSort] = useState<{ key: DocsSortKey; dir: TableSortDir } | null>(null);

  // WHTEST-1418：顶栏版本范围收口到文档列表——只看选中版本时，文档列表只显示关联该
  // 项目版本的文档（未关联版本 / 关联其他版本的文档不出现；切回「全部版本」恢复全量）。
  // 需求列表此前已按版本过滤，这里把同口径带齐。
  // J1dwnddM8RmhKzFL：口径为「任一修订版关联该版本」（与后端 list_documents 的 EXISTS
  // 对齐）——只看最新版字段会把仅经旧修订版关联的文档误判成与该版本无关而整行消失。
  const versionScoped = versionScopedDocs(documents, host.scopePref, host.versionId);

  const filtered = useMemo(() => {
    const kw = keyword.trim().toLowerCase();
    return versionScoped.filter((d) => {
      const effectiveStatus = runningReviewIds?.has(d.id) ? 'reviewing' : displayDocStatus(d.reviewStatus);
      if (status && effectiveStatus !== status) return false;
      if (kw) {
        const hay = [d.name, d.docType, d.uploader, d.currentVersion, d.projectVersionName]
          .map((v) => String(v ?? ''))
          .join(' ')
          .toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });
  }, [versionScoped, keyword, status, runningReviewIds]);

  const sorters = useMemo<Record<DocsSortKey, (a: RequirementDocument, b: RequirementDocument) => number>>(() => ({
    doc: textSorter<RequirementDocument>((d) => d.name),
    currentVersion: textSorter<RequirementDocument>((d) => d.currentVersion),
    projectVersionName: textSorter<RequirementDocument>((d) => d.projectVersionName),
    moduleCount: numberSorter<RequirementDocument>((d) => Number(d.moduleCount || 0)),
    requirementCount: numberSorter<RequirementDocument>((d) => Number(d.requirementCount || 0)),
    status: textSorter<RequirementDocument>((d) => {
      const effective = runningReviewIds?.has(d.id) ? 'reviewing' : displayDocStatus(d.reviewStatus);
      return (copy.docStatusLabels as Record<string, string>)[effective] || effective;
    }),
    uploader: textSorter<RequirementDocument>((d) => d.uploader),
    updatedAt: timestampSorter<RequirementDocument>((d) => d.updatedAt),
  }), [copy, runningReviewIds]);

  const sorted = useMemo(() => {
    if (!sort) return filtered;
    const compare = sorters[sort.key];
    const direction = sort.dir === 'desc' ? -1 : 1;
    return [...filtered].sort((a, b) => direction * compare(a, b));
  }, [filtered, sort, sorters]);

  const total = filtered.length;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const currentPage = Math.min(Math.max(1, page), totalPages);
  const items = sorted.slice((currentPage - 1) * pageSize, currentPage * pageSize);

  const statusTag = (statusKey: string, label: string) => {
    const color = statusKey === 'approved' ? 'success' : statusKey === 'reviewing' ? 'processing' : 'default';
    return <Tag color={color}>{label}</Tag>;
  };

  const columns: ColumnsType<RequirementDocument> = [
    {
      title: copy.colDoc,
      key: 'doc',
      sorter: sorters.doc,
      sortOrder: tableSortOrder('doc', sort?.key ?? '', sort?.dir ?? 'asc'),
      render: (_, d) => (
        <div className="doc-name-cell">
          <button
            type="button"
            className="doc-name-title doc-name-link"
            title={d.name}
            onClick={() => onOpenViewer(d.id, String(d.matchedVersionId || '') || undefined)}
          >
            {d.name}
          </button>
          <div className="doc-name-sub">{d.docType} · {formatSize(d.fileSize)}</div>
        </div>
      ),
    },
    {
      title: copy.docVerCol,
      key: 'currentVersion',
      sorter: sorters.currentVersion,
      sortOrder: tableSortOrder('currentVersion', sort?.key ?? '', sort?.dir ?? 'asc'),
      render: (_, d) => (
        <Space size={4} className="mono">
          <span>{d.currentVersion}</span>
          {d.latestVersion && d.latestVersion !== d.currentVersion ? (
            <span className="doc-ver-latest">{copy.docLatestTag(d.latestVersion)}</span>
          ) : null}
        </Space>
      ),
    },
    {
      title: copy.docPvCol,
      key: 'projectVersionName',
      sorter: sorters.projectVersionName,
      sortOrder: tableSortOrder('projectVersionName', sort?.key ?? '', sort?.dir ?? 'asc'),
      render: (_, d) => d.projectVersionName
        ? <span className="tag mono">{d.projectVersionName}</span>
        : <span className="muted-sm">-</span>,
    },
    {
      title: copy.colModules,
      key: 'moduleCount',
      sorter: sorters.moduleCount,
      sortOrder: tableSortOrder('moduleCount', sort?.key ?? '', sort?.dir ?? 'asc'),
      render: (_, d) => Number(d.moduleCount || 0),
    },
    {
      title: copy.colReqs,
      key: 'requirementCount',
      sorter: sorters.requirementCount,
      sortOrder: tableSortOrder('requirementCount', sort?.key ?? '', sort?.dir ?? 'asc'),
      render: (_, d) => (
        <Button
          type="text"
          className="doc-req-count-link"
          title={copy.jumpToDocReqsTitle}
          onClick={(e) => { e.stopPropagation(); onJumpRequirements(d.id); }}
        >
          {Number(d.requirementCount || 0)}
        </Button>
      ),
    },
    {
      title: copy.colStatus,
      key: 'status',
      sorter: sorters.status,
      sortOrder: tableSortOrder('status', sort?.key ?? '', sort?.dir ?? 'asc'),
      render: (_, d) => {
        const effective = runningReviewIds?.has(d.id) ? 'reviewing' : displayDocStatus(d.reviewStatus);
        if (splitRunningIds?.has(d.id) && !runningReviewIds?.has(d.id)) {
          return <Tag color="processing">{copy.docSplitRunningLabel}</Tag>;
        }
        const label = (copy.docStatusLabels as Record<string, string>)[effective] || effective;
        return statusTag(effective, label);
      },
    },
    {
      title: copy.colUploader,
      key: 'uploader',
      sorter: sorters.uploader,
      sortOrder: tableSortOrder('uploader', sort?.key ?? '', sort?.dir ?? 'asc'),
      render: (_, d) => d.uploader || '-',
    },
    {
      title: copy.colUpdated,
      key: 'updatedAt',
      sorter: sorters.updatedAt,
      sortOrder: tableSortOrder('updatedAt', sort?.key ?? '', sort?.dir ?? 'asc'),
      render: (_, d) => <span className="muted-sm">{formatTime(d.updatedAt)}</span>,
    },
    {
      title: copy.colActions,
      key: 'actions',
      className: 'col-doc-actions',
      align: 'center' as const,
      render: (_, d) => (
        <div className="docs-row-actions" onClick={(e) => e.stopPropagation()}>
          {host.canWrite ? (
            <Button type="text" onClick={() => onEdit(d)}>
              {copy.actionEdit}
            </Button>
          ) : null}
          <Button type="text" onClick={() => onSplit(d.id)}>
            {copy.actionSplit}
          </Button>
          <Button type="text" onClick={() => onReview(d.id)}>
            {isDocReviewed(d.reviewStatus) ? copy.actionReviewReport : copy.actionReview}
          </Button>
          <Dropdown
            trigger={['click']}
            placement="bottomRight"
            menu={{
              items: [
                {
                  key: 'update-version',
                  icon: <AppIcon icon={RefreshCw} size={14} />,
                  label: copy.actionUpdateVersion,
                },
                {
                  key: 'delete',
                  icon: <AppIcon icon={Trash2} size={14} />,
                  label: copy.actionDelete,
                  danger: true,
                },
              ] satisfies MenuProps['items'],
              onClick: ({ key }) => {
                if (key === 'update-version') onUpdateVersion(d.id);
                if (key === 'delete') onDelete(d);
              },
            }}
          >
            <Button
              type="text"
              icon={<AppIcon icon={Ellipsis} size={14} />}
              title={copy.moreActions}
              aria-label={copy.moreActions}
              aria-haspopup="menu"
            />
          </Dropdown>
        </div>
      ),
    },
  ];

  return (
    <div className="req-view-list">
      <div className="req-toolbar">
        <div className="req-toolbar-left">
          <Input
            allowClear
            placeholder={copy.docSearchPlaceholder}
            value={keyword}
            onChange={(e) => { setKeyword(e.target.value); setPage(1); }}
            style={{ width: 220 }}
          />
          <Select
            value={status}
            onChange={(v) => { setStatus(v); setPage(1); }}
            aria-label={copy.ariaDocStatusFilter}
            style={{ width: 160 }}
            options={[
              { value: '', label: copy.docStatusAll },
              { value: 'unreviewed', label: copy.docStatusLabels.unreviewed },
              { value: 'reviewing', label: copy.docStatusLabels.reviewing },
              { value: 'approved', label: copy.docStatusLabels.approved },
            ]}
          />
        </div>
        <div className="req-toolbar-right">
          <span className="req-total-label">{copy.totalDocs(total)}</span>
        </div>
      </div>
      <div className="req-table-wrap">
        {total === 0 && !loading ? (
          <EmptyData
            variant="plain"
            module="requirements"
            title={keyword || status ? copy.docsFilteredEmptyTitle : copy.docsEmptyTitle}
            description={keyword || status ? copy.docsFilteredEmptyDesc : copy.docsEmptyDesc}
          >
            {keyword || status ? (
              <Button onClick={() => { setKeyword(''); setStatus(''); setPage(1); }}>{copy.clearFilters}</Button>
            ) : (
              <Button type="primary" onClick={onImport}>{copy.importDoc}</Button>
            )}
          </EmptyData>
        ) : (
          <Table<RequirementDocument>
            rowKey="id"
            loading={loading}
            columns={columns}
            dataSource={items}
            pagination={false}
            size="middle"
            onChange={(_, __, sorter) => {
              const single = Array.isArray(sorter) ? sorter[0] : sorter;
              const dir = sortDirFromTableOrder(single?.order);
              const key = single?.columnKey ? String(single.columnKey) as DocsSortKey : '';
              setSort(dir && key ? { key, dir } : null);
            }}
          />
        )}
      </div>
      <div className="req-pager">
        <div className="pager-controls">
          <AppPagination
            current={currentPage}
            pageSize={pageSize}
            total={total}
            showSizeChanger
            onChange={(nextPage, nextPageSize) => {
              if (nextPageSize !== pageSize) {
                setPageSize(nextPageSize);
                setPage(1);
              } else {
                setPage(nextPage);
              }
            }}
          />
        </div>
      </div>
    </div>
  );
}
