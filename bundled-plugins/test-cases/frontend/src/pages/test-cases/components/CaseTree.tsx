import React, { useEffect, useMemo, useState } from 'react';
import { Button, Dropdown, Tooltip, Typography, type MenuProps, type TreeProps } from 'antd';
import { EllipsisVertical, FolderPlus, LayoutGrid, Pencil, Plus, Trash2 } from 'lucide-react';
import { AppIcon, AppTree, EmptyData } from '../../../components';
import type {
  Language, ModuleFilter, ModuleIndex, ModuleTreeEntry, TreeDocNode, TreeReqNode,
} from '../../../types';
import type { Copy } from '../../../i18n';
import {
  buildModuleDirTree,
  normalizeModulePath,
  splitModuleEntriesByRequirementModules,
  type ModuleDirNode,
} from '../utils/moduleTree';

interface Props {
  tree: TreeDocNode[];
  activeRequirementIds: string[];
  /** Requirement functional module behind the active selection ("" = none): its tree node is
   * highlighted and the list answers "linked requirement of that module OR module field equals
   * it" (WHTEST-2254). */
  activeRequirementModule?: string;
  onRequirementSelect: (reqId: string) => void;
  onGroupSelect: (reqIds: string[]) => void;
  /** A requirement-tree module node was clicked: filter by its requirement ids AND the module
   * name, so cases saved with that module (even without linked requirements) surface here. */
  onRequirementModuleSelect?: (moduleName: string, reqIds: string[]) => void;
  onClearSelect: () => void;
  /** Key of the placeholder (no linked cases) node the list area is showing; drives the selected state. */
  placeholderKey?: string | null;
  onPlaceholderSelect: (node: { key: string; label: string }) => void;
  t: Copy;
  truncated?: boolean;
  /** 未关联需求 module-directory layer (editable); omitted when only requirements are rendered. */
  moduleTree?: ModuleIndex | null;
  activeModuleFilter?: ModuleFilter | null;
  onModuleSelect?: (filter: ModuleFilter | null) => void;
  onModuleCreate?: (parent: string) => void;
  onModuleRename?: (path: string) => void;
  onModuleDelete?: (path: string) => void;
  canWrite?: boolean;
  lang?: Language;
}

interface TreeNode {
  key: string;
  title: React.ReactNode;
  children?: TreeNode[];
  reqIds?: string[];
  path?: string;
  /** Requirement functional module name (module nodes of the requirement tree). */
  moduleName?: string;
}

const ROOT_KEY = '__all__';
const MODULE_GROUP_KEY = '__unlinked__';
const MODULE_UNCLASSIFIED_KEY = '__unclassified__';
const MODULE_DIR_PREFIX = 'dir:';
const dirKey = (path: string) => `${MODULE_DIR_PREFIX}${path}`;

const sameIds = (a: string[], b: string[]) =>
  a.length === b.length && a.every((id, index) => id === b[index]);

/** Requirement rows show the title plus the Requirements plugin's revision tag (新增 accent /
 * 修改 warning) when the requirement point is new or modified in the current document revision;
 * the tooltip explains it (falling back to the generic copy). Deleted requirements never reach
 * the tree — the builder drops both the live revision tag and the notify snapshot mark. */
function requirementTitle(req: TreeReqNode, t: Copy): React.ReactNode {
  const label = req.title || req.requirementId;
  if (req.changeTag === 'new') {
    return (
      <Tooltip title={t.reqChangeNewTip}>
        <span className="tc-req-title">
          <span>{label}</span>
          <span className="tc-req-change-tag tc-req-change-tag--accent" aria-label={t.reqChangeNew}>
            {t.reqChangeNew}
          </span>
        </span>
      </Tooltip>
    );
  }
  if (req.changeTag === 'modified' || req.change === 'changed') {
    const tip = req.changeReason || t.reqChangeChangedTip;
    return (
      <Tooltip title={tip}>
        <span className="tc-req-title tc-req-title--changed">
          <span>{label}</span>
          <span className="tc-req-change-tag tc-req-change-tag--warning" aria-label={t.reqChangeChanged}>
            {t.reqChangeChanged}
          </span>
        </span>
      </Tooltip>
    );
  }
  return label;
}

