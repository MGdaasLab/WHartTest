/**
 * 平台层按钮按操作级权限点显隐（docs/PERMISSION-ACTIONS.md §2；波1 S2）。
 *
 * 每个写入口跟随自己的操作级点——新建 = create、编辑 = edit、归档 = archive、删除 = delete、安装 = install，
 * 只读入口随 view；过渡别名（project.write / *.manage 等）不再作为任何按钮的依据：别名只在「完整持有全部
 * 操作级点」时才由服务端双发，只拿单个按钮新点的角色拿不到它。
 *
 * 页面的能力判定收口成「传入 can 的纯函数」（各 *.caps.ts），这里用假的 can 直接验证行为；
 * 组件接线沿用仓库里读源码做断言的写法。前端只读 uiCapabilities、不判权（CONTRACTS-v1 C1）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { stripTypeScriptTypes } from 'node:module';
import {
  CAP,
  CAPABILITY_POINTS,
  holds,
  holdsAny,
  type CapabilityPoint,
  type CapabilityReader,
} from '../src/host/capabilities.ts';
import { canModifyNode } from '../src/pages/nodes/Nodes.types.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

type Caps = Record<string, boolean>;

/**
 * 各页的 *.caps.ts 是「传入 can 的纯函数」，只依赖 host/capabilities；它按打包器口径用无扩展名相对导入
 * （node 原生 ESM 解析不了），这里沿用仓库里 strip 类型后直接求值的写法，把 CAP / holds / holdsAny 注入进去。
 */
function evalCaps(rel: string, exported: string): (can: CapabilityReader) => Caps {
  const js = stripTypeScriptTypes(read(rel))
    .replace(/^import[^\n]*\n/gm, '')
    .replace(/^export /gm, '');
  return new Function('CAP', 'holds', 'holdsAny', js + '\nreturn ' + exported + ';')(CAP, holds, holdsAny);
}

const projectDisplayFlags = evalCaps('pages/projects/ProjectsPage.caps.ts', 'projectDisplayFlags');
const nodeCaps = evalCaps('pages/nodes/Nodes.caps.ts', 'nodeCaps');
const pluginMarketCaps = evalCaps('pages/plugin-market/PluginMarket.caps.ts', 'pluginMarketCaps');
const dashboardCaps = evalCaps('pages/dashboard/Dashboard.caps.ts', 'dashboardCaps');

/** 只认给定能力位的 can；其余一律 false（与 composition 未下发时同口径）。 */
const canWith =
  (...held: string[]) =>
  (flag: string): boolean =>
    held.includes(flag);

const truthyKeys = (value: Record<string, boolean>): string[] =>
  Object.entries(value)
    .filter(([, held]) => held)
    .map(([key]) => key)
    .sort();

/* ---------- 能力判定（纯函数）：按钮各随自己的操作级点 ---------- */

test('项目管理：新建 / 编辑 / 归档 / 删除互不隐含，各自只认自己的点', () => {
  assert.deepEqual(truthyKeys(projectDisplayFlags(canWith())), []);
  assert.deepEqual(truthyKeys(projectDisplayFlags(canWith(CAP.project.create))), ['canCreate']);
  assert.deepEqual(truthyKeys(projectDisplayFlags(canWith(CAP.project.edit))), ['canEdit']);
  assert.deepEqual(truthyKeys(projectDisplayFlags(canWith(CAP.project.archive))), ['canArchive']);
  assert.deepEqual(truthyKeys(projectDisplayFlags(canWith(CAP.project.delete))), ['canDelete']);
  assert.deepEqual(truthyKeys(projectDisplayFlags(canWith(CAP.projectMember.manage, CAP.projectPolicy.manage))), [
    'canManageMembers',
    'canManagePolicy',
  ]);
  // 只读入口随 view：仅查看的用户四个写入口都不出现。
  assert.deepEqual(truthyKeys(projectDisplayFlags(canWith(CAP.project.view))), []);
  // 过渡别名不再放行任何按钮。
  assert.deepEqual(truthyKeys(projectDisplayFlags(canWith('project.write'))), []);
});

test('执行节点：列表是 any 口径，接入 = 公共 node.create 或私有 node.exec，范围切换 / 吊销各认 edit / delete', () => {
  for (const point of [CAP.node.view, CAP.node.create, CAP.node.edit, CAP.node.delete, CAP.node.exec]) {
    assert.equal(nodeCaps(canWith(point)).canView, true, point + ' 应能看节点列表');
  }
  assert.equal(nodeCaps(canWith()).canView, false);
  assert.deepEqual(nodeCaps(canWith(CAP.node.create)), {
    canView: true,
    canCreate: true,
    canEdit: false,
    canDelete: false,
    canExec: false,
    canPackageManage: false,
  });
  assert.equal(nodeCaps(canWith(CAP.node.packageManage)).canPackageManage, true);
  assert.equal(nodeCaps(canWith(CAP.node.exec)).canCreate, false);
  assert.equal(nodeCaps(canWith(CAP.node.exec)).canExec, true);
  assert.equal(nodeCaps(canWith(CAP.node.edit)).canDelete, false);
  assert.equal(nodeCaps(canWith(CAP.node.delete)).canEdit, false);
  assert.deepEqual(truthyKeys(nodeCaps(canWith('node.manage'))), []);

  // 吊销：公共节点要 node.delete；列表里看得到的私有节点必然是本人的，没有 delete 也可自助吊销。
  assert.equal(canModifyNode({ scope: 'public' }, false), false);
  assert.equal(canModifyNode({ scope: 'private' }, false), true);
  assert.equal(canModifyNode({ scope: 'public' }, true), true);
});

