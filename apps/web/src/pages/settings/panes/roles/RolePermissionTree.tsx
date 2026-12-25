import { useMemo, useState } from 'react';
import { useTheme, type Language } from '../../../../host';
import { Button, Checkbox, Tree, type TreeDataNode, type TreeProps } from 'antd';
import { CaretDownFilled } from '@ant-design/icons';
import {
  actionDescription,
  checkState,
  treeKeyScope,
  treePoints,
  type PermissionMenuNode,
} from './permissionTree';
import { menuLabel, resourceLabel } from './types';

const ROLE_TREE_COPY: Record<
  Language,
  {
    permsLabel: string;
    allPermissions: string;
    expandAll: string;
    collapseAll: string;
    treeAria: string;
    grantedCount: (count: number, total: number) => string;
  }
> = {
  zh: {
    permsLabel: '操作权限',
    allPermissions: '全部权限',
    expandAll: '全部展开',
    collapseAll: '全部收起',
    treeAria: '操作权限树',
    grantedCount: (count, total) => `已选 ${count} / ${total} 项`,
  },
  en: {
    permsLabel: 'Permissions',
    allPermissions: 'All permissions',
    expandAll: 'Expand all',
    collapseAll: 'Collapse all',
    treeAria: 'Permission tree',
    grantedCount: (count, total) => `${count} of ${total} selected`,
  },
};

export interface RolePermissionTreeProps {
  /** buildPermissionTree 的产物：menu → resource → actions，只含操作级点。 */
  tree: PermissionMenuNode[];
  /** 当前草稿已选的权限点。 */
  selected: ReadonlySet<string>;
  /** 平台管理员（服务端以 * 表示）：全部勾选。 */
  locked: boolean;
  /** 只读（无 role.edit 或保存中）：勾选框禁用，仍可展开浏览。 */
  disabled: boolean;
  onTogglePoint: (point: string) => void;
  /** 三态节点（全部权限 / 菜单 / 资源）：已全选则清空这组点，否则全选。 */
  onTogglePoints: (points: readonly string[]) => void;
}

/**
 * 三级权限树（菜单 → 资源 → 操作级点）的 Ant Design Tree 渲染。
 *
 * 勾选模型仍由 permissionTree 的纯函数与面板草稿决定：受控 checkedKeys 只交树上的操作级点，
 * 父节点的全选 / 半选由 Tree 按子节点推导；onCheck 只把被点的那个节点（treeKeyScope）翻译成
 * 「叶子 = 勾 / 取消单个点」「菜单 / 资源 = 三态全选或清空」，不采信 Tree 自己级联出的整份结果，
 * 这样不在树上的已持有点（menu 为 null 的保留点、过渡别名）不会被一次点击清掉。
 *
 * 只读（disabled）只禁用勾选框：节点仍可展开浏览。
 */
