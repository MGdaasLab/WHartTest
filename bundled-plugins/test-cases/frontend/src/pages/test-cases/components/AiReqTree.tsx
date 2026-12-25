import React, { useMemo, useState } from 'react';
import { Tooltip, Typography, type TreeProps } from 'antd';
import { AppTree } from '../../../components';
import type { TreeDocNode, TreeReqNode } from '../../../types';
import type { Copy } from '../../../i18n';

interface Props {
  tree: TreeDocNode[];
  pickedIds: Set<string>;
  /** Set the pick state of the given visible requirement ids (`checked=true` adds, else removes). */
  onToggle: (reqIds: string[], checked: boolean) => void;
  t: Copy;
  /** 全部版本范围下的行版本标签（''=不显示）：该需求点所属项目版本的展示名（版本范围挑选口径）。 */
  versionLabel?: (requirementId: string) => string;
}

interface TreeNodeData {
  key: string;
  title: React.ReactNode;
  children?: TreeNodeData[];
}

const NO_DOCUMENT_KEY = '__no_document__';

const docKeyOf = (doc: TreeDocNode): string =>
  doc.documentId || doc.documentName || NO_DOCUMENT_KEY;

/** The revision tag of a requirement point from Requirements Management: 新增 (accent) or 修改
 * (warning), same tag style as the Requirements plugin. Deleted rows are dropped while building
 * the tree below, so there is no deleted tag here. */
function changeTagOf(req: TreeReqNode, t: Copy): React.ReactNode {
  if (req.changeTag === 'new') {
    return (
      <Tooltip title={t.reqChangeNewTip}>
        <span className="tc-req-change-tag tc-req-change-tag--accent" aria-label={t.reqChangeNew}>
          {t.reqChangeNew}
        </span>
      </Tooltip>
    );
  }
  if (req.changeTag === 'modified') {
    return (
      <Tooltip title={t.reqChangeChangedTip}>
        <span className="tc-req-change-tag tc-req-change-tag--warning" aria-label={t.reqChangeChanged}>
          {t.reqChangeChanged}
        </span>
      </Tooltip>
    );
  }
  return null;
}

/**
 * Requirement rows show the name (the picker drops the code), the revision tag when the
 * requirement point is new or changed in the current document update, the project-version tag
 * in the all-versions scope, and the linked-case count (> 0) pinned to the row's far right edge
 * so counts line up across rows.
 */
function requirementTitle(
  req: TreeReqNode,
  t: Copy,
  versionLabel?: (requirementId: string) => string,
): React.ReactNode {
  const label = versionLabel ? versionLabel(req.requirementId) : '';
  return (
    <span className="tc-req-title tc-req-title--picker">
      <Typography.Text ellipsis style={{ fontSize: 12 }}>
        {req.title || req.requirementId}
      </Typography.Text>
      {label && (
        <Tooltip title={label}>
          <span className="tc-req-version">{label}</span>
        </Tooltip>
      )}
      {changeTagOf(req, t)}
      {req.caseCount > 0 && (
        <Tooltip title={t.reqCaseCountTip(String(req.caseCount))}>
          <span className="tc-req-count" aria-label={t.reqCaseCountTip(String(req.caseCount))}>
            {t.reqCaseCount(String(req.caseCount))}
          </span>
        </Tooltip>
      )}
    </span>
  );
}

/**
 * The AI generation picker as a checkable document → module → requirement tree (the page's
 * navigation tree, turned into a multi-select). Deleted requirements are skipped — generation
 * targets live requirements only, so a module left without any becomes invisible too. Checking
 * a document or module checks its requirement leaves; picking survives keyword searches because
 * only the visible leaves are toggled on each check event.
 */
export function AiReqTree({ tree, pickedIds, onToggle, t, versionLabel }: Props) {
  const { nodes, visibleReqIds } = useMemo(() => {
    const reqIds: string[] = [];
    const docNodes: TreeNodeData[] = [];
    for (const doc of tree) {
      const modNodes: TreeNodeData[] = [];
      for (const mod of doc.modules) {
        const children: TreeNodeData[] = [];
        for (const req of mod.requirements) {
          if (req.change === 'deleted') continue;
          reqIds.push(req.requirementId);
          children.push({
            key: `req:${req.requirementId}`,
            title: requirementTitle(req, t, versionLabel),
          });
        }
        if (!children.length) continue;
        modNodes.push({
          key: `mod:${docKeyOf(doc)}:${mod.moduleId}`,
          title: mod.moduleName,
          children,
        });
      }
      if (!modNodes.length) continue;
      docNodes.push({
        key: `doc:${docKeyOf(doc)}`,
        title: doc.documentName,
        children: modNodes,
      });
    }
    return { nodes: docNodes, visibleReqIds: reqIds };
  }, [tree, t, versionLabel]);

  // Everything starts collapsed; only keys the user explicitly expanded stay open (same as the
  // page tree).
  const parentKeys = useMemo(() => {
    const keys: string[] = [];
    for (const doc of nodes) {
      keys.push(doc.key);
      for (const child of doc.children || []) keys.push(child.key);
    }
    return keys;
  }, [nodes]);
  const [expandedKeySet, setExpandedKeySet] = useState<Set<string>>(() => new Set());
  const expandedKeys = useMemo(
    () => parentKeys.filter((key) => expandedKeySet.has(key)),
    [parentKeys, expandedKeySet],
  );
  const handleExpand: TreeProps['onExpand'] = (keys) => {
    setExpandedKeySet(new Set(keys.map(String)));
  };

  // Tree keys carry the `req:` prefix; the check state is controlled from `picked` and mapped
  // back through the same prefix (document/module keys can never collide with raw ids).
  const checkedKeys = useMemo(
    () => visibleReqIds.filter((id) => pickedIds.has(id)).map((id) => `req:${id}`),
    [visibleReqIds, pickedIds],
  );

  const handleCheck: TreeProps['onCheck'] = (checked) => {
    const keys = Array.isArray(checked) ? checked : checked.checked;
    const checkedSet = new Set(
      keys.map(String).filter((key) => key.startsWith('req:')).map((key) => key.slice(4)),
    );
    const on: string[] = [];
    const off: string[] = [];
    for (const id of visibleReqIds) (checkedSet.has(id) ? on : off).push(id);
    if (on.length) onToggle(on, true);
    if (off.length) onToggle(off, false);
  };

  // Title clicks act like CaseTree: a requirement title toggles its checkbox (the row is the
  // target), a document/module title toggles expansion (the switcher arrow is too small).
  const handleSelect: TreeProps['onSelect'] = (_keys, info) => {
    const key = String(info?.node?.key ?? '');
    if (!key) return;
    if (key.startsWith('req:')) {
      const reqId = key.slice(4);
      onToggle([reqId], !pickedIds.has(reqId));
      return;
    }
    setExpandedKeySet((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  if (!nodes.length) {
    return (
      <Typography.Text type="secondary" style={{ fontSize: 12, display: 'block', padding: 12 }}>
        {t.reqPickerEmpty}
      </Typography.Text>
    );
  }

  return (
    <AppTree
      className="app-tree"
      treeData={nodes}
      checkable
      checkedKeys={checkedKeys}
      onCheck={handleCheck}
      selectedKeys={[]}
      onSelect={handleSelect}
      multiple={false}
      expandedKeys={expandedKeys}
      onExpand={handleExpand}
      showLine={false}
      // No expand/collapse animation: jsdom never fires the CSS transition that would unmount
      // leaving nodes in tests (same reasoning as CaseTree).
      motion={false}
      style={{ background: 'transparent' }}
    />
  );
}