test('插件市场：安装 / 回滚 = install，启停与配置 = edit，卸载 = delete，批量入口对任一写能力开放', () => {
  assert.deepEqual(pluginMarketCaps(canWith()), { canInstall: false, canEdit: false, canDelete: false, canBulk: false });
  assert.deepEqual(pluginMarketCaps(canWith(CAP.plugin.install)), { canInstall: true, canEdit: false, canDelete: false, canBulk: true });
  assert.deepEqual(pluginMarketCaps(canWith(CAP.plugin.edit)), { canInstall: false, canEdit: true, canDelete: false, canBulk: true });
  assert.deepEqual(pluginMarketCaps(canWith(CAP.plugin.delete)), { canInstall: false, canEdit: false, canDelete: true, canBulk: true });
  assert.deepEqual(pluginMarketCaps(canWith('plugin.manage')), { canInstall: false, canEdit: false, canDelete: false, canBulk: false });
  // 只读：plugin.view 能看市场，但没有任何写入口。
  assert.equal(pluginMarketCaps(canWith(CAP.plugin.view)).canBulk, false);
});

test('仪表盘：模块入口都是只读入口，随对应页面的查看能力位', () => {
  const none = dashboardCaps(canWith());
  assert.equal(Object.values(none).every((held) => held === false), true);

  const readOnly = dashboardCaps(
    canWith(CAP.project.view, CAP.aiModel.view, CAP.aiMcp.view, CAP.aiSkill.view, CAP.plugin.view),
  );
  assert.deepEqual(truthyKeys(readOnly), [
    'canMcp',
    'canModels',
    'canPlugins',
    'canProjects',
    'canSkills',
  ]);
  // 插件市场：插件与授权两个资源持其一即可进。
  assert.equal(dashboardCaps(canWith(CAP.license.view)).canPlugins, true);
  // 节点入口与列表读接口同口径（view ∪ 管理类动作 ∪ exec），通知入口随 view。
  assert.equal(dashboardCaps(canWith(CAP.node.create)).canNodes, true);
  assert.equal(dashboardCaps(canWith(CAP.node.exec)).canNodes, true);
  assert.equal(dashboardCaps(canWith(CAP.notification.view)).canNotifications, true);
  assert.equal(dashboardCaps(canWith(CAP.user.view, CAP.org.view, CAP.role.view, CAP.oplog.read)).canUsers, true);
  // 只拿模块级别名（未完整持有、服务端不会双发）不再点亮任何入口。
  assert.deepEqual(truthyKeys(dashboardCaps(canWith('plugin.manage', 'ai.model.manage', 'node.manage', 'user.manage'))), []);
});

/* ---------- 组件接线：读源码做断言 ---------- */

test('统一 helper：useCapability 支持任一口径，入参只认冻结清单里的操作级点', () => {
  const provider = read('host/CompositionProvider.tsx');
  assert.match(
    provider,
    /export function useCapability\(\.\.\.flags: readonly CapabilityPoint\[\]\): boolean \{\s*const \{ can \} = useComposition\(\);\s*return holdsAny\(can, \.\.\.flags\);\s*\}/,
  );
  // host 桶文件原样转出，页面统一从 host 取 CAP / holds。
  assert.match(read('host/index.ts'), /export \* from '\.\/capabilities';/);
});

