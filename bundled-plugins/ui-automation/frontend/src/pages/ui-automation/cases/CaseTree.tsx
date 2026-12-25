/*
 * 用例页左侧目录树：只渲染插件自己的目录（ui_modules 实体），不镜像测试用例侧的需求树。
 * - 根节点「全部用例」（图标 + 文字）与顶级目录平级：点击清空目录筛选；canWrite 时行尾
 *   加号 = 新建顶级目录。顶级目录默认可见、各自收起，首屏就能看到目录、新建后也立刻可见。
 * - 目录行按层级渲染（WHTEST-2236 的模块目录层，buildModuleTree 防环 / 孤儿兜底）：点行 =
 *   moduleId 子树筛选（后端展开「节点 + 全部子孙」）；canWrite 时行内竖向三点菜单
 *   （新建子模块 / 重命名 / 删除）。目录的新增 / 删除都收在这棵树上，用例编辑器里只选不建。
 * - 新建子模块后由调用方经 reveal 展开其上级目录，新目录立刻可见。
 * - 按测试用例导入生成时，服务端按来源用例的目录链在这里逐级复制目录（不同文档下的同名
 *   模块可以并存：名称只在同一上级下唯一），生成的用例归到末级目录。
 * - 展开集合按人记在插件偏好（prefs「caseTreeExpanded」），刷新后保持；目录默认收起。
 * - 样式沿用全局 .app-tree 契约（t-1270 已对齐 test-cases）。
 */
import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { Button, Dropdown, type MenuProps, type TreeProps } from 'antd';
import { EllipsisVertical, FolderPlus, LayoutGrid, Pencil, Plus, Trash2 } from 'lucide-react';
import { AppIcon, AppTree } from '../../../components';
import type { Copy } from '../../../i18n';
import type { ModuleItem } from '../../../types';
import { buildModuleTree, type ModuleTreeNode } from './shared';
import * as prefs from '../../../prefs';

/** 需要展开给人看的分支：nonce 变化即把 key 并入展开集合（新建子模块后其上级还收着时用）。 */
export interface RevealRequest {
  key: string;
  nonce: number;
}

interface Props {
  /** canWrite 时渲染目录操作（根节点加号与目录行更多菜单）。 */
  canWrite: boolean;
  /** 目录实体平铺行（cases/list 的 modules ride-along）：左侧树的唯一数据来源。 */
  modules: ModuleItem[];
  /** 当前目录筛选 id（空串 = 无）：驱动目录行高亮。 */
  activeModuleId: string;
  copy: Copy;
  /** 展开指定分支（null / 缺省 = 不动）：新建子模块后让新目录立刻可见。 */
  reveal?: RevealRequest | null;
  /** 点「全部用例」清空目录筛选。 */
  onClearSelect: () => void;
  /** 新建模块：参数 = 上级模块 id（根节点加号 = 顶级空串，目录菜单 = 该目录 id）。 */
  onModuleCreate: (parentId: string) => void;
  /** 点目录行：按「节点 + 全部子孙」筛选用例（moduleId 交后端展开）。 */
  onModuleSelect: (moduleId: string) => void;
  onModuleRename: (m: ModuleItem) => void;
  onModuleDelete: (m: ModuleItem) => void;
}

interface TreeNode {
  key: string;
  title: ReactNode;
  children?: TreeNode[];
  /** 目录行持有的模块 id（t-2236），目录子树筛选与高亮键派生用。 */
  moduleId?: string;
}

const ROOT_KEY = '__all__';
const MOD_PREFIX = 'mod:';

const findNode = (nodes: TreeNode[], key: string): TreeNode | null => {
  for (const node of nodes) {
    if (node.key === key) return node;
    const child = node.children ? findNode(node.children, key) : null;
    if (child) return child;
  }
  return null;
};

