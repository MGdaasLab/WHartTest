/*
 * ImportCaseTree（t-1285，从 AiGenerateDialog「从『测试用例』导入」页签抽出共用）：
 * 文档 → 模块 → 用例叶的树形勾选清单（buildImportTree 分组口径）。
 * - 选中集合、搜索过滤（调用方传入已按关键词过滤的 items）与勾选回调都由调用方持有；
 * - 组级勾选级联组内全部叶（antd checkable），受控勾选只放叶 key（case:<id>），
 *   组行的全选 / 半选态由 antd 级联推导；树外的历史选择不因勾选丢失（清单重建防御）；
 * - 默认全收起（t-1315）：顶层组行可见、子树收起；组件内记用户显式展开的组，
 *   卸载 / 重新打开按默认收起重新开始；
 * - 清单为空 / 加载中由调用方给 emptyText 提示。
 */
import { useMemo, useState } from 'react';
import type { TreeProps } from 'antd';
import { Folder, FolderOpen } from 'lucide-react';
import { AppIcon, AppTree } from '../../../components';
import type { InteropItem } from '../../../types';
import { buildImportTree, importTreeDocCount, type ImportTreeFallbackLabels, type ImportTreeNameMaps } from './shared';

type ImportTreeNode = NonNullable<TreeProps['treeData']>[number];

interface Props {
  /** 已按调用方搜索词过滤的清单条目。 */
  items: InteropItem[];
  /** 兜底分组名（「未关联文档」/「未分配」）。 */
  labels: ImportTreeFallbackLabels;
  /** 目录名映射（可选）：快照缺文档 / 模块名时按需求目录的当前名称兜底，缺省回退 id。 */
  names?: ImportTreeNameMaps;
  /** 受控选中的用例 id 集合（顺序由调用方语义决定，这里只做集合勾选）。 */
  selectedIds: string[];
  onSelectedIdsChange: (ids: string[]) => void;
  /** 清单为空 / 加载中的提示文案。 */
  emptyText: string;
  /** 全部版本范围下的叶子版本标签（''=不显示，版本范围挑选口径）：条目所属项目版本的展示名。 */
  versionLabel?: (item: InteropItem) => string;
}

export function ImportCaseTree({ items, labels, names, selectedIds, onSelectedIdsChange, emptyText, versionLabel }: Props) {
  const importTree = useMemo(() => buildImportTree(items, labels, names), [items, labels, names]);
  // 默认收起（t-1315）：只有用户显式展开过的组保持展开；组行卸载 / 重建后重新收起。
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(() => new Set());
  const importParentKeys = useMemo(
    () => importTree.flatMap((doc) => [doc.key, ...doc.modules.map((mod) => mod.key)]),
    [importTree],
  );
  const importExpandedKeys = useMemo(
    () => importParentKeys.filter((key) => expandedGroups.has(key)),
    [importParentKeys, expandedGroups],
  );
  const importOpen = useMemo(() => new Set(importExpandedKeys), [importExpandedKeys]);
  const loadedIdSet = useMemo(() => new Set(items.map((it) => String(it.id))), [items]);
  // 树的受控勾选只放叶 key（case:<id>）：组行的全选 / 半选态由 antd 级联推导，不自绘。
  const checkedKeys = selectedIds.filter((id) => loadedIdSet.has(id)).map((id) => 'case:' + id);
  const handleCheck: TreeProps['onCheck'] = (checked) => {
    const keys = (Array.isArray(checked) ? checked : checked.checked).map(String);
    // 树外的历史选择不因本次勾选丢失（防御：清单重建后仍可能残留）；Set 收集去重，
    // 全选数千条时 onCheck 一次性带回全部勾选 key，逐个 includes 的 O(n²) 在大清单下不可接受。
    const nextSet = new Set<string>();
    for (const id of selectedIds) {
      if (!loadedIdSet.has(id)) nextSet.add(id);
    }
    for (const key of keys) {
      if (key.startsWith('case:')) nextSet.add(key.slice('case:'.length));
    }
    onSelectedIdsChange([...nextSet]);
  };
  const handleExpand: TreeProps['onExpand'] = (keys) => {
    setExpandedGroups(new Set(keys.map(String)));
  };
  const treeData = useMemo<ImportTreeNode[]>(() => importTree.map((doc) => {
    const count = importTreeDocCount(doc);
    return {
      key: doc.key,
      icon: <AppIcon icon={importOpen.has(doc.key) ? FolderOpen : Folder} size={14} />,
      title: (
        <span className="ua-cases-mod">
          <span className="ua-cases-mod-name ua-ellipsis" title={doc.documentName}>{doc.documentName}</span>
          <span className="ua-cases-mod-count" aria-label={doc.documentName + ': ' + count}>{count}</span>
        </span>
      ),
      children: [
        ...doc.modules.map((mod) => ({
          key: mod.key,
          icon: <AppIcon icon={importOpen.has(mod.key) ? FolderOpen : Folder} size={14} />,
          title: (
            <span className="ua-cases-mod">
              <span className="ua-cases-mod-name ua-ellipsis" title={mod.moduleName}>{mod.moduleName}</span>
              <span className="ua-cases-mod-count" aria-label={mod.moduleName + ': ' + mod.items.length}>{mod.items.length}</span>
            </span>
          ),
          children: mod.items.map((item) => importLeafNode(item, versionLabel)),
        })),
        // 兜底文档组（「未关联文档」）的条目直挂组下，无模块层。
        ...doc.items.map((item) => importLeafNode(item, versionLabel)),
      ],
    };
  }), [importTree, importOpen, versionLabel]);

  if (!importTree.length) return <span className="ua-cases-muted">{emptyText}</span>;
  return (
    <AppTree
      className="ua-cases-tree ua-cases-import-tree"
      treeData={treeData}
      checkable
      selectable={false}
      checkedKeys={checkedKeys}
      onCheck={handleCheck}
      expandedKeys={importExpandedKeys}
      onExpand={handleExpand}
      showLine={false}
      motion={false}
      style={{ background: 'transparent' }}
    />
  );
}

/** 树叶节点：编号（等宽小字）+ 标题 + 全部版本范围下的版本标签；勾选统一走树的 onCheck，
 * 这里不带自绘复选框。 */
function importLeafNode(item: InteropItem, versionLabel?: (item: InteropItem) => string): ImportTreeNode {
  const versionTag = versionLabel ? versionLabel(item) : '';
  return {
    key: 'case:' + String(item.id),
    title: (
      <span className="ua-cases-mod">
        <span className="ua-cases-import-code">{itemDisplayCode(item)}</span>
        <span className="ua-ellipsis">{itemDisplayName(item)}</span>
        {versionTag ? <span className="ua-cases-version" title={versionTag}>{versionTag}</span> : null}
      </span>
    ),
  };
}

function itemDisplayCode(item: InteropItem): string {
  return String(item.code ?? '');
}

function itemDisplayName(item: InteropItem): string {
  return String(item.name ?? item.title ?? item.code ?? item.id ?? '');
}