test('项目管理页：页头 / 空态「新建」随 create，卡片的编辑 / 归档 / 删除与抽屉的基本信息各随自己的点', () => {
  const page = read('pages/projects/ProjectsPage.tsx');
  const parts = read('pages/projects/ProjectsPage.parts.tsx');
  const states = read('pages/projects/ProjectsPage.states.tsx');
  const drawer = read('pages/projects/ProjectsPage.drawer.tsx');

  assert.match(
    read('pages/projects/ProjectsPage.api.ts'),
    /export function useProjectDisplayFlags\(\): ProjectDisplayFlags \{\s*const \{ can \} = useComposition\(\);\s*return projectDisplayFlags\(can\);\s*\}/,
  );
  assert.match(
    page,
    // WHTEST-1430：dev_ui 后按钮皮肤走 antd 主题，门控不变。
    /\{canCreate \? \(\s*<Button\s+htmlType="button"\s+onClick=\{\(\) => setDialog\(\{ mode: 'create', initialTab: 'basic' \}\)\}/,
  );
  assert.match(page, /<ProjectsEmpty[\s\S]*?canCreate=\{canCreate\}/);
  assert.match(
    page,
    /<ProjectsTable[\s\S]*?canEdit=\{canEdit\}\s*canArchive=\{canArchive\}\s*canDelete=\{canDelete\}\s*canManageMembers=\{canManageMembers\}\s*canManagePolicy=\{canManagePolicy\}/,
  );
  // 没有编辑权的用户从「工具」页签进抽屉（仍可管成员 / 策略）。
  assert.match(page, /initialTab: canEdit \? 'basic' : 'tools'/);
  // 抽屉的基本信息：新建抽屉按 create、编辑抽屉按 edit。
  assert.match(page, /canEditBasic=\{dialog\.mode === 'create' \? canCreate : canEdit\}/);
  assert.match(drawer, /canEditBasic: boolean;/);
  assert.match(drawer, /const canEditProject = canEditBasic;/);

  assert.match(
    parts,
    // WHTEST-1430：卡片动作按钮 antd 化，皮肤类名收敛，门控不变。
    /\{canEdit \|\| canManagePolicy \? \(\s*<Button\s+className="app-card-action"\s+htmlType="button"\s+disabled=\{acting\}\s+onClick=\{\(\) => onEdit\(project\)\}/,
  );
  assert.match(parts, /\{canArchive \? \(\s*archived \? \(/);
  // WHTEST-1430 / bb0e774c：卡片删除按钮 antd 化为 app-card-action 皮肤（原 projects-delete 类已退役），
  // canDelete 门控不变。
  assert.match(
    parts,
    /\{canDelete \? \(\s*<Button\s+className="app-card-action btn-text-danger"\s+htmlType="button"\s+disabled=\{acting\}\s+onClick=\{\(\) => onDelete\(project\)\}/,
  );
  assert.match(states, /\) : canCreate \? \(/);
  for (const src of [page, parts, states, drawer]) {
    assert.doesNotMatch(src, /canWrite/, '模块级 project.write 的按钮开关已全部拆成操作级点');
  }
});

test('基本信息表单：状态单选（归档 / 恢复）按 project.archive 显隐，没有它时状态只读展示', () => {
  const panes = read('pages/projects/ProjectsPage.drawer.panes.tsx');
  const drawer = read('pages/projects/ProjectsPage.drawer.tsx');
  const page = read('pages/projects/ProjectsPage.tsx');
  const settings = read('pages/project/settings/SettingsPage.tsx');
  const css = read('pages/projects/ProjectsPage.drawer.css');

  // 基本信息是随保存整单提交的：能改状态 = 能编辑（project.edit）且有归档点，缺任一时不出单选、给只读展示。
  assert.match(panes, /canArchive: boolean;/);
  assert.match(panes, /const canChangeStatus = canEdit && canArchive;/);
  // WHTEST-1430 / prettier：引号无关、className / 结尾 > 可换行，门控（canEdit && canArchive）不变。
  assert.match(
    panes,
    /\{mode === ["']edit["'] \? \(\s*canChangeStatus \? \(\s*<fieldset className="prj-field" disabled=\{busy\}>[\s\S]*?name="projectStatus"[\s\S]*?\) : \(\s*<div className="prj-field">\s*<span className="prj-field-label">\{b\.statusLabel\}<\/span>\s*<span\s+className="prj-radio-label prj-radio-label--static"\s+data-status=\{status\}\s*>/,
  );
  // 状态单选只在这一个分支里：只读展示没有任何可改的控件。
  assert.equal(panes.split('name="projectStatus"').length - 1, 2);
  // 平台层编辑抽屉与项目层基本信息页共用这张表单，两处都把 project.archive 传进来。
  assert.match(drawer, /canArchive: boolean;/);
  assert.match(drawer, /canEdit=\{canEditProject\}\s+canArchive=\{canArchive\}/);
  assert.match(
    page,
    // WHTEST-1430：prettier 后两个 prop 可能分属不同元素行，分开钉各自接线。
    /canEditBasic=\{dialog\.mode === 'create' \? canCreate : canEdit\}/,
  );
  assert.match(page, /canArchive=\{canArchive\}/,
  );
  assert.match(settings, /const \{ canArchive \} = useProjectDisplayFlags\(\);/);
  assert.match(settings, /canEdit=\{canEditProject\}\s+canArchive=\{canArchive\}/);
  // 只读展示沿用状态卡片的外观但不响应悬停、不可点，且只用主题 token。
  const rule = css.slice(css.indexOf('.prj-radio-label--static,'));
  const block = rule.slice(0, rule.indexOf('}') + 1);
  assert.match(block, /\.prj-radio-label--static:hover \{[^}]*cursor: default;/);
  assert.doesNotMatch(block, /#[0-9a-fA-F]{3,8}\b|rgba?\(/);
});

test('执行节点页：接入 / 范围开关 / 吊销各随 create·exec / edit / delete，接入弹窗按 node.create 决定能否选「公共」', () => {
  const pane = read('pages/nodes/NodesPane.tsx');
  const dialog = read('pages/nodes/ConnectNodeDialog.tsx');

  assert.match(
    pane,
    /const \{ canView, canCreate, canEdit, canDelete, canExec, canPackageManage \} = nodeCaps\(can\);\s*const canConnect = canCreate \|\| canExec;/,
  );
  assert.match(pane, /\{canConnect \? \(\s*<Button\s+htmlType="button"\s+onClick=\{\(\) => setConnectOpen\(true\)\}/);
  assert.match(
    pane,
    /disabled=\{!canEdit \|\| scopeBusyId === node\.nodeId\}\s+title=\{canEdit \? undefined : copy\.errors\.scopeForbidden\}/,
  );
  // 操作列常显（「重新检测」是读面动作），「移除」在 renderRowActions 里逐行判定：有 node.delete 或本人的私有节点才给。
  assert.match(pane, /if \(canModifyNode\(node, canDelete\)\) \{/);
  assert.match(pane, /<ConnectNodeDialog\s+open=\{connectOpen\}\s+canCreate=\{canCreate\}/);

  assert.match(dialog, /const canCreate = canCreateProp \?\? holds\(can, CAP\.node\.create\);/);
  assert.match(dialog, /const scopeOptions: ReadonlyArray<ItemScope> = canCreate \? \['public', 'private'\] : \['private'\];/);
  assert.match(dialog, /\{!canCreate \? <span className="field-hint">\{dc\.scopePublicOnlyAdmins\}<\/span> : null\}/);
  for (const src of [pane, dialog]) {
    assert.doesNotMatch(src, /canManage|node\.manage/, '执行节点页不再按模块级 node.manage 显隐');
  }
});

test('插件市场：安装 / 回滚随 install，启停与配置随 edit，卸载随 delete；批量条按钮各随自己的点', () => {
  const page = read('pages/plugin-market/PluginMarketPage.tsx');
  const parts = read('pages/plugin-market/PluginMarket.parts.tsx');
  const drawer = read('pages/plugin-market/PluginMarket.drawer.tsx');
  const panes = read('pages/plugin-market/PluginMarket.panes.tsx');

  assert.match(page, /const \{ canInstall, canEdit, canDelete, canBulk \} = pluginMarketCaps\(can\);/);
  assert.match(page, /<MarketHead\s+canInstall=\{canInstall\}\s+canBulk=\{canBulk\}/);
  assert.match(page, /<MarketToolbar[\s\S]*?onView=\{changeView\}/);
  assert.match(
    page,
    /\{bulkMode && selectedItems\.length > 0 && canBulk \? \(\s*<BatchBar\s+items=\{selectedItems\}\s+canEdit=\{canEdit\}\s+canDelete=\{canDelete\}/,
  );
  assert.match(page, /action=\{\s*canInstall \? \(/);
  assert.match(page, /<PluginGrid[\s\S]*?canInstall=\{canInstall\}\s+canEdit=\{canEdit\}\s+canBulk=\{canBulk\}/);
  assert.match(
    page,
    /<PluginDrawer\s+item=\{drawerItem\}\s+canInstall=\{canInstall\}\s+canEdit=\{canEdit\}\s+canDelete=\{canDelete\}/,
  );

  // 页头：批量处理对任一写能力开放；「从文件安装」只给安装权限，且不再以禁用态占位。
  // 在线更新依赖插件市场，现阶段不存在，页头不再出「全部更新」按钮（WHTEST-1515）。
  assert.match(parts, /\{canBulk \? \(\s*<Button\s+className=\{`pmk-bulk-toggle/);
  assert.match(
    parts,
    /\{canInstall \? \(\s*<Button\s+htmlType="button"\s+data-onboarding="plugin-install-file"\s+onClick=\{onInstallOffline\}\s+type="primary"\s*>/,
  );
  assert.doesNotMatch(parts, /upgradeAll|updatable > 0/);
  // 批量条：启用 / 停用随 edit，卸载随 delete。
  assert.match(
    parts,
    /\{canEdit \? \(\s*<Button\s+className="btn btn-sm"\s+htmlType="button"\s+disabled=\{!canEnable\}\s+onClick=\{\(\) => onAction\('enable'\)\}/,
  );
  assert.match(
    parts,
    /\{canDelete \? \(\s*<Button\s+className="btn btn-sm btn-danger"\s+htmlType="button"\s+disabled=\{removable\.length === 0\}/,
  );
  // 卡片：启停开关随 edit、安装随 install。
  assert.match(parts, /\{canBulk && bulkMode \? \(\s*<label\s+className="pmk-card-select"/);
  assert.match(parts, /\{item\.installed \? \(\s*canEdit \? \([\s\S]*?<Switch\s+checked=\{item\.enabled\}[\s\S]*?disabled=\{busy\}\s+onChange=\{\(checked\) => onToggle\(checked\)\}/);
  assert.match(
    parts,
    /canInstall \? \(\s*<Button\s+className="btn btn-sm btn-soft pmk-card-install"\s+htmlType="button"\s+disabled=\{busy\}/,
  );

  // 抽屉：安装并启用 / 回滚随 install，启停与「用 AI 修改」/ 导出随 edit，卸载区随 delete。
  // 操作条只在真有内容时渲染（只读用户看已停用 / 无入口的插件时不留空带）。
  // 抽屉里不再出「更新到 vX」按钮（WHTEST-1515）。
  assert.match(
    drawer,
    /const hasActions =\s*\(item\.installed && canEdit\)\s*\|\|\s*showOpenPage\s*\|\|\s*showConfigureProjects\s*\|\|\s*showInstall;/,
  );
  assert.match(drawer, /\{hasActions \? \(\s*<div className="pmk-drawer-actions">\s*\{item\.installed && canEdit \? \(/);
  assert.match(drawer, /\{canInstall && !item\.installed \? \(/);
  assert.match(drawer, /\{canEdit\s*&&\s*item\.installed\s*&&\s*item\.localPackage\s*&&\s*!isCore\s*&&\s*!isBundled\s*\?\s*\(/);
  assert.doesNotMatch(drawer, /item\.hasUpdate|onUpdate/);
  assert.match(drawer, /\) : canDelete \? \(\s*<div className="pmk-danger-zone">[\s\S]*?disabled=\{!item\.installed \|\| busy\}/);
  assert.match(drawer, /\{!canInstall\s*&&\s*!canEdit\s*&&\s*!canDelete\s*\?\s*t\.drawer\.footReadonlyHint\s*:\s*["']{2}\}/);
  assert.match(drawer, /canInstall=\{canInstall\}\s+busy=\{busy\}\s+onRollback=\{onRollback\}/);
  assert.match(
    panes,
    /\{canInstall \? \(\s*<Button\s+className="btn btn-sm"\s+htmlType="button"\s+disabled=\{!rollbackable \|\| busy\}\s+onClick=\{\(\) => onRollback\(version\)\}\s+size="small"\s*>/,
  );
  for (const src of [page, parts, drawer, panes]) {
    assert.doesNotMatch(src, /canManage(?!ProjectPolicy)/, '插件市场不再按模块级 plugin.manage 显隐');
  }
  // 用户可见的只读提示与 403 文案不再指向已不再授予的别名。
  const i18n = read('pages/plugin-market/PluginMarket.i18n.ts');
  assert.doesNotMatch(i18n, /plugin\.manage/);
  assert.doesNotMatch(read('pages/plugin-market/PluginMarket.api.ts'), /plugin\.manage/);
  assert.match(i18n, /footReadonlyHint: '当前为只读视图（无插件安装 \/ 编辑 \/ 卸载权限）',/);
  assert.match(i18n, /footReadonlyHint: 'Read-only view \(no permission to install, edit, or uninstall plugins\)',/);
});

test('仪表盘：模块入口统一由 dashboardCaps 判定，页面里不再散写能力位字符串', () => {
  const page = read('pages/dashboard/DashboardPage.tsx');
  assert.match(page, /= dashboardCaps\(can\);/);
  assert.doesNotMatch(page, /can\('/);
});

test('用户 / 组织：新建随 create，行内编辑 / 启停 / 重置密码随 edit，导出随 export，删除随 delete', () => {
  const usersPane = read('pages/settings/panes/users/UserManagementPane.tsx');
  const userTable = read('pages/settings/panes/users/UserTable.tsx');
  const editDialog = read('pages/settings/panes/users/EditUserDialog.tsx');
  assert.match(
    usersPane,
    /const canCreate = holds\(can, CAP\.user\.create\);\s*const canEdit = holds\(can, CAP\.user\.edit\);\s*const canExport = holds\(can, CAP\.user\.export\);\s*const canDelete = holds\(can, CAP\.user\.delete\);/,
  );
  // 页头：导出随 user.export、新建随 user.create（AntD Button）。
  assert.match(usersPane, /\{canExport \? \(\s*<Button onClick=\{\(\) => void handleExport\(\)\} disabled=\{exporting\}>/);
  assert.match(usersPane, /\{canCreate \? \(\s*<Button onClick=\{\(\) => setInviteOpen\(true\)\} type="primary">/);
  assert.match(usersPane, /<UserTable[\s\S]*?canEdit=\{canEdit\}\s+canDelete=\{canDelete\}/);
  assert.match(usersPane, /<EditUserDialog\s+user=\{editing\}\s+canDelete=\{canDelete\}/);
  // 操作列：两个点都没有就不渲染，有哪个出哪些动作（列随能力位裁剪）。
  assert.match(userTable, /const hasActions = canEdit \|\| canDelete;/);
  assert.match(userTable, /\.\.\.\(hasActions\s*\?\s*\[/);
  // 下拉菜单项：编辑 / 启停 / 重置密码三个只在 canEdit 下进菜单，删除只在 canDelete 下进菜单。
  assert.match(
    userTable,
    /if \(canEdit\) \{\s*actionItems\.push\(\s*\{\s*key: 'edit',[\s\S]*?key: 'toggle-status',[\s\S]*?key: 'reset-password',[\s\S]*?\);\s*\}\s*if \(canDelete\) \{\s*actionItems\.push\(\{\s*key: 'delete',/,
  );
  // 全部动作行内平铺展示，不再收纳到「更多」菜单。
  assert.match(userTable, /const actionItems: UserActionItem\[\] = \[\];/);
  assert.match(userTable, /actionItems\.map\(\(item\) => \(/);
  assert.doesNotMatch(userTable, /<Dropdown|actionItems\.length > 3/);
  assert.match(userTable, /disabled=\{item\.disabled === true\}/);
  assert.match(userTable, /title=\{item\.title\}/);
  assert.match(userTable, /className=\{item\.danger \? 'ump-danger-action' : undefined\}/);
  // 行内自保规则不因换组件丢失：不能停用 / 删除当前登录账号（禁用原因用 title 说明）。
  assert.equal(userTable.split("disabled: isSelf && user.status !== 'disabled',").length - 1, 1);
  assert.match(userTable, /title: isSelf && user\.status !== 'disabled' \? copy\.selfDisableTitle : undefined,/);
  assert.equal(userTable.split('disabled: isSelf,').length - 1, 1);
  assert.match(userTable, /title: isSelf \? copy\.selfDeleteTitle : undefined,/);
  // 编辑弹窗页脚的「删除成员」同样随 user.delete。
  assert.match(
    editDialog,
    /\{canDelete \? \(\s*<Button\s+className="btn btn-danger"\s+htmlType="button"\s+onClick=\{\(\) => \{\s*setPendingError\(null\);\s*setPending\(\{ kind: 'delete' \}\);\s*\}\}\s+disabled=\{busy \|\| isSelf\}/,
  );
  for (const src of [usersPane, userTable, editDialog]) {
    assert.doesNotMatch(src, /canManage|user\.manage/, '用户页不再按模块级 user.manage 显隐');
  }

  const orgsPane = read('pages/settings/panes/orgs/OrgManagementPane.tsx');
  const orgTree = read('pages/settings/panes/orgs/OrgTree.tsx');
  assert.match(
    orgsPane,
    /const canCreate = holds\(can, CAP\.org\.create\);\s*const canEdit = holds\(can, CAP\.org\.edit\);\s*const canExport = holds\(can, CAP\.org\.export\);\s*const canDelete = holds\(can, CAP\.org\.delete\);/,
  );
  assert.match(orgsPane, /\{canExport \? \(\s*<Button\s+htmlType="button"\s+onClick=\{handleExport\}/);
  assert.match(orgsPane, /\{canCreate \? \(\s*<Button\s+htmlType="button"\s+onClick=\{openCreate\}/);
  assert.match(
    orgsPane,
    /<OrgTree[\s\S]*?canCreate=\{canCreate\}\s+canEdit=\{canEdit\}[\s\S]*?onDelete=\{canDelete \? handleDelete : undefined\}/,
  );
  // 操作列：行内「删除」由调用方按 org.delete 决定是否传入，其余按钮按 org.edit；两者皆无时不渲染。
  assert.match(orgTree, /const hasActions = canEdit \|\| Boolean\(onDelete\);/);
  assert.match(orgTree, /\.\.\.\(hasActions\s*\?\s*\[/);
  assert.match(
    orgTree,
    /\) : canCreate \? \(\s*<Button\s+className="btn btn-sm btn-primary"\s+htmlType="button"\s+onClick=\{onCreate\}\s+type="primary"\s+size="small"\s*>/,
  );
  // 菜单项：编辑与启停只在 canEdit 下进菜单，删除随 onDelete。
  // WHTEST-1430：prettier 双引号后 key 字面量改引号无关（守卫语义不变：编辑/启停随 canEdit，删除随 onDelete）。
  assert.match(orgTree, /if \(canEdit\) \{\s*actionItems\.push\(\s*\{\s*key: ['"]edit['"],[\s\S]*?key: ['"]toggle-status['"],[\s\S]*?\);\s*\}\s*if \(onDelete\) \{\s*actionItems\.push\(\{\s*key: ['"]delete['"],/);
  // 全部动作行内平铺展示，不再收纳到「更多」菜单；逐按钮门控保持不变。
  assert.match(orgTree, /const actionItems: OrgActionItem\[\] = \[\];/);
  assert.match(orgTree, /actionItems\.map\(\(item\) => \(/);
  assert.doesNotMatch(orgTree, /<Dropdown|actionItems\.length > 2/);
  assert.match(orgTree, /disabled=\{item\.disabled === true\}/);
  assert.match(orgTree, /title=\{item\.title\}/);
  // 根组织不可停用 / 不可删除的说明保留在动作项上。
  assert.equal(orgTree.split('title: row.org.isRoot ? copy.rootDisableTitle : undefined,').length - 1, 1);
  assert.equal(orgTree.split('title: row.org.isRoot ? copy.rootDeleteTitle : undefined,').length - 1, 1);
  // 键盘访问：行可聚焦、回车 / 空格选中；焦点落在行内按钮上时不被行的处理吞掉。
  // WHTEST-1430：prettier 双引号后 aria-current 字面量改引号无关。
  assert.match(orgTree, /tabIndex: 0,[\s\S]*?['"]aria-current['"]: row\.org\.id === selectedId \? ['"]true['"] : undefined,/);
  // WHTEST-1430：prettier 双引号后键盘字面量改引号无关（行选中键盘语义不变）。
  assert.match(orgTree, /if \(event\.target !== event\.currentTarget\) return;\s*if \(event\.key === ['"]Enter['"] \|\| event\.key === ['"] ['"]\) \{\s*event\.preventDefault\(\);\s*onSelect\(row\.org\);/);
  for (const src of [orgsPane, orgTree]) {
    assert.doesNotMatch(src, /canManage|org\.manage/, '组织页不再按模块级 org.manage 显隐');
  }
});

test('API 密钥：个人凭据登录即可（apikey.* 已退役），新建 / 撤销不再按能力位显隐', () => {
  const pane = read('pages/settings/panes/apikeys/ApiKeyManagementPane.tsx');
  const parts = read('pages/settings/panes/apikeys/ApiKeyManagement.parts.tsx');
  // 「新建」按钮经 actionsHost 渲染到账号设置弹窗底部（分区不再自带页面页头）。
  assert.match(pane, /actionsHost && createButton \? createPortal\(createButton, actionsHost\) : null/);
  assert.match(pane, /<ApikeysEmpty onCreate=\{openCreate\} \/>/);
  assert.match(pane, /<ApikeysList keys=\{keys\} onRevoke=\{setRevoking\} \/>/);
  assert.doesNotMatch(pane, /CAP\.apikey|holds\(|useComposition/, '分区不再读任何能力位（个人凭据登录即可）');
  // 撤销是自己的密钥的固有动作：操作列恒渲染。
  assert.match(
    parts,
    /className="btn btn-sm btn-ghost apikeys-revoke"\s+onClick=\{\(\) => onRevoke\(record\)\}/,
  );
  for (const src of [pane, parts]) {
    assert.doesNotMatch(src, /canManage|apikey\./, 'API 密钥分区不再引用任何 apikey.* 能力位');
  }
});

test('存储与数据：配置写随 system.config.edit，清空界面偏好随 project.edit，三个导出各随自己的点', () => {
  const pane = read('pages/settings/panes/storage/DataStoragePane.tsx');
  const sections = read('pages/settings/panes/storage/DataStorageSections.tsx');
  const api = read('pages/settings/panes/storage/DataStorageApi.tsx');
  assert.match(
    pane,
    /const canEditConfig = holds\(can, CAP\.systemConfig\.edit\);\s*const canClearUi = holds\(can, CAP\.project\.edit\);/,
  );
  assert.match(
    api,
    /export const EXPORT_CAPABILITY: Record<ExportKind, CapabilityPoint> = \{\s*users: CAP\.user\.export,\s*organizations: CAP\.org\.export,\s*audit: CAP\.audit\.view,\s*\};/,
  );
  assert.match(pane, /const exportTargets = EXPORT_TARGETS\.filter\(\(target\) => holds\(can, EXPORT_CAPABILITY\[target\.kind\]\)\);/);
  assert.match(pane, /disabled=\{!canEditConfig\}/);
  assert.match(pane, /canResetConfig=\{canEditConfig\}\s+canClearUi=\{canClearUi\}/);
  assert.match(pane, /\{exportTargets\.length > 0 \? \(\s*<ExportCard targets=\{exportTargets\}/);
  assert.match(sections, /\{targets\.map\(\(target\) => \([\s\S]*?disabled=\{exporting !== null\}/);
  assert.doesNotMatch(sections, /canExport|EXPORT_TARGETS/);
  assert.doesNotMatch(pane, /can\('export'\)|can\('project\.write'\)|can\('system\.config\.manage'\)/);
});

test('环境依赖写随 system.config.edit；外观是个人偏好（不设能力位、不再写全局 system config）；铃铛里没有设置类入口', () => {
  assert.match(
    read('pages/settings/panes/runtime/RuntimeEnvPane.tsx'),
    // WHTEST-1479：字号化把布尔表达式折成多行，断言改换行稳健（语义不变）。
    /const canManage = Boolean\(\s*holds\(can, CAP\.systemConfig\.edit\) && \(overview\?\.canManage \?\? true\)\s*,?\s*\);/,
  );
  // 外观与语言是当前登录账号的个人偏好：在个人配置弹层里登录即可改，不再按 system.config.edit 显隐，
  // 读写都走按账号存的 /api/v1/me/ui-prefs/appearance——一个人切换主题 / 语言不再带着全平台一起变。
  const appearance = read('pages/settings/panes/appearance/AppearancePane.tsx');
  assert.doesNotMatch(appearance, /systemConfig|system\/config/);
  assert.match(read('pages/settings/panes/appearance/Appearance.support.tsx'), /appearancePrefsApi\.save\(/);
  const themeProvider = read('host/ThemeProvider.tsx');
  assert.doesNotMatch(themeProvider, /system\/config/);
  assert.match(themeProvider, /appearancePrefsApi\.get\(\)/);
  const shell = read('host/AppShell.tsx');
  // 账户菜单 / 命令面板的主题与语言切换一律写回当前账号自己的偏好：不再有按全局配置写权限的闸门。
  assert.doesNotMatch(shell, /canPersistTheme|CAP\.systemConfig/);
  assert.match(shell, /onSelectTheme=\{\(nextMode\) => setThemeChoice\(nextMode\)\}/);
  assert.match(shell, /onSelectLanguage=\{\(nextLang\) => setLanguage\(nextLang\)\}/);

  // 铃铛下拉只是收件箱：「通知设置」「通知管理」两个入口都已下线——个人通知设置在头像菜单的
  // 「个人配置 → 通知设置」，平台级的通知管理只在「系统管理」子菜单，用户不能从铃铛跳过去。
  const center = read('host/NotificationCenter.tsx');
  assert.doesNotMatch(
    center,
    /notification\.view|notification\.manage|ROUTE_BY_ID|NotificationSettings|footerSettings|footerManage/,
  );
});

test('通知管理：通道 / 策略 / 发送记录的写入口按 notification.edit 显隐，页面不再读模块级 notification.manage', () => {
  const channels = read('pages/notifications/ChannelsTab.tsx');
  const policy = read('pages/notifications/PolicyTab.tsx');
  const deliveries = read('pages/notifications/DeliveriesTab.tsx');
  const pane = read('pages/notifications/NotificationsPane.tsx');
  for (const src of [channels, policy, deliveries]) {
    // WHTEST-1430：prettier 双引号后改引号无关。
    assert.match(src, /const canEdit = can\(['"]notification\.edit['"]\);/);
    assert.doesNotMatch(src, /canManage|notification\.manage/, '写入口只读操作级 notification.edit');
  }
  // 通道：新建 / 启停 / 测试 / 编辑 / 删除入口随 canEdit；内置通道不给出编辑 / 删除。
  assert.match(
    channels,
    // WHTEST-1430：dev_ui antd 化后按钮多了 data-onboarding / disabled 属性，canEdit 门控不变。
    /\{canEdit \? \(\s*<Button\s+className="btn btn-primary"\s+data-onboarding="ntf-add-channel"\s+onClick=\{\(\) => setDialog\(\{ mode: ['"]create['"], kind: ['"]email['"] \}\)\}/,
  );
  assert.equal(channels.split('{channel.builtin || !canEdit ? null : (').length - 1, 2, '编辑与删除按 canEdit');
  // 策略：没有编辑点时开关置灰，新增 / 编辑 / 删除不渲染。
  assert.equal(policy.split('disabled={busy || !canEdit}').length - 1, 2, '内置与自定义的开关都按 canEdit 置灰');
  assert.match(
    policy,
    /\{canEdit \? \(\s*<Button\s+className="btn btn-primary"\s+onClick=\{\(\) => setDialog\(\{ mode: ['"]create['"] \}\)\}/,
  );
  // 发送记录：导出与手动重发随 canEdit；操作列（G7 antd 化后为条件列定义）同样只在 canEdit 时渲染。
  assert.match(deliveries, /\{canEdit \? \(\s*<Button className="btn" onClick=\{\(\) => void exportCsv\(\)\}/);
  assert.match(deliveries, /\.\.\.\(canEdit\s*\n\s*\?\s*\[\s*\{\s*title: t\.columns\.actions,\s*\n\s*key: 'actions',[\s\S]*?className: 'ntf-col-actions',/);
  // 页面可见性 = view ∪ edit（只持编辑点的角色照常进得来）。
  assert.match(pane, /const denied = ready && !can\('notification\.edit'\) && !can\('notification\.view'\);/);
});

/* ---------- 代码红线：S2 写域内不再出现过渡别名或自创点 ---------- */

const S2_DOMAIN_FILES: string[] = [
  'host/AppShell.tsx',
  'host/NotificationCenter.tsx',
  'host/CompositionProvider.tsx',
  ...[
    'pages/projects',
    'pages/nodes',
    'pages/plugin-market',
    'pages/dashboard',
    'pages/notifications',
    'pages/settings/panes/users',
    'pages/settings/panes/orgs',
    'pages/settings/panes/apikeys',
    'pages/settings/panes/storage',
    'pages/settings/panes/runtime',
    'pages/settings/panes/appearance',
    'pages/settings/panes/shared',
  ].flatMap((dir) =>
    fs
      .readdirSync(path.join(webSrc, dir))
      .filter((name) => /\.(ts|tsx)$/.test(name))
      .map((name) => dir + '/' + name),
  ),
];

/** 不对应权限点、由服务端派生发布的历史展示能力位（不是操作级点，不在冻结清单内）。 */
const LEGACY_DISPLAY_FLAGS: readonly string[] = ['ai.chat', 'export', 'dashboard.audit', 'dashboard.token'];

test('S2 写域内交给 can() 的字符串字面量都是冻结清单里的操作级点（或是既有的展示能力位），没有过渡别名', () => {
  const known = new Set<string>([...CAPABILITY_POINTS, ...LEGACY_DISPLAY_FLAGS]);
  const offenders: string[] = [];
  for (const rel of S2_DOMAIN_FILES) {
    const src = read(rel);
    for (const match of src.matchAll(/\bcan\(\s*(['"])([^'"]+)\1\s*\)/g)) {
      if (!known.has(match[2])) offenders.push(rel + ': ' + match[2]);
    }
  }
  assert.deepEqual(offenders, []);
  assert.equal(known.has('project.write'), false, '过渡别名不属于可用的能力位');
});

test('S2 写域内没有 any / @ts-ignore / @ts-expect-error', () => {
  const forbidden = /(:\s*any\b|\bas any\b|<any>|@ts-ignore|@ts-expect-error|\bitsignore\b)/;
  const capsAndPoints = [
    'host/capabilities.ts',
    'pages/projects/ProjectsPage.caps.ts',
    'pages/nodes/Nodes.caps.ts',
    'pages/plugin-market/PluginMarket.caps.ts',
    'pages/dashboard/Dashboard.caps.ts',
  ];
  for (const rel of [...S2_DOMAIN_FILES, ...capsAndPoints]) {
    const hit = read(rel).match(forbidden);
    assert.equal(hit, null, rel + ' 不允许 any / ts-ignore：' + (hit ? hit[0] : ''));
  }
  for (const point of Object.values(CAP).flatMap((group) => Object.values(group)) as CapabilityPoint[]) {
    assert.equal(CAPABILITY_POINTS.includes(point), true, point + ' 应在扁平清单里');
  }
});