export function RolePermissionTree({
  tree,
  selected,
  locked,
  disabled,
  onTogglePoint,
  onTogglePoints,
}: RolePermissionTreeProps) {
  const { language } = useTheme();
  const copy = ROLE_TREE_COPY[language];
  const [expandedKeys, setExpandedKeys] = useState<string[]>([]);

  const allPoints = useMemo(() => treePoints(tree), [tree]);
  const allState = checkState(selected, allPoints);
  const grantedCount = locked ? allPoints.length : allState.count;
  const allExpanded = tree.length > 0 && tree.every((menu) => expandedKeys.includes(menu.key));
  const everyKey = useMemo(
    () => tree.flatMap((menu) => [menu.key, ...menu.resources.map((resource) => resource.key)]),
    [tree],
  );

  const treeData = useMemo<TreeDataNode[]>(() => {
    /** 已选计数：平台管理员恒为全选。 */
    const grantedOf = (points: readonly string[]): number =>
      locked ? points.length : checkState(selected, points).count;
    const countNode = (points: readonly string[]) => {
      const granted = grantedOf(points);
      return (
        <span className="app-tree-count" title={copy.grantedCount(granted, points.length)}>
          {granted}/{points.length}
        </span>
      );
    };

    return tree.map((menu, menuIndex) => {
      const menuPoints = menu.resources.flatMap((resource) =>
        resource.actions.map((action) => action.point),
      );
      return {
        className:
          menuIndex === tree.length - 1
            ? 'role-tree-root-row is-last'
            : 'role-tree-root-row',
        key: menu.key,
        disableCheckbox: disabled,
        title: (
          <span className="app-tree-row app-tree-row--group">
            <span className="app-tree-title">{menuLabel(menu.menu, language)}</span>
            {countNode(menuPoints)}
          </span>
        ),
        children: menu.resources.map((resource) => {
          const resourcePoints = resource.actions.map((action) => action.point);
          return {
            key: resource.key,
            className: 'role-tree-resource-row',
            disableCheckbox: disabled,
            title: (
              <span className="app-tree-row app-tree-row--group app-tree-row--resource">
                <span className="app-tree-title">{resourceLabel(resource.resource, language)}</span>
                {countNode(resourcePoints)}
              </span>
            ),
            children: resource.actions.map((action) => ({
              key: action.point,
              className: 'role-tree-leaf-row',
              disableCheckbox: disabled,
              title: (
                <span className="app-tree-row app-tree-row--leaf">
                  <span className="app-tree-desc">{actionDescription(action, language)}</span>
                  {language === 'en' ? <code className="app-tree-code">{action.point}</code> : null}
                </span>
              ),
            })),
          };
        }),
      };
    });
  }, [tree, selected, locked, disabled, language, copy]);

  // 受控勾选：只交树上的操作级点；不在树上的已持有点留在草稿里，不影响这里的显示。
  const checkedKeys = useMemo(
    () => (locked ? allPoints : allPoints.filter((point) => selected.has(point))),
    [locked, allPoints, selected],
  );

  const handleCheck: TreeProps['onCheck'] = (_checked, info) => {
    if (disabled) return;
    // 只看被点的那个节点：叶子勾 / 取消单个点，菜单与资源走三态（全选则清空，否则全选）。
    const scope = treeKeyScope(tree, String(info.node.key));
    if (!scope) return;
    if (scope.kind === 'leaf') onTogglePoint(scope.point);
    else onTogglePoints(scope.points);
  };

  const handleExpand: TreeProps['onExpand'] = (keys) => {
    // 只响应被点的菜单 / 资源本身：展开第一层菜单时不自动展开第二层资源模块。
    setExpandedKeys(keys.map((key) => String(key)));
  };

  const toggleExpandAll = () => {
    setExpandedKeys(allExpanded ? [] : everyKey);
  };

  return (
    <div className="role-perm-section">
      <div className="role-perm-section-head">
        <div className="role-perm-section-left">
          <span className="field-label">{copy.permsLabel}</span>
          <span className="panel-badge">
            {grantedCount} / {allPoints.length}
          </span>
        </div>
        {tree.length > 0 ? (
          <Button
            htmlType="button"
            className="btn btn-ghost"
            onClick={toggleExpandAll}
            type="text"
          >
            {allExpanded ? copy.collapseAll : copy.expandAll}
          </Button>
        ) : null}
      </div>

      <div className="tree-panel role-tree">
        <div className="tree-panel-root role-tree-root">
          <Checkbox
            className="role-tree-checkbox"
            checked={locked || allState.checked}
            indeterminate={allState.indeterminate}
            disabled={disabled}
            onChange={() => onTogglePoints(allPoints)}
          >
            <strong>{copy.allPermissions}</strong>
          </Checkbox>
        </div>

        <Tree
          aria-label={copy.treeAria}
          blockNode
          checkable
          className="app-tree role-tree-list"
          checkedKeys={checkedKeys}
          expandedKeys={expandedKeys}
          onCheck={handleCheck}
          onExpand={handleExpand}
          selectable={false}
          switcherIcon={<CaretDownFilled />}
          treeData={treeData}
        />
      </div>
    </div>
  );
}