export function CaseTree({
  tree,
  activeRequirementIds,
  activeRequirementModule = '',
  onRequirementSelect,
  onGroupSelect,
  onRequirementModuleSelect,
  onClearSelect,
  placeholderKey,
  onPlaceholderSelect,
  t,
  truncated,
  moduleTree,
  activeModuleFilter,
  onModuleSelect,
  onModuleCreate,
  onModuleRename,
  onModuleDelete,
  canWrite = false,
  lang = 'zh',
}: Props) {
  const showModuleLayer = Boolean(onModuleSelect);
  // Requirement functional module names drive the directory split (WHTEST-2254): module paths at
  // or below one of them render under that module node in the requirement tree instead of the
  // unlinked group — the editor's module picker already de-duplicates the same way.
  const reqModuleNames = useMemo(
    () =>
      new Set(
        tree.flatMap((doc) =>
          doc.modules.map((mod) => normalizeModulePath(mod.moduleName)),
        ),
      ),
    [tree],
  );
  const moduleSplit = useMemo(
    () =>
      showModuleLayer
        ? splitModuleEntriesByRequirementModules(moduleTree?.modules, reqModuleNames)
        : { attached: new Map<string, ModuleTreeEntry[]>(), rest: moduleTree?.modules || [] },
    [showModuleLayer, moduleTree, reqModuleNames],
  );
  const dirTree = useMemo(
    () => (showModuleLayer ? buildModuleDirTree(moduleSplit.rest, lang) : []),
    [showModuleLayer, moduleSplit, lang],
  );
  const attachedDirTrees = useMemo(() => {
    const trees = new Map<string, ModuleDirNode[]>();
    if (!showModuleLayer) return trees;
    for (const [name, entries] of moduleSplit.attached) {
      const root = buildModuleDirTree(entries, lang);
      // The roots carry the module name itself; only their children belong under the node.
      trees.set(name, root.flatMap((node) => node.children));
    }
    return trees;
  }, [showModuleLayer, moduleSplit, lang]);
  const unclassifiedCount = moduleTree?.unclassified ?? 0;
  const showUnclassified = showModuleLayer
    && (unclassifiedCount > 0 || activeModuleFilter?.kind === 'unclassified');

  const dirMenuItems = useMemo<MenuProps['items']>(
    () => [
      { key: 'new-subdir', icon: <AppIcon icon={FolderPlus} size={14} />, label: t.newSubmodule },
      { key: 'rename', icon: <AppIcon icon={Pencil} size={14} />, label: t.actionRename },
      { key: 'delete', icon: <AppIcon icon={Trash2} size={14} />, label: t.actionDelete, danger: true },
    ],
    [t],
  );

  const handleDirMenu = (path: string, key: string) => {
    if (key === 'new-subdir') onModuleCreate?.(path);
    else if (key === 'rename') onModuleRename?.(path);
    else if (key === 'delete') onModuleDelete?.(path);
  };

  const treeData = useMemo<TreeNode[]>(() => {
    const root: TreeNode = {
      key: ROOT_KEY,
      title: (
        <span className="tc-tree-all-title">
          <AppIcon icon={LayoutGrid} size={14} />
          <span>{t.allCases}</span>
        </span>
      ),
    };
    const nodes = [root];

    const dirTitle = (node: ModuleDirNode): React.ReactNode => (
      <span className="tc-tree-row">
        <span className="tc-tree-name" title={node.path}>
          {node.name}
        </span>
        {canWrite ? (
          <span className="tc-tree-actions">
            <Dropdown
              trigger={['click']}
              menu={{
                items: dirMenuItems,
                onClick: ({ key: menuKey, domEvent }) => {
                  domEvent.stopPropagation();
                  handleDirMenu(node.path, menuKey);
                },
              }}
            >
              <Button
                variant="text"
                color="default"
                className="tc-tree-action"
                icon={<AppIcon icon={EllipsisVertical} size={14} />}
                title={t.moreActions}
                aria-label={`${t.moreActions}: ${node.name}`}
                onClick={(event) => event.stopPropagation()}
              />
            </Dropdown>
          </span>
        ) : null}
      </span>
    );
    const toModuleNode = (node: ModuleDirNode): TreeNode => ({
      key: dirKey(node.path),
      path: node.path,
      title: dirTitle(node),
      children: node.children.length ? node.children.map(toModuleNode) : undefined,
    });

    for (const doc of tree) {
      const docChildren = doc.modules.map((mod): TreeNode => {
        // Directory entries that belong to this module (same root name) render under it, after
        // its requirement points; the group's own directories stay in the unlinked layer.
        const dirChildren = showModuleLayer
          ? (attachedDirTrees.get(normalizeModulePath(mod.moduleName)) || []).map(toModuleNode)
          : [];
        const children: TreeNode[] = [
          ...mod.requirements.map((req): TreeNode => ({
            key: `req:${req.requirementId}`,
            reqIds: [req.requirementId],
            title: requirementTitle(req, t),
          })),
          ...dirChildren,
        ];
        return {
          key: `mod:${doc.documentId}:${mod.moduleId}`,
          title: mod.moduleName,
          reqIds: mod.requirementIds,
          moduleName: mod.moduleName,
          ...(children.length ? { children } : {}),
        };
      });

      nodes.push({
        key: `doc:${doc.documentId}`,
        title: doc.documentName,
        reqIds: doc.requirementIds,
        children: docChildren,
      });
    }

    if (showModuleLayer) {
      const groupChildren: TreeNode[] = dirTree.map(toModuleNode);
      if (showUnclassified) {
        groupChildren.push({
          key: MODULE_UNCLASSIFIED_KEY,
          title: (
            <span className="tc-tree-row">
              <span className="tc-tree-name" title={t.unclassified}>
                {t.unclassified}
              </span>
            </span>
          ),
        });
      }
      nodes.push({
        key: MODULE_GROUP_KEY,
        title: (
          <span className="tc-tree-row">
            <span className="tc-tree-name" title={t.unlinkedRequirements}>
              {t.unlinkedRequirements}
            </span>
            {canWrite ? (
              <span className="tc-tree-actions">
                <Button
                  variant="text"
                  color="default"
                  className="tc-tree-action"
                  icon={<AppIcon icon={Plus} size={14} />}
                  title={t.newModule}
                  aria-label={t.newModule}
                  onClick={(event) => {
                    event.stopPropagation();
                    onModuleCreate?.('');
                  }}
                />
              </span>
            ) : null}
          </span>
        ),
        ...(groupChildren.length ? { children: groupChildren } : {}),
      });
    }
    return nodes;
  }, [
    tree, t, showModuleLayer, dirTree, attachedDirTrees, showUnclassified, canWrite, dirMenuItems,
    onModuleCreate, onModuleRename, onModuleDelete,
  ]);

  const findNode = (nodes: TreeNode[], key: string): TreeNode | null => {
    for (const node of nodes) {
      if (node.key === key) return node;
      const child = node.children ? findNode(node.children, key) : null;
      if (child) return child;
    }
    return null;
  };

  // Everything starts collapsed when entering the page; only keys the user explicitly expanded
  // stay open (new document / module keys also default to collapsed).
  const parentKeys = useMemo(() => {
    const keys: string[] = [];
    const walk = (nodes: TreeNode[]) => {
      for (const node of nodes) {
        if (node.children?.length) {
          keys.push(node.key);
          walk(node.children);
        }
      }
    };
    walk(treeData);
    return keys;
  }, [treeData]);
  const [expandedKeySet, setExpandedKeySet] = useState<Set<string>>(() => new Set());
  const expandedKeys = useMemo(
    () => parentKeys.filter((key) => expandedKeySet.has(key)),
    [parentKeys, expandedKeySet],
  );
  const handleExpand: TreeProps['onExpand'] = (keys) => {
    setExpandedKeySet(new Set(keys.map(String)));
  };

  const [selectedKey, setSelectedKey] = useState<string>('__all__');
  // Reset to "all" only when a filter was cleared externally (version switch etc.). A placeholder
  // selection also runs with empty active ids — resetting there would unselect the clicked node.
  // A module-node selection can likewise hold with no requirement ids (only directory cases
  // under it, WHTEST-2254), so it keeps the selection too.
  useEffect(() => {
    if (!activeRequirementIds.length && !activeRequirementModule && !placeholderKey) {
      setSelectedKey(ROOT_KEY);
    }
  }, [activeRequirementIds, activeRequirementModule, placeholderKey]);

  // antd Tree is single-select: derive ONE highlighted key matching the active filter. Adding every
  // child id as well made clicking a child under a selected group a deselect (keys=[]) that cleared
  // the whole filter — the tree felt unclickable.
  const selectedKeys = useMemo(() => {
    if (activeModuleFilter) {
      if (activeModuleFilter.kind === 'unclassified') {
        return findNode(treeData, MODULE_UNCLASSIFIED_KEY)
          ? [MODULE_UNCLASSIFIED_KEY]
          : [ROOT_KEY];
      }
      const key = dirKey(activeModuleFilter.path);
      return findNode(treeData, key) ? [key] : [ROOT_KEY];
    }
    if (activeRequirementModule) {
      // The module-node selection: highlight the first module whose name matches (the same
      // first-match rule the module picker uses when module names repeat across documents).
      for (const doc of tree) {
        for (const mod of doc.modules) {
          if (normalizeModulePath(mod.moduleName) === normalizeModulePath(activeRequirementModule)) {
            return [`mod:${doc.documentId}:${mod.moduleId}`];
          }
        }
      }
      return [ROOT_KEY];
    }
    if (!activeRequirementIds.length) {
      if (placeholderKey && placeholderKey !== '__all__') {
        const shown = findNode(treeData, placeholderKey);
        // Still in the tree: keep it highlighted; otherwise fall back to "all".
        if (shown) return [placeholderKey];
      }
      return [ROOT_KEY];
    }
    if (selectedKey !== ROOT_KEY) {
      const clicked = findNode(treeData, selectedKey);
      if (clicked?.reqIds && clicked.reqIds.length > 0 && sameIds(clicked.reqIds, activeRequirementIds)) {
        return [selectedKey];
      }
    }
    if (activeRequirementIds.length === 1) {
      const wanted = activeRequirementIds[0];
      const found = tree.some((doc) => doc.modules.some((mod) =>
        mod.requirements.some((req) => req.requirementId === wanted)));
      if (found) return [`req:${wanted}`];
    }
    for (const doc of tree) {
      for (const mod of doc.modules) {
        if (sameIds(mod.requirementIds, activeRequirementIds)) {
          return [`mod:${doc.documentId}:${mod.moduleId}`];
        }
      }
    }
    for (const doc of tree) {
      if (sameIds(doc.requirementIds, activeRequirementIds)) return [`doc:${doc.documentId}`];
    }
    return [];
  }, [activeModuleFilter, activeRequirementIds, activeRequirementModule, tree, treeData, selectedKey, placeholderKey]);

  const handleSelect: TreeProps['onSelect'] = (keys, info) => {
    // Use the clicked node itself rather than the resulting selection: clicking the already
    // selected node deselects it in antd Tree (keys=[]), which must not clear the filter.
    const key = String(info?.node?.key ?? keys[0] ?? '');
    if (!key || key === ROOT_KEY) {
      setSelectedKey(ROOT_KEY);
      onClearSelect();
      return;
    }
    const node = findNode(treeData, key);
    if (!node) return;
    // Clicking a parent title also toggles expand/collapse: the switcher arrow alone was too
    // small a target. antd 6's base Tree has no expandAction (DirectoryTree-only), so drive the
    // controlled expandedKeys here; switcher clicks keep working through onExpand.
    if (node.children?.length) {
      setExpandedKeySet((prev) => {
        const next = new Set(prev);
        if (next.has(key)) next.delete(key);
        else next.add(key);
        return next;
      });
    }
    // The 未关联需求 group is a level header: clicking only expands / collapses its subtree.
    if (key === MODULE_GROUP_KEY) return;
    if (key.startsWith(MODULE_DIR_PREFIX)) {
      onModuleSelect?.({ kind: 'subtree', path: node.path || key.slice(MODULE_DIR_PREFIX.length) });
      return;
    }
    if (key === MODULE_UNCLASSIFIED_KEY) {
      onModuleSelect?.({ kind: 'unclassified' });
      return;
    }
    // A requirement-tree module node: cases reach it through a linked requirement OR through
    // their own module field (WHTEST-2254), so send both halves to the combined filter. Without
    // either half there is nothing to filter and the dedicated empty state shows instead. Callers
    // without the combined callback keep the plain requirement-ids behavior.
    if (key.startsWith('mod:') && node.moduleName !== undefined && onRequirementModuleSelect) {
      const hasAttached = moduleSplit.attached.has(normalizeModulePath(node.moduleName));
      if ((node.reqIds?.length ?? 0) > 0 || hasAttached) {
        setSelectedKey(key);
        onRequirementModuleSelect(node.moduleName, node.reqIds || []);
        return;
      }
    }
    // A document or module from the Requirements catalog that has no linked test case yet: select
    // it and let the list area show its empty state. Swallowing the click instead made the node
    // feel broken — the tree looked clickable but nothing responded.
    if (!node.reqIds || node.reqIds.length === 0) {
      setSelectedKey(key);
      const label = typeof node.title === 'string' ? node.title : key;
      onPlaceholderSelect({ key, label });
      return;
    }
    setSelectedKey(key);
    if (node.reqIds.length === 1) onRequirementSelect(node.reqIds[0]);
    else onGroupSelect(node.reqIds);
  };

  if (!tree.length && !showModuleLayer) {
    return <EmptyData module="test-cases" variant="plain" title={t.treeEmpty} description="" />;
  }

  return (
    <div role="navigation" aria-label={t.treeLabel}>
      <AppTree
        className="app-tree"
        showSearch
        searchPlaceholder={t.treeSearchPlaceholder}
        treeData={treeData}
        selectedKeys={selectedKeys}
        multiple={false}
        expandedKeys={expandedKeys}
        onExpand={handleExpand}
        onSelect={handleSelect}
        showLine={false}
        // No expand/collapse animation: title clicks toggle nodes constantly now, and jsdom
        // never fires the CSS transition that would unmount leaving nodes in tests.
        motion={false}
        style={{ background: 'transparent' }}
      />
      {truncated && (
        <Typography.Text type="secondary" style={{ fontSize: 13, padding: '4px 8px', display: 'block' }}>
          {t.treeTruncated}
        </Typography.Text>
      )}
    </div>
  );
}


