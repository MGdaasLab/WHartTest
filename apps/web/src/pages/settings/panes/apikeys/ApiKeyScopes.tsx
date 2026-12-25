/**
 * 令牌范围的复选树：外层「全部范围」负责总选，组 / 叶子交给 Ant Design Tree。
 * 范围只有几个、分四组，默认收起、点箭头展开；选项来自 GET /api/v1/api-keys/scopes，分组与名称沿用角色页的说法。
 */
import { useMemo } from 'react';
import { CaretDownFilled } from '@ant-design/icons';
import { useTheme } from '../../../../host/ThemeProvider';
import { apikeysCopy, scopeDescription, scopeMenuLabel } from './ApiKeyManagement.copy';
import { apikeyGroupState, toggleApikeyScopeGroup } from './ApiKeyManagement.types';
import type { ApikeyScopeGroup } from './ApiKeyManagement.types';
import { Checkbox, Tree, type TreeDataNode, type TreeProps } from 'antd';

export interface ApikeyScopesProps {
  groups: ApikeyScopeGroup[];
  selected: string[];
  disabled?: boolean;
  /** 根节点复选框的 id（字段级报错时把焦点移过去）。 */
  rootId?: string;
  onChange: (next: string[]) => void;
}

export function ApikeyScopes({ groups, selected, disabled = false, rootId, onChange }: ApikeyScopesProps) {
  const { language } = useTheme();
  const copy = apikeysCopy(language);
  const all = useMemo(() => groups.flatMap((group) => group.rows.map((row) => row.point)), [groups]);
  const allSet = useMemo(() => new Set(all), [all]);
  const root = apikeyGroupState(selected, all);
  const checkedKeys = selected.filter((point) => allSet.has(point));
  const treeData = useMemo<TreeDataNode[]>(
    () =>
      groups.map((group) => {
        const state = apikeyGroupState(selected, group.rows.map((row) => row.point));
        return {
          key: group.menu,
          title: (
            <span className="app-tree-row app-tree-row--group">
              <span className="app-tree-title">{scopeMenuLabel(group.menu, language)}</span>
              <span className="app-tree-count">
                {state.count}/{group.rows.length}
              </span>
            </span>
          ),
          children: group.rows.map((row) => ({
            key: row.point,
            title: (
              <span className="app-tree-row app-tree-row--leaf">
                <span className="app-tree-desc">{scopeDescription(row.point, language)}</span>
                <code className="app-tree-code">{row.point}</code>
              </span>
            ),
          })),
        };
      }),
    [groups, language, selected],
  );

  const handleTreeCheck: TreeProps['onCheck'] = (checked) => {
    const checkedPoints = (Array.isArray(checked) ? checked : checked.checked)
      .map((key) => String(key))
      .filter((point) => allSet.has(point));
    onChange([...selected.filter((point) => !allSet.has(point)), ...checkedPoints]);
  };

  return (
    <div className="tree-panel apikeys-tree">
      <div className="tree-panel-root apikeys-tree-root">
        <Checkbox
          id={rootId}
          className="apikeys-tree-checkbox"
          checked={root.all}
          indeterminate={root.some}
          disabled={disabled || all.length === 0}
          onChange={() => onChange(toggleApikeyScopeGroup(selected, all))}
        >
          <strong>{copy.dialog.allScopes}</strong>
        </Checkbox>
        <span className="apikeys-tree-count">
          {root.count}/{all.length}
        </span>
      </div>

      <Tree
        aria-label={copy.dialog.treeAria}
        blockNode
        checkable
        className="app-tree apikeys-tree-list"
        checkedKeys={checkedKeys}
        disabled={disabled || all.length === 0}
        onCheck={handleTreeCheck}
        selectable={false}
        switcherIcon={<CaretDownFilled />}
        treeData={treeData}
      />
    </div>
  );
}