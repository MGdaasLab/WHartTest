/**
 * 选择器共用的目录树组件（WHTEST-2357）：按 pickTree 构建器的 meta 渲染行——目录行
 * 「名称 + 计数」（!880 裁决：目录行无图标）、接口行带方法徽标（无方法的接口子组只显
 * 名称）、用例行纯名称。checkable=级联勾选多选，selectable=点击选中；关展开动画
 * （jsdom 里 CSS 过渡永不结束，与 AiDialog 同口径）。搜索框可开（AppTree 内置、按
 * searchText 过滤并展开祖先），也可由调用方在树外放 AppSearch 走服务端搜索。
 */
import React from 'react';
import type { DataNode } from 'antd/es/tree';
import { AppTree } from '../../../../components/tree';
import type { AppTreeProps } from '../../../../components/tree';
import { MethodBadge } from '../../../../components/badges';
import { strText } from '../apiTreeModel';
import { pickVersionLabel } from './pickTreeModel';
import { useHost } from '../../../../hooks/useHost';
import type { Copy } from '../../../../i18n';
import type { PickNodeMeta } from './pickTreeModel';

/** titleRender：meta 缺失返回 null；各消费方共用同一套行样式（at-tree-row）。
 * 全部版本范围下接口 / 用例行尾随版本标签（版本范围挑选口径）——四处挑选共用，一处收口。 */
export function renderPickNodeTitle(
  node: DataNode,
  meta: Map<string, PickNodeMeta>,
  t: Copy,
  countTitle: string,
  versionLabel?: (item: { versionId?: unknown; versionName?: unknown }) => string,
): React.ReactNode {
  const m = meta.get(String(node.key));
  if (!m) return null;
  if (m.kind === 'dir') {
    const label = m.name || t.noModule;
    return (
      <span className="at-tree-row at-tree-row--dir">
        <span className="at-tree-name" title={label}>
          {label}
        </span>
        <span className="at-tree-count" title={countTitle}>
          {m.count}
        </span>
      </span>
    );
  }
  if (m.kind === 'api') {
    const name = strText(m.item.name);
    const versionTag = versionLabel ? versionLabel(m.item) : '';
    return (
      <span className="at-tree-row at-tree-row--api">
        {strText(m.item.method) ? <MethodBadge method={strText(m.item.method)} /> : null}
        <span className="at-tree-name" title={name}>
          {name}
        </span>
        {versionTag ? (
          <span className="at-tree-version" title={versionTag}>
            {versionTag}
          </span>
        ) : null}
      </span>
    );
  }
  if (m.kind === 'case') {
    const name = strText(m.item.name);
    const versionTag = versionLabel ? versionLabel(m.item) : '';
    return (
      <span className="at-tree-row at-tree-row--case">
        <span className="at-tree-name" title={name}>
          {name}
        </span>
        {versionTag ? (
          <span className="at-tree-version" title={versionTag}>
            {versionTag}
          </span>
        ) : null}
      </span>
    );
  }
  if (m.kind === 'truncated') {
    return (
      <span className="at-tree-hint" title={t.listTruncated(m.total)}>
        {t.listTruncated(m.total)}
      </span>
    );
  }
  return <span className="at-tree-hint">{t.groupNoApis}</span>;
}

export interface PickTreeProps extends Omit<AppTreeProps, 'treeData' | 'titleRender'> {
  nodes: DataNode[];
  meta: Map<string, PickNodeMeta>;
  t: Copy;
  /** 目录计数悬浮说明（tooltip / 无障碍）。 */
  countTitle: string;
}

export function PickTree({ nodes, meta, t, countTitle, showSearch = false, searchPlaceholder, className, ...treeProps }: PickTreeProps) {
  const host = useHost();
  const titleRender = (node: DataNode): React.ReactNode =>
    renderPickNodeTitle(node, meta, t, countTitle, (item) =>
      // 全部版本范围每行标注所属版本；「当前版本」范围不标（语境已被版本切换器锁定）。
      pickVersionLabel(host.scopePref === 'all', host.versionNames, t.noVersion, item),
    );
  return (
    <AppTree
      className={className}
      showSearch={showSearch}
      searchPlaceholder={searchPlaceholder}
      treeData={nodes}
      titleRender={titleRender}
      motion={false}
      blockNode
      multiple={false}
      {...treeProps}
    />
  );
}