export function CaseTree({
  canWrite,
  modules,
  activeModuleId,
  copy,
  reveal = null,
  onClearSelect,
  onModuleCreate,
  onModuleSelect,
  onModuleRename,
  onModuleDelete,
}: Props) {
  // 目录行更多菜单（t-2236，照抄 AntDesign §2.5 竖向三点收敛单入口）。
  const dirMenuItems = useMemo<MenuProps['items']>(
    () => [
      { key: 'create-sub', icon: <AppIcon icon={FolderPlus} size={14} />, label: copy.newSubmodule },
      { key: 'rename', icon: <AppIcon icon={Pencil} size={14} />, label: copy.renameModule },
      { key: 'delete', icon: <AppIcon icon={Trash2} size={14} />, label: copy.deleteModule, danger: true },
    ],
    [copy],
  );
  const modulesById = useMemo(
    () => new Map(modules.map((m) => [String(m.id || ''), m])),
    [modules],
  );
  const handleDirMenu = useCallback(
    (moduleId: string, menuKey: string) => {
      if (menuKey === 'create-sub') {
        onModuleCreate(moduleId);
        return;
      }
      const m = modulesById.get(moduleId);
      if (!m) return;
      if (menuKey === 'rename') onModuleRename(m);
      if (menuKey === 'delete') onModuleDelete(m);
    },
    [modulesById, onModuleCreate, onModuleRename, onModuleDelete],
  );

  const treeNodes = useMemo<TreeNode[]>(() => {
    // 目录行（t-2236）：buildModuleTree 的防环 / 孤儿兜底口径组装层级后投影成树节点；
    // canWrite 时行内竖向三点菜单（新建子模块 / 重命名 / 删除，菜单与触发器点击都
    // stopPropagation，不触发树选中）。
    const dirTitle = (moduleId: string, name: string): ReactNode => (
      <span className="ua-cases-mod">
        <span className="ua-cases-mod-name" title={name}>{name}</span>
        {canWrite ? (
          <span className="ua-cases-mod-acts">
            <Dropdown
              trigger={['click']}
              menu={{
                items: dirMenuItems,
                onClick: ({ key, domEvent }) => {
                  domEvent.stopPropagation();
                  handleDirMenu(moduleId, String(key));
                },
              }}
            >
              <Button
                variant="text"
                color="default"
                className="ua-cases-mod-act"
                icon={<AppIcon icon={EllipsisVertical} size={14} />}
                title={copy.moreActions}
                aria-label={`${copy.moreActions}: ${name}`}
                onClick={(event) => event.stopPropagation()}
              />
            </Dropdown>
          </span>
        ) : null}
      </span>
    );
    const nameById = new Map(modules.map((m) => [String(m.id || ''), String(m.name || '')]));
    const toDirNode = (node: ModuleTreeNode): TreeNode => ({
      key: node.key,
      moduleId: node.moduleId,
      title: dirTitle(node.moduleId, nameById.get(node.moduleId) || node.moduleId),
      children: node.children?.length ? node.children.map(toDirNode) : undefined,
    });
    return [
      {
        // 根节点照抄 test-cases tc-tree-all-title：图标 + 文字，无计数，与目录行平级的叶子；
        // 行尾加号（canWrite 时显示）= 新建顶级目录。
        key: ROOT_KEY,
        title: (
          <span className="ua-cases-mod">
            <span className="ua-cases-mod-name" title={copy.allCases}>
              <span className="ua-cases-mod-all">
                <AppIcon icon={LayoutGrid} size={14} />
                <span>{copy.allCases}</span>
              </span>
            </span>
            {canWrite ? (
              <span className="ua-cases-mod-acts">
                <Button
                  variant="text"
                  color="default"
                  className="ua-cases-mod-act"
                  icon={<AppIcon icon={Plus} size={14} />}
                  title={copy.newModule}
                  aria-label={copy.newModule}
                  onClick={(event) => {
                    event.stopPropagation();
                    onModuleCreate('');
                  }}
                />
              </span>
            ) : null}
          </span>
        ),
      },
      // 顶级目录与根节点平级：默认就可见（各自收起），不用先展开根节点。
      ...buildModuleTree(modules).map(toDirNode),
    ];
  }, [copy, canWrite, onModuleCreate, modules, dirMenuItems, handleDirMenu]);

  // 展开记忆（t-1256 口径沿用）：默认全收起，只保留用户显式展开过的分支；键集合
  // 按人记在插件偏好，挂载后读回（prefs 走宿主桥，失败静默保持默认收起）。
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
    walk(treeNodes);
    return keys;
  }, [treeNodes]);
  const [expandedKeySet, setExpandedKeySet] = useState<Set<string>>(() => new Set());
  useEffect(() => {
    let cancelled = false;
    void prefs
      .ready()
      .then(() => {
        if (cancelled) return;
        const saved = prefs.get('caseTreeExpanded');
        if (Array.isArray(saved)) setExpandedKeySet(new Set(saved.map(String)));
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  const persistExpanded = (next: Set<string>) => {
    setExpandedKeySet(next);
    prefs.set('caseTreeExpanded', [...next]);
  };
  const expandedKeys = useMemo(
    () => parentKeys.filter((key) => expandedKeySet.has(key)),
    [parentKeys, expandedKeySet],
  );
  const handleExpand: TreeProps['onExpand'] = (keys) => {
    persistExpanded(new Set(keys.map(String)));
  };
  const toggleExpand = (key: string) => {
    const next = new Set(expandedKeySet);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    persistExpanded(next);
  };

  // 外部要求展开的分支（新建子模块后其上级目录）：并入展开集合并记入偏好，新目录立刻可见。
  // reveal 是唯一外部驱动，展开集合取本次渲染的现值。
  useEffect(() => {
    if (!reveal || expandedKeySet.has(reveal.key)) return;
    persistExpanded(new Set([...expandedKeySet, reveal.key]));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- reveal 是唯一外部驱动
  }, [reveal]);

  // antd Tree 单选：高亮唯一键从当前目录筛选派生（AntDesign §2.5）；命中的目录行被删除
  // （树刷新后消失）回落「全部用例」。
  const selectedKeys = useMemo(() => {
    if (!activeModuleId) return [ROOT_KEY];
    const wanted = MOD_PREFIX + activeModuleId;
    return findNode(treeNodes, wanted) ? [wanted] : [ROOT_KEY];
  }, [treeNodes, activeModuleId]);

  const handleSelect: TreeProps['onSelect'] = (_keys, info) => {
    // 点击已选节点 antd 回 keys=[]：以 info.node 为准，避免误清筛选。
    const key = String(info?.node?.key ?? '');
    if (!key || key === ROOT_KEY) {
      onClearSelect();
      return;
    }
    const node = findNode(treeNodes, key);
    if (!node?.moduleId) return;
    // 与 test-cases 树样板一致：点父目录标题同时切换展开 / 收起（箭头目标太小）。
    if (node.children?.length) toggleExpand(key);
    // 目录行：moduleId 交后端按「节点 + 全部子孙」展开筛选。
    onModuleSelect(node.moduleId);
  };

  return (
    <div role="navigation" aria-label={copy.treeLabel}>
      {/* 树顶搜索框（t-1293，照抄 test-cases CaseTree）：输入即过滤树节点（命中行与
       * 父链保留并展开，其余隐藏），清空恢复；AppTree 内置实现与 test-cases 同一套
       * 脚手架，无防抖（与 test-cases 同口径）。 */}
      <AppTree
        className="ua-cases-tree app-tree"
        showSearch
        searchPlaceholder={copy.treeSearchPlaceholder}
        treeData={treeNodes as TreeProps['treeData']}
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
