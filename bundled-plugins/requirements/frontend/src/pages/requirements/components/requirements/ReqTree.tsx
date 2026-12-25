import {
  CheckCircle2,
  EllipsisVertical,
  FileText,
  Folder,
  Loader2,
  Pencil,
  Sparkles,
  Trash2,
} from 'lucide-react';
import { useMemo, type ReactNode } from 'react';
import { Button, Dropdown, type MenuProps, type TreeProps } from 'antd';
import { AppIcon, AppTree } from '../../../../components';
import { EmptyData } from '../../../../components/empty';
import type { Copy } from '../../../../i18n';
import type { RequirementDocument } from '../../../../types';
import { splitHandoffIdOf, visibleModulesOf, type SplitRunEntry } from './shared';

export interface ReqTreeProps {
  docs: RequirementDocument[];
  filterDocId: string;
  filterModuleId: string;
  /** 所选文档修订版（t-1120）：空串 = 「全部文档版本」并集；选中 = 该修订版当时可见集合。 */
  docVersionId?: string;
  expanded: Set<string>;
  reviewRunningIds: Set<string>;
  splitRuns: Map<string, SplitRunEntry>;
  copy: Copy;
  onSelectAll: () => void;
  onSelectDoc: (docId: string) => void;
  onSelectModule: (docId: string, moduleId: string) => void;
  onToggleExpand: (docId: string) => void;
  onViewDoc: (docId: string) => void;
  onReviewDoc: (docId: string) => void;
  onSplitDoc: (docId: string) => void;
  onSplitModule: (docId: string, moduleId: string) => void;
  onEditModule: (docId: string, moduleId: string) => void;
  onDeleteModule: (docId: string, moduleId: string) => void;
  onOpenSplitChat: (docId: string) => void;
}

interface ReqTreeDataNode {
  key: string;
  title: ReactNode;
  searchText?: string;
  children?: ReqTreeDataNode[];
}

/**
 * 左侧文档 / 模块树：全部需求 + 文档行（视图 / 评审 / 拆分 / 进行中状态）+ 模块行（拆分 / 编辑 / 删除）。
 * WHTEST-1731：树行不再展示计数徽标（全部需求 / 文档行需求数与模块行功能点数均已移除）；数据字段不动。
 */
export function ReqTree({
  docs,
  filterDocId,
  filterModuleId,
  docVersionId,
  expanded,
  reviewRunningIds,
  splitRuns,
  copy,
  onSelectAll,
  onSelectDoc,
  onSelectModule,
  onToggleExpand,
  onViewDoc,
  onReviewDoc,
  onSplitDoc,
  onSplitModule,
  onEditModule,
  onDeleteModule,
  onOpenSplitChat,
}: ReqTreeProps) {
  const activeAll = !filterDocId && !filterModuleId;

  const runningIcon = (label: string) => <Loader2 size={13} className="tree-spin" aria-label={label} />;

  const moreButton = (items: MenuProps['items']) => (
    <Dropdown
      trigger={['click']}
      menu={{
        items,
        onClick: ({ domEvent }) => domEvent.stopPropagation(),
      }}
    >
      <Button
        type="text"
        className="req-tree-icon-btn"
        title={copy.moreActions}
        aria-label={copy.moreActions}
        icon={<AppIcon icon={EllipsisVertical} size={14} />}
        onClick={(event) => event.stopPropagation()}
      />
    </Dropdown>
  );

  const treeData = useMemo<ReqTreeDataNode[]>(() => {
    const nodes: ReqTreeDataNode[] = [
      {
        key: '__all__',
        title: (
          <span className="req-tree-row">
            <span className="req-tree-anchor">
              <AppIcon icon={Folder} size={14} />
              <span className="req-tree-label">{copy.allReqs}</span>
            </span>
          </span>
        ),
        searchText: copy.allReqs,
      },
    ];

    for (const doc of docs) {
      const isDocReviewing = reviewRunningIds.has(doc.id);
      const docReviewed = doc.reviewStatus === 'approved' || doc.reviewStatus === 'pending_confirm' || doc.reviewStatus === 'rejected';
      const splitEntry = splitRuns.get(doc.id);
      const isSplitRunning = Boolean(splitEntry);
      const splitHandoffId = Boolean(splitHandoffIdOf(splitEntry));
      // 模块树版本联动（t-1120）：按所选修订版过滤；「全部文档版本」显示并集（含已删除）。
      const modules = visibleModulesOf(doc, docVersionId || '');
      const docTitle = doc.name + (doc.currentVersion ? ' (' + doc.currentVersion + ')' : '');

      nodes.push({
        key: 'doc:' + doc.id,
        searchText: docTitle,
        title: (
          <span className="req-tree-row">
            <span className="req-tree-label" title={docTitle}>{doc.name}</span>
            <span className="req-tree-side">
              <span className="req-tree-actions">
                {moreButton([
                  {
                    key: 'view-doc',
                    icon: <FileText size={13} aria-hidden="true" />,
                    label: copy.actionView,
                    onClick: () => onViewDoc(doc.id),
                  },
                  {
                    key: 'review-doc',
                    icon: isDocReviewing
                      ? runningIcon(copy.docStatusLabels.reviewing)
                      : <CheckCircle2 size={13} aria-hidden="true" />,
                    label: isDocReviewing
                      ? copy.docStatusLabels.reviewing
                      : docReviewed
                        ? copy.actionReviewReport
                        : copy.treeActionReview,
                    onClick: () => onReviewDoc(doc.id),
                  },
                  isSplitRunning ? (
                    splitHandoffId ? {
                      key: 'open-split-chat',
                      icon: runningIcon(copy.docSplitRunningLabel),
                      label: copy.splitHandoffOpenChatTitle,
                      onClick: () => onOpenSplitChat(doc.id),
                    } : {
                      key: 'split-running',
                      icon: runningIcon(copy.docSplitRunningLabel),
                      label: copy.docSplitRunningLabel,
                      title: copy.splitHandoffNotFromPage,
                      disabled: true,
                    }
                  ) : {
                    key: 'split-doc',
                    icon: <Sparkles size={13} aria-hidden="true" />,
                    label: copy.treeActionSplit,
                    onClick: () => onSplitDoc(doc.id),
                  },
                ])}
              </span>
            </span>
          </span>
        ),
        children: modules.map((mod) => {
          // 升版对账打「已删除」的模块（t-1120）：名称划线 + 灰色「已删除」徽标
          // （对齐需求点 changeTag=deleted 的弱化样式）；行内拆分 / 编辑 / 删除操作
          // 只对活跃模块开放，历史模块的存量需求不受影响、仍可点选查看。
          const modDeleted = Boolean(mod.deleted);
          const moduleTitle = modDeleted ? mod.name + ' · ' + (copy.changeTags as Record<string, string>).deleted : mod.name;
          return {
            key: 'mod:' + doc.id + ':' + mod.id,
            searchText: moduleTitle,
            title: (
              <span className={'req-tree-row req-tree-row--module' + (modDeleted ? ' req-tree-row--deleted' : '')}>
                <span className="req-tree-label" title={moduleTitle}>{mod.name}</span>
                <span className="req-tree-side">
                  <span className="req-tree-actions">
                    {!modDeleted && moreButton([
                      {
                        key: 'split-module',
                        icon: <Sparkles size={13} aria-hidden="true" />,
                        label: copy.treeActionSplitMod,
                        onClick: () => onSplitModule(doc.id, mod.id),
                      },
                      {
                        key: 'edit-module',
                        icon: <Pencil size={13} aria-hidden="true" />,
                        label: copy.actionEdit,
                        onClick: () => onEditModule(doc.id, mod.id),
                      },
                      {
                        key: 'delete-module',
                        icon: <Trash2 size={13} aria-hidden="true" />,
                        label: copy.actionDelete,
                        danger: true,
                        onClick: () => onDeleteModule(doc.id, mod.id),
                      },
                    ])}
                  </span>
                  {modDeleted ? (
                    <span className="tag tag--deleted">{(copy.changeTags as Record<string, string>).deleted}</span>
                  ) : null}
                </span>
              </span>
            ),
          };
        }),
      });
    }

    return nodes;
  }, [
    copy,
    docs,
    docVersionId,
    onOpenSplitChat,
    onReviewDoc,
    onSplitDoc,
    onSplitModule,
    onEditModule,
    onDeleteModule,
    onViewDoc,
    reviewRunningIds,
    splitRuns,
  ]);

  const expandedKeys = useMemo(
    () => docs.filter((doc) => expanded.has(doc.id)).map((doc) => 'doc:' + doc.id),
    [docs, expanded],
  );

  const selectedKeys = activeAll
    ? ['__all__']
    : filterModuleId
      ? ['mod:' + filterDocId + ':' + filterModuleId]
      : ['doc:' + filterDocId];

  // 点击标题也作为展开 / 收起热区（对齐测试用例树）；行内操作按钮已 stopPropagation。
  const handleSelect: TreeProps['onSelect'] = (_keys, info) => {
    const key = String(info?.node?.key ?? _keys[0] ?? '');
    if (!key || key === '__all__') {
      onSelectAll();
      return;
    }
    if (key.startsWith('doc:')) {
      const docId = key.slice(4);
      onToggleExpand(docId);
      onSelectDoc(docId);
      return;
    }
    if (key.startsWith('mod:')) {
      const [, docId, moduleId] = key.split(':');
      onSelectModule(docId, moduleId);
    }
  };

  const handleExpand: TreeProps['onExpand'] = (keys) => {
    const openKeys = new Set(keys.map(String));
    for (const doc of docs) {
      const key = 'doc:' + doc.id;
      if (openKeys.has(key) !== expanded.has(doc.id)) onToggleExpand(doc.id);
    }
  };

  if (!docs.length) {
    return <EmptyData module="requirements" variant="plain" title={copy.cardEmpty} description="" />;
  }

  return (
    <div role="navigation" aria-label={copy.docsLabel}>
      <AppTree
        className="app-tree"
        showSearch
        searchPlaceholder={copy.treeSearchPlaceholder}
        treeData={treeData}
        selectedKeys={selectedKeys}
        multiple={false}
        expandedKeys={expandedKeys}
        onExpand={handleExpand}
        onSelect={handleSelect}
        showLine={false}
        motion={false}
        style={{ background: 'transparent' }}
      />
    </div>
  );
}
